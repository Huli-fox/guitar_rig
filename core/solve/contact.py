"""Hard contacts shared by pass-through, Max Swing compensation and Re-clamp.

At Max Swing the magnets may still hold the hand on the un-aimed guitar. Once the coupled solve settles,
move the wrist across the neck by the extra gap due to the swing limit, weighted by fretboard contact.
Use the shown guitar and the final shifted neck axis. Never re-aim or re-filter this correction: doing so
would make the next aim fall within the limit and undo the move.
"""

from .. import aim, collider, ik, magnets
from ..hand import FRET_SIDE
from .results import NeckContact

CONTACT_TOLERANCE_M = 1e-3
CLEAR_TOLERANCE_M = 1e-6
CONTACT_ROUNDS = 16
CONTACT_BISECTIONS = 30
FRETBOARD_ID = 'FRETBOARD_PLANE'


def barrier_holds(settings, wrist, entry):
    if settings.barriers_ignore_distance:
        return True
    return -(wrist + entry.offset - entry.feature.a).dot(entry.feature.normal) < entry.params.reach


def keep_out(settings, body, wrist, tips, entries, start=None, acted=None):
    """Return the pushed wrist and distance moved, optionally recording each push in acted.

    With start, take back only penetration introduced by this move. A barrier holding the hand at
    start still holds it past its normal reach, so a large correction cannot jump through it.
    """
    first = wrist
    if body is not None:
        pushed, contact = collider.push(body, wrist, [wrist + tip for tip in tips])
        needs = contact.moved.length
        if start is not None and needs > 0.0:
            inside = collider.push(body, start, [start + tip for tip in tips])[1].moved.length
            pushed = wrist + contact.moved * (max(needs - inside, 0.0) / needs)
        if acted is not None and (pushed - wrist).length > 0.0:
            acted.append(('COLLIDER', (pushed - wrist).length))
        wrist = pushed
    for entry in entries:
        if not magnets.is_barrier(entry):
            continue
        if not barrier_holds(settings, wrist, entry) and (start is None or not barrier_holds(settings, start, entry)):
            continue
        allowed = 0.0 if start is None else max(magnets.barrier_depth(start, entry), 0.0)
        wrist, push = magnets.clamp_out(wrist, entry, allowed)
        if acted is not None and push > 0.0:
            acted.append((entry.index, push))
    return wrist, (wrist - first).length


def contact_target(settings, solid, before, move, reach, tolerance):
    """Return the allowed target, whether reach clamped it and the distances lost to each constraint.

    Alternate between barriers/collider and reach. If they do not converge, bisect the segment from
    before to the last target to find its furthest feasible point. Check depths individually: equal
    and opposite pushes can cancel while still leaving the target inside the collider.
    """
    body, tips, entries = solid
    acted, clamped = {}, False
    shoulder, limit = reach[0], max(reach[1], reach[2])
    barriers = [entry for entry in entries if magnets.is_barrier(entry)]
    held = {entry.index for entry in barriers if barrier_holds(settings, before, entry)}
    allowed = {entry.index: max(magnets.barrier_depth(before, entry), 0.0) for entry in barriers}

    def need(point):
        return collider.push(body, point, [point + tip for tip in tips])[1].moved.length

    inside = need(before) if body is not None else 0.0

    def into(point):
        depths = {'REACH': (point - shoulder).length - limit}
        if body is not None:
            depths['COLLIDER'] = need(point) - inside
        for entry in barriers:
            if entry.index in held or barrier_holds(settings, point, entry):
                depths[entry.index] = magnets.barrier_depth(point, entry) - allowed[entry.index]
        return {what: depth for what, depth in depths.items() if depth > tolerance}

    point = before + move
    for _ in range(CONTACT_ROUNDS):
        pushes = []
        point, _ = keep_out(settings, body, point, tips, entries, before, pushes)
        for what, distance in pushes:
            acted[what] = acted.get(what, 0.0) + distance
        target, pulled = ik.reach_clamp(point, *reach)
        if pulled:
            clamped = True
            acted['REACH'] = acted.get('REACH', 0.0) + (target - point).length
        point = target
        if not into(point):
            break
    else:
        span, near, far, blocked = point - before, 0.0, 1.0, into(point)
        for _ in range(CONTACT_BISECTIONS):
            middle = 0.5 * (near + far)
            found = into(before + span * middle)
            if found:
                far, blocked = middle, found
            else:
                near = middle
        point, acted = before + span * near, blocked
    if (point - before).length <= tolerance:
        point = before.copy()
    return point, clamped, acted


def fretboard_weight(settings, hits):
    """Zero for a missing, disabled or out-of-reach fretboard magnet."""
    return max((hit.weight for index, hit in hits if settings.magnets[index].preset_id == FRETBOARD_ID), default=0.0)


def apply_neck_move(settings, result, axis, arm, solid):
    """Record the initial gap and correct the target only. The caller re-solves IK and measures the final gap."""
    guitar, point = result.guitar, result.neck.target
    result.neck_gap = aim.axis_foot(guitar, guitar.rotation, *axis, point)[1]
    if not result.neck.clamped:
        return
    fret = result.sides[FRET_SIDE]
    move = aim.limit_move(guitar, guitar.rotation, *axis, point, settings.aim_max_swing,
                          result.frame_mode.aim_weight) * fretboard_weight(settings, fret.hits)
    if move.length <= 0.0:
        return
    before = fret.target
    reach = (arm.shoulder, settings.reach_clamp * arm.length, (arm.wrist - arm.shoulder).length)
    target, clamped, acted = contact_target(settings, solid, before, move, reach,
                                             CLEAR_TOLERANCE_M / result.metres_per_bu)
    fret.target, fret.clamped = target, fret.clamped or clamped
    reached = aim.axis_foot(guitar, guitar.rotation, *axis, point + (target - before))[1]
    held = bool(acted) and reached - (result.neck_gap - move.length) > CONTACT_TOLERANCE_M / result.metres_per_bu
    result.neck_contact = NeckContact(move, target - before, max(result.neck_gap - reached, 0.0),
                                     max(acted, key=acted.get) if held else None)
