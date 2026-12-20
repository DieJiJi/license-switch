"""Command-line interface for license-switch."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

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

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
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


if __name__ == "__main__":
    raise SystemExit(main())
