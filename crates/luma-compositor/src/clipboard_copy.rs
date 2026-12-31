//! Allow a delivered copy or cut to finish across a focus change.

use std::{
    collections::{HashSet, VecDeque},
    time::{Duration, Instant},
};

use smithay::{
    backend::input::{KeyState, Keycode},
    input::keyboard::{KeyboardHandle, KeysymHandle, ModifiersState},
    reexports::{
        calloop::timer::{TimeoutAction, Timer},
        wayland_server::{backend::ObjectId, protocol::wl_surface::WlSurface, Resource},
    },
    utils::Serial,
    wayland::selection::SelectionSource,
};

use crate::{
    focus::KeyboardFocus,
    ime_gate::{KeyEvent, MAX_KEYS, WAIT_LIMIT},
    remote_input::InputSource,
    Luma,
};

const COPY_TIMEOUT: Duration = Duration::from_secs(2);
const MAX_DEPARTED_COPIES: usize = 32;

// The IME may still be returning Ctrl+C/X when Super+Tab is released.
// Keep the original focus until delivery. Once the press is acknowledged,
// the usual delayed-publication path can handle even a stopped source.
pub(crate) struct CopySwitch {
    deadline: Instant,
    source: InputSource,
    focus_epoch: u64,
    grab: Serial,
    revision: u64,
    target: u64,
    delivered: bool,
    keys: Vec<KeyEvent>,
}

impl CopySwitch {
    pub(crate) fn acknowledge(&mut self, copy: &ClipboardCopy, serial: Serial) {
        self.delivered |= copy.press == Some(serial);
    }
}

pub(crate) struct ClipboardCopy {
    surface: WlSurface,
    key: Keycode,
    source: InputSource,
    generation: u64,
    started: Instant,
    press: Option<Serial>,
    release: Option<Serial>,
    leave: Option<Serial>,
}

// A slow client can regain focus before processing the copy that preceded
// its leave. Keep the delivered serials even if a new copy takes its place.
struct DepartedCopy {
    surface: ObjectId,
    serials: [Option<Serial>; 3],
    generation: u64,
}

#[derive(Default)]
pub(crate) struct DepartedCopies {
    pending: VecDeque<DepartedCopy>,
    pub(crate) cancelled: HashSet<ObjectId>,
}

impl ClipboardCopy {
    pub(crate) fn retired_own_source(&mut self, source: &SelectionSource, generation: u64) -> bool {
        if self.generation == generation && self.surface.id().same_client_as(&source.id()) {
            // GTK can destroy its previous clipboard source before publishing the replacement.
            self.generation += 1;
            return true;
        }
        false
    }

    pub(crate) fn delivered(
        &mut self,
        surface: &WlSurface,
        key: Keycode,
        state: KeyState,
        serial: Serial,
    ) {
        if self.surface != *surface || self.key != key || self.leave.is_some() {
            return;
        }
        match state {
            KeyState::Pressed if self.press.is_none() => self.press = Some(serial),
            KeyState::Released if self.press.is_some() => self.release = Some(serial),
            _ => {}
        }
    }

    pub(crate) fn left(
        &mut self,
        surface: &WlSurface,
        serial: Serial,
        copies: &mut DepartedCopies,
    ) {
        // GTK can use the leave serial when the copy key and leave arrived in one batch.
        if self.surface == *surface && self.press.is_some() && self.leave.is_none() {
            self.leave = Some(serial);
            // A copy with an empty selection need never publish a source.
            if copies.pending.len() == MAX_DEPARTED_COPIES {
                copies.pending.pop_front();
            }
            copies.pending.push_back(DepartedCopy {
                surface: surface.id(),
                serials: [self.press, self.release, self.leave],
                generation: self.generation,
            });
        }
    }
}

impl Luma {
    pub(crate) fn superseded_copy(&mut self, device: &ObjectId, serial: Serial) -> bool {
        let pending = &mut self.departed_copies.pending;
        let Some(idx) = pending.iter().position(|copy| {
            copy.surface.same_client_as(device) && copy.serials.contains(&Some(serial))
        }) else {
            return false;
        };
        let copy = &pending[idx];
        // GTK may retire its own old source while publishing the new one.
        // In that case retired_own_source advanced this very copy as well.
        let superseded = copy.generation != self.clipboard_generation
            && !self.clipboard_copy.as_ref().is_some_and(|live| {
                live.generation == self.clipboard_generation
                    && live.surface.id() == copy.surface
                    && live.press == copy.serials[0]
            });
        // A toolkit can submit multiple sources for one gesture. A rejected
        // request must not make the other serials valid again.
        if !superseded {
            pending.remove(idx);
        }
        superseded
    }

