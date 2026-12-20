"""Batch audit, switch, and undo logic for license-switch (stdlib only)."""

from __future__ import annotations

import base64
import datetime as _dt
import json
import os
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .core import (
    AuditReport,
    _get_git_remotes,
    _is_git_repo,
    _remove_badge,
    _remove_robots_block,
    _run_git,
    audit_repo,
    detect_license_type,
    find_license_file,
    is_bot_identity,
    revert_license,
    scan_contributors,
    switch_license,
)

GITHUB_API_BASE = "https://api.github.com"
DEFAULT_BATCHES_DIR = Path.home() / ".license-switch" / "batches"
LIGHT_GREEN = "green"
LIGHT_YELLOW = "yellow"
LIGHT_RED = "red"

HttpGetAny = Callable[[str, float], Any]
GitRunner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass
class BatchEntry:
    name: str
    mode: str  # "local" | "github"
    light: str  # "green" | "yellow" | "red"
    reasons: list[str] = field(default_factory=list)
    local_path: str | None = None
    owner: str | None = None
    repo: str | None = None
    default_branch: str | None = None
    report: AuditReport | None = None


@dataclass
class BatchRepoRecord:
    name: str
    mode: str
    status: str  # "switched" | "skipped" | "failed" | "dry_run"
    path: str | None = None
    owner: str | None = None
    repo: str | None = None
    branch: str | None = None
    commit: str | None = None
    backup_dir: str | None = None
    license_file: str | None = None
    original_license: str | None = None
    original_notice: str | None = None
    had_readme: bool | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "mode": self.mode,
            "status": self.status,
            "path": self.path,
            "owner": self.owner,
            "repo": self.repo,
            "branch": self.branch,
            "commit": self.commit,
            "backup_dir": self.backup_dir,
            "license_file": self.license_file,
            "original_license": self.original_license,
            "original_notice": self.original_notice,
            "had_readme": self.had_readme,
            "error": self.error,
        }


@dataclass
class BatchResult:
    batch_id: str | None
    mode: str  # "local" | "github"
    entries: list[BatchEntry]
    records: list[BatchRepoRecord]
    dry_run: bool
    degraded_non_tty: bool = False
    manifest_path: Path | None = None
    token_warning: str | None = None


@dataclass
class UndoItemResult:
    name: str
    mode: str
    status: str  # "reverted" | "skipped" | "failed"
    detail: str


@dataclass
class UndoResult:
    batch_id: str
    mode: str
    items: list[UndoItemResult]


def get_github_token() -> str | None:
    """Read GITHUB_TOKEN from environment only; never hardcode or print it."""
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    return token or None


def make_github_http_get_json(token: str | None = None) -> HttpGetAny:
    """Build a stdlib HTTP GET JSON callable with optional bearer token header."""

    def _get(url: str, timeout: float = 10.0) -> Any:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "license-switch/0.2.0",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)

    return _get


def redact_token(text: str, token: str | None = None) -> str:
    """Redact raw token and base64(x-access-token:<token>) from any error or log string."""
    if not text or not token:
        return text
    cleaned = text.replace(token, "[REDACTED]")
    basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
    cleaned = cleaned.replace(basic, "[REDACTED]")
    return cleaned


