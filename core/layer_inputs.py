"""Persistent inputs of generated layers. Reading status never changes the evaluated frame or the NLA."""

import json
import math
import uuid

from ..i18n import msg
from . import bonemap, calibrate, keys, landmarks, modes, mount
from .jobs import frame_range, scene_fps

INPUTS_PROP = 'gtr_layer_inputs'
VERSION = 1
SOLVE_FIELDS = (
    'iterations', 'relax', 'aim_enabled', 'aim_weight', 'aim_max_swing', 'aim_hand_offset',
    'wrist_blend', 'wrist_offset', 'wrist_direction', 'autoscale_policy', 'reach_clamp',
    'barriers_ignore_distance', 'palm_margin_m', 'passthrough_hands', 'passthrough_cutoff', 'passthrough_gain',
)
COLLIDER_FIELDS = ('collider_hands', 'collider_fingertips', 'collider_radius_m', 'collider_top_m',
                   'collider_bottom_m', 'collider_depth_m')
FILTER_FIELDS = ('use_filter_fingertips', 'filter_fingertip', 'use_filter_wrist', 'filter_wrist', 'filter_pull',
                 'filter_rotation', 'use_filter_targets', 'filter_target', 'use_filter_guitar', 'filter_guitar')
MAGNET_FIELDS = (
    'preset_id', 'hand', 'kind', 'crossable', 'effective_distance_m', 'peak', 'power', 'use_default_rotation',
    'hand_offset_mode', 'hand_offset', 'apply_axis_rot', 'fingertip_mode', 'fingers', 'fingertip_offset_m',
    'push_only', 'filter', 'hysteresis',
)


def _value(value):
    if isinstance(value, (int, float, str)):
        return value
    return sorted(value) if isinstance(value, set) else list(value)


def _values(group, names):
    return [_value(getattr(group, name)) for name in names]


def prep_context(settings):
    mapping = settings.armature.gtr_char.bone_map
    arms = [getattr(mapping, f'{part}_{side}') for side in bonemap.SIDES for part in ('upper_arm', 'forearm', 'hand')]
    return json.dumps([VERSION, scene_fps(settings.id_data), settings.bake_interpolation, mapping.chest, arms])


def _character(settings):
    obj = settings.armature
    cal = obj.gtr_char.calibration
    mapping = bonemap.mapping_from(obj.gtr_char.bone_map)
    current = calibrate.fingerprint(obj, mapping, cal.flip_facing, cal.axis_rot_ref_angle,
                                    settings.id_data.unit_settings.scale_length)
    return [current, cal.fingerprint, cal.is_valid, list(cal.char_frame), cal.metres_per_bu,
            cal.arm_len, cal.palm_len, cal.spine_len, list(cal.axis_rot_L), list(cal.axis_rot_R),
            [(tip.side, tip.finger, tip.bone, list(tip.tip_local)) for tip in cal.fingertips]]


def _prep_strips(strips):
    return [(strip.action.get(keys.PREP_SERIAL_PROP, 0), strip.frame_start, strip.frame_end,
             strip.action_frame_start, strip.action_frame_end, strip.scale, strip.repeat, strip.use_reverse,
             strip.blend_type, strip.extrapolation, strip.blend_in, strip.blend_out,
             strip.use_animated_influence, strip.use_animated_time)
            for strip in strips]


def prep_coverage(settings):
    """Report missing bake frames from the union of enabled strips without visiting individual frames."""
    start, end = frame_range(settings.id_data)
    spans = sorted((max(first, start), min(last, end)) for _, first, last in keys.prep_spans(settings.armature))
    if not spans or end < start:
        return []
    covered = []
    for first, last in spans:
        if first > last:
            continue
        if covered and first <= covered[-1][1] + 1:
            covered[-1] = (covered[-1][0], max(last, covered[-1][1]))
        else:
            covered.append((first, last))
    if not covered:
        return [('WARNING', msg('GuitarPrep does not cover the bake range {start}-{end}. Check the NLA strips '
                                'or Apply Prep again.', start=start, end=end))]
    if covered == [(start, end)]:
        return []
    missing = []
    cursor = start
    for first, last in covered:
        if first > cursor:
            missing.append((cursor, first - 1))
        cursor = last + 1
    if cursor <= end:
        missing.append((cursor, end))

    def ranges(parts):
        return ', '.join(str(first) if first == last else f'{first}-{last}' for first, last in parts)

    return [('WARNING', msg('The prep covers frames {covered} only. Missing frames: {missing}. Check the NLA '
                            'strips or Apply Prep again.', covered=ranges(covered), missing=ranges(missing)))]


def _landmark(root, obj, plane=False):
    """Avoid cancelling two large world translations when the guitar moves across the scene."""
    if obj is None:
        return None
    parent, matrix = obj, None
    while parent != root:
        if parent.parent is None or parent.parent_type != 'OBJECT' or parent.constraints:
            matrix = landmarks.relative_matrix(root, obj)
            break
        local = parent.matrix_parent_inverse @ parent.matrix_basis
        matrix = local if matrix is None else local @ matrix
        parent = parent.parent
    if matrix is None:
        matrix = landmarks.relative_matrix(root, obj)
    point = list(matrix.translation)
    if plane:
        point.extend(matrix.to_3x3().col[2].normalized())
    return point


def _geometry(root, scale, magnets):
    found = landmarks.find(root)
    axis = [_landmark(root, found.get(role)) for role in ('NECK_PIVOT', 'NUT')]
    features = [(_landmark(root, item.landmark_a, item.kind == 'PLANE'),
                 _landmark(root, item.landmark_b) if item.kind == 'LINE' else None) for item in magnets]
    return [list(scale), axis, features]


