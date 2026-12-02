"""求解内核单元测试：区间界、环形接缝、负环、演示场景精确数值。

运行：python -m unittest tests.test_solver -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.solver import (  # noqa: E402
    Projector,
    Seam,
    conflict_report,
    feasible,
    machine_interval,
    nearest_choice,
    solve_assignment,
    verify_assignment,
)


class TestIntervalClamp(unittest.TestCase):
    def test_single_machine_clamps_to_range(self):
        ps = [Projector(1, 0, 100)]
        self.assertEqual(nearest_choice(1, 50, ps, [], {}).gear, 50)
        self.assertEqual(nearest_choice(1, -5, ps, [], {}).gear, 0)
        self.assertEqual(nearest_choice(1, 150, ps, [], {}).gear, 100)
        ch = nearest_choice(1, 150, ps, [], {})
        self.assertEqual((ch.lo, ch.hi, ch.distance), (0, 100, 50))

    def test_chain_tightens_projection_interval(self):
        # x2 - x1 ∈ [20, 30]，两台范围均 [0,100]
        ps = [Projector(1, 0, 100), Projector(2, 0, 100)]
        seams = [Seam(1, 2, 20, 30)]

        iv1 = machine_interval(1, ps, seams, {})
        self.assertTrue(iv1.feasible)
        self.assertEqual((iv1.lo, iv1.hi), (0, 80))  # x1 ≤ x2 - 20 ≤ 80

        iv2 = machine_interval(2, ps, seams, {})
        self.assertTrue(iv2.feasible)
        self.assertEqual((iv2.lo, iv2.hi), (20, 100))  # x2 ≥ x1 + 20 ≥ 20

        self.assertEqual(nearest_choice(1, 90, ps, seams, {}).gear, 80)
        self.assertEqual(nearest_choice(1, 50, ps, seams, {}).gear, 50)
        self.assertEqual(nearest_choice(2, 5, ps, seams, {}).gear, 20)

    def test_fixed_machine_is_singleton(self):
        ps = [Projector(1, 0, 100)]
        iv = machine_interval(1, ps, [], {1: 77})
        self.assertEqual((iv.lo, iv.hi), (77, 77))


class TestRingSeams(unittest.TestCase):
    def test_feasible_triangle_ring_has_integer_solution(self):
        ps = [Projector(1, 0, 100), Projector(2, 0, 100), Projector(3, 0, 100)]
        # 三条边的定向差值之和恒为 0；下界和 -20 ≤ 0 ≤ 上界和 20
        ring = [
            Seam(1, 2, 0, 10, id=1),
            Seam(2, 3, 0, 10, id=2),
            Seam(3, 1, -20, 0, id=3),
        ]
        self.assertTrue(feasible(ps, ring, {}))
        assignment = solve_assignment(ps, ring, {})
        self.assertIsNotNone(assignment)
        self.assertEqual(verify_assignment(assignment, ps, ring), [])

    def test_inconsistent_ring_is_detected_as_negative_cycle(self):
        ps = [Projector(1, 0, 100), Projector(2, 0, 100), Projector(3, 0, 100)]
        # 环向三条差值下界之和 = 0+0+5 = 5 > 0，恒不可能闭合
        bad_ring = [
            Seam(1, 2, 0, 10),
            Seam(2, 3, 0, 10),
            Seam(3, 1, 5, 10),
        ]
        self.assertFalse(feasible(ps, bad_ring, {}))
        report = conflict_report(ps, bad_ring, {})
        self.assertIsNotNone(report)
        self.assertEqual(report["code"], "NEGATIVE_CYCLE")
        self.assertTrue(report["cycle"])

    def test_ring_with_offsets_and_narrow_range(self):
        # 环形接缝带非对称偏移，仍应能找到解
        ps = [Projector(1, 10, 90), Projector(2, 0, 80), Projector(3, 5, 70)]
        ring = [
            Seam(1, 2, -5, 5),
            Seam(2, 3, -5, 5),
            Seam(3, 1, -10, 10),
        ]
        self.assertTrue(feasible(ps, ring, {}))
        a = solve_assignment(ps, ring, {})
        self.assertEqual(verify_assignment(a, ps, ring), [])


class TestHeadlineDemoNumbers(unittest.TestCase):
    """与 app/demo.py、/docs 演示剧情完全一致的手工核算。"""

    def setUp(self):
        self.ps = [
            Projector(1, 0, 100),
            Projector(2, 0, 100),
            Projector(3, 0, 24),
        ]
        self.initial = [
            Seam(1, 2, -10, 10, id=1),
            Seam(2, 3, -10, 10, id=2),
            Seam(3, 1, -20, 20, id=3),
        ]
        self.rejected_correction = [
            Seam(1, 2, -10, 10),
            Seam(2, 3, -10, 10),
            Seam(3, 1, 15, 19),
        ]
        self.accepted_correction = [
            Seam(1, 2, -10, 10),
            Seam(2, 3, -10, 10),
            Seam(3, 1, 15, 20),
        ]

    def test_dispatch_picks_44_when_current_is_50(self):
        choice = nearest_choice(1, 50, self.ps, self.initial, {})
        self.assertIsNotNone(choice)
        self.assertEqual(choice.gear, 44)
        self.assertEqual((choice.lo, choice.hi), (0, 44))
        self.assertEqual(choice.distance, 6)

        # 固定 44 后存在唯一边界配套解 (44,34,24)
        assignment = solve_assignment(self.ps, self.initial, {1: 44})
        self.assertEqual(assignment[1], 44)
        self.assertEqual(verify_assignment(assignment, self.ps, self.initial), [])
        self.assertEqual(assignment, {1: 44, 2: 34, 3: 24})

    def test_correction_15_19_conflicts_with_fixed_44_negative_cycle_minus_1(self):
        self.assertFalse(feasible(self.ps, self.rejected_correction, {1: 44}))
        report = conflict_report(self.ps, self.rejected_correction, {1: 44})
        self.assertIsNotNone(report)
        # 负环：Z→机号3(24) + 机号3→机号1(19) + 机号1→Z(-44) = -1
        self.assertEqual(report["cycle_total_weight"], -1)
        descs = " | ".join(item["constraint"] for item in report["cycle"])
        self.assertIn("机号3", descs)

    def test_correction_15_20_is_compatible_and_forces_rest(self):
        self.assertTrue(feasible(self.ps, self.accepted_correction, {1: 44}))
        report = conflict_report(self.ps, self.accepted_correction, {1: 44})
        self.assertIsNone(report)

        c2 = nearest_choice(2, 100, self.ps, self.accepted_correction, {1: 44})
        self.assertEqual(c2.gear, 34)
        c3 = nearest_choice(3, 0, self.ps, self.accepted_correction, {1: 44, 2: 34})
        self.assertEqual(c3.gear, 24)

        final = {1: 44, 2: 34, 3: 24}
        self.assertEqual(verify_assignment(final, self.ps, self.accepted_correction), [])

    def test_correction_is_globally_feasible_without_the_order(self):
        # 关键语义：更正 [15,19] 本身在「未发单」世界里有解，
        # 正是已发固定档 44 使其被退回（而非接缝集合天然无解）。
        self.assertTrue(feasible(self.ps, self.rejected_correction, {}))
        alt = solve_assignment(self.ps, self.rejected_correction, {})
        self.assertEqual(verify_assignment(alt, self.ps, self.rejected_correction), [])
        self.assertNotEqual(alt[1], 44)


if __name__ == "__main__":
    unittest.main(verbosity=2)
