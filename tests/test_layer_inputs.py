"""When a generated layer needs rebuilding, and which edits should leave it alone."""

import json
import unittest
from types import SimpleNamespace

import bpy

import rigs
from guitar_rig.core import baker, keys, landmarks, layer_inputs, prepjob
from guitar_rig.ui import panels
from test_addon import FakeLayout
from test_baker import BakeTest, animate
from test_prepjob import perform


class BakeInputsTest(BakeTest):
    def setUp(self):
        super().setUp()
        animate(self.obj, self.root)
        self.settings.collider_enabled = True
        self.assertEqual(bpy.ops.gtr.bake(), {'FINISHED'})

    def warnings(self):
        return ' '.join(text for level, text in baker.status(self.settings) if level == 'WARNING')

    def test_bake_panel_tracks_inputs_separately_from_the_last_report(self):
        def draw():
            layout = FakeLayout(self)
            panels.GTR_PT_bake.draw(SimpleNamespace(layout=layout), bpy.context)
            return ' '.join(layout.labels)

        self.settings.bake_report = ''
        self.assertNotIn('bake again', draw())
        self.settings.mount_t[0] += 0.02
        self.assertIn('bake again', draw())
        self.assertEqual(bpy.ops.gtr.bake(), {'FINISHED'})
        self.assertNotIn('bake again', draw())
        self.settings.iterations += 1
        self.assertIn('bake again', draw())
        self.assertEqual(bpy.ops.gtr.remove_bake(), {'FINISHED'})
        self.assertEqual(baker.status(self.settings), [])

    def test_bake_inputs_and_reverting_them(self):
        settings = self.settings
        calibration = self.obj.gtr_char.calibration
        for group, name, value in (
                (settings, 'iterations', settings.iterations + 1),
                (settings, 'wrist_blend', 0.23),
                (settings, 'aim_max_swing', 0.35),
                (settings, 'passthrough_hands', {'L', 'R'}),
                (settings, 'collider_hands', {'L'}),
                (settings, 'use_filters', False),
                (settings, 'guitar_space', 'WORLD'),
                (settings, 'bake_interpolation', 'BEZIER'),
                (settings.magnets[0], 'power', 0.37),
                (calibration, 'arm_len', calibration.arm_len + 0.01),
                (self.obj.gtr_char.bone_map, 'neck', ''),
                (self.scene.render, 'fps', self.scene.render.fps + 1),
                (self.scene, 'frame_end', self.scene.frame_end + 1)):
            with self.subTest(name=name):
                previous = getattr(group, name)
                try:
                    setattr(group, name, value)
                    self.assertIn('bake again', self.warnings())
                finally:
                    setattr(group, name, previous)
                self.assertEqual(baker.status(settings), [])

    def test_ordered_magnets_and_enabled_mode_ranges(self):
        settings = self.settings
        override = settings.range_overrides.add()
        override.frame_start, override.frame_end = 2, 5
        override.enabled = False
        self.assertEqual(baker.status(settings), [])
        override.enabled = True
        self.assertIn('bake again', self.warnings())
        bpy.ops.gtr.bake()
        self.assertEqual(baker.status(settings), [])
        override.frame_end = 6
        self.assertIn('bake again', self.warnings())
        override.frame_end = 5
        settings.magnets.move(0, 1)
        self.assertIn('bake again', self.warnings())
        settings.magnets.move(1, 0)
        self.assertEqual(baker.status(settings), [])

    def test_round_trip_of_an_rna_float_is_not_a_new_mount(self):
        self.settings.mount_t[1] += 0.25
        self.assertIn('bake again', self.warnings())
        self.settings.mount_t[1] -= 0.25
        self.assertEqual(baker.status(self.settings), [])

    def test_landmarks_are_relative_to_the_playing_guitar(self):
        self.obj.location.x += 1000.0
        for frame in (1, 4, 8):
            self.scene.frame_set(frame)
            self.assertEqual(baker.status(self.settings), [])
        found = landmarks.find(self.root)
        for role in ('NUT', 'STRUM_A', 'FRETBOARD_PLANE'):
            with self.subTest(role=role):
                point = found[role]
                old = point.location.copy()
                point.location.x += 0.01
                bpy.context.view_layer.update()
                self.assertIn('bake again', self.warnings())
                point.location = old
                bpy.context.view_layer.update()
                self.assertEqual(baker.status(self.settings), [])

    def test_plane_orientation_and_degenerate_scale(self):
        plane = landmarks.find(self.root)['FRETBOARD_PLANE']
        plane.rotation_quaternion.x += 0.1
        bpy.context.view_layer.update()
        self.assertIn('landmarks', self.warnings())
        self.root.scale.x = 0.0
        bpy.context.view_layer.update()
        self.assertIn('scale', self.warnings())

    def test_display_refine_and_post_processing_do_not_refresh_a_stale_bake(self):
        settings = self.settings
        settings.show_overlay = not settings.show_overlay
        settings.bake_hide_meshes = not settings.bake_hide_meshes
        settings.active_magnet_index = 2
        settings.magnets[0].name = 'My strum magnet'
        settings.smooth_cutoff_arms = 4.0
        settings.reclamp_tolerance_m = 0.001
        settings.prep.intensity = 1.3
        settings.use_scene_frame_range = False
        settings.frame_start, settings.frame_end = self.scene.frame_start, self.scene.frame_end
        refine = keys.bake_strips(self.obj)[keys.REFINE][1].action
        refine.name = 'My corrections'
        keys.write(keys.Channels(refine, self.obj).new('location', 0, 'Manual'), [1, 8], [0.0, 0.01])
        self.assertEqual(baker.status(settings), [])
        settings.relax = 0.5
        for operator in (bpy.ops.gtr.smooth_bake, bpy.ops.gtr.reclamp):
            self.assertEqual(operator(), {'FINISHED'})
            self.assertIn('bake again', self.warnings())
        bpy.ops.gtr.bake()
        self.assertEqual(baker.status(settings), [])
        self.assertEqual(keys.bake_strips(self.obj)[keys.REFINE][1].action, refine)

    def test_inputs_are_captured_before_sampling(self):
        job = baker.BakeJob(bpy.context, self.rig)
        job.step(bpy.context)
        self.settings.aim_weight = 0.48
        job.run(bpy.context)
        self.assertIn('bake again', self.warnings())

    def test_missing_arm_or_guitar_and_mismatched_generations(self):
        previous = keys.bake_strips(self.root)[keys.GUITAR][1].action.copy()
        bpy.ops.gtr.bake()
        track, strip = keys.bake_strips(self.root)[keys.GUITAR]
        strip.action = previous
        self.assertIn('bake again', self.warnings())
        self.root.animation_data.nla_tracks.remove(track)
        self.assertIn('bake again', self.warnings())

    @unittest.skipUnless(keys.slotted(), 'Action slots require Blender 4.4 or later')
    def test_missing_or_replaced_bake_slot_needs_rebinding(self):
        for owner, role in ((self.obj, keys.ARM), (self.root, keys.GUITAR)):
            strip = keys.bake_strips(owner)[role][1]
            original = strip.action_slot
            other = keys.Channels(strip.action, owner)
            keys.write(other.new('location', 0, 'Other'), [1, 8], [1, 1])
            for slot in (None, other.slot):
                strip.action_slot = slot
                self.assertIn('slot', self.warnings())
            strip.action_slot = original
            self.assertEqual(baker.status(self.settings), [])


