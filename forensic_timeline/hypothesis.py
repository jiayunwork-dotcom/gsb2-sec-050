"""事件链假设的判定与见证。

一条假设按顺序给出若干**事件组**与相邻组之间的闭区间。一条链从每组各选
一条事件（同一事件编号在整条链中只用一次）；沿用案卷的整数毫秒与每台设备
的固定偏移 ``o(d)``，真实时间 ``t(e) = local_ms + o(d)``；相邻两条必须满足
对应区间。

本模块要回答的是：在一版校准允许的**每一组偏移**上，是否都存在一条满足
区间的链。

- 每一组偏移都找得到 -> 必然成立（necessarily_holds）
- 只有部分偏移找得到 -> 可能成立（possibly_holds）
- 任何偏移都找不到   -> 不成立（does_not_hold）

实现完全基于差分约束，不枚举偏移向量：

- “存在一组偏移能选出一条链” = 某个具体选择（每组各一条）的约束与校准
  约束联立可行。枚举所有选择即可，精确判定。
- “存在一组偏移怎么都选不出链” = 对每个可行选择，至少有一条相邻区间在
  该偏移下被破坏。对每个选择分支一条“破坏约束”，联立校准后仍可行，就
  得到一组找不到任何链的偏移。用可行性剪枝的回溯完成，精确判定。

因此见证可以直接复核：偏移必须满足校准，链必须满足分区与区间；找不到链
的偏移则通过穷举选择确认确实无链。
"""

from __future__ import annotations

from typing import Any, Iterable, Iterator

from .models import Calibration, Event, Hypothesis, ValidationError

NECESSARILY_HOLDS = "necessarily_holds"
POSSIBLY_HOLDS = "possibly_holds"
DOES_NOT_HOLD = "does_not_hold"

_STATUS_LABELS = {
    NECESSARILY_HOLDS: "必然成立",
    POSSIBLY_HOLDS: "可能成立",
    DOES_NOT_HOLD: "不成立",
}


# --------------------------------------------------------------------------- #
# 差分约束
# --------------------------------------------------------------------------- #
# 一条约束是 ``x[v] - x[u] <= w`` 的三元组 (u, v, w)。
Constraint = tuple[str, str, int]


def calibration_constraints(calibrations: Iterable[Calibration]) -> list[Constraint]:
    """把校准 ``low <= o(b) - o(a) <= high`` 化为两条差分不等式。"""
    edges: list[Constraint] = []
    for cal in calibrations:
        edges.append((cal.device_a, cal.device_b, cal.high_ms))
        edges.append((cal.device_b, cal.device_a, -cal.low_ms))
    return edges


def solve_constraints(
    constraints: Iterable[Constraint], devices: Iterable[str] = ()
) -> dict[str, int] | None:
    """解差分约束，返回一组整数解；不可行（负环）返回 ``None``。

    用一个到所有点权为 0 的虚拟源：距离初值全 0，跑 Bellman-Ford，
    第 ``n`` 轮仍能松弛即存在负环。
    """
    edges = list(constraints)
    nodes = set(devices)
    for u, v, _w in edges:
        nodes.add(u)
        nodes.add(v)
    dist: dict[str, int] = {d: 0 for d in nodes}
    n = len(nodes)
    for _ in range(n):
        changed = False
        for u, v, w in edges:
            candidate = dist[u] + w
            if candidate < dist[v]:
                dist[v] = candidate
                changed = True
        if not changed:
            return dist
    # 第 n 轮仍松弛 -> 负环。
    return None


# --------------------------------------------------------------------------- #
# 选择与约束
# --------------------------------------------------------------------------- #
def iter_selections(groups: tuple[tuple[str, ...], ...]) -> Iterator[tuple[str, ...]]:
    """按顺序从每组取一条事件，同一编号只用一次，枚举全部选择。"""
    used: set[str] = set()
    current: list[str] = []

    def walk(index: int) -> Iterator[tuple[str, ...]]:
        if index == len(groups):
            yield tuple(current)
            return
        for event_id in groups[index]:
            if event_id in used:
                continue
            used.add(event_id)
            current.append(event_id)
            yield from walk(index + 1)
            current.pop()
            used.discard(event_id)

    yield from walk(0)


