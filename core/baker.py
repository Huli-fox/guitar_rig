"""Bake, Smooth, Re-clamp and Remove Bake (§6 to §9).

The bake solves the frames one after the other and keeps the results in NumPy buffers; nothing is keyed until
the last frame is solved, so cancelling leaves the scene as it was. The plan's passes 1 and 2 are one loop: each
frame's FK pose is read from the same frame_set that the frame is then solved on. With a pass-through hand
(solver.py), a pre-pass first reads the FK wrists and the chest on every frame, for the quick wrist motion that
passes through the magnets. Per frame:
  - the rig is switched off and the frame set, with the add-on's tracks muted, so the character plays the mocap;
  - the FK pose is solved (solver.solve_pose) with the SolveState of the previous frame: the one-euro filters
    and the snap magnets that held each hand; the arms are read after the solve's last step, the fretting arm's
    move to the neck where Max Swing limited the aim (the neck contact);
  - the armature-space poses of the arm chains (IK upper arm down to IK hand), of their parents and of the chest
    bone, the armature's world matrix and the solved guitar are stored.
Then (pass 3, §8) the poses become matrix_basis values (bake.py) and keys, one per frame, in two new actions: the
arm chains on the armature, GTR_ROOT's transform on GTR_ROOT. Of the chain bones, the three mapped ones always get
rotation keys and the bones between them only if the solve turned them (twist bones keep playing the mocap);
location and scale are keyed only where the solve changed them. The guitar is keyed relative to the chest bone's
tail, with GTR_ROOT parented to that bone, or in world space (Guitar Keys). keys.py puts both actions into the
NLA. A few frames are then played back and compared with the solve.

Smooth (§9) low-passes the bake actions with the zero-phase Butterworth filter, at the arm and guitar cutoffs.
Rotations are smoothed as quaternions and written back in the channels' rotation mode, nearest the old values.
In Correction mode (the default, mocap prep §6.4) only what the solve changed in the arms is smoothed: the FK
basis q_fk is sampled again with the bake muted, and q_baked becomes q_fk · smooth(q_fk⁻¹ q_baked), so the quick
motion of the mocap and the prep stays.

Re-clamp (§9) plays the bake back and, on the frames where a hand has gone into a barrier or the chest collider
(after Smooth, or through a filter's lag), pushes the wrist back out (magnets.clamp_out, collider.push) and solves
that arm again from the baked pose, keeping the baked hand rotation; only those frames' keys change. The user's
GuitarRefine layer on the armature is muted meanwhile, as the keys go into the bake strip under it.

Remove Bake takes the add-on's tracks and actions away and puts back what the bake changed: the pushed-down
actions and the static values (keys.py), and GTR_ROOT's parent. It removes the bake's diagnostics as well. A
GuitarPrep layer (prepjob.py) is the mocap as far as the bake is concerned: the bake reads it, and Remove Bake
leaves it. The arm action remembers which prep it was baked from (keys.PREP_SERIAL_PROP).

A bake also records what the solve did on each frame (diagnostics.py) and keys it on the GTR_Diagnostics empty.
Range overrides (modes.py) choose each frame's mode; where the mode changes, the bake starts its SolveState afresh.
"""

import math
import re
import time
from dataclasses import dataclass, field

import bpy
import numpy as np
from mathutils import Euler, Matrix, Quaternion, Vector

from ..i18n import join, mark, msg
from . import bake, calibrate, diagnostics, filters, keys, layer_inputs, magnets, modes, prep, solver
from .bake import ROTATION_TOLERANCE
from .bonemap import SIDES
from .hand import SIDE_NAMES
from .jobs import Job, JobError, Temp, check_layers, check_tweak, end_preview, format_frames, frame_range, scene_fps
from .keys import rotation_path, write_channels
from .solve.targets import clamp_targets
from .writes import LayerWrite

ROOT_PARENT_PROP = "gtr_bake_parent"    # on GTR_ROOT: its parent before the first bake
VERIFY_FRAMES = 5
VERIFY_TOLERANCE_M = 5e-4       # how far the played-back bake may be from the solve (keys are 32-bit floats)
SCALE_TOLERANCE = 1e-5          # 32-bit world matrices leave up to about 2e-6 of scale noise in a solved bone
LOCATION_TOLERANCE_M = 1e-6
RECLAMP_PASSES = 4
TRANSFORM_GROUP = "Object Transforms"


class BakeError(JobError):
    """The scene is not ready for the bake or its post-processing."""


def chain_path(obj, chain):
    """Names of the pose bones from the IK upper arm down to the IK hand, parents first."""
    names, pbone = [], obj.pose.bones[chain.hand]
    while pbone is not None:
        names.append(pbone.name)
        if pbone.name == chain.upper:
            break
        pbone = pbone.parent
    return names[::-1]


def _driven(owner, prefix):
    """Whether a driver of `owner` drives a transform property of the struct at `prefix` ('' for the owner)."""
    data = owner.animation_data
    for fcurve in (data.drivers if data is not None else ()):
        head, _, prop = fcurve.data_path.rpartition(".")
        if head == prefix and prop in keys.TRANSFORM_PROPS:
            return True
    return False


def chain_messages(rig, paths):
    """Warnings for what would act on top of the chain bones' keys: their own constraints, and drivers."""
    obj = rig.armature
    ours = {con.name for side in SIDES for con in (rig.ik[side], rig.bend[side], rig.wrist[side])}
    messages = []
    for side in SIDES:
        for name in paths[side]:
            pbone = obj.pose.bones[name]
            names = [con.name for con in pbone.constraints
                     if con.name not in ours and not con.mute and con.influence > 0.0]
            if names:
                messages.append(('WARNING', msg(
                    '{name} has constraints ({constraints}) that act on top of the baked keys: the baked arm will '
                    "differ from the solve. Mute them, or bake the rig's FK controls.",
                    name=name, constraints=', '.join(names))))
            if _driven(obj, pbone.path_from_id()):
                messages.append(('WARNING', msg('Drivers on {name} override its baked keys.', name=name)))
    return messages


