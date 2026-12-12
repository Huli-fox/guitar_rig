"""Shared task lifecycle, scene restoration and job-specific errors."""

import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import bpy

import rigs
from guitar_rig.core import baker, jobs, keys, prepjob, solver
from guitar_rig.core.solve import passthrough
from guitar_rig.ops.job import JobOperator
from test_baker import BakeTest, animate
from test_guitar import TMP_DIR


class FailingJob(jobs.Job):
    frames = (12,)

    def __init__(self, failure):
        self.failure = failure
        self.cancellations = 0

    def step(self, context):
        if self.failure == 'step':
            raise jobs.JobError('step')
        self.index += 1

    def finish(self, context):
        raise jobs.JobError('finish')

    def cancel(self, context):
        self.cancellations += 1


class JobTest(unittest.TestCase):
    def test_synchronous_cleanup(self):
        for failure in ('step', 'finish'):
            with self.subTest(failure=failure):
                job = FailingJob(failure)
                with self.assertRaisesRegex(jobs.JobError, failure):
                    job.run(None)
                self.assertEqual(job.cancellations, 1)

    def test_failed_modal_start_cancels_only_acquired_resources(self):
        for failure in ('timer', 'progress', 'handler'):
            with self.subTest(failure=failure):
                manager = Mock()
                if failure == 'timer':
                    manager.event_timer_add.side_effect = RuntimeError('timer unavailable')
                elif failure == 'progress':
                    manager.progress_begin.side_effect = RuntimeError('progress unavailable')
                else:
                    manager.modal_handler_add.return_value = False
                context = SimpleNamespace(window_manager=manager, window=None, workspace=None)
                job = FailingJob('step')
                runner = JobOperator()
                runner._start = Mock(return_value=job)
                runner.report = Mock()
                runner.bl_label = 'Bake'
                with patch('traceback.print_exc'):
                    self.assertEqual(runner.invoke(context, None), {'CANCELLED'})
                runner.cancel(context)
                self.assertEqual(job.cancellations, 1)
                self.assertEqual(manager.progress_end.call_count, int(failure == 'handler'))
                if failure == 'timer':
                    manager.event_timer_remove.assert_not_called()
                else:
                    manager.event_timer_remove.assert_called_once_with(manager.event_timer_add.return_value)
                self.assertEqual(runner.report.call_args.args[0], {'ERROR'})

    def test_modal_finish_failure_releases_timer_once(self):
        manager = Mock()
        context = SimpleNamespace(window_manager=manager, workspace=None)
        runner = JobOperator()
        job = FailingJob('finish')
        runner._job = job
        runner._timer = timer = object()
        runner._progress = True
        runner.report = Mock()
        runner.bl_label = 'Bake'
        with patch('traceback.print_exc'):
            self.assertEqual(runner.modal(context, SimpleNamespace(type='TIMER')), {'CANCELLED'})
        runner.cancel(context)
        self.assertEqual(job.cancellations, 1)
        manager.event_timer_remove.assert_called_once_with(timer)
        manager.progress_end.assert_called_once_with()
        self.assertIn('failed at frame 12', runner.report.call_args.args[1])

    def test_time_and_range(self):
        scene = SimpleNamespace(render=SimpleNamespace(fps=30, fps_base=1.001), frame_start=10, frame_end=20,
                                gtr=SimpleNamespace(use_scene_frame_range=True, frame_start=-5, frame_end=5))
        self.assertAlmostEqual(jobs.scene_fps(scene), 30 / 1.001)
        self.assertEqual(jobs.frame_range(scene), (10, 20))
        scene.gtr.use_scene_frame_range = False
        self.assertEqual(jobs.frame_range(scene), (-5, 5))
        self.assertEqual(jobs.format_frames([1, 2, 3, 4], 2), '1, 2 and 2 more')


class LinkedMeshTest(BakeTest):
    def setUp(self):
        super().setUp()
        self.scene.frame_start, self.scene.frame_end = 1, 4
        self.scene.frame_set(3, subframe=0.25)
        other = bpy.data.scenes.new('Other')
        self.addCleanup(bpy.data.scenes.remove, other)
        self.local = bpy.data.objects.new('Shared', bpy.data.meshes.new('Shared'))
        other.collection.objects.link(self.local)
        os.makedirs(TMP_DIR, exist_ok=True)
        path = os.path.join(TMP_DIR, 'mesh_visibility.blend')
        bpy.data.libraries.write(path, {self.local})
        self.local.hide_viewport = True
        with bpy.data.libraries.load(path, link=True) as (_, loaded):
            loaded.objects = [self.local.name]
        self.linked = loaded.objects[0]
        self.addCleanup(bpy.data.libraries.remove, self.linked.library)
        self.scene.collection.objects.link(self.linked)
        self.assertEqual(self.linked.name, self.local.name)
        self.assertFalse(self.linked.hide_viewport)

    def assert_restored(self):
        self.assertEqual((self.linked.hide_viewport, self.local.hide_viewport), (False, True))
        self.assertEqual((self.scene.frame_current, self.scene.frame_subframe), (3, 0.25))

    def test_solve_frame(self):
        self.assertEqual(bpy.ops.gtr.solve_frame(), {'FINISHED'})
        self.assert_restored()

    def test_sampling_failure(self):
        with patch.object(passthrough, 'read_wrists', side_effect=RuntimeError('sampling failed')):
            with self.assertRaisesRegex(RuntimeError, 'sampling failed'):
                solver.solve(bpy.context, self.rig)
        self.assert_restored()

    def test_cancel_bake(self):
        job = baker.BakeJob(bpy.context, self.rig)
        job.step(bpy.context)
        self.assertTrue(self.linked.hide_viewport)
        job.cancel(bpy.context)
        self.assert_restored()


