"""World-space frame results shared by preview, bake, overlay and diagnostics, and their reports."""

import math
from dataclasses import dataclass, field

from mathutils import Vector

from ...i18n import join, msg
from .. import aim, collider as collision, magnets, modes
from ..bonemap import SIDES
from ..hand import FRET_SIDE, SIDE_NAMES
from ..mathx import rotation_angle
from . import TOLERANCE_M


@dataclass
class SideResult:
    """A wrist target and its ordered magnet hits, completed with the evaluated wrist and elbow by IK."""

    fk_wrist: Vector
    target: Vector
    hits: list[tuple[int, magnets.Hit]]
    clamped: bool
    wrist: Vector | None = None
    elbow: Vector | None = None
    collider: collision.Contact | None = None
    passthrough: Vector | None = None

    @property
    def error(self):
        return (self.wrist - self.target).length


@dataclass
class NeckContact:
    """Requested move, actual target shift and distance gained toward the neck, in scene units.

    limit identifies a reach clamp ('REACH'), chest ('COLLIDER') or barrier index holding the target back.
    An IK miss is measured separately and does not count against the target.
    """

    asked: Vector
    shift: Vector
    moved: float = 0.0
    limit: str | int | None = None


@dataclass
class FrameResult:
    """iterations counts joint arm/aim passes only. neck_gap measures the final evaluated fretting hand."""

    frame: int
    serial: int
    mode: str
    guitar: magnets.GuitarPose
    sides: dict[str, SideResult]
    iterations: int
    converged: bool
    metres_per_bu: float
    messages: list = field(default_factory=list)
    neck: aim.Aim | None = None
    wrist_turn: float = 0.0
    wrist_constrained: bool = False
    frame_mode: modes.FrameMode | None = None
    neck_contact: NeckContact | None = None
    neck_gap: float | None = None

    @property
    def swing(self):
        return rotation_angle(self.guitar.rotation, self.guitar.default_rotation)

    def hit(self, index):
        for side in self.sides.values():
            for magnet_index, hit in side.hits:
                if magnet_index == index:
                    return hit
        return None


def summary(result, items):
    """One line on how far each wrist moved and which magnets acted."""
    parts = []
    for side in SIDES:
        side_result = result.sides[side]
        moved = (side_result.target - side_result.fk_wrist).length * result.metres_per_bu * 100.0
        acting = [msg(
            '{name} {state}',
            name=items[index].name, state=msg('clamp') if hit.barrier else format(hit.weight, '.2f'))
                  for index, hit in side_result.hits if hit.weight > 0.0 and index < len(items)]
        contact = side_result.collider
        if contact is not None and contact.weight > 0.0:
            acting.insert(0, msg(
                'chest collider {distance:.1f} cm',
                distance=contact.moved.length * result.metres_per_bu * 100.0))
        if side == FRET_SIDE and result.neck_contact is not None and result.neck_contact.moved > 0.0:
            acting.append(msg(
                'neck contact {distance:.1f} cm',
                distance=result.neck_contact.moved * result.metres_per_bu * 100.0))
        text = msg('{side} wrist moved {moved:.1f} cm', side=SIDE_NAMES[side], moved=moved)
        parts.append(text + (msg(' ({causes})', causes=join(acting)) if acting else ""))
    if result.neck is not None:
        parts.append(msg('neck swung {angle:.1f}°', angle=math.degrees(result.swing)))
    if result.wrist_turn > 0.0:
        parts.append(msg(
            '{side} wrist turned {angle:.1f}°',
            side=SIDE_NAMES[FRET_SIDE], angle=math.degrees(result.wrist_turn)))
    return msg('Frame {frame}: {summary}.', frame=result.frame, summary=join(parts, '; '))


def held_back_message(settings, limit, gap, swing):
    if limit == 'REACH':
        return msg('The fretting hand is {gap:.1f} cm from the neck: the neck aim is at Max Swing ({limit:.0f}°), '
                   'and the arm cannot reach further.', gap=gap, limit=swing)
    if limit == 'COLLIDER':
        return msg('The fretting hand is {gap:.1f} cm from the neck: the neck aim is at Max Swing ({limit:.0f}°), '
                   'and the chest collider holds the wrist back.', gap=gap, limit=swing)
    return msg('The fretting hand is {gap:.1f} cm from the neck: the neck aim is at Max Swing ({limit:.0f}°), and '
               '{name} holds the wrist back.', gap=gap, limit=swing, name=settings.magnets[limit].name)


def solve_messages(settings, result):
    """Report the final targets and measured IK errors, including any neck correction."""
    messages = []
    tolerance = TOLERANCE_M / result.metres_per_bu
    for side, side_result in result.sides.items():
        name = SIDE_NAMES[side]
        if side_result.clamped:
            messages.append(('INFO', msg(
                'The {name} wrist target was out of reach: it was kept within {reach_clamp:.1%} of the arm '
                "length, or the mocap wrist's distance if that is further.",
                name=name, reach_clamp=settings.reach_clamp)))
        if side_result.error >= tolerance:
            messages.append(('WARNING', msg(
                'The {name} IK misses its target by {error:.1f} mm: check the arm bones for IK locks, limits or '
                'stretch.',
                name=name, error=side_result.error * result.metres_per_bu * 1000.0)))
    if result.neck is not None and result.neck.clamped:
        limit, cm = math.degrees(settings.aim_max_swing), result.metres_per_bu * 100.0
        contact = result.neck_contact
        if contact is None:
            messages.append(('INFO', msg(
                'The neck aim was limited to {limit:.0f}° (Max Swing): the fretting hand is far from the neck.',
                limit=limit)))
        elif contact.limit is None:
            messages.append(('INFO', msg(
                'The neck aim was limited to {limit:.0f}° (Max Swing): the fretting wrist moved {distance:.1f} cm '
                'to the neck instead.',
                limit=limit, distance=contact.moved * cm)))
        else:
            messages.append(('WARNING', held_back_message(settings, contact.limit, result.neck_gap * cm, limit)))
    if (result.neck is not None and not result.converged
            and all(arm.error < tolerance for arm in result.sides.values())):
        messages.append(('INFO', msg(
            'The neck aim had not settled after {count} iterations: raise Iterations, or lower Relax if the '
            'guitar oscillates.',
            count=result.iterations - 1)))
    return messages
