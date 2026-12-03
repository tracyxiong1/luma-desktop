use std::{os::fd::OwnedFd, sync::Arc, time::Instant};

use smithay::{
    reexports::wayland_server::backend::ObjectId,
    wayland::selection::{current_selection_mime_types, SelectionSource, SelectionTarget},
};

use crate::{
    clipboard_history::{clipboard_formats_allowed, ClipboardCapture, MAX_BYTES, TEXT_TYPES},
    Luma,
};

pub(crate) struct ClipboardSnapshot {
    generation: u64,
    source: ObjectId,
    queued: bool,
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
        if self.session_locked() || !clipboard_formats_allowed(mimes) {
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
            self.clipboard_snapshot = None;
        }
        if let Some(snapshot) = &mut self.clipboard_snapshot {
            if snapshot.generation != self.clipboard_generation {
                self.clipboard_snapshot = None;
                return;
            }
            if snapshot.queued {
                return;
            }
            let now = Instant::now();
            snapshot
                .reading
                .retain_mut(|(mime, capture)| match capture.ready(now) {
                    Ok(Some(text)) => {
                        snapshot.text.push((mime.clone(), text.into()));
                        false
                    }
                    Ok(None) => true,
                    Err(()) => false,
                });
            if snapshot.reading.is_empty() && snapshot.text.is_empty() {
                self.clipboard_snapshot = None;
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
            || self.clipboard_snapshot.as_ref().is_some_and(|snapshot| {
                snapshot.text.is_empty() && (snapshot.queued || !snapshot.reading.is_empty())
            })
    }
}
