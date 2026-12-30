//! Deliver events accepted on the authenticated remote owner connection.
use serde::Deserialize;
use serde_json::Value;
use smithay::{
    backend::input::{
        AbsolutePositionEvent, Axis, AxisRelativeDirection, AxisSource, ButtonState, Device,
        DeviceCapability, Event, InputBackend, InputEvent, KeyState, KeyboardKeyEvent,
        PointerAxisEvent, PointerButtonEvent, PointerMotionAbsoluteEvent, UnusedEvent,
    },
    input::keyboard::{keysyms, xkb, Keycode, Keysym},
    utils::{Logical, Point},
};
use std::path::PathBuf;

use crate::{
    remote_input::{INPUT_CANCEL_KEY, POINTER_CANCEL_KEY, TERMINAL_KEY},
    Luma,
};

const MAX_EVENTS: usize = 64;
const SHIFT_KEYS: [u8; 2] = [50, 62];
const RIGHT_ALT: u8 = 108;

fn keycode(code: u8) -> Keycode {
    Keycode::new(u32::from(code))
}

fn rfb_keycodes() -> impl Iterator<Item = u8> {
    (8..=u8::MAX).filter(|code| !matches!(code, POINTER_CANCEL_KEY..=INPUT_CANCEL_KEY))
}

fn modifier_mask(keymap: &xkb::Keymap, name: &str) -> xkb::ModMask {
    1u32.checked_shl(keymap.mod_get_index(name)).unwrap_or(0)
}

struct RfbKeyPress {
    code: u8,
    modifiers: Vec<(u8, bool)>,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn secondary_input_is_bound_to_one_unlocked_generation() {
        use serde_json::json;
        let primary = json!({"kind":"keysym", "keysym":97, "pressed":true});
        let mut secondary = primary.clone();
        secondary["secondary_lock_generation"] = json!(0);
        let pointer =
            json!({"kind":"pointer", "x":100, "y":60, "mask":1, "secondary_lock_generation":0});
        let events = RemoteEvent::parse_batch(&json!([primary, secondary, pointer])).unwrap();
        assert!(events[0].allowed_on(true, 1));
        for event in &events[1..] {
            assert!(event.allowed_on(false, 0));
            assert!(!event.allowed_on(true, 0));
            assert!(!event.allowed_on(false, 1));
        }
        for invalid in [json!(null), json!(-1), json!("0"), json!(true)] {
            secondary["secondary_lock_generation"] = invalid;
            assert_eq!(
                RemoteEvent::parse_batch(&json!([primary, secondary])).err(),
                Some("invalid_remote_seat_event")
            );
        }
    }

    #[test]
    fn rfb_symbols_resolve_in_the_guest_layout() {
        let context = xkb::Context::new(xkb::CONTEXT_NO_FLAGS);
        let map = xkb::Keymap::new_from_names(
            &context,
            "evdev",
            "pc105",
            "de",
            "",
            Some(String::new()),
            xkb::KEYMAP_COMPILE_NO_FLAGS,
        )
        .unwrap();
        let mut state = xkb::State::new(&map);
        let resolve = |state: &xkb::State, symbol, held: &[u8]| {
            let press = rfb_key_press(state, &map, Keysym::new(symbol), |code| {
                held.contains(&code)
            })
            .unwrap();
            (press.code, press.modifiers)
        };

        assert_eq!(
            resolve(&state, keysyms::KEY_at, &[]),
            (24, vec![(108, true)])
        );
        assert_eq!(resolve(&state, keysyms::KEY_Z, &[50]), (29, vec![]));
        assert_eq!(
            resolve(&state, keysyms::KEY_z, &[50]),
            (29, vec![(50, false)])
        );
        assert_eq!(resolve(&state, keysyms::KEY_z, &[37, 50]), (29, vec![]));
        assert_eq!(resolve(&state, keysyms::KEY_Tab, &[50]), (23, vec![]));
        assert_eq!(
            resolve(&state, keysyms::KEY_ISO_Left_Tab, &[]),
            (23, vec![(50, true)])
        );

        // The preceding key release can still be queued. Use the lease's
        // state rather than the old depressed Shift reported by the seat.
        state.update_key(keycode(50), xkb::KeyDirection::Down);
        assert_eq!(resolve(&state, keysyms::KEY_z, &[]), (29, vec![]));
    }
}

impl RfbKeyPress {
    fn plain(code: u8) -> Self {
        Self {
            code,
            modifiers: Vec::new(),
        }
    }
}

