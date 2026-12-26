//! Modifier snapshot for Shell pointer receipts while keyboard delivery is queued.
use super::{KeyState, Keycode, Luma, ModifiersState};
use smithay::input::keyboard::xkb;

impl Luma {
    pub(crate) fn pointer_modifier_state(&mut self) -> ModifiersState {
        let Some(keyboard) = self.seat.get_keyboard() else {
            return ModifiersState::default();
        };
        let current = keyboard.modifier_state();
        let Some(pending) = self.ime_gate.pending.as_ref() else {
            return current;
        };
        // A queued Ctrl release can leave XKB reporting Ctrl throughout a
        // Dock click. Neither deliver the queue early nor grant a modifier
        // to a screen-keyboard, suppressed or shortcut-only press.
        let origin = self.capture_shell_input_origin();
        let mut held = keyboard.pressed_keys();
        for event in &pending.keys {
            if event.state == KeyState::Pressed && event.origin.is_some() && event.origin == origin
            {
                held.insert(event.code);
            }
        }
        held.retain(|key| self.system_keys.physical_input_held(*key));
        keyboard.with_xkb_state(self, |context| {
            let guard = context.xkb().lock().unwrap();
            // SAFETY: the temporary XKB state is dropped inside this borrow.
            project(unsafe { guard.keymap() }, current, held.iter().copied())
        })
    }
}

fn project(
    map: &xkb::Keymap,
    current: ModifiersState,
    held: impl Iterator<Item = Keycode>,
) -> ModifiersState {
    let mods = current.serialized;
    let mut view = xkb::State::new(map);
    view.update_mask(0, 0, 0, 0, 0, mods.layout_effective);
    for key in held {
        view.update_key(key, xkb::KeyDirection::Down);
    }
    let depressed = view.serialize_mods(xkb::STATE_MODS_DEPRESSED);
    view.update_mask(
        depressed,
        mods.latched,
        mods.locked,
        0,
        0,
        mods.layout_effective,
    );
    let mut result = ModifiersState::default();
    result.update_with(&view);
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    fn keymap(options: &str) -> xkb::Keymap {
        xkb::Keymap::new_from_names(
            &xkb::Context::new(xkb::CONTEXT_NO_FLAGS),
            "evdev",
            "pc105",
            "de",
            "",
            Some(options.to_owned()),
            xkb::KEYMAP_COMPILE_NO_FLAGS,
        )
        .unwrap()
    }

    #[test]
    fn pending_release_keeps_the_other_side_and_the_seat_unchanged() {
        let map = keymap("");
        let mut seat = xkb::State::new(&map);
        seat.update_key(Keycode::new(37), xkb::KeyDirection::Down);
        let mut current = ModifiersState::default();
        current.update_with(&seat);
        for (keys, ctrl, shift) in [
            (&[65][..], false, false), // Ctrl up queued, Space still down.
            (&[105, 65], true, false),
            (&[37, 62], true, true),
            (&[105, 50], true, true),
            (&[50, 62], false, true),
            (&[108], false, false), // German AltGr.
        ] {
            let view = project(&map, current, keys.iter().copied().map(Keycode::new));
            assert_eq!((view.ctrl, view.shift), (ctrl, shift));
        }
        assert!(seat.mod_name_is_active(xkb::MOD_NAME_CTRL, xkb::STATE_MODS_EFFECTIVE));
    }

    #[test]
    fn remapped_control_and_latched_shift_use_the_installed_keymap() {
        let map = keymap("ctrl:swapcaps");
        let mut state = ModifiersState::default();
        state.serialized.latched = 1 << map.mod_get_index(xkb::MOD_NAME_SHIFT);
        let view = project(&map, state, [Keycode::new(66)].into_iter());
        assert!(view.ctrl && view.shift);
        let view = project(&map, state, [Keycode::new(37)].into_iter());
        assert!(!view.ctrl && view.shift);
    }
}
