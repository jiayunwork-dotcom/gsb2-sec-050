"""批量导出与离线重算。

导出包内嵌所 pin 版本的完整快照（事件 + 该版校准 + 该版假设）和每对事件的
比较结果。若同时导出假设，还内嵌每条假设的结论与见证。复核员离开原库后，
仅凭导出文件即可重建引擎、重算每一对的时间差界与每条假设的结论，并逐份
复核见证是否与包内校准相容。

没有假设时导出格式与旧版一致（``forensic-timeline-export/1``）；带假设的
导出使用 ``forensic-timeline-export/2``，旧包仍可照常复核。
"""

from __future__ import annotations

from typing import Any, Iterable

from .compare import compare_events
from .engine import Solver
from .hypothesis import (
    DOES_NOT_HOLD,
    evaluate_hypothesis,
    validate_failing_witness,
    validate_satisfying_witness,
)
from .models import Calibration, Event, Hypothesis, ValidationError

EXPORT_FORMAT_V1 = "forensic-timeline-export/1"
EXPORT_FORMAT_V2 = "forensic-timeline-export/2"
EXPORT_FORMATS = {EXPORT_FORMAT_V1, EXPORT_FORMAT_V2}
# 兼容旧引用名。
EXPORT_FORMAT = EXPORT_FORMAT_V1


def build_export(
    loaded: "LoadedVersionLike",
    pairs: Iterable[tuple[str, str]],
    hypotheses: Iterable[str] = (),
) -> dict[str, Any]:
    """基于某个已固定版本构造导出包。

    后续即便库中 HEAD 被更正，导出包仍写明当时使用的版本号与校准内容。
    ``hypotheses`` 为要一并导出的假设名称（按名称查该版，缺省不导出）。
    """
    pair_list = list(pairs)
    results = []
    for event1_id, event2_id in pair_list:
        results.append(loaded.compare(event1_id, event2_id))

    hypothesis_names = list(hypotheses)
    hypothesis_results = []
    for name in hypothesis_names:
        hypothesis_results.append(loaded.evaluate_hypothesis(name))

    export: dict[str, Any] = {
        "export_format": EXPORT_FORMAT_V2 if hypothesis_names else EXPORT_FORMAT_V1,
        "pinned_version": loaded.version,
        "note": loaded.note,
        "time_unit": "integer_milliseconds",
        "clock_model": "真实时间 = 本地时间 + 设备固定偏移",
        "snapshot": loaded.snapshot_dict(),
        "pairs": [{"event1_id": a, "event2_id": b} for a, b in pair_list],
        "results": results,
    }
    if hypothesis_names:
        export["hypotheses"] = hypothesis_names
        export["hypothesis_results"] = hypothesis_results
    return export


def _check_export(export: dict[str, Any]) -> None:
    if not isinstance(export, dict) or export.get("export_format") not in EXPORT_FORMATS:
        raise ValidationError("不是本工具生成的导出包（export_format 不匹配）")


def _snapshot_parts(
    export: dict[str, Any],
) -> tuple[dict[str, Event], list[Calibration], dict[str, Hypothesis]]:
    snapshot = export.get("snapshot")
    if not isinstance(snapshot, dict):
        raise ValidationError("导出包缺少 snapshot")
    events = {e["id"]: Event.from_dict(e) for e in snapshot.get("events", [])}
    calibrations = [Calibration.from_dict(c) for c in snapshot.get("calibrations", [])]
    hypotheses = {h["name"]: Hypothesis.from_dict(h) for h in snapshot.get("hypotheses", [])}
    return events, calibrations, hypotheses


def recalc_export(export: dict[str, Any]) -> list[dict[str, Any]]:
    """只用导出包内嵌的数据重算全部事件对，不访问原库。"""
    _check_export(export)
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


def recalc_hypotheses(export: dict[str, Any]) -> list[dict[str, Any]]:
    """只用导出包内嵌的事件、校准与假设重算每条假设结论。"""
    _check_export(export)
    names = export.get("hypotheses", [])
    if not names:
        return []
    events, calibrations, hypotheses = _snapshot_parts(export)
    solver = Solver(calibrations)
    solver.check_feasible()

    recalculated = []
    for name in names:
        if name not in hypotheses:
            raise ValidationError(f"导出包内缺少假设定义: {name}")
        recalculated.append(
            evaluate_hypothesis(hypotheses[name], events, calibrations)
        )
    return recalculated


def _verify_witnesses(
    export: dict[str, Any], recomputed: list[dict[str, Any]]
) -> dict[str, list[str]]:
    """逐份复核包内见证：符合包内校准，且确实支持所声称的结论。"""
    names = export.get("hypotheses", [])
    stored_results = export.get("hypothesis_results", [])
    events, calibrations, hypotheses = _snapshot_parts(export)
    issues: dict[str, list[str]] = {}

    for index, name in enumerate(names):
        errors: list[str] = []
        stored = stored_results[index] if index < len(stored_results) else {}
        status = stored.get("status")
        fresh = recomputed[index] if index < len(recomputed) else {}

        if status != fresh.get("status"):
            # 结论与包内资料不符，见证无从谈起；由结论比对单独报告。
            issues[name] = errors
            continue

        satisfying = stored.get("satisfying_witness")
        failing = stored.get("failing_witness")

        if status == DOES_NOT_HOLD:
            if satisfying is not None:
                errors.append("不成立的结论不应带成立见证")
            if failing is None:
                errors.append("不成立的结论缺少不成立见证")
            else:
                errors.extend(
                    validate_failing_witness(
                        hypotheses[name], failing, events, calibrations
                    )
                )
        else:
            if satisfying is None:
                errors.append("成立类结论缺少成立见证")
            else:
                errors.extend(
                    validate_satisfying_witness(
                        hypotheses[name], satisfying, events, calibrations
                    )
                )
            # 可能成立时必须有不成立见证；必然成立可以没有。
            if status == "possibly_holds" and failing is None:
                errors.append("可能成立的结论缺少不成立见证")
            if failing is not None:
                errors.extend(
                    validate_failing_witness(
                        hypotheses[name], failing, events, calibrations
                    )
                )
        issues[name] = errors
    return issues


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

    recomputed_hypotheses = recalc_hypotheses(export)
    stored_hypotheses = export.get("hypothesis_results", [])
    if len(recomputed_hypotheses) != len(stored_hypotheses):
        raise ValidationError("导出包假设结果数量与假设数量不一致")

    hypothesis_mismatches = []
    for index, (got, want) in enumerate(zip(recomputed_hypotheses, stored_hypotheses)):
        if got.get("status") != want.get("status"):
            hypothesis_mismatches.append(
                {
                    "index": index,
                    "name": want.get("name"),
                    "stored_status": want.get("status"),
                    "recalculated_status": got.get("status"),
                }
            )

    witness_issues = _verify_witnesses(export, recomputed_hypotheses)
    witness_ok = all(not errors for errors in witness_issues.values())

    ok = not mismatches and not hypothesis_mismatches and witness_ok
    report: dict[str, Any] = {
        "pinned_version": export.get("pinned_version"),
        "pair_count": len(recalculated),
        "ok": ok,
        "mismatches": mismatches,
    }
    if export.get("hypotheses"):
        report["hypothesis_count"] = len(recomputed_hypotheses)
        report["hypothesis_mismatches"] = hypothesis_mismatches
        report["witness_issues"] = {
            name: errors for name, errors in witness_issues.items() if errors
        }
    return report