def root_messages(root):
    """Warnings for GTR_ROOT; raises BakeError if its keys could not hold the solved guitar."""
    deltas = (any(abs(v) > 1e-9 for v in root.delta_location)
              or any(abs(v) > 1e-9 for v in root.delta_rotation_euler)
              or any(abs(a - b) > 1e-9 for a, b in zip(root.delta_rotation_quaternion, (1.0, 0.0, 0.0, 0.0)))
              or any(abs(v - 1.0) > 1e-9 for v in root.delta_scale))
    if deltas:
        raise BakeError(msg("GTR_ROOT has delta transforms: clear them (Object properties > Transform > Delta "
                        "Transform) before baking."))
    messages = []
    if any(not con.mute and con.influence > 0.0 for con in root.constraints):
        messages.append(('WARNING', msg("GTR_ROOT has constraints, which act on top of its baked keys.")))
    if _driven(root, ""):
        messages.append(('WARNING', msg("Drivers on GTR_ROOT override its baked keys.")))
    return messages


def _reset_parent(root, parent, kind, bone, inverse):
    root.parent = parent
    root.parent_type = kind
    root.parent_bone = bone
    root.matrix_parent_inverse = inverse


def _remember_parent(root, batch):
    """The current parent can differ from the one recorded before the first bake."""
    batch.remember(root, ROOT_PARENT_PROP)
    batch.undo.callback(_reset_parent, root, root.parent, root.parent_type, root.parent_bone,
                        root.matrix_parent_inverse.copy())


def set_root_parent(root, armature, bone):
    """Parent GTR_ROOT to `bone` of `armature` (None: no parent) with an identity parent inverse, so that its keys
    are relative to the bone's tail. The first time, its own parent is remembered for Remove Bake."""
    if ROOT_PARENT_PROP not in root:
        root[ROOT_PARENT_PROP] = {
            "object": root.parent.name if root.parent is not None else "",
            "type": root.parent_type, "bone": root.parent_bone,
            "inverse": [v for row in root.matrix_parent_inverse for v in row]}
    root.parent = armature
    if armature is not None:
        root.parent_type = 'BONE'
        root.parent_bone = bone
    else:
        root.parent_type = 'OBJECT'
    root.matrix_parent_inverse = Matrix.Identity(4)


def restore_root_parent(root):
    """Put back the parent GTR_ROOT had before the first bake."""
    info = root.get(ROOT_PARENT_PROP)
    if info is None:
        return
    parent = bpy.data.objects.get(info["object"]) if info["object"] else None
    root.parent = parent
    root.parent_type = info["type"]
    if parent is not None and info["bone"]:
        root.parent_bone = info["bone"]
    root.matrix_parent_inverse = Matrix(np.array(info["inverse"], dtype=np.float64).reshape(4, 4).tolist())
    del root[ROOT_PARENT_PROP]


def channels_near(rot, mode, reference):
    """Rotation channel values (n, k) for `mode` of the rotation matrices `rot` (n, 3, 3), each frame's values
    nearest that frame's `reference` values: the same quaternion sign, the nearest Euler solution, axis-angle with
    the same axis direction and angle turn."""
    reference = np.asarray(reference, dtype=np.float64)
    out = np.empty_like(reference)
    for i, m in enumerate(np.asarray(rot, dtype=np.float64)):
        mat = Matrix(m.tolist())
        ref = reference[i]
        if mode in bake.EULER_ORDERS:
            out[i] = mat.to_euler(mode, Euler(ref, mode))
            continue
        q = mat.to_quaternion()
        if mode == 'QUATERNION':
            if np.dot(tuple(q), ref) < 0.0:
                q.negate()
            out[i] = tuple(q)
            continue
        axis, angle = q.to_axis_angle()
        ref_axis = Vector(ref[1:])
        if abs(angle) < 1e-7:
            axis = ref_axis.normalized() if ref_axis.length > 1e-9 else axis
        elif axis.dot(ref_axis) < 0.0:
            axis.negate()
            angle = -angle
        angle += 2.0 * math.pi * round((ref[0] - angle) / (2.0 * math.pi))
        out[i] = (angle, *axis)
    return out


def channel_quaternions(values, mode):
    """Quaternions (n, 4) of rotation channel values (n, k) in `mode`."""
    if mode == 'QUATERNION':
        return np.asarray(values, dtype=np.float64)
    if mode == 'AXIS_ANGLE':
        return np.array([tuple(Quaternion(Vector(v[1:]), v[0])) for v in values])
    return np.array([tuple(Euler(v, mode).to_quaternion()) for v in values])


def quaternion_matrices(q):
    """Rotation matrices (n, 3, 3) of quaternions (n, 4)."""
    return np.array([np.array(Quaternion(v).normalized().to_matrix()) for v in q])


def _parent_names(obj, paths):
    names = set()
    for path in paths.values():
        parent = obj.pose.bones[path[0]].parent
        if parent is not None:
            names.add(parent.name)
    return names


# Bake ----------------------------------------------------------------------------------------------------------

