"""事件比较测试：四种有界结论、跨设备无界、同设备免校准。"""

import unittest

from forensic_timeline import Calibration, Event, Solver, ValidationError
from forensic_timeline.compare import (
    AFTER,
    BEFORE,
    BOUNDED_UNDETERMINED,
    SAME,
    UNBOUNDED_CROSS_DEVICE,
    compare_events,
)


def ev(eid, device, local):
    return Event(id=eid, device=device, local_ms=local)


def cal(cid, a, b, low, high):
    return Calibration(id=cid, device_a=a, device_b=b, low_ms=low, high_ms=high)


class SameDeviceTest(unittest.TestCase):
    def setUp(self):
        self.solver = Solver([])  # 没有任何校准

    def test_same_device_before_after_same(self):
        e1, e2 = ev("e1", "A", 1000), ev("e2", "A", 1050)
        r = compare_events(e1, e2, self.solver)
        self.assertEqual(r["status"], AFTER)  # t2-t1=+50，第一条更早 -> after
        self.assertEqual((r["lower_ms"], r["upper_ms"]), (50, 50))

        r2 = compare_events(e2, e1, self.solver)
        self.assertEqual(r2["status"], BEFORE)
        self.assertEqual((r2["lower_ms"], r2["upper_ms"]), (-50, -50))

    def test_same_device_same_instant(self):
        r = compare_events(ev("e1", "A", 1000), ev("e2", "A", 1000), self.solver)
        self.assertEqual(r["status"], SAME)
        self.assertEqual((r["lower_ms"], r["upper_ms"]), (0, 0))
        self.assertEqual(r["lower_calibration_ids"], [])


class CrossDeviceTest(unittest.TestCase):
    def test_before_when_upper_negative(self):
        # local 差 50；o(B)-o(A) ∈ [-100,-60] => 差值 ∈ [-50,-10]
        solver = Solver([cal("c1", "A", "B", -100, -60)])
        r = compare_events(ev("e1", "A", 1000), ev("e2", "B", 1050), solver)
        self.assertEqual(r["status"], BEFORE)
        self.assertEqual((r["lower_ms"], r["upper_ms"]), (-50, -10))
        self.assertEqual(r["upper_calibration_ids"], ["c1"])

    def test_after_when_lower_positive(self):
        solver = Solver([cal("c2", "A", "B", 60, 100)])
        r = compare_events(ev("e1", "A", 1000), ev("e2", "B", 1050), solver)
        self.assertEqual(r["status"], AFTER)
        self.assertEqual((r["lower_ms"], r["upper_ms"]), (110, 150))

    def test_same_instant_when_interval_is_zero_point(self):
        # local 差 50；o(B)-o(A) 恰为 -50 => 差值恒为 0
        solver = Solver([cal("c", "A", "B", -50, -50)])
        r = compare_events(ev("e1", "A", 1000), ev("e2", "B", 1050), solver)
        self.assertEqual(r["status"], SAME)
        self.assertEqual((r["lower_ms"], r["upper_ms"]), (0, 0))

    def test_bounded_undetermined_when_interval_straddles_zero(self):
        solver = Solver([cal("c", "A", "B", -60, 60)])
        r = compare_events(ev("e1", "A", 1000), ev("e2", "B", 1050), solver)
        self.assertEqual(r["status"], BOUNDED_UNDETERMINED)
        self.assertEqual((r["lower_ms"], r["upper_ms"]), (-10, 110))

    def test_unbounded_cross_device_flagged_separately(self):
        solver = Solver([cal("c", "A", "B", 0, 10)])
        r = compare_events(ev("e1", "A", 1000), ev("e2", "C", 1050), solver)
        self.assertEqual(r["status"], UNBOUNDED_CROSS_DEVICE)
        self.assertTrue(r["cross_device"])
        self.assertIsNone(r["lower_ms"])
        self.assertIsNone(r["upper_ms"])

    def test_one_sided_bound_is_still_unbounded_status(self):
        # A-B 有界，但 B-C 无约束；A->C 完全不可达，两侧皆 None。
        solver = Solver([cal("c", "A", "B", 0, 10)])
        r = compare_events(ev("e1", "A", 0), ev("e2", "C", 0), solver)
        self.assertEqual(r["status"], UNBOUNDED_CROSS_DEVICE)

    def test_negative_local_times_and_offsets_allowed(self):
        solver = Solver([cal("c", "A", "B", -5, 5)])
        r = compare_events(ev("e1", "A", -100), ev("e2", "B", -100), solver)
        self.assertEqual(r["status"], BOUNDED_UNDETERMINED)
        self.assertEqual((r["lower_ms"], r["upper_ms"]), (-5, 5))

    def test_reject_non_event_arguments(self):
        with self.assertRaises(ValidationError):
            compare_events("not-an-event", ev("e2", "A", 1), Solver([]))


if __name__ == "__main__":
    unittest.main()
