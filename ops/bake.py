"""Bake operators (§8, §9): gtr.bake, gtr.reclamp and gtr.smooth_bake go through the frames one by one, as modal
operators with a progress bar when invoked from the UI (Esc cancels and changes nothing) and to the end when called
from a script; gtr.remove_bake. Diagnostics (§10.6): gtr.jump_worst_frame and gtr.show_diagnostics."""

import bpy
from bpy.props import EnumProperty, IntProperty

from ..i18n import CONTEXT, msg, report as rpt, tip
from ..core import baker, diagnostics, keys
from ..rig import build
from .common import report, tag_redraw
from .job import JobOperator as _JobOperator
from .rig import poll_solve


class GTR_OT_bake(_JobOperator, bpy.types.Operator):
    """Solve every frame of the range and key the arms and the guitar into GuitarBake NLA strips, with a
    GuitarRefine layer on top for your corrections. Esc cancels"""

    bl_idname = "gtr.bake"
    bl_label = "Bake"
    bl_translation_context = CONTEXT
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return poll_solve(cls, context)

    def make_job(self, context, rig):
        return baker.BakeJob(context, rig)


class GTR_OT_reclamp(_JobOperator, bpy.types.Operator):
    """Play the bake back and, on the frames where a hand went into a barrier or the chest collider, push it out
    and solve that arm again. Esc cancels"""

    bl_idname = "gtr.reclamp"
    bl_label = "Re-clamp"
    bl_translation_context = CONTEXT
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        if not poll_solve(cls, context):
            return False
        if keys.ARM not in keys.bake_strips(context.scene.gtr.armature):
            cls.poll_message_set(tip("Bake first"))
            return False
        return True

    def make_job(self, context, rig):
        return baker.ReclampJob(context, rig)


class GTR_OT_smooth_bake(_JobOperator, bpy.types.Operator):
    """Low-pass the baked arm and guitar keys, forward and backward so nothing lags; in Correction mode only what
    the solve changed in the arms, so their quick motion stays. Re-clamp afterwards to restore the contacts. Esc
    cancels"""

    bl_idname = "gtr.smooth_bake"
    bl_label = "Smooth"
    bl_translation_context = CONTEXT
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        settings = context.scene.gtr
        if not any({keys.ARM, keys.GUITAR} & set(keys.bake_strips(owner)) for owner in baker.bake_owners(settings)):
            cls.poll_message_set(tip("Bake first"))
            return False
        return True

    def make_job(self, context, rig):
        return baker.SmoothJob(context, rig)


class GTR_OT_remove_bake(bpy.types.Operator):
    """Remove the GuitarBake and GuitarRefine tracks and the bake actions, and put back the animation and the
    guitar's parent as they were before the bake. Refine actions with keys are kept"""

    bl_idname = "gtr.remove_bake"
    bl_label = "Remove Bake"
    bl_translation_context = CONTEXT
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        if not baker.has_bake(context.scene.gtr):
            cls.poll_message_set(tip("There is no bake"))
            return False
        return True

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        try:
            messages = baker.remove_bake(context, build.find(context.scene.gtr))
        except baker.BakeError as exc:
            self.report({'ERROR'}, rpt(exc))
            return {'CANCELLED'}
        report(self, messages)
        tag_redraw(context)
        return {'FINISHED'}


def _poll_diagnostics(cls, context):
    if diagnostics.action_of(diagnostics.find(context.scene.gtr)) is None:
        cls.poll_message_set(tip("Bake first: the bake records the diagnostics"))
        return False
    return True


class GTR_OT_jump_worst_frame(bpy.types.Operator):
    """Go to the frame where the last bake's solve was worst by the chosen measure"""

    bl_idname = "gtr.jump_worst_frame"
    bl_label = "Jump to Worst Frame"
    bl_translation_context = CONTEXT
    bl_options = {'REGISTER'}

    metric: EnumProperty(name="Measure", items=[metric[:3] for metric in diagnostics.METRICS], translation_context=CONTEXT)
    rank: IntProperty(name="Rank", default=1, min=1, description="1 for the worst frame, 2 for the next, and so on", translation_context=CONTEXT)

    @classmethod
    def poll(cls, context):
        return _poll_diagnostics(cls, context)

    @classmethod
    def description(cls, context, properties):
        _id, name, text, _unit = diagnostics.METRIC_BY_ID[properties.metric]
        return tip(msg("Go to worst frame #{rank} by {measure}: {description}",
                       rank=properties.rank, measure=msg(name), description=msg(text)))

    def execute(self, context):
        scene = context.scene
        ranked = diagnostics.ranking(diagnostics.find(scene.gtr), self.metric, self.rank)
        name = msg(diagnostics.METRIC_BY_ID[self.metric][1])
        if len(ranked) < self.rank:
            self.report({'INFO'}, rpt(msg('No frame of the bake has a {name} above 0.', name=name) if not ranked else
                                  msg(
                                      'Only {ranked_count} frames have a {name} above 0.',
                                      ranked_count=len(ranked), name=name)))
            return {'CANCELLED'}
        frame, value = ranked[self.rank - 1]
        scene.frame_set(frame)
        self.report({'INFO'}, rpt(msg(
            'Frame {frame}: {name} {value}.',
            frame=frame, name=name, value=diagnostics.format_value(self.metric, value))))
        return {'FINISHED'}


class GTR_OT_show_diagnostics(bpy.types.Operator):
    """Select the GTR_Diagnostics empty, whose curves show what the solve did on each frame in the Graph Editor"""

    bl_idname = "gtr.show_diagnostics"
    bl_label = "Select Curves"
    bl_translation_context = CONTEXT
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        if context.mode != 'OBJECT':
            cls.poll_message_set(tip("Switch to Object Mode first"))
            return False
        return _poll_diagnostics(cls, context)

    def execute(self, context):
        obj = diagnostics.find(context.scene.gtr)
        if not obj.visible_get():
            self.report({'WARNING'}, rpt(msg(
                '{name} is hidden or in an excluded collection: unhide it to see its curves.',
                name=obj.name)))
            return {'CANCELLED'}
        for other in context.selected_objects:
            other.select_set(False)
        obj.select_set(True)
        context.view_layer.objects.active = obj
        self.report({'INFO'}, rpt(msg('Selected {name}: its curves are in the Graph Editor.', name=obj.name)))
        return {'FINISHED'}


CLASSES = (GTR_OT_bake, GTR_OT_reclamp, GTR_OT_smooth_bake, GTR_OT_remove_bake, GTR_OT_jump_worst_frame,
           GTR_OT_show_diagnostics)
register, unregister = bpy.utils.register_classes_factory(CLASSES)
