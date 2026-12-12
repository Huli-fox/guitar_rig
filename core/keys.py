"""Keyframes and NLA tracks for the bake (§8).

Actions: Blender 4.4 introduced slotted actions (layers, keyframe strips, channelbags per slot) and 5.0 removed
the legacy `Action.fcurves`. `Channels` writes F-curves through whichever API the running Blender has; keys are
written densely, one per frame, with `foreach_set`.

NLA: the add-on's actions carry a `gtr_bake` custom property with their role (ARM, GUITAR, REFINE, PREP). On each
owner (the armature, GTR_ROOT) a bake leaves, from the bottom up:
    the user's tracks, then the owner's active action pushed down into a track of its own,
    "GuitarPrep" (armature only, from Apply Prep, prepjob.py): the touched-up mocap, blend Replace,
    "GuitarBake": the solved channels, blend Replace, nothing outside the bake range,
    "GuitarRefine": an empty action, blend Combine, for the user's corrections (§17).
The active action is evaluated above every NLA track, so a Replace strip below it would be overridden: the bake
and the prep push it down first, as the NLA editor's Push Down does, and it is put back once neither is left. A
re-bake replaces the bake track right under the refine track, which it leaves as it is: it holds the user's work.
The prep track always sits right above the pushed-down action, so the bake goes above it.

To read the mocap again (a re-bake, Solve Frame), the add-on's bake tracks are muted (ROLES); the prep track plays
on, as it is the mocap the solve reads. Apply Prep reads the raw mocap, with every track muted (ALL_ROLES). A
channel the mocap does not animate would then keep the last value that played, so the bake and the prep remember
such static values first (record_static) and muting puts them back.
"""

import math
from contextlib import contextmanager

import bpy
import numpy as np

from .layers import (ALL_ROLES, ARM, BAKED, GUITAR, PREP, REFINE, ROLES, TAG, TRACK_NAMES, bake_strips,
                     checked_tracks, is_ours, our_tracks as _our_tracks, pushed_source)

SOURCE_PROP = "gtr_bake_source"     # on an owner whose active action a bake pushed down: [track, action]
INTERPOLATION = {'CONSTANT': 0, 'LINEAR': 1, 'BEZIER': 2}


def slotted():
    """Whether this Blender has slotted actions (4.4 and later)."""
    return "slots" in bpy.types.Action.bl_rna.properties


def new_action(name, role, batch=None):
    action = batch.action(name) if batch is not None else bpy.data.actions.new(name)
    action[TAG] = role
    return action


class Channels:
    """The F-curves of one owner (an Object) in an action: on slotted actions, those of `slot`, or of a new slot
    for the owner."""

    def __init__(self, action, owner, slot=None):
        self.action = action
        self.slot = None
        self.channelbag = None
        if slotted():
            self.slot = slot or action.slots.new(id_type=owner.id_type, name=owner.name)
            layer = action.layers[0] if len(action.layers) else action.layers.new("Layer")
            strip = layer.strips[0] if len(layer.strips) else layer.strips.new(type='KEYFRAME')
            self.channelbag = strip.channelbag(self.slot, ensure=True)

    def new(self, data_path, index, group):
        if self.channelbag is None:
            return self.action.fcurves.new(data_path, index=index, action_group=group)
        fcurves = self.channelbag.fcurves
        try:
            return fcurves.new(data_path, index=index, group_name=group)
        except TypeError:       # group_name came after 4.4
            fcurve = fcurves.new(data_path, index=index)
            groups = self.channelbag.groups
            fcurve.group = groups.get(group) or groups.new(group)
            return fcurve

    def find(self, data_path, index):
        if self.channelbag is None:
            return self.action.fcurves.find(data_path, index=index)
        return self.channelbag.fcurves.find(data_path, index=index)


def fcurves(action):
    """Every F-curve of an action, whichever API."""
    if action is None:
        return []
    if not slotted():
        return list(action.fcurves)
    found = []
    for layer in action.layers:
        for strip in layer.strips:
            for bag in getattr(strip, "channelbags", ()):
                found.extend(bag.fcurves)
    return found


def write(fcurve, frames, values, interpolation='LINEAR'):
    """Replace the keys of `fcurve` by one per frame."""
    count = len(frames)
    points = fcurve.keyframe_points
    if len(points):
        points.clear()
    points.add(count)
    co = np.empty(2 * count, dtype=np.float32)
    co[0::2] = frames
    co[1::2] = values
    points.foreach_set("co", co)
    points.foreach_set("interpolation", np.full(count, INTERPOLATION[interpolation], dtype=np.int32))
    fcurve.update()