fn rfb_key_press(
    seat_state: &xkb::State,
    keymap: &xkb::Keymap,
    wanted: Keysym,
    held: impl Fn(u8) -> bool,
) -> Option<RfbKeyPress> {
    let shift_mask = modifier_mask(keymap, xkb::MOD_NAME_SHIFT);
    let alt_key = keycode(RIGHT_ALT);
    let alt_gr_mask = if keymap
        .key_get_syms_by_level(alt_key, seat_state.key_get_layout(alt_key), 0)
        .contains(&Keysym::new(keysyms::KEY_ISO_Level3_Shift))
    {
        modifier_mask(keymap, xkb::MOD_NAME_ISO_LEVEL3_SHIFT)
    } else {
        0
    };
    // Preceding edges can still be queued by the IME or shortcut gate.
    let shift = SHIFT_KEYS.into_iter().any(&held);
    let alt_gr = alt_gr_mask != 0 && held(RIGHT_ALT);
    let locked = seat_state.serialize_mods(xkb::STATE_MODS_LOCKED);
    let latched = seat_state.serialize_mods(xkb::STATE_MODS_LATCHED);
    let other_mods =
        seat_state.serialize_mods(xkb::STATE_MODS_DEPRESSED) & !(shift_mask | alt_gr_mask);
    let layout = seat_state.serialize_layout(xkb::STATE_LAYOUT_EFFECTIVE);
    let mut preview = xkb::State::new(keymap);
    let mut lookup = |with_shift, with_alt_gr| {
        let depressed = other_mods
            | if with_shift { shift_mask } else { 0 }
            | if with_alt_gr { alt_gr_mask } else { 0 };
        preview.update_mask(depressed, latched, locked, 0, 0, layout);
        rfb_keycodes().find(|&code| preview.key_get_syms(keycode(code)).contains(&wanted))
    };

    if let Some(code) = lookup(shift, alt_gr) {
        return Some(RfbKeyPress::plain(code));
    }
    // RFB KeyEvent carries the resulting symbol, including the exact case,
    // even when the client did not send the modifier needed by this layout.
    let text = char::from_u32(xkb::keysym_to_utf32(wanted)).is_some_and(|ch| !ch.is_control());
    let shortcut =
        [37, 64, 105, 133, 134].into_iter().any(&held) || alt_gr_mask == 0 && held(RIGHT_ALT);
    if text || wanted.raw() == keysyms::KEY_ISO_Left_Tab {
        for (want_shift, want_alt_gr) in [(!shift, alt_gr), (shift, !alt_gr), (!shift, !alt_gr)] {
            if (want_alt_gr && alt_gr_mask == 0)
                || (shortcut && ((shift && !want_shift) || (alt_gr && !want_alt_gr)))
            {
                continue;
            }
            let Some(code) = lookup(want_shift, want_alt_gr) else {
                continue;
            };
            let mut modifiers = Vec::new();
            if want_shift != shift {
                if want_shift {
                    modifiers.push((SHIFT_KEYS[0], true));
                } else {
                    modifiers.extend(
                        SHIFT_KEYS
                            .into_iter()
                            .filter(|&key| held(key))
                            .map(|key| (key, false)),
                    );
                }
            }
            if want_alt_gr != alt_gr {
                modifiers.push((RIGHT_ALT, want_alt_gr));
            }
            return Some(RfbKeyPress { code, modifiers });
        }
    }

    // A normalized Tab can still mean the physical Tab key while Shift is
    // held and XKB reports ISO_Left_Tab. Keep the existing shortcut path.
    rfb_keycodes()
        .find(|&code| {
            let key = keycode(code);
            let group = seat_state.key_get_layout(key);
            keymap
                .key_get_syms_by_level(key, group, 0)
                .contains(&wanted)
        })
        .map(RfbKeyPress::plain)
}

#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum RemoteEvent {
    Key {
        keycode: u8,
        pressed: bool,
    },
    Keysym {
        keysym: u32,
        pressed: bool,
        #[serde(default, deserialize_with = "secondary_generation")]
        secondary_lock_generation: Option<u64>,
    },
    Pointer {
        x: u16,
        y: u16,
        mask: u8,
        #[serde(default, deserialize_with = "secondary_generation")]
        secondary_lock_generation: Option<u64>,
    },
    Scroll {
        x: u16,
        y: u16,
        dx: i16,
        dy: i16,
    },
}

// Only an omitted field denotes the primary viewer. Explicit null is invalid.
fn secondary_generation<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<u64>, D::Error> {
    u64::deserialize(d).map(Some)
}

impl RemoteEvent {
    fn allowed_on(&self, locked: bool, generation: u64) -> bool {
        match self {
            Self::Keysym {
                secondary_lock_generation: Some(expected),
                ..
            }
            | Self::Pointer {
                secondary_lock_generation: Some(expected),
                ..
            } => !locked && generation == *expected,
            _ => true,
        }
    }

