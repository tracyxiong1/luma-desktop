use serde_json::{json, Value};
use smithay::{
    backend::input::{ButtonState, KeyState, TouchSlot},
    desktop::Window,
    input::keyboard::{keysyms, xkb, Keycode},
    utils::{Logical, Point, Rectangle, Size},
};

use crate::{
    focus::KeyboardFocus,
    ime_gate::KeyEvent,
    window_layout::{DOCK_MARGIN, MENU_BAR_HEIGHT},
    Luma,
};

const OPEN: u16 = 512;
const HIDE: u16 = 513;
const SHIFT: u16 = 514;
const IME: u16 = 515;
const ALT_GR: u16 = 516;
const LEFT_SHIFT: u16 = 42;
const RIGHT_ALT: u16 = 100;
const COLUMNS: i32 = 14;
const ROW_COUNT: i32 = 5;
type Key = (u16, i32);

#[rustfmt::skip]
const ROWS: [&[Key]; ROW_COUNT as usize] = [
    &[(2,1),(3,1),(4,1),(5,1),(6,1),(7,1),(8,1),(9,1),(10,1),(11,1),(12,1),(13,1),(14,2)],
    &[(15,1),(16,1),(17,1),(18,1),(19,1),(20,1),(21,1),(22,1),(23,1),(24,1),(25,1),(26,1),(27,1),(43,1)],
    &[(41,1),(30,1),(31,1),(32,1),(33,1),(34,1),(35,1),(36,1),(37,1),(38,1),(39,1),(40,1),(28,2)],
    &[(SHIFT,2),(86,1),(44,1),(45,1),(46,1),(47,1),(48,1),(49,1),(50,1),(51,1),(52,1),(53,1),(HIDE,1)],
    &[(1,1),(IME,2),(ALT_GR,1),(57,6),(105,1),(108,1),(103,1),(106,1)],
];

fn keycode(evdev: u16) -> Keycode {
    (u32::from(evdev) + 8).into()
}

fn key_label(state: &xkb::State, code: u16) -> String {
    let label = match code {
        1 => "Esc",
        14 => "Backspace",
        15 => "Tab",
        28 => "Enter",
        57 => "Space",
        105 => "←",
        108 => "↓",
        103 => "↑",
        106 => "→",
        SHIFT => "Shift",
        ALT_GR => "AltGr",
        HIDE => "Hide",
        IME => "中 / 英",
        _ => {
            let sym = state.key_get_one_sym(keycode(code));
            match sym.raw() {
                keysyms::KEY_NoSymbol => "",
                keysyms::KEY_dead_grave => "`",
                keysyms::KEY_dead_acute => "´",
                keysyms::KEY_dead_circumflex => "^",
                keysyms::KEY_dead_tilde => "~",
                keysyms::KEY_dead_diaeresis => "¨",
                keysyms::KEY_dead_cedilla => "¸",
                _ => {
                    let text = xkb::keysym_to_utf8(sym);
                    return if !text.is_empty() && !text.chars().any(char::is_control) {
                        text
                    } else {
                        xkb::keysym_get_name(sym)
                    };
                }
            }
        }
    };
    label.to_owned()
}

#[derive(Clone, Copy, Default)]
struct Modifiers {
    epoch: Option<u64>,
    shift: bool,
    alt_gr: bool,
}

#[derive(PartialEq, Eq)]
struct KeyboardHit {
    window: Window,
    rect: Rectangle<i32, Logical>,
    key: u16,
}

struct Press {
    hit: KeyboardHit,
    target: Option<KeyboardFocus>,
    epoch: u64,
    label: Option<String>,
}

#[derive(Default)]
enum PointerPress {
    #[default]
    Idle,
    Captured(Press),
    Cancelled,
}

struct TouchPress {
    slot: TouchSlot,
    press: Press,
    position: Option<Point<f64, Logical>>,
}

pub(crate) struct ScreenKeyboard {
    enabled: bool,
    expanded: bool,
    modifiers: Modifiers,
    pointer: PointerPress,
    touch: Option<TouchPress>,
}

impl ScreenKeyboard {
    pub(crate) fn new() -> Self {
        Self {
            enabled: std::env::var("LUMA_SCREEN_KEYBOARD").as_deref() == Ok("1"),
            expanded: false,
            modifiers: Modifiers::default(),
            pointer: PointerPress::Idle,
            touch: None,
        }
    }

