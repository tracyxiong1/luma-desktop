use std::{os::fd::OwnedFd, sync::Arc, time::Instant};

use smithay::{
    reexports::wayland_server::backend::ObjectId,
    wayland::selection::{
        current_selection_mime_types, finish_deferred_clipboard_selection, SelectionHandler,
        SelectionSource, SelectionTarget,
    },
};

use crate::{
    clipboard_history::{clipboard_formats_allowed, ClipboardCapture, MAX_BYTES, TEXT_TYPES},
    Luma,
};

pub(crate) struct ClipboardSnapshot {
    generation: u64,
    source: ObjectId,
    queued: bool,
    deferred: bool,
    reading: Vec<(String, ClipboardCapture)>,
    text: Vec<(String, Arc<str>)>,
}

impl Luma {
    pub(crate) fn clipboard_snapshot_queued_for(&self, source: &SelectionSource) -> bool {
        self.clipboard_snapshot.as_ref().is_some_and(|snapshot| {
            snapshot.queued
                && snapshot.generation == self.clipboard_generation
                && snapshot.source == source.id()
        })
    }

    pub(crate) fn capture_clipboard_snapshot(&mut self, source: SelectionSource, mimes: &[String]) {
        if self.session_locked()
            || !source.is_clipboard_data_device()
            || !clipboard_formats_allowed(mimes)
        {
            return;
        }
        let mimes: Vec<_> = TEXT_TYPES
            .into_iter()
            .filter_map(|kind| {
                mimes
                    .iter()
                    .find(|mime| mime.eq_ignore_ascii_case(kind))
                    .cloned()
            })
            .collect();
        if mimes.is_empty() {
            return;
        }
        let generation = self.clipboard_generation;
        self.clipboard_snapshot = Some(ClipboardSnapshot {
            generation,
            source: source.id(),
            queued: true,
            deferred: true,
            reading: Vec::new(),
            text: Vec::new(),
        });
        self.loop_handle.insert_idle(move |state| {
            if state.clipboard_generation != generation || state.session_locked() {
                return;
            }
            let reading: Vec<_> = mimes
                .into_iter()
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
            snapshot
                .reading
                .retain_mut(|(mime, capture)| match capture.poll_text() {
                    Ok(Some(text)) => {
                        snapshot.text.push((mime.clone(), text.into()));
                        false
                    }
                    Ok(None) => true,
                    Err(()) => false,
                });
            if snapshot.reading.is_empty() {
                if snapshot.deferred {
                    snapshot.deferred = false;
                    ready = Some(snapshot.source.clone());
                }
                if snapshot.text.is_empty() {
                    self.clipboard_snapshot = None;
                }
            }
        }
        if let Some(source) = ready {
            if finish_deferred_clipboard_selection(&self.display_handle, &self.seat, &source, true)
            {
                let mimes = current_selection_mime_types(&self.seat, SelectionTarget::Clipboard);
                self.observe_remote_clipboard_selection(mimes.as_deref());
                self.publish_xwayland_selection(SelectionTarget::Clipboard, mimes);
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
            if snapshot.generation == self.clipboard_generation
                && snapshot.deferred
                && finish_deferred_clipboard_selection(
                    &self.display_handle,
                    &self.seat,
                    &snapshot.source,
                    false,
                )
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
        let text = self
            .clipboard_snapshot
            .as_ref()
            .filter(|snapshot| snapshot.source == source.id())
            .and_then(|snapshot| snapshot.text.iter().find(|(kind, _)| kind == mime))
            .map(|(_, text)| text.clone());
        if let Some(text) = text {
            self.try_queue_clipboard_text(fd, text, Instant::now())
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

    pub(crate) fn chromium_clipboard_unavailable(&mut self) -> bool {
        self.refresh_clipboard_snapshot();
        // Chromium can replace selected text with an empty string even when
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
