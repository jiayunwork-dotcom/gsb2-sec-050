"""批量导出与离线重算。

导出包内嵌所 pin 版本的完整快照（事件 + 该版校准）和每对事件的比较结果。
复核员离开原库后，仅凭导出文件即可重建引擎、重算每一对的时间差界，
并与包内结果逐字段比对。
"""

from __future__ import annotations

from typing import Any, Iterable

from .compare import compare_events
from .engine import Solver
from .models import Calibration, Event, ValidationError

EXPORT_FORMAT = "forensic-timeline-export/1"


def build_export(
    loaded: "LoadedVersionLike",
    pairs: Iterable[tuple[str, str]],
) -> dict[str, Any]:
    """基于某个已固定版本构造导出包。

    后续即便库中 HEAD 被更正，导出包仍写明当时使用的版本号与校准内容。
    """
    pair_list = list(pairs)
    results = []
    for event1_id, event2_id in pair_list:
        results.append(loaded.compare(event1_id, event2_id))

    return {
        "export_format": EXPORT_FORMAT,
        "pinned_version": loaded.version,
        "note": loaded.note,
        "time_unit": "integer_milliseconds",
        "clock_model": "真实时间 = 本地时间 + 设备固定偏移",
        "snapshot": loaded.snapshot_dict(),
        "pairs": [{"event1_id": a, "event2_id": b} for a, b in pair_list],
        "results": results,
    }


def recalc_export(export: dict[str, Any]) -> list[dict[str, Any]]:
    """只用导出包内嵌的数据重算全部事件对，不访问原库。"""
    if not isinstance(export, dict) or export.get("export_format") != EXPORT_FORMAT:
        raise ValidationError("不是本工具生成的导出包（export_format 不匹配）")

    snapshot = export.get("snapshot")
    if not isinstance(snapshot, dict):
        raise ValidationError("导出包缺少 snapshot")
    events = {e["id"]: Event.from_dict(e) for e in snapshot.get("events", [])}
    calibrations = [Calibration.from_dict(c) for c in snapshot.get("calibrations", [])]
    solver = Solver(calibrations)
    solver.check_feasible()

    recalculated = []
    for pair in export.get("pairs", []):
        a = pair["event1_id"]
        b = pair["event2_id"]
        if a not in events or b not in events:
            raise ValidationError(f"导出包内事件缺失: {a} / {b}")
        recalculated.append(compare_events(events[a], events[b], solver))
    return recalculated


def verify_export(export: dict[str, Any]) -> dict[str, Any]:
    """离线重算并与包内结果比对，返回核对报告。"""
    recalculated = recalc_export(export)
    stored = export.get("results", [])
    if len(recalculated) != len(stored):
        raise ValidationError("导出包结果数量与事件对数量不一致")

    mismatches = []
    for index, (got, want) in enumerate(zip(recalculated, stored)):
        if got != want:
            mismatches.append({"index": index, "stored": want, "recalculated": got})

    return {
        "pinned_version": export.get("pinned_version"),
        "pair_count": len(recalculated),
        "ok": not mismatches,
        "mismatches": mismatches,
    }
