"""Separate quick wrist strokes from the slow motion that the magnets should constrain.

Filter in chest space so that body motion does not contribute a stroke. Bake samples the full frame range;
Solve Frame uses a bounded window and restores the scene before the regular pose sample.
"""

import numpy as np
from mathutils import Vector

from .. import filters, keys
from ..bonemap import SIDES
from ..jobs import Temp, frame_range

PASSTHROUGH_WINDOW_S = 2.0


def passthrough_sides(settings):
    if settings.passthrough_gain <= 0.0:
        return ()
    return tuple(side for side in SIDES if side in settings.passthrough_hands)


def read_wrists(obj, chains, chest):
    """Return the wrist heads and chest matrix in world space on the current evaluated frame."""
    world = obj.matrix_world
    wrists = {side: np.array(world @ obj.pose.bones[chain.hand].head) for side, chain in chains.items()}
    return wrists, np.array(world @ obj.pose.bones[chest].matrix)


def passthrough_details(settings, wrists, chest, fps):
    """Return the high-frequency world-space wrist offsets, shaped (frames, 3) per enabled side."""
    chest = np.asarray(chest, dtype=np.float64)
    inverse = np.linalg.inv(chest)
    out = {}
    for side in passthrough_sides(settings):
        local = np.einsum('nij,nj->ni', inverse[:, :3, :3], wrists[side]) + inverse[:, :3, 3]
        detail = local - filters.filtfilt(local, settings.passthrough_cutoff, fps)
        out[side] = np.einsum('nij,nj->ni', chest[:, :3, :3], detail) * settings.passthrough_gain
    return out


def passthrough_window(scene, frame, fps):
    """Clip to the bake range, using the scene range for a frame outside it."""
    start, end = frame_range(scene)
    if not start <= frame <= end:
        start, end = scene.frame_start, scene.frame_end
    reach = int(round(PASSTHROUGH_WINDOW_S * fps))
    return list(range(min(frame, max(start, frame - reach)), max(frame, min(end, frame + reach)) + 1))


def sample_passthrough(context, rig, setup):
    scene = context.scene
    settings = scene.gtr
    if not passthrough_sides(settings):
        return {}
    obj = rig.armature
    current = scene.frame_current
    frames = passthrough_window(scene, current, setup.fps)
    wrists = {side: np.empty((len(frames), 3)) for side in SIDES}
    chest = np.empty((len(frames), 4, 4))
    temp = Temp(context, (obj,), keys.ROLES, settings.bake_hide_meshes)
    try:
        rig.set_active(False)
        for index, frame in enumerate(frames):
            scene.frame_set(frame)
            found, chest[index] = read_wrists(obj, rig.chains, obj.gtr_char.bone_map.chest)
            for side in SIDES:
                wrists[side][index] = found[side]
    finally:
        temp.restore()
    index = frames.index(current)
    details = passthrough_details(settings, wrists, chest, setup.fps)
    return {side: Vector(values[index]) for side, values in details.items()}
