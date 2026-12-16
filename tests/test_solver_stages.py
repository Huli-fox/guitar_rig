"""Cross-stage invariants of the per-frame solve."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import bpy

from guitar_rig.core import solver
from guitar_rig.core.solve import sampling, state
from guitar_rig.rig import build
from test_solve import setup_scene


class SolveStagesTest(unittest.TestCase):
    def setUp(self):
        _, self.root = setup_scene()
        self.scene = bpy.context.scene
        settings = self.scene.gtr
        settings.mode = 'ALIGN'
        settings.use_filters = settings.use_filter_targets = True
        self.rig = build.find(settings)
        self.addCleanup(self.rig.set_active, False)
        self.setup = sampling.prepare(bpy.context, self.rig)
        self.pose = sampling.sample_pose(bpy.context, self.rig, self.setup)
        self.state = state.SolveState.new(self.setup.fps)
        self.update = Mock(wraps=bpy.context.view_layer.update)
        self.context = SimpleNamespace(scene=self.scene, view_layer=SimpleNamespace(update=self.update))

    def solve(self):
        return solver.solve_pose(self.context, self.rig, self.setup, self.pose, self.state, show_guitar=False)

    def test_one_update_per_pass_and_explicit_commit(self):
        before = self.root.matrix_world.copy()
        result = self.solve()
        self.assertIsNone(result.neck)
        self.assertEqual(self.update.call_count, result.iterations)
        self.assertEqual(self.root.matrix_world, before)
        bank = self.state.bank
        self.assertIn(('TARGET', 'L'), bank.pending)
        self.assertIn(('TARGET', 'R'), bank.pending)
        self.assertTrue(all(hook.state is None for hook in bank.filters.values()))
        self.state.commit(result)
        self.assertEqual(bank.pending, {})
        self.assertTrue(all(hook.state is not None for hook in bank.filters.values()))

    def test_failed_ik_evaluation_preserves_previous_frame(self):
        self.state.commit(self.solve())
        bank = self.state.bank
        committed = {key: hook.state for key, hook in bank.filters.items()}
        holding = self.state.holding.copy()

        def fail():
            self.assertTrue(bank.pending)
            raise RuntimeError('evaluation failed')

        self.update.side_effect = fail
        with self.assertRaisesRegex(RuntimeError, 'evaluation failed'):
            self.solve()
        self.assertEqual(bank.pending, {})
        self.assertEqual(self.state.holding, holding)
        for key, previous in committed.items():
            self.assertIs(bank.filters[key].state, previous)
        for constraints in (self.rig.ik, self.rig.bend, self.rig.wrist):
            self.assertTrue(all(constraint.influence == 0.0 for constraint in constraints.values()))