    pub(crate) fn defer_switch_for_copy(&mut self) -> bool {
        let Some(copy) = self.clipboard_copy.as_ref() else {
            return false;
        };
        let deadline = copy.started + WAIT_LIMIT;
        if copy.press.is_some()
            || deadline <= Instant::now()
            || self.remote_input.input_source() != Some(copy.source)
            || !self.system_keys.physical_idle()
            || self.remote_text_input.ordinary_field().is_none()
        {
            return false;
        }
        let focus = KeyboardFocus::Wayland(copy.surface.clone());
        let (Some(grab), Some(target)) =
            (self.paste_ime_grab(&focus), self.switcher.selected_entry())
        else {
            return false;
        };
        if self
            .loop_handle
            .insert_source(Timer::from_deadline(deadline), |_, _, _| {
                TimeoutAction::Drop
            })
            .is_err()
        {
            return false;
        }
        self.switcher.pending_copy = Some(Box::new(CopySwitch {
            deadline,
            source: copy.source,
            focus_epoch: self.ime_gate.focus_epoch(),
            grab,
            revision: self.switcher.selection_revision,
            target: target.window,
            delivered: false,
            keys: Vec::new(),
        }));
        true
    }

    pub(crate) fn queue_after_copy(&mut self, event: KeyEvent) -> bool {
        let Some(wait) = self.switcher.pending_copy.as_mut() else {
            return false;
        };
        if self.system_keys.is_cancel_marker(event.code) || wait.keys.len() == MAX_KEYS {
            self.cancel_switcher_input();
            return !self.system_keys.is_cancel_marker(event.code);
        }
        wait.keys.push(event);
        true
    }

    pub(crate) fn refresh_copy_switch(&mut self) {
        let Some(wait) = self.switcher.pending_copy.as_ref() else {
            return;
        };
        if self.ime_gate.focus_epoch() != wait.focus_epoch
            || self.remote_input.input_source() != Some(wait.source)
            || self.switcher.selection_revision != wait.revision
            || !self.switcher_pointer_ready()
            || self.session_locked()
        {
            self.cancel_switcher_input();
            return;
        }
        if !wait.delivered
            && Instant::now() < wait.deadline
            && self.clipboard_copy.as_ref().is_some_and(|copy| {
                self.paste_ime_grab(&KeyboardFocus::Wayland(copy.surface.clone()))
                    == Some(wait.grab)
            })
        {
            return;
        }
        let wait = self.switcher.pending_copy.take().unwrap();
        if self.confirm_switcher()
            && wait.delivered
            && self
                .active_window
                .as_ref()
                .and_then(|w| self.window_ids.get(w))
                == Some(&wait.target)
        {
            for event in wait.keys {
                self.receive_key(event);
            }
        }
    }

    pub(crate) fn remember_clipboard_copy(
        &mut self,
        keyboard: &KeyboardHandle<Self>,
        source: Option<InputSource>,
        modifiers: &ModifiersState,
        keysym: &KeysymHandle<'_>,
    ) {
        if modifiers.ctrl == modifiers.logo
            || modifiers.alt
            || modifiers.iso_level3_shift
            || modifiers.iso_level5_shift
        {
            return;
        }
        let Some(letter @ ('c' | 'x')) = keysym
            .raw_latin_sym_or_raw_current_sym()
            .and_then(|sym| sym.key_char())
        else {
            return;
        };
        let Some(source) =
            source.filter(|source| Some(*source) == self.remote_input.input_source())
        else {
            return;
        };
        // The key may go through the IME first. Delivery to this surface confirms the intent.
        self.clipboard_copy = None;
        let Some(focus) = keyboard.current_focus() else {
            return;
        };
        let terminal = focus.wayland_app_matches(|id| id == "org.luma.Terminal");
        let copy = if terminal {
            // Ctrl+C interrupts a foreground command. Ctrl+X is shell input.
            letter == 'c' && modifiers.shift != modifiers.logo
        } else {
            !modifiers.shift
                && (modifiers.ctrl || focus.wayland_app_matches(|id| id == "org.luma.Probe"))
        };
        let KeyboardFocus::Wayland(surface) = focus else {
            return;
        };
        if !copy {
            return;
        }
        let Some(client) = surface.client() else {
            return;
        };
        if keyboard.client_keyboards(&client).next().is_none() {
            return;
        }
        self.clipboard_copy = Some(ClipboardCopy {
            surface,
            key: keysym.raw_code(),
            source,
            generation: self.clipboard_generation,
            started: Instant::now(),
            press: None,
            release: None,
            leave: None,
        });
    }

    pub(crate) fn pending_copy_surface(&self) -> Option<WlSurface> {
        let copy = self.clipboard_copy.as_ref()?;
        self.allow_delayed_clipboard_copy(&copy.surface.id(), copy.press?)
            .then(|| copy.surface.clone())
    }

    pub(crate) fn allow_delayed_clipboard_copy(&self, device: &ObjectId, serial: Serial) -> bool {
        !self.session_locked()
            && self.clipboard_copy.as_ref().is_some_and(|copy| {
                copy.surface.is_alive()
                    && copy.surface.id().same_client_as(device)
                    && copy.leave.is_some()
                    && [copy.press, copy.release, copy.leave].contains(&Some(serial))
                    && copy.started.elapsed() < COPY_TIMEOUT
                    && copy.generation == self.clipboard_generation
                    && Some(copy.source) == self.remote_input.input_source()
            })
    }
}