def rotation_path(mode):
    return {'QUATERNION': "rotation_quaternion", 'AXIS_ANGLE': "rotation_axis_angle"}.get(mode, "rotation_euler")


def write_channels(channels, data_path, values, frames, group, interpolation):
    """Key values shaped (frames, components) on one F-curve per component."""
    for index in range(values.shape[1]):
        write(channels.new(data_path, index, group), frames, values[:, index], interpolation)


def read(fcurve):
    """(frames, values) of the keys of `fcurve` as float64 arrays."""
    count = len(fcurve.keyframe_points)
    co = np.empty(2 * count, dtype=np.float32)
    fcurve.keyframe_points.foreach_get("co", co)
    return co[0::2].astype(np.float64), co[1::2].astype(np.float64)


def set_values(fcurve, values):
    """Change the values of the keys of `fcurve`, keeping their frames."""
    frames, _ = read(fcurve)
    co = np.empty(2 * len(frames), dtype=np.float32)
    co[0::2] = frames
    co[1::2] = values
    fcurve.keyframe_points.foreach_set("co", co)
    fcurve.update()


def set_at(fcurve, frames, values):
    """Set the values of `fcurve` at `frames`, adding a key where there is none."""
    keyed, current = read(fcurve)
    missing = []
    for frame, value in zip(frames, values):
        index = int(np.searchsorted(keyed, frame - 1e-3))
        if index < len(keyed) and abs(keyed[index] - frame) < 1e-3:
            current[index] = value
        else:
            missing.append((frame, value))
    co = np.empty(2 * len(keyed), dtype=np.float32)
    co[0::2] = keyed
    co[1::2] = current
    fcurve.keyframe_points.foreach_set("co", co)
    for frame, value in missing:
        fcurve.keyframe_points.insert(frame, value, options={'FAST'})
    fcurve.update()


# Static values -------------------------------------------------------------------------------------------------

STATIC_PROP = "gtr_bake_static"     # on an owner: {"object": {prop: values}, "bones": {name: {prop: values}}}
TRANSFORM_PROPS = ("location", "rotation_quaternion", "rotation_euler", "rotation_axis_angle", "scale")


def static_values(owner, bones=(), transform=False):
    """Capture the original transform values before sampling, without changing the file on cancellation.

    Animation writes the values it evaluates into the properties, and a property nothing animates keeps the last
    one. So once a bake has played, a channel that the mocap does not animate holds a baked value: muting or
    removing the bake would leave it there. `apply_static` puts the remembered values back."""
    stored = owner.get(STATIC_PROP)
    data = stored.to_dict() if stored else {}
    data.setdefault("object", {})
    data.setdefault("bones", {})
    if transform and not data["object"]:
        data["object"] = {prop: list(getattr(owner, prop)) for prop in TRANSFORM_PROPS}
    for name in bones:
        pbone = owner.pose.bones.get(name)
        if pbone is not None and name not in data["bones"]:
            data["bones"][name] = {prop: list(getattr(pbone, prop)) for prop in TRANSFORM_PROPS}
    return data


def record_static(batch, owner, values):
    """On rollback reset unkeyed channels too: changing frames alone will not reset them."""
    batch.remember(owner, STATIC_PROP)
    owner[STATIC_PROP] = values
    batch.undo.callback(apply_static, owner)


def apply_static(owner, forget=False, batch=None):
    """Put back the values `record_static` remembered; with `forget`, also forget them."""
    stored = owner.get(STATIC_PROP)
    if not stored:
        return
    for prop, values in stored["object"].items():
        if batch is not None:
            batch.undo.callback(setattr, owner, prop, tuple(getattr(owner, prop)))
        setattr(owner, prop, values)
    for name, props in stored["bones"].items():
        pbone = owner.pose.bones.get(name) if owner.pose is not None else None
        for prop, values in (props.items() if pbone is not None else ()):
            if batch is not None:
                batch.undo.callback(setattr, pbone, prop, tuple(getattr(pbone, prop)))
            setattr(pbone, prop, values)
    if forget:
        if batch is not None:
            batch.remember(owner, STATIC_PROP)
        del owner[STATIC_PROP]


# NLA -----------------------------------------------------------------------------------------------------------

def has_bake(owner):
    return any(role in BAKED for role in bake_strips(owner))


def has_prep(owner):
    return owner is not None and PREP in bake_strips(owner)


