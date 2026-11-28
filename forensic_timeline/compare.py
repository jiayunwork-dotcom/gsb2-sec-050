"""两条事件的真实时间差比较。

设事件 e1、e2，真实时间 ``t = local_ms + offset(device)``，
则 ``t2 - t1 = (local2 - local1) + (o(d2) - o(d1))``。
偏移差的界由差分约束引擎给出，整体平移本地时间差即可。

结论分类：
- ``before``  第一条肯定更早（差值上界 < 0）
- ``after``   第一条肯定更晚（差值下界 > 0）
- ``same``    必定同刻（差值恒为 0，上下界都是 0）
- ``bounded_undetermined`` 有界却无法确定先后（区间跨 0）
- ``unbounded_cross_device`` 跨设备且至少一侧无法定界，单独标明
"""

from __future__ import annotations

from .engine import Solver
from .models import Event, ValidationError

BEFORE = "before"
AFTER = "after"
SAME = "same"
BOUNDED_UNDETERMINED = "bounded_undetermined"
UNBOUNDED_CROSS_DEVICE = "unbounded_cross_device"

_STATUS_LABELS = {
    BEFORE: "第一条肯定更早",
    AFTER: "第一条肯定更晚",
    SAME: "必定同刻",
    BOUNDED_UNDETERMINED: "有界却无法确定先后",
    UNBOUNDED_CROSS_DEVICE: "跨设备且无法定界",
}


def compare_events(event1: Event, event2: Event, solver: Solver) -> dict:
    """比较两条事件，返回可直接 JSON 序列化的结论。"""
    if not isinstance(event1, Event) or not isinstance(event2, Event):
        raise ValidationError("比较参数必须是 Event 实例")

    local_diff = event2.local_ms - event1.local_ms  # t2 - t1 的本地时间部分
    cross_device = event1.device != event2.device

    if not cross_device:
        # 同一设备偏移抵消：没有校准也能照常比较。
        diff = local_diff
        if diff < 0:
            status = BEFORE
        elif diff > 0:
            status = AFTER
        else:
            status = SAME
        return {
            "event1_id": event1.id,
            "event2_id": event2.id,
            "status": status,
            "status_label": _STATUS_LABELS[status],
            "local_diff_ms": local_diff,
            "lower_ms": diff,
            "upper_ms": diff,
            "cross_device": False,
            "lower_calibration_ids": [],
            "upper_calibration_ids": [],
        }

    bound = solver.offset_bounds(event1.device, event2.device)
    lower = None if bound.lower_ms is None else local_diff + bound.lower_ms
    upper = None if bound.upper_ms is None else local_diff + bound.upper_ms

    if lower is None or upper is None:
        status = UNBOUNDED_CROSS_DEVICE
    elif lower > 0:
        status = AFTER
    elif upper < 0:
        status = BEFORE
    elif lower == 0 and upper == 0:
        status = SAME
    else:
        # 区间包含 0 且不是单点：先后无法确定。
        status = BOUNDED_UNDETERMINED

    return {
        "event1_id": event1.id,
        "event2_id": event2.id,
        "status": status,
        "status_label": _STATUS_LABELS[status],
        "local_diff_ms": local_diff,
        "lower_ms": lower,
        "upper_ms": upper,
        "cross_device": True,
        "lower_calibration_ids": list(bound.lower_certs),
        "upper_calibration_ids": list(bound.upper_certs),
    }
