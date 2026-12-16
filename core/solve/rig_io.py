"""Blender IK boundary: place helper objects, evaluate once per pass, then read back arm transforms."""

from mathutils import Euler, Matrix

from ...i18n import msg
from .. import aim, ik
from ..bonemap import SIDES
from ..hand import FRET_SIDE, PICK_SIDE, SIDE_NAMES
from .sampling import load_calibration, sample_arms

CHECK_TOLERANCE_M = 1e-3


def root_bias(settings, side, arm):
    """SAO's upper-arm root rotation biases the elbow pole, not the wrist target."""
    if side != PICK_SIDE or not settings.use_right_root_bias:
        return None
    turn = Euler(settings.right_root_bias, 'XYZ').to_quaternion()
    return arm.upper_frame @ turn @ arm.upper_frame.inverted()


def aim_target(obj, chain, arm, settings, cal):
    """The aim point on the solved fretting hand in world space."""
    hand = obj.matrix_world @ obj.pose.bones[chain.hand].matrix
    frame = hand.to_quaternion() @ arm.hand_offset
    scale = aim.offset_scale(settings.autoscale_policy, cal.ratio_palm) / cal.metres_per_bu
    return aim.target_point(hand.translation, frame, settings.aim_hand_offset, scale, cal.axis_rot[FRET_SIDE])


def place_goal(rig, side, arm, goal, cal, bias=None):
    """Set the IK goal, pole alignment and seed bend needed by a straight FK arm."""
    rig.helper("IKT", side).matrix_world = Matrix.Translation(goal)
    pole = ik.pole_position(arm.shoulder, arm.elbow, arm.tip, arm.up, goal,
                            ik.pole_distance(arm.length, cal.metres_per_bu), bias)
    rig.helper("POLE", side).matrix_world = Matrix.Translation(pole)
    bend = ik.seed_bend(arm.shoulder, arm.elbow, arm.tip, arm.up, arm.forearm, goal)
    rig.helper("BEND", side).matrix_world = Matrix.LocRotScale(arm.elbow, bend, None)


def place_wrist(rig, side, arm, target, hand, turn, cal, bias=None):
    """Rotate the offset between forearm tail and wrist with the forearm turn from the last pass."""
    rig.helper("WRIST_ROT", side).matrix_world = Matrix.LocRotScale(target, hand, None)
    place_goal(rig, side, arm, target - turn @ (arm.wrist - arm.tip), cal, bias)


def read_arm(rig, side, arm, side_result):
    """Fill the evaluated positions and return the forearm turn relative to FK for the next pass."""
    obj, chain = rig.armature, rig.chains[side]
    forearm = obj.matrix_world @ obj.pose.bones[chain.forearm].matrix
    side_result.elbow = forearm.translation
    side_result.wrist = obj.matrix_world @ obj.pose.bones[chain.hand].head
    return forearm.to_quaternion() @ arm.forearm.inverted()


def drive_arms(context, rig, cal, arms, targets, turns, sides=SIDES):
    """Set all selected targets before evaluating. A neck correction only selects the fretting arm."""
    for side in sides:
        arm = arms[side]
        place_wrist(rig, side, arm, targets.sides[side].target, targets.hands[side], turns[side], cal,
                    root_bias(context.scene.gtr, side, arm))
    context.view_layer.update()
    for side in sides:
        turns[side] = read_arm(rig, side, arms[side], targets.sides[side])


def check_rig(context, rig):
    """Elbow and wrist errors in metres with the goals on the FK pose. Leaves the rig off."""
    obj = rig.armature
    cal = load_calibration(obj)
    arms = sample_arms(context, rig, cal)
    for side, arm in arms.items():
        place_goal(rig, side, arm, arm.tip, cal)
        rig.helper("WRIST_ROT", side).matrix_world = Matrix.LocRotScale(arm.wrist, arm.hand, None)
    rig.set_active(True)
    try:
        context.view_layer.update()
        errors = {}
        for side, arm in arms.items():
            chain = rig.chains[side]
            elbow = obj.matrix_world @ obj.pose.bones[chain.forearm].head
            hand = obj.matrix_world @ obj.pose.bones[chain.hand].head
            errors[side] = ((elbow - arm.elbow).length * cal.metres_per_bu,
                            (hand - arm.wrist).length * cal.metres_per_bu)
    finally:
        rig.set_active(False)
        context.view_layer.update()
    return errors


def check_messages(errors):
    messages = []
    for side, (elbow, hand) in errors.items():
        if max(elbow, hand) > CHECK_TOLERANCE_M:
            messages.append(('WARNING', msg(
                'The {side} IK does not reproduce the current pose: the elbow is {elbow:.1f} mm and the wrist '
                '{wrist:.1f} mm off. Check the arm bones for IK locks, limits or stretch.',
                side=SIDE_NAMES[side], elbow=elbow * 1000.0, wrist=hand * 1000.0)))
    return messages
