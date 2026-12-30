use std::{
    os::fd::OwnedFd,
    rc::Rc,
    sync::Arc,
    time::{Duration, Instant},
};

use smithay::{
    backend::input::{KeyState, Keycode},
    input::keyboard::{KeyboardHandle, KeyboardTarget, ModifiersState},
    reexports::wayland_server::{
        backend::{ClientId, ObjectId},
        Resource,
    },
    utils::{Serial, SERIAL_COUNTER},
    wayland::selection::{
        current_core_clipboard_source, data_device::request_data_device_client_selection,
        SelectionSource,
    },
};

use crate::{
    clipboard_history::{
        sensitive_clipboard_marker, ClipboardCapture, ClipboardReadError, TEXT_TYPES,
    },
    focus::KeyboardFocus,
    ime_gate::KeyEvent,
    remote_input::InputSource,
    Luma,
};

mod bindings;
pub(crate) use bindings::{chromium_clipboard_window, paste_binding};

const PASTE_TIMEOUT: Duration = Duration::from_secs(1);
// Chromium can read the same text more than once during one paste. Keep a
// bounded copy for that gesture so repeat reads need no new source request.
const MAX_PASTE_CAPTURE: usize = 1024 * 1024;

pub(crate) fn sensitive_plain_clipboard(mimes: &[String]) -> bool {
    mimes.iter().any(|mime| sensitive_clipboard_marker(mime))
        && mimes.iter().all(|mime| {
            sensitive_clipboard_marker(mime)
                || TEXT_TYPES
                    .iter()
                    .any(|kind| mime.eq_ignore_ascii_case(kind))
                || matches!(
                    mime.as_str(),
                    "UTF8_STRING" | "COMPOUND_TEXT" | "STRING" | "TEXT" | "SAVE_TARGETS"
                )
        })
}

#[derive(Clone, Copy)]
enum PasteWait {
    Sensitive,
    CopyPublication,
    TextSnapshot,
}

pub(crate) struct ProtectedPaste {
    wait: PasteWait,
    generation: u64,
    source: ObjectId,
    input_source: InputSource,
    focus: KeyboardFocus,
    focus_epoch: u64,
    ime_epoch: u64,
    ime_grab: Option<Serial>,
    recipient: ClientId,
    key: Keycode,
    modifiers: ModifiersState,
    time: u32,
    started: Instant,
    replayed: Option<Instant>,
    formats: Vec<(String, PasteFormat)>,
}

enum PasteFormat {
    Reading(ClipboardCapture),
    Text(Arc<str>),
    Stream {
        capture: Option<ClipboardCapture>,
        identity: Rc<()>,
    },
    Unusable,
}

impl PasteFormat {
    fn poll(self, now: Instant, acquisition_expired: bool) -> Self {
        let Self::Reading(mut capture) = self else {
            return self;
        };
        if acquisition_expired {
            return Self::Unusable;
        }
        match capture.ready_paste_text(now) {
            Ok(None) => Self::Reading(capture),
            Ok(Some(text)) if !text.is_empty() => Self::Text(text.into()),
            Err(ClipboardReadError::TooLarge) => Self::Stream {
                capture: Some(capture),
                identity: Rc::new(()),
            },
            Ok(Some(_)) | Err(ClipboardReadError::Unavailable) => Self::Unusable,
        }
    }

    fn usable(&self) -> bool {
        matches!(self, Self::Text(_) | Self::Stream { .. })
    }
}

