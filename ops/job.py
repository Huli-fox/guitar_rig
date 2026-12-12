"""Run frame jobs synchronously or in short UI timer slices."""

import time
import traceback

from ..i18n import iface, msg, report as rpt
from ..core.jobs import JobError
from ..rig import build
from .common import report, tag_redraw

STEP_SECONDS = 0.1


class JobOperator:
    """Operator mixin. Subclasses provide a job after checking their own prerequisites."""

    _job = None
    _timer = None
    _progress = False

    def make_job(self, context, rig):
        raise NotImplementedError

    def _start(self, context):
        try:
            return self.make_job(context, build.find(context.scene.gtr))
        except JobError as exc:
            self.report({'ERROR'}, rpt(exc))
            return None

    def _finished(self, context, messages):
        report(self, messages)
        tag_redraw(context)
        return {'FINISHED'}

    def execute(self, context):
        job = self._start(context)
        if job is None:
            return {'CANCELLED'}
        try:
            messages = job.run(context)
        except JobError as exc:
            self.report({'ERROR'}, rpt(exc))
            return {'CANCELLED'}
        return self._finished(context, messages)

    def invoke(self, context, event):
        job = self._start(context)
        if job is None:
            return {'CANCELLED'}
        self._job = job
        wm = context.window_manager
        try:
            self._timer = wm.event_timer_add(0.01, window=context.window)
            wm.progress_begin(0, 100)
            self._progress = True
            self._status(context)
            if not wm.modal_handler_add(self):
                raise JobError(msg('Blender could not start the interactive task.'))
        except Exception as exc:
            return self._failed(context, exc)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        job = self._job
        if event.type == 'ESC':
            self.cancel(context)
            self.report({'WARNING'}, rpt(msg(
                '{operation} cancelled at frame {frame}: nothing was changed.',
                operation=msg(self.bl_label), frame=job.frame)))
            return {'CANCELLED'}
        if event.type != 'TIMER':
            return {'RUNNING_MODAL'}
        try:
            deadline = time.perf_counter() + STEP_SECONDS
            while not job.done and time.perf_counter() < deadline:
                job.step(context)
            if not job.done:
                context.window_manager.progress_update(job.progress * 100.0)
                self._status(context)
                return {'RUNNING_MODAL'}
            messages = job.finish(context)
        except Exception as exc:
            return self._failed(context, exc)
        self._end(context)
        return self._finished(context, messages)

    def _failed(self, context, exc):
        traceback.print_exc()
        frame = self._job.frame
        self.cancel(context)
        self.report({'ERROR'}, rpt(msg(
            '{operation} failed at frame {frame}: {error}',
            operation=msg(self.bl_label), frame=frame, error=exc)))
        return {'CANCELLED'}

    def cancel(self, context):
        job = self._job
        if job is not None:
            try:
                self._end(context)
            finally:
                job.cancel(context)

    def _status(self, context):
        job = self._job
        if context.workspace is not None:
            context.workspace.status_text_set(iface(msg(
                '{operation}: frame {frame} ({progress:.0%}). Esc to cancel.',
                operation=msg(self.bl_label), frame=job.frame, progress=job.progress)))

    def _end(self, context):
        self._job = None
        wm = context.window_manager
        if self._timer is not None:
            wm.event_timer_remove(self._timer)
            self._timer = None
        if self._progress:
            self._progress = False
            wm.progress_end()
            if context.workspace is not None:
                context.workspace.status_text_set(None)