PREP_SERIAL_PROP = "gtr_prep_serial"    # on a prep action: its serial; on a bake action: the prep it was baked from


def prep_spans(owner):
    """Enabled Prep clips and the integer scene frames they can supply, including NLA holds."""
    data = owner.animation_data if owner is not None else None
    if data is None or not data.use_nla:
        return
    solo = any(track.is_solo for track in data.nla_tracks)
    for track in data.nla_tracks:
        if track.mute or (solo and not track.is_solo):
            continue
        strips = list(track.strips)
        for index, strip in enumerate(strips):
            if strip.mute or strip.action is None or strip.action.get(TAG) != PREP:
                continue
            first = math.ceil(strip.frame_start)
            last = math.floor(strip.frame_end)
            if index == 0 and strip.extrapolation == 'HOLD':
                first = -math.inf
            if strip.extrapolation != 'NOTHING':
                last = math.ceil(strips[index + 1].frame_start) - 1 if index + 1 < len(strips) else math.inf
            yield strip, first, last


def playing_preps(owner, frames=None):
    """Prep clips in evaluation order, optionally restricted to the requested bake range."""
    for strip, first, last in prep_spans(owner):
        if frames is None or max(first, frames[0]) <= min(last, frames[1]):
            yield strip


def prep_serial(owner, playing=False, frames=None):
    """The prep serial, or 0 if absent or excluded from playback when `playing` is requested."""
    if playing:
        strip = next(playing_preps(owner, frames), None)
    else:
        found = bake_strips(owner).get(PREP)
        strip = found[1] if found else None
    return int(strip.action.get(PREP_SERIAL_PROP, 0)) if strip else 0


def _mute_tracks(owners, roles):
    """Keep one identifying strip per muted track. Muting a bake or
    prep track also puts back the static values (record_static), so that the scene plays the source animation.
    Only then: muting a track has the animation evaluated again, which overrides the static values of the
    channels something still animates (a prep layer that plays on, the mocap)."""
    saved = []
    for owner in owners:
        muted = False
        for track, found in _our_tracks(owner):
            if found.intersection(roles):
                strip = next(item for item in track.strips if is_ours(item.action) and item.action[TAG] in roles)
                saved.append((owner, track, strip, track.mute))
                track.mute = True
                muted = muted or bool(found & {ARM, GUITAR, PREP})
        if muted:
            apply_static(owner)
    return saved


def _mute_identity(owner, track, strip, was_muted):
    return owner, track.as_pointer(), strip.as_pointer(), strip.action.session_uid, strip.action[TAG], was_muted


def mute(owners, roles=ROLES):
    """Snapshot live track, strip and Action identities before yielding control to Blender."""
    return [_mute_identity(*entry) for entry in _mute_tracks(owners, roles)]


def _live_mutes(saved, replaced_role=None):
    """Reacquire the track: Blender can reuse both track and strip addresses after deletion."""
    for owner, track_id, strip_id, action_uid, role, value in saved:
        try:
            data = owner.animation_data
        except ReferenceError:
            continue
        if data is None:
            continue
        track = next((item for item in data.nla_tracks if item.as_pointer() == track_id), None)
        if track is None:
            continue
        for strip in track.strips:
            if strip.as_pointer() != strip_id or strip.action is None:
                continue
            if strip.action.session_uid == action_uid or role == replaced_role == strip.action.get(TAG):
                yield owner, track, strip, value
            break


def unmute(saved, *, replaced_role=None):
    for _, track, _, value in _live_mutes(saved, replaced_role):
        track.mute = value


@contextmanager
def muted(owners, roles=ROLES):
    """`mute` for the duration."""
    saved = mute(owners, roles)
    try:
        yield
    finally:
        unmute(saved)


SOLVE_MUTED_PROP = "gtr_solve_muted"    # on an owner: the tracks Solve Frame muted while the rig shows its solve
_solve_mutes = {}


def clear_solve_mutes():
    """Discard runtime identities when Blender replaces the underlying data."""
    _solve_mutes.clear()


def _save_mute_names(owner, changed):
    names = [{'name': track.name, 'strip': strip.name, 'action': strip.action.name_full}
             for _, track, strip, _ in changed]
    if names:
        owner[SOLVE_MUTED_PROP] = names
    elif SOLVE_MUTED_PROP in owner:
        del owner[SOLVE_MUTED_PROP]


