"""Layer ownership at the point where an NLA operation could discard a strip."""

import unittest

import bpy

import rigs
from guitar_rig.core import keys, prepjob, solver
from guitar_rig.core.baker import ROOT_PARENT_PROP
from test_baker import BakeTest, animate
from test_guitar import reset_scene
from test_prepjob import perform


def manual_strip(owner, track):
    action = bpy.data.actions.new('Hand edit')
    keys.write(keys.Channels(action, owner).new('location', 0, 'Manual'), [1, 8], [0.01, 0.02])
    return track.strips.new('Hand edit', 50, action)


def stack(owner):
    return [(track.as_pointer(), track.name, track.mute,
             [(strip.as_pointer(), strip.action.session_uid) for strip in track.strips])
            for track in owner.animation_data.nla_tracks]


class LayerTest(BakeTest):
    build_rig = staticmethod(rigs.mmd)

    def setUp(self):
        super().setUp()
        frames = range(1, 13)
        animate(self.obj, self.root, frames=frames)
        perform(self.obj, frames=frames, elbow=0.0)

    def test_reapply_and_remove_prep_reject_manual_keys_before_ending_preview(self):
        bpy.ops.gtr.apply_prep()
        bpy.ops.gtr.bake()
        track, _ = keys.bake_strips(self.obj)[keys.PREP]
        track.name = 'Edited take'
        manual_strip(self.obj, track)
        preview = solver.solve(bpy.context, self.rig)
        before = stack(self.obj), set(bpy.data.actions), self.settings.prep.serial
        for op in (bpy.ops.gtr.apply_prep, bpy.ops.gtr.remove_prep):
            with self.subTest(op=op.idname()):
                with self.assertRaisesRegex(RuntimeError, 'Edited take.*GuitarPrep.*separate'):
                    op()
                self.assertEqual((stack(self.obj), set(bpy.data.actions), self.settings.prep.serial), before)
                self.assertIs(solver.shown_result(self.scene), preview)
        bpy.ops.gtr.clear_solve()

    def test_prep_rechecks_edits_during_sampling_before_writing(self):
        bpy.ops.gtr.apply_prep()
        track, _ = keys.bake_strips(self.obj)[keys.PREP]
        serial = self.settings.prep.serial
        self.scene.frame_set(4, subframe=0.5)
        job = prepjob.PrepJob(bpy.context, self.rig)
        job.step(bpy.context)
        action = manual_strip(self.obj, track).action
        actions = set(bpy.data.actions)
        with self.assertRaisesRegex(prepjob.PrepError, 'GuitarPrep.*separate'):
            job.run(bpy.context)
        self.assertEqual(set(bpy.data.actions), actions)
        self.assertEqual(self.settings.prep.serial, serial)
        self.assertEqual((self.scene.frame_current, self.scene.frame_subframe), (4, 0.5))
        self.assertFalse(track.mute)
        self.assertEqual(track.strips[1].action, action)

    def test_remove_bake_checks_guitar_before_touching_character_or_parent(self):
        bpy.ops.gtr.bake()
        track, _ = keys.bake_strips(self.root)[keys.GUITAR]
        manual_strip(self.root, track)
        preview = solver.solve(bpy.context, self.rig)
        before = stack(self.obj), stack(self.root), set(bpy.data.actions), self.settings.diagnostics
        with self.assertRaisesRegex(RuntimeError, 'GTR_ROOT.*GuitarBake.*separate'):
            bpy.ops.gtr.remove_bake()
        self.assertEqual((stack(self.obj), stack(self.root), set(bpy.data.actions), self.settings.diagnostics), before)
        self.assertEqual(self.root.parent, self.obj)
        self.assertIn(ROOT_PARENT_PROP, self.root)
        self.assertIs(solver.shown_result(self.scene), preview)
        bpy.ops.gtr.clear_solve()

    def test_remove_bake_protects_unrecognized_strips_on_refine(self):
        bpy.ops.gtr.bake()
        track, _ = keys.bake_strips(self.obj)[keys.REFINE]
        action = manual_strip(self.obj, track).action
        action[keys.TAG] = 'UNKNOWN'
        before = stack(self.obj)
        with self.assertRaisesRegex(RuntimeError, 'GuitarRefine.*separate'):
            bpy.ops.gtr.remove_bake()
        self.assertEqual(stack(self.obj), before)
        self.assertEqual(action.users, 1)

    def test_prep_and_refine_on_one_track_cannot_be_removed_as_either_layer(self):
        bpy.ops.gtr.apply_prep()
        bpy.ops.gtr.bake()
        layers = keys.bake_strips(self.obj)
        refine, strip = layers[keys.REFINE]
        action = strip.action
        keys.write(keys.Channels(action, self.obj).new('location', 0, 'Correction'), [1, 8], [0.0, 0.01])
        self.obj.animation_data.nla_tracks.remove(refine)
        layers[keys.PREP][0].strips.new('Correction', 50, action)
        before = stack(self.obj), stack(self.root)
        for op in (bpy.ops.gtr.remove_bake, bpy.ops.gtr.remove_prep):
            with self.subTest(op=op.idname()):
                with self.assertRaisesRegex(RuntimeError, 'separate'):
                    op()
                self.assertEqual((stack(self.obj), stack(self.root)), before)
                self.assertEqual(action.users, 1)

    def test_remove_keeps_same_named_user_track_and_externally_referenced_action(self):
        bpy.ops.gtr.bake()
        tracks = self.obj.animation_data.nla_tracks
        bake, strip = keys.bake_strips(self.obj)[keys.ARM]
        action = strip.action
        bake.strips.new('Repeat', 50, action)
        manual = tracks.new()
        manual.name = bake.name
        manual.mute = True
        edit = manual_strip(self.obj, manual).action
        other = bpy.data.objects.new('Other take', None)
        other.animation_data_create().nla_tracks.new().strips.new('Shared bake', 1, action)
        self.assertEqual(bpy.ops.gtr.remove_bake(), {'FINISHED'})
        self.assertEqual(list(tracks), [manual])
        self.assertTrue(manual.mute)
        self.assertEqual(manual.strips[0].action, edit)
        self.assertEqual(action.users, 1)

    def test_remove_bake_leaves_an_unrelated_mixed_prep_track_intact(self):
        bpy.ops.gtr.apply_prep()
        bpy.ops.gtr.bake()
        track, _ = keys.bake_strips(self.obj)[keys.PREP]
        manual_strip(self.obj, track)
        before = stack(self.obj)[:2]
        self.assertEqual(bpy.ops.gtr.remove_bake(), {'FINISHED'})
        self.assertEqual(stack(self.obj), before)

    def test_remove_refuses_tweak_mode_before_deleting_any_owner(self):
        bpy.ops.gtr.apply_prep()
        bpy.ops.gtr.bake()
        for owner, role, op in ((self.obj, keys.PREP, bpy.ops.gtr.remove_prep),
                                (self.root, keys.GUITAR, bpy.ops.gtr.remove_bake)):
            with self.subTest(role=role):
                data = owner.animation_data
                track, strip = keys.bake_strips(owner)[role]
                data.nla_tracks.active = track
                strip.select = True
                data.use_tweak_mode = True
                try:
                    self.assertTrue(data.use_tweak_mode)
                    before = stack(self.obj), stack(self.root)
                    with self.assertRaisesRegex(RuntimeError, 'NLA tweak mode'):
                        op()
                    self.assertEqual((stack(self.obj), stack(self.root)), before)
                finally:
                    data.use_tweak_mode = False


