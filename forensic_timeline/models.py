"""核心数据模型：日志事件与校准记录。

所有时间与偏移一律为整数毫秒。
真实时间 = 本地时间 + 设备固定偏移（offset）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class ValidationError(ValueError):
    """输入不合法（类型错误、编号冲突、引用缺失等），整批提交不得写入。"""


class ConflictError(ValueError):
    """校准之间存在矛盾，无法同时成立。

    ``calibration_ids`` 给出一组不可能同时成立的校准编号（负环证据）。
    """

    def __init__(self, calibration_ids: list[str], message: str | None = None) -> None:
        self.calibration_ids = list(calibration_ids)
        if message is None:
            message = f"校准约束矛盾，不能同时成立的校准编号: {self.calibration_ids}"
        super().__init__(message)


def _require_int(value: Any, field: str) -> int:
    # bool 是 int 的子类，取证数据里显式拒绝，避免 True 被当成 1ms。
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValidationError(f"{field} 必须是整数毫秒，收到 {type(value).__name__}: {value!r}")
    return value


def _require_nonempty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValidationError(f"{field} 必须是非空字符串，收到: {value!r}")
    return value


@dataclass(frozen=True)
class Event:
    """一条日志事件：唯一编号、设备编号、本地时间（整数毫秒）。"""

    id: str
    device: str
    local_ms: int

    @classmethod
    def from_dict(cls, data: Any) -> "Event":
        if not isinstance(data, dict):
            raise ValidationError(f"事件必须是对象，收到: {data!r}")
        try:
            event = cls(
                id=_require_nonempty_str(data.get("id"), "event.id"),
                device=_require_nonempty_str(data.get("device"), "event.device"),
                local_ms=_require_int(data.get("local_ms"), "event.local_ms"),
            )
        except TypeError as exc:
            raise ValidationError(f"事件字段缺失或非法: {data!r} ({exc})") from exc
        return event

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "device": self.device, "local_ms": self.local_ms}


@dataclass(frozen=True)
class Hypothesis:
    """一条“事件链”假设。

    按顺序给出至少两组事件编号 ``groups``（每组至少一条），以及相邻两组之间的
    闭区间 ``intervals``（非负整数毫秒，下界不大于上界）。一条链从每组各选一条
    记录（同一编号在整条链中只用一次），并沿用案卷中每台设备的固定偏移：
    后一条记录的真实时间减前一条，必须落入对应区间。

    ``intervals[i]`` 约束 ``groups[i]`` 与 ``groups[i + 1]`` 之间的间隔。
    """

    name: str
    groups: tuple[tuple[str, ...], ...]
    intervals: tuple[tuple[int, int], ...]

    def __post_init__(self) -> None:
        _require_nonempty_str(self.name, "hypothesis.name")

        if not isinstance(self.groups, (list, tuple)):
            raise ValidationError(f"假设 {self.name} 的 groups 必须是数组")
        if len(self.groups) < 2:
            raise ValidationError(f"假设 {self.name} 至少需要两组事件")
        normalised_groups: list[tuple[str, ...]] = []
        for index, group in enumerate(self.groups):
            if not isinstance(group, (list, tuple)):
                raise ValidationError(
                    f"假设 {self.name} 的第 {index} 组必须是事件编号数组"
                )
            if not group:
                raise ValidationError(f"假设 {self.name} 的第 {index} 组不能为空")
            members: list[str] = []
            seen: set[str] = set()
            for event_id in group:
                event_id = _require_nonempty_str(
                    event_id, f"hypothesis.groups[{index}]"
                )
                if event_id in seen:
                    raise ValidationError(
                        f"假设 {self.name} 的第 {index} 组内事件编号重复: {event_id}"
                    )
                seen.add(event_id)
                members.append(event_id)
            normalised_groups.append(tuple(members))
        object.__setattr__(self, "groups", tuple(normalised_groups))

        if not isinstance(self.intervals, (list, tuple)):
            raise ValidationError(f"假设 {self.name} 的 intervals 必须是数组")
        expected = len(self.groups) - 1
        if len(self.intervals) != expected:
            raise ValidationError(
                f"假设 {self.name} 需要 {expected} 个相邻区间，收到 {len(self.intervals)} 个"
            )
        normalised_intervals: list[tuple[int, int]] = []
        for index, interval in enumerate(self.intervals):
            if not isinstance(interval, (list, tuple)) or len(interval) != 2:
                raise ValidationError(
                    f"假设 {self.name} 的第 {index} 个区间必须是 [下界, 上界]"
                )
            low = _require_int(interval[0], f"hypothesis.intervals[{index}].low_ms")
            high = _require_int(interval[1], f"hypothesis.intervals[{index}].high_ms")
            if low < 0 or high < 0:
                raise ValidationError(
                    f"假设 {self.name} 的第 {index} 个区间端点必须是非负整数毫秒: "
                    f"[{low}, {high}]"
                )
            if low > high:
                raise ValidationError(
                    f"假设 {self.name} 的第 {index} 个区间下界 {low} 大于上界 {high}"
                )
            normalised_intervals.append((low, high))
        object.__setattr__(self, "intervals", tuple(normalised_intervals))

    @classmethod
    def from_dict(cls, data: Any) -> "Hypothesis":
        if not isinstance(data, dict):
            raise ValidationError(f"假设必须是对象，收到: {data!r}")
        unknown = set(data) - {"name", "groups", "intervals"}
        if unknown:
            raise ValidationError(f"假设含未知字段: {sorted(unknown)}")
        try:
            return cls(
                name=data.get("name"),
                groups=data.get("groups"),
                intervals=data.get("intervals"),
            )
        except TypeError as exc:
            raise ValidationError(f"假设字段缺失或非法: {data!r} ({exc})") from exc

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "groups": [list(group) for group in self.groups],
            "intervals": [list(interval) for interval in self.intervals],
        }


@dataclass(frozen=True)
class Calibration:
    """一条校准记录。

    给出两台设备 ``device_a``（前）、``device_b``（后），以及
    ``offset(device_b) - offset(device_a)`` 的闭区间 ``[low_ms, high_ms]``。
    """

    id: str
    device_a: str
    device_b: str
    low_ms: int
    high_ms: int

    def __post_init__(self) -> None:
        _require_nonempty_str(self.id, "calibration.id")
        _require_nonempty_str(self.device_a, "calibration.device_a")
        _require_nonempty_str(self.device_b, "calibration.device_b")
        _require_int(self.low_ms, "calibration.low_ms")
        _require_int(self.high_ms, "calibration.high_ms")
        if self.device_a == self.device_b:
            raise ValidationError(f"校准 {self.id} 的两台设备必须不同")
        if self.low_ms > self.high_ms:
            raise ValidationError(
                f"校准 {self.id} 的区间下界 {self.low_ms} 大于上界 {self.high_ms}"
            )

    @classmethod
    def from_dict(cls, data: Any) -> "Calibration":
        if not isinstance(data, dict):
            raise ValidationError(f"校准必须是对象，收到: {data!r}")
        try:
            return cls(
                id=data.get("id"),
                device_a=data.get("device_a"),
                device_b=data.get("device_b"),
                low_ms=data.get("low_ms"),
                high_ms=data.get("high_ms"),
            )
        except TypeError as exc:
            raise ValidationError(f"校准字段缺失或非法: {data!r} ({exc})") from exc

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "device_a": self.device_a,
            "device_b": self.device_b,
            "low_ms": self.low_ms,
            "high_ms": self.high_ms,
        }