def bake_snapshot(settings, setup=None):
    """Capture static solve inputs by value at job start, or compare them with the live scene."""
    scene, root = settings.id_data, settings.guitar_root
    scale = setup.scale if setup is not None else mount.root_scale(root)
    schedule = setup.schedule if setup is not None else modes.Schedule(settings)
    magnets = [item for item in settings.magnets if item.enabled]
    prep = list(keys.playing_preps(settings.armature, frame_range(scene)))
    return {
        'version': VERSION,
        'prep': _prep_strips(prep),
        'slots': {'prep': [strip.action_slot_handle for strip in prep]} if keys.slotted() else {},
        'character': _character(settings),
        'timing': [frame_range(scene), scene_fps(scene), settings.guitar_space, settings.bake_interpolation],
        'mount': [settings.mount_source != 'NONE', list(settings.mount_t), list(settings.mount_q)],
        'solve': [_values(settings, SOLVE_FIELDS),
                  list(settings.right_root_bias) if settings.use_right_root_bias else None,
                  _values(settings, COLLIDER_FIELDS) if settings.collider_enabled else None,
                  _values(settings, FILTER_FIELDS) if settings.use_filters else None],
        'modes': [schedule.scene_mode, [entry[1:] for entry in schedule.ranges]],
        'magnets': [_values(item, MAGNET_FIELDS) for item in magnets],
        'geometry': _geometry(root, scale, magnets),
    }


def record_bake(arm_channels, guitar_channels, snapshot):
    slots = dict(snapshot['slots'])
    if keys.slotted():
        slots['bake'] = [arm_channels.slot.handle, guitar_channels.slot.handle]
    record = json.dumps(dict(snapshot, pair=uuid.uuid4().hex, slots=slots), separators=(',', ':'))
    for channels in (arm_channels, guitar_channels):
        channels.action[INPUTS_PROP] = record


def _same(before, now, tolerance):
    """Compare float32 RNA values with round-off; timeline settings and enum flags stay exact."""
    if isinstance(now, (tuple, list)):
        return (isinstance(before, list) and len(before) == len(now)
                and all(_same(old, new, tolerance) for old, new in zip(before, now)))
    if isinstance(now, float):
        return isinstance(before, float) and math.isclose(before, now, rel_tol=tolerance, abs_tol=tolerance)
    return before == now


def prep_warning(settings, arm_action):
    if arm_action is None:
        return []
    obj = settings.armature
    used = arm_action.get(keys.PREP_SERIAL_PROP, 0)
    playing = next(keys.playing_preps(obj, frame_range(settings.id_data)), None)
    if playing is not None:
        if used == playing.action.get(keys.PREP_SERIAL_PROP, 0):
            return []
        return [('WARNING', msg('The bake was made before this prep: bake again.'))]
    if next(keys.playing_preps(obj), None) is not None or used == keys.prep_serial(obj):
        return []
    if keys.has_prep(obj):
        if not used:
            return [('WARNING', msg('The bake used the original mocap. Enable GuitarPrep and bake again to use it.'))]
        return [('WARNING', msg('The bake was made before this prep: bake again.'))]
    return [('WARNING', msg('The bake was made from a prep that has been removed: bake again.'))]


def bake_status(settings, arm_strip, guitar_strip):
    if arm_strip is None and guitar_strip is None:
        return []
    if arm_strip is None or guitar_strip is None:
        return [('WARNING', msg('The arm or guitar bake is missing: bake again.'))]
    strips = (arm_strip, guitar_strip)
    arm, guitar = (strip.action.get(INPUTS_PROP) for strip in strips)
    if arm != guitar:
        return [('WARNING', msg('The arm and guitar keys come from different bakes: bake again.'))]
    try:
        recorded = json.loads(arm) if isinstance(arm, str) else None
    except ValueError:
        recorded = None
    if not isinstance(recorded, dict) or recorded.get('version') != VERSION or not recorded.get('pair'):
        return prep_coverage(settings) + prep_warning(settings, arm_strip.action) + [
            ('INFO', msg('This bake has no compatible input record. Bake again to track changes.'))]
    slots = recorded.get('slots')
    if not isinstance(slots, dict):
        slots = {}
    if keys.slotted() and (any(not keys.bound_curves(strip.action, strip.action_slot) for strip in strips)
                           or ('bake' in slots and slots['bake'] != [strip.action_slot_handle for strip in strips])):
        return [('WARNING', msg('The bake Action slot is missing or changed. Restore the slot or bake again.'))]
    try:
        current = bake_snapshot(settings)
    except (ValueError, ZeroDivisionError):
        return [('WARNING', msg('Check the guitar scale and landmarks, then bake again.'))]
    reasons = {
        'prep': msg('The active GuitarPrep layer changed: bake again.'),
        'character': msg('The bone map or calibration changed: check calibration and bake again.'),
        'timing': msg('The frame range, frame rate or key settings changed: bake again.'),
        'mount': msg('The mount changed: bake again.'),
        'solve': msg('The solve settings changed: bake again.'),
        'modes': msg('The mode or its frame ranges changed: bake again.'),
        'magnets': msg('The magnets changed: bake again.'),
        'geometry': msg('The guitar scale or landmarks changed: bake again.'),
    }
    prep_slot_changed = 'prep' in slots and slots['prep'] != current['slots'].get('prep')
    return prep_coverage(settings) + [('WARNING', text) for key, text in reasons.items()
                                      if (key == 'prep' and prep_slot_changed)
                                      or not _same(recorded.get(key), current[key], 1e-5 if key == 'geometry' else 1e-6)]
