"""Core logic for license-switch: audit, switch, and revert."""

from __future__ import annotations

import datetime as _dt
import difflib
import json
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .templates import (
    BADGE_END,
    BADGE_START,
    ROBOTS_END,
    ROBOTS_START,
    LicenseTemplate,
    get_template,
)

BACKUP_DIR_NAME = ".license-switch-backup"
MANIFEST_NAME = "manifest.json"

LEGAL_WARNINGS: tuple[str, ...] = (
    "法律提示 1/3：多人换证需全员同意——若历史上有其他自然人贡献者，单方面切换协议可能无效。",
    "法律提示 2/3：旧版本授权撤不回——此前按旧协议发布的提交与副本，他人仍有权继续按旧协议使用。",
    "法律提示 3/3：MITNC 非标准开源，企业合规可能标红；本工具不构成法律建议，也不吹什么防盗盾。",
)

BOT_EXACT_NAMES = frozenset(
    {
        "dependabot[bot]",
        "github-actions[bot]",
        "renovate[bot]",
        "github",
        "web-flow",
    }
)

BOT_EXACT_EMAILS = frozenset(
    {
        "dependabot[bot]@users.noreply.github.com",
        "49699333+dependabot[bot]@users.noreply.github.com",
        "github-actions[bot]@users.noreply.github.com",
        "41898282+github-actions[bot]@users.noreply.github.com",
        "renovate[bot]@users.noreply.github.com",
        "29139614+renovate[bot]@users.noreply.github.com",
        "noreply@github.com",
    }
)

