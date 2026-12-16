"""The hand model separates mapped measurements, MMD controls and pick markers."""

import unittest
from unittest.mock import patch

import rigs
from guitar_rig.core import bonemap, calibrate, hand


class HandTest(unittest.TestCase):
    def setUp(self):
        rigs.clear_scene()

    def test_rigify_measurement_is_not_a_control(self):
        obj = rigs.rigify()
        mapping = bonemap.guess(obj).mapping
        resolved = hand.resolve(obj.data.bones, mapping, 'L', hand.MMDNames(obj))
        self.assertEqual(resolved.wrist, 'ORG-hand.L')
        self.assertEqual(resolved.control, 'hand_fk.L')
        self.assertEqual(resolved.fingers['INDEX'].joints[0], 'ORG-f_index.01.L')
        self.assertEqual(resolved.prep_chains(), {})
        self.assertEqual(resolved.pick_points(), {})

    def test_mmd_controls_dont_fill_cleared_measurement_slots(self):
        obj = rigs.mmd()
        mapping = bonemap.guess(obj).mapping
        mapping['index_distal_L'] = ''
        resolved = hand.resolve(obj.data.bones, mapping, 'L', hand.MMDNames(obj))
        self.assertIsNone(resolved.fingers['INDEX'].tip)
        self.assertEqual(resolved.fingers['INDEX'].controls[-1], '左人指３')
        self.assertEqual(resolved.fingers['INDEX'].pick_tip.bone, '左人指先')
        self.assertEqual(tuple(resolved.prep_chains()), ('THUMB', 'INDEX', 'MIDDLE', 'RING', 'LITTLE'))
        self.assertEqual([tip.finger for tip in resolved.magnet_tips()], ['middle', 'ring'])
        cal = calibrate.compute(obj, mapping)
        self.assertEqual([tip.finger for tip in cal.fingertips if tip.side == 'L'], ['middle', 'ring'])

    def test_two_joint_thumb_and_missing_marker(self):
        obj = rigs.mmd(suffix=True)
        bones = obj.data.bones
        bones['親指０.R'].name = 'unused thumb joint'
        bones['親指先.R'].name = 'unused thumb tip'
        resolved = hand.resolve(bones, bonemap.guess(obj).mapping, 'R', hand.MMDNames(obj))
        self.assertEqual(resolved.prep_chains()['THUMB'], ['親指１.R', '親指２.R'])
        bone, point = resolved.pick_points()['THUMB']
        self.assertEqual(bone, '親指２.R')
        self.assertEqual(point, (0.0, bones[bone].length, 0.0))
        self.assertEqual(resolved.pick_points()['INDEX'], ('人指先.R', (0.0, 0.0, 0.0)))
        bones['親指１.R'].name = 'unused thumb base'
        resolved = hand.resolve(bones, bonemap.guess(obj).mapping, 'R', hand.MMDNames(obj))
        self.assertNotIn('THUMB', resolved.prep_chains())
        self.assertNotIn('THUMB', resolved.pick_points())

    def test_mmd_aliases_and_partial_chain(self):
        obj = rigs.mmd()
        bones = obj.data.bones
        bones['左小指２'].name = 'middle_pinky'
        with patch.object(bonemap, 'read_mmd_names', return_value={'middle_pinky': '左小指2'}):
            resolved = hand.resolve(bones, {}, 'L', hand.MMDNames(obj))
        self.assertEqual(resolved.prep_chains()['LITTLE'], ['左小指１', 'middle_pinky', '左小指３'])
        self.assertEqual(resolved.magnet_tips(), [])
