//! Keep the IME trigger and subsequent keys ordered across native focus setup.
//!
//! A text-input client may need a round trip after keyboard.enter before it can
//! enable text input. Fcitx then creates a new keyboard grab. Sending Ctrl+Space
//! directly to the application during either interval loses the toggle.
use std::{
    collections::HashSet,
    sync::atomic::Ordering,
    time::{Duration, Instant},
};

use serde::Serialize;
use smithay::{
    backend::input::{KeyState, Keycode},
    input::keyboard::FilterResult,
    utils::{IsAlive, SERIAL_COUNTER},
    wayland::{
        input_method::{InputMethodKeyboardGrab, InputMethodSeat},
        text_input::TextInputHandle,
    },
};

use crate::{focus::KeyboardFocus, Luma};

const MAX_KEYS: usize = 128;
const WAIT_LIMIT: Duration = Duration::from_secs(1);
// Winit/evdev key codes include the XKB offset of eight; the seat uses US layout.
const SPACE_KEY: u32 = 57 + 8;

#[derive(Clone, Copy)]
pub struct KeyEvent {
    pub code: Keycode,
    pub state: KeyState,
    pub time: u32,
}

struct Pending {
    focus: KeyboardFocus,
    focus_epoch: u64,
    ime_epoch: u64,
    ime_pid: i32,
    started: Instant,
    keys: Vec<KeyEvent>,
}

#[derive(Default, Serialize)]
struct Counters {
    waits: u64,
    ready: u64,
    timeout: u64,
    overflow: u64,
    focus_canceled: u64,
    pointer_canceled: u64,
    ime_canceled: u64,
    discarded_keys: u64,
    max_pending_keys: usize,
    max_wait_us: u64,
}

#[derive(Default)]
pub struct ImeGate {
    pending: Option<Pending>,
    // Keys whose presses were canceled must not send orphan releases/repeats.
    suppressed: HashSet<Keycode>,
    focus_epoch: u64,
    focus_grab_generation: u64,
    pub grab_generation: u64,
    pub ime_epoch: u64,
    counters: Counters,
}

impl ImeGate {
    // Called by KeyboardTarget, without re-entering Smithay's keyboard lock.
    pub fn focus_changed(&mut self) {
        self.focus_epoch += 1;
        self.focus_grab_generation = self.grab_generation;
    }

    pub fn snapshot(&self) -> serde_json::Value {
        serde_json::json!({
            "pending_keys": self.pending.as_ref().map_or(0, |p| p.keys.len()),
            "pending_age_ms": self.pending.as_ref().map_or(0, |p| p.started.elapsed().as_millis()),
            "suppressed_keys": self.suppressed.len(),
            "key_limit": MAX_KEYS,
            "wait_limit_ms": WAIT_LIMIT.as_millis(),
            "counters": self.counters,
        })
    }
}

impl Luma {
    pub fn cancel_ime_gate_for_pointer(&mut self) {
        if self.ime_gate.pending.is_some() {
            // A click can change the editable item without changing wl_surface.
            self.ime_gate.counters.pointer_canceled += 1;
            self.cancel_ime_gate();
        }
    }

    fn ime_ready_for(&self, focus: &KeyboardFocus) -> bool {
        let mut active = false;
        if let Some(input) = self.seat.user_data().get::<TextInputHandle>() {
            input.with_active_text_input(|_, surface| active = surface == focus.surface());
        }
        active
            && self.ime_gate.grab_generation > self.ime_gate.focus_grab_generation
            && self.seat.input_method().keyboard_grabbed()
            && self
                .seat
                .get_keyboard()
                .unwrap()
                .with_grab(|_, grab| grab.downcast_ref::<InputMethodKeyboardGrab>().is_some())
                .unwrap_or(false)
    }

    fn forward_key(&mut self, event: KeyEvent) {
        self.seat.get_keyboard().unwrap().input::<(), _>(
            self,
            event.code,
            event.state,
            SERIAL_COUNTER.next_serial(),
            event.time,
            |_, _, _| FilterResult::Forward,
        );
    }

