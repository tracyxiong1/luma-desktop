"""No GUI is required to replay the Launcher's first and repeated accessible grabs."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from validation_accessible_entry import check_accessible_entry


PREFIX = """wl_display@1.get_registry(new id wl_registry@2)
wl_registry@2.bind(5, "luma_shell_input_manager_v1", 6, new id [unknown]@7)
wl_registry@2.bind(24, "wl_seat", 9, new id [unknown]@17)
xdg_surface@44.get_toplevel(new id xdg_toplevel@45)
xdg_toplevel@45.set_title("Luma")
"""
# Exercise object-ID reuse after the exact role is destroyed and numbers beyond JS precision.
ROUNDS = [f"""xdg_surface@56.get_popup(new id xdg_popup@46, xdg_surface@44, xdg_positioner@55)
luma_shell_input_manager_v1@7.bind_accessible_popup(xdg_popup@46, wl_seat@17, 0, 1, 2097152, {i})
xdg_popup@46.grab(wl_seat@17, 0)
luma_shell_input_manager_v1@7.popup_context(xdg_popup@46, 2097152, {i})
xdg_popup@46.destroy()
""" for i in (1, 2, 3)]
TRACE = PREFIX + ''.join(ROUNDS)
OPENINGS = [dict(role=46, generation=1, invocation=2**53+i, context=2**53+i) for i in (1, 2, 3)]


class AccessibleEntryTest(unittest.TestCase):
    def test_repeated_role_numbers_after_retirement_and_subsequent_physical_keys(self):
        trace = PREFIX + ROUNDS[0] + 'wl_keyboard@3.key(10, 0, 1, 1)\n' + ''.join(ROUNDS[1:])
        self.assertEqual(check_accessible_entry(trace, OPENINGS)['openings'], 3)

    def test_no_receipts_is_not_sufficient_to_prove_no_device_was_cached(self):
        for event in ('wl_pointer@6.enter', 'wl_pointer@6.button', 'wl_keyboard@3.key',
                      'wl_touch@19.down', 'zwp_tablet_tool_v2@27.down', 'luma_shell_pointer_v1@28.input',
                      'luma_shell_keyboard_v1@9.input'):
            with self.subTest(event=event), self.assertRaisesRegex(ValueError, 'cached'):
                check_accessible_entry(PREFIX + event + '(10)\n' + ''.join(ROUNDS), OPENINGS)

    def test_reject_incomplete_or_mismatched_wire(self):
        for old, new in [('wl_display@1.', ''), ('xdg_surface@44,', 'xdg_surface@43,'),
                         ('@7.bind_accessible', '@8.bind_accessible'), ('@7.popup_context', '@8.popup_context'),
                         ('popup_context(xdg_popup@46', 'popup_context(xdg_popup@47'),
                         ('grab(wl_seat@17, 0)', 'grab(wl_seat@17, 3)'), ('wl_seat@17, 0,', 'wl_seat@18, 0,'),
                         ('xdg_popup@46.destroy()', ''), ('2097152, 1)', '4294967296, 1)'),
                         ('0, 1, 2097152, 2', '0, 2, 2097152, 2')]:
            with self.subTest(old=old, new=new), self.assertRaises(ValueError):
                check_accessible_entry(TRACE.replace(old, new, 1), OPENINGS)

    def test_reject_duplicate_bindings_contexts_and_out_of_order_events(self):
        lines = ROUNDS[0].splitlines()
        with self.assertRaises(ValueError):
            check_accessible_entry(TRACE + 'xdg_popup@46.destroy()\n', OPENINGS)
        for extra in ('wl_seat@17.release()', 'xdg_surface@44.destroy()', lines[1], lines[2], lines[3],
                      'luma_shell_input_manager_v1@7.bind_popup(xdg_popup@46, wl_seat@17)'):
            trace = PREFIX + '\n'.join([*lines[:2], extra, *lines[2:]]) + '\n' + ''.join(ROUNDS[1:])
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                check_accessible_entry(trace, OPENINGS)
        for order in ((1, 0, 2, 3, 4), (0, 1, 3, 2, 4), (0, 1, 2, 4, 3)):
            trace = PREFIX + '\n'.join(lines[i] for i in order) + '\n' + ''.join(ROUNDS[1:])
            with self.subTest(order=order), self.assertRaises(ValueError):
                check_accessible_entry(trace, OPENINGS)

    def test_reject_disagreement_with_core_or_replayed_identity(self):
        for key in ('role', 'generation', 'invocation', 'context'):
            expected = [dict(row) for row in OPENINGS]
            expected[1][key] += 1
            with self.subTest(key=key), self.assertRaises(ValueError):
                check_accessible_entry(TRACE, expected)
        with self.assertRaises(ValueError):
            check_accessible_entry(PREFIX + ROUNDS[0] * 3, OPENINGS[:1] * 3)
