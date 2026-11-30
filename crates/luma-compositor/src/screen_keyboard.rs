use serde_json::{json, Value};
use smithay::{
    backend::input::{ButtonState, KeyState, TouchSlot},
    desktop::Window,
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
const COLUMNS: i32 = 14;
const ROW_COUNT: i32 = 5;
type Key = (&'static str, &'static str, u16, i32);

#[rustfmt::skip]
const ROWS: [&[Key]; ROW_COUNT as usize] = [
    &[("1","!",2,1),("2","@",3,1),("3","#",4,1),("4","$",5,1),("5","%",6,1),("6","^",7,1),("7","&",8,1),("8","*",9,1),("9","(",10,1),("0",")",11,1),("-","_",12,1),("=","+",13,1),("Backspace","",14,2)],
    &[("Tab","",15,1),("q","Q",16,1),("w","W",17,1),("e","E",18,1),("r","R",19,1),("t","T",20,1),("y","Y",21,1),("u","U",22,1),("i","I",23,1),("o","O",24,1),("p","P",25,1),("[","{",26,1),("]","}",27,1),("\\","|",43,1)],
    &[("`","~",41,1),("a","A",30,1),("s","S",31,1),("d","D",32,1),("f","F",33,1),("g","G",34,1),("h","H",35,1),("j","J",36,1),("k","K",37,1),("l","L",38,1),(";",":",39,1),("'","\"",40,1),("Enter","",28,2)],
    &[("Shift","",SHIFT,2),("z","Z",44,1),("x","X",45,1),("c","C",46,1),("v","V",47,1),("b","B",48,1),("n","N",49,1),("m","M",50,1),(",","<",51,1),(".",">",52,1),("/","?",53,1),("Hide","",HIDE,2)],
    &[("Esc","",1,1),("中 / 英","",IME,2),("Space","",57,7),("←","",105,1),("↓","",108,1),("↑","",103,1),("→","",106,1)],
];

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
    shift_epoch: Option<u64>,
    pointer: PointerPress,
    touch: Option<TouchPress>,
}

impl ScreenKeyboard {
    pub(crate) fn new() -> Self {
        Self {
            enabled: std::env::var("LUMA_SCREEN_KEYBOARD").as_deref() == Ok("1"),
            expanded: false,
            shift_epoch: None,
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
        self.shift_epoch = None;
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
            ((output.w - 32).clamp(1, 116), 40)
        }
    }

    pub(crate) fn panel_origin(
        &self,
        output: Rectangle<i32, Logical>,
        dock_clearance: i32,
    ) -> (i32, i32) {
        let (width, height) = self.panel_size(output.size, dock_clearance);
        let x = if self.expanded {
            (output.size.w - width) / 2
        } else {
            output.size.w - width - DOCK_MARGIN
        };
        (
            output.loc.x + x.max(0),
            output.loc.y + (output.size.h - height - dock_clearance).max(0),
        )
    }

    fn key_at(&self, point: Point<f64, Logical>, size: Size<i32, Logical>) -> Option<u16> {
        if !self.expanded {
            return Some(OPEN);
        }
        let column = point.x * f64::from(COLUMNS) / f64::from(size.w);
        let mut end = 0;
        ROWS.get((point.y * f64::from(ROW_COUNT) / f64::from(size.h)) as usize)?
            .iter()
            .find_map(|&(_, _, key, span)| {
                end += span;
                (column < f64::from(end)).then_some(key)
            })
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

    pub(crate) fn screen_keyboard_model(&self) -> Value {
        let keyboard = &self.screen_keyboard;
        let size = self
            .space
            .outputs()
            .next()
            .and_then(|out| self.space.output_geometry(out))
            .map(|rect| {
                keyboard.panel_size(
                    self.inset_dock_sides(rect).size,
                    self.bottom_dock_clearance(),
                )
            });
        let target = self.screen_keyboard_target().is_some();
        let shift = keyboard.shift_epoch == Some(self.ime_gate.focus_epoch());
        let keys: Vec<_> = ROWS.iter().enumerate().filter(|_| keyboard.expanded).flat_map(|(row, keys)| {
            let mut x = 0;
            keys.iter().map(move |&(normal, shifted, code, span)| {
                let key = json!({"x": x, "row": row, "span": span,
                    "label": if shift && !shifted.is_empty() { shifted } else { normal },
                    "latched": code == SHIFT && shift,
                    "enabled": code == HIDE || (target && (code != IME || self.input_method_connected))});
                x += span;
                key
            })
        }).collect();
        json!({"visible": self.screen_keyboard_visible(), "expanded": keyboard.expanded,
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
        let output =
            self.inset_dock_sides(self.space.output_geometry(self.space.outputs().next()?)?);
        let margin = self.bottom_dock_clearance();
        let size = self.screen_keyboard.panel_size(output.size, margin);
        let loc = self.screen_keyboard.panel_origin(output, margin);
        let rect = Rectangle::new(loc.into(), size.into());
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

    fn screen_keyboard_press(&self, position: Point<f64, Logical>) -> Option<Press> {
        Some(Press {
            hit: self.screen_keyboard_hit(position)?,
            target: self.screen_keyboard_target(),
            epoch: self.ime_gate.focus_epoch(),
        })
    }

    fn finish_screen_key(&mut self, press: Press, position: Point<f64, Logical>, time: u32) {
        if self.screen_keyboard_hit(position).as_ref() != Some(&press.hit) {
            return;
        }
        let key = press.hit.key;
        if matches!(key, OPEN | HIDE) {
            self.screen_keyboard.expanded = key == OPEN;
            self.screen_keyboard.shift_epoch = None;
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
        let shifted = self.screen_keyboard.shift_epoch == Some(press.epoch);
        if key == SHIFT {
            self.screen_keyboard.shift_epoch = (!shifted).then_some(press.epoch);
            self.needs_redraw = true;
            return;
        }
        let (mod_key, key) = if key == IME {
            if !self.input_method_connected {
                return;
            }
            (Some(29_u16), 57)
        } else {
            (shifted.then_some(42), key)
        };
        self.screen_keyboard.shift_epoch = None;
        let mut send = |key: u16, state| {
            self.receive_ime_key(KeyEvent {
                code: (u32::from(key) + 8).into(),
                state,
                time,
                origin: None,
                gesture: None,
            });
        };
        if let Some(modifier) = mod_key {
            send(modifier, KeyState::Pressed);
        }
        send(key, KeyState::Pressed);
        send(key, KeyState::Released);
        if let Some(modifier) = mod_key {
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
