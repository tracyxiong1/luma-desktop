//! Keep keys ordered while native focus and input-method grabs change.
//!
//! A text-input client may need a round trip after keyboard.enter before it can
//! enable text input. Fcitx then creates a new keyboard grab. Sending Ctrl+Space
//! directly to the application during either interval loses the toggle.
use std::{
    collections::{HashMap, HashSet},
    sync::atomic::Ordering,
    time::{Duration, Instant},
};

use serde::Serialize;
use smithay::{
    backend::input::{KeyState, Keycode},
    desktop::{PopupKeyboardGrab, Window},
    input::keyboard::{
        FilterResult, GrabStartData, KeyboardGrab, KeyboardInnerHandle, KeyboardTarget,
        ModifiersState,
    },
    reexports::wayland_server::{backend::ObjectId, Resource},
    utils::{IsAlive, Logical, Rectangle, Serial, SERIAL_COUNTER},
    wayland::{
        input_method::{InputMethodKeyboardGrab, InputMethodSeat},
        text_input::TextInputHandle,
    },
};

use crate::{
    focus::KeyboardFocus,
    protected_paste::{chromium_clipboard_window, paste_binding},
    remote_input::InputSource,
    shell_input::F10_EVDEV,
    Luma,
};

mod echo;
mod field;
mod modifiers;
mod window;

const CLICK_LIMIT: Duration = Duration::from_millis(40);
pub(crate) const MAX_KEYS: usize = 128;
pub(crate) const WAIT_LIMIT: Duration = Duration::from_secs(1);
// Winit/evdev key codes include the XKB offset of eight.
const SPACE_KEY: u32 = 57 + 8;

#[derive(Clone, Copy)]
pub struct KeyEvent {
    pub code: Keycode,
    pub state: KeyState,
    pub time: u32,
    pub source: Option<InputSource>,
    pub origin: Option<crate::shell_input::InputOrigin>,
    pub gesture: Option<crate::shell_gestures::GestureEdge<crate::shell_input::InputOrigin>>,
}

struct Pending {
    focus: KeyboardFocus,
    focus_epoch: u64,
    ime_epoch: u64,
    ime_pid: i32,
    started: Instant,
    keys: Vec<KeyEvent>,
    trigger: bool,
}

#[derive(Default, Serialize)]
struct Counters {
    waits: u64,
    transition_waits: u64,
    click_waits: u64,
    click_timeouts: u64,
    ready: u64,
    timeout: u64,
    overflow: u64,
    focus_canceled: u64,
    pointer_canceled: u64,
    ime_canceled: u64,
    discarded_keys: u64,
    max_pending_keys: usize,
    max_wait_us: u64,
    virtual_keys_blocked: u64,
    virtual_modifiers_blocked: u64,
    remote_text_blocked: u64,
    deferred_pastes: u64,
    chromium_paste_blocked: u64,
}

#[derive(Default)]
pub struct ImeGate {
    echoes: echo::Echoes,
    window_key: Option<window::WindowKey>,
    pub(crate) reply_time: Option<u32>,
    pending: Option<Pending>,
    click: Option<(ObjectId, Instant)>,
    // Keys whose presses were canceled must not send orphan releases/repeats.
    suppressed: HashSet<Keycode>,
    // Unlike IME queue suppression, Smithay tracks these intercepted presses.
    // Their releases must also go through its filter to update physical state.
    intercepted_chords: HashSet<Keycode>,
    popup_commands: Option<(Serial, HashSet<Keycode>)>,
    focus_epoch: u64,
    focus_grab_generation: u64,
    pub grab_generation: u64,
    pub ime_epoch: u64,
    // Full Wayland identity, including the client and object generation.
    pub(crate) retired_children: HashSet<ObjectId>,
    pub(crate) pending_text_input: HashMap<ObjectId, field::PendingField>,
    pub(crate) popup_caret: Option<(ObjectId, Rectangle<i32, Logical>)>,
    // The session's pinned Fcitx creates one grab for every activate/done.
    // Count all activations: the first reply may belong to an older context.
    pub required_grab_generation: u64,
    counters: Counters,
}