class PrepInputsTest(BakeTest):
    build_rig = staticmethod(rigs.mmd)

    def setUp(self):
        super().setUp()
        frames = range(1, 13)
        animate(self.obj, self.root, frames=frames)
        perform(self.obj, frames=frames, elbow=0.0)
        self.assertEqual(bpy.ops.gtr.apply_prep(), {'FINISHED'})
        self.assertEqual(bpy.ops.gtr.bake(), {'FINISHED'})

    def test_only_an_applied_prep_changes_the_bake_input(self):
        self.settings.prep.intensity = 0.7
        self.assertTrue(prepjob.status(self.settings))
        self.assertEqual(baker.status(self.settings), [])
        bpy.ops.gtr.apply_prep()
        self.assertTrue(any('bake again' in text for _, text in baker.status(self.settings)))
        bpy.ops.gtr.bake()
        self.assertEqual(baker.status(self.settings), [])
        bpy.ops.gtr.remove_prep()
        self.assertTrue(any('bake again' in text for _, text in baker.status(self.settings)))

    @unittest.skipUnless(keys.slotted(), 'Action slots require Blender 4.4 or later')
    def test_prep_slot_change_and_legacy_input_records(self):
        strip = keys.bake_strips(self.obj)[keys.PREP][1]
        original = strip.action_slot
        original.name_display = 'Renamed'
        self.assertEqual(baker.status(self.settings), [])
        other = keys.Channels(strip.action, self.obj)
        keys.write(other.new('location', 0, 'Other'), [1, 12], [2, 2])
        strip.action_slot = other.slot
        self.assertTrue(any('GuitarPrep layer changed' in text for _, text in baker.status(self.settings)))
        strip.action_slot = original
        self.assertEqual(baker.status(self.settings), [])
        for owner, role in ((self.obj, keys.ARM), (self.root, keys.GUITAR)):
            action = keys.bake_strips(owner)[role][1].action
            record = json.loads(action[layer_inputs.INPUTS_PROP])
            record.pop('slots')
            action[layer_inputs.INPUTS_PROP] = json.dumps(record)
        self.assertEqual(baker.status(self.settings), [])
        self.settings.mount_t[0] += 0.1
        self.assertTrue(any('mount changed' in text for _, text in baker.status(self.settings)))

    def test_prep_timebase_and_output_settings(self):
        fps = self.scene.render.fps
        try:
            self.scene.render.fps += 1
            self.assertTrue(any('Apply Prep again' in text for _, text in prepjob.status(self.settings)))
        finally:
            self.scene.render.fps = fps
        self.assertEqual(prepjob.status(self.settings), [])
        self.settings.bake_interpolation = 'BEZIER'
        self.assertTrue(any('Apply Prep again' in text for _, text in prepjob.status(self.settings)))

    def test_disabled_prep_strip_is_not_sampled(self):
        strip = keys.bake_strips(self.obj)[keys.PREP][1]
        strip.mute = True
        self.assertTrue(baker.status(self.settings))
        bpy.ops.gtr.bake()
        self.assertEqual(keys.bake_strips(self.obj)[keys.ARM][1].action[keys.PREP_SERIAL_PROP], 0)
        strip.mute = False
        self.assertTrue(any('bake again' in text for _, text in baker.status(self.settings)))

    def test_out_of_range_prep_is_not_a_bake_input(self):
        strip = keys.bake_strips(self.obj)[keys.PREP][1]
        strip.frame_start_ui = 61
        self.assertEqual(bpy.ops.gtr.bake(), {'FINISHED'})
        action = keys.bake_strips(self.obj)[keys.ARM][1].action
        self.assertEqual(action[keys.PREP_SERIAL_PROP], 0)
        self.assertIn('does not cover', self.settings.bake_report)
        self.assertNotIn('muted', self.settings.bake_report)
        for status in (prepjob.status, baker.status):
            messages = status(self.settings)
            self.assertTrue(any('does not cover' in text for _, text in messages))
            self.assertFalse(any('before this prep' in text for _, text in messages))
        strip.frame_start_ui = 71
        self.assertFalse(any('layer changed' in text for _, text in baker.status(self.settings)))
        strip.frame_start_ui = 1
        self.assertTrue(any('layer changed' in text for _, text in baker.status(self.settings)))

    def test_prep_coverage_includes_held_frames_and_combines_split_clips(self):
        track, strip = keys.bake_strips(self.obj)[keys.PREP]
        strip.frame_start_ui = 3.25
        strip.extrapolation = 'HOLD_FORWARD'
        self.assertTrue(any('1-3' in text for _, text in prepjob.status(self.settings)))
        strip.extrapolation = 'HOLD'
        self.assertEqual(prepjob.status(self.settings), [])
        strip.frame_start_ui = 1
        strip.extrapolation = 'NOTHING'
        strip.frame_end_ui = 5
        other = track.strips.new('Second half', 8, strip.action)
        other.extrapolation = 'NOTHING'
        self.assertTrue(any('6-7' in text for _, text in prepjob.status(self.settings)))
        bpy.ops.gtr.bake()
        self.assertIn('6-7', self.settings.bake_report)
        self.assertTrue(any('6-7' in text for _, text in baker.status(self.settings)))
        strip.extrapolation = 'HOLD_FORWARD'
        self.assertEqual(prepjob.status(self.settings), [])
        other.frame_start_ui = 6
        strip.extrapolation = 'NOTHING'
        self.assertEqual(prepjob.status(self.settings), [])

    def test_mute_and_solo_follow_the_actual_prep_input(self):
        data = self.obj.animation_data
        source = data.nla_tracks[0]
        for owner, name, value in ((source, 'is_solo', True), (data, 'use_nla', False)):
            with self.subTest(name=name):
                setattr(owner, name, value)
                self.assertTrue(baker.status(self.settings))
                self.assertEqual(keys.prep_serial(self.obj, playing=True), 0)
                setattr(owner, name, not value)
                self.assertEqual(baker.status(self.settings), [])

    def test_prep_uses_the_options_it_records_when_sampling_starts(self):
        job = prepjob.PrepJob(bpy.context, self.rig)
        job.step(bpy.context)
        self.settings.prep.snap_picking = True
        self.settings.bake_interpolation = 'BEZIER'
        job.run(bpy.context)
        self.assertTrue(any('settings changed' in text for _, text in prepjob.status(self.settings)))
        self.settings.prep.snap_picking = False
        self.settings.bake_interpolation = 'LINEAR'
        self.assertEqual([level for level, _ in prepjob.status(self.settings)], ['WARNING'])

    def test_legacy_records_keep_the_serial_check_until_the_next_bake(self):
        for owner in (self.obj, self.root):
            for role, (_, strip) in keys.bake_strips(owner).items():
                if role != keys.REFINE:
                    del strip.action[layer_inputs.INPUTS_PROP]
        self.assertEqual(prepjob.status(self.settings), [])
        self.assertEqual([level for level, _ in baker.status(self.settings)], ['INFO'])
        bpy.ops.gtr.apply_prep()
        self.assertIn('WARNING', [level for level, _ in baker.status(self.settings)])
        bpy.ops.gtr.bake()
        self.assertEqual(baker.status(self.settings), [])

    def test_preview_and_renaming_do_not_change_inputs(self):
        self.assertEqual(bpy.ops.gtr.solve_frame(), {'FINISHED'})
        for role, (track, strip) in keys.bake_strips(self.obj).items():
            track.name = strip.name = strip.action.name = 'Edited ' + role
        self.assertEqual(baker.status(self.settings), [])
        self.assertEqual(bpy.ops.gtr.clear_solve(), {'FINISHED'})
        self.assertEqual(baker.status(self.settings), [])
        track, strip = keys.bake_strips(self.obj)[keys.PREP]
        strip.frame_start_ui += 2
        self.assertTrue(any('bake again' in text for _, text in baker.status(self.settings)))
