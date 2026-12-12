"""Per-pass filter hooks and the history carried from one baked frame to the next.

Lengths are filtered in SAO's arm space. Each pass reads the previously committed frame, not the last
iteration. A preview has no previous frame. A bake commits only the final pass and resets at mode changes.
"""

import math
from dataclasses import dataclass, field

from mathutils import Quaternion, Vector

from .. import filters
from ..bonemap import SIDES

CLAMPED_OFFSET_SAO = 1.0 / 9999.0


class Hooks:
    """Use a common filter bank for one pass, bypassing disabled filters."""

    def __init__(self, settings, bank, unit, origin):
        self.settings, self.bank, self.unit, self.origin = settings, bank, unit, origin
        self.on = bank is not None and settings.use_filters

    def tip(self, side, index):
        if not (self.on and self.settings.use_filter_fingertips):
            return None
        bank, unit, key, params = self.bank, self.unit, ('TIP', side, index), tuple(self.settings.filter_fingertip)
        return lambda shift: bank.apply(key, 'SCALAR', params, shift / unit) * unit

    def pull(self, side, index, kind):
        """Filter the pull vector or the angle subtended by the offset at the guitar origin.

        The rotation filter sees the hand's own offset outside the magnet and a tiny offset when
        clamped, so the height above the fretboard edge settles smoothly instead of snapping.
        """
        if not self.on or kind not in {'ONE_EURO', 'ROTATION_BASED'}:
            return None
        bank, unit, key = self.bank, self.unit, ('PULL', side, index)
        zero = Vector((0.0, 0.0, 0.0))
        if kind == 'ONE_EURO':
            params = tuple(self.settings.filter_pull)

            def vector(point, target, weight):
                moved = bank.apply(key, 'VECTOR', params, (target - point) * (weight / unit) if weight > 0.0 else zero)
                return moved * unit if weight > 0.0 else zero.copy()
            return vector

        params, origin = tuple(self.settings.filter_rotation), self.origin

        def rotation(point, target, weight):
            radius = max((point - origin).length, 1e-9)
            if weight >= 1.0:
                base, offset = target, target - point
                offset = offset.normalized() * (CLAMPED_OFFSET_SAO * unit) if offset.length > 1e-12 else zero
            elif weight > 0.0:
                base, offset = point, (target - point) * weight
            else:
                base, offset = target, point - target
            length = offset.length
            angle = bank.apply(key, 'SCALAR', params, math.asin(min(length / radius, 1.0)))
            if length <= 1e-12:
                return base - point
            return base + offset * (math.sin(angle) * radius / length) - point
        return rotation

    def wrist(self, side, hand, chest_frame):
        """Filter relative to the chest so the body's turns are not delayed."""
        if not (self.on and self.settings.use_filter_wrist):
            return hand
        chest_frame = Quaternion(chest_frame)
        relative = self.bank.apply(('WRIST', side), 'QUATERNION', tuple(self.settings.filter_wrist),
                                   chest_frame.inverted() @ hand)
        return (chest_frame @ relative).normalized()

    def target(self, side, fk_wrist, point):
        """Filter the correction only, never the underlying mocap."""
        if not (self.on and self.settings.use_filter_targets):
            return point
        moved = self.bank.apply(('TARGET', side), 'VECTOR', tuple(self.settings.filter_target),
                                (point - fk_wrist) / self.unit)
        return fk_wrist + moved * self.unit

    def guitar(self, rotation, default_rotation):
        if not (self.on and self.settings.use_filter_guitar):
            return rotation
        swing = self.bank.apply(('GUITAR',), 'QUATERNION', tuple(self.settings.filter_guitar),
                                rotation @ default_rotation.inverted())
        return (swing @ default_rotation).normalized()


@dataclass
class SolveState:
    """Filter history and the magnets that held each hand for hysteresis."""

    bank: filters.FilterBank
    holding: dict = field(default_factory=lambda: {side: frozenset() for side in SIDES})

    @classmethod
    def new(cls, fps):
        return cls(filters.FilterBank(fps))

    def commit(self, result):
        self.bank.commit()
        self.holding = {side: frozenset(index for index, hit in side_result.hits if hit.holds)
                        for side, side_result in result.sides.items()}
