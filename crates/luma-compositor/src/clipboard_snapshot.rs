use std::{os::fd::OwnedFd, sync::Arc, time::Instant};

use smithay::wayland::selection::{
    current_selection_mime_types, data_device, finish_deferred_clipboard_selection,
    replace_destroyed_clipboard_selection, SelectionHandler, SelectionSource, SelectionTarget,
};

use crate::{
    clipboard_history::{
        clipboard_formats_allowed, ClipboardCapture, SelectionOwner, MAX_BYTES, TEXT_TYPES,
    },
    remote_input::InputSource,
    Luma,
};

pub(crate) struct ClipboardSnapshot {
    generation: u64,
    source: SelectionSource,
    input_source: Option<InputSource>,
    queued: bool,
    deferred: bool,
    empty_mimes: Vec<String>,
    reading: Vec<(String, ClipboardCapture)>,
    text: Vec<(String, Arc<str>)>,
}

impl ClipboardSnapshot {
    fn poll(&mut self) {
        self.reading
            .retain_mut(|(mime, capture)| match capture.poll_text() {
                Ok(Some(text)) => {
                    if !text.is_empty() {
                        self.text.push((mime.clone(), text.into()));
                    } else {
                        self.empty_mimes.push(mime.clone());
                    }
                    false
                }
                Ok(None) => true,
                Err(_) => false,
            });
    }
}

impl Luma {
    pub(crate) fn deferred_clipboard_source(&self) -> Option<&SelectionSource> {
        self.clipboard_snapshot
            .as_ref()
            .filter(|s| s.generation == self.clipboard_generation && s.deferred)
            .map(|s| &s.source)
    }

    pub(crate) fn retain_clipboard_snapshot(&mut self, source: &SelectionSource) -> bool {
        if self.session_locked() {
            return false;
        }
        let Some(snapshot) = self.clipboard_snapshot.as_mut().filter(|snapshot| {
            snapshot.generation == self.clipboard_generation && snapshot.source.id() == source.id()
        }) else {
            return false;
        };
        if !clipboard_formats_allowed(&source.mime_types()) {
            return false;
        }
        // A one-shot source can send and exit before the next compositor tick.
        // Keep text only when its pipe has already reached EOF and decoded successfully.
        snapshot.poll();
        if snapshot.text.is_empty() {
            return false;
        }
        let publish_to_original_lease =
            snapshot.deferred && snapshot.input_source == self.remote_input.input_source();
        let mimes: Vec<_> = snapshot.text.iter().map(|(mime, _)| mime.clone()).collect();
        let generation = self.clipboard_generation + 1;
        if !replace_destroyed_clipboard_selection(
            &self.display_handle,
            &self.seat,
            source,
            mimes.clone(),
            SelectionOwner::Snapshot(generation),
        ) {
            return false;
        }
        snapshot.generation = generation;
        snapshot.deferred = false;
        snapshot.reading.clear();
        self.clipboard_copy = self
            .clipboard_copy
            .take_if(|copy| copy.retired_own_source(source, self.clipboard_generation));
        self.clipboard_generation = generation;
        self.clipboard_retired_generation = None;
        if publish_to_original_lease {
            self.observe_remote_clipboard_selection(Some(&mimes));
        } else {
            // The same copy is still current. Keep bytes already on their way to a reader.
            self.retain_remote_clipboard_text(&mimes);
        }
        self.publish_prepared_xwayland_clipboard(mimes);
        true
    }

    pub(crate) fn paste_snapshot(&self) -> Option<(SelectionSource, bool)> {
        let snapshot = self.clipboard_snapshot.as_ref()?;
        (snapshot.generation == self.clipboard_generation
            && snapshot.input_source == self.remote_input.input_source()
            && (snapshot.deferred || !snapshot.text.is_empty()))
        .then(|| (snapshot.source.clone(), snapshot.deferred))
    }

    pub(crate) fn clipboard_snapshot_queued_for(&self, source: &SelectionSource) -> bool {
        self.clipboard_snapshot.as_ref().is_some_and(|snapshot| {
            snapshot.queued
                && snapshot.generation == self.clipboard_generation
                && snapshot.source.id() == source.id()
        })
    }

    pub(crate) fn capture_clipboard_snapshot(&mut self, source: SelectionSource, mimes: &[String]) {
        if self.session_locked()
            || !source.is_clipboard_data_device()
            || !clipboard_formats_allowed(mimes)
        {
            return;
        }
        let captured: Vec<_> = TEXT_TYPES
            .into_iter()
            .filter_map(|kind| {
                mimes
                    .iter()
                    .find(|mime| mime.eq_ignore_ascii_case(kind))
                    .cloned()
            })
            .collect();
        if captured.is_empty() {
            return;
        }
        let generation = self.clipboard_generation;
        self.clipboard_snapshot = Some(ClipboardSnapshot {
            generation,
            source: source.clone(),
            input_source: self.remote_input.input_source(),
            queued: true,
            deferred: true,
            empty_mimes: Vec::new(),
            reading: Vec::new(),
            text: Vec::new(),
        });
        self.loop_handle.insert_idle(move |state| {
            if state.clipboard_generation != generation || state.session_locked() {
                return;
            }
            let allowed = clipboard_formats_allowed(&source.mime_types());
            let reading: Vec<_> = captured
                .into_iter()
                .filter(|_| allowed)
                .filter_map(|mime| {
                    let capture = state.request_clipboard_capture(&mime, MAX_BYTES).ok()?;
                    Some((mime, capture))
                })
                .collect();
            if let Some(snapshot) = &mut state.clipboard_snapshot {
                snapshot.queued = false;
                snapshot.reading = reading;
            }
        });
    }