    pub(crate) fn enabled(&self) -> bool {
        self.enabled
    }

    pub(crate) fn cancel_touch(&mut self) {
        self.touch = None;
    }

    pub(crate) fn cancel_pointer(&mut self) {
        if matches!(self.pointer, PointerPress::Captured(_)) {
            // The panel consumed the press, so it still owns the release.
            self.pointer = PointerPress::Cancelled;
        }
    }

    pub(crate) fn quarantine(&mut self) {
        self.expanded = false;
        self.modifiers = Modifiers::default();
        self.cancel_pointer();
        self.cancel_touch();
    }

    pub(crate) fn panel_size(&self, output: Size<i32, Logical>, dock_clearance: i32) -> (i32, i32) {
        if self.expanded {
            (
                (output.w - 32).clamp(1, 868),
                (output.h - dock_clearance - MENU_BAR_HEIGHT).clamp(1, 250),
            )
        } else {
            ((output.w - 32).clamp(1, 40), 40)
        }
    }

    fn key_at(&self, point: Point<f64, Logical>, size: Size<i32, Logical>) -> Option<u16> {
        if !self.expanded {
            return Some(OPEN);
        }
        let column = point.x * f64::from(COLUMNS) / f64::from(size.w);
        let mut end = 0;
        ROWS.get((point.y * f64::from(ROW_COUNT) / f64::from(size.h)) as usize)?
            .iter()
            .find_map(|&(key, span)| {
                end += span;
                (column < f64::from(end)).then_some(key)
            })
    }

    fn modifiers(&self, epoch: u64) -> Modifiers {
        if self.modifiers.epoch == Some(epoch) {
            self.modifiers
        } else {
            Modifiers::default()
        }
    }
}

impl Luma {
    pub(crate) fn screen_keyboard_visible(&self) -> bool {
        self.screen_keyboard.enabled
            && !self.session_locked()
            && !self.switcher.active
            && self.overview.scene.is_none()
    }

    fn screen_keyboard_target(&self) -> Option<KeyboardFocus> {
        if self
            .popup_grab
            .as_ref()
            .is_some_and(|grab| !grab.has_ended())
            || self.dock_keyboard_active()
            || !self.remote_input.allows_input()
        {
            return None;
        }
        let app = self.active_window.as_ref()?;
        if self.is_shell(app) || !self.window_is_presented(app) {
            return None;
        }
        let focus = self.seat.get_keyboard()?.current_focus()?;
        (KeyboardFocus::for_window(app).as_ref() == Some(&focus)).then_some(focus)
    }

    fn with_screen_key_state<T>(
        &mut self,
        modifiers: Modifiers,
        mut f: impl FnMut(&xkb::State, bool) -> T,
    ) -> T {
        let keyboard = self.seat.get_keyboard().unwrap();
        keyboard.with_xkb_state(self, |context| {
            let xkb = context.xkb().lock().unwrap();
            // Keep the preview inside this borrow. Only simulate the
            // modifiers the panel itself can inject on an idle keyboard.
            let (seat_state, keymap) = unsafe { (xkb.state(), xkb.keymap()) };
            let mut state = xkb::State::new(keymap);
            state.update_mask(
                0,
                seat_state.serialize_mods(xkb::STATE_MODS_LATCHED),
                seat_state.serialize_mods(xkb::STATE_MODS_LOCKED),
                0,
                0,
                seat_state.serialize_layout(xkb::STATE_LAYOUT_EFFECTIVE),
            );
            let alt_gr =
                state.key_get_one_sym(keycode(RIGHT_ALT)).raw() == keysyms::KEY_ISO_Level3_Shift;
            if modifiers.shift {
                state.update_key(keycode(LEFT_SHIFT), xkb::KeyDirection::Down);
            }
            if modifiers.alt_gr && alt_gr {
                state.update_key(keycode(RIGHT_ALT), xkb::KeyDirection::Down);
            }
            f(&state, alt_gr)
        })
    }