def _selection_intervals(
    selection: tuple[str, ...],
    events: dict[str, Event],
    hypothesis: Hypothesis,
) -> list[tuple[str, str, int, int]]:
    """把一条选择化成每对相邻事件的“设备偏移差闭区间”。

    ``t(next) - t(prev) = (local_next - local_prev) + (o(d_next) - o(d_prev))``。
    要求它落在 ``[lo, hi]``，等价于::

        o(d_next) - o(d_prev) ∈ [lo - base, hi - base]
    """
    pairs: list[tuple[str, str, int, int]] = []
    for index, (low, high) in enumerate(hypothesis.intervals):
        prev = events[selection[index]]
        nxt = events[selection[index + 1]]
        base = nxt.local_ms - prev.local_ms
        pairs.append((prev.device, nxt.device, low - base, high - base))
    return pairs


def _pairs_to_constraints(
    pairs: Iterable[tuple[str, str, int, int]]
) -> list[Constraint]:
    edges: list[Constraint] = []
    for device_u, device_v, low, high in pairs:
        edges.append((device_u, device_v, high))
        edges.append((device_v, device_u, -low))
    return edges


# --------------------------------------------------------------------------- #
# 定偏移下的链存在性（用于复核见证）
# --------------------------------------------------------------------------- #
def chain_exists(
    hypothesis: Hypothesis, events: dict[str, Event], offsets: dict[str, int]
) -> bool:
    """在给定偏移下，是否存在一条满足分区与区间的链。"""
    groups = hypothesis.groups
    if len(groups) < 2:
        return False

    times: dict[str, int] = {}
    for event_id in {eid for group in groups for eid in group}:
        event = events[event_id]
        times[event_id] = event.local_ms + offsets[event.device]

    # 事件编号可能同时出现在多个组里；只有这种重叠才需要去重回溯。
    ids_seen: dict[str, int] = {}
    for group in groups:
        for event_id in group:
            ids_seen[event_id] = ids_seen.get(event_id, 0) + 1
    overlapping = any(count > 1 for count in ids_seen.values())

    if not overlapping:
        reachable = set(groups[0])
        for index, (low, high) in enumerate(hypothesis.intervals):
            next_reachable: set[str] = set()
            for event_id in groups[index + 1]:
                t_next = times[event_id]
                for prev_id in reachable:
                    delta = t_next - times[prev_id]
                    if low <= delta <= high:
                        next_reachable.add(event_id)
                        break
            reachable = next_reachable
            if not reachable:
                return False
        return bool(reachable)

    used: set[str] = set()

    def walk(index: int, prev_id: str | None) -> bool:
        if index == len(groups):
            return True
        low, high = (None, None) if index == 0 else hypothesis.intervals[index - 1]
        for event_id in groups[index]:
            if event_id in used:
                continue
            if prev_id is not None:
                delta = times[event_id] - times[prev_id]
                if not (low <= delta <= high):
                    continue
            used.add(event_id)
            if walk(index + 1, event_id):
                return True
            used.discard(event_id)
        return False

    return walk(0, None)


# --------------------------------------------------------------------------- #
# 判定
# --------------------------------------------------------------------------- #
def _witness_devices(
    events: dict[str, Event], calibrations: Iterable[Calibration]
) -> list[str]:
    """一组见证偏移需要覆盖的设备：事件涉及与校准引用的设备并集。"""
    devices = {event.device for event in events.values()}
    for cal in calibrations:
        devices.add(cal.device_a)
        devices.add(cal.device_b)
    return sorted(devices)


def _check_offsets_complete(
    offsets: dict[str, int], devices: list[str], what: str
) -> dict[str, int]:
    if not isinstance(offsets, dict):
        raise ValidationError(f"{what}的 offsets 必须是对象")
    missing = set(devices) - set(offsets)
    if missing:
        raise ValidationError(f"{what}必须覆盖该版每台设备，缺少 {sorted(missing)}")
    clean: dict[str, int] = {}
    for device, value in offsets.items():
        if not isinstance(device, str) or not device:
            raise ValidationError(f"{what}的 offsets 含非法设备名: {device!r}")
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValidationError(
                f"{what}中设备 {device} 的偏移必须是整数毫秒: {value!r}"
            )
        clean[device] = value
    return clean


