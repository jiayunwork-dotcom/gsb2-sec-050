"""事件链假设测试：登记、判定、版本 pin、导出与离线见证复核。

沿用例卷夹具：同一组事件与校准，校准先给出旧区间再更正，验证旧版查询与
旧包复核仍按当时的证据。
"""

import json
import tempfile
import unittest
from pathlib import Path

from forensic_timeline import (
    DOES_NOT_HOLD,
    NECESSARILY_HOLDS,
    POSSIBLY_HOLDS,
    Store,
    ValidationError,
    build_export,
    evaluate_hypothesis,
    recalc_hypotheses,
    verify_export,
)
from forensic_timeline.hypothesis import (
    chain_exists,
    solve_constraints,
    calibration_constraints,
)
from forensic_timeline.models import Calibration, Event, Hypothesis


class _CaseFixture(unittest.TestCase):
    """与 tests/test_export.py 等价的案卷夹具，额外登记一条假设。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "case")
        self.store.init()
        self.store.commit(
            {
                "add_events": [
                    {"id": "e1", "device": "A", "local_ms": 1000},
                    {"id": "e2", "device": "B", "local_ms": 1050},
                    {"id": "e3", "device": "A", "local_ms": 1000},
                    {"id": "e4", "device": "B", "local_ms": 9080},
                    {"id": "e5", "device": "C", "local_ms": 5000},
                ]
            }
        )
        self.v_old = self.store.commit(
            {
                "add_calibrations": [
                    {"id": "c1", "device_a": "A", "device_b": "B", "low_ms": -100, "high_ms": -60}
                ]
            }
        )
        # 在旧证据版本上登记假设：e1(A) 之后 90~140ms 内出现 e2(B)。
        self.v_old_with_hyp = self.store.commit(
            {
                "add_hypotheses": [
                    {
                        "name": "e1-then-e2",
                        "groups": [["e1"], ["e2"]],
                        "intervals": [[90, 140]],
                    }
                ]
            }
        )
        self.v_corrected = self.store.commit(
            {
                "replace_calibrations": [
                    {"id": "c1", "device_a": "A", "device_b": "B", "low_ms": 60, "high_ms": 100}
                ]
            }
        )


class HypothesisRegistrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "case")
        self.store.init()

    def _seed(self):
        return self.store.commit(
            {"add_events": [
                {"id": "e1", "device": "A", "local_ms": 0},
                {"id": "e2", "device": "B", "local_ms": 0},
            ]}
        )

    def test_hypothesis_can_reference_events_added_in_same_batch(self):
        v = self.store.commit(
            {
                "add_events": [
                    {"id": "x1", "device": "A", "local_ms": 0},
                    {"id": "x2", "device": "B", "local_ms": 10},
                ],
                "add_hypotheses": [
                    {"name": "h", "groups": [["x1"], ["x2"]], "intervals": [[0, 20]]}
                ],
            }
        )
        loaded = self.store.load_version(v)
        self.assertEqual(set(loaded.hypotheses), {"h"})

    def test_duplicate_or_empty_name_rejected(self):
        self._seed()
        spec = {"groups": [["e1"], ["e2"]], "intervals": [[0, 1]]}
        with self.assertRaises(ValidationError):
            self.store.commit({"add_hypotheses": [{**spec, "name": ""}]})
        with self.assertRaises(ValidationError):
            self.store.commit(
                {"add_hypotheses": [{**spec, "name": "dup"}, {**spec, "name": "dup"}]}
            )
        self.store.commit({"add_hypotheses": [{**spec, "name": "dup"}]})
        with self.assertRaises(ValidationError):
            self.store.commit({"add_hypotheses": [{**spec, "name": "dup"}]})

    def test_unknown_event_rejects_whole_batch(self):
        head = self.store.head_version()
        with self.assertRaises(ValidationError):
            self.store.commit(
                {
                    "add_events": [{"id": "new", "device": "A", "local_ms": 0}],
                    "add_hypotheses": [
                        {"name": "h", "groups": [["new"], ["ghost"]], "intervals": [[0, 1]]}
                    ],
                }
            )
        self.assertEqual(self.store.head_version(), head)
        # 同批新增的事件也不得留下。
        with self.assertRaises(ValidationError):
            self.store.load_version(head + 1)

    def test_malformed_definitions_rejected(self):
        self._seed()
        bad = [
            {"name": "h", "groups": [["e1"]], "intervals": []},                       # 少于两组
            {"name": "h", "groups": [["e1"], []], "intervals": [[0, 1]]},             # 空组
            {"name": "h", "groups": [["e1"], ["e2"]]},                                 # 缺区间
            {"name": "h", "groups": [["e1"], ["e2"]], "intervals": [[0, 1], [0, 1]]}, # 区间过多
            {"name": "h", "groups": [["e1"], ["e2"]], "intervals": [[5, 1]]},         # 下界>上界
            {"name": "h", "groups": [["e1"], ["e2"]], "intervals": [[-1, 1]]},        # 负端点
            {"name": "h", "groups": [["e1"], ["e2"]], "intervals": [[0, 1.5]]},       # 非整数
            {"name": "h", "groups": [["e1"], ["e1"]], "intervals": [[0, 1]], "x": 1}, # 未知字段
        ]
        for spec in bad:
            with self.assertRaises(ValidationError, msg=spec):
                self.store.commit({"add_hypotheses": [spec]})


class HypothesisDecisionTest(unittest.TestCase):
    """用不同偏移选链的语义：必然 / 可能 / 不成立。"""

    def setUp(self):
        self.events = {
            "a1": Event("a1", "A", 0),
            "a2": Event("a2", "A", 50),
            "b1": Event("b1", "B", 100),
        }

    def test_necessarily_holds_for_every_offset(self):
        # o(B)-o(A) 固定为 0；a1 -> b1 恒为 100ms。
        cals = [Calibration("c", "A", "B", 0, 0)]
        h = Hypothesis("h", (("a1",), ("b1",)), ((100, 100),))
        result = evaluate_hypothesis(h, self.events, cals)
        self.assertEqual(result["status"], NECESSARILY_HOLDS)
        self.assertIsNone(result["failing_witness"])
        witness = result["satisfying_witness"]
        self.assertEqual(witness["chain"], ["a1", "b1"])
        self.assertEqual(witness["offsets"], {"A": 0, "B": 0})

    def test_possibly_holds_with_both_witnesses(self):
        # 偏移自由：一部分偏移能选出链，另一部分不能。
        h = Hypothesis("h", (("a1",), ("b1",)), ((100, 100),))
        result = evaluate_hypothesis(h, self.events, [])
        self.assertEqual(result["status"], POSSIBLY_HOLDS)
        sat = result["satisfying_witness"]
        fail = result["failing_witness"]
        self.assertEqual(sat["chain"], ["a1", "b1"])
        self.assertFalse(chain_exists(h, self.events, fail["offsets"]))
        self.assertTrue(chain_exists(h, self.events, sat["offsets"]))

    def test_different_offsets_can_choose_different_chains(self):
        # 校准把 Δ=o(B)-o(A) 限制在 [0,100]；区间 [100,150] 下
        # Δ∈[0,50] 选 a1、Δ∈[50,100] 选 a2，合起来覆盖全部偏移 -> 必然成立。
        cals = [Calibration("c", "A", "B", 0, 100)]
        h = Hypothesis("h", (("a1", "a2"), ("b1",)), ((100, 150),))
        result = evaluate_hypothesis(h, self.events, cals)
        self.assertEqual(result["status"], NECESSARILY_HOLDS)
        # 不同偏移确实能选出不同的链。
        self.assertTrue(chain_exists(h, self.events, {"A": 0, "B": 0}))
        self.assertTrue(chain_exists(h, self.events, {"A": 0, "B": 100}))
        self.assertFalse(chain_exists(h, self.events, {"A": 0, "B": 200}))

    def test_does_not_hold_when_no_chain_for_any_offset(self):
        cals = [Calibration("c", "A", "B", 0, 0)]
        h = Hypothesis("h", (("a2",), ("b1",)), ((100, 100),))  # 恒为 50ms
        result = evaluate_hypothesis(h, self.events, cals)
        self.assertEqual(result["status"], DOES_NOT_HOLD)
        self.assertIsNone(result["satisfying_witness"])
        self.assertFalse(chain_exists(h, self.events, result["failing_witness"]["offsets"]))

    def test_same_event_cannot_be_used_twice(self):
        # 两个组都只含 a1；同一编号在整条链中只能用一次 -> 永远选不出链。
        h = Hypothesis("h", (("a1",), ("a1",)), ((0, 0),))
        result = evaluate_hypothesis(h, self.events, [])
        self.assertEqual(result["status"], DOES_NOT_HOLD)
        self.assertIsNone(result["satisfying_witness"])

    def test_reuse_exclusion_prefers_a_fresh_event(self):
        # 第二组优先选 a1 会因重复被排除，必须改用本组的 b1。
        h = Hypothesis("h", (("a1",), ("a1", "b1")), ((100, 100),))
        result = evaluate_hypothesis(h, self.events, [])
        self.assertEqual(result["satisfying_witness"]["chain"], ["a1", "b1"])
        self.assertEqual(len(set(result["satisfying_witness"]["chain"])), 2)

    def test_only_some_offsets_hold_is_possible_not_necessary(self):
        # 校准允许 o(B)-o(A) ∈ [0, 300]，链要求差值 100：部分偏移可选，部分不能。
        cals = [Calibration("c", "A", "B", 0, 300)]
        h = Hypothesis("h", (("a1",), ("b1",)), ((100, 100),))
        result = evaluate_hypothesis(h, self.events, cals)
        self.assertEqual(result["status"], POSSIBLY_HOLDS)
        self.assertIsNotNone(result["failing_witness"])


class HypothesisVersioningTest(_CaseFixture):
    def test_default_query_uses_head_and_old_version_is_pinned(self):
        # 旧证据 o(B)-o(A)∈[-100,-60]：e2 晚 e1 10~50ms，区间 [90,140] 不成立。
        old = self.store.load_version(self.v_old_with_hyp)
        old_result = old.evaluate_hypothesis("e1-then-e2")
        self.assertEqual(old_result["status"], DOES_NOT_HOLD)

        # 更正后 HEAD 用新证据 o(B)-o(A)∈[60,100]：e2 晚 e1 110~150ms，
        # 与 [90,140] 有交集，部分偏移成立 -> 可能成立。
        head = self.store.load_version()
        head_result = head.evaluate_hypothesis("e1-then-e2")
        self.assertEqual(head_result["status"], POSSIBLY_HOLDS)
        # 旧版查询仍按旧证据，且只加载旧版校准。
        self.assertEqual(set(old.calibrations), {"c1"})
        self.assertEqual(old.calibrations["c1"].low_ms, -100)
        self.assertEqual(head.calibrations["c1"].low_ms, 60)

    def test_unknown_hypothesis_rejected(self):
        with self.assertRaises(ValidationError):
            self.store.load_version().evaluate_hypothesis("nope")


class HypothesisExportTest(_CaseFixture):
    def test_export_with_hypothesis_recalculates_offline(self):
        export = build_export(
            self.store.load_version(self.v_old_with_hyp), [("e1", "e2")], ["e1-then-e2"]
        )
        self.assertEqual(export["pinned_version"], self.v_old_with_hyp)
        self.assertEqual(export["hypotheses"], ["e1-then-e2"])
        self.assertEqual(
            [h["name"] for h in export["snapshot"]["hypotheses"]], ["e1-then-e2"]
        )
        # 断言外层校准确为旧证据。
        self.assertEqual(export["snapshot"]["calibrations"][0]["low_ms"], -100)

        self.assertEqual(recalc_hypotheses(export), export["hypothesis_results"])
        report = verify_export(export)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["hypothesis_count"], 1)

    def test_export_without_hypothesis_keeps_old_shape(self):
        export = build_export(self.store.load_version(self.v_old_with_hyp), [("e1", "e2")])
        self.assertEqual(export["export_format"], "forensic-timeline-export/1")
        self.assertNotIn("hypotheses", export)
        self.assertTrue(verify_export(export)["ok"])

    def test_old_package_ignores_later_correction(self):
        export = build_export(
            self.store.load_version(self.v_old_with_hyp), [], ["e1-then-e2"]
        )
        stored = export["hypothesis_results"][0]
        # 之后补充校准或前进 HEAD，不改写包内内容，复核仍通过。
        self.store.commit(
            {"add_events": [{"id": "later", "device": "C", "local_ms": 1}]}
        )
        report = verify_export(export)
        self.assertTrue(report["ok"], report)
        self.assertEqual(export["hypothesis_results"][0], stored)

    def test_alternative_valid_witness_still_verifies(self):
        export = build_export(
            self.store.load_version(self.v_old_with_hyp), [], ["e1-then-e2"]
        )
        # 换成另一组同样有效、满足旧版校准的偏移见证；结论不变应仍通过。
        result = export["hypothesis_results"][0]
        self.assertEqual(result["status"], DOES_NOT_HOLD)
        result["failing_witness"]["offsets"] = {"A": 0, "B": -80, "C": 0}
        report = verify_export(export)
        self.assertTrue(report["ok"], report)

    def test_tampered_witness_is_rejected(self):
        export = build_export(
            self.store.load_version(self.v_old_with_hyp), [], ["e1-then-e2"]
        )
        # 声称不成立，却给出违反包内校准的偏移。
        export["hypothesis_results"][0]["failing_witness"]["offsets"] = {
            "A": 0, "B": 9999, "C": 0
        }
        report = verify_export(export)
        self.assertFalse(report["ok"])
        self.assertIn("e1-then-e2", report["witness_issues"])

    def test_tampered_status_is_rejected(self):
        export = build_export(
            self.store.load_version(self.v_old_with_hyp), [], ["e1-then-e2"]
        )
        export["hypothesis_results"][0]["status"] = NECESSARILY_HOLDS
        report = verify_export(export)
        self.assertFalse(report["ok"])
        self.assertEqual(len(report["hypothesis_mismatches"]), 1)

    def test_json_roundtrip(self):
        export = build_export(
            self.store.load_version(self.v_old_with_hyp), [("e1", "e2")], ["e1-then-e2"]
        )
        restored = json.loads(json.dumps(export, ensure_ascii=False))
        self.assertTrue(verify_export(restored)["ok"])


if __name__ == "__main__":
    unittest.main()