    pub(crate) fn parse_batch(value: &Value) -> Result<Vec<Self>, &'static str> {
        let values = value
            .as_array()
            .filter(|values| (1..=MAX_EVENTS).contains(&values.len()))
            .ok_or("invalid_remote_seat_batch")?;
        // Validate the entire batch before forwarding its first event.
        let events: Vec<RemoteEvent> = values
            .iter()
            .map(RemoteEvent::deserialize)
            .collect::<Result<_, _>>()
            .map_err(|_| "invalid_remote_seat_event")?;
        if events.iter().any(|event| match event {
            RemoteEvent::Key { keycode, .. } => *keycode < 8 || u32::from(*keycode) == TERMINAL_KEY,
            RemoteEvent::Keysym { keysym, .. } => *keysym == keysyms::KEY_F23,
            RemoteEvent::Pointer { .. } | RemoteEvent::Scroll { .. } => false,
        }) {
            return Err("invalid_remote_seat_keycode");
        }
        if events.iter().any(|event| {
            matches!(event, RemoteEvent::Scroll { dx, dy, .. }
            if (*dx == 0 && *dy == 0) || dx.unsigned_abs() > 800 || dy.unsigned_abs() > 800)
        }) {
            return Err("invalid_remote_seat_event");
        }
        Ok(events)
    }
}

#[derive(PartialEq, Eq, Hash)]
struct RemoteDevice;

impl Device for RemoteDevice {
    fn id(&self) -> String {
        "remote".into()
    }

    fn name(&self) -> String {
        "Luma remote keyboard and pointer".into()
    }

    fn has_capability(&self, capability: DeviceCapability) -> bool {
        matches!(
            capability,
            DeviceCapability::Keyboard | DeviceCapability::Pointer
        )
    }

    fn usb_id(&self) -> Option<(u32, u32)> {
        None
    }

    fn syspath(&self) -> Option<PathBuf> {
        None
    }
}

struct Timed<T> {
    at: u64,
    data: T,
}

struct RemoteBackend;

impl InputBackend for RemoteBackend {
    type Device = RemoteDevice;
    type KeyboardKeyEvent = Timed<(Keycode, KeyState, u32)>;
    type PointerAxisEvent = Timed<(f64, f64, AxisSource)>;
    type PointerButtonEvent = Timed<(u32, ButtonState)>;
    type PointerMotionEvent = UnusedEvent;
    type PointerMotionAbsoluteEvent = Timed<(u16, u16)>;
    type GestureSwipeBeginEvent = UnusedEvent;
    type GestureSwipeUpdateEvent = UnusedEvent;
    type GestureSwipeEndEvent = UnusedEvent;
    type GesturePinchBeginEvent = UnusedEvent;
    type GesturePinchUpdateEvent = UnusedEvent;
    type GesturePinchEndEvent = UnusedEvent;
    type GestureHoldBeginEvent = UnusedEvent;
    type GestureHoldEndEvent = UnusedEvent;
    type TouchDownEvent = UnusedEvent;
    type TouchUpEvent = UnusedEvent;
    type TouchMotionEvent = UnusedEvent;
    type TouchCancelEvent = UnusedEvent;
    type TouchFrameEvent = UnusedEvent;
    type TabletToolAxisEvent = UnusedEvent;
    type TabletToolProximityEvent = UnusedEvent;
    type TabletToolTipEvent = UnusedEvent;
    type TabletToolButtonEvent = UnusedEvent;
    type SwitchToggleEvent = UnusedEvent;
    type SpecialEvent = UnusedEvent;
}

impl<T> Event<RemoteBackend> for Timed<T> {
    fn time(&self) -> u64 {
        self.at
    }

    fn device(&self) -> RemoteDevice {
        RemoteDevice
    }
}

impl KeyboardKeyEvent<RemoteBackend> for Timed<(Keycode, KeyState, u32)> {
    fn key_code(&self) -> Keycode {
        self.data.0
    }

    fn state(&self) -> KeyState {
        self.data.1
    }

    fn count(&self) -> u32 {
        self.data.2
    }
}

impl AbsolutePositionEvent<RemoteBackend> for Timed<(u16, u16)> {
    fn x(&self) -> f64 {
        f64::from(self.data.0)
    }

    fn y(&self) -> f64 {
        f64::from(self.data.1)
    }

    fn x_transformed(&self, _width: i32) -> f64 {
        self.x()
    }

    fn y_transformed(&self, _height: i32) -> f64 {
        self.y()
    }
}