def _validate_offsets_against_calibration(
    offsets: dict[str, int], calibrations: Iterable[Calibration], what: str
) -> None:
    for cal in calibrations:
        for device in (cal.device_a, cal.device_b):
            if device not in offsets:
                raise ValidationError(
                    f"{what}缺少校准 {cal.id} 引用的设备 {device} 的偏移"
                )
        delta = offsets[cal.device_b] - offsets[cal.device_a]
        if not (cal.low_ms <= delta <= cal.high_ms):
            raise ValidationError(
                f"{what}不符合校准 {cal.id}: o({cal.device_b})-o({cal.device_a})="
                f"{delta} 不在 [{cal.low_ms}, {cal.high_ms}]"
            )


def _find_failing_offsets(
    calibration_edges: list[Constraint],
    feasible_selections: list[tuple[str, ...]],
    events: dict[str, Event],
    hypothesis: Hypothesis,
    devices: list[str],
) -> dict[str, int] | None:
    """寻找一组满足校准、却找不到任何链的偏移；不存在则返回 ``None``。

    对每个“在某个可行选择里本可成立”的选择，最终偏移必须破坏它至少一条
    相邻区间。按选择逐层分支一条破坏约束，联立校准后仍可行即可继续。
    """
    selection_data = [
        _selection_intervals(selection, events, hypothesis)
        for selection in feasible_selections
    ]

    def search(extra: list[Constraint]) -> dict[str, int] | None:
        unbroken: list[int] = []
        for index, pairs in enumerate(selection_data):
            trial = calibration_edges + extra + _pairs_to_constraints(pairs)
            if solve_constraints(trial, devices) is not None:
                unbroken.append(index)
        if not unbroken:
            return solve_constraints(calibration_edges + extra, devices)

        # 选破坏选项最少的选择先分支，缩小搜索。
        best_index = -1
        best_options: list[tuple[str, str, int]] | None = None
        for index in unbroken:
            options: list[tuple[str, str, int]] = []
            for device_u, device_v, low, high in selection_data[index]:
                low_violation = (device_u, device_v, low - 1)
                if solve_constraints(calibration_edges + extra + [low_violation], devices) is not None:
                    options.append(low_violation)
                high_violation = (device_v, device_u, -(high + 1))
                if solve_constraints(calibration_edges + extra + [high_violation], devices) is not None:
                    options.append(high_violation)
            if not options:
                # 这个选择在当前约束下无论怎样都成立，不可能有“找不到链”的偏移。
                return None
            if best_options is None or len(options) < len(best_options):
                best_index, best_options = index, options
        assert best_options is not None

        for option in best_options:
            found = search(extra + [option])
            if found is not None:
                return found
        return None

    return search([])


def evaluate_hypothesis(
    hypothesis: Hypothesis,
    events: dict[str, Event],
    calibrations: Iterable[Calibration],
) -> dict[str, Any]:
    """在一版事件与校准下判定一条假设，返回结论与必要的见证。"""
    calibrations = list(calibrations)
    calibration_edges = calibration_constraints(calibrations)
    devices = _witness_devices(events, calibrations)

    for group in hypothesis.groups:
        for event_id in group:
            if event_id not in events:
                raise ValidationError(f"假设 {hypothesis.name} 引用了未知事件: {event_id}")

    # 1) 逐个选择检查是否存在能成立的偏移。
    feasible_selections: list[tuple[str, ...]] = []
    satisfying: dict[str, Any] | None = None
    for selection in iter_selections(hypothesis.groups):
        pairs = _selection_intervals(selection, events, hypothesis)
        trial = calibration_edges + _pairs_to_constraints(pairs)
        solution = solve_constraints(trial, devices)
        if solution is not None:
            feasible_selections.append(selection)
            if satisfying is None:
                satisfying = {
                    "chain": list(selection),
                    "offsets": {device: solution[device] for device in devices},
                }

    if not feasible_selections:
        # 任何偏移都选不出链：随便一组可行偏移都是“不成立”的见证。
        fallback = solve_constraints(calibration_edges, devices)
        if fallback is None:  # 校准本身不可行，正常不会发生。
            raise ValidationError("校准约束本身不可行，无法给出见证")
        return _result(
            hypothesis,
            DOES_NOT_HOLD,
            satisfying_witness=None,
            failing_witness={"offsets": {d: fallback[d] for d in devices}},
        )

    # 2) 是否存在一组偏移，任何链都选不出？
    failing_solution = _find_failing_offsets(
        calibration_edges, feasible_selections, events, hypothesis, devices
    )
    failing = (
        None
        if failing_solution is None
        else {"offsets": {device: failing_solution[device] for device in devices}}
    )

    if failing is None:
        status = NECESSARILY_HOLDS
    else:
        status = POSSIBLY_HOLDS

    return _result(
        hypothesis,
        status,
        satisfying_witness=satisfying,
        failing_witness=failing,
    )


