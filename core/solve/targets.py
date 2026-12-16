"""Build both wrist targets from a fixed FK sample and one candidate guitar pose, without evaluating IK."""

from dataclasses import dataclass, field

from mathutils import Quaternion, Vector

from .. import aim, collider, ik, magnets, wrist
from ..hand import FRET_SIDE
from .contact import keep_out
from .results import SideResult

SAO_UNITS_PER_M = 11.0


@dataclass
class WristTargets:
    """One pass's wrist positions, world rotations and geometry retained for hard contact correction."""

    sides: dict[str, SideResult] = field(default_factory=dict)
    hands: dict[str, Quaternion] = field(default_factory=dict)
    solids: dict = field(default_factory=dict)
    constrained: bool = False


def reach_scale(settings, cal):
    """Scene units per metre of magnet distance (reach and peak) on this character."""
    return magnets.distance_scale(settings.autoscale_policy, cal.ratio_arm) / cal.metres_per_bu


def sao_unit(settings, cal):
    return reach_scale(settings, cal) / SAO_UNITS_PER_M


def magnet_entries(settings, cal, side, arm, guitar, shapes, hand=None, hooks=None, frame_mode=None):
    """Convert settings and local shapes to world entries in list order, with optional per-pass filters.

    Hand offsets and tips turn with the solved hand. A hand without mapped fingers uses the hand point
    and palm margin only. A mode override temporarily replaces selected magnet settings.
    """
    distance = reach_scale(settings, cal)
    offset_scale = magnets.offset_scale(settings.autoscale_policy, cal.ratio_arm, cal.ratio_palm) / cal.metres_per_bu
    hand = arm.hand if hand is None else hand
    hand_frame = hand @ arm.hand_offset
    turn = hand @ arm.hand.inverted()
    value = getattr if frame_mode is None else frame_mode.magnet
    entries = []
    for index, item in enumerate(settings.magnets):
        shape = shapes.get(index)
        if shape is None or item.hand != side:
            continue
        params = magnets.Params(item.effective_distance_m * distance, item.peak * distance, value(item, "power"),
                                item.crossable, item.hysteresis)
        offset = Vector()
        if item.hand_offset_mode != 'NONE':
            local = settings.aim_hand_offset if item.hand_offset_mode == 'PARENT_BONE' else item.hand_offset
            offset = magnets.hand_offset(local, hand_frame, offset_scale,
                                         cal.axis_rot[side] if item.apply_axis_rot else None)
        fingertips = None
        if item.kind == 'PLANE' and item.fingertip_mode == 'V2':
            vectors = [turn @ arm.tips[finger] for finger in sorted(item.fingers) if finger in arm.tips]
            margin = settings.palm_margin_m * distance
            if vectors:
                margin += item.fingertip_offset_m * guitar.scale[0]
            else:
                vectors = [offset]
            fingertips = magnets.Fingertips(vectors, margin, item.push_only)
        tip_filter = pull_filter = None
        if hooks is not None:
            tip_filter = hooks.tip(side, index) if fingertips is not None else None
            pull_filter = hooks.pull(side, index, value(item, "filter"))
        entries.append(magnets.Entry(index, shape.world(guitar, item.use_default_rotation), params, offset,
                                     fingertips, tip_filter, pull_filter))
    return entries


def aim_axis_shift(settings, shapes, hits, scale):
    """Shift the neck axis with the last fretting fingertip magnet, in GTR_ROOT space, as in SAO."""
    shift = Vector()
    for index, hit in hits:
        item = settings.magnets[index]
        if item.kind == 'PLANE' and item.fingertip_mode == 'V2' and hit.tip is not None:
            shift = aim.aim_shift(shapes[index].normal, -hit.shift * hit.weight, scale)
    return shift


def _solids(settings, setup, side, arm, guitar, body, frame_mode, hand=None, hooks=None):
    """Collision geometry for the solved hand, or the unchanged baked hand during Re-clamp."""
    if body is not None and side not in settings.collider_hands:
        body = None
    tips = []
    if body is not None and settings.collider_fingertips:
        tips = list(arm.tips.values())
        if hand is not None:
            turn = hand @ arm.hand.inverted()
            tips = [turn @ tip for tip in tips]
    entries = magnet_entries(settings, setup.cal, side, arm, guitar, setup.shapes, hand, hooks, frame_mode)
    return body, tips, entries


def _wrist_target(settings, arm, solid, detail, holding, hooks, side):
    """Constrain the slow wrist, add the quick stroke back, then filter the correction and limit reach."""
    body, tips, entries = solid
    start = arm.wrist if detail is None else arm.wrist - detail
    contact = None
    if body is not None:
        start, contact = collider.push(body, start, [start + tip for tip in tips])
    point, hits = magnets.apply(start, entries, barriers_ignore_distance=settings.barriers_ignore_distance,
                                holding=holding)
    if detail is not None:
        point, _ = keep_out(settings, body, point + detail, tips, entries)
    point = hooks.target(side, arm.wrist, point)
    target, clamped = ik.reach_clamp(point, arm.shoulder, settings.reach_clamp * arm.length,
                                     (arm.wrist - arm.shoulder).length)
    return SideResult(arm.wrist.copy(), target, hits, clamped, collider=contact,
                      passthrough=None if detail is None else detail.copy())


def wrist_targets(settings, setup, pose, guitar, frame_mode, body, hooks, holding):
    targets = WristTargets()
    for side, arm in pose.arms.items():
        hand = arm.hand
        if side == FRET_SIDE and settings.wrist_blend > 0.0:
            frame, targets.constrained = wrist.blend(
                arm.hand_frame, guitar.rotation, settings.wrist_offset, settings.wrist_blend, pose.char_world,
                side, wrist.DIRECTIONS[settings.wrist_direction], setup.cal.axis_rot[side])
            hand = hooks.wrist(side, (frame @ arm.hand_offset.inverted()).normalized(), pose.chest[1])
        solid = _solids(settings, setup, side, arm, guitar, body, frame_mode, hand, hooks)
        targets.hands[side] = hand
        targets.solids[side] = solid
        targets.sides[side] = _wrist_target(settings, arm, solid, pose.passthrough.get(side),
                                             holding.get(side, frozenset()), hooks, side)
    return targets


def clamp_targets(settings, setup, pose, guitar, frame_mode=None):
    """Return each baked wrist pushed out of the chest and barriers, and how far it moved."""
    body = collider.capsule(settings, setup.cal, *pose.chest)
    out = {}
    for side, arm in pose.arms.items():
        capsule, tips, entries = _solids(settings, setup, side, arm, guitar, body, frame_mode)
        out[side] = keep_out(settings, capsule, arm.wrist, tips, entries)
    return out
