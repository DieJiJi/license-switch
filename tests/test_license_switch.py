from __future__ import annotations

import json
import os
import subprocess
import urllib.error
from pathlib import Path

import pytest

from license_switch.cli import main as cli_main
from license_switch.core import (
    BACKUP_DIR_NAME,
    MANIFEST_NAME,
    audit_repo,
    check_fork_status,
    revert_license,
    switch_license,
)
from license_switch.templates import (
    BADGE_END,
    BADGE_START,
    ROBOTS_END,
    ROBOTS_START,
    LicenseTemplate,
    get_template,
    register_template,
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
    committer_name: str | None = None,
    committer_email: str | None = None,
) -> None:
    (repo / filename).write_text(content, encoding="utf-8")
    _git(repo, "add", filename)
    env = {
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": committer_name or author_name,
        "GIT_COMMITTER_EMAIL": committer_email or author_email,
    }
    _git(repo, "commit", "-m", message, env=env)


def _init_repo(tmp_path: Path, copyright_line: str = "Copyright (c) 2021-2025 Alice Example") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    mit_text = get_template("mit").render_license(copyright_line)
    _commit(repo, "LICENSE", mit_text, "chore: add LICENSE")
    _commit(repo, "README.md", "# Demo Repo\n\nHello world.\n", "docs: add README")
    return repo


def _fake_not_fork(url: str, timeout: float) -> dict[str, object]:
    return {"fork": False}