impl ImeGate {
    // The protocol grab may be rebuilt when Fcitx releases or reacquires
    // the keyboard. Keep direct releases with the same focused Shell popup.
    fn direct_popup_command(
        &mut self,
        popup: Serial,
        key: Keycode,
        state: KeyState,
        composing: bool,
    ) -> bool {
        if !matches!(key.raw(), 9 | 23 | 36 | 104 | 110..=117) {
            return false;
        }
        if self
            .popup_commands
            .as_ref()
            .is_some_and(|(owner, _)| *owner != popup)
        {
            self.popup_commands = None;
        }
        match state {
            KeyState::Pressed if !composing => {
                self.popup_commands
                    .get_or_insert_with(|| (popup, HashSet::new()))
                    .1
                    .insert(key);
                true
            }
            KeyState::Pressed => self
                .popup_commands
                .as_ref()
                .is_some_and(|(_, held)| held.contains(&key)),
            KeyState::Released => self
                .popup_commands
                .as_mut()
                .is_some_and(|(_, held)| held.remove(&key)),
        }
    }

    pub(crate) fn field_changed(&mut self, id: &ObjectId) {
        if self
            .window_key
            .as_ref()
            .is_some_and(|w| w.field.as_ref() == Some(id))
        {
            self.window_key = None;
        }
        if self
            .popup_caret
            .as_ref()
            .is_some_and(|(field, _)| field == id)
        {
            self.popup_caret = None;
        }
        if self.click.as_ref().is_some_and(|(field, _)| field == id) {
            self.reset_click();
        }
    }

    pub(crate) fn clear_text_fields(&mut self) {
        self.window_key = None;
        self.echoes.clear();
        self.pending_text_input.clear();
        self.popup_caret = None;
    }

    pub(crate) fn reset_click(&mut self) {
        self.click = None;
    }

    pub(crate) fn new_keyboard_grab(&mut self) {
        self.window_key = None;
        self.echoes.clear();
        self.grab_generation += 1;
    }

    pub(crate) fn keyboard_idle(&self) -> bool {
        self.pending.is_none() && self.suppressed.is_empty()
    }

    pub(crate) fn focus_epoch(&self) -> u64 {
        self.focus_epoch
    }

    pub(crate) fn first_grab_since_focus(&self) -> bool {
        self.grab_generation == self.focus_grab_generation + 1
    }

    pub(crate) fn quarantine(&mut self) {
        self.popup_commands = None;
        self.reset_click();
        if let Some(pending) = self.pending.take() {
            self.counters.discarded_keys += pending.keys.len() as u64;
        }
        self.suppressed.clear();
        self.intercepted_chords.clear();
        self.clear_text_fields();
        // Keep the outstanding activation count. The leave/enter callbacks
        // require a newer grab themselves; reserving another activation here
        // would double-count the next text-input enable and never become ready.
    }

    // Called by KeyboardTarget, without re-entering Smithay's keyboard lock.
    pub fn focus_changed(&mut self) {
        self.window_key = None;
        self.echoes.clear();
        self.popup_commands = None;
        self.reset_click();
        self.focus_epoch += 1;
        self.focus_grab_generation = self.grab_generation;
    }

    pub fn snapshot(&self) -> serde_json::Value {
        serde_json::json!({
            "pending_keys": self.pending.as_ref().map_or(0, |p| p.keys.len()),
            "pending_age_ms": self.pending.as_ref().map_or(0, |p| p.started.elapsed().as_millis()),
            "suppressed_keys": self.suppressed.len(),
            "intercepted_chords": self.intercepted_chords.len(),
            "key_limit": MAX_KEYS,
            "wait_limit_ms": WAIT_LIMIT.as_millis(),
            "grab_generation": self.grab_generation,
            "required_grab_generation": self.required_grab_generation,
            "counters": self.counters,
        })
    }
}

// Keep the popup's focus policy and serial while the Shell edits text.
// Only a fresh IME grab for this exact popup may process its key events.
pub(crate) struct ShellTextGrab(pub PopupKeyboardGrab<Luma>, pub Serial);