def _result(
    hypothesis: Hypothesis,
    status: str,
    satisfying_witness: dict[str, Any] | None,
    failing_witness: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "name": hypothesis.name,
        "status": status,
        "status_label": _STATUS_LABELS[status],
        "group_count": len(hypothesis.groups),
        "interval_count": len(hypothesis.intervals),
        "groups": [list(group) for group in hypothesis.groups],
        "intervals": [list(interval) for interval in hypothesis.intervals],
        "satisfying_witness": satisfying_witness,
        "failing_witness": failing_witness,
    }


# --------------------------------------------------------------------------- #
# 见证复核（供离线 verify 使用，只依赖包内资料）
# --------------------------------------------------------------------------- #
def validate_satisfying_witness(
    hypothesis: Hypothesis,
    witness: Any,
    events: dict[str, Event],
    calibrations: list[Calibration],
) -> list[str]:
    """检查“成立”见证，返回错误列表（空表示通过）。"""
    errors: list[str] = []
    if not isinstance(witness, dict):
        return ["satisfying_witness 必须是对象"]
    devices = _witness_devices(events, calibrations)
    try:
        offsets = _check_offsets_complete(witness.get("offsets"), devices, "成立见证")
        _validate_offsets_against_calibration(offsets, calibrations, "成立见证")
    except ValidationError as exc:
        return [str(exc)]

    chain = witness.get("chain")
    if not isinstance(chain, list):
        return ["成立见证缺少 chain 数组"]
    if len(chain) != len(hypothesis.groups):
        return [f"成立见证的 chain 长度应为 {len(hypothesis.groups)}，收到 {len(chain)}"]
    for index, event_id in enumerate(chain):
        if not isinstance(event_id, str) or event_id not in hypothesis.groups[index]:
            errors.append(f"成立见证第 {index} 条事件 {event_id!r} 不属于该组")
        elif event_id not in events:
            errors.append(f"成立见证引用了未知事件: {event_id}")
    if len(set(chain)) != len(chain):
        errors.append("成立见证的 chain 重复使用了同一事件编号")
    if errors:
        return errors

    for index, (low, high) in enumerate(hypothesis.intervals):
        prev = events[chain[index]]
        nxt = events[chain[index + 1]]
        delta = (nxt.local_ms + offsets[nxt.device]) - (prev.local_ms + offsets[prev.device])
        if not (low <= delta <= high):
            errors.append(
                f"成立见证第 {index} 段差值 {delta}ms 不在 [{low}, {high}] 内"
            )
    return errors


def validate_failing_witness(
    hypothesis: Hypothesis,
    witness: Any,
    events: dict[str, Event],
    calibrations: list[Calibration],
) -> list[str]:
    """检查“不成立”见证，返回错误列表（空表示通过）。"""
    if not isinstance(witness, dict):
        return ["failing_witness 必须是对象"]
    devices = _witness_devices(events, calibrations)
    try:
        offsets = _check_offsets_complete(witness.get("offsets"), devices, "不成立见证")
        _validate_offsets_against_calibration(offsets, calibrations, "不成立见证")
    except ValidationError as exc:
        return [str(exc)]

    if chain_exists(hypothesis, events, offsets):
        return ["不成立见证的偏移下仍能找到一条链"]
    return []
