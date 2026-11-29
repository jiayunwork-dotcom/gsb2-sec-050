"""端到端演示：在进程内造合成日志与校准，演示校准更正如何改变结论。

场景（整数毫秒）：
- 设备 A 事件 e1 本地时间 1000；设备 B 事件 e2 本地时间 1050。
  本地只差 50ms，复核员不能只凭本地时间定先后。
- 第一版证据 c1 认为 o(B)-o(A) ∈ [-100, -60]，B 明显慢，
  于是 t2-t1 ∈ [-50, -10]，e1 肯定更早。
- 后来发现 c1 取证程序有误，替换为 c2：o(B)-o(A) ∈ [60, 100]，
  t2-t1 ∈ [110, 150]，结论翻转为 e1 肯定更晚。
另演示：同设备无需校准即可比较、跨设备无校准无法定界、
矛盾校准整批拒绝且不留半批、导出 pin 旧版并离线重算。
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from .export import build_export, verify_export
from .models import ConflictError
from .store import Store


def _section(title: str) -> None:
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


def run_demo(case_dir: Path) -> dict[str, Any]:
    """构建临时案卷并跑完整故事，返回结构化报告（同时向终端打印叙述）。"""
    if case_dir.exists():
        shutil.rmtree(case_dir)
    store = Store(case_dir)
    store.init()

    _section("1. 提交合成日志事件（两台设备，本地时间仅差 50ms）")
    events_spec = {
        "add_events": [
            {"id": "e1", "device": "A", "local_ms": 1000},
            {"id": "e2", "device": "B", "local_ms": 1050},
            {"id": "e3", "device": "A", "local_ms": 1000},
            {"id": "e4", "device": "C", "local_ms": 2000},
        ]
    }
    v1 = store.commit(events_spec, note="录入四条合成日志事件")
    print(f"提交成功 -> v{v1}")

    v1_loaded = store.load_version(v1)
    same = v1_loaded.compare("e1", "e3")
    unbounded = v1_loaded.compare("e1", "e4")
    print(f"同设备 e1 vs e3（无任何校准）: {same['status_label']}，差值={same['lower_ms']}ms")
    print(f"跨设备 e1 vs e4（无校准）: {unbounded['status_label']}")

    _section("2. 第一版对时证据 c1：o(B)-o(A) ∈ [-100, -60]（B 偏慢）")
    v2 = store.commit(
        {
            "add_calibrations": [
                {"id": "c1", "device_a": "A", "device_b": "B", "low_ms": -100, "high_ms": -60}
            ],
            "add_hypotheses": [
                {
                    "name": "e1-then-e2",
                    "groups": [["e1"], ["e2"]],
                    "intervals": [[90, 140]],
                }
            ],
        },
        note="初版对时证据 + 事件链假设",
    )
    print(f"提交成功 -> v{v2}")
    before = store.load_version(v2).compare("e1", "e2")
    print(
        f"e1 vs e2 @ v2: {before['status_label']}，"
        f"t2-t1 ∈ [{before['lower_ms']}, {before['upper_ms']}] ms"
    )
    print(f"  上界证书校准: {before['upper_calibration_ids']}；下界证书校准: {before['lower_calibration_ids']}")
    hyp_before = store.load_version(v2).evaluate_hypothesis("e1-then-e2")
    print(
        f"假设 e1-then-e2（e1 之后 90~140ms 内出现 e2）@ v2: "
        f"{hyp_before['status_label']}"
    )

    _section("3. 故意提交互相矛盾的校准：整批拒绝，HEAD 不动、不留半批")
    head_before_bad = store.head_version()
    conflict_result: dict[str, Any]
    try:
        store.commit(
            {
                "add_calibrations": [
                    {"id": "bad1", "device_a": "A", "device_b": "B", "low_ms": 0, "high_ms": 10},
                    {"id": "bad2", "device_a": "A", "device_b": "B", "low_ms": 20, "high_ms": 30},
                ]
            },
            note="应当被拒绝的矛盾批次",
        )
        conflict_result = {"rejected": False}
    except ConflictError as exc:
        conflict_result = {"rejected": True, "conflict_calibration_ids": exc.calibration_ids}
        print(f"已拒绝，矛盾校准编号: {exc.calibration_ids}")
    head_after_bad = store.head_version()
    print(f"HEAD 仍为 v{head_after_bad}（拒绝前 v{head_before_bad}），bad1/bad2 均未写入")

    _section("4. 对时证据更正：撤回 c1，替换为 c2：o(B)-o(A) ∈ [60, 100]")
    v3 = store.commit(
        {
            "withdraw_calibrations": ["c1"],
            "add_calibrations": [
                {"id": "c2", "device_a": "A", "device_b": "B", "low_ms": 60, "high_ms": 100}
            ],
        },
        note="对时证据更正（B 实际偏快）",
    )
    print(f"提交成功 -> v{v3}")
    after = store.load_version(v3).compare("e1", "e2")
    print(
        f"e1 vs e2 @ v3: {after['status_label']}，"
        f"t2-t1 ∈ [{after['lower_ms']}, {after['upper_ms']}] ms"
    )
    print(f"  上界证书校准: {after['upper_calibration_ids']}；下界证书校准: {after['lower_calibration_ids']}")
    hyp_after = store.load_version(v3).evaluate_hypothesis("e1-then-e2")
    print(
        f"假设 e1-then-e2 @ v3: {hyp_after['status_label']}"
        + (
            f"；成立链 {hyp_after['satisfying_witness']['chain']}"
            if hyp_after["satisfying_witness"]
            else ""
        )
    )
    print("结论已随证据更正而翻转。")

    _section("5. 旧版仍可查：同一对事件在 v2 与 v3 给出不同结论")
    old = store.load_version(v2).compare("e1", "e2")
    new = store.load_version(v3).compare("e1", "e2")
    print(f"v2: {old['status_label']} [{old['lower_ms']}, {old['upper_ms']}] ms")
    print(f"v3: {new['status_label']} [{new['lower_ms']}, {new['upper_ms']}] ms")

    _section("6. 导出 pin 在 v2；随后 HEAD 前进，导出包仍按原版本离线可重算")
    loaded_v2 = store.load_version(v2)
    export = build_export(
        loaded_v2, [("e1", "e2"), ("e1", "e3"), ("e1", "e4")], ["e1-then-e2"]
    )
    print(f"导出包 pinned_version = {export['pinned_version']}，内嵌该版全部校准与假设")
    # 再做一次无关提交，证明导出不受 HEAD 影响。
    store.commit(
        {"add_events": [{"id": "e5", "device": "C", "local_ms": 3000}]},
        note="导出之后的新提交",
    )
    report = verify_export(export)
    print(
        f"离线重算核对: ok={report['ok']}，共 {report['pair_count']} 对、"
        f"{report.get('hypothesis_count', 0)} 条假设"
    )

    _section("7. 重新打开案卷：已成功提交的版本全部还在")
    reopened = Store(case_dir)
    versions = reopened.versions()
    print(f"重开后版本列表: {versions}，HEAD=v{reopened.head_version()}")

    return {
        "case_dir": str(case_dir),
        "versions": versions,
        "head_version": reopened.head_version(),
        "same_device_comparison": same,
        "unbounded_comparison": unbounded,
        "v2_result_before_correction": before,
        "hypothesis_before_correction": hyp_before,
        "conflicting_commit": conflict_result,
        "head_unchanged_after_rejection": head_before_bad == head_after_bad,
        "v3_result_after_correction": after,
        "hypothesis_after_correction": hyp_after,
        "pinned_export": {
            "pinned_version": export["pinned_version"],
            "embedded_calibration_ids": [c["id"] for c in export["snapshot"]["calibrations"]],
        },
        "offline_verify": report,
        "reopened_versions": versions,
    }
