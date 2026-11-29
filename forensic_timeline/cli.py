"""命令行入口。

用法示例见 README。所有输入输出均为 JSON，时间单位整数毫秒。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .export import build_export, verify_export
from .models import ConflictError, ValidationError
from .store import Store


def _load_json_arg(value: str) -> Any:
    """``@path`` 表示读文件，否则把参数本身当 JSON 文本；``-`` 表示标准输入。"""
    if value == "-":
        return json.loads(sys.stdin.read())
    if value.startswith("@"):
        with open(value[1:], "r", encoding="utf-8") as fh:
            return json.load(fh)
    return json.loads(value)


def _print_json(payload: Any) -> None:
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _resolve_version(raw: str | None) -> int | None:
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ValidationError(f"版本号必须是整数: {raw}") from exc


def cmd_init(args: argparse.Namespace) -> int:
    store = Store(args.case_dir)
    store.init()
    _print_json({"ok": True, "case_dir": str(store.path), "head_version": store.head_version()})
    return 0


def cmd_commit(args: argparse.Namespace) -> int:
    spec = _load_json_arg(args.spec)
    store = Store(args.case_dir)
    version = store.commit(spec, note=args.note or "")
    _print_json({"ok": True, "committed_version": version, "head_version": store.head_version()})
    return 0


def cmd_versions(args: argparse.Namespace) -> int:
    store = Store(args.case_dir)
    _print_json({"head_version": store.head_version(), "versions": store.versions()})
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    store = Store(args.case_dir)
    snapshot = store.load_snapshot(_resolve_version(args.version))
    _print_json(snapshot)
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    store = Store(args.case_dir)
    loaded = store.load_version(_resolve_version(args.version))
    result = loaded.compare(args.event1, args.event2)
    _print_json(
        {
            "version": loaded.version,
            "event1_id": result["event1_id"],
            "event2_id": result["event2_id"],
            "status": result["status"],
            "status_label": result["status_label"],
            "local_diff_ms": result["local_diff_ms"],
            "lower_ms": result["lower_ms"],
            "upper_ms": result["upper_ms"],
            "cross_device": result["cross_device"],
            "lower_calibration_ids": result["lower_calibration_ids"],
            "upper_calibration_ids": result["upper_calibration_ids"],
        }
    )
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    payload = _load_json_arg(args.pairs)
    if not isinstance(payload, list):
        raise ValidationError("批量导出的参数必须是 [[event1, event2], ...] 数组")
    pairs: list[tuple[str, str]] = []
    for item in payload:
        if not isinstance(item, list) or len(item) != 2 or not all(isinstance(x, str) for x in item):
            raise ValidationError(f"事件对格式应为 [event1_id, event2_id]: {item!r}")
        pairs.append((item[0], item[1]))

    hypotheses = list(args.hypothesis or [])
    if args.hypotheses:
        extra = _load_json_arg(args.hypotheses)
        if not isinstance(extra, list) or not all(isinstance(x, str) for x in extra):
            raise ValidationError("--hypotheses 必须是假设名称数组")
        hypotheses.extend(extra)

    store = Store(args.case_dir)
    # 默认在“开始时”选当时最新版；显式指定则 pin 旧版。
    pinned = store.head_version() if args.version is None else _resolve_version(args.version)
    loaded = store.load_version(pinned)
    export = build_export(loaded, pairs, hypotheses)

    if args.output:
        Path(args.output).write_text(
            json.dumps(export, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        _print_json(
            {
                "ok": True,
                "pinned_version": pinned,
                "output": args.output,
                "pair_count": len(pairs),
                "hypothesis_count": len(hypotheses),
            }
        )
    else:
        _print_json(export)
    return 0


def cmd_hypothesis(args: argparse.Namespace) -> int:
    store = Store(args.case_dir)
    loaded = store.load_version(_resolve_version(args.version))
    result = loaded.evaluate_hypothesis(args.name)
    result = {"version": loaded.version, **result}
    _print_json(result)
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    with open(args.export_file, "r", encoding="utf-8") as fh:
        export = json.load(fh)
    report = verify_export(export)
    _print_json(report)
    return 0 if report["ok"] else 1


def cmd_demo(args: argparse.Namespace) -> int:
    from .demo import run_demo

    report = run_demo(Path(args.case_dir))
    _print_json(report)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="forensic-timeline",
        description="本机取证时间线：校准版本化、事件真实时间差最紧界推理",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="初始化案卷目录")
    p.add_argument("case_dir")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("commit", help="原子提交一批事件/校准变更")
    p.add_argument("case_dir")
    p.add_argument("spec", help="JSON 文本、@文件路径 或 -（标准输入）")
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_commit)

    p = sub.add_parser("versions", help="列出全部版本与 HEAD")
    p.add_argument("case_dir")
    p.set_defaults(func=cmd_versions)

    p = sub.add_parser("show", help="查看某版完整快照（默认 HEAD）")
    p.add_argument("case_dir")
    p.add_argument("--version", default=None)
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("compare", help="比较两条事件的真实时间差界")
    p.add_argument("case_dir")
    p.add_argument("event1")
    p.add_argument("event2")
    p.add_argument("--version", default=None, help="不指定则用当前最新版")
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("export", help="批量导出自含式 JSON（可离线重算）")
    p.add_argument("case_dir")
    p.add_argument("pairs", help="事件对数组，JSON 文本、@文件 或 -")
    p.add_argument("--version", default=None, help="pin 住某一版，默认开始时的 HEAD")
    p.add_argument(
        "--hypothesis",
        action="append",
        default=None,
        metavar="NAME",
        help="同时导出该版的这条假设（可重复）",
    )
    p.add_argument(
        "--hypotheses",
        default=None,
        help="同时导出的假设名称数组，JSON 文本、@文件 或 -",
    )
    p.add_argument("--output", default=None)
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("hypothesis", help="按名称判定一条假设（默认最新版）")
    p.add_argument("case_dir")
    p.add_argument("name")
    p.add_argument("--version", default=None, help="不指定则用查询开始时的最新版")
    p.set_defaults(func=cmd_hypothesis)

    p = sub.add_parser("verify", help="读取导出包并离线重算核对")
    p.add_argument("export_file")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("demo", help="在临时案卷里端到端演示（含校准更正）")
    p.add_argument("case_dir")
    p.set_defaults(func=cmd_demo)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ConflictError as exc:
        _print_json({"ok": False, "error": "conflict", "message": str(exc), "conflict_calibration_ids": exc.calibration_ids})
        return 2
    except (ValidationError, FileNotFoundError, json.JSONDecodeError) as exc:
        _print_json({"ok": False, "error": "invalid_input", "message": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
