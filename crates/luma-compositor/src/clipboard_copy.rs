//! Allow a delivered copy or cut to finish across a focus change.

use std::time::{Duration, Instant};

use smithay::{
    backend::input::{KeyState, Keycode},
    input::keyboard::{KeyboardHandle, KeysymHandle, ModifiersState},
    reexports::wayland_server::{backend::ObjectId, protocol::wl_surface::WlSurface, Resource},
    utils::Serial,
    wayland::selection::SelectionSource,
};

use crate::{focus::KeyboardFocus, remote_input::InputSource, Luma};

const COPY_TIMEOUT: Duration = Duration::from_secs(2);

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

impl ClipboardCopy {
    pub(crate) fn matches_publication(&self, source: &SelectionSource, state: &Luma) -> bool {
        self.press.is_some()
            && self.surface.is_alive()
            && self.surface.id().same_client_as(&source.id())
            && self.generation == state.clipboard_generation
            && self.started.elapsed() < COPY_TIMEOUT
            && Some(self.source) == state.remote_input.input_source()
    }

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

    pub(crate) fn left(&mut self, surface: &WlSurface, serial: Serial) {
        // GTK can use the leave serial when the copy key and leave arrived in one batch.
        if self.surface == *surface && self.press.is_some() && self.leave.is_none() {
            self.leave = Some(serial);
        }
    }
}

impl Luma {
    pub(crate) fn remember_clipboard_copy(
        &mut self,
        keyboard: &KeyboardHandle<Self>,
        source: Option<InputSource>,
        modifiers: &ModifiersState,
        keysym: KeysymHandle<'_>,
    ) {
        if !modifiers.ctrl
            || modifiers.alt
            || modifiers.shift
            || modifiers.logo
            || modifiers.iso_level3_shift
            || modifiers.iso_level5_shift
            || !matches!(
                keysym
                    .raw_latin_sym_or_raw_current_sym()
                    .and_then(|sym| sym.key_char()),
                Some('c' | 'x')
            )
        {
            return;
        }
        let Some(source) =
            source.filter(|source| Some(*source) == self.remote_input.input_source())
        else {
            return;
        };
        // The key may go through the IME first. Delivery to this surface confirms the intent.
        self.clipboard_copy = None;
        let Some(KeyboardFocus::Wayland(surface)) = keyboard.current_focus() else {
            return;
        };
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