@dataclass
class Stats:
    """What the solve did over a bake, for its report."""
    unconverged: list = field(default_factory=list)
    misses: list = field(default_factory=list)      # frames where an IK missed its target
    clamped: int = 0            # frames where the reach clamp acted
    collider: int = 0           # frames where the chest collider pushed a hand
    aim_limited: int = 0        # frames where the neck aim hit Max Swing
    contact: int = 0            # frames where the fretting wrist moved toward the neck for it (the neck contact)
    contact_largest: float = 0.0    # the largest of those moves, in metres
    contact_frame: int = None
    held: list = field(default_factory=list)    # frames where something kept the hand off the neck all the same,
    #                                             however little the wrist moved
    held_gap: float = 0.0       # the largest distance left between hand and neck on those frames, in metres
    held_frame: int = None
    largest: float = 0.0        # the largest wrist correction, in metres
    largest_frame: int = None

    def note(self, frame, result, metres_per_bu):
        tolerance = solver.TOLERANCE_M / metres_per_bu
        sides = result.sides.values()
        if not result.converged:
            self.unconverged.append(frame)
        if any(side.error >= tolerance for side in sides):
            self.misses.append(frame)
        self.clamped += any(side.clamped for side in sides)
        self.collider += any(side.collider is not None and side.collider.weight > 0.0 for side in sides)
        self.aim_limited += result.neck is not None and result.neck.clamped
        contact = result.neck_contact
        if contact is not None:
            moved = contact.moved * metres_per_bu
            if moved > 0.0:
                self.contact += 1
                if moved > self.contact_largest:
                    self.contact_largest, self.contact_frame = moved, frame
            if contact.limit is not None:
                self.held.append(frame)
                gap = result.neck_gap * metres_per_bu
                if gap > self.held_gap:
                    self.held_gap, self.held_frame = gap, frame
        for side in sides:
            moved = (side.target - side.fk_wrist).length * metres_per_bu
            if moved > self.largest:
                self.largest, self.largest_frame = moved, frame


