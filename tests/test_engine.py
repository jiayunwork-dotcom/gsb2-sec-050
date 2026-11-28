"""差分约束引擎测试：可行性、负环证据、最紧界与证书。"""

import unittest

from forensic_timeline import Calibration, ConflictError, Solver, ValidationError


def cal(cid, a, b, low, high):
    return Calibration(id=cid, device_a=a, device_b=b, low_ms=low, high_ms=high)


class FeasibilityTest(unittest.TestCase):
    def test_empty_solver_is_feasible(self):
        Solver([]).check_feasible()

    def test_simple_interval_feasible(self):
        solver = Solver([cal("c1", "A", "B", -100, -60)])
        solver.check_feasible()
        bound = solver.offset_bounds("A", "B")
        self.assertEqual((bound.lower_ms, bound.upper_ms), (-100, -60))
        self.assertEqual(bound.lower_certs, ["c1"])
        self.assertEqual(bound.upper_certs, ["c1"])

    def test_contradictory_pair_raises_with_evidence_ids(self):
        # o(B)-o(A) ∈ [0,10] 且 o(B)-o(A) ∈ [20,30]，无法同时成立。
        solver = Solver([cal("bad1", "A", "B", 0, 10), cal("bad2", "A", "B", 20, 30)])
        with self.assertRaises(ConflictError) as ctx:
            solver.check_feasible()
        self.assertEqual(set(ctx.exception.calibration_ids), {"bad1", "bad2"})

    def test_three_cycle_negative_returns_cycle_calibrations(self):
        # 环：B-A<=10, C-B<=10, A-C<=-21 => 0 <= -1，矛盾。
        solver = Solver(
            [
                cal("x", "A", "B", 0, 10),
                cal("y", "B", "C", 0, 10),
                cal("z", "C", "A", 21, 100),  # o(A)-o(C) ∈ [-100,-21]
            ]
        )
        with self.assertRaises(ConflictError) as ctx:
            solver.check_feasible()
        self.assertEqual(set(ctx.exception.calibration_ids), {"x", "y", "z"})

    def test_unreachable_devices_have_no_bounds(self):
        solver = Solver([cal("c1", "A", "B", 0, 10)])
        bound = solver.offset_bounds("A", "Z")
        self.assertIsNone(bound.lower_ms)
        self.assertIsNone(bound.upper_ms)
        bound2 = solver.offset_bounds("A", "B")
        self.assertEqual((bound2.lower_ms, bound2.upper_ms), (0, 10))


class TightestBoundTest(unittest.TestCase):
    def test_chained_intervals_compose_tightest_bounds(self):
        # o(B)-o(A) ∈ [0,10], o(C)-o(B) ∈ [0,10] => o(C)-o(A) ∈ [0,20]
        solver = Solver([cal("ab", "A", "B", 0, 10), cal("bc", "B", "C", 0, 10)])
        bound = solver.offset_bounds("A", "C")
        self.assertEqual((bound.lower_ms, bound.upper_ms), (0, 20))
        self.assertEqual(set(bound.upper_certs), {"ab", "bc"})
        self.assertEqual(set(bound.lower_certs), {"ab", "bc"})

    def test_redundant_wide_constraint_does_not_loosen_bounds(self):
        solver = Solver(
            [
                cal("tight", "A", "B", 5, 8),
                cal("wide", "A", "B", 0, 100),
            ]
        )
        bound = solver.offset_bounds("A", "B")
        self.assertEqual((bound.lower_ms, bound.upper_ms), (5, 8))

    def test_certificate_path_sums_to_bound(self):
        solver = Solver(
            [
                cal("ab", "A", "B", -4, 10),
                cal("bc", "B", "C", -6, 20),
            ]
        )
        bound = solver.offset_bounds("A", "C")
        # 上界 10+20=30；下界 -4 + -6 = -10
        self.assertEqual((bound.lower_ms, bound.upper_ms), (-10, 30))
        # 用证书里的校准手工重算，界必须一致。
        cals = {c.id: c for c in [cal("ab", "A", "B", -4, 10), cal("bc", "B", "C", -6, 20)]}
        upper_sum = sum(cals[i].high_ms for i in bound.upper_certs)
        lower_sum = sum(cals[i].low_ms for i in bound.lower_certs)
        self.assertEqual(upper_sum, 30)
        self.assertEqual(lower_sum, -10)

    def test_back_path_gives_lower_bound(self):
        # A->B 上界 5；另有 B->A 上界 -2，即 o(A)-o(B) <= -2 => o(B)-o(A) >= 2
        solver = Solver(
            [
                cal("ab", "A", "B", 2, 5),
            ]
        )
        bound = solver.offset_bounds("A", "B")
        self.assertEqual((bound.lower_ms, bound.upper_ms), (2, 5))


class ModelValidationTest(unittest.TestCase):
    def test_reject_non_integer_and_bool(self):
        with self.assertRaises(ValidationError):
            Calibration(id="c", device_a="A", device_b="B", low_ms=1.5, high_ms=2)
        with self.assertRaises(ValidationError):
            Calibration(id="c", device_a="A", device_b="B", low_ms=True, high_ms=2)

    def test_reject_bad_interval_and_same_device(self):
        with self.assertRaises(ValidationError):
            Calibration(id="c", device_a="A", device_b="A", low_ms=0, high_ms=1)
        with self.assertRaises(ValidationError):
            Calibration(id="c", device_a="A", device_b="B", low_ms=10, high_ms=1)


if __name__ == "__main__":
    unittest.main()
