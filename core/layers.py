"""Read NLA roles from Actions. A tagged strip identifies a layer, not ownership of its neighbours."""

from ..i18n import msg

TAG = 'gtr_bake'
ARM, GUITAR, REFINE, PREP = 'ARM', 'GUITAR', 'REFINE', 'PREP'
BAKED = (ARM, GUITAR)
ROLES = BAKED + (REFINE,)       # muted to read the prepped mocap
ALL_ROLES = ROLES + (PREP,)     # muted to read the original mocap
TRACK_NAMES = {ARM: 'GuitarBake', GUITAR: 'GuitarBake', REFINE: 'GuitarRefine', PREP: 'GuitarPrep'}


def is_ours(action):
    return action is not None and action.get(TAG) in ALL_ROLES


def our_tracks(owner):
    """Tagged tracks and their roles, bottom up. Read-only queries also see mixed tracks."""
    data = owner.animation_data if owner is not None else None
    found = []
    for track in (data.nla_tracks if data is not None else ()):
        roles = {strip.action[TAG] for strip in track.strips if is_ours(strip.action)}
        if roles:
            found.append((track, roles))
    return found


def bake_strips(owner):
    """The lowest (track, strip) of each known role on the owner."""
    found = {}
    for track, _ in our_tracks(owner):
        for strip in track.strips:
            if is_ours(strip.action):
                found.setdefault(strip.action[TAG], (track, strip))
    return found


def checked_tracks(owner, roles, error_type=ValueError):
    """Validate the entire selection before handing any track to a whole-track operation.

    Multiple clips of one role are valid, even when they share an Action. A missing or unknown
    Action, or a different role on the same track, must never be swept up with that role.
    """
    selected = []
    for track, found in our_tracks(owner):
        role = next((role for role in roles if role in found), None)
        if role is None:
            continue
        if any(strip.action is None or strip.action.get(TAG) != role for strip in track.strips):
            raise error_type(msg(
                '{owner}: NLA track "{track}" mixes {layer} with other strips. Move the other strips to '
                'separate tracks first.', owner=owner.name, track=track.name, layer=TRACK_NAMES[role]))
        selected.append((track, role))
    return selected


def check_placement(owner, selected, lift_roles, error_type):
    """Adding below the bottom track requires recreating the tracks above the new layer."""
    data = owner.animation_data if owner is not None else None
    if data is None:
        return
    for track in data.nla_tracks:
        if track.is_solo:
            raise error_type(msg('{owner}: turn off solo on NLA track "{track}" before sampling.',
                                 owner=owner.name, track=track.name))
    moving = [track for track, role in selected if role in lift_roles]
    if not moving or moving[0] != data.nla_tracks[0]:
        return
    for track in moving:
        if any(strip.fcurves or strip.modifiers or strip.use_animated_time or strip.use_animated_influence
               for strip in track.strips):
            raise error_type(msg(
                '{owner}: moving NLA track "{track}" would lose strip edits. Add an empty track below the '
                'bottom layer first.', owner=owner.name, track=track.name))
    selected_tracks = [track for track, _ in selected]
    if any(track.strips and track not in selected_tracks for track in data.nla_tracks):
        raise error_type(msg(
            '{owner}: moving "{track}" would change the order of your NLA layers. Add an empty track below '
            'the bottom layer first.', owner=owner.name, track=moving[0].name))


def pushed_source(data, track_name, action_name):
    """Only take a uniquely identifiable source clip back out of the NLA, without losing strip edits."""
    tracks = list(data.nla_tracks)
    matches = [track for track in tracks if track.name == track_name and any(
        strip.action is not None and strip.action.name == action_name for strip in track.strips)]
    if len(matches) != 1 or len(matches[0].strips) != 1 or data.action is not None:
        return None
    track = matches[0]
    for higher in tracks[tracks.index(track) + 1:]:
        if not higher.mute and any(not clip.mute for clip in higher.strips):
            return None
    strip = track.strips[0]
    if (track.mute or track.is_solo or strip.mute or strip.use_reverse or strip.use_animated_time
            or strip.blend_in or strip.blend_out or strip.modifiers or strip.repeat != 1 or strip.scale != 1):
        return None
    start, end = strip.action.frame_range
    if start == end:  # Blender gives a single-key strip one frame of duration.
        end += 1
    if (strip.frame_start, strip.frame_end, strip.action_frame_start, strip.action_frame_end) != (start, end, start, end):
        return None
    # Push Down can create one constant influence point; an active Action cannot carry NLA animation.
    for curve in strip.fcurves:
        if (curve.data_path != 'influence' or curve.modifiers or len(curve.keyframe_points) != 1
                or curve.keyframe_points[0].co.x != start):
            return None
    return track
