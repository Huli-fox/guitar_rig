"""Layer ownership at the point where an NLA operation could discard a strip."""

import unittest

import bpy

import rigs
from guitar_rig.core import baker, keys, prepjob, solver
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

    def test_bottom_refine_animation_is_not_lost_on_rebake(self):
        bpy.ops.gtr.bake()
        tracks = self.root.animation_data.nla_tracks
        tracks.remove(tracks['GuitarBake'])
        strip = tracks[0].strips[0]
        strip.use_animated_influence = True
        for frame, influence in ((1, 0.2), (6, 0.8)):
            strip.influence = influence
            strip.keyframe_insert('influence', frame=frame)
        curve = strip.fcurves[0]
        points = [point.co[:] for point in curve.keyframe_points]
        preview = solver.solve(bpy.context, self.rig)
        before = stack(self.obj), stack(self.root), set(bpy.data.actions)
        with self.assertRaisesRegex(baker.BakeError, 'GuitarRefine.*below'):
            baker.BakeJob(bpy.context, self.rig).run(bpy.context)
        self.assertIs(solver.shown_result(self.scene), preview)
        self.assertEqual((stack(self.obj), stack(self.root), set(bpy.data.actions)), before)
        self.assertEqual([point.co[:] for point in curve.keyframe_points], points)
        bpy.ops.gtr.clear_solve()

    def test_plain_bottom_refine_keeps_its_strip_name_and_action(self):
        bpy.ops.gtr.bake()
        tracks = self.root.animation_data.nla_tracks
        tracks.remove(tracks['GuitarBake'])
        strip = tracks[0].strips[0]
        strip.name = 'My guitar corrections'
        action = strip.action
        second = action.copy()
        tracks.new().strips.new('Later corrections', 1, second)
        for layer in tracks:
            clip = layer.strips[0]
            clip.use_auto_blend = False
            clip.blend_in, clip.blend_out = 2.0, 3.0
        self.assertEqual(bpy.ops.gtr.bake(), {'FINISHED'})
        self.assertEqual(tracks[0].strips[0].action[keys.TAG], keys.GUITAR)
        self.assertEqual(tracks[1].strips[0].name, 'My guitar corrections')
        self.assertEqual(tracks[1].strips[0].action, action)
        self.assertEqual(tracks[2].strips[0].action, second)
        for layer in list(tracks)[1:]:
            clip = layer.strips[0]
            self.assertEqual((clip.use_auto_blend, clip.blend_in, clip.blend_out), (False, 2.0, 3.0))

    def test_lifting_multiple_refines_keeps_scene_trim_independent_of_action_range(self):
        bpy.ops.gtr.bake()
        tracks = self.root.animation_data.nla_tracks
        tracks.remove(tracks['GuitarBake'])
        action = tracks[0].strips[0].action.copy()
        channels = keys.Channels(action, self.root)
        keys.write(channels.new('location', 0, 'Correction'), [1, 12], [0.9, 0.9])
        strip = tracks.new().strips.new('Trimmed', 1, action)
        if channels.slot is not None:
            strip.action_slot = channels.slot
        strip.blend_type, strip.extrapolation = 'COMBINE', 'NOTHING'
        strip.frame_end = 5
        self.assertEqual(bpy.ops.gtr.bake(), {'FINISHED'})
        moved = tracks[2].strips[0]
        self.assertEqual(moved.action, action)
        self.assertEqual((moved.frame_end, moved.action_frame_end), (5, 12))
        for frame, correction in ((4, 0.9), (7, 0.0)):
            moved.mute = False
            self.scene.frame_set(frame)
            position = self.root.location.x
            moved.mute = True
            self.scene.frame_set(frame)
            self.assertAlmostEqual(position - self.root.location.x, correction, places=5)

    def test_solo_is_rejected_before_sampling_and_rechecked_before_writing(self):
        bpy.ops.gtr.bake()
        arm = keys.bake_strips(self.obj)[keys.ARM][0]
        arm.is_solo = True
        before = stack(self.obj), stack(self.root), set(bpy.data.actions)
        for job in (baker.BakeJob, prepjob.PrepJob):
            with self.subTest(job=job.__name__), self.assertRaisesRegex(ValueError, 'solo'):
                job(bpy.context, self.rig)
        self.assertTrue(arm.is_solo)
        arm.is_solo = False
        job = baker.BakeJob(bpy.context, self.rig)
        job.step(bpy.context)
        guitar = keys.bake_strips(self.root)[keys.GUITAR][0]
        guitar.is_solo = True
        with self.assertRaisesRegex(baker.BakeError, 'solo'):
            job.run(bpy.context)
        self.assertTrue(guitar.is_solo)
        self.assertEqual((stack(self.obj), stack(self.root), set(bpy.data.actions)), before)

    def test_source_influence_survives_evaluation_and_removal(self):
        data = self.obj.animation_data
        source = data.action
        data.action_influence = 0.4
        bpy.ops.gtr.bake()
        self.scene.frame_set(4)
        self.assertAlmostEqual(data.nla_tracks[0].strips[0].influence, 0.4)
        bpy.ops.gtr.remove_bake()
        self.assertEqual(data.action, source)
        self.assertAlmostEqual(data.action_influence, 0.4)

    def test_rebake_keeps_manual_correction_between_bake_and_refine(self):
        bpy.ops.gtr.bake()
        tracks = self.root.animation_data.nla_tracks
        bake, refine = tracks
        manual = tracks.new(prev=bake)
        manual.name = 'My correction'
        clip = manual_strip(self.root, manual)
        clip.frame_start_ui = 1
        self.scene.frame_set(4)
        correction = self.root.location.x
        self.assertAlmostEqual(correction, 0.01 + 0.01 * 3 / 7)
        self.assertEqual(bpy.ops.gtr.bake(), {'FINISHED'})
        self.assertEqual(list(tracks)[1:], [manual, refine])
        self.assertEqual(tracks[0].strips[0].action[keys.TAG], keys.GUITAR)
        self.assertEqual(manual.strips[0], clip)
        self.scene.frame_set(4)
        self.assertAlmostEqual(self.root.location.x, correction)

    def test_reprep_preserves_manual_track_above_prep(self):
        bpy.ops.gtr.apply_prep()
        bpy.ops.gtr.bake()
        tracks = self.obj.animation_data.nla_tracks
        source, prep, bake, refine = tracks
        manual = tracks.new(prev=prep)
        manual_strip(self.obj, manual)
        self.assertEqual(bpy.ops.gtr.apply_prep(), {'FINISHED'})
        self.assertEqual(list(tracks), [source, keys.bake_strips(self.obj)[keys.PREP][0], manual, bake, refine])

    def test_bake_above_all_prep_tracks_and_repair_old_interleaving(self):
        bpy.ops.gtr.apply_prep()
        tracks = self.obj.animation_data.nla_tracks
        first, strip = keys.bake_strips(self.obj)[keys.PREP]
        second = tracks.new(prev=first)
        second.strips.new('Second prep', 1, strip.action)
        self.assertEqual(bpy.ops.gtr.bake(), {'FINISHED'})
        bake, refine = (keys.bake_strips(self.obj)[role][0] for role in (keys.ARM, keys.REFINE))
        self.assertEqual(list(tracks)[1:], [first, second, bake, refine])
        self.assertIn('Played back within', self.settings.bake_report)
        third = tracks.new(prev=bake)
        third.strips.new('Third prep', 1, strip.action)
        self.assertEqual(bpy.ops.gtr.bake(), {'FINISHED'})
        self.assertEqual(list(tracks)[1:], [first, second, third, keys.bake_strips(self.obj)[keys.ARM][0], refine])
        self.assertIn('Played back within', self.settings.bake_report)
        self.assertEqual(baker.status(self.settings), [])

    def test_rebake_refuses_to_merge_tracks_across_manual_animation(self):
        bpy.ops.gtr.bake()
        tracks = self.root.animation_data.nla_tracks
        bake, strip = keys.bake_strips(self.root)[keys.GUITAR]
        manual = tracks.new(prev=bake)
        manual_strip(self.root, manual)
        tracks.new(prev=manual).strips.new('More guitar', 1, strip.action)
        before = stack(self.obj), stack(self.root), set(bpy.data.actions)
        with self.assertRaisesRegex(baker.BakeError, 'GTR_ROOT.*order'):
            baker.BakeJob(bpy.context, self.rig).run(bpy.context)
        self.assertEqual((stack(self.obj), stack(self.root), set(bpy.data.actions)), before)

    def test_prep_above_refine_blocks_bake_before_ending_preview(self):
        bpy.ops.gtr.apply_prep()
        bpy.ops.gtr.bake()
        action = keys.bake_strips(self.obj)[keys.PREP][1].action
        self.obj.animation_data.nla_tracks.new().strips.new('Out of order', 1, action)
        preview = solver.solve(bpy.context, self.rig)
        before = stack(self.obj), stack(self.root), set(bpy.data.actions)
        with self.assertRaisesRegex(baker.BakeError, 'GuitarPrep.*GuitarRefine'):
            baker.BakeJob(bpy.context, self.rig).run(bpy.context)
        self.assertIs(solver.shown_result(self.scene), preview)
        self.assertEqual((stack(self.obj), stack(self.root), set(bpy.data.actions)), before)
        bpy.ops.gtr.clear_solve()

    def test_disabled_nla_blocks_sampling_and_is_rechecked_at_write_time(self):
        bpy.ops.gtr.apply_prep()
        bpy.ops.gtr.bake()
        self.scene.frame_set(3, subframe=0.25)
        before = stack(self.obj), stack(self.root), set(bpy.data.actions), self.settings.prep.serial
        for owner, job_type in ((self.obj, prepjob.PrepJob), (self.obj, baker.BakeJob), (self.root, baker.BakeJob)):
            data = owner.animation_data
            for during_sampling in (False, True):
                with self.subTest(owner=owner.name, job=job_type.__name__, during_sampling=during_sampling):
                    if during_sampling:
                        job = job_type(bpy.context, self.rig)
                        job.step(bpy.context)
                    data.use_nla = False
                    try:
                        with self.assertRaisesRegex(ValueError, 'NLA is disabled'):
                            if not during_sampling:
                                job = job_type(bpy.context, self.rig)
                            job.run(bpy.context)
                        self.assertFalse(data.use_nla)
                        self.assertEqual((self.scene.frame_current, self.scene.frame_subframe), (3, 0.25))
                        self.assertEqual((stack(self.obj), stack(self.root), set(bpy.data.actions),
                                          self.settings.prep.serial), before)
                    finally:
                        data.use_nla = True

    def test_remove_bake_does_not_promote_source_above_user_animation(self):
        self.obj.location.x = 2.0
        for frame in (1, 12):
            self.obj.keyframe_insert('location', frame=frame)
        bpy.ops.gtr.bake()
        data = self.obj.animation_data
        source = data.nla_tracks[0]
        manual = data.nla_tracks.new(prev=source)
        edit = manual_strip(self.obj, manual)
        edit.frame_start_ui = 1.0
        self.scene.frame_set(4)
        before = self.obj.location.x
        self.assertLess(before, 0.1)
        bpy.ops.gtr.remove_bake()
        self.scene.frame_set(4)
        self.assertIsNone(data.action)
        self.assertEqual(list(data.nla_tracks), [source, manual])
        self.assertAlmostEqual(self.obj.location.x, before)

    def test_lifting_refine_cannot_change_the_order_of_a_manual_layer(self):
        bpy.ops.gtr.bake()
        tracks = self.root.animation_data.nla_tracks
        tracks.remove(tracks['GuitarBake'])
        manual_strip(self.root, tracks.new())
        before = stack(self.root)
        with self.assertRaisesRegex(baker.BakeError, 'order.*below'):
            baker.BakeJob(bpy.context, self.rig).run(bpy.context)
        self.assertEqual(stack(self.root), before)
        self.assertEqual(bpy.ops.gtr.remove_bake(), {'FINISHED'})
        self.assertEqual(stack(self.root), before[1:])

    def test_apply_prep_rechecks_the_whole_stack_it_would_lift(self):
        bpy.ops.gtr.bake()
        tracks = self.obj.animation_data.nla_tracks
        tracks.remove(tracks[0])
        self.assertEqual(tracks[0].strips[0].action[keys.TAG], keys.ARM)
        job = prepjob.PrepJob(bpy.context, self.rig)
        job.step(bpy.context)
        strip = tracks['GuitarRefine'].strips[0]
        strip.use_animated_time = True
        actions = set(bpy.data.actions)
        with self.assertRaisesRegex(prepjob.PrepError, 'GuitarRefine.*below'):
            job.run(bpy.context)
        self.assertEqual(set(bpy.data.actions), actions)
        self.assertTrue(strip.use_animated_time)
        self.assertFalse(any(track.mute for track in tracks))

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

    def test_same_track_name_below_source_with_a_different_action_does_not_block_restore(self):
        keys.restore_pushed(self.obj)
        manual = self.data.nla_tracks.new()
        manual.name = self.action.name
        edit = manual_strip(self.obj, manual).action
        self.source = keys.push_down(self.obj)
        self.assertEqual(self.source.name, manual.name)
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
