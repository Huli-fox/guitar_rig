"""Hand roles, measured joints and writable finger chains.

The bone map supplies measurements, not necessarily animation controls. Only the MMD adapter currently
identifies writable finger bones. A magnet measures the distal tail (or an estimate); the pick instead
uses the MMD tip marker, falling back to the final joint's tail.
"""

import math
import re
from dataclasses import dataclass

from mathutils import Vector

from ..i18n import msg
from . import bonemap

SIDE_NAMES = {'L': msg("left"), 'R': msg("right")}
FRET_SIDE, PICK_SIDE = 'L', 'R'
MAGNET_FINGERS = tuple(finger.upper() for finger in bonemap.FINGERS)
FRET_FINGERS = (*MAGNET_FINGERS, 'LITTLE')
PICK_TIPS = ('THUMB', 'INDEX')
FINGERS = ('THUMB', *FRET_FINGERS)

TAIL_RATIO_RANGE = (0.25, 2.5)
TAIL_MAX_ANGLE = math.radians(60.0)


@dataclass
class Fingertip:
    """A point in a bone's rest-local space. The finger name uses the lowercase bone-map spelling."""

    side: str
    finger: str
    bone: str
    tip_local: Vector
    source: str


@dataclass
class FingerChain:
    """Measurements retain missing slots as None. Controls are present bones in proximal-first order."""

    joints: tuple
    tip: Fingertip | None
    controls: tuple = ()
    pick_tip: Fingertip | None = None

    @property
    def base(self):
        """Use the next joint for the facing check if the first is not mapped."""
        return self.joints[0] or self.joints[1]


@dataclass
class Hand:
    """Names and contact points, independent of the current frame and pose."""

    side: str
    wrist: str
    control: str
    fingers: dict[str, FingerChain]

    def magnet_tips(self):
        return [self.fingers[name].tip for name in MAGNET_FINGERS if self.fingers[name].tip is not None]

    def prep_chains(self):
        return {name: list(chain.controls) for name, chain in self.fingers.items() if len(chain.controls) >= 2}

    def pick_points(self):
        return {name: (chain.pick_tip.bone, tuple(chain.pick_tip.tip_local))
                for name, chain in self.fingers.items() if chain.pick_tip is not None}


def fingertip_local(distal, intermediate=None):
    """Return the distal tail or extend half the preceding segment if the tail is unreliable."""
    head, tail = distal.head_local, distal.tail_local
    tip, source = tail, 'TAIL'
    if intermediate is not None:
        segment = head - intermediate.head_local
        direction = tail - head
        if segment.length > 1e-9:
            ratio = direction.length / segment.length
            bent = direction.angle(segment, math.pi) > TAIL_MAX_ANGLE
            if bent or not TAIL_RATIO_RANGE[0] <= ratio <= TAIL_RATIO_RANGE[1]:
                tip, source = head + 0.5 * segment, 'ESTIMATE'
    return distal.matrix_local.inverted() @ tip, source


_SIDE_PREFIX = {'L': "左", 'R': "右"}
_SUFFIX = re.compile(r"^(.+)[._]([LR])$")
_MMD_FINGERS = {'THUMB': '親指', 'INDEX': '人指', 'MIDDLE': '中指', 'RING': '薬指', 'LITTLE': '小指'}


class MMDNames:
    """Resolve Japanese names, including mmd_tools aliases and renamed .L/_R bones."""

    def __init__(self, obj):
        aliases = bonemap.read_mmd_names(obj)
        self.index = {}
        for bone in obj.data.bones:
            match = _SUFFIX.match(bone.name)
            unsuffixed = _SIDE_PREFIX[match.group(2)] + match.group(1) if match else None
            for name in (aliases.get(bone.name), bone.name, unsuffixed):
                if name:
                    self.index.setdefault(bonemap.normalize(name), bone.name)

    def lookup(self, side, name):
        return self.index.get(bonemap.normalize(_SIDE_PREFIX[side] + name))

    def joints(self, side, finger):
        digits = '012' if finger == 'THUMB' else '123'
        return tuple(self.lookup(side, _MMD_FINGERS[finger] + digit) for digit in digits)

    def pick_tip(self, bones, side, finger, controls):
        marker = self.lookup(side, _MMD_FINGERS[finger] + '先')
        if marker is not None:
            return Fingertip(side, finger.lower(), marker, Vector(), 'MARKER')
        if len(controls) >= 2:
            distal = bones[controls[-1]]
            return Fingertip(side, finger.lower(), distal.name, Vector((0.0, distal.length, 0.0)), 'TAIL')
        return None


def resolve(bones, mapping, side, mmd=None):
    """Resolve one hand. Never replace a cleared measurement slot with an automatically found control."""
    fingers = {}
    for name in FINGERS:
        finger = name.lower()
        named = mmd.joints(side, name) if mmd is not None else (None, None, None)
        controls = tuple(joint for joint in named if joint is not None)
        if name in MAGNET_FINGERS:
            mapped = (mapping.get(f'{finger}_{part}_{side}') for part in bonemap.PHALANGES)
            joints = tuple(joint if joint and bones.get(joint) is not None else None for joint in mapped)
        else:
            joints = named
        tip = pick_tip = None
        if joints[-1] is not None:
            intermediate = bones[joints[-2]] if joints[-2] is not None else None
            local, source = fingertip_local(bones[joints[-1]], intermediate)
            tip = Fingertip(side, finger, joints[-1], local, source)
        if mmd is not None and name in PICK_TIPS:
            pick_tip = mmd.pick_tip(bones, side, name, controls)
        fingers[name] = FingerChain(joints, tip, controls, pick_tip)
    return Hand(side, mapping.get(f'hand_{side}', ''), mapping.get(f'chain_hand_{side}', ''), fingers)
