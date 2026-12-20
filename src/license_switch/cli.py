"""Command-line interface for license-switch."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

from .batch import (
    BatchEntry,
    classify_github_repo,
    classify_local_repo,
    execute_github_batch,
    execute_local_batch,
    get_github_token,
    list_github_repos,
    make_github_http_get_json,
    redact_token,
    scan_local_repos,
    undo_batch,
)
from .core import (
    LEGAL_WARNINGS,
    AuditReport,
    audit_repo,
    revert_license,
    switch_license,
)
from .templates import list_templates

_STATUS_LABEL = {
    "green": "[绿灯]",
    "yellow": "[黄灯]",
    "red": "[红灯]",
}


def _print_report(report: AuditReport, out=None) -> None:
    if out is None:
        out = sys.stdout
    print(f"目标路径: {report.path}", file=out)
    print(f"当前协议: {report.current_license}", file=out)
    print(f"版权行:   {report.copyright_line}", file=out)
    c_label = _STATUS_LABEL.get(report.contributor_status, "[未知]")
    print(f"贡献者:   {c_label} {report.contributor_message}", file=out)
    if len(report.contributors) > 1:
        for contributor in report.contributors:
            print(f"  - {contributor.display()}", file=out)
    f_label = _STATUS_LABEL.get(report.fork.status, "[未知]")
    print(f"Fork检测: {f_label} {report.fork.message}", file=out)
    if report.metadata_hints:
        print("包元数据 license 字段（仅提示，绝不自动改写）:", file=out)
        for filename, value in report.metadata_hints.items():
            print(f"  - {filename}: {value}", file=out)
    else:
        print("包元数据: 未发现 pyproject.toml / package.json / Cargo.toml 的 license 字段", file=out)


def _print_batch_table(entries: list[BatchEntry], out=None) -> None:
    if out is None:
        out = sys.stdout
    if not entries:
        print("（未发现任何仓库）", file=out)
        return
    name_width = max(len("仓库"), max(len(e.name) for e in entries))
    print(f"{'仓库'.ljust(name_width)}  状态    原因", file=out)
    print(f"{'-' * name_width}  ------  ----", file=out)
    for entry in entries:
        label = _STATUS_LABEL.get(entry.light, "[未知]")
        reason = "；".join(entry.reasons) if entry.reasons else "-"
        print(f"{entry.name.ljust(name_width)}  {label}  {reason}", file=out)
    green_cnt = sum(1 for e in entries if e.light == "green")
    yellow_cnt = sum(1 for e in entries if e.light == "yellow")
    red_cnt = sum(1 for e in entries if e.light == "red")
    print(f"\n汇总：绿灯 {green_cnt}，黄灯 {yellow_cnt}（人工确认默认跳过），红灯 {red_cnt}（强制跳过）", file=out)


def _print_warnings(out=None) -> None:
    if out is None:
        out = sys.stdout
    print("", file=out)
    for line in LEGAL_WARNINGS:
        print(line, file=out)


def build_parser() -> argparse.ArgumentParser:
    template_keys = [t.key for t in list_templates()]
    parser = argparse.ArgumentParser(
        prog="license-switch",
        description="开源协议安全切换与体检 CLI（纯标准库，零依赖）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="对仓库执行协议切换前体检")
    p_check.add_argument("path", nargs="?", default=".", help="仓库路径（默认当前目录）")

    p_switch = sub.add_parser("switch", help="切换仓库开源协议（默认含前置体检与备份）")
    p_switch.add_argument("target", choices=template_keys, help="目标协议预设")
    p_switch.add_argument("path", nargs="?", default=".", help="仓库路径（默认当前目录）")
    p_switch.add_argument("--dry-run", action="store_true", help="仅预览 diff，不落盘不建备份")
    p_switch.add_argument("--force", action="store_true", help="忽略多人红灯拦截并继续切换")
    p_switch.add_argument("--yes", action="store_true", help="非交互确认（跳过提示直接执行）")

    p_revert = sub.add_parser("revert", help="从快照备份无损恢复并删除快照目录")
    p_revert.add_argument("path", nargs="?", default=".", help="仓库路径（默认当前目录）")

    p_batch = sub.add_parser("batch", help="批量体检并切换仓库协议为 MITNC")
    src_group = p_batch.add_mutually_exclusive_group(required=True)
    src_group.add_argument(
        "--github",
        nargs="?",
        const="",
        default=None,
        metavar="USERNAME",
        help="GitHub 用户名（省略时需设置环境变量 GITHUB_TOKEN）",
    )
    src_group.add_argument(
        "--local",
        metavar="DIR",
        help="扫描指定目录下一级 git 仓库",
    )
    p_batch.add_argument("-y", "--yes", action="store_true", help="跳过交互确认，直接执行绿灯仓库")
    p_batch.add_argument("--dry-run", action="store_true", help="仅预览体检结果，绝不写入或推送")

    p_undo = sub.add_parser("undo", help="批量撤回最近一次或指定的 batch 执行")
    p_undo.add_argument("--batch", metavar="ID", default=None, help="指定要撤回的 batch ID")
    p_undo.add_argument("--dry-run", action="store_true", help="仅预览撤回计划，不修改文件或推送")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "batch":
        return _handle_batch(args)

    if args.command == "undo":
        return _handle_undo(args)

    target_path = Path(args.path)

    if args.command == "check":
        report = audit_repo(target_path)
        _print_report(report)
        return 1 if report.blocked_for_switch else 0

    if args.command == "switch":
        try:
            result = switch_license(
                target_path,
                args.target,
                dry_run=args.dry_run,
                force=args.force,
            )
        except PermissionError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            _print_warnings(out=sys.stderr)
            return 2
        except ValueError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 1

        _print_report(result.report)
        print("", file=sys.stdout)
        changed = [ch for ch in result.changes if ch.changed]
        if args.dry_run:
            print("=== DRY RUN 预览（未落盘、未创建备份）===", file=sys.stdout)
            if not changed:
                print("（无文件变更）", file=sys.stdout)
            else:
                for ch in changed:
                    diff = ch.unified_diff()
                    if diff:
                        print(diff, end="" if diff.endswith("\n") else "\n", file=sys.stdout)
        else:
            if not changed:
                print("无文件变更，仍已记录快照备份。", file=sys.stdout)
            else:
                print("已写入以下变更：", file=sys.stdout)
                for ch in changed:
                    print(f"  - {ch.rel_path}", file=sys.stdout)
            if result.backup_dir is not None:
                print(f"快照备份位置: {result.backup_dir}", file=sys.stdout)
            print("（不会自动执行 git commit / git push，也不会修改包元数据或生成 CLAUDE.md）", file=sys.stdout)

        _print_warnings(out=sys.stdout)
        print(f"\n建议 commit message:\n  {result.suggested_commit_message}", file=sys.stdout)
        return 0

    if args.command == "revert":
        try:
            restored = revert_license(target_path)
        except (FileNotFoundError, ValueError) as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 1

        print("已完成回滚并删除快照目录:", file=sys.stdout)
        for item in restored:
            print(f"  - {item}", file=sys.stdout)
        return 0

    parser.print_help()
    return 1


def _handle_batch(args: argparse.Namespace) -> int:
    dry_run = bool(args.dry_run)
    degraded_non_tty = False
    if not dry_run and not args.yes and (sys.stdin is None or not sys.stdin.isatty()):
        dry_run = True
        degraded_non_tty = True

    if args.local is not None:
        root_dir = Path(args.local)
        try:
            repo_paths = scan_local_repos(root_dir)
        except ValueError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 1

        local_token = get_github_token()
        local_getter = make_github_http_get_json(local_token) if local_token else None
        entries = [
            classify_local_repo(p, http_get_json=local_getter, token=local_token)
            for p in repo_paths
        ]
        _print_batch_table(entries)

        if degraded_non_tty:
            print("\n提示: 当前为非交互终端（非 TTY）且未指定 -y/--yes，已自动降级为 --dry-run（不写入）。", file=sys.stdout)
            return 0
        if dry_run:
            print("\n=== DRY RUN 预览（未写入任何文件）===", file=sys.stdout)
            return 0

        green_entries = [e for e in entries if e.light == "green"]
        if not green_entries:
            print("\n无绿灯仓库需要执行（黄灯需人工确认，红灯强制跳过）。", file=sys.stdout)
            return 0

        if not args.yes:
            try:
                ans = input(f"\n是否对以上 {len(green_entries)} 个绿灯仓库执行切换到 mitnc？[y/N] ").strip().lower()
            except EOFError:
                print("\n已取消执行（未写入任何文件）。", file=sys.stdout)
                return 0
            if ans != "y":
                print("已取消执行（未写入任何文件）。", file=sys.stdout)
                return 0

        result = execute_local_batch(
            root_dir,
            dry_run=False,
            entries=entries,
            http_get_json=local_getter,
            token=local_token,
        )
        switched = [r for r in result.records if r.status == "switched"]
        failed = [r for r in result.records if r.status == "failed"]
        print(f"\n执行完成：成功 {len(switched)}，失败 {len(failed)}，跳过 {len(result.records) - len(switched) - len(failed)}", file=sys.stdout)
        for r in failed:
            print(f"  [失败] {r.name}: {redact_token(str(r.error or ''), local_token)}", file=sys.stderr)
        if result.manifest_path is not None:
            print(f"Batch ID: {result.batch_id}", file=sys.stdout)
            print(f"Manifest: {result.manifest_path}", file=sys.stdout)
        print("（本地模式不会自动执行 git commit / git push）", file=sys.stdout)
        _print_warnings(out=sys.stdout)
        return 1 if failed else 0

    # GitHub 模式
    username = args.github.strip() if args.github else None
    token = get_github_token()
    getter = make_github_http_get_json(token)

    try:
        resolved_user, repo_list = list_github_repos(username, token=token, http_get_json=getter)
    except ValueError as exc:
        print(f"错误: {redact_token(str(exc), token)}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"错误: 获取 GitHub 仓库列表失败：{redact_token(str(exc), token)}", file=sys.stderr)
        return 1

    print(f"GitHub 用户: {resolved_user}（共 {len(repo_list)} 个仓库）", file=sys.stdout)
    entries = [classify_github_repo(meta, http_get_json=getter, token=token) for meta in repo_list]
    _print_batch_table(entries)

    if degraded_non_tty:
        print("\n提示: 当前为非交互终端（非 TTY）且未指定 -y/--yes，已自动降级为 --dry-run（不克隆、不推送）。", file=sys.stdout)
        return 0
    if dry_run:
        print("\n=== DRY RUN 预览（未克隆、未推送）===", file=sys.stdout)
        return 0
    if not token:
        print("\n错误: 未检测到环境变量 GITHUB_TOKEN，GitHub 模式仅执行体检，无法克隆推送。", file=sys.stderr)
        return 1

    green_entries = [e for e in entries if e.light == "green"]
    if not green_entries:
        print("\n无绿灯仓库需要执行（黄灯需人工确认，红灯强制跳过）。", file=sys.stdout)
        return 0

    if not args.yes:
        try:
            ans = input(
                f"\n是否对以上 {len(green_entries)} 个绿灯仓库克隆、切 mitnc、commit 并直推默认分支？[y/N] "
            ).strip().lower()
        except EOFError:
            print("\n已取消执行。", file=sys.stdout)
            return 0
        if ans != "y":
            print("已取消执行。", file=sys.stdout)
            return 0

    result = execute_github_batch(
        resolved_user,
        dry_run=False,
        token=token,
        http_get_json=getter,
        entries=entries,
    )
    switched = [r for r in result.records if r.status == "switched"]
    failed = [r for r in result.records if r.status == "failed"]
    print(f"\n执行完成：成功 {len(switched)}，失败 {len(failed)}，跳过 {len(result.records) - len(switched) - len(failed)}", file=sys.stdout)
    for r in failed:
        print(f"  [失败] {r.name}: {r.error}", file=sys.stderr)
    if result.manifest_path is not None:
        print(f"Batch ID: {result.batch_id}", file=sys.stdout)
        print(f"Manifest: {result.manifest_path}", file=sys.stdout)
    _print_warnings(out=sys.stdout)
    return 1 if failed else 0


def _handle_undo(args: argparse.Namespace) -> int:
    token = get_github_token()
    try:
        res = undo_batch(batch_id=args.batch, token=token, dry_run=bool(args.dry_run))
    except (FileNotFoundError, ValueError) as exc:
        print(f"错误: {redact_token(str(exc), token)}", file=sys.stderr)
        return 1

    print(f"已处理 batch 撤回：{res.batch_id}（模式：{res.mode}）", file=sys.stdout)
    failed = 0
    for item in res.items:
        detail = redact_token(item.detail, token)
        if item.status == "reverted":
            print(f"  [已撤回] {item.name}: {detail}", file=sys.stdout)
        elif item.status == "skipped":
            print(f"  [跳过]   {item.name}: {detail}", file=sys.stdout)
        else:
            failed += 1
            print(f"  [失败]   {item.name}: {detail}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