    pub(crate) fn screen_keyboard_rect(
        &self,
        output: Rectangle<i32, Logical>,
    ) -> Rectangle<i32, Logical> {
        let area = self.inset_dock_sides(output);
        let clearance = self.bottom_dock_clearance(output.size.w, output.size.h);
        let (width, height) = self.screen_keyboard.panel_size(area.size, clearance);
        let x = if self.screen_keyboard.expanded {
            (area.size.w - width) / 2
        } else {
            area.size.w - width - DOCK_MARGIN
        };
        let mut y = area.size.h - height - clearance;
        // Use the reserved strip only when the button clears the Dock and
        // the screen edge. Side Docks can start on either side of the inset.
        if !self.screen_keyboard.expanded {
            let dock = self.dock_bounds(output);
            if clearance > 0 {
                if area.loc.x + x >= dock.loc.x + dock.size.w + DOCK_MARGIN {
                    y = dock.loc.y - area.loc.y + (dock.size.h - height) / 2;
                }
            } else {
                let bottom = output.loc.y + output.size.h - DOCK_MARGIN - height;
                if bottom >= dock.loc.y + dock.size.h + DOCK_MARGIN && dock.size.w >= width {
                    return Rectangle::new(
                        (dock.loc.x + (dock.size.w - width) / 2, bottom).into(),
                        (width, height).into(),
                    );
                }
            }
        }
        Rectangle::new(
            (area.loc.x + x.max(0), area.loc.y + y.max(0)).into(),
            (width, height).into(),
        )
    }

    pub(crate) fn screen_keyboard_model(&mut self) -> Value {
        let expanded = self.screen_keyboard.expanded;
        let size = self
            .space
            .outputs()
            .next()
            .and_then(|out| self.space.output_geometry(out))
            .map(|rect| {
                let size = self.screen_keyboard_rect(rect).size;
                (size.w, size.h)
            });
        let mut keys = Vec::new();
        if expanded {
            let target = self.screen_keyboard_target().is_some();
            let ime = self.input_method_connected;
            let modifiers = self.screen_keyboard.modifiers(self.ime_gate.focus_epoch());
            keys = self.with_screen_key_state(modifiers, |state, alt_gr| {
                ROWS.iter()
                    .enumerate()
                    .flat_map(|(row, row_keys)| {
                        let mut x = 0;
                        row_keys.iter().map(move |&(code, span)| {
                            let label = key_label(state, code);
                            let enabled = match code {
                                HIDE => true,
                                ALT_GR => target && alt_gr,
                                IME => target && ime,
                                _ => target && !label.is_empty(),
                            };
                            let latched = (code == SHIFT && modifiers.shift)
                                || (code == ALT_GR && modifiers.alt_gr && alt_gr);
                            let key = json!({"x": x, "row": row, "span": span, "label": label,
                            "latched": latched, "enabled": enabled});
                            x += span;
                            key
                        })
                    })
                    .collect()
            });
        }
        json!({"visible": self.screen_keyboard_visible(), "expanded": expanded,
            "size": size, "columns": COLUMNS, "rows": ROW_COUNT, "keys": keys})
    }

    fn screen_keyboard_hit(&self, position: Point<f64, Logical>) -> Option<KeyboardHit> {
        if !self.screen_keyboard_visible() {
            return None;
        }
        let (window, _) = self.window_under(position)?;
        if !self.is_screen_keyboard(window) {
            return None;
        }
        let output = self.space.output_geometry(self.space.outputs().next()?)?;
        let rect = self.screen_keyboard_rect(output);
        if self.space.element_location(window) != Some(rect.loc)
            || window.geometry().size != rect.size
            || !rect.to_f64().contains(position)
        {
            return None;
        }
        let local = position - rect.loc.to_f64();
        let key = self.screen_keyboard.key_at(local, rect.size)?;
        Some(KeyboardHit {
            window: window.clone(),
            rect,
            key,
        })
    }

    fn screen_keyboard_press(&mut self, position: Point<f64, Logical>) -> Option<Press> {
        let hit = self.screen_keyboard_hit(position)?;
        let target = self.screen_keyboard_target();
        let epoch = self.ime_gate.focus_epoch();
        let label = if target.is_some() && !matches!(hit.key, OPEN | HIDE) {
            let modifiers = self.screen_keyboard.modifiers(epoch);
            Some(self.with_screen_key_state(modifiers, |state, _| key_label(state, hit.key)))
        } else {
            None
        };
        Some(Press {
            hit,
            target,
            epoch,
            label,
        })
    }

