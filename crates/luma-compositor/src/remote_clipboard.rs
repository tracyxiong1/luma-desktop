//! Explicit clipboard transfer for the currently authorized browser lease.
use std::{os::fd::OwnedFd, sync::Arc, time::Instant};

use serde_json::{json, Value};
use smithay::wayland::selection::{data_device, SelectionTarget};

use crate::{
    clipboard_history::{clipboard_text_mime, SelectionOwner, TextCapture, TEXT_TYPES},
    remote_input::InputSource,
    Luma,
};

const MAX_BYTES: usize = 3072;
const HTML: &str = "text/html";

struct Import {
    id: u64,
    lease: InputSource,
    text: Arc<str>,
    html: Option<Arc<str>>,
}

struct Export {
    ticket: u64,
    lease: InputSource,
    generation: u64,
    capture: TextCapture,
}

pub(crate) struct RemoteClipboard {
    enabled: bool,
    next_id: u64,
    native: Option<(InputSource, String)>,
    import: Option<Import>,
    export: Option<Export>,
}

impl RemoteClipboard {
    pub(crate) fn new() -> Self {
        Self {
            enabled: std::env::var_os("LUMA_REMOTE_CLIPBOARD").as_deref()
                == Some(std::ffi::OsStr::new("1")),
            next_id: 0,
            native: None,
            import: None,
            export: None,
        }
    }

    pub(crate) fn expire_read(&mut self) {
        if self
            .export
            .as_ref()
            .is_some_and(|read| read.capture.expired(Instant::now()))
        {
            self.export = None;
        }
    }
}

fn allowed_text(text: &str) -> bool {
    !text.is_empty()
        && text.len() <= MAX_BYTES
        && text
            .chars()
            .all(|ch| !ch.is_control() || matches!(ch, '\t' | '\r' | '\n'))
}

