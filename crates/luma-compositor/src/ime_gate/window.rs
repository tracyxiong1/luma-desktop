//! Track the physical Terminal shortcut through direct and Fcitx delivery.
//! No synthetic input can produce a Shell receipt or a new host gesture.
use super::{
    KeyEvent, KeyState, KeyboardFocus, Keycode, Luma, ModifiersState, ObjectId, Resource, Serial,
    WAIT_LIMIT,
};
use crate::{
    shell_gestures::{EdgePhase, GestureEdge, GestureKind},
    shell_input::InputOrigin,
};
use smithay::{
    input::keyboard::KeysymHandle, reexports::wayland_server::protocol::wl_surface::WlSurface,
};
use std::time::{Duration, Instant};

type Gesture = GestureEdge<InputOrigin>;

struct Edge {
    time: u32,
    gesture: Gesture,
    delivered: Option<(u32, Instant)>,
}

// One chord per field, at most three presses and their releases.
pub(super) struct WindowKey {
    // Direct keys are already attributed at the surface. A virtual reply
    // additionally needs the same non-sensitive, non-composing text field.
    pub(super) field: Option<ObjectId>,
    surface: ObjectId,
    edges: Vec<Edge>,
    command: Option<usize>,
}

fn window_command(mods: &ModifiersState) -> bool {
    !mods.alt
        && !mods.iso_level3_shift
        && !mods.iso_level5_shift
        && matches!(
            (mods.logo, mods.ctrl, mods.shift),
            (true, false, false) | (false, true, true)
        )
}

impl WindowKey {
    fn push(&mut self, time: u32, gesture: Gesture, command: bool) -> bool {
        if gesture.kind() != GestureKind::Key
            || gesture.id().is_none()
            || gesture.origin().is_none()
        {
            return false;
        }
        match gesture.phase() {
            EdgePhase::Press => {
                if self.command.is_some()
                    || self.edges.len() >= 3
                    || self.edges.last().is_some_and(|e| {
                        e.gesture.entry_order().checked_add(1) != Some(gesture.entry_order())
                    })
                    || self.edges.iter().any(|e| {
                        e.gesture.phase() != EdgePhase::Press
                            || e.gesture.origin() != gesture.origin()
                    })
                {
                    self.edges.clear();
                    self.command = None;
                }
                if command {
                    self.command = Some(self.edges.len());
                }
            }
            EdgePhase::Release => {
                if self.edges.len() >= 6
                    || !self.edges.iter().any(|e| {
                        e.gesture.phase() == EdgePhase::Press
                            && e.gesture.id() == gesture.id()
                            && e.gesture.origin() == gesture.origin()
                    })
                {
                    return false;
                }
            }
            _ => return false,
        }
        self.edges.push(Edge {
            time,
            gesture,
            delivered: None,
        });
        true
    }

    // The IME may consume a modifier. Once a later reply arrives, never
    // match an earlier input or accept a second reply to the same input.
    fn delivered(
        &mut self,
        time: u32,
        key: Keycode,
        state: KeyState,
        serial: u32,
        now: Instant,
    ) -> Option<Gesture> {
        let code = key.raw().checked_sub(8)?;
        let start = self
            .edges
            .iter()
            .rposition(|e| e.delivered.is_some())
            .map_or(0, |i| i + 1);
        let index = start
            + self.edges[start..].iter().position(|e| {
                e.time == time
                    && e.gesture.code() == code
                    && (e.gesture.phase() == EdgePhase::Press) == (state == KeyState::Pressed)
            })?;
        self.edges[index].delivered = Some((serial, now));
        (Some(index) == self.command).then_some(self.edges[index].gesture)
    }

    fn accepts(&self, command: Gesture, serial: u32, last: u64, started: Instant) -> bool {
        let Some(index) = self.command else {
            return false;
        };
        let batch = &self.edges[index..];
        if batch[0].gesture != command
            || batch[0].delivered.is_none()
            || self
                .edges
                .last()
                .is_none_or(|e| e.gesture.entry_order() != last)
            || command.entry_order().checked_add((batch.len() - 1) as u64) != Some(last)
        {
            return false;
        }
        // GTK can use the last release in a batch. Both halves of a
        // modifier must have reached the app. Time the release itself,
        // independent of how long mapping the new window takes.
        batch.iter().any(|e| {
            e.delivered.is_some_and(|(reply, at)| {
                reply == serial
                    && at.saturating_duration_since(started) < WAIT_LIMIT
                    && (e.gesture.id() == command.id()
                        || (at.saturating_duration_since(started) < Duration::from_millis(250)
                            && self.edges[..index].iter().any(|m| {
                                m.delivered.is_some() && m.gesture.id() == e.gesture.id()
                            })))
            })
        })
    }
}