impl Luma {
    // A switcher's next Ctrl+V can beat the source's set_selection or
    // publication of a text snapshot. Never paste the previous selection.
    pub(crate) fn defer_pending_paste(
        &mut self,
        keyboard: &KeyboardHandle<Self>,
        modifiers: ModifiersState,
        event: KeyEvent,
        known_binding: bool,
    ) -> bool {
        if self.session_locked() {
            return false;
        }
        let (Some(input_source), Some(focus)) = (event.source, keyboard.current_focus()) else {
            return false;
        };
        // Preserve the generic cross-window Ctrl+V path. Only a verified
        // paste binding can bypass an IME grab or defer a modified chord.
        // Plain Ctrl+V in Luma Terminal is quoted insert.
        if !known_binding
            && (modifiers.shift
                || modifiers.logo
                || keyboard.is_grabbed()
                || focus.wayland_app_matches(|id| id == "org.luma.Terminal")
                || !matches!(focus, KeyboardFocus::Wayland(_)))
        {
            return false;
        }
        let (source, wait) = if let Some(surface) = self.pending_copy_surface() {
            (surface.id(), PasteWait::CopyPublication)
        } else if let Some((snapshot, true)) = self.paste_snapshot() {
            (snapshot.id(), PasteWait::TextSnapshot)
        } else {
            return false;
        };
        // With an actual snapshot, even a same-client paste must wait
        // until its new offer has been advertised. A pending Ctrl+C alone
        // isn't proof that the client will change its own selection.
        if source.same_client_as(&focus.surface().id())
            && (!known_binding || matches!(wait, PasteWait::CopyPublication))
        {
            return false;
        }
        let ime_grab = self.paste_ime_grab(&focus);
        if keyboard.is_grabbed() && ime_grab.is_none() {
            return false;
        }
        let Some(recipient) = focus.surface().client() else {
            return false;
        };
        self.protected_paste = Some(ProtectedPaste {
            wait,
            generation: self.clipboard_generation,
            source,
            input_source,
            focus,
            focus_epoch: self.ime_gate.focus_epoch(),
            ime_epoch: self.ime_gate.ime_epoch,
            ime_grab,
            recipient: recipient.id(),
            key: event.code,
            modifiers,
            time: event.time,
            started: Instant::now(),
            replayed: None,
            formats: Vec::new(),
        });
        true
    }

    pub(crate) fn paste_selection_changed(&mut self, source: Option<&SelectionSource>) {
        let Some(mut paste) = self.protected_paste.take() else {
            return;
        };
        let Some(source) = source else { return };
        // Only the original client's authorized, still pending copy can
        // replace this generation. Any other clipboard change cancels it.
        if matches!(paste.wait, PasteWait::CopyPublication)
            && paste.generation == self.clipboard_generation
            && self
                .pending_copy_surface()
                .is_some_and(|surface| surface.id() == paste.source)
            && paste.source.same_client_as(&source.id())
        {
            paste.wait = PasteWait::TextSnapshot;
            paste.generation += 1;
            paste.source = source.id();
            self.protected_paste = Some(paste);
        }
    }

    pub(crate) fn begin_protected_paste(
        &mut self,
        keyboard: &KeyboardHandle<Self>,
        modifiers: ModifiersState,
        event: KeyEvent,
    ) -> bool {
        if self.session_locked() {
            return false;
        }
        let (Some(input_source), Some(focus)) = (event.source, keyboard.current_focus()) else {
            return false;
        };
        let ime_grab = self.paste_ime_grab(&focus);
        if keyboard.is_grabbed() && ime_grab.is_none() {
            return false;
        }
        let (Some(recipient), Some(source)) = (
            focus.surface().client(),
            current_core_clipboard_source(&self.seat),
        ) else {
            return false;
        };
        let mimes = source.mime_types();
        if !sensitive_plain_clipboard(&mimes) {
            return false;
        }
        let mut formats = Vec::new();
        for kind in TEXT_TYPES {
            if let Some(mime) = mimes.iter().find(|mime| mime.eq_ignore_ascii_case(kind)) {
                let Ok(mut capture) = self.request_clipboard_capture(mime, MAX_PASTE_CAPTURE)
                else {
                    return true;
                };
                capture.wake_on_readable(&self.loop_handle);
                formats.push((mime.clone(), PasteFormat::Reading(capture)));
            }
        }
        if formats.is_empty() {
            return false;
        }
        self.protected_paste = Some(ProtectedPaste {
            wait: PasteWait::Sensitive,
            generation: self.clipboard_generation,
            source: source.id(),
            input_source,
            focus,
            focus_epoch: self.ime_gate.focus_epoch(),
            ime_epoch: self.ime_gate.ime_epoch,
            ime_grab,
            recipient: recipient.id(),
            key: event.code,
            modifiers,
            time: event.time,
            started: Instant::now(),
            replayed: None,
            formats,
        });
        true
    }

    pub(crate) fn cancel_pending_protected_paste(&mut self) {
        self.protected_paste
            .take_if(|paste| paste.replayed.is_none());
    }