class SceneJobTest(BakeTest):
    build_rig = staticmethod(rigs.mmd)

    def test_rejected_operations_leave_the_current_preview_controllable(self):
        animate(self.obj, self.root, frames=range(1, 5))
        self.assertEqual(bpy.ops.gtr.bake(), {'FINISHED'})
        for operation in (baker.BakeJob, prepjob.PrepJob, baker.ReclampJob, solver.solve):
            with self.subTest(operation=operation.__name__):
                preview = solver.solve(bpy.context, self.rig)
                if operation is baker.BakeJob:
                    self.root.delta_location.x = 0.1
                elif operation is prepjob.PrepJob:
                    self.settings.use_scene_frame_range = False
                    self.settings.frame_start, self.settings.frame_end = 4, 1
                else:
                    self.settings.mount_source = 'NONE'
                with self.assertRaises(jobs.JobError):
                    operation(bpy.context, self.rig)
                self.root.delta_location.x = 0.0
                self.settings.use_scene_frame_range = True
                self.settings.mount_source = 'PRESET'
                self.assertIs(solver.shown_result(self.scene), preview)
                self.assertEqual(bpy.ops.gtr.clear_solve(), {'FINISHED'})
                self.assertFalse(any(track.mute for track in self.obj.animation_data.nla_tracks))

    def test_removed_and_renamed_meshes(self):
        meshes = [obj for obj in self.scene.objects if obj.type == 'MESH' and not obj.hide_viewport]
        temp = jobs.Temp(bpy.context, (), (), True)
        bpy.data.objects.remove(meshes[0])
        meshes[1].name = 'Renamed'
        temp.restore()
        self.assertFalse(any(obj.hide_viewport for obj in meshes[1:]))

    def test_tweak_mode_errors(self):
        animate(self.obj, self.root, frames=range(1, 5))
        self.assertEqual(bpy.ops.gtr.bake(), {'FINISHED'})
        data = self.obj.animation_data
        track, strip = keys.bake_strips(self.obj)[keys.ARM]
        data.nla_tracks.active = track
        strip.select = True
        data.use_tweak_mode = True
        self.addCleanup(setattr, data, 'use_tweak_mode', False)
        self.assertTrue(data.use_tweak_mode)
        for job, error, operator in (
                (baker.BakeJob, baker.BakeError, bpy.ops.gtr.bake),
                (baker.SmoothJob, baker.BakeError, bpy.ops.gtr.smooth_bake),
                (baker.ReclampJob, baker.BakeError, bpy.ops.gtr.reclamp),
                (prepjob.PrepJob, prepjob.PrepError, bpy.ops.gtr.apply_prep)):
            with self.subTest(job=job.__name__):
                with self.assertRaisesRegex(jobs.JobError, 'NLA tweak mode') as raised:
                    job(bpy.context, self.rig)
                with self.assertRaisesRegex(RuntimeError, 'NLA tweak mode'):
                    operator()
                self.assertIs(type(raised.exception), error)

    def test_smooth_checks_all_edited_actions_in_both_modes(self):
        animate(self.obj, self.root, frames=range(1, 5))
        self.assertEqual(bpy.ops.gtr.bake(), {'FINISHED'})
        for owner, role in ((self.obj, keys.ARM), (self.root, keys.GUITAR)):
            data = owner.animation_data
            track, strip = keys.bake_strips(owner)[role]
            data.nla_tracks.active = track
            strip.select = True
            data.use_tweak_mode = True
            try:
                self.assertTrue(data.use_tweak_mode)
                for mode in ('KEYS', 'CORRECTION'):
                    with self.subTest(role=role, mode=mode):
                        self.settings.smooth_mode = mode
                        with self.assertRaisesRegex(baker.BakeError, 'NLA tweak mode'):
                            baker.SmoothJob(bpy.context, self.rig)
            finally:
                data.use_tweak_mode = False