impl KeyboardGrab<Luma> for ShellTextGrab {
    fn input(
        &mut self,
        data: &mut Luma,
        handle: &mut KeyboardInnerHandle<'_, Luma>,
        keycode: Keycode,
        state: KeyState,
        modifiers: Option<ModifiersState>,
        serial: Serial,
        time: u32,
    ) {
        // Outside composition, deliver popup commands with the physical
        // serial. A virtual Return cannot authorize a Shell launch. Keep
        // releases on the same route even if candidate selection ends.
        let direct = data.ime_gate.direct_popup_command(
            self.1,
            keycode,
            state,
            data.remote_text_input.composing(),
        );
        if !direct
            && handle
                .current_focus()
                .is_some_and(|focus| data.popup_ime_target(focus) && data.ime_active_for(focus))
        {
            if let Some(mut ime) = data.ime_keyboard_grab.clone() {
                ime.input(data, handle, keycode, state, modifiers, serial, time);
                return;
            }
        }
        self.0
            .input(data, handle, keycode, state, modifiers, serial, time);
    }

    fn set_focus(
        &mut self,
        data: &mut Luma,
        handle: &mut KeyboardInnerHandle<'_, Luma>,
        focus: Option<KeyboardFocus>,
        serial: Serial,
    ) {
        self.0.set_focus(data, handle, focus, serial);
    }

    fn start_data(&self) -> &GrabStartData<Luma> {
        self.0.start_data()
    }

    fn unset(&mut self, data: &mut Luma) {
        self.0.unset(data);
    }
}

impl Luma {
    pub(crate) fn ime_owns_focused_keyboard(&self) -> bool {
        self.seat
            .get_keyboard()
            .and_then(|keyboard| keyboard.current_focus())
            .is_some_and(|focus| self.ime_ready_for(&focus))
    }

    /// Fcitx may still echo a key from the previous focus before processing
    /// deactivate/activate. Its new grab is the pinned frontend's ordered
    /// acknowledgement; virtual keys have no focus epoch of their own.
    pub(crate) fn allow_ime_virtual_input(
        &mut self,
        current_ime: bool,
        key: Option<(u32, u32, u32)>,
    ) -> bool {
        let echo = current_ime
            && key.is_some_and(|key| {
                self.ime_gate.echoes.take(
                    self.remote_text_input.ordinary_field(),
                    self.remote_input.input_source(),
                    key,
                )
            });
        let ready = !self.session_locked()
            && self.remote_input.allows_input()
            && current_ime
            && self.input_method_connected
            && self
                .seat
                .get_keyboard()
                .and_then(|keyboard| keyboard.current_focus())
                .is_some_and(|focus| {
                    self.ime_ready_for(&focus)
                        || (echo
                            && self.ime_gate.required_grab_generation
                                > self.ime_gate.grab_generation)
                });
        if !ready {
            if key.is_some() {
                self.ime_gate.counters.virtual_keys_blocked += 1;
            } else {
                self.ime_gate.counters.virtual_modifiers_blocked += 1;
            }
        }
        ready
    }

    pub(crate) fn allow_ime_text_input(&mut self, current_ime: bool) -> bool {
        if self.session_locked() {
            return false;
        }
        if !self.remote_input.enabled() {
            return true;
        }
        let ready = self.remote_input.allows_input()
            && current_ime
            && self.input_method_connected
            && self
                .seat
                .get_keyboard()
                .and_then(|keyboard| keyboard.current_focus())
                .is_some_and(|focus| self.ime_ready_for(&focus));
        if !ready {
            self.ime_gate.counters.remote_text_blocked += 1;
        }
        ready
    }