    pub(crate) fn refresh_clipboard_snapshot(&mut self) {
        if self.session_locked() {
            self.discard_clipboard_snapshot();
            return;
        }
        let mut ready = None;
        if let Some(snapshot) = &mut self.clipboard_snapshot {
            if snapshot.generation != self.clipboard_generation {
                self.clipboard_snapshot = None;
                return;
            }
            if snapshot.queued {
                return;
            }
            // The sole current generation owns these size-bounded reads. Keep waiting
            // for a slow source until it writes, is replaced, retires, or the seat locks.
            snapshot.poll();
            if snapshot.reading.is_empty() {
                if snapshot.deferred {
                    snapshot.deferred = false;
                    let mimes = snapshot.source.mime_types();
                    if !clipboard_formats_allowed(&mimes) {
                        snapshot.text.clear();
                        snapshot.empty_mimes.clear();
                    }
                    let excluded = std::mem::take(&mut snapshot.empty_mimes);
                    // A consumer may prefer an empty representation over another one
                    // with usable bytes. Advertise only the representations still available.
                    let advertised = mimes.iter().any(|mime| !excluded.contains(mime));
                    ready = Some((
                        snapshot.source.id(),
                        snapshot.input_source,
                        advertised.then_some(excluded),
                    ));
                }
                if snapshot.text.is_empty() {
                    self.clipboard_snapshot = None;
                }
            }
        }
        if let Some((source, input_source, excluded)) = ready {
            let advertise = excluded.is_some();
            if finish_deferred_clipboard_selection(
                &self.display_handle,
                &self.seat,
                &source,
                excluded,
            ) {
                if !advertise {
                    self.new_selection(SelectionTarget::Clipboard, None, self.seat.clone());
                    self.clipboard_retired_generation = Some(self.clipboard_generation);
                    return;
                }
                let mimes = current_selection_mime_types(&self.seat, SelectionTarget::Clipboard);
                if input_source == self.remote_input.input_source() {
                    self.observe_remote_clipboard_selection(mimes.as_deref());
                }
                if let Some(mimes) = mimes {
                    self.publish_prepared_xwayland_clipboard(mimes);
                }
            } else {
                self.clipboard_snapshot = None;
                if current_selection_mime_types(&self.seat, SelectionTarget::Clipboard).is_none() {
                    self.clipboard_retired_generation = Some(self.clipboard_generation);
                }
            }
        }
    }

    pub(crate) fn discard_clipboard_snapshot(&mut self) {
        if let Some(snapshot) = self.clipboard_snapshot.take() {
            if snapshot.generation != self.clipboard_generation {
                return;
            }
            let retained = data_device::current_data_device_selection_userdata(&self.seat)
                .is_some_and(|owner| matches!(&*owner, SelectionOwner::Snapshot(generation) if *generation == snapshot.generation));
            if retained {
                data_device::clear_data_device_selection(&self.display_handle, &self.seat);
            }
            if retained
                || (snapshot.deferred
                    && finish_deferred_clipboard_selection(
                        &self.display_handle,
                        &self.seat,
                        &snapshot.source.id(),
                        None,
                    ))
            {
                self.new_selection(SelectionTarget::Clipboard, None, self.seat.clone());
                self.clipboard_retired_generation = Some(self.clipboard_generation);
            }
        }
    }

    pub(crate) fn send_clipboard_snapshot(
        &mut self,
        source: &SelectionSource,
        mime: &str,
        fd: OwnedFd,
    ) -> Option<OwnedFd> {
        self.refresh_clipboard_snapshot();
        if self
            .clipboard_snapshot
            .as_ref()
            .is_some_and(|snapshot| snapshot.source.id() == source.id())
        {
            self.deliver_clipboard_snapshot(self.clipboard_generation, mime, fd)
        } else {
            Some(fd)
        }
    }

    pub(crate) fn deliver_clipboard_snapshot(
        &mut self,
        generation: u64,
        mime: &str,
        fd: OwnedFd,
    ) -> Option<OwnedFd> {
        let text = self
            .clipboard_snapshot
            .as_ref()
            .filter(|snapshot| {
                generation == snapshot.generation
                    && generation == self.clipboard_generation
                    && !self.session_locked()
                    && clipboard_formats_allowed(&snapshot.source.mime_types())
            })
            .and_then(|snapshot| snapshot.text.iter().find(|(kind, _)| kind == mime));
        if let Some((_, text)) = text {
            self.try_queue_clipboard_text(fd, text.clone(), Instant::now())
        } else {
            Some(fd)
        }
    }

    pub(crate) fn clipboard_snapshot_formats(&self) -> usize {
        self.clipboard_snapshot
            .as_ref()
            .filter(|snapshot| {
                snapshot.generation == self.clipboard_generation && !self.session_locked()
            })
            .map_or(0, |snapshot| snapshot.text.len())
    }

    pub(crate) fn clipboard_text_unavailable(&mut self) -> bool {
        self.refresh_clipboard_snapshot();
        // Some clients replace selected text with an empty string even when
        // there is no advertised clipboard offer.
        (self.clipboard_retired_generation == Some(self.clipboard_generation)
            && current_selection_mime_types(&self.seat, SelectionTarget::Clipboard)
                .is_none_or(|mimes| mimes.is_empty()))
            || self
                .clipboard_snapshot
                .as_ref()
                .is_some_and(|snapshot| snapshot.deferred)
    }
}