impl Luma {
    pub(super) fn observe_window_key(
        &mut self,
        focus: Option<KeyboardFocus>,
        ime_grab: bool,
        event: KeyEvent,
        mods: &ModifiersState,
        keysym: &KeysymHandle<'_>,
    ) {
        let pending = &mut self.ime_gate.window_key;
        let (Some(focus), Some(gesture)) = (focus, event.gesture) else {
            *pending = None;
            return;
        };
        let field = if ime_grab {
            let Some(field) = self.remote_text_input.ordinary_field() else {
                *pending = None;
                return;
            };
            Some(field)
        } else {
            None
        };
        let surface = focus.surface().id();
        let mut command = false;
        if event.state == KeyState::Pressed {
            let modifier = matches!(gesture.code(), 29 | 97 | 42 | 54 | 125 | 126);
            command = window_command(mods)
                && keysym
                    .raw_latin_sym_or_raw_current_sym()
                    .and_then(|s| s.key_char())
                    == Some('n');
            if !(modifier || command) || !focus.wayland_app_matches(|id| id == "org.luma.Terminal")
            {
                *pending = None;
                return;
            }
            if pending
                .as_ref()
                .is_none_or(|w| w.surface != surface || w.field.as_ref() != field)
            {
                *pending = Some(WindowKey {
                    field: field.cloned(),
                    surface: surface.clone(),
                    edges: Vec::with_capacity(6),
                    command: None,
                });
            }
        }
        let origin = self.capture_shell_input_origin();
        if let Some(key) = self.ime_gate.window_key.as_mut() {
            if key.field.as_ref() != field
                || key.surface != surface
                || event.origin != origin
                || event.code.raw().checked_sub(8) != Some(gesture.code())
                || (event.state == KeyState::Pressed) != (gesture.phase() == EdgePhase::Press)
                || self.shell_input.gesture_started(gesture, origin).is_none()
                || !key.push(event.time, gesture, command)
            {
                self.ime_gate.window_key = None;
            }
        }
    }

    // Only direct delivery of the exact captured press can start the
    // command. Releases update the batch without creating another grant.
    pub(crate) fn direct_window_key(
        &mut self,
        surface: &WlSurface,
        edge: Gesture,
        serial: u32,
    ) -> bool {
        let Some(key) = self.ime_gate.window_key.as_mut() else {
            return false;
        };
        if key.field.is_some() || key.surface != surface.id() {
            return false;
        }
        let Some(last) = key
            .edges
            .last_mut()
            .filter(|e| e.gesture == edge && e.delivered.is_none())
        else {
            return false;
        };
        last.delivered = Some((serial, Instant::now()));
        key.command == Some(key.edges.len() - 1)
    }

    // Replies allowed solely for a retiring text field cannot activate a window.
    pub(crate) fn begin_window_key_reply(&mut self, allowed: bool, time: Option<u32>) {
        self.ime_gate.reply_time = time.filter(|_| {
            allowed
                && self
                    .ime_gate
                    .window_key
                    .as_ref()
                    .is_some_and(|w| w.field.is_some())
                && self.ime_owns_focused_keyboard()
        });
    }

    // Called after delivery to a live keyboard. The seat lock is still held.
    pub(crate) fn delivered_window_key(
        &mut self,
        surface: &WlSurface,
        key: Keycode,
        state: KeyState,
        serial: Serial,
    ) {
        let Some(time) = self.ime_gate.reply_time.take() else {
            return;
        };
        let Some(pending) = self.ime_gate.window_key.as_mut() else {
            return;
        };
        if pending.surface != surface.id()
            || pending.field.is_none()
            || self.remote_text_input.ordinary_field() != pending.field.as_ref()
        {
            self.ime_gate.window_key = None;
            return;
        }
        let Some(edge) = pending.delivered(time, key, state, serial.into(), Instant::now()) else {
            return;
        };
        let Some(client) = surface.client() else {
            return;
        };
        let Some(started) = self
            .shell_input
            .gesture_started(edge, self.capture_shell_input_origin())
        else {
            return;
        };
        if started.elapsed() < WAIT_LIMIT {
            self.note_client_activation_input(
                surface,
                client.id(),
                edge,
                started,
                serial.into(),
                true,
            );
        }
    }

