"""Shared time settings and temporary changes to the evaluated scene."""

from ...i18n import msg
from .. import keys
from .base import JobError


def scene_fps(scene):
    return scene.render.fps / (scene.render.fps_base or 1.0)


def frame_range(scene):
    """Inclusive start and end of the configured bake range."""
    settings = scene.gtr
    if settings.use_scene_frame_range:
        return scene.frame_start, scene.frame_end
    return settings.frame_start, settings.frame_end


def check_tweak(owners, error_type=JobError):
    for owner in owners:
        if owner is None:
            continue
        data = owner.animation_data
        if data is not None and data.use_tweak_mode:
            raise error_type(msg('{name} is in NLA tweak mode: leave it in the NLA editor first.', name=owner.name))


def end_preview(settings, rig):
    """Release a Solve Frame preview only after the job has validated its inputs."""
    settings.solve_active = False
    if rig is not None:
        rig.set_active(False)
    keys.unmute_after_solve(settings.armature)


class Temp:
    """Save the frame, mute selected layers and optionally hide meshes until restore."""

    def __init__(self, context, owners, roles, hide_meshes):
        scene = context.scene
        self.scene = scene
        self.frame = (scene.frame_current, scene.frame_subframe)
        self.muted = keys.mute(owners, roles)
        self.hidden = []
        if hide_meshes:
            for obj in scene.objects:
                if obj.type == 'MESH' and not obj.hide_viewport:
                    obj.hide_viewport = True
                    self.hidden.append(obj)

    def unmute(self):
        keys.unmute(self.muted)
        self.muted = []

    def restore(self):
        if self.frame is None:
            return
        self.unmute()
        for obj in self.hidden:
            try:
                obj.hide_viewport = False
            except ReferenceError:
                pass
        self.hidden = []
        self.scene.frame_set(self.frame[0], subframe=self.frame[1])
        self.frame = None
