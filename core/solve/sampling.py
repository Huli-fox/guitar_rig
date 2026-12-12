"""Read the scene once per job (Setup) and the unmodified FK pose once per frame (Pose).

Arm points and rotations are world-space. The neck axis and magnet shapes stay in GTR_ROOT space until
the solver knows the current pass's guitar rotation. A preview mutes baked tracks and updates Blender;
a bake has already done so before sampling and must not evaluate a second time.
"""

from dataclasses import dataclass, field

from mathutils import Quaternion, Vector

from ...i18n import msg
from .. import calibrate, ik, keys, landmarks, magnets, modes, mount
from ..bonemap import SIDES
from ..jobs import scene_fps
from . import SolveError


@dataclass
class Setup:
    armature: object
    root: object
    cal: calibrate.Calibration
    shapes: dict[int, magnets.Shape]
    axis: tuple | None
    scale: Vector
    fps: float
    schedule: modes.Schedule
    messages: list = field(default_factory=list)


@dataclass
class Arm:
    """The IK goal moves the forearm tail (tip), which need not coincide with the hand head (wrist).
    The up axis defines the pole. hand_offset takes a world-space hand rotation to its rest-aligned
    frame. tips are world vectors from the wrist, keyed by uppercase finger identifier.
    """

    shoulder: Vector
    elbow: Vector
    tip: Vector
    wrist: Vector
    up: Vector
    upper_frame: Quaternion
    forearm: Quaternion
    hand: Quaternion
    hand_frame: Quaternion
    hand_offset: Quaternion
    tips: dict[str, Vector] = field(default_factory=dict)

    @property
    def length(self):
        return (self.elbow - self.shoulder).length + (self.wrist - self.elbow).length


@dataclass
class Pose:
    """FK arms, un-aimed guitar, chest position and frame, character orientation and quick wrist detail."""

    arms: dict[str, Arm]
    mounted: magnets.GuitarPose
    chest: tuple
    char_world: Quaternion
    passthrough: dict[str, Vector] = field(default_factory=dict)


def load_calibration(obj):
    cal = calibrate.load(obj.gtr_char.calibration)
    if cal is None:
        raise SolveError(msg("Calibrate the character first."))
    return cal


def magnet_shapes(root, items):
    """Index enabled magnets by their scene index, skipping incomplete landmarks with a warning."""
    shapes, messages = {}, []
    for index, item in enumerate(items):
        if not item.enabled:
            continue
        first, second = item.landmark_a, item.landmark_b
        if first is None or (item.kind == 'LINE' and second is None):
            messages.append(('WARNING', msg('Magnet {name} is missing a landmark and was skipped.', name=item.name)))
        elif item.kind == 'LINE':
            shapes[index] = magnets.Shape('LINE', landmarks.local_position(root, first),
                                          landmarks.local_position(root, second))
        else:
            shapes[index] = magnets.Shape('PLANE', landmarks.local_position(root, first),
                                          normal=landmarks.local_normal(root, first))
    return shapes, messages


def aim_axis(root):
    """(NECK_PIVOT, NUT) in GTR_ROOT space, or None if either landmark is missing."""
    found = landmarks.find(root)
    if 'NECK_PIVOT' not in found or 'NUT' not in found:
        return None
    return landmarks.local_position(root, found['NECK_PIVOT']), landmarks.local_position(root, found['NUT'])