    fn finish_screen_key(&mut self, press: Press, position: Point<f64, Logical>, time: u32) {
        if self.screen_keyboard_hit(position).as_ref() != Some(&press.hit) {
            return;
        }
        let key = press.hit.key;
        if matches!(key, OPEN | HIDE) {
            self.screen_keyboard.expanded = key == OPEN;
            self.screen_keyboard.modifiers = Modifiers::default();
            self.layout_shell();
            return;
        }
        if press.target.is_none()
            || self.screen_keyboard_target() != press.target
            || press.epoch != self.ime_gate.focus_epoch()
            || !self.system_keys.physical_idle()
            || !self.seat.get_keyboard().unwrap().pressed_keys().is_empty()
        {
            return;
        }
        let mut modifiers = self.screen_keyboard.modifiers(press.epoch);
        let (label, alt_gr) =
            self.with_screen_key_state(modifiers, |state, alt_gr| (key_label(state, key), alt_gr));
        if label.is_empty()
            || press.label.as_deref() != Some(label.as_str())
            || (key == ALT_GR && !alt_gr)
            || (key == IME && !self.input_method_connected)
        {
            return;
        }
        if matches!(key, SHIFT | ALT_GR) {
            modifiers.epoch = Some(press.epoch);
            if key == SHIFT {
                modifiers.shift = !modifiers.shift;
            } else {
                modifiers.alt_gr = !modifiers.alt_gr;
            }
            self.screen_keyboard.modifiers = modifiers;
            self.needs_redraw = true;
            return;
        }
        let (mod_keys, key) = if key == IME {
            ([Some(29), None], 57)
        } else {
            (
                [
                    modifiers.shift.then_some(LEFT_SHIFT),
                    (modifiers.alt_gr && alt_gr).then_some(RIGHT_ALT),
                ],
                key,
            )
        };
        self.screen_keyboard.modifiers = Modifiers::default();
        let source = self.remote_input.input_source();
        let mut send = |key: u16, state| {
            self.receive_ime_key(KeyEvent {
                code: keycode(key),
                state,
                time,
                source,
                origin: None,
                gesture: None,
            });
        };
        for modifier in mod_keys.into_iter().flatten() {
            send(modifier, KeyState::Pressed);
        }
        send(key, KeyState::Pressed);
        send(key, KeyState::Released);
        for modifier in mod_keys.into_iter().rev().flatten() {
            send(modifier, KeyState::Released);
        }
    }

    pub(crate) fn screen_keyboard_pointer(
        &mut self,
        state: ButtonState,
        position: Point<f64, Logical>,
        time: u32,
    ) -> bool {
        if state == ButtonState::Released {
            let captured = std::mem::take(&mut self.screen_keyboard.pointer);
            if let PointerPress::Captured(press) = captured {
                self.finish_screen_key(press, position, time);
                return true;
            }
            return matches!(captured, PointerPress::Cancelled);
        }
        if self.seat.get_pointer().unwrap().is_grabbed() {
            return false;
        }
        self.screen_keyboard.pointer = self
            .screen_keyboard_press(position)
            .map_or(PointerPress::Idle, PointerPress::Captured);
        matches!(self.screen_keyboard.pointer, PointerPress::Captured(_))
    }

    pub(crate) fn screen_keyboard_touch_down(
        &mut self,
        slot: TouchSlot,
        position: Point<f64, Logical>,
    ) -> bool {
        self.screen_keyboard.touch = self
            .screen_keyboard_press(position)
            .map(|press| TouchPress {
                slot,
                press,
                position: Some(position),
            });
        self.screen_keyboard.touch.is_some()
    }

    pub(crate) fn screen_keyboard_touch_motion(
        &mut self,
        slot: TouchSlot,
        location: Option<Point<f64, Logical>>,
    ) {
        if let Some(touch) = self
            .screen_keyboard
            .touch
            .as_mut()
            .filter(|touch| touch.slot == slot)
        {
            touch.position = location;
        }
    }

    pub(crate) fn screen_keyboard_touch_up(&mut self, slot: TouchSlot, time: u32) {
        if self
            .screen_keyboard
            .touch
            .as_ref()
            .is_some_and(|touch| touch.slot == slot)
        {
            if let Some(TouchPress {
                press,
                position: Some(position),
                ..
            }) = self.screen_keyboard.touch.take()
            {
                self.finish_screen_key(press, position, time);
            }
        }
    }
}