def test_single_author_switch_mitnc_and_back_and_revert(tmp_path: Path) -> None:
    original_copyright = "Copyright (c) 2021-2025 Alice Example"
    repo = _init_repo(tmp_path, copyright_line=original_copyright)
    original_license = (repo / "LICENSE").read_text(encoding="utf-8")
    original_readme = (repo / "README.md").read_text(encoding="utf-8")

    result = switch_license(repo, "mitnc", http_get_json=_fake_not_fork)
    assert result.backup_dir == repo / BACKUP_DIR_NAME
    assert (repo / BACKUP_DIR_NAME / MANIFEST_NAME).is_file()
    assert not (repo / "CLAUDE.md").exists()

    new_license = (repo / "LICENSE").read_text(encoding="utf-8")
    assert "MITNC-1.0" in new_license
    assert "the-shop/mitnc" in new_license
    assert original_copyright in new_license

    notice = (repo / "NOTICE").read_text(encoding="utf-8")
    assert "MITNC-1.0" in notice
    assert "Anthropic" in notice

    robots = (repo / "robots.txt").read_text(encoding="utf-8")
    assert ROBOTS_START in robots and ROBOTS_END in robots
    assert "ClaudeBot" in robots
    assert "anthropic-ai" in robots
    assert "Claude-Web" in robots

    readme = (repo / "README.md").read_text(encoding="utf-8")
    assert BADGE_START in readme and BADGE_END in readme

    # 无损回滚并删除快照目录
    revert_license(repo)
    assert not (repo / BACKUP_DIR_NAME).exists()
    assert (repo / "LICENSE").read_text(encoding="utf-8") == original_license
    assert (repo / "README.md").read_text(encoding="utf-8") == original_readme
    assert not (repo / "NOTICE").exists()
    assert not (repo / "robots.txt").exists()

    # 再切 mitnc 后切回 mit：移除 NOTICE / robots 锚点段 / 徽章
    switch_license(repo, "mitnc", http_get_json=_fake_not_fork)
    switch_license(repo, "mit", http_get_json=_fake_not_fork)
    back_license = (repo / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in back_license
    assert original_copyright in back_license
    assert not (repo / "NOTICE").exists()
    assert not (repo / "robots.txt").exists()
    assert BADGE_START not in (repo / "README.md").read_text(encoding="utf-8")


def test_multi_contributor_blocked_unless_force(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit(
        repo,
        "feature.py",
        "print('hi')\n",
        "feat: add feature",
        author_name="Bob",
        author_email="bob@example.com",
    )

    report = audit_repo(repo, http_get_json=_fake_not_fork)
    assert report.contributor_status == "red"
    assert len(report.contributors) == 2

    with pytest.raises(PermissionError):
        switch_license(repo, "mitnc", http_get_json=_fake_not_fork)

    # 显式 --force 可放行
    result = switch_license(repo, "mitnc", force=True, http_get_json=_fake_not_fork)
    assert result.forced is True
    assert "MITNC-1.0" in (repo / "LICENSE").read_text(encoding="utf-8")


def test_co_authored_by_blocked(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit(
        repo,
        "pair.py",
        "x = 1\n",
        "feat: pair work\n\nCo-authored-by: Carol <carol@example.com>",
        author_name="Alice",
        author_email="alice@example.com",
    )

    report = audit_repo(repo, http_get_json=_fake_not_fork)
    assert report.contributor_status == "red"
    assert any(c.email == "carol@example.com" for c in report.contributors)

    with pytest.raises(PermissionError):
        switch_license(repo, "mitnc", http_get_json=_fake_not_fork)


def test_bots_are_filtered_out(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit(
        repo,
        "deps.txt",
        "1\n",
        "chore: bump",
        author_name="dependabot[bot]",
        author_email="49699333+dependabot[bot]@users.noreply.github.com",
    )
    _commit(
        repo,
        "ci.txt",
        "2\n",
        "ci: update",
        author_name="github-actions[bot]",
        author_email="41898282+github-actions[bot]@users.noreply.github.com",
    )
    _commit(
        repo,
        "renovate.txt",
        "3\n",
        "chore: renovate",
        author_name="renovate[bot]",
        author_email="29139614+renovate[bot]@users.noreply.github.com",
    )
    _commit(
        repo,
        "merge.txt",
        "4\n",
        "chore: web-flow",
        author_name="Alice",
        author_email="alice@example.com",
        committer_name="GitHub",
        committer_email="noreply@github.com",
    )

    report = audit_repo(repo, http_get_json=_fake_not_fork)
    assert report.contributor_status == "green"
    assert len(report.contributors) == 1
    assert report.contributors[0].email == "alice@example.com"


def test_mailmap_merges_aliases(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit(
        repo,
        "alias.txt",
        "ok\n",
        "feat: alias commit",
        author_name="Alice Old",
        author_email="alice-old@example.com",
    )
    (repo / ".mailmap").write_text(
        "Alice <alice@example.com> Alice Old <alice-old@example.com>\n",
        encoding="utf-8",
    )
    report = audit_repo(repo, http_get_json=_fake_not_fork)
    assert report.contributor_status == "green"
    assert len(report.contributors) == 1


def test_dry_run_does_not_write_or_backup(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    before_license = (repo / "LICENSE").read_text(encoding="utf-8")
    before_readme = (repo / "README.md").read_text(encoding="utf-8")

    result = switch_license(repo, "mitnc", dry_run=True, http_get_json=_fake_not_fork)
    assert result.dry_run is True
    assert result.backup_dir is None
    assert not (repo / BACKUP_DIR_NAME).exists()
    assert (repo / "LICENSE").read_text(encoding="utf-8") == before_license
    assert (repo / "README.md").read_text(encoding="utf-8") == before_readme
    assert not (repo / "NOTICE").exists()
    assert not (repo / "robots.txt").exists()
    assert any("MITNC-1.0" in ch.unified_diff() for ch in result.changes)


def test_idempotent_badge_and_robots(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "robots.txt").write_text("User-agent: *\nAllow: /\n", encoding="utf-8")

    switch_license(repo, "mitnc", http_get_json=_fake_not_fork)
    readme_once = (repo / "README.md").read_text(encoding="utf-8")
    robots_once = (repo / "robots.txt").read_text(encoding="utf-8")

    switch_license(repo, "mitnc", http_get_json=_fake_not_fork)
    readme_twice = (repo / "README.md").read_text(encoding="utf-8")
    robots_twice = (repo / "robots.txt").read_text(encoding="utf-8")

    assert readme_once == readme_twice
    assert robots_once == robots_twice
    assert readme_twice.count(BADGE_START) == 1
    assert robots_twice.count(ROBOTS_START) == 1
    assert "User-agent: *\nAllow: /\n" in robots_twice


def test_offline_fork_check_warns_yellow(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _git(repo, "remote", "add", "origin", "https://github.com/example/demo.git")

    def _raise_offline(url: str, timeout: float) -> dict[str, object]:
        raise urllib.error.URLError("network down")

    res = check_fork_status(repo, http_get_json=_raise_offline)
    assert res.status == "yellow"
    assert "黄灯" in res.message or "无法联网" in res.message

    _git(repo, "remote", "add", "upstream", "https://github.com/other/demo.git")
    res_upstream = check_fork_status(repo, http_get_json=_raise_offline)
    assert res_upstream.status == "yellow"
    assert res_upstream.has_upstream_remote is True


def test_metadata_hints_are_readonly(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    pyproject = '[project]\nname = "demo"\nlicense = "MIT"\n'
    pkg = json.dumps({"name": "demo", "license": "MIT"})
    cargo = '[package]\nname = "demo"\nlicense = "MIT"\n'
    (repo / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    (repo / "package.json").write_text(pkg, encoding="utf-8")
    (repo / "Cargo.toml").write_text(cargo, encoding="utf-8")

    result = switch_license(repo, "mitnc", http_get_json=_fake_not_fork)
    assert result.report.metadata_hints == {
        "pyproject.toml": "MIT",
        "package.json": "MIT",
        "Cargo.toml": "MIT",
    }
    assert (repo / "pyproject.toml").read_text(encoding="utf-8") == pyproject
    assert (repo / "package.json").read_text(encoding="utf-8") == pkg
    assert (repo / "Cargo.toml").read_text(encoding="utf-8") == cargo


def test_cli_flow_and_warnings(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _init_repo(tmp_path)
    rc_check = cli_main(["check", str(repo)])
    assert rc_check == 0
    out_check = capsys.readouterr().out
    assert "mit" in out_check.lower()

    rc_dry = cli_main(["switch", "mitnc", str(repo), "--dry-run", "--yes"])
    assert rc_dry == 0
    out_dry = capsys.readouterr().out
    assert "法律提示 1/3" in out_dry
    assert "法律提示 2/3" in out_dry
    assert "法律提示 3/3" in out_dry
    assert "chore(license): switch license to LicenseRef-MITNC-1.0" in out_dry
    assert not (repo / BACKUP_DIR_NAME).exists()

    rc_sw = cli_main(["switch", "mitnc", str(repo), "--yes"])
    assert rc_sw == 0
    assert (repo / "NOTICE").is_file()

    rc_rev = cli_main(["revert", str(repo)])
    assert rc_rev == 0
    assert not (repo / "NOTICE").exists()


def test_template_registry_extensible() -> None:
    custom = LicenseTemplate(
        key="custom-test",
        spdx="LicenseRef-Custom",
        name="Custom Test License",
        render_license=lambda c: f"Custom\n{c}\n",
    )
    register_template(custom)
    assert get_template("custom-test").spdx == "LicenseRef-Custom"


def test_license_md_filename_reused_for_switch_and_revert(tmp_path: Path) -> None:
    repo = tmp_path / "repo_md"
    repo.mkdir()
    _git(repo, "init")
    orig_mit = get_template("mit").render_license("Copyright (c) 2024 Alice MD")
    _commit(repo, "LICENSE.md", orig_mit, "chore: add LICENSE.md")
    _commit(repo, "README.md", "# MD Repo\n", "docs: add README")

    res = switch_license(repo, "mitnc", http_get_json=_fake_not_fork)
    assert res.backup_dir is not None
    assert (repo / "LICENSE.md").is_file()
    assert not (repo / "LICENSE").exists()
    assert "MITNC-1.0" in (repo / "LICENSE.md").read_text(encoding="utf-8")

    revert_license(repo)
    assert (repo / "LICENSE.md").read_text(encoding="utf-8") == orig_mit
