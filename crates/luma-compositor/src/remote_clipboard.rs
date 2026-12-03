//! Explicit clipboard transfer for the currently authorized browser lease.
use std::{
    os::fd::OwnedFd,
    sync::Arc,
    time::{Duration, Instant},
};

use calloop::LoopHandle;
use serde_json::{json, Value};
use smithay::wayland::selection::{data_device, SelectionTarget};

use crate::{
    clipboard_history::{
        clipboard_formats_allowed, clipboard_text_mime, ClipboardCapture, SelectionOwner,
        TEXT_TYPES,
    },
    remote_clipboard_png::{PngClipboard, PNG},
    remote_input::InputSource,
    Luma,
};

const MAX_BYTES: usize = 3072;
const HTML: &str = "text/html";
const HTML_WAIT: Duration = Duration::from_millis(500);

struct Import {
    id: u64,
    lease: InputSource,
    payload: ImportPayload,
}

enum ImportPayload {
    Text {
        text: Arc<str>,
        html: Option<Arc<str>>,
    },
    Image(Arc<[u8]>),
}

struct Export {
    ticket: u64,
    lease: InputSource,
    generation: u64,
    capture: ClipboardCapture,
    html: Option<ClipboardCapture>,
    html_deadline: Instant,
    text: Option<String>,
}

impl Export {
    fn ready(&mut self, now: Instant) -> Result<Option<Value>, &'static str> {
        let text = match self.text.take() {
            Some(text) => text,
            None => match self.capture.ready(now) {
                Ok(Some(text)) if allowed_text(&text) => text,
                Ok(None) => return Ok(None),
                _ => return Err("clipboard_unavailable"),
            },
        };
        if let Some(capture) = self.html.as_mut() {
            match capture.ready(now) {
                Ok(None) if now < self.html_deadline => {
                    self.text = Some(text);
                    return Ok(None);
                }
                Ok(Some(html)) if allowed_text(&html) && html.len() + text.len() <= MAX_BYTES => {
                    return Ok(Some(json!({ "text": text, "html": html })));
                }
                _ => {}
            }
        }
        Ok(Some(json!({ "text": text })))
    }
}

struct Selection {
    lease: InputSource,
    text: Option<String>,
    html: Option<String>,
    png: Option<String>,
}

