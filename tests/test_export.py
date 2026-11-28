"""导出测试：版本 pin、自含式离线重算、篡改可被发现。"""

import json
import tempfile
import unittest
from pathlib import Path

from forensic_timeline import Store, build_export, recalc_export, verify_export


class ExportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "case")
        self.store.init()
        self.store.commit(
            {
                "add_events": [
                    {"id": "e1", "device": "A", "local_ms": 1000},
                    {"id": "e2", "device": "B", "local_ms": 1050},
                    {"id": "e3", "device": "A", "local_ms": 1000},
                ]
            }
        )
        self.v_old = self.store.commit(
            {"add_calibrations": [{"id": "c1", "device_a": "A", "device_b": "B", "low_ms": -100, "high_ms": -60}]}
        )
        self.store.commit(
            {"replace_calibrations": [{"id": "c1", "device_a": "A", "device_b": "B", "low_ms": 60, "high_ms": 100}]}
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_export_pins_version_and_recalculates_offline(self):
        loaded_old = self.store.load_version(self.v_old)
        export = build_export(loaded_old, [("e1", "e2"), ("e1", "e3")])
        self.assertEqual(export["pinned_version"], self.v_old)
        self.assertEqual(
            [c["id"] for c in export["snapshot"]["calibrations"]], ["c1"]
        )
        self.assertEqual(export["snapshot"]["calibrations"][0]["low_ms"], -100)

        # 离线重算：不接触原 Store。
        results = recalc_export(export)
        self.assertEqual(results, export["results"])
        report = verify_export(export)
        self.assertTrue(report["ok"])
        self.assertEqual(report["pair_count"], 2)

    def test_export_survives_later_head_changes(self):
        export = build_export(self.store.load_version(self.v_old), [("e1", "e2")])
        old_status = export["results"][0]["status"]
        # HEAD 继续前进，导出内容不变。
        self.store.commit(
            {"add_events": [{"id": "e4", "device": "B", "local_ms": 9000}]}
        )
        again = verify_export(export)
        self.assertTrue(again["ok"])
        self.assertEqual(export["results"][0]["status"], old_status)

    def test_tampered_export_is_detected(self):
        export = build_export(self.store.load_version(self.v_old), [("e1", "e2")])
        export["results"][0]["status"] = "same"
        report = verify_export(export)
        self.assertFalse(report["ok"])
        self.assertEqual(len(report["mismatches"]), 1)

    def test_export_json_roundtrip(self):
        export = build_export(self.store.load_version(self.v_old), [("e1", "e2")])
        blob = json.dumps(export, ensure_ascii=False)
        restored = json.loads(blob)
        self.assertTrue(verify_export(restored)["ok"])


if __name__ == "__main__":
    unittest.main()
