from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from license_switch import batch as batch_mod
from license_switch.batch import (
    LIGHT_GREEN,
    LIGHT_RED,
    LIGHT_YELLOW,
    classify_github_repo,
    execute_github_batch,
    execute_local_batch,
    list_github_repos,
    undo_batch,
)
from license_switch.cli import main as cli_main
from license_switch.core import BACKUP_DIR_NAME
from license_switch.templates import (
    BADGE_END,
    BADGE_START,
    ROBOTS_END,
    ROBOTS_START,
    get_template,
)


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> None:
    run_env = os.environ.copy()
    if env:
        run_env.update(env)
    subprocess.run(
        ["git", *args],
        cwd=repo,
        env=run_env,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _commit(
    repo: Path,
    filename: str,
    content: str,
    message: str,
    *,
    author_name: str = "Alice",
    author_email: str = "alice@example.com",
) -> None:
    (repo / filename).write_text(content, encoding="utf-8")
    _git(repo, "add", filename)
    env = {
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
    }
    _git(repo, "commit", "-m", message, env=env)


def _make_local_repo(
    parent: Path,
    name: str,
    *,
    license_kind: str = "mit",  # "mit" | "mitnc" | "other" | "none"
    extra_author: tuple[str, str] | None = None,
    add_bot_commit: bool = False,
) -> Path:
    repo = parent / name
    repo.mkdir()
    _git(repo, "init")
    copyright_line = "Copyright (c) 2024 Alice Example"
    if license_kind == "mit":
        _commit(repo, "LICENSE", get_template("mit").render_license(copyright_line), "chore: add MIT")
    elif license_kind == "mitnc":
        _commit(repo, "LICENSE", get_template("mitnc").render_license(copyright_line), "chore: add MITNC")
    elif license_kind == "other":
        _commit(repo, "LICENSE", "Apache License Version 2.0\n", "chore: add Apache")
    _commit(repo, "README.md", f"# {name}\n\nDemo.\n", "docs: add README")
    if extra_author is not None:
        _commit(
            repo,
            "extra.py",
            "x = 1\n",
            "feat: collab",
            author_name=extra_author[0],
            author_email=extra_author[1],
        )
    if add_bot_commit:
        _commit(
            repo,
            "deps.txt",
            "1\n",
            "chore: bump",
            author_name="dependabot[bot]",
            author_email="49699333+dependabot[bot]@users.noreply.github.com",
        )
    return repo


def _gh_repo_meta(
    owner: str,
    name: str,
    *,
    fork: bool = False,
    archived: bool = False,
    spdx_id: str | None = "MIT",
    default_branch: str = "main",
) -> dict[str, Any]:
    return {
        "name": name,
        "full_name": f"{owner}/{name}",
        "owner": {"login": owner},
        "fork": fork,
        "archived": archived,
        "default_branch": default_branch,
        "license": {"spdx_id": spdx_id} if spdx_id is not None else None,
    }


def test_github_list_pagination_and_token_user_lookup() -> None:
    page1 = [_gh_repo_meta("alice", f"repo-{i}") for i in range(100)]
    page2 = [_gh_repo_meta("alice", "repo-100")]
    calls: list[str] = []

    def fake_get(url: str, timeout: float) -> Any:
        calls.append(url)
        if url.endswith("/user"):
            return {"login": "alice"}
        if url.endswith("page=1"):
            return page1
        if url.endswith("page=2"):
            return page2
        return []

    user, repos = list_github_repos(None, token="secret-token", http_get_json=fake_get)
    assert user == "alice"
    assert len(repos) == 101
    assert any(u.endswith("/user") for u in calls)
    assert any("page=1" in u for u in calls)
    assert any("page=2" in u for u in calls)

    # 无 token 且无 username 必须报错
    with pytest.raises(ValueError, match="GITHUB_TOKEN"):
        list_github_repos(None, token=None, http_get_json=fake_get)


def test_github_three_color_classification() -> None:
    contribs_map: dict[str, list[dict[str, Any]]] = {
        "green-repo": [{"login": "alice", "type": "User"}],
        "bot-repo": [
            {"login": "alice", "type": "User"},
            {"login": "dependabot[bot]", "type": "Bot"},
        ],
        "multi-repo": [
            {"login": "alice", "type": "User"},
            {"login": "bob", "type": "User"},
        ],
        "fork-repo": [{"login": "alice", "type": "User"}],
        "archived-repo": [{"login": "alice", "type": "User"}],
        "apache-repo": [{"login": "alice", "type": "User"}],
        "no-lic-repo": [{"login": "alice", "type": "User"}],
        "mitnc-repo": [{"login": "alice", "type": "User"}],
    }

    def fake_get(url: str, timeout: float) -> Any:
        for name, data in contribs_map.items():
            if f"/{name}/contributors" in url:
                return data
        return []

    metas = [
        ("green-repo", _gh_repo_meta("alice", "green-repo"), LIGHT_GREEN),
        ("bot-repo", _gh_repo_meta("alice", "bot-repo"), LIGHT_YELLOW),
        ("multi-repo", _gh_repo_meta("alice", "multi-repo"), LIGHT_RED),
        ("fork-repo", _gh_repo_meta("alice", "fork-repo", fork=True), LIGHT_RED),
        ("archived-repo", _gh_repo_meta("alice", "archived-repo", archived=True), LIGHT_RED),
        ("apache-repo", _gh_repo_meta("alice", "apache-repo", spdx_id="Apache-2.0"), LIGHT_RED),
        ("no-lic-repo", _gh_repo_meta("alice", "no-lic-repo", spdx_id=None), LIGHT_YELLOW),
        ("mitnc-repo", _gh_repo_meta("alice", "mitnc-repo", spdx_id="LicenseRef-MITNC-1.0"), LIGHT_YELLOW),
    ]

    for _, meta, expected in metas:
        entry = classify_github_repo(meta, http_get_json=fake_get)
        assert entry.light == expected, f"{meta['name']}: got {entry.light} ({entry.reasons})"


def test_local_batch_dry_run_and_non_tty_degrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    green = _make_local_repo(root, "green")
    orig_lic = (green / "LICENSE").read_text(encoding="utf-8")

    # 模拟非 TTY 且不带 -y -> 自动降级 dry-run 并提示
    import sys

    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    rc = cli_main(["batch", "--local", str(root)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "非 TTY" in out or "dry-run" in out.lower()
    assert "[绿灯]" in out
    assert (green / "LICENSE").read_text(encoding="utf-8") == orig_lic
    assert not (green / BACKUP_DIR_NAME).exists()

    # 显式 --dry-run 同样不写入
    rc_dry = cli_main(["batch", "--local", str(root), "--dry-run", "-y"])
    assert rc_dry == 0
    out_dry = capsys.readouterr().out
    assert "DRY RUN" in out_dry
    assert (green / "LICENSE").read_text(encoding="utf-8") == orig_lic
    assert not (green / BACKUP_DIR_NAME).exists()


def test_local_batch_yes_and_undo_and_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    batches_dir = tmp_path / "batches"
    monkeypatch.setattr(batch_mod, "DEFAULT_BATCHES_DIR", batches_dir)

    green = _make_local_repo(root, "a-green", license_kind="mit")
    yellow_bot = _make_local_repo(root, "b-bot", license_kind="mit", add_bot_commit=True)
    yellow_none = _make_local_repo(root, "c-nolic", license_kind="none")
    yellow_mitnc = _make_local_repo(root, "d-mitnc", license_kind="mitnc")
    red_multi = _make_local_repo(root, "e-multi", license_kind="mit", extra_author=("Bob", "bob@example.com"))
    red_other = _make_local_repo(root, "f-apache", license_kind="other")

    green_orig_lic = (green / "LICENSE").read_text(encoding="utf-8")
    green_orig_readme = (green / "README.md").read_text(encoding="utf-8")

    # 通过 CLI -y 执行批量切
    rc = cli_main(["batch", "--local", str(root), "-y"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "a-green" in out and "[绿灯]" in out
    assert "b-bot" in out and "[黄灯]" in out
    assert "c-nolic" in out and "[黄灯]" in out
    assert "d-mitnc" in out and "[黄灯]" in out
    assert "e-multi" in out and "[红灯]" in out
    assert "f-apache" in out and "[红灯]" in out

    # 只有绿灯仓库被切换
    assert "MITNC-1.0" in (green / "LICENSE").read_text(encoding="utf-8")
    assert (green / "NOTICE").is_file()
    assert not (yellow_bot / "NOTICE").exists()
    assert not (yellow_none / "NOTICE").exists()
    assert not (yellow_mitnc / "NOTICE").exists()
    assert not (red_multi / "NOTICE").exists()
    assert not (red_other / "NOTICE").exists()

    # 验证 manifest 落盘
    manifests = list(batches_dir.glob("*.json"))
    assert len(manifests) == 1
    manifest_data = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest_data["mode"] == "local"
    assert len(manifest_data["repos"]) == 6
    switched_rec = next(r for r in manifest_data["repos"] if r["name"] == "a-green")
    assert switched_rec["status"] == "switched"
    assert switched_rec["backup_dir"] is not None

    # 通过 CLI undo 撤回最近一次 batch
    rc_undo = cli_main(["undo"])
    assert rc_undo == 0
    assert (green / "LICENSE").read_text(encoding="utf-8") == green_orig_lic
    assert (green / "README.md").read_text(encoding="utf-8") == green_orig_readme
    assert not (green / "NOTICE").exists()
    assert not (green / BACKUP_DIR_NAME).exists()


def test_local_batch_undo_specific_batch_id(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    batches_dir = tmp_path / "batches"
    repo = _make_local_repo(root, "demo", license_kind="mit")
    orig_lic = (repo / "LICENSE").read_text(encoding="utf-8")

    res = execute_local_batch(root, dry_run=False, batches_dir=batches_dir)
    assert res.batch_id is not None
    assert "MITNC-1.0" in (repo / "LICENSE").read_text(encoding="utf-8")

    undo_res = undo_batch(batch_id=res.batch_id, batches_dir=batches_dir)
    assert undo_res.batch_id == res.batch_id
    assert undo_res.items[0].status == "reverted"
    assert (repo / "LICENSE").read_text(encoding="utf-8") == orig_lic


def test_github_no_token_only_audits(tmp_path: Path) -> None:
    batches_dir = tmp_path / "batches"
    git_calls: list[list[str]] = []

    def fake_git(args: list[str], *, cwd: Path | None = None, token: str | None = None) -> subprocess.CompletedProcess[str]:
        git_calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    def fake_get(url: str, timeout: float) -> Any:
        if "/users/alice/repos" in url:
            return [_gh_repo_meta("alice", "solo")]
        if "/contributors" in url:
            return [{"login": "alice", "type": "User"}]
        return {}

    res = execute_github_batch(
        "alice",
        dry_run=False,
        token=None,
        http_get_json=fake_get,
        git_runner=fake_git,
        batches_dir=batches_dir,
    )
    assert res.dry_run is True
    assert res.token_warning is not None
    assert "GITHUB_TOKEN" in res.token_warning
    assert git_calls == []
    assert res.manifest_path is None


def test_github_batch_push_and_undo_without_force_or_token_in_url(tmp_path: Path) -> None:
    batches_dir = tmp_path / "batches"
    secret = "ghp_SUPER_SECRET_TOKEN_12345"
    orig_mit = get_template("mit").render_license("Copyright (c) 2024 Alice Example")
    orig_readme = "# Solo\n\nHello.\n"
    recorded_cmds: list[list[str]] = []
    # 保存“远程”文件状态，供 undo 阶段的模拟 clone 使用
    remote_files: dict[str, str] = {
        "LICENSE": orig_mit,
        "README.md": orig_readme,
    }

    def fake_get(url: str, timeout: float) -> Any:
        if "/users/alice/repos" in url:
            return [_gh_repo_meta("alice", "solo")]
        if "/contributors" in url:
            return [{"login": "alice", "type": "User"}]
        return {}

    def fake_git(args: list[str], *, cwd: Path | None = None, token: str | None = None) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(args))
        # 确保 token 绝不出现在命令行参数 / URL 中
        assert all(secret not in a for a in args)
        if args[0] == "clone":
            dest = Path(args[-1])
            dest.mkdir(parents=True, exist_ok=True)
            for rel, content in remote_files.items():
                (dest / rel).write_text(content, encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args[0] == "rev-parse":
            return subprocess.CompletedProcess(args, 0, stdout="deadbeef1234\n", stderr="")
        if args[0] == "push":
            # 同步工作区文件回模拟远程，验证后续 undo 逻辑
            assert "--force" not in args and "-f" not in args
            if cwd is not None:
                remote_files.clear()
                for name in ("LICENSE", "NOTICE", "README.md", "robots.txt"):
                    p = cwd / name
                    if p.is_file():
                        remote_files[name] = p.read_text(encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    res = execute_github_batch(
        "alice",
        dry_run=False,
        token=secret,
        http_get_json=fake_get,
        git_runner=fake_git,
        batches_dir=batches_dir,
    )
    assert res.batch_id is not None
    assert res.manifest_path is not None and res.manifest_path.is_file()
    assert res.records[0].status == "switched"
    assert res.records[0].commit == "deadbeef1234"
    assert "MITNC-1.0" in remote_files["LICENSE"]
    assert "NOTICE" in remote_files
    assert BADGE_START in remote_files["README.md"] and BADGE_END in remote_files["README.md"]
    assert ROBOTS_START in remote_files["robots.txt"] and ROBOTS_END in remote_files["robots.txt"]

    # 执行 GitHub 批量撤回（反向提交，绝无 force push）
    undo_res = undo_batch(
        batch_id=res.batch_id,
        token=secret,
        git_runner=fake_git,
        batches_dir=batches_dir,
    )
    assert undo_res.items[0].status == "reverted"
    assert remote_files["LICENSE"] == orig_mit
    assert "NOTICE" not in remote_files
    assert "robots.txt" not in remote_files
    assert BADGE_START not in remote_files["README.md"]
    assert "# Solo" in remote_files["README.md"]
    assert all("--force" not in cmd and "-f" not in cmd for cmd in recorded_cmds if cmd[0] == "push")
    assert all(cmd[2] == "HEAD:refs/heads/main" for cmd in recorded_cmds if cmd[0] == "push")
    assert all(cmd[1] == "--filter=blob:none" for cmd in recorded_cmds if cmd[0] == "clone" and "license-switch-gh-" in cmd[-1])
    assert all("-A" in cmd and "--" in cmd for cmd in recorded_cmds if cmd[0] == "add")


def test_p0_1_atomic_manifest_incremental_and_corrupt_undo(tmp_path: Path) -> None:
    batches_dir = tmp_path / "batches"
    batches_dir.mkdir()
    # 残缺 JSON 不崩溃并给出友好错误
    bad_manifest = batches_dir / "broken-001.json"
    bad_manifest.write_text('{"batch_id": "broken-001", "repos": [', encoding="utf-8")
    with pytest.raises(ValueError, match="损坏或无法解析"):
        undo_batch(batch_id="broken-001", batches_dir=batches_dir)

    # 原子写无残留 .tmp 文件
    root = tmp_path / "workspace"
    root.mkdir()
    _make_local_repo(root, "r1", license_kind="mit")
    res = execute_local_batch(root, dry_run=False, batches_dir=batches_dir)
    assert res.manifest_path is not None and res.manifest_path.is_file()
    assert list(batches_dir.glob("*.tmp")) == []


def test_p0_2_github_contributors_anon_pagination_and_zero_humans() -> None:
    calls: list[str] = []

    def fake_get(url: str, timeout: float) -> Any:
        calls.append(url)
        if "/anon-multi/contributors" in url:
            if url.endswith("page=1"):
                return [{"login": "alice", "type": "User"}] * 100
            if url.endswith("page=2"):
                return [{"type": "Anonymous", "name": "Ghost", "email": "ghost@example.com"}]
            return []
        if "/zero-human/contributors" in url:
            return [{"login": "dependabot[bot]", "type": "Bot"}]
        return []

    entry_anon = classify_github_repo(_gh_repo_meta("alice", "anon-multi"), http_get_json=fake_get)
    assert entry_anon.light == LIGHT_RED
    assert any("anon=1" in u for u in calls)
    assert any("page=2" in u for u in calls)

    entry_zero = classify_github_repo(_gh_repo_meta("alice", "zero-human"), http_get_json=fake_get)
    assert entry_zero.light == LIGHT_YELLOW
    assert any("0 humans" in r for r in entry_zero.reasons)


def test_p0_2_github_batch_local_scan_blocks_multi_contributor_without_push(tmp_path: Path) -> None:
    batches_dir = tmp_path / "batches"
    pushed: list[list[str]] = []

    def fake_get(url: str, timeout: float) -> Any:
        if "/users/alice/repos" in url:
            return [_gh_repo_meta("alice", "sneaky")]
        if "/contributors" in url:
            # 模拟 API 漏报匿名/Co-authored-by，只看到 alice 一人
            return [{"login": "alice", "type": "User"}]
        return {}

    def fake_git(args: list[str], *, cwd: Path | None = None, token: str | None = None) -> subprocess.CompletedProcess[str]:
        if args[0] == "clone":
            dest = Path(args[-1])
            dest.mkdir(parents=True, exist_ok=True)
            _git(dest, "init")
            _commit(dest, "LICENSE", get_template("mit").render_license("Copyright (c) 2024 Alice"), "init")
            _commit(
                dest,
                "pair.py",
                "x=1\n",
                "feat: pair\n\nCo-authored-by: Bob <bob@example.com>",
            )
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args[0] == "push":
            pushed.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    res = execute_github_batch(
        "alice",
        dry_run=False,
        token="tok_test",
        http_get_json=fake_get,
        git_runner=fake_git,
        batches_dir=batches_dir,
    )
    assert pushed == []
    assert res.records[0].status == "failed"
    assert "复核拦截" in (res.records[0].error or "")


def test_p1_3_local_fork_yellow_when_origin_present(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    repo = _make_local_repo(root, "with-origin", license_kind="mit")
    _git(repo, "remote", "add", "origin", "https://github.com/alice/with-origin.git")

    def offline(url: str, timeout: float) -> Any:
        raise OSError("offline")

    entry = batch_mod.classify_local_repo(repo, http_get_json=offline)
    assert entry.light == LIGHT_YELLOW


def test_p1_5_run_git_env_and_redact_token(monkeypatch: pytest.MonkeyPatch) -> None:
    import base64

    secret = "ghp_SECRET_ABC_987"
    basic = base64.b64encode(f"x-access-token:{secret}".encode("utf-8")).decode("ascii")
    assert secret not in batch_mod.redact_token(f"err {secret} hdr {basic}", secret)
    assert basic not in batch_mod.redact_token(f"err {secret} hdr {basic}", secret)

    captured_env: dict[str, str] = {}

    def fake_run(cmd: list[str], *, cwd: Any = None, env: dict[str, str] | None = None, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if env:
            captured_env.update(env)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("GIT_CURL_VERBOSE", "1")
    monkeypatch.setenv("GIT_TRACE_CURL", "1")
    monkeypatch.setenv("GIT_TRACE_CURL_NO_DATA", "1")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.autocrlf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
    monkeypatch.setattr(subprocess, "run", fake_run)

    batch_mod.run_git_command(["status"], token=secret)
    assert "GIT_CURL_VERBOSE" not in captured_env
    assert "GIT_TRACE_CURL" not in captured_env
    assert "GIT_TRACE_CURL_NO_DATA" not in captured_env
    assert captured_env["GIT_CONFIG_COUNT"] == "2"
    assert captured_env["GIT_CONFIG_KEY_0"] == "core.autocrlf"
    assert captured_env["GIT_CONFIG_KEY_1"] == "http.https://github.com/.extraheader"


def test_p1_6_undo_unclosed_anchor_head_mismatch_missing_key_undone_at_and_had_readme(tmp_path: Path) -> None:
    batches_dir = tmp_path / "batches"
    batches_dir.mkdir()
    secret = "tok_undo"

    # 1. 路径穿越校验
    with pytest.raises(ValueError, match="非法的 batch ID"):
        undo_batch(batch_id="../outside", batches_dir=batches_dir)

    # 2. 远程 HEAD 不一致时跳过
    m_head = batches_dir / "b-head.json"
    m_head.write_text(
        json.dumps(
            {
                "version": 1,
                "batch_id": "b-head",
                "mode": "github",
                "repos": [
                    {
                        "name": "alice/demo",
                        "mode": "github",
                        "status": "switched",
                        "owner": "alice",
                        "repo": "demo",
                        "branch": "main",
                        "commit": "aaa111",
                        "original_license": "MIT",
                        "original_notice": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    def git_wrong_head(args: list[str], *, cwd: Path | None = None, token: str | None = None) -> subprocess.CompletedProcess[str]:
        if args[0] == "clone":
            Path(args[-1]).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args[0] == "rev-parse":
            return subprocess.CompletedProcess(args, 0, stdout="bbb222\n", stderr="")
        raise AssertionError(f"unexpected git cmd: {args}")

    res_head = undo_batch(batch_id="b-head", token=secret, git_runner=git_wrong_head, batches_dir=batches_dir)
    assert res_head.items[0].status == "skipped"
    assert "不一致" in res_head.items[0].detail

    # 3. 缺 original_license 键不删 LICENSE + 未闭合锚点不删 README + had_readme=False 剥离为空则删
    m_safe = batches_dir / "b-safe.json"
    m_safe.write_text(
        json.dumps(
            {
                "version": 1,
                "batch_id": "b-safe",
                "mode": "github",
                "repos": [
                    {
                        "name": "alice/safe",
                        "mode": "github",
                        "status": "switched",
                        "owner": "alice",
                        "repo": "safe",
                        "branch": "main",
                        "commit": "ccc333",
                        # 故意缺失 original_license 键
                        "original_notice": None,
                        "had_readme": False,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    remote_state: dict[str, str] = {
        "LICENSE": "KEEP ME",
        "NOTICE": "REMOVE ME",
        "README.md": f"{BADGE_START}\n![License](https://img.shields.io/badge/x-y-z.svg)\n",  # 未闭合
    }

    def git_safe(args: list[str], *, cwd: Path | None = None, token: str | None = None) -> subprocess.CompletedProcess[str]:
        if args[0] == "clone":
            dest = Path(args[-1])
            dest.mkdir(parents=True, exist_ok=True)
            for k, v in remote_state.items():
                (dest / k).write_text(v, encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args[0] == "rev-parse":
            return subprocess.CompletedProcess(args, 0, stdout="ccc333\n", stderr="")
        if args[0] == "push" and cwd is not None:
            remote_state.clear()
            for fname in ("LICENSE", "NOTICE", "README.md", "robots.txt"):
                p = cwd / fname
                if p.is_file():
                    remote_state[fname] = p.read_text(encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    # --dry-run 不修改远端也不写 undone_at
    res_dry = undo_batch(batch_id="b-safe", token=secret, git_runner=git_safe, batches_dir=batches_dir, dry_run=True)
    assert res_dry.items[0].status == "skipped"
    assert "DRY RUN" in res_dry.items[0].detail
    assert "undone_at" not in json.loads(m_safe.read_text(encoding="utf-8"))

    res_safe = undo_batch(batch_id="b-safe", token=secret, git_runner=git_safe, batches_dir=batches_dir)
    assert res_safe.items[0].status == "reverted"
    assert remote_state["LICENSE"] == "KEEP ME"
    assert "NOTICE" not in remote_state
    assert BADGE_START in remote_state["README.md"]  # 未闭合被跳过，未被误删
    assert "undone_at" in json.loads(m_safe.read_text(encoding="utf-8"))

    # 重复撤回被 undone_at 拦截
    res_dup = undo_batch(batch_id="b-safe", token=secret, git_runner=git_safe, batches_dir=batches_dir)
    assert res_dup.items[0].status == "skipped"
    assert "已于" in res_dup.items[0].detail


def test_p2_noassertion_license_decode_and_webflow_committer(tmp_path: Path) -> None:
    import base64

    mit_b64 = base64.b64encode(get_template("mit").render_license("Copyright (c) 2024 A").encode()).decode()
    mitnc_b64 = base64.b64encode(get_template("mitnc").render_license("Copyright (c) 2024 A").encode()).decode()
    other_b64 = base64.b64encode(b"Custom Proprietary License\n").decode()

    def fake_get(url: str, timeout: float) -> Any:
        if "/noassert-mit/license" in url:
            return {"content": mit_b64}
        if "/noassert-mitnc/license" in url:
            return {"content": mitnc_b64}
        if "/noassert-other/license" in url:
            return {"content": other_b64}
        if "/contributors" in url:
            return [{"login": "alice", "type": "User"}]
        return {}

    assert classify_github_repo(_gh_repo_meta("alice", "noassert-mit", spdx_id="NOASSERTION"), http_get_json=fake_get).light == LIGHT_GREEN
    assert classify_github_repo(_gh_repo_meta("alice", "noassert-mitnc", spdx_id="NOASSERTION"), http_get_json=fake_get).light == LIGHT_YELLOW
    assert classify_github_repo(_gh_repo_meta("alice", "noassert-other", spdx_id="NOASSERTION"), http_get_json=fake_get).light == LIGHT_RED

    # web-flow / noreply@github.com 仅 committer 时不算 bot
    repo = tmp_path / "wf"
    repo.mkdir()
    _git(repo, "init")
    (repo / "README.md").write_text("# hi\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(
        repo,
        "commit",
        "-m",
        "web merge",
        env={
            "GIT_AUTHOR_NAME": "Alice",
            "GIT_AUTHOR_EMAIL": "alice@example.com",
            "GIT_COMMITTER_NAME": "GitHub",
            "GIT_COMMITTER_EMAIL": "noreply@github.com",
        },
    )
    assert batch_mod.has_bot_commits(repo) is False