    pub(crate) fn terminal_key_matches(&self, edge: Gesture, serial: u32) -> bool {
        let Some(started) = self
            .shell_input
            .gesture_started(edge, self.capture_shell_input_origin())
        else {
            return false;
        };
        self.ime_gate.window_key.as_ref().is_some_and(|key| {
            key.accepts(edge, serial, self.shell_input.last_order(), started)
                && key.field.as_ref().is_none_or(|field| {
                    self.remote_text_input.ordinary_field() == Some(field)
                        && self.ime_owns_focused_keyboard()
                })
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        remote_input::InputSource, shell_identity::ShellRegistration, shell_input::ShellInput,
    };

    fn origin(generation: u64) -> InputOrigin {
        InputOrigin {
            source: InputSource::Native,
            shell: ShellRegistration {
                peer_id: 1,
                pid: 42,
                generation,
            },
        }
    }

    fn chord() -> WindowKey {
        WindowKey {
            field: Some(ObjectId::null()),
            surface: ObjectId::null(),
            edges: Vec::new(),
            command: None,
        }
    }

    fn key(input: &mut ShellInput, code: u32, press: bool) -> Gesture {
        input
            .observe(Some(origin(1)), GestureKind::Key, code, press)
            .unwrap()
    }

    #[test]
    fn exact_terminal_modifiers_only() {
        for mask in 0u8..64 {
            let mods = ModifiersState {
                logo: mask & 1 != 0,
                ctrl: mask & 2 != 0,
                shift: mask & 4 != 0,
                alt: mask & 8 != 0,
                iso_level3_shift: mask & 16 != 0,
                iso_level5_shift: mask & 32 != 0,
                ..Default::default()
            };
            assert_eq!(window_command(&mods), matches!(mask, 1 | 6));
        }
    }

    #[test]
    fn gtk_can_use_a_paired_modifier_release_in_either_order() {
        for keys in [
            &[125, 49, 49, 125][..],
            &[126, 49, 126, 49],
            &[29, 42, 49, 42, 29, 49],
            &[54, 97, 49, 49, 97, 54],
        ] {
            let mut input = ShellInput::default();
            let mut batch = chord();
            let started = Instant::now();
            let mut command = None;
            for (i, &code) in keys.iter().enumerate() {
                let down = i < keys.len() / 2;
                let edge = key(&mut input, code, down);
                let n = code == 49 && down;
                assert!(batch.push(17, edge, n));
                let state = if down {
                    KeyState::Pressed
                } else {
                    KeyState::Released
                };
                let delivered = batch.delivered(
                    17,
                    (code + 8).into(),
                    state,
                    i as u32,
                    started + Duration::from_millis(20),
                );
                assert_eq!(delivered, n.then_some(edge));
                command = command.or(delivered);
            }
            let command = command.unwrap();
            for i in 0..keys.len() {
                assert_eq!(
                    batch.accepts(command, i as u32, input.last_order(), started),
                    i >= keys.len() / 2 - 1
                );
            }
            // A later press, even if not forwarded, cancels a pending request.
            key(&mut input, 30, true);
            assert!(!batch.accepts(
                command,
                (keys.len() - 1) as u32,
                input.last_order(),
                started
            ));
        }
    }

    #[test]
    fn ime_delivery_must_match_the_original_key_once() {
        let mut input = ShellInput::default();
        let mut batch = chord();
        let start = Instant::now();
        assert!(batch.push(10, key(&mut input, 125, true), false));
        // A non-US layout can bind N to a different physical position.
        let n = key(&mut input, 38, true);
        assert!(batch.push(11, n, true));
        assert!(batch.push(12, key(&mut input, 125, false), false));
        let code = (38u32 + 8).into();
        for (time, key, state) in [
            (10, code, KeyState::Pressed),
            (11, 57u32.into(), KeyState::Pressed),
            (11, code, KeyState::Released),
        ] {
            assert_eq!(batch.delivered(time, key, state, 31, start), None);
        }
        assert!(!batch.accepts(n, 31, input.last_order(), start));
        assert_eq!(
            batch.delivered(11, code, KeyState::Pressed, 32, start),
            Some(n)
        );
        assert_eq!(
            batch.delivered(11, code, KeyState::Pressed, 33, start),
            None
        );
        // A skipped modifier press cannot be filled in after the command.
        batch.delivered(10, 133u32.into(), KeyState::Pressed, 34, start);
        batch.delivered(12, 133u32.into(), KeyState::Released, 35, start);
        for serial in 31..=35 {
            assert_eq!(
                batch.accepts(n, serial, input.last_order(), start),
                serial == 32
            );
        }
        assert!(input.gesture_started(n, Some(origin(2))).is_none());
        input.revoke();
        assert!(input.gesture_started(n, Some(origin(1))).is_none());
    }

    #[test]
    fn modifier_deadline_uses_delivery_time_and_unrelated_input_cancels() {
        for ms in [20, 250, 300] {
            let mut input = ShellInput::default();
            let mut batch = chord();
            let start = Instant::now();
            let modifier = key(&mut input, 125, true);
            assert!(batch.push(100, modifier, false));
            let n = key(&mut input, 49, true);
            assert!(batch.push(101, n, true));
            assert!(batch.push(102, key(&mut input, 125, false), false));
            batch.delivered(100, 133u32.into(), KeyState::Pressed, 11, start);
            batch.delivered(101, 57u32.into(), KeyState::Pressed, 12, start);
            batch.delivered(
                102,
                133u32.into(),
                KeyState::Released,
                13,
                start + Duration::from_millis(ms),
            );
            assert_eq!(batch.accepts(n, 13, input.last_order(), start), ms < 250);
            assert!(batch.accepts(n, 12, input.last_order(), start));
            assert!(!batch.push(103, key(&mut input, 49, true), true));
            assert!(!batch.push(104, key(&mut input, 42, false), false));
        }
    }
}
