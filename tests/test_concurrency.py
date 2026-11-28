"""并发提交测试：多线程提交必须可按某个串行顺序解释。"""

import tempfile
import unittest
from pathlib import Path

from forensic_timeline import Store


class ConcurrencyTest(unittest.TestCase):
    def test_parallel_commits_serialize_without_losing_writes(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / "case")
        store.init()
        # 先铺三台设备的事件，后续每批只加互不冲突的校准（不同设备对），
        # 因此所有提交都应成功，重点检验没有丢失写、没有坏快照。
        store.commit(
            {
                "add_events": [
                    {"id": "ea", "device": "A", "local_ms": 0},
                    {"id": "eb", "device": "B", "local_ms": 0},
                    {"id": "ec", "device": "C", "local_ms": 0},
                ]
            }
        )

        import threading

        errors: list[Exception] = []
        n_threads = 8
        per_thread = 5

        def worker(tid: int) -> None:
            local_store = Store(store.path)  # 同目录、独立句柄
            try:
                for i in range(per_thread):
                    cid = f"c-t{tid}-{i}"
                    if i % 2 == 0:
                        spec = {
                            "add_calibrations": [
                                {"id": cid, "device_a": "A", "device_b": "B", "low_ms": -1000, "high_ms": 1000}
                            ]
                        }
                    else:
                        spec = {
                            "add_calibrations": [
                                {"id": cid, "device_a": "B", "device_b": "C", "low_ms": -1000, "high_ms": 1000}
                            ]
                        }
                    local_store.commit(spec, note=f"thread {tid} item {i}")
            except Exception as exc:  # pragma: no cover - 失败时留证
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(tid,)) for tid in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        expected_versions = 1 + n_threads * per_thread
        self.assertEqual(store.head_version(), expected_versions)
        self.assertEqual(store.versions(), list(range(expected_versions + 1)))

        # 每个快照都必须是自洽的全量状态：v1 只有事件，之后每版新增一条校准。
        for v in range(1, expected_versions + 1):
            loaded = store.load_version(v)
            loaded.solver.check_feasible()
            expected_count = max(0, v - 1)
            self.assertEqual(len(loaded.calibrations), expected_count)
        head_loaded = store.load_version(expected_versions)
        self.assertEqual(len(head_loaded.calibrations), n_threads * per_thread)


if __name__ == "__main__":
    unittest.main()