    // A client may process the click by activating another field on the very
    // same surface. Its old grab is still current until that request arrives.
    // Only hold a burst that races the release. The real field commit ends
    // this short wait. The ordinary readiness check still needs a fresh grab.
    pub(crate) fn begin_ime_click(&mut self, window: &Window) {
        let Some(top) = window.toplevel() else { return };
        let Some(focus @ KeyboardFocus::Wayland(_)) =
            self.seat.get_keyboard().unwrap().current_focus()
        else {
            return;
        };
        if focus.surface() != top.wl_surface()
            || self.is_shell(window)
            || !self.ime_ready_for(&focus)
            || self
                .popup_grab
                .as_ref()
                .is_some_and(|grab| !grab.has_ended())
        {
            return;
        }
        if let Some(input) = self.seat.user_data().get::<TextInputHandle>() {
            input.with_active_text_input(|field, _| {
                self.ime_gate.click = Some((field.id(), Instant::now()));
            });
        }
        if let Some(client) = top.wl_surface().client() {
            // Let the application start processing the click even if the
            // current remote input batch also contains the first keystrokes.
            let _ = self
                .display_handle
                .backend_handle()
                .flush(Some(client.id()));
        }
    }

    pub fn cancel_ime_gate_for_pointer(&mut self) {
        self.ime_gate.window_key = None;
        self.ime_gate.echoes.clear();
        self.ime_gate.reset_click();
        // A lone held Ctrl belongs to the pointer gesture. Recheck its
        // original focus and IME generation before forwarding it. Never
        // flush a queued shortcut or text into a different editable item.
        if self.ime_gate.pending.as_ref().is_some_and(|pending| {
            matches!(pending.keys.as_slice(), [key]
                if key.state == KeyState::Pressed && matches!(key.code.raw(), 37 | 105))
        }) {
            self.refresh_ime_gate();
            if self.ime_gate.pending.is_some() {
                self.flush_ime_gate();
            }
        }
        if self.ime_gate.pending.is_some() {
            // A click can change the editable item without changing wl_surface.
            self.ime_gate.counters.pointer_canceled += 1;
            self.cancel_ime_gate();
        }
    }

    fn popup_ime_target(&self, focus: &KeyboardFocus) -> bool {
        self.input_method_connected
            && !self.session_locked()
            && self.remote_input.allows_input()
            && self.ime_keyboard_grab.is_some()
            && self.has_shell_popup_grab()
            && self.popup_grab.as_ref().is_some_and(|popup| {
                !popup.has_ended() && popup.current_grab().as_ref() == Some(focus)
            })
    }

    fn ime_active_for(&self, focus: &KeyboardFocus) -> bool {
        let mut active = false;
        if let Some(input) = self.seat.user_data().get::<TextInputHandle>() {
            input.with_active_text_input(|_, surface| active = surface == focus.surface());
        }
        active
            && self.ime_gate.grab_generation > self.ime_gate.focus_grab_generation
            && self.ime_gate.grab_generation >= self.ime_gate.required_grab_generation
            && self.seat.input_method().keyboard_grabbed()
    }

    fn ime_ready_for(&self, focus: &KeyboardFocus) -> bool {
        self.ime_active_for(focus)
            && self
                .seat
                .get_keyboard()
                .unwrap()
                .with_grab(|_, grab| {
                    grab.downcast_ref::<InputMethodKeyboardGrab>().is_some()
                        || (grab.downcast_ref::<ShellTextGrab>().is_some()
                            && self.popup_ime_target(focus))
                })
                .unwrap_or(false)
    }

    // Only the input-method grab for this exact field can coexist with a
    // deferred paste. In particular a popup grab is not an IME permission.
    pub(crate) fn paste_ime_grab(&self, focus: &KeyboardFocus) -> Option<Serial> {
        self.seat
            .get_keyboard()?
            .with_grab(|serial, grab| {
                grab.downcast_ref::<InputMethodKeyboardGrab>()
                    .map(|_| serial)
            })?
            .filter(|_| self.ime_active_for(focus) && !self.remote_text_input.composing())
    }