    fn protected_paste_is_current(&self, paste: &ProtectedPaste) -> bool {
        !self.session_locked()
            && self.clipboard_generation == paste.generation
            && self.remote_input.input_source() == Some(paste.input_source)
            && self.ime_gate.focus_epoch() == paste.focus_epoch
            && self.ime_gate.ime_epoch == paste.ime_epoch
            && paste.focus.surface().is_alive()
            && self.seat.get_keyboard().is_some_and(|keyboard| {
                keyboard.current_focus().as_ref() == Some(&paste.focus)
                    && match paste.ime_grab {
                        Some(serial) => self.paste_ime_grab(&paste.focus) == Some(serial),
                        None => !keyboard.is_grabbed(),
                    }
            })
    }

    pub(crate) fn refresh_protected_paste(&mut self) {
        let Some(mut paste) = self.protected_paste.take() else {
            return;
        };
        let now = Instant::now();
        // After Super+Tab the first paste can arrive before the new
        // surface enables text input. Only its first, ordinary field can
        // finish activating while we wait for publication. Never transfer
        // a sensitive read or a gesture already bound to another grab.
        if paste.ime_grab.is_none()
            && !matches!(paste.wait, PasteWait::Sensitive)
            && self.ime_gate.first_grab_since_focus()
            && self.remote_text_input.ordinary_field().is_some()
        {
            paste.ime_grab = self.paste_ime_grab(&paste.focus);
        }
        if !self.protected_paste_is_current(&paste) {
            return;
        }
        if let Some(replayed) = paste.replayed {
            if now.duration_since(replayed) < PASTE_TIMEOUT {
                self.protected_paste = Some(paste);
            }
            return;
        }
        let acquisition_expired = now.duration_since(paste.started) >= PASTE_TIMEOUT;
        if !matches!(paste.wait, PasteWait::Sensitive) {
            if acquisition_expired {
                return;
            }
            let waiting = match paste.wait {
                PasteWait::CopyPublication => {
                    if !self
                        .pending_copy_surface()
                        .is_some_and(|surface| surface.id() == paste.source)
                    {
                        return;
                    }
                    true
                }
                PasteWait::TextSnapshot => {
                    let Some((snapshot, deferred)) = self.paste_snapshot() else {
                        return;
                    };
                    // Smithay intentionally hides the core offer until
                    // finish_deferred_clipboard_selection advertises it.
                    if snapshot.id() != paste.source
                        || (!deferred
                            && !current_core_clipboard_source(&self.seat)
                                .is_some_and(|s| s.id() == paste.source))
                    {
                        return;
                    }
                    deferred
                }
                PasteWait::Sensitive => unreachable!(),
            };
            if waiting
                || self
                    .seat
                    .get_keyboard()
                    .unwrap()
                    .pressed_keys()
                    .contains(&paste.key)
            {
                self.protected_paste = Some(paste);
            } else {
                self.replay_paste(paste, now);
            }
            return;
        }
        // At the deadline, fall back to text captured before it. A stalled
        // representation must not discard the other completed one.
        for (_, format) in &mut paste.formats {
            *format =
                std::mem::replace(format, PasteFormat::Unusable).poll(now, acquisition_expired);
        }
        if matches!(paste.formats.first(), Some((_, PasteFormat::Stream { .. }))) {
            // A producer can send formats in sequence. Let the preferred
            // pipe drain even if an alternate is still waiting for its turn.
            for (_, alternate) in paste.formats.iter_mut().skip(1) {
                if matches!(alternate, PasteFormat::Reading(_)) {
                    *alternate = PasteFormat::Unusable;
                }
            }
        }
        let keyboard = self.seat.get_keyboard().unwrap();
        if paste
            .formats
            .iter()
            .any(|(_, format)| matches!(format, PasteFormat::Reading(_)))
            || keyboard.pressed_keys().contains(&paste.key)
        {
            if !acquisition_expired {
                self.protected_paste = Some(paste);
            }
            return;
        }
        if !paste.formats.iter().any(|(_, format)| format.usable()) {
            return;
        }

        self.replay_paste(paste, now);
    }

