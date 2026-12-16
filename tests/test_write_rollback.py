"""Fault injection at real Blender write boundaries, including a failed second owner."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import bpy
import numpy as np
from mathutils import Matrix

import rigs
import test_baker
from guitar_rig.core import baker, calibrate, diagnostics, keys, prepjob
from test_baker import BakeTest, animate, plain
from test_prepjob import perform


def identity(item):
    return item.as_pointer() if item is not None else None


def animation(owner):
    data = owner.animation_data
    if data is None:
        return None
    return (identity(data.action), identity(getattr(data, 'action_slot', None)), data.use_nla,
            data.action_blend_type, data.action_extrapolation, data.action_influence,
            identity(data.nla_tracks.active),
            [(identity(track), track.name, track.mute, track.lock, track.select,
              [(identity(strip), strip.name, identity(strip.action), strip.mute, strip.frame_start, strip.frame_end)
               for strip in track.strips]) for track in data.nla_tracks])


def actions():
    return sorted((a.session_uid, a.name, a.users) for a in bpy.data.actions)


def curves(action):
    return {(fc.data_path, fc.array_index): [(tuple(p.co), tuple(p.handle_left), tuple(p.handle_right),
                                              p.interpolation, p.type, p.handle_left_type, p.handle_right_type)
                                             for p in fc.keyframe_points]
            for fc in keys.fcurves(action)}


class BakeRollbackTest(BakeTest):
    def setUp(self):
        super().setUp()
        animate(self.obj, self.root)
        self.scene.frame_set(3, subframe=0.25)

    def snapshot(self):
        root = self.root
        diag = self.settings.diagnostics
        return dict(arms=animation(self.obj), guitar=animation(root), actions=actions(),
                    parent=(identity(root.parent), root.parent_type, root.parent_bone,
                            tuple(tuple(row) for row in root.matrix_parent_inverse)),
                    saved=[(owner.get(keys.STATIC_PROP).to_dict() if keys.STATIC_PROP in owner else None,
                            list(owner.get(keys.SOURCE_PROP, ()))) for owner in (self.obj, root)],
                    parent_info=root.get(baker.ROOT_PARENT_PROP).to_dict() if baker.ROOT_PARENT_PROP in root else None,
                    diagnostics=(identity(diag), animation(diag), dict(diag.items())) if diag else None,
                    objects=set(bpy.data.objects.keys()), report=self.settings.bake_report,
                    frame=(self.scene.frame_current, self.scene.frame_subframe),
                    hidden=[obj.hide_viewport for obj in self.scene.objects if obj.type == 'MESH'])

    def assert_restored(self, before):
        after = self.snapshot()
        for key, value in before.items():
            self.assertEqual(after[key], value, key)

    def fail_on_guitar(self):
        original = keys.place_bake
        placed = []

        def place(owner, *args, **kwargs):
            if owner == self.root:
                self.assertEqual(placed, [self.obj])
                raise RuntimeError('guitar placement failed')
            result = original(owner, *args, **kwargs)
            placed.append(owner)
            return result

        with patch.object(keys, 'place_bake', place), self.assertRaisesRegex(RuntimeError, 'guitar placement'):
            baker.BakeJob(bpy.context, self.rig).run(bpy.context)

    def test_first_bake_restores_source_parent_and_absent_animation_data(self):
        self.root.parent = bpy.data.objects.new('Original mount', None)
        self.root.matrix_parent_inverse = Matrix.Translation((0.25, 0.0, -0.75))
        self.obj.animation_data.action_influence = 0.75
        self.obj.animation_data.action_extrapolation = 'NOTHING'
        self.obj.animation_data.use_nla = False
        disabled = self.snapshot()
        with self.assertRaisesRegex(baker.BakeError, 'NLA is disabled'):
            baker.BakeJob(bpy.context, self.rig).run(bpy.context)
        self.assert_restored(disabled)
        self.obj.animation_data.use_nla = True
        before = self.snapshot()
        self.fail_on_guitar()
        self.assert_restored(before)
        self.assertEqual(bpy.ops.gtr.bake(), {'FINISHED'})
        self.assertEqual(bpy.ops.gtr.remove_bake(), {'FINISHED'})
        self.assertEqual(self.root.parent.name, 'Original mount')

    @unittest.skipUnless(keys.slotted(), 'Action slots require Blender 4.4 or later')
    def test_first_bake_failure_restores_explicitly_unassigned_action_slot(self):
        data = self.obj.animation_data
        data.action_slot = None
        before = self.snapshot()
        self.fail_on_guitar()
        self.assertIsNone(data.action_slot)
        self.assert_restored(before)

    def test_rebake_preserves_original_tracks_shared_action_and_parent(self):
        bpy.ops.gtr.bake()
        track, strip = keys.bake_strips(self.obj)[keys.ARM]
        track.mute = True
        track.strips.new('Repeat', 30, strip.action)
        self.obj.animation_data.nla_tracks.active = track
        self.root.animation_data.nla_tracks['GuitarRefine'].mute = True
        self.settings.guitar_space = 'WORLD'
        before = self.snapshot()
        self.fail_on_guitar()
        self.assert_restored(before)

    def test_failed_verification_rolls_back_diagnostics_and_both_owners(self):
        bpy.ops.gtr.bake()
        self.settings.magnets[0].enabled = False
        self.settings.guitar_space = 'WORLD'
        before = self.snapshot()
        job = baker.BakeJob(bpy.context, self.rig)
        verify = job._verify

        def fail(context):
            verify(context)
            self.assertEqual(diagnostics.action_of(self.settings.diagnostics)[diagnostics.SERIAL_PROP], 2)
            raise RuntimeError('verification failed')

        with patch.object(job, '_verify', fail), self.assertRaisesRegex(RuntimeError, 'verification failed'):
            job.run(bpy.context)
        self.assert_restored(before)
        self.assertEqual(bpy.ops.gtr.bake(), {'FINISHED'})
        self.assertEqual(diagnostics.action_of(self.settings.diagnostics)[diagnostics.SERIAL_PROP], 2)

    def test_rebake_preserves_nla_disabled_during_verification(self):
        bpy.ops.gtr.bake()
        before = self.snapshot()
        job = baker.BakeJob(bpy.context, self.rig)
        verify = job._verify

        def disable(context):
            result = verify(context)
            self.root.animation_data.use_nla = False
            return result

        with patch.object(job, '_verify', disable), self.assertRaisesRegex(baker.BakeError, 'GTR_ROOT.*changed'):
            job.run(bpy.context)
        self.assertFalse(self.root.animation_data.use_nla)
        self.root.animation_data.use_nla = True
        self.assert_restored(before)

    def test_modal_failure_during_diagnostics_keeps_preexisting_edits(self):
        bpy.ops.gtr.bake()
        before = self.snapshot()
        original = keys.write

        def fail(curve, *args, **kwargs):
            original(curve, *args, **kwargs)
            if curve.data_path.startswith('["'):
                raise RuntimeError('diagnostic curve failed')

        runner = test_baker.ModalTest.Runner(baker.BakeJob(bpy.context, self.rig))
        context = SimpleNamespace(scene=self.scene, view_layer=bpy.context.view_layer, workspace=None,
                                  screen=None, window_manager=bpy.context.window_manager)
        with patch.object(keys, 'write', fail), patch('traceback.print_exc'):
            state = {'RUNNING_MODAL'}
            while state == {'RUNNING_MODAL'}:
                state = runner.modal(context, SimpleNamespace(type='TIMER'))
        self.assertEqual(state, {'CANCELLED'})
        self.assertIn('diagnostic curve failed', runner.reports[-1][1])
        self.assertIsNone(runner._job)
        self.assert_restored(before)

    def test_rebake_does_not_discard_an_edit_during_playback_verification(self):
        bpy.ops.gtr.bake()
        old = keys.bake_strips(self.root)[keys.GUITAR][0]
        manual = bpy.data.actions.new('Edit during playback')
        before = self.snapshot()
        job = baker.BakeJob(bpy.context, self.rig)
        verify = job._verify

        def edit(context):
            old.strips.new('Manual', 25, manual)
            return verify(context)

        with patch.object(job, '_verify', edit), self.assertRaisesRegex(baker.BakeError, 'GTR_ROOT.*changed'):
            job.run(bpy.context)
        self.assertEqual(old.strips[1].action, manual)
        self.assertEqual(self.scene.frame_current, before['frame'][0])
        old.strips.remove(old.strips[1])
        self.assert_restored(before)

    def test_rebake_rejects_a_replaced_output_and_keeps_external_strips(self):
        bpy.ops.gtr.bake()
        previous = keys.bake_strips(self.root)[keys.GUITAR][1].action
        replacement = bpy.data.actions.new('Replacement')
        before = self.snapshot()
        changed = []

        def edit(scene, *args):
            if changed:
                return
            for track in self.root.animation_data.nla_tracks:
                strip = track.strips[0]
                if strip.action.get(keys.TAG) == keys.GUITAR and strip.action != previous:
                    strip.action = replacement
                    track.strips.new('Another edit', 50, replacement)
                    changed.append(track)
                    return

        bpy.app.handlers.frame_change_pre.append(edit)
        try:
            with self.assertRaisesRegex(baker.BakeError, 'GTR_ROOT.*changed'):
                baker.BakeJob(bpy.context, self.rig).run(bpy.context)
        finally:
            bpy.app.handlers.frame_change_pre.remove(edit)
        self.assertEqual(keys.bake_strips(self.root)[keys.GUITAR][1].action, previous)
        self.assertEqual([strip.action for strip in changed[0].strips], [replacement, replacement])
        self.assertEqual(self.snapshot()['arms'], before['arms'])
        self.assertEqual(self.snapshot()['diagnostics'], before['diagnostics'])
        self.assertEqual(self.settings.bake_report, before['report'])
        self.assertEqual(set(bpy.data.actions.keys()), {name for _, name, _ in before['actions']})

    def test_rebake_rejects_a_late_change_to_a_moved_fade(self):
        bpy.ops.gtr.bake()
        tracks = self.root.animation_data.nla_tracks
        tracks.remove(tracks['GuitarBake'])
        original = tracks[0].strips[0]
        original.use_auto_blend = False
        original.blend_in = 1
        before = self.snapshot()
        job = baker.BakeJob(bpy.context, self.rig)
        verify = job._verify

        def edit(context):
            original.blend_in = 3
            return verify(context)

        with patch.object(job, '_verify', edit), self.assertRaisesRegex(baker.BakeError, 'GuitarRefine.*changed'):
            job.run(bpy.context)
        self.assert_restored(before)
        self.assertEqual(original.blend_in, 3)

    @unittest.skipUnless(keys.slotted(), 'Action slots require Blender 4.4 or later')
    def test_rebake_rejects_an_output_slot_cleared_during_verification(self):
        bpy.ops.gtr.bake()
        before = self.snapshot()
        job = baker.BakeJob(bpy.context, self.rig)
        verify = job._verify

        def edit(context):
            output = next(track.strips[0] for track in self.obj.animation_data.nla_tracks
                          if not track.mute and track.strips[0].action.get(keys.TAG) == keys.ARM)
            output.action_slot = None
            return verify(context)

        with patch.object(job, '_verify', edit), self.assertRaisesRegex(baker.BakeError, 'GuitarBake.*changed'):
            job.run(bpy.context)
        self.assert_restored(before)

    def test_remove_bake_rejects_reversing_source_at_last_frame_change(self):
        bpy.ops.gtr.bake()
        source = self.obj.animation_data.nla_tracks[0].strips[0]
        before = self.snapshot()

        def edit(scene, *args):
            source.use_reverse = True

        bpy.app.handlers.frame_change_pre.append(edit)
        try:
            with self.assertRaisesRegex(baker.BakeError, 'changed'):
                baker.remove_bake(bpy.context, self.rig)
        finally:
            bpy.app.handlers.frame_change_pre.remove(edit)
        self.assert_restored(before)
        self.assertTrue(source.use_reverse)

    def test_bottom_refine_getting_influence_keys_during_verification_survives(self):
        bpy.ops.gtr.bake()
        tracks = self.root.animation_data.nla_tracks
        tracks.remove(tracks['GuitarBake'])
        original = tracks[0].strips[0]
        before = self.snapshot()
        job = baker.BakeJob(bpy.context, self.rig)
        verify = job._verify

        def edit(context):
            original.use_animated_influence = True
            original.influence = 0.7
            original.keyframe_insert('influence', frame=5)
            return verify(context)

        with patch.object(job, '_verify', edit), self.assertRaisesRegex(baker.BakeError, 'GuitarRefine.*changed'):
            job.run(bpy.context)
        self.assert_restored(before)
        self.assertAlmostEqual(original.fcurves[0].evaluate(5), 0.7)

    def test_first_bake_report_failure_removes_diagnostics_and_restores_unkeyed_pose(self):
        before = self.snapshot()
        root = np.array(self.root.matrix_world)
        with patch.object(calibrate, 'format_messages', side_effect=RuntimeError('format failed')):
            with self.assertRaisesRegex(RuntimeError, 'format failed'):
                baker.BakeJob(bpy.context, self.rig).run(bpy.context)
        self.assert_restored(before)
        np.testing.assert_allclose(np.array(self.root.matrix_world), root, atol=1e-6)

    def test_channel_failure_does_not_leave_partial_actions_or_static_metadata(self):
        before = self.snapshot()
        with patch.object(keys, 'write', side_effect=RuntimeError('curve failed')):
            with self.assertRaisesRegex(RuntimeError, 'curve failed'):
                baker.BakeJob(bpy.context, self.rig).run(bpy.context)
        self.assert_restored(before)

    def test_first_bake_cancel_leaves_no_static_records(self):
        before = self.snapshot()
        job = baker.BakeJob(bpy.context, self.rig)
        job.step(bpy.context)
        job.cancel(bpy.context)
        self.assert_restored(before)

    def test_remove_bake_restores_first_owner_when_second_owner_fails(self):
        bpy.ops.gtr.bake()
        action = keys.bake_strips(self.obj)[keys.REFINE][1].action
        keys.write(keys.Channels(action, self.obj).new('location', 0, 'Manual'), [1, 8], [0.1, 0.2])
        before = self.snapshot()
        original = keys.remove_bake

        def fail(owner, *args, **kwargs):
            if owner == self.root:
                raise RuntimeError('guitar removal failed')
            return original(owner, *args, **kwargs)

        with patch.object(keys, 'remove_bake', fail), self.assertRaisesRegex(RuntimeError, 'guitar removal'):
            baker.remove_bake(bpy.context, self.rig)
        self.assert_restored(before)
        self.assertFalse(action.use_fake_user)
        self.assertEqual(bpy.ops.gtr.remove_bake(), {'FINISHED'})
        self.assertTrue(action.use_fake_user)

    def test_remove_bake_report_failure_retains_diagnostics(self):
        bpy.ops.gtr.bake()
        before = self.snapshot()
        with patch.object(calibrate, 'format_messages', side_effect=RuntimeError('format failed')):
            with self.assertRaisesRegex(RuntimeError, 'format failed'):
                baker.remove_bake(bpy.context, self.rig)
        self.assert_restored(before)

    def test_remove_bake_keeps_refine_keyed_during_final_frame_change(self):
        bpy.ops.gtr.bake()
        strip = keys.bake_strips(self.obj)[keys.REFINE][1]
        action = strip.action
        before = self.snapshot()

        def edit(scene, *args):
            if keys.fcurves(action):
                return
            channels = keys.Channels(action, self.obj)
            keys.write(channels.new('location', 0, 'Correction'), [1, 8], [0.12, 0.25])
            if channels.slot is not None:
                strip.action_slot = channels.slot

        bpy.app.handlers.frame_change_pre.append(edit)
        try:
            with self.assertRaisesRegex(baker.BakeError, 'GuitarRefine.*changed'):
                baker.remove_bake(bpy.context, self.rig)
        finally:
            bpy.app.handlers.frame_change_pre.remove(edit)
        self.assert_restored(before)
        self.assertAlmostEqual(keys.fcurves(action)[0].evaluate(8), 0.25)
        bpy.ops.gtr.remove_bake()
        self.assertTrue(action.use_fake_user)

    def test_post_processing_rejects_replaced_bake_before_editing_any_action(self):
        plain(self.settings)
        bpy.ops.gtr.bake()
        self.settings.smooth_mode = 'CORRECTION'
        self.settings.collider_enabled = True
        self.settings.collider_radius_m = 0.9
        self.settings.collider_top_m, self.settings.collider_bottom_m = 0.6, -0.6
        for operation, owner, role in ((baker.SmoothJob, self.root, keys.GUITAR),
                                       (baker.SmoothJob, self.obj, keys.ARM),
                                       (baker.ReclampJob, self.obj, keys.ARM)):
            with self.subTest(operation=operation.__name__, role=role):
                track, strip = keys.bake_strips(owner)[role]
                original = strip.action
                original.use_fake_user = True
                replacement = original.copy()
                before = curves(original)
                report = self.settings.bake_report
                job = operation(bpy.context, self.rig)
                job.step(bpy.context)
                strip.action = replacement
                if keys.slotted():
                    strip.action_slot = replacement.slots[0]
                with self.assertRaisesRegex(baker.BakeError, 'changed'):
                    job.run(bpy.context)
                self.assertEqual(curves(original), before)
                self.assertEqual(curves(replacement), before)
                self.assertEqual(self.settings.bake_report, report)
                self.assertEqual(strip.action, replacement)
                self.assertFalse(track.mute)

    def test_reclamp_rejects_changes_to_playback_without_a_new_strip(self):
        plain(self.settings)
        bpy.ops.gtr.bake()
        self.settings.collider_enabled = True
        self.settings.collider_radius_m = 0.9
        self.settings.collider_top_m, self.settings.collider_bottom_m = 0.6, -0.6
        track, strip = keys.bake_strips(self.obj)[keys.ARM]
        guitar = keys.bake_strips(self.root)[keys.GUITAR][1]
        before = curves(strip.action), curves(guitar.action), self.settings.bake_report
        for item, name in ((strip, 'use_reverse'), (guitar, 'mute'), (track, 'mute'), (strip, 'use_animated_time')):
            with self.subTest(name=name):
                job = baker.ReclampJob(bpy.context, self.rig)
                job.step(bpy.context)
                setattr(item, name, True)
                try:
                    with self.assertRaisesRegex(baker.BakeError, 'changed'):
                        job.run(bpy.context)
                    self.assertEqual((curves(strip.action), curves(guitar.action), self.settings.bake_report), before)
                    self.assertEqual((self.scene.frame_current, self.scene.frame_subframe), (3, 0.25))
                finally:
                    setattr(item, name, False)

    def test_reclamp_rejects_preexisting_retiming_before_sampling(self):
        bpy.ops.gtr.bake()
        strip = keys.bake_strips(self.obj)[keys.ARM][1]
        strip.frame_start_ui += 2
        before = self.snapshot()
        with self.assertRaisesRegex(baker.BakeError, 'retimed'):
            baker.ReclampJob(bpy.context, self.rig).run(bpy.context)
        self.assert_restored(before)

    def test_smooth_restores_same_track_after_switch_to_untagged_action(self):
        bpy.ops.gtr.bake()
        self.settings.smooth_mode = 'CORRECTION'
        track, strip = keys.bake_strips(self.obj)[keys.ARM]
        job = baker.SmoothJob(bpy.context, self.rig)
        job.step(bpy.context)
        strip.action = bpy.data.actions.new('User take')
        with self.assertRaisesRegex(baker.BakeError, 'changed'):
            job.run(bpy.context)
        self.assertFalse(track.mute)

    @unittest.skipUnless(keys.slotted(), 'Action slots require Blender 4.4 or later')
    def test_post_processing_rejects_unbound_and_empty_slots_without_creating_data(self):
        bpy.ops.gtr.bake()
        strip = keys.bake_strips(self.obj)[keys.ARM][1]
        action = strip.action
        empty = action.slots.new(id_type=self.obj.id_type, name='Empty')
        for slot in (None, empty):
            strip.action_slot = slot
            for operation in (baker.ReclampJob, baker.SmoothJob):
                with self.subTest(operation=operation.__name__, slot=slot):
                    before = self.snapshot()
                    with self.assertRaisesRegex(baker.BakeError, 'slot'):
                        operation(bpy.context, self.rig).run(bpy.context)
                    self.assertEqual((len(action.slots), len(action.layers[0].strips[0].channelbags)), (2, 1))
                    self.assert_restored(before)

    @unittest.skipUnless(keys.slotted(), 'Action slots require Blender 4.4 or later')
    def test_smooth_does_not_read_or_edit_another_slot(self):
        bpy.ops.gtr.bake()
        action = keys.bake_strips(self.obj)[keys.ARM][1].action
        other = keys.Channels(action, self.obj)
        hand = self.obj.pose.bones[self.rig.chains['L'].hand]
        curve = other.new(hand.path_from_id('location'), 0, 'Personal')
        keys.write(curve, range(21, 29), [0, 1, 0, 1, 0, 1, 0, 1])
        original = keys.read(curve)[1]
        for mode in ('KEYS', 'CORRECTION'):
            self.settings.smooth_mode = mode
            job = baker.SmoothJob(bpy.context, self.rig)
            self.assertNotIn(21, job.frames)
            job.run(bpy.context)
            np.testing.assert_array_equal(keys.read(curve)[1], original)

    @unittest.skipUnless(keys.slotted(), 'Action slots require Blender 4.4 or later')
    def test_reclamp_rejects_a_changed_slot_on_the_same_action(self):
        bpy.ops.gtr.bake()
        strip = keys.bake_strips(self.obj)[keys.ARM][1]
        action = strip.action
        second = action.slots.new(id_type=self.obj.id_type, name='Other take')
        job = baker.ReclampJob(bpy.context, self.rig)
        job.step(bpy.context)
        strip.action_slot = second
        with self.assertRaisesRegex(baker.BakeError, 'changed'):
            job.run(bpy.context)
        self.assertEqual(strip.action_slot, second)

    def test_smooth_guitar_failure_restores_original_keys_and_handles(self):
        bpy.ops.gtr.bake()
        arm = keys.bake_strips(self.obj)[keys.ARM][1].action
        guitar = keys.bake_strips(self.root)[keys.GUITAR][1].action
        point = keys.fcurves(arm)[0].keyframe_points[2]
        point.interpolation = 'BEZIER'
        point.handle_right_type = 'FREE'
        point.handle_right.y += 0.125
        original = keys.set_values
        for mode in ('CORRECTION', 'KEYS'):
            with self.subTest(mode=mode):
                self.settings.smooth_mode = mode
                before = self.snapshot()
                old = curves(arm), curves(guitar)

                def fail(curve, values):
                    original(curve, values)
                    if curve.id_data == guitar:
                        self.assertNotEqual(curves(arm), old[0])
                        raise RuntimeError('guitar filter failed')

                with patch.object(keys, 'set_values', fail), self.assertRaisesRegex(RuntimeError, 'guitar filter'):
                    baker.SmoothJob(bpy.context, self.rig).run(bpy.context)
                self.assertEqual((curves(arm), curves(guitar)), old)
                self.assert_restored(before)

    def test_reclamp_failure_restores_sparse_keys_and_new_curves(self):
        plain(self.settings)
        bpy.ops.gtr.bake()
        self.settings.collider_enabled = True
        self.settings.collider_radius_m = 0.9
        self.settings.collider_top_m, self.settings.collider_bottom_m = 0.6, -0.6
        _, strip = keys.bake_strips(self.obj)[keys.ARM]
        action = strip.action
        channels = keys.Channels(action, self.obj, getattr(strip, 'action_slot', None))
        container = channels.channelbag if channels.channelbag is not None else action
        hand = self.obj.pose.bones[self.rig.chains['L'].hand]
        missing = channels.find(hand.path_from_id('rotation_quaternion'), 0)
        container.fcurves.remove(missing)
        for curve in keys.fcurves(action):
            curve.keyframe_points.remove(curve.keyframe_points[3])
            curve.keyframe_points[2].type = 'BREAKDOWN'
            curve.update()
        before = self.snapshot()
        old = curves(action)
        job = baker.ReclampJob(bpy.context, self.rig)

        def fail():
            self.assertNotEqual(curves(action), old)
            self.assertGreater(len(keys.fcurves(action)), len(old))
            raise RuntimeError('re-clamp report failed')

        with patch.object(job, '_report', fail), self.assertRaisesRegex(RuntimeError, 're-clamp report'):
            job.run(bpy.context)
        self.assertEqual(curves(action), old)
        self.assert_restored(before)

    def test_reclamp_new_group_rollback_preserves_the_original_error(self):
        plain(self.settings)
        bpy.ops.gtr.bake()
        self.settings.collider_enabled = True
        self.settings.collider_radius_m = 0.9
        self.settings.collider_top_m, self.settings.collider_bottom_m = 0.6, -0.6
        strip = keys.bake_strips(self.obj)[keys.ARM][1]
        channels = keys.Channels(strip.action, self.obj, getattr(strip, 'action_slot', None))
        container = channels.channelbag if channels.channelbag is not None else strip.action
        name = self.rig.chains['L'].hand
        for curve in list(container.fcurves):
            if curve.group is not None and curve.group.name == name:
                container.fcurves.remove(curve)
        before = curves(strip.action), list(container.groups.keys())
        job = baker.ReclampJob(bpy.context, self.rig)

        def fail():
            self.assertIn(name, container.groups)
            raise ValueError('injected failure')

        with patch.object(job, '_report', fail), self.assertRaisesRegex(ValueError, 'injected failure'):
            job.run(bpy.context)
        self.assertEqual((curves(strip.action), list(container.groups.keys())), before)


class PrepRollbackTest(BakeTest):
    build_rig = staticmethod(rigs.mmd)

    @unittest.skipUnless(keys.slotted(), 'Action slots require Blender 4.4 or later')
    def test_reprep_checks_new_slot_after_restoring_the_frame(self):
        perform(self.obj, frames=range(1, 13))
        bpy.ops.gtr.apply_prep()
        original = keys.bake_strips(self.obj)[keys.PREP][1].action
        options = self.settings.prep
        before = animation(self.obj), actions(), options.serial, options.report

        def edit(scene, *args):
            for track in self.obj.animation_data.nla_tracks:
                strip = track.strips[0]
                if strip.action.get(keys.TAG) == keys.PREP and strip.action != original:
                    strip.action_slot = None

        bpy.app.handlers.frame_change_pre.append(edit)
        try:
            with self.assertRaisesRegex(prepjob.PrepError, 'GuitarPrep.*changed'):
                prepjob.PrepJob(bpy.context, self.rig).run(bpy.context)
        finally:
            bpy.app.handlers.frame_change_pre.remove(edit)
        self.assertEqual((animation(self.obj), actions(), options.serial, options.report), before)

    def test_remove_prep_failure_keeps_source_in_nla(self):
        perform(self.obj, frames=range(1, 13))
        bpy.ops.gtr.apply_prep()
        before = animation(self.obj), actions(), list(self.obj[keys.SOURCE_PROP]), self.settings.prep.report
        with patch.object(calibrate, 'format_messages', side_effect=RuntimeError('format failed')):
            with self.assertRaisesRegex(RuntimeError, 'format failed'):
                prepjob.remove(bpy.context, self.rig)
        self.assertEqual((animation(self.obj), actions(), list(self.obj[keys.SOURCE_PROP]), self.settings.prep.report),
                         before)
        self.assertEqual(bpy.ops.gtr.remove_prep(), {'FINISHED'})
        self.assertIsNotNone(self.obj.animation_data.action)

    def test_failed_reprep_keeps_previous_action_serial_and_report(self):
        perform(self.obj, frames=range(1, 13))
        bpy.ops.gtr.apply_prep()
        options = self.settings.prep
        before = animation(self.obj), actions(), options.serial, options.report
        original = keys.place_prep

        def fail(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError('prep placement failed')

        with patch.object(keys, 'place_prep', fail), self.assertRaisesRegex(RuntimeError, 'prep placement'):
            prepjob.PrepJob(bpy.context, self.rig).run(bpy.context)
        self.assertEqual((animation(self.obj), actions(), options.serial, options.report), before)
        self.assertEqual(bpy.ops.gtr.apply_prep(), {'FINISHED'})
        self.assertEqual(options.serial, before[2] + 1)