    fn forward_key(&mut self, event: KeyEvent) {
        if event.state == KeyState::Pressed {
            self.clipboard_reads.end_menu_replay();
        }
        // A retiring IME grab cannot receive fallback or non-text input. Its
        // client has already been told to deactivate and may destroy the proxy
        // before dispatching those keys. Keep popup grabs unchanged.
        let keyboard = self.seat.get_keyboard().unwrap();
        let ime_grab = keyboard
            .with_grab(|_, grab| grab.downcast_ref::<InputMethodKeyboardGrab>().is_some())
            .unwrap_or(false);
        let stale_ime = ime_grab
            && keyboard
                .current_focus()
                .is_none_or(|focus| !self.ime_ready_for(&focus));
        if stale_ime {
            keyboard.unset_grab(self);
        }
        let code = event.code.raw().saturating_sub(8);
        let shift_f10 = code == F10_EVDEV && event.state == KeyState::Pressed && {
            // Keep the seat's modifier state at delivery, before Shift can be released.
            let mods = keyboard.modifier_state();
            mods.shift
                && !mods.ctrl
                && !mods.alt
                && !mods.logo
                && !mods.iso_level3_shift
                && !mods.iso_level5_shift
        };
        let serial = SERIAL_COUNTER.next_serial();
        self.with_shell_input_delivery(
            crate::shell_input::InputDelivery {
                origin: event.origin,
                gesture: event.gesture,
                shift_f10,
                files_open: false,
                selection_modifiers: crate::shell_input::SelectionModifiers::empty(),
                event: crate::shell_input::InputEvent {
                    kind: crate::shell_input::InputKind::Key,
                    serial: serial.into(),
                    code,
                    state: u32::from(event.state == KeyState::Pressed),
                    time: event.time,
                },
            },
            |state| {
                keyboard.input::<(), _>(
                    state,
                    event.code,
                    event.state,
                    serial,
                    event.time,
                    |state, modifiers, keysym| {
                        if state.ime_gate.intercepted_chords.contains(&event.code) {
                            if event.state == KeyState::Released {
                                state.ime_gate.intercepted_chords.remove(&event.code);
                            }
                            return FilterResult::Intercept(());
                        }
                        let projected = if event.state == KeyState::Pressed
                            && modifiers.logo
                            && !state.session_locked()
                            && !state.remote_text_input.composing()
                            && event.source.is_some()
                            && event.source == state.remote_input.input_source()
                        {
                            keyboard
                                .current_focus()
                                .filter(chromium_window)
                                .filter(|target| {
                                    !keyboard.is_grabbed() || state.paste_ime_grab(target).is_some()
                                })
                                .and_then(|target| {
                                    modifiers::browser_command(*modifiers, &keysym)
                                        .map(|mods| (target, mods))
                                })
                        } else {
                            None
                        };
                        // Clipboard preflight and any deferred replay must use
                        // exactly the same binding that the client will see.
                        let modifiers = projected.as_ref().map_or(modifiers, |(_, mods)| mods);
                        if event.state == KeyState::Pressed
                            && event.source.is_some()
                            && event.source == state.remote_input.input_source()
                            && modifiers.ctrl != modifiers.logo
                            && !modifiers.alt
                            && !modifiers.iso_level3_shift
                            && !modifiers.iso_level5_shift
                            && keysym
                                .raw_latin_sym_or_raw_current_sym()
                                .and_then(|symbol| symbol.key_char())
                                == Some('v')
                        {
                            let target = keyboard.current_focus();
                            let binding = target.as_ref().is_some_and(|focus| {
                                paste_binding(focus, modifiers.shift, modifiers.logo)
                            });
                            let deferred =
                                state.defer_pending_paste(&keyboard, *modifiers, event, binding);
                            if deferred {
                                state.ime_gate.counters.deferred_pastes += 1;
                            }
                            if deferred
                                || (binding
                                    && (state.clipboard_text_unavailable()
                                        || state
                                            .begin_protected_paste(&keyboard, *modifiers, event)))
                            {
                                state.ime_gate.intercepted_chords.insert(event.code);
                                if target.as_ref().is_some_and(chromium_clipboard_window) {
                                    state.ime_gate.counters.chromium_paste_blocked += 1;
                                }
                                return FilterResult::Intercept(());
                            }
                        }
                        if !stale_ime
                            && (state.ime_gate.window_key.is_some()
                                || (event.state == KeyState::Pressed
                                    && (modifiers.logo || modifiers.ctrl || modifiers.shift)))
                        {
                            state.observe_window_key(
                                keyboard.current_focus(),
                                ime_grab,
                                event,
                                modifiers,
                                &keysym,
                            );
                        }
                        if ime_grab
                            && !stale_ime
                            && !modifiers.ctrl
                            && !modifiers.alt
                            && !modifiers.logo
                            && !modifiers.iso_level3_shift
                            && !modifiers.iso_level5_shift
                            && keysym
                                .modified_sym()
                                .key_char()
                                .is_some_and(|ch| !ch.is_control())
                        {
                            if let (Some(field), Some(source)) =
                                (state.remote_text_input.ordinary_field(), event.source)
                            {
                                state.ime_gate.echoes.sent(field, source, event);
                            }
                        }
                        if event.state == KeyState::Pressed {
                            // Bind the exact chord at delivery, before the modifiers
                            // can be released. Only Files content pairs may use it.
                            if modifiers.ctrl || modifiers.logo {
                                if let Some(delivery) = state.shell_input_delivery.as_mut() {
                                    delivery.files_open = crate::shell_input::files_open_shortcut(
                                        modifiers,
                                        keysym.raw_latin_sym_or_raw_current_sym(),
                                    );
                                }
                            }
                            state.remember_clipboard_copy(
                                &keyboard,
                                event.source,
                                modifiers,
                                &keysym,
                            );
                        }
                        if let Some((target, mods)) = projected {
                            // An asynchronous IME echo can restore Super before
                            // client-side repeat starts. Deliver the non-text
                            // command as one pair on this exact, non-composing
                            // focus, like a protected paste. Do not mutate XKB,
                            // a grab, or the physical keys held by Smithay.
                            let seat = state.seat.clone();
                            let physical = keyboard.modifier_state();
                            keyboard.with_pressed_keysyms(|held| {
                                if let Some(up) =
                                    held.into_iter().find(|sym| sym.raw_code() == event.code)
                                {
                                    target.modifiers(&seat, state, mods, serial);
                                    target.key(
                                        &seat,
                                        state,
                                        keysym,
                                        KeyState::Pressed,
                                        serial,
                                        event.time,
                                    );
                                    target.key(
                                        &seat,
                                        state,
                                        up,
                                        KeyState::Released,
                                        SERIAL_COUNTER.next_serial(),
                                        event.time,
                                    );
                                    target.modifiers(
                                        &seat,
                                        state,
                                        physical,
                                        SERIAL_COUNTER.next_serial(),
                                    );
                                }
                            });
                            state.ime_gate.intercepted_chords.insert(event.code);
                            return FilterResult::Intercept(());
                        }
                        FilterResult::Forward
                    },
                );
            },
        );
    }