class BakeJob(Job):
    """Bake the frame range (see the module notes). Raises BakeError or solver.SolveError when the scene is not
    ready; from then on the scene is in the job's hands until `finish` or `cancel`."""

    def __init__(self, context, rig):
        scene = context.scene
        settings = scene.gtr
        obj = rig.armature
        self.rig = rig
        self.start, self.end = frame_range(scene)
        if self.end < self.start:
            raise BakeError(msg("The frame range is empty."))
        check_layers((obj, settings.guitar_root), keys.ROLES, BakeError, lift_roles=(keys.REFINE,))
        self.setup = setup = solver.prepare(context, rig)
        self.messages = list(setup.messages) + root_messages(setup.root)
        self.paths = {side: chain_path(obj, rig.chains[side]) for side in SIDES}
        self.messages += chain_messages(rig, self.paths)
        self.inputs = layer_inputs.bake_snapshot(settings, setup)
        self.prep_serial = keys.prep_serial(obj, playing=True, frames=(self.start, self.end))
        self.interpolation = settings.bake_interpolation
        self.guitar_space = settings.guitar_space
        coverage = layer_inputs.prep_coverage(settings)
        self.messages.extend(coverage)
        if keys.has_prep(obj) and not self.inputs['prep'] and not coverage:
            self.messages.append(('WARNING', msg("The GuitarPrep layer is muted (Show Original): the bake read the mocap "
                                             "without the prep.")))
        self.chest = obj.gtr_char.bone_map.chest
        solved = [name for side in SIDES for name in self.paths[side]]
        self.frames = list(range(self.start, self.end + 1))
        count = len(self.frames)
        self.fk = {name: np.empty((count, 4, 4))
                   for name in set(solved) | _parent_names(obj, self.paths) | {self.chest}}
        self.solved = {name: np.empty((count, 4, 4)) for name in solved}
        self.object_world = np.empty((count, 4, 4))
        self.guitar = np.empty((count, 4, 4))
        self.wrists = {side: np.empty((count, 3)) for side in SIDES}
        self.state = solver.SolveState.new(setup.fps)
        self.stats = Stats()
        self.diagnostics = diagnostics.Recorder(self.frames, settings.magnets)
        self.index = 0
        # The pass-through's pre-pass (solver.py): the FK wrists and chest of every frame, before any is solved.
        self.prepass = list(self.frames) if solver.passthrough_sides(settings) else []
        self.pre_index = 0
        self.pre_wrists = {side: np.empty((len(self.prepass), 3)) for side in SIDES}
        self.pre_chest = np.empty((len(self.prepass), 4, 4))
        self.passthrough = {}
        self.started = time.perf_counter()
        end_preview(settings, rig)
        self.arm_static = keys.static_values(obj, solved)
        self.root_static = keys.static_values(setup.root, transform=True)
        self.temp = Temp(context, (obj, setup.root), keys.ROLES, settings.bake_hide_meshes)

    @property
    def progress(self):
        return (self.pre_index + self.index) / max(len(self.prepass) + len(self.frames), 1)

    @property
    def frame(self):
        if self.pre_index < len(self.prepass):
            return self.prepass[self.pre_index]
        return super().frame

    def _sample(self, context):
        """One frame of the pass-through's pre-pass; after the last, the details that pass through."""
        i = self.pre_index
        self.rig.set_active(False)
        context.scene.frame_set(self.prepass[i])
        wrists, self.pre_chest[i] = solver.read_wrists(self.rig.armature, self.rig.chains, self.chest)
        for side in SIDES:
            self.pre_wrists[side][i] = wrists[side]
        self.pre_index += 1
        if self.pre_index == len(self.prepass):
            self.passthrough = solver.passthrough_details(context.scene.gtr, self.pre_wrists, self.pre_chest,
                                                          self.setup.fps)

    def step(self, context):
        if self.pre_index < len(self.prepass):
            self._sample(context)
            return
        i, frame = self.index, self.frames[self.index]
        rig, setup = self.rig, self.setup
        bones = rig.armature.pose.bones
        if i > 0 and setup.schedule.at(frame).run_start:
            self.state = solver.SolveState.new(setup.fps)       # another mode's magnets: no history (modes.py)
        rig.set_active(False)
        context.scene.frame_set(frame)
        pose = solver.sample_pose(context, rig, setup, update=False)
        pose.passthrough = {side: Vector(detail[i]) for side, detail in self.passthrough.items()}
        for name, buffer in self.fk.items():
            buffer[i] = bones[name].matrix
        self.object_world[i] = rig.armature.matrix_world
        result = solver.solve_pose(context, rig, setup, pose, self.state, show_guitar=False)
        self.state.commit(result)
        for name, buffer in self.solved.items():
            buffer[i] = bones[name].matrix
        self.guitar[i] = result.guitar.matrix()
        for side, side_result in result.sides.items():
            self.wrists[side][i] = side_result.wrist
        rig.set_active(False)
        self.stats.note(frame, result, setup.cal.metres_per_bu)
        self.diagnostics.note(i, result)
        self.index += 1

    def finish(self, context):
        settings = context.scene.gtr
        obj, root = self.rig.armature, self.setup.root
        check_layers((obj, root), keys.ROLES, BakeError, lift_roles=(keys.REFINE,))
        frames = np.array(self.frames, dtype=np.float64)
        interpolation = self.interpolation
        self.rig.set_active(False)

        with LayerWrite(context.scene, BakeError) as batch:
            arm_action = keys.new_action(f"{obj.name}_GuitarBake", keys.ARM, batch)
            arm_action[keys.PREP_SERIAL_PROP] = self.prep_serial
            arm_channels = keys.Channels(arm_action, obj)
            keyed = self._key_arms(obj, arm_channels, frames, interpolation)
            guitar_action = keys.new_action(f"{root.name}_GuitarBake", keys.GUITAR, batch)
            guitar_channels = keys.Channels(guitar_action, root)
            self._key_guitar(obj, root, self.guitar_space, guitar_channels, frames, interpolation)
            layer_inputs.record_bake(arm_channels, guitar_channels, self.inputs)

            self.temp.unmute()
            keys.record_static(batch, obj, self.arm_static)
            keys.record_static(batch, root, self.root_static)
            _remember_parent(root, batch)
            set_root_parent(root, obj if self.guitar_space == 'CHEST' else None, self.chest)
            for owner, role, action, channels in ((obj, keys.ARM, arm_action, arm_channels),
                                                  (root, keys.GUITAR, guitar_action, guitar_channels)):
                keys.place_bake(owner, role, action, channels.slot, self.start, (self.start, self.end), batch)
            diagnostics.write(settings, self.diagnostics, root.users_collection or (context.scene.collection,), batch)
            error, error_frame = self._verify(context)
            elapsed = max(time.perf_counter() - self.started, 1e-9)
            report = self._report(len(keyed), error, error_frame, elapsed) + self.messages
            batch.set(settings, 'bake_report', calibrate.format_messages(report))
            self.temp.restore()
        return report

    def cancel(self, context):
        try:
            self.rig.set_active(False)
        except ReferenceError:
            pass
        self.temp.restore()

    def _key_arms(self, obj, channels, frames, interpolation):
        """Key the chain bones the solve changed; returns their names."""
        bones = obj.data.bones
        basis = bake.pose_to_basis(bones, self.solved, self.fk)
        fk_basis = bake.pose_to_basis(bones, {name: self.fk[name] for name in self.solved}, self.fk)
        location_tolerance = LOCATION_TOLERANCE_M / self.setup.cal.metres_per_bu
        mapped = {name for chain in self.rig.chains.values() for name in (chain.upper, chain.forearm, chain.hand)}
        keyed = []
        for name in self.solved:
            pbone = obj.pose.bones[name]
            loc, rot, scale = bake.decompose(basis[name])
            fk_loc, fk_rot, fk_scale = bake.decompose(fk_basis[name])
            changed = False
            if name in mapped or np.abs(rot - fk_rot).max() > ROTATION_TOLERANCE:
                mode = pbone.rotation_mode
                write_channels(channels, pbone.path_from_id(rotation_path(mode)), bake.rotation_channels(rot, mode),
                               frames, name, interpolation)
                changed = True
            if np.abs(loc - fk_loc).max() > location_tolerance:
                write_channels(channels, pbone.path_from_id("location"), loc, frames, name, interpolation)
                changed = True
            if np.abs(scale - fk_scale).max() > SCALE_TOLERANCE:
                write_channels(channels, pbone.path_from_id("scale"), scale, frames, name, interpolation)
                changed = True
            if changed:
                keyed.append(name)
        return keyed

    def _key_guitar(self, obj, root, space, channels, frames, interpolation):
        """Key GTR_ROOT's transform relative to the chest bone's tail (parenting it there), or in world space."""
        local = self.guitar
        if space == 'CHEST':
            tail = np.array(Matrix.Translation((0.0, obj.data.bones[self.chest].length, 0.0)))
            local = np.linalg.inv(self.object_world @ self.fk[self.chest] @ tail) @ self.guitar
        loc, rot, scale = bake.decompose(local)
        mode = root.rotation_mode
        write_channels(channels, "location", loc, frames, TRANSFORM_GROUP, interpolation)
        write_channels(channels, rotation_path(mode), bake.rotation_channels(rot, mode), frames, TRANSFORM_GROUP,
                       interpolation)
        write_channels(channels, "scale", scale, frames, TRANSFORM_GROUP, interpolation)

    def _verify(self, context):
        """(distance in metres, frame): the largest distance between the played-back bake and the solve, over a
        few frames, of the wrists and the guitar origin. The refine layers are muted meanwhile."""
        obj, root = self.rig.armature, self.setup.root
        count = len(self.frames)
        picks = sorted({int(round(v)) for v in np.linspace(0, count - 1, min(VERIFY_FRAMES, count))})
        worst, worst_frame = 0.0, None
        with keys.muted((obj, root), roles=(keys.REFINE,)):
            for i in picks:
                context.scene.frame_set(self.frames[i])
                errors = [(root.matrix_world.translation - Vector(self.guitar[i][:3, 3])).length]
                for side in SIDES:
                    hand = obj.matrix_world @ obj.pose.bones[self.rig.chains[side].hand].head
                    errors.append((hand - Vector(self.wrists[side][i])).length)
                if max(errors) > worst:
                    worst, worst_frame = max(errors), self.frames[i]
        return worst * self.setup.cal.metres_per_bu, worst_frame

    def _report(self, keyed, error, error_frame, elapsed):
        stats, count = self.stats, len(self.frames)
        lines = [('INFO', msg(
            'Baked frames {start}-{end} ({count} frames) in {elapsed:.1f} s ({rate:.1f} frames/s): {keyed} arm '
            'bones and the guitar.',
            start=self.start, end=self.end, count=count, elapsed=elapsed, rate=count / elapsed, keyed=keyed))]
        notes = []      # complete sentences: a translation cannot inflect a subject pasted into a shared one
        if stats.largest_frame is not None:
            notes.append(msg(
                'The largest wrist correction was {distance:.1f} cm (frame {frame}).',
                distance=stats.largest * 100.0, frame=stats.largest_frame))
        if stats.collider:
            notes.append(msg('The chest collider acted on {count} frames.', count=stats.collider))
        if stats.clamped:
            notes.append(msg('The reach clamp acted on {count} frames.', count=stats.clamped))
        if stats.aim_limited:
            notes.append(msg('The Max Swing limit acted on {count} frames.', count=stats.aim_limited))
        if stats.contact:
            notes.append(msg(
                'The fretting wrist moved to the neck for it on {count} frames, by up to {distance:.1f} cm (frame '
                '{frame}).',
                count=stats.contact, distance=stats.contact_largest * 100.0, frame=stats.contact_frame))
        if notes:
            lines.append(('INFO', join(notes, " ")))
        runs = self.setup.schedule.runs(self.start, self.end)
        if len(runs) > 1 or runs[0][2].override != modes.SCENE:
            text = join(msg(
                '{first}-{last} {mode}',
                first=first, last=last,
                mode=modes.MODE_NAMES[mode.mode]) + ("" if mode.override == modes.SCENE else "*")
                             for first, last, mode in runs)
            lines.append(('INFO', msg(
                'Modes: {ranges} (* range override). The filters restarted at the {changes} changes, where the neck '
                'aim fades over {fade_frames} frames.',
                ranges=text, changes=len(runs) - 1, fade_frames=modes.FADE_FRAMES)))
        if stats.unconverged:
            lines.append(('INFO', msg(
                'The neck aim did not settle on {unconverged_count} frames ({frames}): raise Iterations or lower '
                'Relax.',
                unconverged_count=len(stats.unconverged), frames=format_frames(stats.unconverged))))
        if stats.misses:
            lines.append(('WARNING', msg(
                'The IK missed its target on {misses_count} frames ({frames}): check the arm bones for IK locks, '
                'limits or stretch.',
                misses_count=len(stats.misses), frames=format_frames(stats.misses))))
        if stats.held:
            lines.append(('WARNING', msg(
                'The fretting hand stayed off the neck on {held_count} frames ({frames}), by up to {gap:.1f} cm '
                '(frame {frame}): the neck aim was at Max Swing, and the reach clamp, a barrier or the chest '
                'collider held the wrist back. Raise Max Swing, or check the mount.',
                held_count=len(stats.held), frames=format_frames(stats.held), gap=stats.held_gap * 100.0,
                frame=stats.held_frame)))
        if error > VERIFY_TOLERANCE_M:
            lines.append(('WARNING', msg(
                'Played back, the bake is {error:.1f} mm from the solve at frame {error_frame}: something acts on'
                ' top of the keys (constraints, drivers, other NLA tracks above the bake).',
                error=error * 1000.0, error_frame=error_frame)))
        else:
            lines.append(('INFO', msg('Played back within {error:.2f} mm of the solve.', error=error * 1000.0)))
        return lines