def refresh_solve_mutes():
    """Persist any renames made during the preview without saving transient RNA addresses."""
    for uid, live in list(_solve_mutes.items()):
        owner = live[0][0]
        try:
            active = owner.session_uid == uid and SOLVE_MUTED_PROP in owner
        except ReferenceError:
            active = False
        if active:
            _save_mute_names(owner, _live_mutes(live))
        else:
            del _solve_mutes[uid]


def mute_for_solve(owner):
    """Mute the add-on's tracks on `owner` until `unmute_after_solve`: the solve the rig shows starts its IK from
    the mocap, as a bake does, and Blender's IK result depends on the pose it starts from."""
    unmute_after_solve(owner)
    changed = [entry for entry in _mute_tracks((owner,), ROLES) if not entry[-1]]
    if changed:
        _save_mute_names(owner, changed)
        _solve_mutes[owner.session_uid] = [_mute_identity(*entry) for entry in changed]


def unmute_after_solve(owner):
    """Use live identities across renames; only a reloaded preview needs the saved names."""
    live = _solve_mutes.pop(owner.session_uid, None)
    saved = owner.get(SOLVE_MUTED_PROP)
    if saved is None:
        return
    if live is not None:
        unmute(live)
        del owner[SOLVE_MUTED_PROP]
        return
    tracks = [track for track, roles in _our_tracks(owner) if roles.intersection(ROLES)]
    for entry in saved:
        name = entry if isinstance(entry, str) else entry['name']
        matches = [track for track in tracks if track.name == name]
        if not isinstance(entry, str) and 'strip' in entry:
            matches = [track for track in matches if any(
                strip.name == entry['strip'] and strip.action is not None and strip.action.name_full == entry['action']
                for strip in track.strips)]
        if len(matches) == 1:
            matches[0].mute = False
    del owner[SOLVE_MUTED_PROP]


def push_down(owner, after=None, batch=None):
    """Move the owner's active action into a new NLA track right above the track `after` (on top when None),
    keeping how it blends; returns the track, or None when there was nothing to push down."""
    data = owner.animation_data
    action = data.action if data is not None else None
    if action is None or is_ours(action):
        return None
    slot = getattr(data, "action_slot", None)
    blend, extrapolation, influence = data.action_blend_type, data.action_extrapolation, data.action_influence
    start = action.frame_range[0]
    track = batch.track(data, after) if batch is not None else data.nla_tracks.new(prev=after)
    track.name = action.name
    strip = track.strips.new(action.name, int(math.floor(start)), action)
    if start != math.floor(start):
        strip.frame_start_ui = start
    if slot is not None:
        strip.action_slot = slot
    strip.blend_type = blend
    strip.extrapolation = extrapolation
    if influence < 1.0:
        strip.influence = influence
        strip.use_animated_influence = True
    data.action = None
    if batch is not None:
        batch.remember(owner, SOURCE_PROP)
    owner[SOURCE_PROP] = [track.name, action.name]
    return track


def restore_pushed(owner, batch=None):
    """Put back the active action `push_down` moved into the NLA, if its track is still as the bake left it."""
    info = owner.get(SOURCE_PROP)
    data = owner.animation_data
    if not info or data is None:
        return None
    if batch is not None:
        batch.remember(owner, SOURCE_PROP)
    del owner[SOURCE_PROP]
    track = pushed_source(data, info[0], info[1])
    if track is None:
        return None
    strip = track.strips[0]
    action = strip.action
    slot = getattr(strip, "action_slot", None)
    blend, extrapolation = strip.blend_type, strip.extrapolation
    influence = strip.influence if strip.use_animated_influence else 1.0
    if batch is None:
        data.nla_tracks.remove(track)
    else:
        batch.animation(owner)
        batch.retire(data, track, keep_actions=True)
    data.action = action
    if slot is not None:
        data.action_slot = slot
    data.action_blend_type = blend
    data.action_extrapolation = extrapolation
    data.action_influence = influence
    return action


def _track_below(data, track):
    """The track right under `track` in the stack, or None."""
    tracks = list(data.nla_tracks)
    index = next(i for i, t in enumerate(tracks) if t == track)     # new wrappers each time: compare, not `is`
    return tracks[index - 1] if index > 0 else None


STRIP_PROPS = ("action_frame_start", "action_frame_end", "scale", "repeat", "blend_type", "extrapolation",
               "use_auto_blend", "use_reverse", "use_sync_length", "use_animated_influence",
               "influence", "mute")