    pub(crate) fn receive_ime_key(&mut self, event: KeyEvent) {
        self.refresh_ime_gate();
        if self.ime_gate.suppressed.contains(&event.code) {
            if event.state == KeyState::Released {
                self.ime_gate.suppressed.remove(&event.code);
            }
            return;
        }
        if let Some(pending) = self.ime_gate.pending.as_mut() {
            if event.code.raw() == SPACE_KEY && event.state == KeyState::Pressed {
                // Ctrl itself may be queued during a retiring-grab transition,
                // so XKB has not seen it yet. Preserve the trigger's stronger
                // wait even if the old grab disappears before text-input enable.
                let mut held = self.seat.get_keyboard().unwrap().pressed_keys();
                for key in &pending.keys {
                    if key.state == KeyState::Pressed {
                        held.insert(key.code);
                    } else {
                        held.remove(&key.code);
                    }
                }
                pending.trigger |= held.iter().any(|key| matches!(key.raw(), 37 | 105))
                    && !held
                        .iter()
                        .any(|key| matches!(key.raw(), 50 | 62 | 64 | 108 | 133 | 134));
            }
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
            let trigger = event.code.raw() == SPACE_KEY
                && event.state == KeyState::Pressed
                && mods.ctrl
                && !mods.alt
                && !mods.logo
                && !mods.shift;
            let transitioning = self.seat.input_method().keyboard_grabbed()
                || self.ime_gate.grab_generation < self.ime_gate.required_grab_generation;
            if (trigger || transitioning)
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
                    let click = self.ime_gate.click.is_some() && event.state == KeyState::Pressed;
                    if supported && (click || !self.ime_ready_for(&focus)) {
                        if click {
                            self.ime_gate.counters.click_waits += 1;
                        }
                        self.ime_gate.pending = Some(Pending {
                            focus,
                            focus_epoch: self.ime_gate.focus_epoch,
                            ime_epoch: self.ime_gate.ime_epoch,
                            ime_pid: self.input_method_pid.load(Ordering::Relaxed),
                            started: Instant::now(),
                            keys: vec![event],
                            trigger,
                        });
                        self.ime_gate.counters.waits += 1;
                        if !trigger && !click {
                            self.ime_gate.counters.transition_waits += 1;
                        }
                        self.ime_gate.counters.max_pending_keys =
                            self.ime_gate.counters.max_pending_keys.max(1);
                        return;
                    }
                }
            }
        }
        self.forward_key(event);
    }

    // Expire only after a dispatch round, never halfway through an input
    // batch. A busy compositor can receive the field commit within the
    // deadline but see another input source before the Wayland socket.
    pub(crate) fn expire_ime_click(&mut self) {
        if self
            .ime_gate
            .click
            .as_ref()
            .is_none_or(|(_, start)| start.elapsed() < CLICK_LIMIT)
        {
            return;
        }
        // This turn's control pump may have the very first key waiting.
        // Drain already readable client requests before it runs as well.
        self.dispatch_wayland_requests();
        if self.ime_gate.click.take().is_some() && self.ime_gate.pending.is_some() {
            self.ime_gate.counters.click_timeouts += 1;
        }
    }

    pub fn refresh_ime_gate(&mut self) {
        if !self.remote_input.allows_input() {
            self.ime_gate.quarantine();
            return;
        }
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
        } else if self.ime_gate.click.is_some() {
            // The release is still being processed by the focused client.
        } else if self.ime_ready_for(&pending.focus)
            || (!pending.trigger
                && !self.seat.input_method().keyboard_grabbed()
                && self.ime_gate.grab_generation >= self.ime_gate.required_grab_generation)
        {
            self.ime_gate.counters.ready += 1;
            self.flush_ime_gate();
        } else if pending.started.elapsed() >= WAIT_LIMIT {
            self.ime_gate.counters.timeout += 1;
            self.flush_ime_gate();
        }
    }

    pub(crate) fn discard_pending_ime_keys(&mut self) {
        self.ime_gate.reset_click();
        if self.ime_gate.pending.is_some() {
            self.cancel_ime_gate();
        }
    }

    /// Drain a retired Shell keyboard borrow after claiming or fencing the
    /// held host keys. Never dispatch releases into a control or returning app.
    pub(crate) fn drain_dock_keyboard_seat(&mut self, time: u32) {
        let keyboard = self.seat.get_keyboard().unwrap();
        keyboard.unset_grab(self);
        keyboard.set_focus(self, None, SERIAL_COUNTER.next_serial());
        self.discard_pending_ime_keys();
        // Their real releases are consumed by SystemKeys, so no suppression
        // entry may survive to eat the next fresh press in the application.
        self.ime_gate.suppressed.clear();
        self.ime_gate.intercepted_chords.clear();
        let mut held = keyboard.pressed_keys();
        held.extend(keyboard.forwarded_pressed_keys());
        for code in held {
            keyboard.input::<(), _>(
                self,
                code,
                KeyState::Released,
                SERIAL_COUNTER.next_serial(),
                time,
                |_, _, _| FilterResult::Forward,
            );
        }
    }

    pub fn release_host_keys(&mut self) {
        self.clipboard_copy = None;
        self.protected_paste = None;
        self.overview_host_focus_lost();
        self.launch_intents.revoke_foreground();
        // The wallpaper menu also borrows focus. Close its grab when the
        // host loses focus, before a retired key can reach the returning app.
        let popup_return = self
            .dock_context_return()
            .or_else(|| self.shell_popup_return(|root| self.is_wallpaper(root)));
        self.cancel_dock_keyboard();
        self.shell_input.revoke();
        if !self.remote_input.enabled() {
            self.native_host_keys
                .capture_cancelled(self.shell_input.cancelled_host_keys());
        }
        self.shell_input_delivery = None;
        self.cancel_pending_activation();
        if !self.remote_input.allows_input() {
            return;
        }
        self.cancel_switcher_input();
        if let Some(target) = popup_return {
            if let Some(grab) = self.popup_grab.as_mut() {
                grab.ungrab(smithay::desktop::PopupUngrabStrategy::All);
            }
            self.release_popup_grab();
            self.drain_dock_keyboard_seat(self.start_time.elapsed().as_millis() as u32);
            self.system_keys.reset();
            if let Some(target) = target {
                self.restore_remote_focus(target);
            }
            return;
        }
        self.discard_pending_ime_keys();
        let held = self.seat.get_keyboard().unwrap().pressed_keys();
        for code in held {
            self.forward_key(KeyEvent {
                code,
                state: KeyState::Released,
                time: self.start_time.elapsed().as_millis() as u32,
                source: None,
                origin: None,
                gesture: None,
            });
        }
        self.ime_gate.suppressed.clear();
        self.system_keys.reset();
    }

    fn take_ime_gate(&mut self) -> Pending {
        self.ime_gate.reset_click();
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
                        // Cancellation cleanup must not authorize a new action
                        // if the receiving focus has changed in the meantime.
                        self.forward_key(KeyEvent {
                            source: None,
                            origin: None,
                            gesture: None,
                            ..event
                        });
                    }
                }
            }
        }
    }
}

