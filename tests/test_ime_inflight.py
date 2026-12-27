"""Exercise the optional Fcitx trace check without a display or input device."""
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    check = runpy.run_path(str(SCRIPTS / 'verify-switcher-ime-inflight.py'))['virtual_boundary']


def stage(keys, masks):
    counters = dict(virtual_keys_blocked=keys, virtual_modifiers_blocked=masks)
    return dict(metrics=dict(ime_gate=dict(counters=counters)))


class VirtualBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.keys = [dict(grab=8, time=3, key=42, state=1), dict(grab=8, time=4, key=42, state=0)]
        self.masks = [dict(grab=8, depressed=n, latched=0, locked=0, group=0) for n in (1, 0)]
        self.head = ('-> zwp_input_method_keyboard_grab_v2@8.key(1, 3, 42, 1)\n'
                     '-> zwp_input_method_keyboard_grab_v2@8.modifiers(1, 1, 0, 0, 0)\n'
                     '-> zwp_input_method_keyboard_grab_v2@8.key(2, 4, 42, 0)\n'
                     '-> zwp_input_method_keyboard_grab_v2@8.modifiers(2, 0, 0, 0, 0)\n'
                     '-> wl_keyboard@10.enter(3, wl_surface@4, array[0])\n')
        self.echo = ['<- zwp_virtual_keyboard_v1@12.' + item + '\n' for item in (
            'key, (3, 42, 1)', 'modifiers, (1, 0, 0, 0)', 'key, (4, 42, 0)', 'modifiers, (0, 0, 0, 0)')]
        self.tail = ('<- zwp_input_method_keyboard_grab_v2@8.release, ()\n'
                     '<- zwp_input_method_v2@4.grab_keyboard, (new id zwp_input_method_keyboard_grab_v2@9)\n'
                     '<- zwp_virtual_keyboard_v1@14.modifiers, (0, 0, 0, 0)\n'
                     '-> wl_keyboard@10.modifiers(4, 0, 0, 0, 0)\n')

    def verify(self, middle, *, counts=(7, 3)):
        return check(self.head + middle + self.tail, self.keys, self.masks, stage(5, 1), stage(*counts))

    def test_new_grab_can_publish_modifiers_after_old_echo(self):
        self.assertEqual(self.verify(''.join(self.echo)),
                         dict(old_keys=2, old_masks=2, delivered_during_old_echo=0))

    def test_later_reset_cannot_hide_reordered_or_missing_shift(self):
        a, b, c, d = self.echo
        for middle in (a + c + b + d, a + b + c, a + b + c + d.replace('@12', '@14')):
            with self.subTest(middle=middle), self.assertRaises(AssertionError):
                self.verify(middle)

    def test_old_echo_must_be_blocked_and_counted(self):
        for kind in ('key', 'keymap', 'modifiers'):
            with self.subTest(kind=kind), self.assertRaises(AssertionError):
                self.verify(''.join(self.echo) + f'-> wl_keyboard@10.{kind}(1)\n')
        for counts in ((6, 3), (7, 4)):
            with self.subTest(counts=counts), self.assertRaises(AssertionError):
                self.verify(''.join(self.echo), counts=counts)