impl Luma {
    fn remote_clipboard_lease(&self) -> Result<InputSource, &'static str> {
        if !self.remote_clipboard.enabled || !self.remote_input.enabled() {
            return Err("clipboard_disabled");
        }
        if self.session_locked() {
            return Err("clipboard_locked");
        }
        self.remote_input
            .input_source()
            .ok_or("remote_input_not_active")
    }

    pub(crate) fn observe_remote_clipboard_selection(&mut self, mimes: Option<&[String]>) {
        if !self.remote_clipboard.enabled {
            return;
        }
        self.remote_clipboard.import = None;
        self.remote_clipboard.export = None;
        self.remote_clipboard.native = self
            .remote_clipboard_lease()
            .ok()
            .zip(mimes.and_then(clipboard_text_mime).map(str::to_owned));
        self.cancel_clipboard_deliveries();
    }

    pub(crate) fn revoke_remote_clipboard(&mut self) {
        if !self.remote_clipboard.enabled {
            return;
        }
        self.observe_remote_clipboard_selection(None);
        if self.remote_clipboard_id().is_some() {
            self.clipboard_generation += 1;
            data_device::clear_data_device_selection(&self.display_handle, &self.seat);
            self.publish_xwayland_selection(SelectionTarget::Clipboard, None);
        }
    }

    pub(crate) fn remote_clipboard_id(&self) -> Option<u64> {
        let owner = data_device::current_data_device_selection_userdata(&self.seat)?;
        match &*owner {
            SelectionOwner::Remote(id) => Some(*id),
            _ => None,
        }
    }

    pub(crate) fn deliver_remote_clipboard(&mut self, id: u64, mime: &str, fd: OwnedFd) {
        let Ok(lease) = self.remote_clipboard_lease() else {
            return;
        };
        let Some(offer) = self.remote_clipboard.import.as_ref() else {
            return;
        };
        if offer.id != id || offer.lease != lease || self.remote_clipboard_id() != Some(id) {
            return;
        }
        let data = match mime {
            HTML => offer.html.clone(),
            mime if TEXT_TYPES.contains(&mime) => Some(offer.text.clone()),
            _ => None,
        };
        if let Some(data) = data {
            self.queue_clipboard_text(fd, data, Instant::now());
        }
    }

    pub(crate) fn remote_clipboard_command(
        &mut self,
        request: &Value,
    ) -> Result<Value, &'static str> {
        let lease = self.remote_clipboard_lease()?;
        match request["operation"].as_str() {
            Some("send") => {
                let text = request["text"]
                    .as_str()
                    .filter(|text| allowed_text(text))
                    .ok_or("clipboard_text")?;
                let html = match request.get("html") {
                    Some(value) => Some(
                        value
                            .as_str()
                            .filter(|html| {
                                allowed_text(html) && html.len() + text.len() <= MAX_BYTES
                            })
                            .ok_or("clipboard_text")?,
                    ),
                    None => None,
                };
                let id = self
                    .remote_clipboard
                    .next_id
                    .checked_add(1)
                    .ok_or("clipboard_unavailable")?;
                self.observe_remote_clipboard_selection(None);
                self.remote_clipboard.next_id = id;
                self.remote_clipboard.import = Some(Import {
                    id,
                    lease,
                    text: text.into(),
                    html: html.map(Arc::from),
                });
                self.clipboard_generation += 1;
                let mut mimes = TEXT_TYPES.map(str::to_owned).to_vec();
                if html.is_some() {
                    mimes.push(HTML.to_owned());
                }
                data_device::set_data_device_selection(
                    &self.display_handle,
                    &self.seat,
                    mimes.clone(),
                    SelectionOwner::Remote(id),
                );
                self.publish_xwayland_selection(SelectionTarget::Clipboard, Some(mimes));
                Ok(json!({}))
            }
            Some("receive") => {
                self.remote_clipboard.export = None;
                if let Some(offer) = self.remote_clipboard.import.as_ref().filter(|offer| {
                    offer.lease == lease && self.remote_clipboard_id() == Some(offer.id)
                }) {
                    return Ok(json!({"text": offer.text.as_ref()}));
                }
                let ticket = request["ticket"].as_u64().ok_or("clipboard_read_expired")?;
                let (_, mime) = self
                    .remote_clipboard
                    .native
                    .as_ref()
                    .filter(|(owner, _)| *owner == lease)
                    .ok_or("clipboard_unavailable")?;
                let mime = mime.clone();
                let capture = self.request_clipboard_text(&mime, MAX_BYTES)?;
                self.remote_clipboard.export = Some(Export {
                    ticket,
                    lease,
                    generation: self.clipboard_generation,
                    capture,
                });
                Ok(json!({"pending": true}))
            }
            Some("poll") => {
                let ticket = request["ticket"].as_u64().ok_or("clipboard_read_expired")?;
                let mut read = self
                    .remote_clipboard
                    .export
                    .take()
                    .ok_or("clipboard_read_expired")?;
                if read.lease != lease
                    || read.generation != self.clipboard_generation
                    || read.ticket != ticket
                {
                    self.remote_clipboard.export = Some(read);
                    return Err("clipboard_read_expired");
                }
                match read.capture.ready(Instant::now()) {
                    Ok(None) => {
                        self.remote_clipboard.export = Some(read);
                        Ok(json!({"pending": true}))
                    }
                    Ok(Some(text)) if allowed_text(&text) => Ok(json!({"text": text})),
                    _ => Err("clipboard_unavailable"),
                }
            }
            _ => Err("clipboard_operation"),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn remote_text_limit_counts_utf8_bytes_and_supports_line_endings() {
        assert!(allowed_text(&"中文".repeat(512)));
        assert!(!allowed_text(&"中文".repeat(513)));
        assert!(allowed_text("a\tb\r\nc\n"));
        assert!(!allowed_text("\0"));
        assert!(!allowed_text("\u{85}"));
        assert!(!allowed_text(""));
    }
}