def prepare(context, rig):
    """Validate the scene and collect frame-independent inputs."""
    scene = context.scene
    settings = scene.gtr
    obj, root = rig.armature, settings.guitar_root
    cal = load_calibration(obj)
    if root is None:
        raise SolveError(msg("Normalise the guitar first."))
    if settings.mount_source == 'NONE':
        raise SolveError(msg("Load a preset or capture the mount first."))
    chest = obj.gtr_char.bone_map.chest
    if not chest or obj.pose.bones.get(chest) is None:
        raise SolveError(msg("The chest bone is not mapped, or not in the armature."))
    try:
        scale = mount.root_scale(root)
    except mount.MountError as exc:
        raise SolveError(exc.args[0]) from exc
    shapes, messages = magnet_shapes(root, settings.magnets)
    schedule = modes.Schedule(settings)
    axis = aim_axis(root)
    aims = settings.aim_enabled or any(mode == 'FOLLOW' for *_range, mode in schedule.ranges)
    if aims and axis is None:
        messages.append(('WARNING', msg("The neck is not aimed: the Neck Pivot or Nut landmark is missing.")))
    return Setup(obj, root, cal, shapes, axis, scale, scene_fps(scene), schedule, messages)


def mount_from_chest(chest_pos, chest_frame, cal, settings, scale):
    matrix = mount.mount_matrix(chest_pos, chest_frame, settings.mount_t, settings.mount_q,
                                mount.spine_factor(cal, settings.autoscale_policy), scale, cal.metres_per_bu)
    location, rotation, _ = matrix.decompose()
    return magnets.GuitarPose(location, rotation, rotation.copy(), Vector(scale))


def mount_pose(obj, cal, settings, root):
    chest_pos, chest_frame = mount.chest_pose(obj, cal, obj.gtr_char.bone_map.chest)
    return mount_from_chest(chest_pos, chest_frame, cal, settings, mount.root_scale(root))


def sample_arm(obj, chain, char_frame, pole_angle, fingertips=()):
    """Sample the evaluated arm chain, including the current finger animation at calibrated tip points."""
    world = obj.matrix_world
    pose = obj.pose.bones
    root, forearm, hand = pose[chain.upper], pose[chain.forearm], pose[chain.hand]
    root_world, forearm_world, hand_world = world @ root.matrix, world @ forearm.matrix, world @ hand.matrix
    axes = root_world.to_3x3().normalized()
    root_rotation, hand_rotation = root_world.to_quaternion(), hand_world.to_quaternion()
    hand_offset = calibrate.rest_aligned_offset(hand.bone, char_frame)
    tips = {}
    for tip in fingertips:
        distal = pose.get(tip.bone)
        if distal is not None:
            tips[tip.finger.upper()] = world @ (distal.matrix @ Vector(tip.tip_local)) - hand_world.translation
    return Arm(
        shoulder=root_world.translation, elbow=forearm_world.translation, tip=world @ forearm.tail,
        wrist=hand_world.translation, up=ik.up_axis(axes.col[0], axes.col[2], pole_angle),
        upper_frame=calibrate.rest_aligned(root_rotation, calibrate.rest_aligned_offset(root.bone, char_frame)),
        forearm=forearm_world.to_quaternion(), hand=hand_rotation,
        hand_frame=calibrate.rest_aligned(hand_rotation, hand_offset), hand_offset=hand_offset, tips=tips,
    )


def _arms(rig, cal):
    return {side: sample_arm(rig.armature, rig.chains[side], cal.char_frame, rig.ik[side].pole_angle,
                             [tip for tip in cal.fingertips if tip.side == side])
            for side in SIDES}


def sample_arms(context, rig, cal):
    """Switch off the rig and evaluate the FK arms."""
    rig.set_active(False)
    context.view_layer.update()
    return _arms(rig, cal)


def sample_pose(context, rig, setup, update=True):
    """With update=False the caller has already evaluated the desired layers and frame."""
    obj, cal = setup.armature, setup.cal
    if update:
        with keys.muted((obj,)):
            arms = sample_arms(context, rig, cal)
            chest = mount.chest_pose(obj, cal, obj.gtr_char.bone_map.chest)
    else:
        arms = _arms(rig, cal)
        chest = mount.chest_pose(obj, cal, obj.gtr_char.bone_map.chest)
    mounted = mount_from_chest(*chest, cal, context.scene.gtr, setup.scale)
    return Pose(arms, mounted, chest, calibrate.char_frame_world(cal.char_frame, obj.matrix_world))