def run_git_command(
    args: list[str],
    *,
    cwd: Path | None = None,
    token: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run git with optional token injected via GIT_CONFIG_* env (never in URL)."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    for key in list(env):
        if key == "GIT_CURL_VERBOSE" or key.startswith("GIT_TRACE_CURL"):
            env.pop(key, None)
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
        try:
            idx = max(0, int(env.get("GIT_CONFIG_COUNT", "0")))
        except ValueError:
            idx = 0
        env["GIT_CONFIG_KEY_" + str(idx)] = "http.https://github.com/.extraheader"
        env["GIT_CONFIG_VALUE_" + str(idx)] = f"AUTHORIZATION: basic {basic}"
        env["GIT_CONFIG_COUNT"] = str(idx + 1)
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _generate_batch_id() -> str:
    now = _dt.datetime.now(_dt.timezone.utc)
    return now.strftime("%Y%m%dT%H%M%SZ") + f"-{now.microsecond:06d}"


def _batches_dir(batches_dir: Path | None = None) -> Path:
    return batches_dir if batches_dir is not None else DEFAULT_BATCHES_DIR


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> Path:
    """Atomically write JSON with fsync, POSIX 0o600 permissions, and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.stem}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return path


def _save_batch_manifest(
    batch_id: str,
    mode: str,
    records: list[BatchRepoRecord],
    batches_dir: Path | None = None,
    *,
    created_at: str | None = None,
    undone_at: str | None = None,
) -> Path:
    directory = _batches_dir(batches_dir)
    path = directory / f"{batch_id}.json"
    payload: dict[str, Any] = {
        "version": 1,
        "batch_id": batch_id,
        "mode": mode,
        "created_at": created_at or _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "repos": [r.to_dict() for r in records],
    }
    if undone_at is not None:
        payload["undone_at"] = undone_at
    return _atomic_write_json(path, payload)


def has_bot_commits(repo: Path) -> bool:
    """Check whether git history contains any bot author or non-GitHub-web committer."""
    if not _is_git_repo(repo):
        return False
    res = _run_git(repo, ["log", "--format=%aN%x00%aE%x1f%cN%x00%cE%x1e"])
    if res.returncode != 0:
        return False
    for record in res.stdout.split("\x1e"):
        record = record.strip("\r\n")
        if not record:
            continue
        parts = record.split("\x1f")
        if len(parts) < 2:
            continue
        author_pair, committer_pair = parts[0], parts[1]
        if "\x00" in author_pair:
            a_name, a_email = author_pair.split("\x00", 1)
            if is_bot_identity(a_name, a_email):
                return True
        if "\x00" in committer_pair:
            c_name, c_email = committer_pair.split("\x00", 1)
            cn = c_name.strip().lower()
            ce = c_email.strip().lower()
            # GitHub 网页端合并/编辑的 committer（web-flow / noreply@github.com）不算 bot
            if cn in {"web-flow", "github"} or ce == "noreply@github.com":
                continue
            if is_bot_identity(c_name, c_email):
                return True
    return False


def scan_local_repos(root_dir: Path) -> list[Path]:
    """Scan immediate subdirectories of root_dir for git repositories."""
    base = root_dir.resolve()
    if not base.is_dir():
        raise ValueError(f"目录不存在：{base}")
    repos: list[Path] = []
    for child in sorted(base.iterdir(), key=lambda p: p.name.lower()):
        if not child.is_dir():
            continue
        if (child / ".git").exists():
            repos.append(child)
    return repos


def classify_local_repo(
    repo: Path,
    http_get_json: HttpGetAny | None = None,
    timeout: float = 3.0,
    *,
    token: str | None = None,
) -> BatchEntry:
    """Classify a local git repo into green/yellow/red reusing audit_repo."""
    getter = http_get_json if http_get_json is not None else (make_github_http_get_json(token) if token else None)
    report = audit_repo(repo, http_get_json=getter, timeout=timeout)
    red_reasons: list[str] = []
    yellow_reasons: list[str] = []

    if report.fork.is_fork is True:
        red_reasons.append("fork 仓库")
    if report.contributor_status == "red":
        red_reasons.append(f"多人贡献（{len(report.contributors)} 人）")
    if report.current_license == "other":
        red_reasons.append("非 MIT 协议")

    has_origin = "origin" in _get_git_remotes(repo)
    if has_origin and (report.fork.status == "yellow" or report.fork.is_fork is None):
        yellow_reasons.append(report.fork.message or "fork 状态未核验")

    if report.current_license == "mitnc":
        yellow_reasons.append("已是 MITNC")
    if report.current_license == "none":
        yellow_reasons.append("无 LICENSE")
    if report.contributor_status == "yellow":
        yellow_reasons.append(report.contributor_message)
    if has_bot_commits(repo):
        yellow_reasons.append("含 bot 提交")

    if red_reasons:
        return BatchEntry(
            name=repo.name,
            mode="local",
            light=LIGHT_RED,
            reasons=red_reasons + yellow_reasons,
            local_path=str(repo),
            report=report,
        )
    if yellow_reasons:
        return BatchEntry(
            name=repo.name,
            mode="local",
            light=LIGHT_YELLOW,
            reasons=yellow_reasons,
            local_path=str(repo),
            report=report,
        )
    return BatchEntry(
        name=repo.name,
        mode="local",
        light=LIGHT_GREEN,
        reasons=["原创、MIT、单人"],
        local_path=str(repo),
        report=report,
    )


def list_github_repos(
    username: str | None = None,
    *,
    token: str | None = None,
    http_get_json: HttpGetAny | None = None,
    timeout: float = 10.0,
) -> tuple[str, list[dict[str, Any]]]:
    """List public repositories for a GitHub user via paginated REST API."""
    getter = http_get_json or make_github_http_get_json(token)

    resolved_user = username.strip() if username else ""
    if not resolved_user:
        if not token:
            raise ValueError(
                "未指定 GitHub 用户名且环境变量 GITHUB_TOKEN 未设置。"
                "请传入 --github <username> 或设置 GITHUB_TOKEN。"
            )
        me = getter(f"{GITHUB_API_BASE}/user", timeout)
        login = me.get("login") if isinstance(me, dict) else None
        if not login or not isinstance(login, str):
            raise ValueError("调用 GET /user 未能获取有效的 login 字段。")
        resolved_user = login

    repos: list[dict[str, Any]] = []
    page = 1
    while True:
        url = f"{GITHUB_API_BASE}/users/{resolved_user}/repos?per_page=100&page={page}"
        batch = getter(url, timeout)
        if not isinstance(batch, list):
            raise ValueError(f"GitHub API 返回格式异常（期望列表）：{url}")
        if not batch:
            break
        repos.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < 100:
            break
        page += 1
    return resolved_user, repos


def classify_github_repo(
    meta: dict[str, Any],
    *,
    http_get_json: HttpGetAny | None = None,
    token: str | None = None,
    timeout: float = 10.0,
) -> BatchEntry:
    """Classify a GitHub repository from REST API metadata + contributors endpoint."""
    getter = http_get_json or make_github_http_get_json(token)
    owner_info = meta.get("owner") or {}
    owner = str(owner_info.get("login") or "").strip()
    repo_name = str(meta.get("name") or "").strip()
    full_name = str(meta.get("full_name") or f"{owner}/{repo_name}").strip("/")
    default_branch = str(meta.get("default_branch") or "main").strip()

    red_reasons: list[str] = []
    yellow_reasons: list[str] = []

    if meta.get("archived") is True:
        red_reasons.append("已归档（archived）")
    if meta.get("fork") is True:
        red_reasons.append("fork 仓库")

    lic_obj = meta.get("license")
    spdx = ""
    if isinstance(lic_obj, dict):
        raw_spdx = lic_obj.get("spdx_id")
        if isinstance(raw_spdx, str):
            spdx = raw_spdx.strip()

    spdx_upper = spdx.upper()
    if not spdx:
        yellow_reasons.append("无 LICENSE 或无法识别")
    elif spdx_upper == "NOASSERTION":
        detected = "none"
        if owner and repo_name:
            try:
                lic_payload = getter(f"{GITHUB_API_BASE}/repos/{owner}/{repo_name}/license", timeout)
                if isinstance(lic_payload, dict) and isinstance(lic_payload.get("content"), str):
                    raw_b64 = lic_payload["content"]
                    decoded = base64.b64decode(raw_b64).decode("utf-8", errors="replace")
                    detected = detect_license_type(decoded)
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
                detected = "none"
        if detected == "mitnc":
            yellow_reasons.append("已是 MITNC（由 NOASSERTION 文本识别）")
        elif detected == "mit":
            # 绿灯候选，仍需经过 fork / contributors 校验
            pass
        elif detected == "other":
            red_reasons.append("非 MIT 协议（NOASSERTION 文本识别为 other）")
        else:
            yellow_reasons.append("无 LICENSE 或无法识别（NOASSERTION）")
    elif "MITNC" in spdx_upper:
        yellow_reasons.append("已是 MITNC")
    elif spdx_upper != "MIT":
        red_reasons.append(f"非 MIT 协议（{spdx}）")

    # 检查 contributors 接口（加 anon=1 并分页）
    if owner and repo_name:
        try:
            all_contributors: list[dict[str, Any]] = []
            page = 1
            bad_response = False
            while True:
                contrib_url = (
                    f"{GITHUB_API_BASE}/repos/{owner}/{repo_name}/contributors"
                    f"?per_page=100&anon=1&page={page}"
                )
                contributors = getter(contrib_url, timeout)
                if not isinstance(contributors, list):
                    bad_response = True
                    break
                if not contributors:
                    break
                all_contributors.extend(c for c in contributors if isinstance(c, dict))
                if len(contributors) < 100:
                    break
                page += 1

            if bad_response:
                yellow_reasons.append("contributors 接口返回异常")
            else:
                humans: set[str] = set()
                has_bot = False
                anon_idx = 0
                for c in all_contributors:
                    login = str(c.get("login") or "").strip()
                    ctype = str(c.get("type") or "").strip().lower()
                    if ctype == "anonymous":
                        anon_idx += 1
                        anon_email = str(c.get("email") or "").strip().lower()
                        anon_name = str(c.get("name") or "").strip().lower()
                        if anon_email:
                            humans.add(f"anon-email:{anon_email}")
                        elif anon_name:
                            humans.add(f"anon-name:{anon_name}")
                        else:
                            humans.add(f"anon-idx:{anon_idx}")
                    elif ctype == "bot" or (login and is_bot_identity(login, "")):
                        has_bot = True
                    elif login:
                        humans.add(f"user:{login.lower()}")
                if len(humans) > 1:
                    red_reasons.append(f"多人贡献（{len(humans)} 人）")
                elif len(humans) == 0:
                    yellow_reasons.append("未检测到自然人贡献者（0 humans）")
                if has_bot:
                    yellow_reasons.append("含 bot 贡献者")
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
            yellow_reasons.append(f"无法获取贡献者（{redact_token(str(exc), token)}）")
    else:
        yellow_reasons.append("缺少 owner/repo 元数据")

    if red_reasons:
        return BatchEntry(
            name=full_name,
            mode="github",
            light=LIGHT_RED,
            reasons=red_reasons + yellow_reasons,
            owner=owner,
            repo=repo_name,
            default_branch=default_branch,
        )
    if yellow_reasons:
        return BatchEntry(
            name=full_name,
            mode="github",
            light=LIGHT_YELLOW,
            reasons=yellow_reasons,
            owner=owner,
            repo=repo_name,
            default_branch=default_branch,
        )
    return BatchEntry(
        name=full_name,
        mode="github",
        light=LIGHT_GREEN,
        reasons=["原创、MIT、单人"],
        owner=owner,
        repo=repo_name,
        default_branch=default_branch,
    )


def _read_text_optional(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace")


def execute_local_batch(
    root_dir: Path,
    *,
    dry_run: bool = False,
    degraded_non_tty: bool = False,
    http_get_json: HttpGetAny | None = None,
    batches_dir: Path | None = None,
    entries: list[BatchEntry] | None = None,
    token: str | None = None,
) -> BatchResult:
    """Scan/classify local repos and switch only green ones to mitnc."""
    if entries is None:
        repo_paths = scan_local_repos(root_dir)
        entries = [
            classify_local_repo(p, http_get_json=http_get_json, token=token)
            for p in repo_paths
        ]

    records: list[BatchRepoRecord] = []
    batch_id: str | None = None
    manifest_path: Path | None = None
    created_at: str | None = None

    if not dry_run:
        batch_id = _generate_batch_id()
        created_at = _dt.datetime.now(_dt.timezone.utc).isoformat()

    try:
        for entry in entries:
            if entry.light != LIGHT_GREEN or not entry.local_path:
                records.append(
                    BatchRepoRecord(
                        name=entry.name,
                        mode="local",
                        status="skipped",
                        path=entry.local_path,
                    )
                )
                continue

            repo_path = Path(entry.local_path)
            if dry_run:
                records.append(
                    BatchRepoRecord(
                        name=entry.name,
                        mode="local",
                        status="dry_run",
                        path=str(repo_path),
                    )
                )
                continue

            lic_file_obj = find_license_file(repo_path)
            lic_name = lic_file_obj.name if lic_file_obj is not None else "LICENSE"
            orig_lic = _read_text_optional(repo_path / lic_name)
            orig_notice = _read_text_optional(repo_path / "NOTICE")
            had_readme = (repo_path / "README.md").is_file()
            try:
                sw = switch_license(repo_path, "mitnc", dry_run=False, http_get_json=http_get_json)
                records.append(
                    BatchRepoRecord(
                        name=entry.name,
                        mode="local",
                        status="switched",
                        path=str(repo_path),
                        backup_dir=str(sw.backup_dir) if sw.backup_dir else None,
                        license_file=lic_name,
                        original_license=orig_lic,
                        original_notice=orig_notice,
                        had_readme=had_readme,
                    )
                )
                if batch_id is not None:
                    manifest_path = _save_batch_manifest(
                        batch_id,
                        "local",
                        records,
                        batches_dir=batches_dir,
                        created_at=created_at,
                    )
            except Exception as exc:  # noqa: BLE001
                records.append(
                    BatchRepoRecord(
                        name=entry.name,
                        mode="local",
                        status="failed",
                        path=str(repo_path),
                        error=redact_token(str(exc), token),
                    )
                )
    finally:
        if not dry_run and batch_id is not None:
            manifest_path = _save_batch_manifest(
                batch_id,
                "local",
                records,
                batches_dir=batches_dir,
                created_at=created_at,
            )

    return BatchResult(
        batch_id=batch_id,
        mode="local",
        entries=entries,
        records=records,
        dry_run=dry_run,
        degraded_non_tty=degraded_non_tty,
        manifest_path=manifest_path,
    )


def execute_github_batch(
    username: str | None,
    *,
    dry_run: bool = False,
    degraded_non_tty: bool = False,
    token: str | None = None,
    http_get_json: HttpGetAny | None = None,
    git_runner: GitRunner | None = None,
    batches_dir: Path | None = None,
    entries: list[BatchEntry] | None = None,
) -> BatchResult:
    """List/classify GitHub repos; clone+switch+commit+push green ones if token present."""
    getter = http_get_json or make_github_http_get_json(token)
    runner = git_runner or run_git_command

    if entries is None:
        _, repo_list = list_github_repos(username, token=token, http_get_json=getter)
        entries = [
            classify_github_repo(meta, http_get_json=getter, token=token)
            for meta in repo_list
        ]

    token_warning: str | None = None
    effective_dry_run = dry_run
    if not dry_run and not token:
        token_warning = "未检测到环境变量 GITHUB_TOKEN，GitHub 模式仅执行体检，无法克隆推送。"
        effective_dry_run = True

    records: list[BatchRepoRecord] = []
    batch_id: str | None = None
    manifest_path: Path | None = None
    created_at: str | None = None

    if not effective_dry_run:
        batch_id = _generate_batch_id()
        created_at = _dt.datetime.now(_dt.timezone.utc).isoformat()

    try:
        for entry in entries:
            if entry.light != LIGHT_GREEN or not entry.owner or not entry.repo:
                records.append(
                    BatchRepoRecord(
                        name=entry.name,
                        mode="github",
                        status="skipped",
                        owner=entry.owner,
                        repo=entry.repo,
                        branch=entry.default_branch,
                    )
                )
                continue

            if effective_dry_run:
                records.append(
                    BatchRepoRecord(
                        name=entry.name,
                        mode="github",
                        status="dry_run",
                        owner=entry.owner,
                        repo=entry.repo,
                        branch=entry.default_branch,
                    )
                )
                continue

            branch = entry.default_branch or "main"
            clone_url = f"https://github.com/{entry.owner}/{entry.repo}.git"
            with tempfile.TemporaryDirectory(prefix="license-switch-gh-") as tmp:
                work_dir = Path(tmp) / entry.repo
                clone_res = runner(
                    ["clone", "--filter=blob:none", "--branch", branch, clone_url, str(work_dir)],
                    cwd=None,
                    token=token,
                )
                if clone_res.returncode != 0:
                    records.append(
                        BatchRepoRecord(
                            name=entry.name,
                            mode="github",
                            status="failed",
                            owner=entry.owner,
                            repo=entry.repo,
                            branch=branch,
                            error=redact_token(
                                f"clone 失败：{clone_res.stderr.strip() or '未知错误'}", token
                            ),
                        )
                    )
                    continue

                # 推送前用本地完整 commit 图谱复核 Co-authored-by / Committer
                local_status, _local_contribs, local_msg = scan_contributors(work_dir)
                if local_status == LIGHT_RED:
                    records.append(
                        BatchRepoRecord(
                            name=entry.name,
                            mode="github",
                            status="failed",
                            owner=entry.owner,
                            repo=entry.repo,
                            branch=branch,
                            error=redact_token(
                                f"本地提交历史复核拦截（已中止，未推送）：{local_msg}", token
                            ),
                        )
                    )
                    continue

                lic_file_obj = find_license_file(work_dir)
                lic_name = lic_file_obj.name if lic_file_obj is not None else "LICENSE"
                orig_lic = _read_text_optional(work_dir / lic_name)
                orig_notice = _read_text_optional(work_dir / "NOTICE")
                had_readme = (work_dir / "README.md").is_file()
                had_robots = (work_dir / "robots.txt").is_file()

                try:
                    switch_license(
                        work_dir,
                        "mitnc",
                        dry_run=False,
                        force=False,
                        http_get_json=getter,
                    )
                except Exception as exc:  # noqa: BLE001
                    records.append(
                        BatchRepoRecord(
                            name=entry.name,
                            mode="github",
                            status="failed",
                            owner=entry.owner,
                            repo=entry.repo,
                            branch=branch,
                            error=redact_token(f"switch 失败：{exc}", token),
                        )
                    )
                    continue

                # 不把本地备份目录提交到远程仓库
                backup_dir = work_dir / ".license-switch-backup"
                if backup_dir.exists():
                    shutil.rmtree(backup_dir)

                touched: list[str] = []
                for rel, existed_before in (
                    (lic_name, orig_lic is not None),
                    ("NOTICE", orig_notice is not None),
                    ("README.md", had_readme),
                    ("robots.txt", had_robots),
                ):
                    if existed_before or (work_dir / rel).exists():
                        touched.append(rel)

                add_res = runner(["add", "-A", "--", *touched], cwd=work_dir, token=None)
                if add_res.returncode != 0:
                    records.append(
                        BatchRepoRecord(
                            name=entry.name,
                            mode="github",
                            status="failed",
                            owner=entry.owner,
                            repo=entry.repo,
                            branch=branch,
                            error=redact_token(f"git add 失败：{add_res.stderr.strip()}", token),
                        )
                    )
                    continue

                commit_res = runner(
                    ["commit", "-m", "chore(license): switch license to LicenseRef-MITNC-1.0"],
                    cwd=work_dir,
                    token=None,
                )
                if commit_res.returncode != 0:
                    records.append(
                        BatchRepoRecord(
                            name=entry.name,
                            mode="github",
                            status="failed",
                            owner=entry.owner,
                            repo=entry.repo,
                            branch=branch,
                            error=redact_token(
                                f"git commit 失败：{commit_res.stderr.strip()}", token
                            ),
                        )
                    )
                    continue

                rev_res = runner(["rev-parse", "HEAD"], cwd=work_dir, token=None)
                commit_sha = rev_res.stdout.strip() if rev_res.returncode == 0 else None

                push_res = runner(
                    ["push", "origin", f"HEAD:refs/heads/{branch}"],
                    cwd=work_dir,
                    token=token,
                )
                if push_res.returncode != 0:
                    records.append(
                        BatchRepoRecord(
                            name=entry.name,
                            mode="github",
                            status="failed",
                            owner=entry.owner,
                            repo=entry.repo,
                            branch=branch,
                            commit=commit_sha,
                            error=redact_token(f"git push 失败：{push_res.stderr.strip()}", token),
                        )
                    )
                    continue

                records.append(
                    BatchRepoRecord(
                        name=entry.name,
                        mode="github",
                        status="switched",
                        owner=entry.owner,
                        repo=entry.repo,
                        branch=branch,
                        commit=commit_sha,
                        license_file=lic_name,
                        original_license=orig_lic,
                        original_notice=orig_notice,
                        had_readme=had_readme,
                    )
                )
                if batch_id is not None:
                    manifest_path = _save_batch_manifest(
                        batch_id,
                        "github",
                        records,
                        batches_dir=batches_dir,
                        created_at=created_at,
                    )
    finally:
        if not effective_dry_run and batch_id is not None:
            manifest_path = _save_batch_manifest(
                batch_id,
                "github",
                records,
                batches_dir=batches_dir,
                created_at=created_at,
            )

    return BatchResult(
        batch_id=batch_id,
        mode="github",
        entries=entries,
        records=records,
        dry_run=effective_dry_run,
        degraded_non_tty=degraded_non_tty,
        manifest_path=manifest_path,
        token_warning=token_warning,
    )


def _find_batch_manifest(batch_id: str | None = None, batches_dir: Path | None = None) -> Path:
    directory = _batches_dir(batches_dir)
    if batch_id is not None:
        if (
            not batch_id
            or "/" in batch_id
            or "\\" in batch_id
            or ".." in batch_id
            or Path(batch_id).name != batch_id
        ):
            raise ValueError(f"非法的 batch ID（不允许包含路径分隔符或 ..）：{batch_id}")
        base_resolved = directory.resolve()
        candidate = (directory / f"{batch_id}.json").resolve()
        try:
            candidate.relative_to(base_resolved)
        except ValueError as exc:
            raise ValueError(f"非法的 batch ID（路径穿越被拦截）：{batch_id}") from exc
        if not candidate.is_file():
            raise FileNotFoundError(f"未找到指定的 batch manifest：{candidate}")
        return candidate
    if not directory.is_dir():
        raise FileNotFoundError(f"未找到任何 batch 历史记录：{directory}")
    files = sorted(directory.glob("*.json"))
    if not files:
        raise FileNotFoundError(f"未找到任何 batch 历史记录：{directory}")
    return files[-1]


def undo_batch(
    batch_id: str | None = None,
    *,
    token: str | None = None,
    git_runner: GitRunner | None = None,
    batches_dir: Path | None = None,
    dry_run: bool = False,
) -> UndoResult:
    """Undo the latest (or specified) batch run."""
    manifest_path = _find_batch_manifest(batch_id=batch_id, batches_dir=batches_dir)
    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
        manifest = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"batch manifest 损坏或无法解析（{manifest_path}）：{exc}") from exc

    if not isinstance(manifest, dict):
        raise ValueError(f"batch manifest 格式异常（期望 JSON 对象）：{manifest_path}")

    resolved_id = str(manifest.get("batch_id") or manifest_path.stem)
    mode = str(manifest.get("mode") or "local")
    repos = manifest.get("repos")
    if not isinstance(repos, list):
        raise ValueError(f"batch manifest 的 repos 字段格式异常（期望列表）：{manifest_path}")

    undone_at = manifest.get("undone_at")
    if undone_at:
        return UndoResult(
            batch_id=resolved_id,
            mode=mode,
            items=[
                UndoItemResult(
                    name=resolved_id,
                    mode=mode,
                    status="skipped",
                    detail=f"该批次已于 {undone_at} 撤回，跳过重复操作",
                )
            ],
        )

    runner = git_runner or run_git_command
    items: list[UndoItemResult] = []
    any_reverted = False

    for rec in repos:
        if not isinstance(rec, dict):
            continue
        name = str(rec.get("name") or "")
        status = str(rec.get("status") or "")
        rec_mode = str(rec.get("mode") or mode)

        if status != "switched":
            items.append(UndoItemResult(name=name, mode=rec_mode, status="skipped", detail=f"原状态为 {status}"))
            continue

        if dry_run:
            if rec_mode == "local":
                items.append(
                    UndoItemResult(
                        name=name,
                        mode=rec_mode,
                        status="skipped",
                        detail=f"[DRY RUN] 将从快照恢复本地仓库 {rec.get('path') or ''}",
                    )
                )
            else:
                branch = str(rec.get("branch") or "main")
                lic_name = str(rec.get("license_file") or "LICENSE")
                items.append(
                    UndoItemResult(
                        name=name,
                        mode=rec_mode,
                        status="skipped",
                        detail=f"[DRY RUN] 将校验远程 HEAD 并向 {branch} 推送反向提交（恢复 {lic_name}）",
                    )
                )
            continue

        if rec_mode == "local":
            raw_path = rec.get("path")
            if not raw_path:
                items.append(UndoItemResult(name=name, mode=rec_mode, status="failed", detail="manifest 缺少本地路径"))
                continue
            try:
                restored = revert_license(Path(raw_path))
                any_reverted = True
                items.append(
                    UndoItemResult(
                        name=name,
                        mode=rec_mode,
                        status="reverted",
                        detail="，".join(restored) if restored else "已从快照恢复",
                    )
                )
            except (FileNotFoundError, ValueError) as exc:
                items.append(
                    UndoItemResult(
                        name=name,
                        mode=rec_mode,
                        status="failed",
                        detail=redact_token(str(exc), token),
                    )
                )
            continue

        # GitHub 撤回：克隆、校验 HEAD、剥离锚点块、恢复 LICENSE 原文、删 NOTICE、commit、push（绝不 force push）
        if not token:
            items.append(
                UndoItemResult(
                    name=name,
                    mode=rec_mode,
                    status="failed",
                    detail="未检测到环境变量 GITHUB_TOKEN，无法推送撤回提交",
                )
            )
            continue

        owner = str(rec.get("owner") or "")
        repo_name = str(rec.get("repo") or "")
        branch = str(rec.get("branch") or "main")
        if not owner or not repo_name:
            items.append(UndoItemResult(name=name, mode=rec_mode, status="failed", detail="manifest 缺少 owner/repo"))
            continue

        clone_url = f"https://github.com/{owner}/{repo_name}.git"
        with tempfile.TemporaryDirectory(prefix="license-switch-undo-") as tmp:
            work_dir = Path(tmp) / repo_name
            clone_res = runner(
                ["clone", "--depth", "1", "--branch", branch, clone_url, str(work_dir)],
                cwd=None,
                token=token,
            )
            if clone_res.returncode != 0:
                items.append(
                    UndoItemResult(
                        name=name,
                        mode=rec_mode,
                        status="failed",
                        detail=redact_token(f"clone 失败：{clone_res.stderr.strip()}", token),
                    )
                )
                continue

            # 校验远程 HEAD 与 manifest commit 一致
            expected_commit = str(rec.get("commit") or "").strip()
            if expected_commit:
                head_res = runner(["rev-parse", "HEAD"], cwd=work_dir, token=None)
                if head_res.returncode != 0:
                    items.append(
                        UndoItemResult(
                            name=name,
                            mode=rec_mode,
                            status="failed",
                            detail=redact_token(
                                f"读取远程 HEAD 失败：{head_res.stderr.strip()}", token
                            ),
                        )
                    )
                    continue
                remote_head = head_res.stdout.strip()
                if remote_head != expected_commit:
                    items.append(
                        UndoItemResult(
                            name=name,
                            mode=rec_mode,
                            status="skipped",
                            detail=(
                                f"远程 HEAD ({remote_head[:12]}) 与 manifest 记录 "
                                f"({expected_commit[:12]}) 不一致，已跳过以防覆盖新提交"
                            ),
                        )
                    )
                    continue

            lic_name = str(rec.get("license_file") or "LICENSE")
            lic_path = work_dir / lic_name
            notice_path = work_dir / "NOTICE"
            readme_path = work_dir / "README.md"
            robots_path = work_dir / "robots.txt"

            touched: list[str] = []
            warnings: list[str] = []

            # 1. LICENSE 恢复原文（严格区分键缺失与显式 None）
            if "original_license" not in rec:
                warnings.append(f"manifest 缺少 original_license 键，已跳过 {lic_name} 恢复")
            else:
                orig_lic = rec["original_license"]
                if orig_lic is None:
                    if lic_path.exists():
                        lic_path.unlink()
                        touched.append(lic_name)
                else:
                    lic_path.write_text(str(orig_lic), encoding="utf-8")
                    touched.append(lic_name)

            # 2. NOTICE 恢复原文或删除
            if "original_notice" in rec:
                orig_notice = rec["original_notice"]
                if orig_notice is None:
                    if notice_path.exists():
                        notice_path.unlink()
                        touched.append("NOTICE")
                else:
                    notice_path.write_text(str(orig_notice), encoding="utf-8")
                    touched.append("NOTICE")

            # 3. 剥离 README 徽章锚点块（校验锚点完整性，未闭合/超长不删并报错跳过）
            if readme_path.is_file():
                try:
                    readme_orig = readme_path.read_text(encoding="utf-8", errors="replace")
                    readme_after = _remove_badge(readme_orig)
                    if readme_after != readme_orig:
                        if rec.get("had_readme") is False and (readme_after is None or not readme_after.strip()):
                            readme_path.unlink()
                        elif readme_after is not None:
                            readme_path.write_text(readme_after, encoding="utf-8")
                        touched.append("README.md")
                except ValueError as exc:
                    warnings.append(f"README.md 跳过：{exc}")

            # 4. 剥离 robots.txt 锚点块（校验锚点完整性，未闭合/超长不删并报错跳过）
            if robots_path.is_file():
                try:
                    robots_orig = robots_path.read_text(encoding="utf-8", errors="replace")
                    robots_after = _remove_robots_block(robots_orig)
                    if robots_after != robots_orig:
                        if robots_after is None:
                            robots_path.unlink()
                        else:
                            robots_path.write_text(robots_after, encoding="utf-8")
                        touched.append("robots.txt")
                except ValueError as exc:
                    warnings.append(f"robots.txt 跳过：{exc}")

            if not touched:
                detail = "；".join(warnings) if warnings else "无可撤回的文件变更"
                items.append(
                    UndoItemResult(
                        name=name,
                        mode=rec_mode,
                        status="failed" if warnings else "skipped",
                        detail=redact_token(detail, token),
                    )
                )
                continue

            add_res = runner(["add", "-A", "--", *touched], cwd=work_dir, token=None)
            if add_res.returncode != 0:
                items.append(
                    UndoItemResult(
                        name=name,
                        mode=rec_mode,
                        status="failed",
                        detail=redact_token(f"git add 失败：{add_res.stderr.strip()}", token),
                    )
                )
                continue

            commit_res = runner(
                ["commit", "-m", f"revert(license): undo license-switch batch {resolved_id}"],
                cwd=work_dir,
                token=None,
            )
            if commit_res.returncode != 0:
                items.append(
                    UndoItemResult(
                        name=name,
                        mode=rec_mode,
                        status="failed",
                        detail=redact_token(f"git commit 失败：{commit_res.stderr.strip()}", token),
                    )
                )
                continue

            push_res = runner(
                ["push", "origin", f"HEAD:refs/heads/{branch}"],
                cwd=work_dir,
                token=token,
            )
            if push_res.returncode != 0:
                items.append(
                    UndoItemResult(
                        name=name,
                        mode=rec_mode,
                        status="failed",
                        detail=redact_token(f"git push 失败：{push_res.stderr.strip()}", token),
                    )
                )
                continue

            any_reverted = True
            detail_msg = f"已推送反向提交到 {branch}"
            if warnings:
                detail_msg += f"（警告：{'；'.join(warnings)}）"
            items.append(
                UndoItemResult(
                    name=name,
                    mode=rec_mode,
                    status="reverted",
                    detail=redact_token(detail_msg, token),
                )
            )

    if not dry_run and any_reverted:
        manifest["undone_at"] = _dt.datetime.now(_dt.timezone.utc).isoformat()
        _atomic_write_json(manifest_path, manifest)

    return UndoResult(batch_id=resolved_id, mode=mode, items=items)