impl PointerMotionAbsoluteEvent<RemoteBackend> for Timed<(u16, u16)> {}

impl PointerButtonEvent<RemoteBackend> for Timed<(u32, ButtonState)> {
    fn button_code(&self) -> u32 {
        self.data.0
    }

    fn state(&self) -> ButtonState {
        self.data.1
    }
}

impl PointerAxisEvent<RemoteBackend> for Timed<(f64, f64, AxisSource)> {
    fn amount(&self, axis: Axis) -> Option<f64> {
        let delta = match axis {
            Axis::Horizontal => self.data.0,
            Axis::Vertical => self.data.1,
        };
        (self.source() == AxisSource::Finger && delta != 0.0).then_some(delta)
    }

    fn amount_v120(&self, axis: Axis) -> Option<f64> {
        let ticks = match axis {
            Axis::Horizontal => self.data.0,
            Axis::Vertical => self.data.1,
        };
        (self.source() == AxisSource::Wheel && ticks != 0.0).then_some(ticks)
    }

    fn source(&self) -> AxisSource {
        self.data.2
    }

    fn relative_direction(&self, _axis: Axis) -> AxisRelativeDirection {
        AxisRelativeDirection::Identical
    }
}

impl Luma {
    pub(crate) fn deliver_remote_seat_events(&mut self, value: &Value) -> Result<(), &'static str> {
        if !self.remote_input.uses_control_events() {
            return Err("remote_seat_input_disabled");
        }
        let events = RemoteEvent::parse_batch(value)?;
        for event in events {
            // A preceding event in this same batch can lock the session. The
            // primary viewer remains available to operate the locker.
            if !event.allowed_on(self.session_locked(), self.session_lock.generation) {
                continue;
            }
            if !matches!(&event, RemoteEvent::Pointer { .. }) {
                self.retain_held_click(None);
            }
            let at = self.start_time.elapsed().as_micros() as u64;
            match event {
                RemoteEvent::Key { keycode, pressed } => {
                    self.deliver_remote_key(keycode, pressed, at);
                }
                RemoteEvent::Keysym {
                    keysym,
                    pressed,
                    secondary_lock_generation,
                } => {
                    self.deliver_remote_keysym(
                        keysym,
                        pressed,
                        at,
                        secondary_lock_generation.is_some(),
                    );
                }
                RemoteEvent::Scroll { x, y, dx, dy } => {
                    let Some(position) = self.host_to_logical((f64::from(x), f64::from(y)).into())
                    else {
                        continue;
                    };
                    // Start every gesture with a hit test: a popup may have
                    // opened under an unmoved cursor. During delivery, avoid
                    // synthesizing hover traffic for every scroll sample.
                    let stationary = self.scrolling.continuing_remote_scroll()
                        && self.scroll_pointer_unchanged(position);
                    if !stationary {
                        self.process_input_event::<RemoteBackend>(
                            InputEvent::PointerMotionAbsolute {
                                event: Timed { at, data: (x, y) },
                            },
                            1.0,
                        );
                    }
                    let scale = self
                        .output_at(position)
                        .map_or(1.0, |output| output.current_scale().fractional_scale());
                    // Browser deltas are logical pixels in sixteenths, independent of output scale.
                    self.process_input_event::<RemoteBackend>(
                        InputEvent::PointerAxis {
                            event: Timed {
                                at,
                                data: (
                                    f64::from(dx) / 16.0,
                                    f64::from(dy) / 16.0,
                                    AxisSource::Finger,
                                ),
                            },
                        },
                        scale,
                    );
                    self.schedule_remote_scroll_stop();
                }
                RemoteEvent::Pointer {
                    x,
                    y,
                    mask,
                    secondary_lock_generation,
                } => {
                    self.deliver_remote_pointer(x, y, mask, at, secondary_lock_generation.is_some())
                }
            }
        }
        Ok(())
    }

    fn deliver_remote_key(&mut self, keycode: u8, pressed: bool, at: u64) {
        let code = Keycode::new(u32::from(keycode));
        let keys = self.seat.get_keyboard().unwrap().pressed_keys();
        let count = keys.len() - usize::from(keys.contains(&code)) + usize::from(pressed);
        let state = if pressed {
            KeyState::Pressed
        } else {
            KeyState::Released
        };
        self.process_input_event::<RemoteBackend>(
            InputEvent::Keyboard {
                event: Timed {
                    at,
                    data: (code, state, count as u32),
                },
            },
            1.0,
        );
    }

    fn deliver_remote_keysym(&mut self, symbol: u32, pressed: bool, at: u64, secondary: bool) {
        // These private browser cleanup markers are layout independent.
        let cleanup_code = match symbol {
            keysyms::KEY_F22 => Some(POINTER_CANCEL_KEY),
            keysyms::KEY_F24 => Some(INPUT_CANCEL_KEY),
            _ => None,
        };
        if let Some(code) = cleanup_code {
            self.deliver_remote_key(code, pressed, at);
            return;
        }

        let tracked = self.remote_input.control_keycodes();
        if !pressed {
            // The modifier state may have changed between the two edges.
            if let Some((code, _)) = tracked.remove(&symbol) {
                self.deliver_remote_key(code, false, at);
            }
            return;
        }
        if symbol == 0 || tracked.contains_key(&symbol) {
            return;
        }

        let held: Vec<_> = tracked.values().map(|&(code, _)| code).collect();
        let keyboard = self.seat.get_keyboard().unwrap();
        let press = keyboard.with_xkb_state(self, |context| {
            let xkb = context.xkb().lock().unwrap();
            // Borrow while the XKB lock and callback's keyboard state are live.
            let (state, keymap) = unsafe { (xkb.state(), xkb.keymap()) };
            rfb_key_press(state, keymap, Keysym::new(symbol), |code| {
                held.contains(&code)
            })
        });
        let Some(press) = press.filter(|press| !held.contains(&press.code)) else {
            return;
        };
        self.remote_input
            .control_keycodes()
            .insert(symbol, (press.code, secondary));

        // Restore the client's modifier state before its next key. Route all
        // edges in order through the same shortcut and IME gates as other keys.
        for &(code, down) in &press.modifiers {
            self.deliver_remote_key(code, down, at);
        }
        self.deliver_remote_key(press.code, true, at);
        for &(code, down) in press.modifiers.iter().rev() {
            self.deliver_remote_key(code, !down, at);
        }
    }

    fn scroll_pointer_unchanged(&self, position: Point<f64, Logical>) -> bool {
        self.cursor.inside
            && self.pressed_pointer_buttons.is_empty()
            && self.seat.get_pointer().is_some_and(|pointer| {
                pointer.current_location() == position
                    && self
                        .surface_under(position)
                        .is_some_and(|(focus, _)| pointer.current_focus().as_ref() == Some(&focus))
            })
    }

    fn deliver_remote_pointer(&mut self, x: u16, y: u16, mask: u8, at: u64, secondary: bool) {
        self.finish_remote_scroll();
        let previous = self.remote_input.set_control_pointer_mask(mask, secondary);
        let position = self.host_to_logical((f64::from(x), f64::from(y)).into());
        let inside = position.is_some();
        // RFB repeats the pointer coordinates with every button transition.
        // A stationary release must not synthesize a drag inside the click.
        let stationary_release = previous == 1
            && mask == 0
            && inside
            && self.cursor.inside
            && self
                .seat
                .get_pointer()
                .is_some_and(|p| Some(p.current_location()) == position);
        self.retain_held_click(if stationary_release { position } else { None });
        // Wheel releases carry no Wayland axis or button event. Each press
        // still refreshes focus, including when a menu opened under the cursor.
        const WHEEL_BITS: u8 = 8 | 16 | 32 | 64;
        let stationary_wheel_release = mask == 0
            && previous != 0
            && previous & !WHEEL_BITS == 0
            && position.is_some_and(|point| self.scroll_pointer_unchanged(point));
        if !stationary_release && !stationary_wheel_release {
            self.process_input_event::<RemoteBackend>(
                InputEvent::PointerMotionAbsolute {
                    event: Timed { at, data: (x, y) },
                },
                1.0,
            );
        }
        for (bit, code) in [(1, 0x110), (2, 0x112), (4, 0x111), (128, 0x116)] {
            if (previous ^ mask) & bit == 0 {
                continue;
            }
            let state = if mask & bit == 0 {
                ButtonState::Released
            } else if inside {
                ButtonState::Pressed
            } else {
                continue;
            };
            self.process_input_event::<RemoteBackend>(
                InputEvent::PointerButton {
                    event: Timed {
                        at,
                        data: (code, state),
                    },
                },
                1.0,
            );
        }
        let pressed = mask & !previous;
        let step = |bit| if pressed & bit != 0 { 120.0 } else { 0.0 };
        let wheel = (step(64) - step(32), step(16) - step(8));
        if inside && wheel != (0.0, 0.0) {
            self.process_input_event::<RemoteBackend>(
                InputEvent::PointerAxis {
                    event: Timed {
                        at,
                        data: (wheel.0, wheel.1, AxisSource::Wheel),
                    },
                },
                1.0,
            );
        }
    }
}
