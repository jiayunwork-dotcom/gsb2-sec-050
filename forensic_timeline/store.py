"""案卷存储：不可变版本快照 + 文件锁 + 原子写入。

目录布局::

    case_dir/
      HEAD                 最新版本号（单行整数）
      lock                 跨进程互斥锁
      snapshots/v0.json    每次成功提交一个全量快照，永不修改

提交在锁内完成“校验 -> 应用 -> 可行性检查 -> 原子落盘 -> 更新 HEAD”，
任何一步失败都不写盘，因此无效输入和校准矛盾都不会留下半批变更。
并发提交被文件锁强制串行，效果等价于某种串行顺序。
"""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .engine import Solver
from .models import Calibration, ConflictError, Event, Hypothesis, ValidationError

SCHEMA_VERSION = 1
_HEAD_NAME = "HEAD"
_LOCK_NAME = "lock"
_SNAPSHOT_DIR = "snapshots"


class Store:
    """一个案卷目录的句柄。"""

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self._snapshot_dir = self.path / _SNAPSHOT_DIR

    # ------------------------------------------------------------------ #
    # 初始化 / 基础读写
    # ------------------------------------------------------------------ #
    def init(self) -> None:
        """新建案卷（幂等：已存在且结构合法时不做改动）。"""
        self.path.mkdir(parents=True, exist_ok=True)
        self._snapshot_dir.mkdir(exist_ok=True)
        lock_path = self.path / _LOCK_NAME
        if not lock_path.exists():
            lock_path.touch()
        head_path = self.path / _HEAD_NAME
        if not head_path.exists():
            self._atomic_write_json(head_path, 0)
            self._atomic_write_json(self._snapshot_path(0), _empty_snapshot())

    @contextmanager
    def _locked(self) -> Iterator[None]:
        import fcntl

        self.path.mkdir(parents=True, exist_ok=True)
        lock_path = self.path / _LOCK_NAME
        lock_path.touch(exist_ok=True)
        with lock_path.open("r+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _snapshot_path(self, version: int) -> Path:
        return self._snapshot_dir / f"v{version}.json"

    def _atomic_write_json(self, target: Path, payload: Any) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".tmp-", suffix=".json", dir=str(target.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise

    def head_version(self) -> int:
        head = self.path / _HEAD_NAME
        if not head.exists():
            raise FileNotFoundError(f"案卷未初始化: {self.path}")
        return int(head.read_text(encoding="utf-8").strip())

    def load_snapshot(self, version: int | None = None) -> dict[str, Any]:
        """读取某版快照；``version=None`` 取当时 HEAD。"""
        if version is None:
            version = self.head_version()
        target = self._snapshot_path(version)
        if not target.exists():
            raise ValidationError(f"版本不存在: v{version}")
        with target.open("r", encoding="utf-8") as fh:
            return json.load(fh)

    def versions(self) -> list[int]:
        if not self._snapshot_dir.exists():
            return []
        out = []
        for p in self._snapshot_dir.glob("v*.json"):
            try:
                out.append(int(p.stem[1:]))
            except ValueError:
                continue
        return sorted(out)

    # ------------------------------------------------------------------ #
    # 提交
    # ------------------------------------------------------------------ #
    def commit(self, spec: dict[str, Any], note: str = "") -> int:
        """原子提交一批变更，返回新版本号；失败不写入任何内容。

        spec 结构::

            {
              "add_events": [Event...],
              "add_calibrations": [Calibration...],
              "replace_calibrations": [Calibration...],
              "withdraw_calibrations": ["id", ...],
              "add_hypotheses": [Hypothesis...]
            }

        ``add_hypotheses`` 引用的未知事件若在同批 ``add_events`` 中新增，同样允许；
        名称不得为空、不得与已有或本批假设重名。
        """
        # 输入解析放在锁外也不会污染状态，但统一在锁内做更便于解释串行语义。
        with self._locked():
            snapshot = self.load_snapshot()
            events, calibrations, hypotheses = self._apply_spec(snapshot, spec)

            # 留下的校准必须能同时成立；冲突给出一组矛盾编号，整批不写入。
            solver = Solver(calibrations.values())
            solver.check_feasible()

            new_version = int(snapshot["version"]) + 1
            new_snapshot = {
                "schema_version": SCHEMA_VERSION,
                "version": new_version,
                "note": note,
                "events": [e.to_dict() for e in sorted(events.values(), key=lambda x: x.id)],
                "calibrations": [
                    c.to_dict() for c in sorted(calibrations.values(), key=lambda x: x.id)
                ],
            }
            # 没有假设时不写该键，保持与旧版快照完全一致的形状。
            if hypotheses:
                new_snapshot["hypotheses"] = [
                    h.to_dict() for h in sorted(hypotheses.values(), key=lambda x: x.name)
                ]
            # 先写不可变快照，再切换 HEAD；HEAD 之后的崩溃只会留下一个
            # 没有被引用的快照，不会让库读到半成品。
            self._atomic_write_json(self._snapshot_path(new_version), new_snapshot)
            self._atomic_write_json(self.path / _HEAD_NAME, new_version)
            return new_version

    def _apply_spec(
        self, snapshot: dict[str, Any], spec: dict[str, Any]
    ) -> tuple[dict[str, Event], dict[str, Calibration], dict[str, Hypothesis]]:
        if not isinstance(spec, dict):
            raise ValidationError("提交内容必须是 JSON 对象")
        allowed = {
            "add_events",
            "add_calibrations",
            "replace_calibrations",
            "withdraw_calibrations",
            "add_hypotheses",
        }
        unknown = set(spec) - allowed
        if unknown:
            raise ValidationError(f"提交含未知字段: {sorted(unknown)}")

        events = {
            e["id"]: Event.from_dict(e) for e in snapshot.get("events", [])
        }
        calibrations = {
            c["id"]: Calibration.from_dict(c)
            for c in snapshot.get("calibrations", [])
        }
        hypotheses = {
            h["name"]: Hypothesis.from_dict(h) for h in snapshot.get("hypotheses", [])
        }

        raw_add_events = spec.get("add_events", [])
        raw_add_cals = spec.get("add_calibrations", [])
        raw_replace = spec.get("replace_calibrations", [])
        raw_withdraw = spec.get("withdraw_calibrations", [])
        raw_add_hypotheses = spec.get("add_hypotheses", [])
        for name, value in (
            ("add_events", raw_add_events),
            ("add_calibrations", raw_add_cals),
            ("replace_calibrations", raw_replace),
            ("withdraw_calibrations", raw_withdraw),
            ("add_hypotheses", raw_add_hypotheses),
        ):
            if not isinstance(value, list):
                raise ValidationError(f"{name} 必须是数组")

        # 1) 事件：只增不改。批内重复与已有编号冲突都拒绝。
        new_events = [Event.from_dict(d) for d in raw_add_events]
        seen_event_ids: set[str] = set()
        for event in new_events:
            if event.id in seen_event_ids:
                raise ValidationError(f"本批事件编号重复: {event.id}")
            if event.id in events:
                raise ValidationError(f"事件编号已存在，事件不可修改: {event.id}")
            seen_event_ids.add(event.id)
        events.update({e.id: e for e in new_events})

        known_devices = {e.device for e in events.values()}

        # 2) 校准变更。先在副本上操作，任何异常都不触碰原状态。
        new_cals = [Calibration.from_dict(d) for d in raw_add_cals]
        replace_cals = [Calibration.from_dict(d) for d in raw_replace]

        seen_cal_ids: set[str] = set()
        for cal in new_cals:
            if cal.id in seen_cal_ids:
                raise ValidationError(f"本批校准编号重复: {cal.id}")
            if cal.id in calibrations:
                raise ValidationError(
                    f"校准编号已存在，替换请用 replace_calibrations: {cal.id}"
                )
            seen_cal_ids.add(cal.id)

        replace_ids: set[str] = set()
        for cal in replace_cals:
            if cal.id in seen_cal_ids:
                raise ValidationError(f"本批校准编号重复: {cal.id}")
            if cal.id not in calibrations:
                raise ValidationError(f"待替换校准不存在: {cal.id}")
            seen_cal_ids.add(cal.id)
            replace_ids.add(cal.id)

        withdraw_ids: set[str] = set()
        for raw_id in raw_withdraw:
            if not isinstance(raw_id, str) or not raw_id:
                raise ValidationError(f"撤回编号必须是非空字符串: {raw_id!r}")
            if raw_id in seen_cal_ids or raw_id in withdraw_ids:
                raise ValidationError(f"本批校准操作编号重复: {raw_id}")
            if raw_id not in calibrations:
                raise ValidationError(f"待撤回校准不存在: {raw_id}")
            withdraw_ids.add(raw_id)

        # 所有引用的设备必须有事件，保证每条校准都可被解释、可被查询。
        for cal in (*new_cals, *replace_cals):
            for device in (cal.device_a, cal.device_b):
                if device not in known_devices:
                    raise ValidationError(
                        f"校准 {cal.id} 引用了没有任何事件的设备: {device}"
                    )

        calibrations.update({c.id: c for c in new_cals})
        calibrations.update({c.id: c for c in replace_cals})
        for cal_id in withdraw_ids:
            del calibrations[cal_id]

        # 3) 假设：只增不改；名称非空、批内与历史均不重名；事件必须已存在
        #    （包括同批新增的事件）。
        new_hypotheses = [Hypothesis.from_dict(d) for d in raw_add_hypotheses]
        seen_hypothesis_names: set[str] = set()
        for hypothesis in new_hypotheses:
            if hypothesis.name in seen_hypothesis_names:
                raise ValidationError(f"本批假设名称重复: {hypothesis.name}")
            if hypothesis.name in hypotheses:
                raise ValidationError(f"假设名称已存在: {hypothesis.name}")
            seen_hypothesis_names.add(hypothesis.name)
            for group in hypothesis.groups:
                for event_id in group:
                    if event_id not in events:
                        raise ValidationError(
                            f"假设 {hypothesis.name} 引用了未知事件: {event_id}"
                        )
        hypotheses.update({h.name: h for h in new_hypotheses})
        return events, calibrations, hypotheses

    # ------------------------------------------------------------------ #
    # 查询辅助
    # ------------------------------------------------------------------ #
    def load_version(self, version: int | None = None) -> "LoadedVersion":
        snapshot = self.load_snapshot(version)
        events = {e["id"]: Event.from_dict(e) for e in snapshot["events"]}
        calibrations = [Calibration.from_dict(c) for c in snapshot["calibrations"]]
        hypotheses = [
            Hypothesis.from_dict(h) for h in snapshot.get("hypotheses", [])
        ]
        solver = Solver(calibrations)
        return LoadedVersion(
            version=int(snapshot["version"]),
            note=snapshot.get("note", ""),
            events=events,
            calibrations={c.id: c for c in calibrations},
            solver=solver,
            hypotheses={h.name: h for h in hypotheses},
        )

    def query_hypothesis(self, name: str, version: int | None = None) -> dict[str, Any]:
        """按名称判定一条假设；``version=None`` 用查询开始时的最新版。"""
        return self.load_version(version).evaluate_hypothesis(name)


class LoadedVersion:
    """某一不可变版本的完整内容与推理器。"""

    def __init__(
        self,
        version: int,
        note: str,
        events: dict[str, Event],
        calibrations: dict[str, Calibration],
        solver: Solver,
        hypotheses: dict[str, Hypothesis] | None = None,
    ) -> None:
        self.version = version
        self.note = note
        self.events = events
        self.calibrations = calibrations
        self.solver = solver
        self.hypotheses = hypotheses or {}

    def compare(self, event1_id: str, event2_id: str) -> dict[str, Any]:
        from .compare import compare_events

        for event_id in (event1_id, event2_id):
            if event_id not in self.events:
                raise ValidationError(f"事件不存在: {event_id}")
        return compare_events(
            self.events[event1_id], self.events[event2_id], self.solver
        )

    def evaluate_hypothesis(self, name: str) -> dict[str, Any]:
        """按名称判定本版中的一条假设。"""
        from .hypothesis import evaluate_hypothesis

        if name not in self.hypotheses:
            raise ValidationError(f"假设不存在: {name}")
        return evaluate_hypothesis(
            self.hypotheses[name], self.events, list(self.calibrations.values())
        )

    def snapshot_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "version": self.version,
            "note": self.note,
            "events": [e.to_dict() for e in sorted(self.events.values(), key=lambda x: x.id)],
            "calibrations": [
                c.to_dict()
                for c in sorted(self.calibrations.values(), key=lambda x: x.id)
            ],
        }
        # 没有假设时保持与旧版快照/导出完全一致的形状。
        if self.hypotheses:
            data["hypotheses"] = [
                h.to_dict()
                for h in sorted(self.hypotheses.values(), key=lambda x: x.name)
            ]
        return data


def _empty_snapshot() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "version": 0,
        "note": "初始化空案卷",
        "events": [],
        "calibrations": [],
    }