BOT_NAME_RE = re.compile(r"\[bot\]$|^dependabot\b|^renovate\b|^github-actions\b", re.IGNORECASE)
COPYRIGHT_RE = re.compile(r"^(Copyright\s+\(c\)\s+.+)$", re.IGNORECASE | re.MULTILINE)
GITHUB_URL_RE = re.compile(
    r"^(?:https?://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
CO_AUTHOR_RE = re.compile(r"^(?P<name>[^<]+?)\s*(?:<(?P<email>[^>]+)>)?\s*$")


@dataclass(frozen=True)
class Contributor:
    name: str
    email: str

    def display(self) -> str:
        return f"{self.name} <{self.email}>" if self.email else self.name


@dataclass
class ForkCheckResult:
    status: str  # "green" | "yellow"
    is_fork: bool | None
    has_upstream_remote: bool
    message: str


@dataclass
class AuditReport:
    path: Path
    is_git_repo: bool
    contributors: list[Contributor] = field(default_factory=list)
    contributor_status: str = "green"  # "green" | "yellow" | "red"
    contributor_message: str = ""
    fork: ForkCheckResult = field(
        default_factory=lambda: ForkCheckResult("yellow", None, False, "未检测")
    )
    current_license: str = "none"  # "mit" | "mitnc" | "other" | "none"
    copyright_line: str = ""
    metadata_hints: dict[str, str] = field(default_factory=dict)

    @property
    def blocked_for_switch(self) -> bool:
        return self.contributor_status == "red"


@dataclass
class FileChange:
    rel_path: str
    before: str | None
    after: str | None

    @property
    def changed(self) -> bool:
        return self.before != self.after

    def unified_diff(self) -> str:
        before_lines = [] if self.before is None else self.before.splitlines(keepends=True)
        after_lines = [] if self.after is None else self.after.splitlines(keepends=True)
        from_file = "/dev/null" if self.before is None else f"a/{self.rel_path}"
        to_file = "/dev/null" if self.after is None else f"b/{self.rel_path}"
        return "".join(
            difflib.unified_diff(before_lines, after_lines, fromfile=from_file, tofile=to_file)
        )


@dataclass
class SwitchResult:
    target: str
    dry_run: bool
    forced: bool
    changes: list[FileChange]
    backup_dir: Path | None
    suggested_commit_message: str
    report: AuditReport


HttpGetJson = Callable[[str, float], dict[str, Any]]


def _run_git(repo: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _is_git_repo(repo: Path) -> bool:
    if not (repo / ".git").exists():
        res = _run_git(repo, ["rev-parse", "--is-inside-work-tree"])
        return res.returncode == 0 and res.stdout.strip().lower() == "true"
    return True


def is_bot_identity(name: str, email: str) -> bool:
    n = name.strip().lower()
    e = email.strip().lower()
    if e in BOT_EXACT_EMAILS:
        return True
    if n in BOT_EXACT_NAMES:
        return True
    if BOT_NAME_RE.search(n):
        return True
    if e.endswith("@users.noreply.github.com") and "[bot]" in e:
        return True
    if e == "noreply@github.com" and n in {"github", "web-flow", ""}:
        return True
    return False


def _load_mailmap(repo: Path) -> dict[str, tuple[str, str]]:
    """Parse minimal .mailmap entries to normalize Co-authored-by identities."""
    mailmap_file = repo / ".mailmap"
    mapping: dict[str, tuple[str, str]] = {}
    if not mailmap_file.is_file():
        return mapping
    for raw in mailmap_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        emails = re.findall(r"<([^>]+)>", line)
        if not emails:
            continue
        proper_name = line.split("<", 1)[0].strip()
        proper_email = emails[0].strip()
        commit_email = emails[-1].strip().lower()
        mapping[commit_email] = (proper_name, proper_email)
    return mapping


def _apply_mailmap(
    name: str, email: str, mailmap: dict[str, tuple[str, str]]
) -> tuple[str, str]:
    key = email.strip().lower()
    if key in mailmap:
        mapped_name, mapped_email = mailmap[key]
        return (mapped_name or name.strip(), mapped_email or email.strip())
    return (name.strip(), email.strip())


def scan_contributors(repo: Path) -> tuple[str, list[Contributor], str]:
    """Scan git history for human contributors (Author, Committer, Co-authored-by, .mailmap)."""
    if not _is_git_repo(repo):
        return ("yellow", [], "当前目录不是 git 仓库，无法扫描提交历史")

    fmt = "%aN%x00%aE%x1f%cN%x00%cE%x1f%(trailers:key=Co-authored-by,valueonly=true)%x1e"
    res = _run_git(repo, ["log", "--use-mailmap", f"--format={fmt}"])
    if res.returncode != 0:
        err = res.stderr.strip()
        if "does not have any commits yet" in err.lower():
            return ("green", [], "仓库尚无提交记录")
        return ("yellow", [], f"读取 git 历史失败：{err or '未知错误'}")

    mailmap = _load_mailmap(repo)
    seen: dict[str, Contributor] = {}

    def add_identity(raw_name: str, raw_email: str) -> None:
        name, email = _apply_mailmap(raw_name, raw_email, mailmap)
        if not name and not email:
            return
        if is_bot_identity(name, email):
            return
        key = email.lower() if email else f"name:{name.lower()}"
        if key not in seen:
            seen[key] = Contributor(name=name or email, email=email)

    for record in res.stdout.split("\x1e"):
        record = record.strip("\r\n")
        if not record:
            continue
        parts = record.split("\x1f")
        if len(parts) < 3:
            continue
        author_raw, committer_raw, coauthors_raw = parts[0], parts[1], parts[2]
        for pair in (author_raw, committer_raw):
            if "\x00" in pair:
                name, email = pair.split("\x00", 1)
                add_identity(name, email)
        for line in coauthors_raw.splitlines():
            line = line.strip()
            if not line:
                continue
            match = CO_AUTHOR_RE.match(line)
            if match:
                add_identity(match.group("name") or "", match.group("email") or "")

    contributors = sorted(seen.values(), key=lambda c: (c.email.lower(), c.name.lower()))
    if len(contributors) > 1:
        return (
            "red",
            contributors,
            f"检测到 {len(contributors)} 位自然人贡献者，切换协议需取得全员同意",
        )
    if len(contributors) == 1:
        return ("green", contributors, f"仅检测到 1 位自然人贡献者：{contributors[0].display()}")
    return ("green", [], "未检测到自然人贡献者（可能仅有机器人提交）")


def _default_http_get_json(url: str, timeout: float = 3.0) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "license-switch/0.2.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read().decode("utf-8", errors="replace")
        return json.loads(data)


def _get_git_remotes(repo: Path) -> dict[str, str]:
    res = _run_git(repo, ["remote", "-v"])
    if res.returncode != 0:
        return {}
    remotes: dict[str, str] = {}
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            remotes.setdefault(parts[0], parts[1])
    return remotes


def check_fork_status(
    repo: Path,
    http_get_json: HttpGetJson | None = None,
    timeout: float = 3.0,
) -> ForkCheckResult:
    """Detect whether repo is a fork via upstream remote heuristic and GitHub API."""
    if not _is_git_repo(repo):
        return ForkCheckResult("yellow", None, False, "非 git 仓库，跳过 fork 检测")

    remotes = _get_git_remotes(repo)
    has_upstream = "upstream" in remotes
    origin_url = remotes.get("origin")

    if not origin_url:
        if has_upstream:
            return ForkCheckResult("yellow", True, True, "发现 upstream remote（无 origin，疑似 fork）")
        return ForkCheckResult("yellow", None, False, "未配置 origin remote，无法向 GitHub 核验 fork 状态")

    match = GITHUB_URL_RE.match(origin_url.strip())
    if not match:
        note = "非 GitHub 仓库，无法调用 API 核验 fork 状态"
        if has_upstream:
            note += "（但检测到 upstream remote，疑似 fork）"
        return ForkCheckResult("yellow", True if has_upstream else None, has_upstream, note)

    owner = match.group("owner")
    repo_name = match.group("repo")
    api_url = f"https://api.github.com/repos/{owner}/{repo_name}"
    getter = http_get_json or _default_http_get_json

    try:
        payload = getter(api_url, timeout)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
        msg = f"无法联网核验 GitHub fork 状态（已降级黄灯，不假装通过）：{exc}"
        if has_upstream:
            msg += "；且检测到 upstream remote"
        return ForkCheckResult("yellow", True if has_upstream else None, has_upstream, msg)

    fork_flag = payload.get("fork")
    if isinstance(fork_flag, bool):
        if fork_flag or has_upstream:
            reasons = []
            if fork_flag:
                reasons.append("GitHub API 标记为 fork")
            if has_upstream:
                reasons.append("存在 upstream remote")
            return ForkCheckResult("yellow", True, has_upstream, "检测到 fork：" + "；".join(reasons))
        return ForkCheckResult("green", False, False, "GitHub API 确认非 fork，且无 upstream remote")

    return ForkCheckResult(
        "yellow",
        True if has_upstream else None,
        has_upstream,
        "GitHub API 未返回有效的 fork 字段（可能为私有仓库或响应异常）",
    )


def find_license_file(repo: Path) -> Path | None:
    for name in ("LICENSE", "LICENSE.md", "LICENSE.txt", "LICENCE"):
        candidate = repo / name
        if candidate.is_file():
            return candidate
    return None


def detect_license_type(text: str | None) -> str:
    if text is None or not text.strip():
        return "none"
    lower = text.lower()
    if "mitnc-1.0" in lower or "no claude exclusion" in lower or "mit + no claude" in lower:
        return "mitnc"
    if (
        "mit license" in lower
        and "permission is hereby granted, free of charge" in lower
        and "without restriction" in lower
    ):
        return "mit"
    return "other"


def extract_copyright_line(repo: Path, license_text: str | None = None) -> str:
    if license_text is None:
        lic_file = find_license_file(repo)
        if lic_file is not None:
            license_text = lic_file.read_text(encoding="utf-8", errors="replace")

    if license_text:
        match = COPYRIGHT_RE.search(license_text)
        if match:
            return match.group(1).strip()

    year = _dt.date.today().year
    holder = "Author"
    if _is_git_repo(repo):
        res = _run_git(repo, ["config", "user.name"])
        if res.returncode == 0 and res.stdout.strip():
            holder = res.stdout.strip()
    return f"Copyright (c) {year} {holder}"


def inspect_metadata_hints(repo: Path) -> dict[str, str]:
    """Read-only inspection of license fields in pyproject.toml, package.json, Cargo.toml."""
    hints: dict[str, str] = {}

    pyproject = repo / "pyproject.toml"
    if pyproject.is_file():
        text = pyproject.read_text(encoding="utf-8", errors="replace")
        val = _extract_toml_license(text)
        if val is not None:
            hints["pyproject.toml"] = val

    pkg_json = repo / "package.json"
    if pkg_json.is_file():
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict) and "license" in data:
                hints["package.json"] = str(data["license"])
        except json.JSONDecodeError:
            hints["package.json"] = "<无法解析 JSON>"

    cargo = repo / "Cargo.toml"
    if cargo.is_file():
        text = cargo.read_text(encoding="utf-8", errors="replace")
        val = _extract_toml_license(text)
        if val is not None:
            hints["Cargo.toml"] = val

    return hints


def _extract_toml_license(text: str) -> str | None:
    """Lightweight TOML license extractor compatible with Python 3.10+ stdlib."""
    match_str = re.search(r'^\s*license\s*=\s*"([^"]*)"', text, re.MULTILINE)
    if match_str:
        return match_str.group(1)
    match_inline = re.search(r'^\s*license\s*=\s*\{([^}]*)\}', text, re.MULTILINE)
    if match_inline:
        inner = match_inline.group(1).strip()
        return f"{{{inner}}}"
    return None


def audit_repo(
    path: Path,
    http_get_json: HttpGetJson | None = None,
    timeout: float = 3.0,
) -> AuditReport:
    repo = path.resolve()
    is_git = _is_git_repo(repo)
    lic_file = find_license_file(repo)
    lic_text = lic_file.read_text(encoding="utf-8", errors="replace") if lic_file else None
    c_status, contributors, c_msg = scan_contributors(repo)
    fork_res = check_fork_status(repo, http_get_json=http_get_json, timeout=timeout)
    return AuditReport(
        path=repo,
        is_git_repo=is_git,
        contributors=contributors,
        contributor_status=c_status,
        contributor_message=c_msg,
        fork=fork_res,
        current_license=detect_license_type(lic_text),
        copyright_line=extract_copyright_line(repo, lic_text),
        metadata_hints=inspect_metadata_hints(repo),
    )


def _upsert_robots(existing: str | None, block: str) -> str:
    clean_block = block.strip("\n") + "\n"
    if not existing:
        return clean_block

    pattern = re.compile(
        rf"(?:\r?\n)?{re.escape(ROBOTS_START)}.*?{re.escape(ROBOTS_END)}(?:\r?\n)?",
        re.DOTALL,
    )
    if pattern.search(existing):
        updated = pattern.sub("\n" + clean_block if not existing.startswith(ROBOTS_START) else clean_block, existing, count=1)
        return updated if updated.endswith("\n") else updated + "\n"

    sep = "" if existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n")
    return existing + sep + clean_block


def _validate_and_strip_block(
    existing: str,
    start_marker: str,
    end_marker: str,
    *,
    label: str,
    max_lines: int,
    allowed_line_fn: Callable[[str], bool],
    replace_with: str,
) -> tuple[bool, str]:
    """Safely strip a single anchored block; raise ValueError if unclosed or unexpected."""
    start_count = existing.count(start_marker)
    end_count = existing.count(end_marker)
    if start_count == 0 and end_count == 0:
        return (False, existing)
    if start_count != 1 or end_count != 1:
        raise ValueError(
            f"{label} 锚点块不完整或存在多处（start={start_count}, end={end_count}），已跳过剥离"
        )
    start_idx = existing.find(start_marker)
    end_idx = existing.find(end_marker)
    if end_idx < start_idx:
        raise ValueError(f"{label} 锚点块结束标记位于开始标记之前，已跳过剥离")

    inner = existing[start_idx + len(start_marker) : end_idx]
    inner_lines = [line for line in inner.splitlines() if line.strip()]
    if len(inner_lines) > max_lines:
        raise ValueError(
            f"{label} 锚点块行数异常（{len(inner_lines)} > {max_lines}），疑似跨段污染，已跳过剥离"
        )
    for line in inner_lines:
        if not allowed_line_fn(line.strip()):
            raise ValueError(
                f"{label} 锚点块包含非预期内容（{line.strip()[:40]}），已跳过剥离"
            )

    pattern = re.compile(
        rf"(?:\r?\n)?{re.escape(start_marker)}.*?{re.escape(end_marker)}(?:\r?\n)*",
        re.DOTALL,
    )
    updated = pattern.sub(replace_with, existing, count=1)
    return (True, updated)


def _is_allowed_robots_line(line: str) -> bool:
    if line.startswith("#"):
        return True
    lower = line.lower()
    return lower.startswith("user-agent:") or lower.startswith("disallow:") or lower.startswith("allow:")


def _is_allowed_badge_line(line: str) -> bool:
    return line.startswith("![") and "img.shields.io/badge/" in line


def _remove_robots_block(existing: str | None) -> str | None:
    if existing is None:
        return None
    matched, updated = _validate_and_strip_block(
        existing,
        ROBOTS_START,
        ROBOTS_END,
        label="robots.txt",
        max_lines=20,
        allowed_line_fn=_is_allowed_robots_line,
        replace_with="\n",
    )
    if not matched:
        return existing
    cleaned = updated.strip("\r\n")
    if not cleaned:
        return None
    return cleaned + "\n"


def _upsert_badge(existing: str | None, badge: str) -> str:
    clean_badge = badge.strip("\n")
    if not existing:
        return clean_badge + "\n"

    pattern = re.compile(
        rf"{re.escape(BADGE_START)}.*?{re.escape(BADGE_END)}",
        re.DOTALL,
    )
    if pattern.search(existing):
        return pattern.sub(clean_badge, existing, count=1)

    lines = existing.splitlines(keepends=True)
    if lines and lines[0].lstrip().startswith("#"):
        first = lines[0]
        if not first.endswith("\n"):
            first += "\n"
        rest = "".join(lines[1:]).lstrip("\r\n")
        if rest:
            return f"{first}\n{clean_badge}\n\n{rest}"
        return f"{first}\n{clean_badge}\n"
    return f"{clean_badge}\n\n{existing}"


def _remove_badge(existing: str | None) -> str | None:
    if existing is None:
        return None
    matched, updated = _validate_and_strip_block(
        existing,
        BADGE_START,
        BADGE_END,
        label="README.md",
        max_lines=10,
        allowed_line_fn=_is_allowed_badge_line,
        replace_with="",
    )
    if not matched:
        return existing
    updated = re.sub(r"\n{3,}", "\n\n", updated)
    return updated


def _read_optional(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace")


def plan_switch(repo: Path, template: LicenseTemplate, copyright_line: str) -> list[FileChange]:
    changes: list[FileChange] = []

    existing_lic = find_license_file(repo)
    lic_name = existing_lic.name if existing_lic is not None else "LICENSE"
    lic_path = repo / lic_name
    lic_before = _read_optional(lic_path)
    lic_after = template.render_license(copyright_line)
    changes.append(FileChange(lic_name, lic_before, lic_after))

    notice_path = repo / "NOTICE"
    notice_before = _read_optional(notice_path)
    notice_after = template.notice_text if template.notice_text is not None else None
    if notice_before is not None or notice_after is not None:
        changes.append(FileChange("NOTICE", notice_before, notice_after))

    robots_path = repo / "robots.txt"
    robots_before = _read_optional(robots_path)
    if template.robots_block is not None:
        robots_after = _upsert_robots(robots_before, template.robots_block)
    else:
        robots_after = _remove_robots_block(robots_before)
    if robots_before is not None or robots_after is not None:
        changes.append(FileChange("robots.txt", robots_before, robots_after))

    readme_path = repo / "README.md"
    readme_before = _read_optional(readme_path)
    if template.badge_markdown is not None:
        readme_after = _upsert_badge(readme_before, template.badge_markdown)
    else:
        readme_after = _remove_badge(readme_before)
    if readme_before is not None or readme_after is not None:
        changes.append(FileChange("README.md", readme_before, readme_after))

    return changes


def _write_backup(repo: Path, target_key: str, changes: list[FileChange]) -> Path:
    backup_dir = repo / BACKUP_DIR_NAME
    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    files_dir = backup_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    entries: list[dict[str, Any]] = []
    for ch in changes:
        src = repo / ch.rel_path
        existed = src.is_file()
        backup_name: str | None = None
        if existed:
            backup_name = ch.rel_path.replace("/", "__").replace("\\", "__")
            shutil.copy2(src, files_dir / backup_name)
        entries.append(
            {
                "rel_path": ch.rel_path,
                "existed": existed,
                "backup_file": backup_name,
            }
        )

    manifest = {
        "version": 1,
        "target": target_key,
        "created_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "files": entries,
    }
    (backup_dir / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return backup_dir


def switch_license(
    path: Path,
    target: str,
    *,
    dry_run: bool = False,
    force: bool = False,
    http_get_json: HttpGetJson | None = None,
    timeout: float = 3.0,
) -> SwitchResult:
    repo = path.resolve()
    template = get_template(target)
    report = audit_repo(repo, http_get_json=http_get_json, timeout=timeout)

    if report.blocked_for_switch and not force:
        raise PermissionError(
            f"体检红灯拦截：{report.contributor_message}。"
            "如已取得全部贡献者同意，请显式传入 --force。"
        )

    changes = plan_switch(repo, template, report.copyright_line)
    backup_dir: Path | None = None

    if not dry_run:
        backup_dir = _write_backup(repo, template.key, changes)
        for ch in changes:
            target_path = repo / ch.rel_path
            if ch.after is None:
                if target_path.exists():
                    target_path.unlink()
            else:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_text(ch.after, encoding="utf-8")

    commit_msg = f"chore(license): switch license to {template.spdx}"
    return SwitchResult(
        target=template.key,
        dry_run=dry_run,
        forced=report.blocked_for_switch and force,
        changes=changes,
        backup_dir=backup_dir,
        suggested_commit_message=commit_msg,
        report=report,
    )


def revert_license(path: Path) -> list[str]:
    """Restore all files from .license-switch-backup and remove the backup directory."""
    repo = path.resolve()
    backup_dir = repo / BACKUP_DIR_NAME
    manifest_path = backup_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        raise FileNotFoundError(f"未找到可回滚的快照清单：{manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files_dir = backup_dir / "files"
    restored: list[str] = []

    for entry in manifest.get("files", []):
        rel_path = str(entry["rel_path"])
        existed = bool(entry["existed"])
        backup_file = entry.get("backup_file")
        dst = repo / rel_path
        if existed:
            if not backup_file:
                raise ValueError(f"快照清单缺少备份文件名：{rel_path}")
            src = files_dir / str(backup_file)
            if not src.is_file():
                raise FileNotFoundError(f"备份文件缺失：{src}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            restored.append(f"恢复 {rel_path}")
        else:
            if dst.exists():
                dst.unlink()
                restored.append(f"移除 {rel_path}")

    shutil.rmtree(backup_dir)
    return restored
