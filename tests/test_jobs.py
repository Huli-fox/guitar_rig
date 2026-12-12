"""Shared task lifecycle, including failures before and during finish."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from guitar_rig.core import jobs
from guitar_rig.ops.job import JobOperator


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

    def test_modal_finish_failure_releases_timer_once(self):
        manager = Mock()
        context = SimpleNamespace(window_manager=manager, workspace=None)
        runner = JobOperator()
        job = FailingJob('finish')
        runner._job = job
        runner._timer = timer = object()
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
