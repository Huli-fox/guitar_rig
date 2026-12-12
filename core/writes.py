"""Stage a synchronous animation write. Old NLA tracks stay in place until playback and reporting succeed."""

from collections import Counter
from contextlib import ExitStack

import bpy
import numpy as np

from ..i18n import msg
from . import keys


def _clip_identity(strip):
    return strip.as_pointer(), strip.action.session_uid if strip.action is not None else None


def _track_state(data, track):
    clips = []
    for strip in track.strips:
        action = strip.action
        role = action.get(keys.TAG) if action is not None else None
        counts = tuple(len(curve.keyframe_points) for curve in keys.fcurves(action)) if role == keys.REFINE else None
        clips.append((_clip_identity(strip), role, keys.strip_playback(strip), counts))
    return clips, track.mute, track.is_solo, track.lock, data.use_nla


def _find_track(data, pointer):
    return next((track for track in data.nla_tracks if track.as_pointer() == pointer), None)


def _clear_animation(owner, created):
    data = owner.animation_data
    if data is not None and not data.nla_tracks and not data.drivers and (data.action is None or data.action in created):
        owner.animation_data_clear()


def _remove_empty_group(container, name):
    group = container.groups.get(name)
    if group is not None and not group.channels:
        container.groups.remove(group)


def _restore_curve(curve, count, fields):
    points = curve.keyframe_points
    if len(points) != count:
        points.clear()
        points.add(count)
    for name, values in fields.items():
        points.foreach_set(name, values)
    curve.update()
    # update() recomputes auto handles. Restore the exact coordinates last.
    for name in ('handle_left', 'handle_right'):
        points.foreach_set(name, fields[name])


def _restore_animation(data, action, slot, blend, extrapolation, influence, active, selection):
    data.action = action
    if action is not None and keys.slotted():
        data.action_slot = slot
    data.action_blend_type = blend
    data.action_extrapolation = extrapolation
    data.action_influence = influence
    if active is not None:
        data.nla_tracks.active = active
    for item, selected in selection:
        item.select = selected


def _restore_property(owner, key, value):
    if value is not None:
        owner[key] = value
    elif key in owner:
        del owner[key]


class LayerWrite:
    """Keep the originals alive, not reconstructed copies. Only undo changes made by this write."""

    def __init__(self, scene=None, error_type=ValueError):
        self.scene = scene
        self.error_type = error_type
        self.undo = ExitStack()
        self.created = {}
        self.strips = {}
        self.moved_strips = []
        self.watched = {}
        self.retired = []
        self.removed_objects = []
        self.obsolete = set()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self._rollback()
            return False

        try:
            for pointer, (data, name, expected) in self.watched.items():
                track = _find_track(data, pointer)
                if track is None or data.use_tweak_mode or _track_state(data, track) != expected:
                    raise self.error_type(msg('{owner}: NLA track "{track}" changed during playback. Check the '
                                              'strips and retry.', owner=data.id_data.name, track=name))
        except Exception:
            self._rollback()
            if self.scene is not None:
                self.scene.frame_set(self.scene.frame_current, subframe=self.scene.frame_subframe)
            raise

        for data, track in self.retired:
            data.nla_tracks.remove(track)
        for obj in self.removed_objects:
            bpy.data.objects.remove(obj)
        for action in self.obsolete:
            if action.users == 0:
                bpy.data.actions.remove(action)
        for strip, name in self.moved_strips:
            strip.name = name
        for action, name in self.created.items():
            action.name = name
            if action in self.strips:
                self.strips[action].name = action.name
        self.undo.pop_all()

    def _rollback(self):
        try:
            self.undo.close()
        finally:
            for action in self.created:
                if action.users == 0:
                    bpy.data.actions.remove(action)

    def remember(self, owner, key):
        """Snapshot an ID property by value: replacing it can invalidate its RNA wrapper."""
        value = owner.get(key)
        if hasattr(value, 'to_dict'):
            value = value.to_dict()
        elif isinstance(value, list):
            value = list(value)
        self.undo.callback(_restore_property, owner, key, value)

    def set(self, owner, name, value):
        self.undo.callback(setattr, owner, name, getattr(owner, name))
        setattr(owner, name, value)

    def animation(self, owner):
        data = owner.animation_data
        if data is None:
            data = owner.animation_data_create()
            self.undo.callback(_clear_animation, owner, self.created)
        else:
            selection = [(track, track.select) for track in data.nla_tracks]
            selection.extend((strip, strip.select) for track in data.nla_tracks for strip in track.strips)
            self.undo.callback(_restore_animation, data, data.action, getattr(data, 'action_slot', None),
                               data.action_blend_type, data.action_extrapolation, data.action_influence,
                               data.nla_tracks.active, selection)
        return data

    def action(self, name):
        action = bpy.data.actions.new(name)
        self.created[action] = name
        return action

    def track(self, data, after=None):
        track = data.nla_tracks.new(prev=after)
        self.undo.callback(self._discard_track, data, track.as_pointer())
        return track

    def watch(self, data, track):
        """Check both outputs and originals after all frame-change handlers have run."""
        self.watched[track.as_pointer()] = data, track.name, _track_state(data, track)

    def _discard_track(self, data, pointer):
        """Undo our strips, not new strips or replacement Actions supplied by a playback handler."""
        track = _find_track(data, pointer)
        if track is None:
            return
        if pointer in self.watched:
            _, _, (clips, *_) = self.watched[pointer]
            owned = {identity for identity, *_ in clips}
            for strip in list(track.strips):
                if _clip_identity(strip) in owned:
                    track.strips.remove(strip)
            if track.strips:
                return
        data.nla_tracks.remove(track)

    def retire(self, data, track, *, keep_actions=False):
        if not keep_actions:
            self.obsolete.update(strip.action for strip in track.strips)
        self.retired.append((data, track))
        self.set(track, 'mute', True)
        self.watch(data, track)

    def removed_count(self):
        """Count Actions that will lose their last user, not the number of retired strips."""
        uses = Counter(strip.action for _, track in self.retired for strip in track.strips)
        return sum(action in self.obsolete and action.users == count for action, count in uses.items())

    def edit_curve(self, curve, resize=False):
        """Smooth only moves points. Re-clamp may insert keys or rebuild an incomplete channel."""
        points = curve.keyframe_points
        fields = {}
        for name in ('co', 'handle_left', 'handle_right'):
            fields[name] = np.empty(2 * len(points), dtype=np.float32)
        if resize:
            for name in ('interpolation', 'type', 'handle_left_type', 'handle_right_type', 'easing'):
                fields[name] = np.empty(len(points), dtype=np.int32)
            for name in ('back', 'amplitude', 'period'):
                fields[name] = np.empty(len(points), dtype=np.float32)
            for name in ('select_control_point', 'select_left_handle', 'select_right_handle'):
                fields[name] = np.empty(len(points), dtype=np.bool_)
        for name, values in fields.items():
            points.foreach_get(name, values)
        self.undo.callback(_restore_curve, curve, len(points), fields)
        return curve

    def add_curve(self, channels, path, index, group):
        container = channels.channelbag if channels.channelbag is not None else channels.action
        previous = container.groups.get(group)
        curve = channels.new(path, index, group)
        if previous is None and curve.group is not None:
            self.undo.callback(_remove_empty_group, container, curve.group.name)
        self.undo.callback(container.fcurves.remove, curve)
        return curve
