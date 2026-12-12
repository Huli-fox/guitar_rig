"""Coordinate a frame solve and the lifetime of a Solve Frame preview.

The stages in core.solve share one FK sample. Each pass starts from it, not the previous IK result.
Only the guitar rotation and the forearm turns needed by offset wrists feed the next pass. There is
one pass after the last allowed aim so that the hands match the guitar shown. A final neck correction
changes only the fretting arm and never feeds back into the aim or filter history.

The imported stage functions and result types remain available here for existing callers. Neither the
stages nor the Blender rig implementation need to import this coordinator.
"""

from mathutils import Quaternion

from . import aim, collider, keys, magnets
from .bonemap import SIDES
from .hand import FRET_SIDE, SIDE_NAMES
from .jobs import frame_range, scene_fps
from .mathx import rotation_angle
from .solve import SolveError, TOLERANCE_ANGLE, TOLERANCE_M
from .solve.contact import apply_neck_move, barrier_holds, contact_target, fretboard_weight, keep_out
from .solve.passthrough import (passthrough_details, passthrough_sides, passthrough_window, read_wrists,
                                sample_passthrough)
from .solve.results import FrameResult, NeckContact, SideResult, held_back_message, solve_messages, summary
from .solve.rig_io import aim_target, check_messages, check_rig, drive_arms, place_goal, place_wrist, read_arm, root_bias
from .solve.sampling import (Arm, Pose, Setup, aim_axis, magnet_shapes, mount_from_chest, mount_pose, prepare,
                             sample_arm, sample_arms, sample_pose)
from .solve.state import Hooks, SolveState
from .solve.targets import aim_axis_shift, magnet_entries, reach_scale, sao_unit, wrist_targets

_results = {}


def shown_result(scene):
    """The last preview only while its constraints are active on the same frame and scene."""
    result = _results.get(scene.session_uid)
    settings = scene.gtr
    if (result is None or not settings.solve_active or result.serial != settings.solve_serial
            or result.frame != settings.solve_frame or result.frame != scene.frame_current):
        return None
    return result


def _finish_contact(context, rig, setup, pose, targets, turns, result, axis, iterations):
    """Re-solve the fretting arm for a corrected target, keeping its rotation and the shown guitar."""
    settings = context.scene.gtr
    arm = pose.arms[FRET_SIDE]
    apply_neck_move(settings, result, axis, arm, targets.solids[FRET_SIDE])
    if result.neck_contact is None:
        return
    fret = result.sides[FRET_SIDE]
    tolerance = TOLERANCE_M / setup.cal.metres_per_bu
    for _ in range(iterations):
        drive_arms(context, rig, setup.cal, pose.arms, targets, turns, sides=(FRET_SIDE,))
        if fret.error < tolerance:
            break
    result.converged = result.converged and fret.error < tolerance
    point = aim_target(setup.armature, rig.chains[FRET_SIDE], arm, settings, setup.cal)
    result.neck_gap = aim.axis_foot(result.guitar, result.guitar.rotation, *axis, point)[1]


def solve_pose(context, rig, setup, pose, state, iterations=None, show_guitar=True):
    """Solve one sampled frame, leaving the rig active and the filter state pending.

    Only the bake commits the result. With show_guitar=False the solved transform is returned in
    FrameResult.guitar without changing GTR_ROOT on each pass.
    """
    scene = context.scene
    settings = scene.gtr
    cal, mounted = setup.cal, pose.mounted
    frame_mode = setup.schedule.at(scene.frame_current)
    axis = setup.axis if frame_mode.aim_weight > 0.0 else None
    tolerance = TOLERANCE_M / cal.metres_per_bu
    body = collider.capsule(settings, cal, *pose.chest)
    turns = {side: Quaternion() for side in SIDES}
    rotation = mounted.rotation.copy()
    iterations = max(1, iterations or settings.iterations)
    passes = iterations + (1 if axis is not None else 0)
    hooks = Hooks(settings, state.bank, sao_unit(settings, cal), mounted.location)
    aimed = None
    rig.set_active(True)
    try:
        for count in range(1, passes + 1):
            guitar = magnets.GuitarPose(mounted.location, rotation, mounted.default_rotation, mounted.scale)
            if show_guitar:
                setup.root.matrix_world = guitar.matrix()
            targets = wrist_targets(settings, setup, pose, guitar, frame_mode, body, hooks, state.holding)
            drive_arms(context, rig, cal, pose.arms, targets, turns)
            settled = all(side.error < tolerance for side in targets.sides.values())
            if axis is not None:
                shift = aim_axis_shift(settings, setup.shapes, targets.sides[FRET_SIDE].hits, mounted.scale)
                shifted_axis = (axis[0] + shift, axis[1] + shift)
                point = aim_target(setup.armature, rig.chains[FRET_SIDE], pose.arms[FRET_SIDE], settings, cal)
                aimed = aim.aim(mounted, *shifted_axis, point, settings.aim_max_swing, frame_mode.aim_weight)
                wanted = hooks.guitar(aimed.rotation, mounted.default_rotation)
                following = rotation.slerp(wanted, settings.relax).normalized()
                settled = settled and rotation_angle(rotation, following) < TOLERANCE_ANGLE
                if not settled and count < passes:
                    rotation = following
            if settled:
                break

        result = FrameResult(scene.frame_current, settings.solve_serial, frame_mode.mode, guitar, targets.sides,
                             count, settled, cal.metres_per_bu, messages=list(setup.messages), neck=aimed,
                             wrist_turn=rotation_angle(targets.hands[FRET_SIDE], pose.arms[FRET_SIDE].hand),
                             wrist_constrained=targets.constrained, frame_mode=frame_mode)
        if axis is not None:
            _finish_contact(context, rig, setup, pose, targets, turns, result, shifted_axis, iterations)
        result.messages.extend(solve_messages(settings, result))
        return result
    except Exception:
        rig.set_active(False)
        state.bank.discard()
        raise


def solve(context, rig, iterations=None):
    """Preview the current frame from mocap with fresh filters and keep the bake muted until deactivation."""
    scene = context.scene
    settings = scene.gtr
    setup = prepare(context, rig)
    settings.solve_active = False
    keys.mute_for_solve(rig.armature)
    try:
        passthrough = sample_passthrough(context, rig, setup)
        pose = sample_pose(context, rig, setup)
        pose.passthrough = passthrough
        result = solve_pose(context, rig, setup, pose, SolveState.new(setup.fps), iterations)
    except Exception:
        keys.unmute_after_solve(rig.armature)
        raise
    settings.solve_serial += 1
    settings.solve_frame = scene.frame_current
    settings.solve_active = True
    result.serial = settings.solve_serial
    _results[scene.session_uid] = result
    return result