    pub fn receive_key(&mut self, event: KeyEvent) {
        self.refresh_ime_gate();
        if self.ime_gate.suppressed.contains(&event.code) {
            if event.state == KeyState::Released {
                self.ime_gate.suppressed.remove(&event.code);
            }
            return;
        }
        if let Some(pending) = self.ime_gate.pending.as_mut() {
            if pending.keys.len() < MAX_KEYS {
                pending.keys.push(event);
                self.ime_gate.counters.max_pending_keys = self
                    .ime_gate
                    .counters
                    .max_pending_keys
                    .max(pending.keys.len());
                return;
            }
            // A non-text widget may never activate text input. Fail open to the
            // same focus, with normal ordering, rather than retain keys forever.
            self.ime_gate.counters.overflow += 1;
            self.flush_ime_gate();
        } else {
            let keyboard = self.seat.get_keyboard().unwrap();
            let mods = keyboard.modifier_state();
            if event.code.raw() == SPACE_KEY
                && event.state == KeyState::Pressed
                && mods.ctrl
                && !mods.alt
                && !mods.logo
                && !mods.shift
                && self.input_method_connected
                && self.input_method_pid.load(Ordering::Relaxed) != 0
                && !self
                    .popup_grab
                    .as_ref()
                    .is_some_and(|grab| !grab.has_ended())
            {
                if let Some(focus @ KeyboardFocus::Wayland(_)) = keyboard.current_focus() {
                    let mut supported = false;
                    if let Some(input) = self.seat.user_data().get::<TextInputHandle>() {
                        input.with_focused_text_input(|_, surface| {
                            supported = surface == focus.surface()
                        });
                    }
                    if supported && !self.ime_ready_for(&focus) {
                        self.ime_gate.pending = Some(Pending {
                            focus,
                            focus_epoch: self.ime_gate.focus_epoch,
                            ime_epoch: self.ime_gate.ime_epoch,
                            ime_pid: self.input_method_pid.load(Ordering::Relaxed),
                            started: Instant::now(),
                            keys: vec![event],
                        });
                        self.ime_gate.counters.waits += 1;
                        self.ime_gate.counters.max_pending_keys =
                            self.ime_gate.counters.max_pending_keys.max(1);
                        return;
                    }
                }
            }
        }
        self.forward_key(event);
    }

    pub fn refresh_ime_gate(&mut self) {
        let Some(pending) = self.ime_gate.pending.as_ref() else {
            return;
        };
        let keyboard = self.seat.get_keyboard().unwrap();
        let changed_focus = pending.focus_epoch != self.ime_gate.focus_epoch
            || !pending.focus.alive()
            || keyboard.current_focus().as_ref() != Some(&pending.focus);
        let changed_ime = pending.ime_epoch != self.ime_gate.ime_epoch
            || pending.ime_pid != self.input_method_pid.load(Ordering::Relaxed)
            || !self.input_method_connected;
        if changed_focus || changed_ime {
            if changed_focus {
                self.ime_gate.counters.focus_canceled += 1;
            } else {
                self.ime_gate.counters.ime_canceled += 1;
            }
            self.cancel_ime_gate();
        } else if self.ime_ready_for(&pending.focus) {
            self.ime_gate.counters.ready += 1;
            self.flush_ime_gate();
        } else if pending.started.elapsed() >= WAIT_LIMIT {
            self.ime_gate.counters.timeout += 1;
            self.flush_ime_gate();
        }
    }

    fn take_ime_gate(&mut self) -> Pending {
        let pending = self.ime_gate.pending.take().unwrap();
        self.ime_gate.counters.max_wait_us = self
            .ime_gate
            .counters
            .max_wait_us
            .max(pending.started.elapsed().as_micros() as u64);
        pending
    }

    fn flush_ime_gate(&mut self) {
        for event in self.take_ime_gate().keys {
            self.forward_key(event);
        }
        self.needs_redraw = true;
    }

    fn cancel_ime_gate(&mut self) {
        let pending = self.take_ime_gate();
        self.ime_gate.counters.discarded_keys += pending.keys.len() as u64;
        let keyboard = self.seat.get_keyboard().unwrap();
        let mut held = keyboard.pressed_keys();
        for event in pending.keys {
            match event.state {
                KeyState::Pressed => {
                    if !held.contains(&event.code) {
                        self.ime_gate.suppressed.insert(event.code);
                    }
                }
                KeyState::Released => {
                    self.ime_gate.suppressed.remove(&event.code);
                    // A modifier may already have reached the application before
                    // the gate started. Deliver its real release and clear XKB.
                    if held.remove(&event.code) {
                        self.forward_key(event);
                    }
                }
            }
        }
    }
}