pub(crate) struct RemoteClipboard {
    enabled: bool,
    next_id: u64,
    native: Option<Selection>,
    import: Option<Import>,
    export: Option<Export>,
    pub(crate) png: PngClipboard,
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
            png: PngClipboard::default(),
        }
    }

    pub(crate) fn bind_png(&mut self) -> std::io::Result<()> {
        if self.enabled {
            self.png.bind()?;
        }
        Ok(())
    }

    pub(crate) fn expire_read(&mut self, handle: &LoopHandle<'static, Luma>) {
        if self
            .export
            .as_ref()
            .is_some_and(|read| read.capture.expired(Instant::now()))
        {
            self.export = None;
        }
        self.png.expire(handle);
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
        self.remote_clipboard.png.clear(&self.loop_handle);
        self.remote_clipboard.native = self.remote_clipboard_lease().ok().and_then(|lease| {
            let mimes = mimes.filter(|mimes| clipboard_formats_allowed(mimes))?;
            Some(Selection {
                lease,
                text: clipboard_text_mime(mimes).map(str::to_owned),
                html: mimes
                    .iter()
                    .find(|mime| mime.eq_ignore_ascii_case(HTML))
                    .cloned(),
                png: mimes
                    .iter()
                    .find(|mime| mime.eq_ignore_ascii_case(PNG))
                    .cloned(),
            })
        });
        self.cancel_clipboard_deliveries();
    }

    pub(crate) fn retain_remote_clipboard_text(&mut self, mimes: &[String]) {
        self.remote_clipboard.export = None;
        self.remote_clipboard.png.clear(&self.loop_handle);
        // Keep the lease of the original publication. A newer browser can't inherit this copy.
        if let Some(selection) = &mut self.remote_clipboard.native {
            selection.text = clipboard_text_mime(mimes).map(str::to_owned);
            selection.html = None;
            selection.png = None;
        }
    }

    pub(crate) fn revoke_remote_clipboard(&mut self) {
        if !self.remote_clipboard.enabled {
            return;
        }
        self.observe_remote_clipboard_selection(None);
        self.remote_clipboard.png.drain_packets();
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
        let now = Instant::now();
        match &offer.payload {
            ImportPayload::Text {
                html: Some(html), ..
            } if mime == HTML => {
                self.queue_clipboard_text(fd, html.clone(), now);
            }
            ImportPayload::Text { text, .. } if TEXT_TYPES.contains(&mime) => {
                self.queue_clipboard_text(fd, text.clone(), now);
            }
            ImportPayload::Image(bytes) if mime == PNG => {
                self.remote_clipboard
                    .png
                    .deliver(&self.loop_handle, fd, bytes.clone(), now);
            }
            _ => {}
        }
    }

    fn publish_remote_clipboard(
        &mut self,
        lease: InputSource,
        payload: ImportPayload,
    ) -> Result<Value, &'static str> {
        let id = self
            .remote_clipboard
            .next_id
            .checked_add(1)
            .ok_or("clipboard_unavailable")?;
        let mimes = match &payload {
            ImportPayload::Image(_) => vec![PNG.to_owned()],
            ImportPayload::Text { html, .. } => {
                let mut mimes = TEXT_TYPES.map(str::to_owned).to_vec();
                if html.is_some() {
                    mimes.push(HTML.to_owned());
                }
                mimes
            }
        };
        self.observe_remote_clipboard_selection(None);
        self.remote_clipboard.next_id = id;
        self.remote_clipboard.import = Some(Import { id, lease, payload });
        self.clipboard_generation += 1;
        data_device::set_data_device_selection(
            &self.display_handle,
            &self.seat,
            mimes.clone(),
            SelectionOwner::Remote(id),
        );
        self.publish_xwayland_selection(SelectionTarget::Clipboard, Some(mimes));
        Ok(json!({}))
    }

    pub(crate) fn remote_clipboard_command(
        &mut self,
        request: &Value,
        peer_pid: i32,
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
                self.publish_remote_clipboard(
                    lease,
                    ImportPayload::Text {
                        text: text.into(),
                        html: html.map(Arc::from),
                    },
                )
            }
            Some("receive") => {
                self.remote_clipboard.export = None;
                self.remote_clipboard.png.clear_read(&self.loop_handle);
                let include_html = request["include_html"].as_bool().unwrap_or(false);
                if let Some(offer) = self.remote_clipboard.import.as_ref().filter(|offer| {
                    offer.lease == lease && self.remote_clipboard_id() == Some(offer.id)
                }) {
                    if let ImportPayload::Text { text, html } = &offer.payload {
                        if let Some(html) = html.as_deref().filter(|_| include_html) {
                            return Ok(json!({"text": text.as_ref(), "html": html}));
                        }
                        return Ok(json!({"text": text.as_ref()}));
                    }
                    return Err("clipboard_unavailable");
                }
                let ticket = request["ticket"].as_u64().ok_or("clipboard_read_expired")?;
                let selection = self
                    .remote_clipboard
                    .native
                    .as_ref()
                    .filter(|offer| offer.lease == lease)
                    .ok_or("clipboard_unavailable")?;
                let text_mime = selection.text.clone().ok_or("clipboard_unavailable")?;
                let html_mime = selection.html.clone().filter(|_| include_html);
                let capture = self.request_clipboard_capture(&text_mime, MAX_BYTES)?;
                let html = html_mime
                    .and_then(|mime| self.request_clipboard_capture(&mime, MAX_BYTES).ok());
                self.remote_clipboard.export = Some(Export {
                    ticket,
                    lease,
                    generation: self.clipboard_generation,
                    capture,
                    html,
                    html_deadline: Instant::now() + HTML_WAIT,
                    text: None,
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
                match read.ready(Instant::now())? {
                    None => {
                        self.remote_clipboard.export = Some(read);
                        Ok(json!({"pending": true}))
                    }
                    Some(result) => Ok(result),
                }
            }
            Some("image_guard") => {
                self.remote_clipboard.png.drain_packets();
                Ok(json!({ "generation": self.session_lock.generation }))
            }
            Some("send_image" | "receive_image") => {
                if request["generation"].as_u64() != Some(self.session_lock.generation) {
                    return Err("clipboard_locked");
                }
                let packet = request["packet"]
                    .as_str()
                    .ok_or("clipboard_image_unavailable")?;
                let file = self.remote_clipboard.png.file(packet, peer_pid)?;
                if request["operation"] == "send_image" {
                    let data = PngClipboard::read_import(file)?;
                    return self.publish_remote_clipboard(lease, ImportPayload::Image(data));
                }
                self.remote_clipboard.export = None;
                self.remote_clipboard.png.clear_read(&self.loop_handle);
                PngClipboard::check_target(&file)?;
                if let Some(offer) = self.remote_clipboard.import.as_ref().filter(|offer| {
                    offer.lease == lease && self.remote_clipboard_id() == Some(offer.id)
                }) {
                    if let ImportPayload::Image(bytes) = &offer.payload {
                        let size = PngClipboard::write_payload(file, bytes)?;
                        return Ok(json!({ "size": size }));
                    }
                }
                let mime = self
                    .remote_clipboard
                    .native
                    .as_ref()
                    .filter(|offer| offer.lease == lease)
                    .and_then(|offer| offer.png.clone())
                    .ok_or("clipboard_image_unavailable")?;
                let ticket = request["ticket"].as_u64().ok_or("clipboard_read_expired")?;
                let fd = self
                    .remote_clipboard
                    .png
                    .receive(&self.loop_handle, file, ticket)?;
                if let Err(error) = self.request_clipboard_data(&mime, fd) {
                    self.remote_clipboard.png.clear_read(&self.loop_handle);
                    return Err(error);
                }
                Ok(json!({ "pending": true }))
            }
            Some("poll_image") => {
                if request["generation"].as_u64() != Some(self.session_lock.generation) {
                    return Err("clipboard_locked");
                }
                let ticket = request["ticket"].as_u64().ok_or("clipboard_read_expired")?;
                Ok(match self.remote_clipboard.png.poll(ticket)? {
                    Some(size) => json!({ "size": size }),
                    None => json!({ "pending": true }),
                })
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
