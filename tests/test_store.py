"""存储层测试：原子提交、矛盾整批拒绝、替换/撤回、重开持久、版本 pin。"""

import tempfile
import unittest
from pathlib import Path

from forensic_timeline import ConflictError, Store, ValidationError


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.case_dir = Path(self.tmp.name) / "case"
        self.store = Store(self.case_dir)
        self.store.init()

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_events(self):
        return self.store.commit(
            {
                "add_events": [
                    {"id": "e1", "device": "A", "local_ms": 1000},
                    {"id": "e2", "device": "B", "local_ms": 1050},
                ]
            },
            note="seed",
        )

    def test_init_creates_v0_and_is_idempotent(self):
        self.assertEqual(self.store.head_version(), 0)
        self.store.init()
        self.assertEqual(self.store.head_version(), 0)
        self.assertEqual(self.store.versions(), [0])

    def test_successful_commit_creates_new_immutable_snapshot(self):
        v1 = self._seed_events()
        self.assertEqual(v1, 1)
        v2 = self.store.commit(
            {"add_calibrations": [{"id": "c1", "device_a": "A", "device_b": "B", "low_ms": 0, "high_ms": 10}]}
        )
        self.assertEqual(v2, 2)
        snap1 = self.store.load_snapshot(1)
        self.assertEqual(len(snap1["calibrations"]), 0)  # 旧版内容不被改写
        snap2 = self.store.load_snapshot(2)
        self.assertEqual([c["id"] for c in snap2["calibrations"]], ["c1"])

    def test_conflicting_commit_writes_nothing(self):
        from forensic_timeline import Calibration, Solver

        self._seed_events()
        self.store.commit(
            {"add_calibrations": [{"id": "c1", "device_a": "A", "device_b": "B", "low_ms": 0, "high_ms": 10}]}
        )
        head = self.store.head_version()
        with self.assertRaises(ConflictError) as ctx:
            self.store.commit(
                {
                    "add_calibrations": [
                        {"id": "bad1", "device_a": "A", "device_b": "B", "low_ms": 20, "high_ms": 30},
                        {"id": "bad2", "device_a": "A", "device_b": "B", "low_ms": 40, "high_ms": 50},
                    ]
                }
            )
        evidence = ctx.exception.calibration_ids
        # 规格只要求给出“一组不能同时成立的校准”：
        # 用返回编号对应的校准单独建引擎，必须同样不可行。
        all_cals = {
            "c1": Calibration("c1", "A", "B", 0, 10),
            "bad1": Calibration("bad1", "A", "B", 20, 30),
            "bad2": Calibration("bad2", "A", "B", 40, 50),
        }
        with self.assertRaises(ConflictError):
            Solver([all_cals[i] for i in evidence]).check_feasible()
        self.assertEqual(self.store.head_version(), head)  # HEAD 不动
        snap = self.store.load_snapshot(head)
        ids = {c["id"] for c in snap["calibrations"]}
        self.assertNotIn("bad1", ids)
        self.assertNotIn("bad2", ids)
        # 失败之后库仍可正常提交。
        ok = self.store.commit(
            {"add_calibrations": [{"id": "ok1", "device_a": "A", "device_b": "B", "low_ms": -5, "high_ms": 5}]}
        )
        self.assertEqual(ok, head + 1)

    def test_invalid_input_leaves_no_half_batch(self):
        # 同一批里先加合法事件、再加非法校准：整批回滚，事件也不得留下。
        head = self.store.head_version()
        with self.assertRaises(ValidationError):
            self.store.commit(
                {
                    "add_events": [{"id": "ex", "device": "X", "local_ms": 1}],
                    "add_calibrations": [
                        {"id": "cx", "device_a": "X", "device_b": "Y", "low_ms": 10, "high_ms": 1}
                    ],
                }
            )
        self.assertEqual(self.store.head_version(), head)
        with self.assertRaises(ValidationError):
            self.store.load_version(head + 1)

    def test_unknown_field_and_duplicate_ids_rejected(self):
        self._seed_events()
        with self.assertRaises(ValidationError):
            self.store.commit({"add_events": [{"id": "e1", "device": "A", "local_ms": 1}]})
        with self.assertRaises(ValidationError):
            self.store.commit({"delete_everything": True})
        with self.assertRaises(ValidationError):
            self.store.commit(
                {"add_events": [
                    {"id": "dup", "device": "A", "local_ms": 1},
                    {"id": "dup", "device": "A", "local_ms": 2},
                ]}
            )

    def test_calibration_must_reference_known_devices(self):
        self._seed_events()  # 只有 A、B
        with self.assertRaises(ValidationError):
            self.store.commit(
                {"add_calibrations": [{"id": "c", "device_a": "A", "device_b": "Z", "low_ms": 0, "high_ms": 1}]}
            )

    def test_replace_and_withdraw_calibration(self):
        self._seed_events()
        self.store.commit(
            {"add_calibrations": [{"id": "c1", "device_a": "A", "device_b": "B", "low_ms": -100, "high_ms": -60}]}
        )
        # 替换不存在的编号应拒绝。
        with self.assertRaises(ValidationError):
            self.store.commit(
                {"replace_calibrations": [{"id": "ghost", "device_a": "A", "device_b": "B", "low_ms": 0, "high_ms": 1}]}
            )
        v = self.store.commit(
            {"replace_calibrations": [{"id": "c1", "device_a": "A", "device_b": "B", "low_ms": 60, "high_ms": 100}]}
        )
        snap = self.store.load_snapshot(v)
        self.assertEqual(snap["calibrations"][0]["low_ms"], 60)

        v2 = self.store.commit({"withdraw_calibrations": ["c1"]})
        self.assertEqual(self.store.load_snapshot(v2)["calibrations"], [])
        with self.assertRaises(ValidationError):
            self.store.commit({"withdraw_calibrations": ["c1"]})  # 重复撤回

    def test_reopen_persists_every_committed_version(self):
        v1 = self._seed_events()
        self.store.commit(
            {"add_calibrations": [{"id": "c1", "device_a": "A", "device_b": "B", "low_ms": 0, "high_ms": 10}]}
        )
        reopened = Store(self.case_dir)
        self.assertEqual(reopened.versions(), [0, 1, 2])
        self.assertEqual(reopened.head_version(), 2)
        loaded = reopened.load_version(v1)
        self.assertEqual(set(loaded.events), {"e1", "e2"})
        self.assertEqual(loaded.compare("e1", "e2")["upper_ms"], None)

    def test_compare_unknown_event_rejected(self):
        self._seed_events()
        loaded = self.store.load_version()
        with self.assertRaises(ValidationError):
            loaded.compare("e1", "nope")

    def test_pinned_old_version_ignores_later_correction(self):
        self._seed_events()
        v_old = self.store.commit(
            {"add_calibrations": [{"id": "c1", "device_a": "A", "device_b": "B", "low_ms": -100, "high_ms": -60}]}
        )
        old_result = self.store.load_version(v_old).compare("e1", "e2")
        self.store.commit(
            {"replace_calibrations": [{"id": "c1", "device_a": "A", "device_b": "B", "low_ms": 60, "high_ms": 100}]}
        )
        # 显式 pin 旧版：结论保持旧版。
        pinned = self.store.load_version(v_old).compare("e1", "e2")
        self.assertEqual(pinned, old_result)
        # HEAD 已反映更正。
        head_result = self.store.load_version().compare("e1", "e2")
        self.assertNotEqual(head_result["status"], old_result["status"])


if __name__ == "__main__":
    unittest.main()