def bake_owners(settings):
    """The objects a bake keys: the character and GTR_ROOT (and the armature the rig was built on, if it is
    another)."""
    owners = []
    for owner in (settings.armature, settings.rig_armature, settings.guitar_root):
        if owner is not None and owner not in owners:
            owners.append(owner)
    return owners


def has_bake(settings):
    return any(set(keys.bake_strips(owner)) & set(keys.ROLES) or ROOT_PARENT_PROP in owner
               for owner in bake_owners(settings))


def status(settings):
    """Live warnings for the current pair of Bake layers, independent of the last operation report."""
    arm = keys.bake_strips(settings.armature).get(keys.ARM)
    guitar = keys.bake_strips(settings.guitar_root).get(keys.GUITAR)
    return layer_inputs.bake_status(settings, arm[1] if arm else None, guitar[1] if guitar else None)


# Smooth --------------------------------------------------------------------------------------------------------

def _post_slot(strip, *, sample):
    """Validate the write destination before the job takes over the scene."""
    slot = getattr(strip, 'action_slot', None)
    if keys.slotted() and not keys.bound_curves(strip.action, slot):
        raise BakeError(msg('The bake has no usable Action slot. Restore its slot or bake again.'))
    if sample and (strip.use_reverse or strip.use_animated_time or strip.repeat != 1 or strip.scale != 1
                   or strip.frame_start != strip.action_frame_start or strip.frame_end > strip.action_frame_end):
        raise BakeError(msg('The arm bake was retimed. Restore its original timing or bake again before sampling.'))
    return slot


def _post_targets(settings):
    """Identify the current Bake clips without keeping removable NLA wrappers across sampling."""
    targets = {}
    for role, owner in ((keys.ARM, settings.armature), (keys.GUITAR, settings.guitar_root)):
        found = keys.bake_strips(owner).get(role)
        if found is not None:
            track, strip = found
            data = owner.animation_data
            solo = tuple(item.as_pointer() for item in data.nla_tracks if item.is_solo)
            targets[role] = (owner.session_uid, track.as_pointer(), strip.as_pointer(), strip.action.session_uid,
                             data.use_nla, solo, track.mute, keys.strip_playback(strip),
                             bool(keys.bound_curves(strip.action, getattr(strip, 'action_slot', None))))
    return targets


def _check_post_targets(settings, expected):
    if _post_targets(settings) != expected:
        raise BakeError(msg('The bake layers changed during sampling. Check the NLA strips and retry.'))