pub(crate) fn chromium_window(focus: &KeyboardFocus) -> bool {
    focus.wayland_app_matches(chromium_app_id)
}

pub(crate) fn chromium_app_id(id: &str) -> bool {
    matches!(
        id,
        "chromium"
            | "chromium-browser"
            | "org.chromium.Chromium"
            | "google-chrome"
            | "google-chrome-stable"
            | "com.google.Chrome"
    ) || id.starts_with("chrome-")
}

#[cfg(test)]
mod popup_keys {
    use super::*;

    #[test]
    fn command_release_stays_with_the_popup_across_ime_grabs() {
        let mut gate = ImeGate::default();
        let popup = SERIAL_COUNTER.next_serial();
        let enter = 36u32.into();
        let left = 113u32.into();
        assert!(gate.direct_popup_command(popup, enter, KeyState::Pressed, false));
        assert!(gate.direct_popup_command(popup, left, KeyState::Pressed, false));
        gate.clear_text_fields();
        gate.grab_generation += 1;
        assert!(gate.direct_popup_command(popup, enter, KeyState::Pressed, true));
        assert!(gate.direct_popup_command(popup, enter, KeyState::Released, true));
        assert!(!gate.direct_popup_command(popup, enter, KeyState::Released, true));
        assert!(gate.direct_popup_command(popup, left, KeyState::Released, false));
        assert!(!gate.direct_popup_command(popup, enter, KeyState::Pressed, true));
        assert!(!gate.direct_popup_command(popup, enter, KeyState::Released, false));
        assert!(!gate.direct_popup_command(popup, 38u32.into(), KeyState::Pressed, false));
    }

    #[test]
    fn release_does_not_cross_focus_popup_or_remote_input_retirement() {
        let mut gate = ImeGate::default();
        let first = SERIAL_COUNTER.next_serial();
        let next = SERIAL_COUNTER.next_serial();
        let escape = 9u32.into();
        assert!(gate.direct_popup_command(first, escape, KeyState::Pressed, false));
        assert!(!gate.direct_popup_command(next, escape, KeyState::Released, true));
        assert!(gate.direct_popup_command(next, escape, KeyState::Pressed, false));
        gate.focus_changed();
        assert!(!gate.direct_popup_command(next, escape, KeyState::Released, true));
        assert!(gate.direct_popup_command(next, escape, KeyState::Pressed, false));
        gate.quarantine();
        assert!(!gate.direct_popup_command(next, escape, KeyState::Released, true));
    }
}