    fn replay_paste(&mut self, mut paste: ProtectedPaste, now: Instant) {
        let keyboard = self.seat.get_keyboard().unwrap();
        let focus = paste.focus.clone();
        let seat = self.seat.clone();
        let current_modifiers = keyboard.modifier_state();
        let modifiers = paste.modifiers;
        let ime_grab = paste.ime_grab.is_some();
        let key = paste.key;
        let time = paste
            .time
            .wrapping_add(now.duration_since(paste.started).as_millis() as u32);
        if matches!(paste.wait, PasteWait::Sensitive) {
            paste.replayed = Some(now);
            self.protected_paste = Some(paste);
        }
        // Replay the original chord on the same Wayland focus. The physical key and modifier
        // state is left alone, including when those keys were released during acquisition.
        if ime_grab || current_modifiers != modifiers {
            focus.modifiers(&seat, self, modifiers, SERIAL_COUNTER.next_serial());
        }
        for state in [KeyState::Pressed, KeyState::Released] {
            let serial = SERIAL_COUNTER.next_serial();
            if ime_grab {
                // The key has already been released. Sending it back through
                // the IME now would interpret it with today's modifiers (often
                // a bare 'v'). Deliver this matched pair to the original
                // field with its captured modifiers, keeping the grab intact.
                keyboard.input_intercept(self, key, state, |data, _, sym| {
                    focus.key(&seat, data, sym, state, serial, time);
                });
            } else {
                keyboard.input_forward(self, key, state, serial, time, false);
            }
        }
        if ime_grab || current_modifiers != modifiers {
            focus.modifiers(&seat, self, current_modifiers, SERIAL_COUNTER.next_serial());
        }
    }

    pub(crate) fn deliver_protected_paste(
        &mut self,
        source: &SelectionSource,
        recipient: &ClientId,
        offer: Option<&ObjectId>,
        mime: &str,
        fd: OwnedFd,
    ) -> Option<OwnedFd> {
        let current = self.protected_paste.as_ref().is_some_and(|paste| {
            &paste.recipient == recipient
                && offer.is_some() == matches!(paste.focus, KeyboardFocus::Wayland(_))
                && paste.source == source.id()
                && paste
                    .replayed
                    .is_some_and(|time| time.elapsed() < PASTE_TIMEOUT)
                && self.protected_paste_is_current(paste)
        });
        let Some(paste) = self.protected_paste.as_mut().filter(|_| current) else {
            return Some(fd);
        };
        let Some(requested) = paste.formats.iter().position(|(kind, _)| kind == mime) else {
            return Some(fd);
        };
        let index = if paste.formats[requested].1.usable() {
            requested
        } else {
            paste
                .formats
                .iter()
                .position(|(_, format)| format.usable())?
        };
        let all_usable = paste.formats.iter().all(|(_, format)| format.usable());
        let (selected, data) = &mut paste.formats[index];
        let selected = selected.clone();
        let fd = match data {
            PasteFormat::Text(text) => {
                let text = text.clone();
                self.try_queue_clipboard_text(fd, text, Instant::now())?
            }
            PasteFormat::Stream { capture, identity } => {
                let capture = capture.take();
                let identity = identity.clone();
                match capture {
                    Some(capture) => {
                        self.resume_captured_clipboard_read(capture, identity, recipient, fd)?
                    }
                    None => self.join_captured_clipboard_read(&identity, fd)?,
                }
            }
            PasteFormat::Reading(_) | PasteFormat::Unusable => return None,
        };
        if selected == mime && all_usable {
            return Some(fd);
        }

        // Use the established relay without retrying a representation this
        // gesture already found unusable, including after a redirected read.
        let fd = match offer {
            Some(offer) => {
                self.relay_clipboard_read(source, recipient, offer, &selected, fd, false)?
            }
            None => fd,
        };
        let _ = request_data_device_client_selection(&self.seat, selected, fd);
        None
    }

    pub(crate) fn deliver_x11_protected_paste(
        &mut self,
        mime: &str,
        fd: OwnedFd,
    ) -> Option<OwnedFd> {
        let Some(paste) = self
            .protected_paste
            .as_ref()
            .filter(|p| matches!(p.focus, KeyboardFocus::X11(..)))
        else {
            return Some(fd);
        };
        let recipient = paste.recipient.clone();
        let source = current_core_clipboard_source(&self.seat)?;
        self.deliver_protected_paste(&source, &recipient, None, mime, fd)
    }
}