def _euler_order(owner, data_path):
    """The rotation mode of the struct of `owner` that `data_path` animates, if it is an Euler order."""
    head = data_path.rpartition(".")[0]
    try:
        struct = owner.path_resolve(head) if head else owner
    except ValueError:
        struct = None
    mode = getattr(struct, "rotation_mode", 'XYZ')
    return mode if mode in bake.EULER_ORDERS else 'XYZ'


def smooth_action(action, owner, cutoff, fps, reference=None, *, batch, slot):
    """Low-pass the bound F-curves of `action`, a bake of `owner`, at `cutoff` Hz (filters.filtfilt); rotations as
    quaternions. Curves need evenly spaced keys. With `reference`, a function (data path, mode, frames) -> the
    channel values (n, k) the FK pose has there, or None, only the correction is smoothed: the baked rotation
    relative to the FK one (q_fk⁻¹ q_baked), and other channels' difference from FK. Returns (smoothed curves,
    skipped curves)."""
    groups = {}
    for fcurve in keys.bound_curves(action, slot):
        groups.setdefault(fcurve.data_path, {})[fcurve.array_index] = fcurve
    smoothed = skipped = 0
    for path, curves in groups.items():
        indices = sorted(curves)
        data = [keys.read(curves[i]) for i in indices]
        frames = data[0][0]
        steps = np.diff(frames)
        if (len(frames) < 3 or any(len(d[0]) != len(frames) or not np.allclose(d[0], frames) for d in data)
                or not np.allclose(steps, steps[0]) or steps[0] <= 0.0):
            skipped += len(indices)
            continue
        fs = fps / steps[0]
        if not filters.can_filter(cutoff, fs):
            continue
        values = np.stack([d[1] for d in data], axis=1)
        prop = path.rpartition(".")[2]
        mode = {"rotation_quaternion": 'QUATERNION', "rotation_axis_angle": 'AXIS_ANGLE'}.get(prop)
        if prop == "rotation_euler":
            mode = _euler_order(owner, path)
        whole = indices == list(range(values.shape[1]))
        fk = reference(path, mode, frames) if reference is not None and whole else None
        if mode is not None and whole:
            q = filters.continuous_quaternions(channel_quaternions(values, mode))
            if fk is None:
                q = filters.smooth_quaternions(q, cutoff, fs)
            else:
                q_fk = filters.continuous_quaternions(channel_quaternions(fk, mode))
                correction = prep.qmul(prep.qinv(q_fk), q)
                q = prep.qmul(q_fk, filters.smooth_quaternions(correction, cutoff, fs))
            values = channels_near(quaternion_matrices(q), mode, values)
        elif fk is not None:
            values = fk + filters.filtfilt(values - fk, cutoff, fs)
        else:
            values = filters.filtfilt(values, cutoff, fs)
        for column, i in enumerate(indices):
            keys.set_values(batch.edit_curve(curves[i]), values[:, column])
        smoothed += len(indices)
    return smoothed, skipped


_BONE_PATH = re.compile(r'^pose\.bones\["(.+)"\]\.(\w+)$')


class SmoothJob(Job):
    """Smooth the bake actions of the scene's character and guitar (see the module notes). In Correction mode the
    character's FK basis is sampled first, frame by frame with the bake muted, so that only what the solve changed
    is smoothed."""

    def __init__(self, context, rig=None):
        scene = context.scene
        settings = scene.gtr
        self.found = {}
        self.correction = settings.smooth_mode == 'CORRECTION'
        for owner, role in ((settings.armature, keys.ARM), (settings.guitar_root, keys.GUITAR)):
            found = keys.bake_strips(owner).get(role) if owner is not None else None
            if found is not None:
                check_tweak((owner,), BakeError)
                slot = _post_slot(found[1], sample=self.correction and role == keys.ARM)
                self.found[role] = (owner, found[1].action, slot)
        if not self.found:
            raise BakeError(msg("There is no bake to smooth."))
        self.frames, self.basis, self.temp = [], {}, None
        if self.correction and keys.ARM in self.found:
            obj, action, slot = self.found[keys.ARM]
            names, frames = set(), set()
            for fcurve in keys.bound_curves(action, slot):
                match = _BONE_PATH.match(fcurve.data_path)
                if match and obj.pose.bones.get(match.group(1)) is not None:
                    names.add(match.group(1))
                    frames.update(int(round(f)) for f in keys.read(fcurve)[0])
            self.frames = sorted(frames)
            self.basis = {name: np.empty((len(self.frames), 4, 4)) for name in names}
            end_preview(settings, rig)
            self.temp = Temp(context, (obj,), keys.ROLES, settings.bake_hide_meshes)
        self.targets = _post_targets(settings)
        self.index = 0

    def step(self, context):
        i = self.index
        context.scene.frame_set(self.frames[i])
        bones = self.found[keys.ARM][0].pose.bones
        for name, buffer in self.basis.items():
            buffer[i] = bones[name].matrix_basis
        self.index += 1

    def cancel(self, context):
        if self.temp is not None:
            self.temp.unmute(replaced_role=keys.ARM)
            self.temp.restore()

    def _reference(self, path, mode, frames):
        """The FK channel values of `path` on `frames` (see smooth_action), or None."""
        match = _BONE_PATH.match(path)
        if match is None or match.group(1) not in self.basis:
            return None
        wanted = np.round(frames).astype(int)
        rows = np.minimum(np.searchsorted(self.frames, wanted), len(self.frames) - 1)
        if np.any(np.asarray(self.frames)[rows] != wanted):
            return None
        loc, rot, scale = bake.decompose(self.basis[match.group(1)][rows])
        prop = match.group(2)
        if prop == "location":
            return loc
        if prop == "scale":
            return scale
        return bake.rotation_channels(rot, mode) if mode is not None else None

    def finish(self, context):
        _check_post_targets(context.scene.gtr, self.targets)
        check_tweak((owner for owner, _, _ in self.found.values()), BakeError)
        if self.temp is not None:
            self.temp.unmute()
        scene = context.scene
        with LayerWrite() as batch:
            messages = self._smooth(scene, batch)
            batch.set(scene.gtr, 'bake_report', calibrate.format_messages(messages))
            if self.temp is not None:
                self.temp.restore()
            else:
                scene.frame_set(scene.frame_current, subframe=scene.frame_subframe)
        return messages

    def _smooth(self, scene, batch):
        settings = scene.gtr
        fps = scene_fps(scene)
        lines = []
        for role, cutoff in ((keys.ARM, settings.smooth_cutoff_arms), (keys.GUITAR, settings.smooth_cutoff_guitar)):
            if role not in self.found:
                continue
            owner, action, slot = self.found[role]
            arm = role == keys.ARM
            correction = arm and self.correction
            smoothed, skipped = smooth_action(action, owner, cutoff, fps, self._reference if correction else None,
                                               batch=batch, slot=slot)
            if not filters.can_filter(cutoff, fps):
                text = msg(
                    'The arm cutoff, {cutoff:g} Hz, is above what {fps:g} frames/s can show: nothing changed' if arm
                    else 'The guitar cutoff, {cutoff:g} Hz, is above what {fps:g} frames/s can show: nothing changed',
                    cutoff=cutoff, fps=fps)
            elif correction:
                text = msg(
                    "Smoothed the solve's correction on {smoothed} arm curves at {cutoff:g} Hz",
                    smoothed=smoothed, cutoff=cutoff)
            else:
                text = msg(
                    'Smoothed {smoothed} arm curves at {cutoff:g} Hz' if arm
                    else 'Smoothed {smoothed} guitar curves at {cutoff:g} Hz',
                    smoothed=smoothed, cutoff=cutoff)
            if skipped:
                text += msg('. Skipped curves whose keys are not one per frame: {skipped}', skipped=skipped)
            lines.append(text + ".")
        messages = [('INFO', text) for text in lines]
        if keys.ARM in self.found and not self.correction and keys.has_prep(self.found[keys.ARM][0]):
            messages.append(('WARNING', msg("Smoothing the arm keys also smooths away the prep's quick motion: use Smooth "
                                        "Correction to keep it.")))
        messages.append(('INFO', msg("Re-clamp restores the contacts that smoothing loosened.")))
        return messages