def _move_to_top(data, track, batch):
    """Recreate `track` with its strips on top of the stack (the API only adds tracks above another one)."""
    top = batch.track(data)
    top.mute, top.lock = track.mute, track.lock
    for strip in track.strips:
        copy = top.strips.new(strip.name, int(math.floor(strip.frame_start)), strip.action)
        if getattr(strip, "action_slot", None) is not None:
            copy.action_slot = strip.action_slot
        for prop in STRIP_PROPS:
            setattr(copy, prop, getattr(strip, prop))
        copy.frame_start_ui = strip.frame_start
        if not strip.use_auto_blend:
            copy.blend_in, copy.blend_out = strip.blend_in, strip.blend_out
        batch.moved_strips.append((copy, strip.name))
    top.name = track.name
    batch.retire(data, track, keep_actions=True)
    return top


def replaceable_bake_tracks(owner, error_type=ValueError):
    """Bake replaces Bake tracks and may move the bottom Refine track above them."""
    return [track for track, role in checked_tracks(owner, ROLES, error_type) if role in BAKED]


def _layer_strip(track, role, action, start, slot=None):
    """New generated keys replace their channels; only hand corrections combine with the lower layers."""
    track.name = TRACK_NAMES[role]
    strip = track.strips.new(action.name, math.floor(start), action)
    if slot is not None:
        strip.action_slot = slot
    strip.blend_type = 'COMBINE' if role == REFINE else 'REPLACE'
    strip.extrapolation = 'NOTHING'
    return strip


def place_bake(owner, role, action, slot, start, refine_range, batch):
    """Put the bake `action` (role ARM or GUITAR) into the owner's NLA stack as described in the module notes.

    The old bake track is muted, the active action is pushed down, and the new bake track goes right under the
    refine track, which is created on top, with a new empty action spanning `refine_range`, if there is none.
    The write batch removes the old tracks only after both owners have passed playback verification.
    """
    data = batch.animation(owner)
    old_tracks = replaceable_bake_tracks(owner)
    found = bake_strips(owner)
    refine = found.get(REFINE)
    below, lift = None, False
    if refine is not None:
        below = _track_below(data, refine[0])
        lift = below is None        # nothing goes under the bottom track: the refine track moves up instead
    elif PREP in found:
        below = found[PREP][0]
    pushed = push_down(owner, below, batch)
    track = batch.track(data, pushed if pushed is not None else below)
    for old in old_tracks:
        batch.retire(data, old)
    strip = _layer_strip(track, role, action, start, slot)
    if lift:
        for other, roles in _our_tracks(owner):
            if REFINE in roles:
                _move_to_top(data, other, batch)
    if refine is None:
        empty = new_action(f"{owner.name}_GuitarRefine", REFINE, batch)
        empty.use_frame_range = True
        empty.frame_start, empty.frame_end = refine_range
        _layer_strip(batch.track(data), REFINE, empty, refine_range[0])
    data.use_nla = True
    batch.strips[action] = strip


def place_prep(owner, action, slot, start, batch):
    """Stage the prep above the pushed-down action, under the bake and refine tracks."""
    data = batch.animation(owner)
    layers = checked_tracks(owner, ALL_ROLES)
    ours = [track for track, role in layers if role != PREP]
    below = _track_below(data, ours[0]) if ours else None
    lift = bool(ours) and below is None     # the bake tracks are at the bottom: they move up above the prep
    pushed = push_down(owner, below, batch)
    track = batch.track(data, pushed if pushed is not None else below)
    for old, role in layers:
        if role == PREP:
            batch.retire(data, old)
    strip = _layer_strip(track, PREP, action, start, slot)
    if lift:
        for other in ours:
            _move_to_top(data, other, batch)
    data.use_nla = True
    batch.strips[action] = strip


def _remove_tracks(owner, roles, batch):
    """Stage removal and source restoration without discarding the original tracks."""
    tracks = checked_tracks(owner, roles)
    kept = dict.fromkeys(strip.action for track, role in tracks if role == REFINE
                         for strip in track.strips if fcurves(strip.action))
    for action in kept:
        batch.set(action, 'use_fake_user', True)
    for track, _ in tracks:
        batch.retire(owner.animation_data, track)
    left = any(found.difference(roles) for _, found in _our_tracks(owner))
    if not left:
        restore_pushed(owner, batch)
    apply_static(owner, forget=not left, batch=batch)
    return list(kept)


def remove_bake(owner, batch):
    """Keep Prep and return the Refine Actions retained for their keys."""
    return _remove_tracks(owner, ROLES, batch)


def remove_prep(owner, batch):
    """Remove Prep only; the bake stays."""
    _remove_tracks(owner, (PREP,), batch)