class SourceTrackTest(unittest.TestCase):
    def setUp(self):
        reset_scene()
        self.obj = bpy.data.objects.new('Source', None)
        self.obj.keyframe_insert('location', frame=1)
        self.obj.keyframe_insert('location', frame=10)
        self.data = self.obj.animation_data
        self.action = self.data.action
        self.source = keys.push_down(self.obj)

    def test_ambiguous_source_track_is_not_chosen_by_index(self):
        duplicate = self.data.nla_tracks.new()
        duplicate.name = self.source.name
        duplicate.strips.new('Repeat', 20, self.action)
        before = stack(self.obj)
        self.assertIsNone(keys.restore_pushed(self.obj))
        self.assertEqual(stack(self.obj), before)
        self.assertIsNone(self.data.action)

    def test_same_track_name_with_a_different_action_does_not_block_restore(self):
        manual = self.data.nla_tracks.new()
        manual.name = self.source.name
        edit = manual_strip(self.obj, manual).action
        self.assertEqual(keys.restore_pushed(self.obj), self.action)
        self.assertEqual(list(self.data.nla_tracks), [manual])
        self.assertEqual(manual.strips[0].action, edit)

    def test_retimed_source_stays_in_the_nla(self):
        self.source.strips[0].frame_start_ui = 23
        self.assertIsNone(keys.restore_pushed(self.obj))
        self.assertEqual(self.source.strips[0].frame_start, 23)
        self.assertIsNone(self.data.action)

    def test_source_with_keyed_influence_stays_in_the_nla(self):
        strip = self.source.strips[0]
        strip.use_animated_influence = True
        strip.influence = 0.3
        strip.keyframe_insert('influence', frame=5)
        self.assertIsNone(keys.restore_pushed(self.obj))
        self.assertEqual(len(strip.fcurves[0].keyframe_points), 2)