def smooth(context):
    """Smooth the bake actions of the scene's character and guitar to the end (SmoothJob). Returns messages."""
    return SmoothJob(context).run(context)


# Re-clamp ------------------------------------------------------------------------------------------------------

class ReclampJob(Job):
    """Re-clamp the bake of the scene's character (see the module notes)."""

    def __init__(self, context, rig):
        scene = context.scene
        settings = scene.gtr
        obj = rig.armature
        self.rig = rig
        found = keys.bake_strips(obj).get(keys.ARM)
        if found is None:
            raise BakeError(msg("Bake first: the character has no GuitarBake strip."))
        check_tweak((obj,), BakeError)
        strip = found[1]
        self.action, self.slot = strip.action, _post_slot(strip, sample=True)
        self.setup = solver.prepare(context, rig)
        self.paths = {side: chain_path(obj, rig.chains[side]) for side in SIDES}
        self.frames = list(range(math.ceil(strip.frame_start - 1e-6), math.floor(strip.frame_end + 1e-6) + 1))
        count = len(self.frames)
        names = {name for path in self.paths.values() for name in path} | _parent_names(obj, self.paths)
        self.poses = {name: np.empty((count, 4, 4)) for name in names}     # the played-back poses
        self.solved = {side: {} for side in SIDES}      # side -> {frame index: {bone: re-solved pose}}
        self.pushes = {side: {} for side in SIDES}      # side -> {frame index: how far the wrist was pushed}
        self.tolerance = settings.reclamp_tolerance_m / self.setup.cal.metres_per_bu
        self.index = 0
        end_preview(settings, rig)
        self.temp = Temp(context, (obj,), (keys.REFINE,), settings.bake_hide_meshes)
        self.targets = _post_targets(settings)

    def step(self, context):
        i, frame = self.index, self.frames[self.index]
        rig, setup = self.rig, self.setup
        bones = rig.armature.pose.bones
        rig.set_active(False)
        context.scene.frame_set(frame)
        pose = solver.sample_pose(context, rig, setup, update=False)
        for name, buffer in self.poses.items():
            buffer[i] = bones[name].matrix
        location, rotation, scale = setup.root.matrix_world.decompose()
        guitar = magnets.GuitarPose(location, rotation, pose.mounted.default_rotation, scale)
        targets = {}
        for side, (wrist, push) in clamp_targets(context.scene.gtr, setup, pose, guitar,
                                                 setup.schedule.at(frame)).items():
            if push > self.tolerance:
                targets[side] = wrist
                self.pushes[side][i] = push
        if targets:
            self._solve(context, pose, targets, i)
        self.index += 1

    def _solve(self, context, pose, targets, i):
        """Solve the arms of `targets` from the played-back pose so that the wrists reach them, keeping the hand
        rotations. The other arm's goals are put on its own pose."""
        rig, cal = self.rig, self.setup.cal
        obj = rig.armature
        tolerance = solver.TOLERANCE_M / cal.metres_per_bu
        turns = {side: Quaternion() for side in targets}
        for side, arm in pose.arms.items():
            rig.helper("WRIST_ROT", side).matrix_world = Matrix.LocRotScale(targets.get(side, arm.wrist), arm.hand,
                                                                            None)
        rig.set_active(True)
        try:
            for _ in range(RECLAMP_PASSES):
                for side, arm in pose.arms.items():
                    target = targets.get(side)
                    goal = arm.tip if target is None else target - turns[side] @ (arm.wrist - arm.tip)
                    solver.place_goal(rig, side, arm, goal, cal)
                context.view_layer.update()
                settled = True
                for side, target in targets.items():
                    chain = rig.chains[side]
                    forearm = obj.matrix_world @ obj.pose.bones[chain.forearm].matrix
                    turns[side] = forearm.to_quaternion() @ pose.arms[side].forearm.inverted()
                    wrist = obj.matrix_world @ obj.pose.bones[chain.hand].head
                    settled = settled and (wrist - target).length < tolerance
                if settled:
                    break
            for side in targets:
                self.solved[side][i] = {name: np.array(obj.pose.bones[name].matrix) for name in self.paths[side]}
        finally:
            rig.set_active(False)

    def finish(self, context):
        settings = context.scene.gtr
        obj = self.rig.armature
        _check_post_targets(settings, self.targets)
        check_tweak((obj,), BakeError)
        with LayerWrite() as batch:
            self._write(obj, settings.bake_interpolation, batch)
            report = self._report()
            batch.set(settings, 'bake_report', calibrate.format_messages(report))
            self.temp.restore()
        return report

    def _write(self, obj, interpolation, batch):
        bones = obj.data.bones
        frames = np.array(self.frames, dtype=np.float64)
        channels = keys.Channels(self.action, obj, self.slot)
        for side in SIDES:
            solved = self.solved[side]
            if not solved:
                continue
            indices = sorted(solved)
            path = self.paths[side]
            parent = obj.pose.bones[path[0]].parent
            parents_now = {parent.name: self.poses[parent.name][indices]} if parent is not None else {}
            parents_all = {parent.name: self.poses[parent.name]} if parent is not None else {}
            new = bake.pose_to_basis(bones, {name: np.array([solved[i][name] for i in indices]) for name in path},
                                     parents_now)
            old = bake.pose_to_basis(bones, {name: self.poses[name] for name in path}, parents_all)
            for name in path:
                self._write_bone(channels, obj.pose.bones[name], frames, indices, new[name], old[name],
                                 interpolation, batch)

    def cancel(self, context):
        try:
            self.rig.set_active(False)
        except ReferenceError:
            pass
        self.temp.restore()

    def _write_bone(self, channels, pbone, frames, indices, new, old, interpolation, batch):
        """Write the re-solved basis `new` of a bone at frames[indices]; `old` is its played-back basis on every
        frame, for the curves that have to be created."""
        loc, rot, scale = bake.decompose(new)
        old_loc, old_rot, old_scale = bake.decompose(old)
        location_tolerance = LOCATION_TOLERANCE_M / self.setup.cal.metres_per_bu
        mode = pbone.rotation_mode
        for prop, values, before, tolerance in (
                (rotation_path(mode), rot, old_rot, ROTATION_TOLERANCE), ("location", loc, old_loc, location_tolerance),
                ("scale", scale, old_scale, SCALE_TOLERANCE)):
            if np.abs(values - before[indices]).max() <= tolerance:
                continue
            path = pbone.path_from_id(prop)
            rotation = prop == rotation_path(mode)
            size = (3 if mode in bake.EULER_ORDERS else 4) if rotation else 3
            curves = [channels.find(path, k) for k in range(size)]
            if all(curve is not None for curve in curves):
                if rotation:
                    reference = [[curve.evaluate(frames[i]) for curve in curves] for i in indices]
                    values = channels_near(values, mode, reference)
                for k, curve in enumerate(curves):
                    keys.set_at(batch.edit_curve(curve, resize=True), frames[indices], values[:, k])
                continue
            full = before.copy()
            full[indices] = values
            if rotation:
                full = bake.rotation_channels(full, mode)
            for k, curve in enumerate(curves):
                if curve is None:
                    curve = batch.add_curve(channels, path, k, pbone.name)
                else:
                    batch.edit_curve(curve, resize=True)
                keys.write(curve, frames, full[:, k], interpolation)

    def _report(self):
        metres = self.setup.cal.metres_per_bu
        counts = {side: len(self.solved[side]) for side in SIDES}
        frames = sorted({i for side in SIDES for i in self.solved[side]})
        if not frames:
            text = (msg(
                'No frame of {first}-{last} needed a re-clamp (tolerance {tolerance:.1f} mm).',
                first=self.frames[0], last=self.frames[-1], tolerance=self.tolerance * metres * 1000.0)) if self.frames else mark('No frames to re-clamp.')
            return [('INFO', text)]
        deepest, side, index = max((push, side, i) for side in SIDES for i, push in self.pushes[side].items())
        return [('INFO', msg(
            'Re-clamped {frames_count} frames: the left hand on {left_count}, the right hand on {right_count}. The '
            'deepest was {depth:.1f} mm ({side} hand, frame {frame}).',
            frames_count=len(frames), left_count=counts['L'], right_count=counts['R'], depth=deepest * metres * 1000.0,
            side=SIDE_NAMES[side], frame=self.frames[index]))]


# Remove --------------------------------------------------------------------------------------------------------

def remove_bake(context, rig=None):
    """Remove the bake from the scene's character and guitar (see the module notes). Returns messages."""
    scene = context.scene
    settings = scene.gtr
    owners = bake_owners(settings)
    check_layers(owners, keys.ROLES, BakeError)
    end_preview(settings, rig)
    with LayerWrite(scene, BakeError) as batch:
        kept = []
        for owner in owners:
            if ROOT_PARENT_PROP in owner:
                _remember_parent(owner, batch)
                restore_root_parent(owner)
            kept.extend(action.name for action in keys.remove_bake(owner, batch))
        diagnostics.remove(settings, batch)
        messages = [('INFO', msg('Removed the bake. Actions removed: {count}.', count=batch.removed_count()))]
        if kept:
            messages.append(('INFO', msg(
                'Kept the refine actions with your keys ({names}) with a fake user.',
                names=', '.join(dict.fromkeys(kept)))))
        batch.set(settings, 'bake_report', calibrate.format_messages(messages))
        scene.frame_set(scene.frame_current, subframe=scene.frame_subframe)
    return messages
