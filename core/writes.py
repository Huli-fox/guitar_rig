"""Stage a synchronous animation write. Old NLA tracks stay in place until playback and reporting succeed."""

from collections import Counter
from contextlib import ExitStack

import bpy
import numpy as np

from ..i18n import msg
from . import keys


def _clips(track):
    clips = []
    for strip in track.strips:
        action = strip.action
        refine = action is not None and action.get(keys.TAG) == keys.REFINE
        clips.append((strip.as_pointer(), action.session_uid if action else None, strip.frame_start,
                      strip.frame_end, strip.use_animated_time, strip.use_animated_influence, len(strip.modifiers),
                      tuple(len(curve.keyframe_points) for curve in strip.fcurves),
                      tuple(len(curve.keyframe_points) for curve in keys.fcurves(action)) if refine else None))
    return clips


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


def _restore_animation(data, action, slot, blend, extrapolation, influence, use_nla, active, selection):
    data.action = action
    if slot is not None:
        data.action_slot = slot
    data.action_blend_type = blend
    data.action_extrapolation = extrapolation
    data.action_influence = influence
    data.use_nla = use_nla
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
        self.retired = []
        self.removed_objects = []
        self.obsolete = set()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self._rollback()
            return False

        # Playback and the final frame change can run third-party handlers. Validate the whole
        # removal list again before crossing the irreversible Blender unlink boundary.
        try:
            for data, track, clips in self.retired:
                if _clips(track) != clips or data.use_tweak_mode:
                    raise self.error_type(msg('{owner}: NLA track "{track}" changed during playback. Check the '
                                              'strips and retry.', owner=data.id_data.name, track=track.name))
        except Exception:
            self._rollback()
            if self.scene is not None:
                self.scene.frame_set(self.scene.frame_current, subframe=self.scene.frame_subframe)
            raise

        for data, track, _ in self.retired:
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
            self.undo.callback(owner.animation_data_clear)
        else:
            selection = [(track, track.select) for track in data.nla_tracks]
            selection.extend((strip, strip.select) for track in data.nla_tracks for strip in track.strips)
            self.undo.callback(_restore_animation, data, data.action, getattr(data, 'action_slot', None),
                               data.action_blend_type, data.action_extrapolation, data.action_influence,
                               data.use_nla, data.nla_tracks.active, selection)
        return data

    def action(self, name):
        action = bpy.data.actions.new(name)
        self.created[action] = name
        return action

    def track(self, data, after=None):
        track = data.nla_tracks.new(prev=after)
        self.undo.callback(data.nla_tracks.remove, track)
        return track

    def retire(self, data, track, *, keep_actions=False):
        if not keep_actions:
            self.obsolete.update(strip.action for strip in track.strips)
        self.retired.append((data, track, _clips(track)))
        self.set(track, 'mute', True)

    def removed_count(self):
        """Count Actions that will lose their last user, not the number of retired strips."""
        uses = Counter(strip.action for _, track, _ in self.retired for strip in track.strips)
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
            self.undo.callback(container.groups.remove, curve.group)
        self.undo.callback(container.fcurves.remove, curve)
        return curve
