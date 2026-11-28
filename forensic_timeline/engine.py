"""差分约束引擎。

把每台设备的固定偏移 ``o(d)`` 看成变量。校准
``low <= o(b) - o(a) <= high`` 等价于两条差分不等式::

    o(b) - o(a) <= high      边 a -> b，权 high
    o(a) - o(b) <= -low      边 b -> a，权 -low

在图中，边 u -> v（权 w）表示 ``o(v) - o(u) <= w``。
任意路径 u -> v 的权和给出 ``o(v) - o(u)`` 的一个上界；
最短路径即最紧上界。出现负环意味着环上约束无法同时满足，
负环经过的边所对应的校准就是一组矛盾证据。
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import Calibration, ConflictError


@dataclass(frozen=True)
class Edge:
    u: str
    v: str
    w: int
    calibration_id: str


class Solver:
    """某一版校准快照下的偏移推理器。"""

    def __init__(self, calibrations: list[Calibration]):
        self.calibrations: dict[str, Calibration] = {}
        self.nodes: list[str] = []
        self._node_index: dict[str, int] = {}
        self.adj: list[list[Edge]] = []
        self._feasible: bool | None = None
        self._conflict_ids: list[str] = []

        seen_devices: set[str] = set()
        edges: list[Edge] = []
        for cal in calibrations:
            if cal.id in self.calibrations:
                # 正常路径下 Store 已保证编号唯一，这里只是防御性检查。
                raise ValueError(f"校准编号重复: {cal.id}")
            self.calibrations[cal.id] = cal
            seen_devices.add(cal.device_a)
            seen_devices.add(cal.device_b)
            edges.append(Edge(cal.device_a, cal.device_b, cal.high_ms, cal.id))
            edges.append(Edge(cal.device_b, cal.device_a, -cal.low_ms, cal.id))

        self.nodes = sorted(seen_devices)
        self._node_index = {d: i for i, d in enumerate(self.nodes)}
        self.adj = [[] for _ in self.nodes]
        for edge in edges:
            self.adj[self._node_index[edge.u]].append(edge)

    # ------------------------------------------------------------------ #
    # 可行性
    # ------------------------------------------------------------------ #
    def check_feasible(self) -> None:
        """可行则静默返回；不可行则抛出 :class:`ConflictError`。"""
        if self._feasible is None:
            self._run_feasibility()
        if not self._feasible:
            raise ConflictError(self._conflict_ids)

    def _run_feasibility(self) -> None:
        n = len(self.nodes)
        if n == 0:
            self._feasible = True
            return
        # 加一个到所有点权为 0 的虚拟源：直接把所有距离初始化为 0。
        dist = [0] * n
        parent: list[Edge | None] = [None] * n
        relaxed = True
        for _ in range(n):
            relaxed = False
            for ui in range(n):
                du = dist[ui]
                for edge in self.adj[ui]:
                    vi = self._node_index[edge.v]
                    nd = du + edge.w
                    if nd < dist[vi]:
                        dist[vi] = nd
                        parent[vi] = edge
                        relaxed = True
            if not relaxed:
                break

        if not relaxed:
            self._feasible = True
            return

        # 第 n 轮仍能松弛：存在负环。从被松弛的点回溯 n 步必然落在环上。
        bad_edge: Edge | None = None
        for ui in range(n):
            for edge in self.adj[ui]:
                vi = self._node_index[edge.v]
                if dist[ui] + edge.w < dist[vi]:
                    bad_edge = edge
                    break
            if bad_edge is not None:
                break
        assert bad_edge is not None

        # parent 链回溯：先走 n 步落到环中，再绕一圈收集环上的校准。
        cur = bad_edge.v
        for _ in range(n):
            edge = parent[self._node_index[cur]]
            if edge is None:
                break
            cur = edge.u
        cycle_start = cur
        ids: list[str] = []
        seen: set[str] = set()

        def _take(edge: Edge) -> None:
            if edge.calibration_id not in seen:
                seen.add(edge.calibration_id)
                ids.append(edge.calibration_id)

        # 触发本轮松弛的 bad_edge 本身也是环上的边，先计入证据。
        _take(bad_edge)
        cur = cycle_start
        while True:
            edge = parent[self._node_index[cur]]
            if edge is None:  # 理论上不会发生，防御性兜底。
                break
            _take(edge)
            cur = edge.u
            if cur == cycle_start:
                break
        self._feasible = False
        self._conflict_ids = ids

    # ------------------------------------------------------------------ #
    # 最短路径（最紧上界）与证书
    # ------------------------------------------------------------------ #
    def shortest_path(self, source: str, target: str) -> tuple[int, list[str]] | None:
        """``source -> target`` 的最短距离与构成该路径的校准编号（证书）。

        不可达返回 ``None``。多条最短路径任选其一；该证书独立成立，
        仅凭其中校准即可推出同样的界。
        """
        if source not in self._node_index or target not in self._node_index:
            return None
        self.check_feasible()
        n = len(self.nodes)
        si = self._node_index[source]
        ti = self._node_index[target]
        dist: list[int | None] = [None] * n
        parent_edge: list[Edge | None] = [None] * n
        dist[si] = 0
        for _ in range(n - 1):
            changed = False
            for ui in range(n):
                du = dist[ui]
                if du is None:
                    continue
                for edge in self.adj[ui]:
                    vi = self._node_index[edge.v]
                    nd = du + edge.w
                    if dist[vi] is None or nd < dist[vi]:
                        dist[vi] = nd
                        parent_edge[vi] = edge
                        changed = True
            if not changed:
                break
        if dist[ti] is None:
            return None

        # 沿 parent 链还原路径；校验权和确实等于最短距离。
        ids: list[str] = []
        cur = ti
        total = 0
        while cur != si:
            edge = parent_edge[cur]
            if edge is None:  # 不可达兜底，正常不会触发。
                return None
            ids.append(edge.calibration_id)
            total += edge.w
            cur = self._node_index[edge.u]
        ids.reverse()
        assert total == dist[ti]
        return total, ids

    def offset_bounds(self, device_a: str, device_b: str) -> "OffsetBound":
        """求 ``o(b) - o(a)`` 的最紧闭区间。

        - 上界来自最短路径 a -> b；
        - 下界取负的 b -> a 最短路径（即 a -> b 的反向最紧约束）。
        任一方向不可达则对应一侧无界。
        """
        if device_a not in self._node_index or device_b not in self._node_index:
            return OffsetBound(None, None, [], [])
        self.check_feasible()

        upper = self.shortest_path(device_a, device_b)
        lower_path = self.shortest_path(device_b, device_a)
        # 下界证书走的是 b -> a 反向路径，反转后按 a -> b 正向呈现，
        # 与上界证书方向一致，便于复核员顺着设备链阅读。
        lower_certs = list(reversed(lower_path[1])) if lower_path else []
        return OffsetBound(
            upper_ms=upper[0] if upper else None,
            lower_ms=(-lower_path[0]) if lower_path else None,
            upper_certs=upper[1] if upper else [],
            lower_certs=lower_certs,
        )


@dataclass(frozen=True)
class OffsetBound:
    """``o(b) - o(a)`` 的最紧闭区间，None 表示该侧无界。"""

    upper_ms: int | None
    lower_ms: int | None
    upper_certs: list[str]
    lower_certs: list[str]
