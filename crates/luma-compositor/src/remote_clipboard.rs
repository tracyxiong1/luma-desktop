//! Explicit clipboard transfer for the currently authorized browser lease.
use std::{
    fs::File,
    os::{fd::OwnedFd, unix::fs::FileExt},
    sync::Arc,
    time::{Duration, Instant},
};

use calloop::LoopHandle;
use serde_json::{json, Value};
use smithay::wayland::selection::{data_device, SelectionTarget};

use crate::{
    clipboard_history::{
        clipboard_formats_allowed, clipboard_text_mime, ClipboardCapture, ClipboardReadError,
        SelectionOwner, TEXT_TYPES,
    },
    remote_clipboard_png::{PngClipboard, PNG},
    remote_input::InputSource,
    Luma,
};

const INLINE_BYTES: usize = 3072;
const TEXT_BYTES: usize = 256 * 1024;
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
    text: Option<Result<String, &'static str>>,
    target: Option<File>,
}

impl Export {
    // Drain on pipe readiness, independent of the gateway polling interval.
    // Only a fresh authorized poll may release the completed text to the gateway.
    fn drain(&mut self, now: Instant) {
        if self.text.is_none() {
            self.text = Some(match self.capture.ready_paste_text(now) {
                Ok(Some(text)) if allowed_text(&text) => Ok(text),
                Ok(None) => return,
                Err(ClipboardReadError::TooLarge) => Err("clipboard_text_size"),
                _ => Err("clipboard_unavailable"),
            });
        }
    }

    fn ready(&mut self, now: Instant) -> Result<Option<Value>, &'static str> {
        self.drain(now);
        let Some(text) = self.text.take().transpose()? else {
            return Ok(None);
        };
        if let Some(capture) = self.html.as_mut().filter(|_| text.len() < INLINE_BYTES) {
            match capture.ready(now) {
                Ok(None) if now < self.html_deadline => {
                    self.text = Some(Ok(text));
                    return Ok(None);
                }
                Ok(Some(html))
                    if allowed_text(&html) && html.len() + text.len() <= INLINE_BYTES =>
                {
                    return Ok(Some(json!({ "text": text, "html": html })));
                }
                _ => {}
            }
        }
        text_reply(&text, self.target.take()).map(Some)
    }
}

fn text_reply(text: &str, target: Option<File>) -> Result<Value, &'static str> {
    if text.len() <= INLINE_BYTES {
        return Ok(json!({"text": text}));
    }
    let file = target.ok_or("clipboard_text_size")?;
    let size =
        PngClipboard::write_payload(file, text.as_bytes()).map_err(|_| "clipboard_unavailable")?;
    Ok(json!({"size": size}))
}

fn read_text(file: File) -> Result<Arc<str>, &'static str> {
    let size = PngClipboard::sealed_size(&file).map_err(|_| "clipboard_unavailable")?;
    if !(1..=TEXT_BYTES as u64).contains(&size) {
        return Err("clipboard_text_size");
    }
    let mut bytes = vec![0; size as usize];
    file.read_exact_at(&mut bytes, 0)
        .map_err(|_| "clipboard_unavailable")?;
    let text = std::str::from_utf8(&bytes).map_err(|_| "clipboard_text")?;
    if !allowed_text(text) {
        return Err("clipboard_text");
    }
    Ok(text.into())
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

    pub(crate) fn refresh_read(&mut self, handle: &LoopHandle<'static, Luma>) {
        if let Some(read) = &mut self.export {
            let now = Instant::now();
            if read.capture.expired(now) {
                self.export = None;
            } else {
                read.drain(now);
            }
        }
        self.png.expire(handle);
    }
}

fn valid_generation(request: &Value, current: u64) -> bool {
    match request["operation"].as_str() {
        // Inline messages from older gateways omit the lock generation.
        Some("send" | "receive" | "poll") => request
            .get("generation")
            .is_none_or(|value| value.as_u64() == Some(current)),
        Some(
            "send_text" | "receive_text" | "poll_text" | "send_image" | "receive_image"
            | "poll_image",
        ) => request["generation"].as_u64() == Some(current),
        _ => true,
    }
}

fn allowed_text(text: &str) -> bool {
    !text.is_empty()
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

    fn remote_text_file(&self, request: &Value, peer_pid: i32) -> Result<File, &'static str> {
        let packet = request["packet"].as_str().ok_or("clipboard_unavailable")?;
        self.remote_clipboard
            .png
            .file(packet, peer_pid)
            .map_err(|_| "clipboard_unavailable")
    }

    pub(crate) fn remote_clipboard_command(
        &mut self,
        request: &Value,
        peer_pid: i32,
    ) -> Result<Value, &'static str> {
        let lease = self.remote_clipboard_lease()?;
        if !valid_generation(request, self.session_lock.generation) {
            return Err("clipboard_locked");
        }
        match request["operation"].as_str() {
            Some("send") => {
                let text = request["text"]
                    .as_str()
                    .filter(|text| text.len() <= INLINE_BYTES && allowed_text(text))
                    .ok_or("clipboard_text")?;
                let html = match request.get("html") {
                    Some(value) => Some(
                        value
                            .as_str()
                            .filter(|html| {
                                allowed_text(html) && html.len() + text.len() <= INLINE_BYTES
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
            Some("send_text") => {
                let file = self.remote_text_file(request, peer_pid)?;
                self.publish_remote_clipboard(
                    lease,
                    ImportPayload::Text {
                        text: read_text(file)?,
                        html: None,
                    },
                )
            }
            Some("receive" | "receive_text") => {
                let target = if request["operation"] == "receive_text" {
                    let file = self.remote_text_file(request, peer_pid)?;
                    PngClipboard::check_target(&file).map_err(|_| "clipboard_unavailable")?;
                    Some(file)
                } else {
                    None
                };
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
                        return text_reply(text, target);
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
                let limit = if target.is_some() {
                    TEXT_BYTES
                } else {
                    INLINE_BYTES
                };
                let mut capture = self.request_clipboard_capture(&text_mime, limit)?;
                capture.wake_on_readable(&self.loop_handle);
                let html = html_mime
                    .and_then(|mime| self.request_clipboard_capture(&mime, INLINE_BYTES).ok());
                self.remote_clipboard.export = Some(Export {
                    ticket,
                    lease,
                    generation: self.clipboard_generation,
                    capture,
                    html,
                    html_deadline: Instant::now() + HTML_WAIT,
                    text: None,
                    target,
                });
                Ok(json!({"pending": true}))
            }
            Some("poll" | "poll_text") => {
                let ticket = request["ticket"].as_u64().ok_or("clipboard_read_expired")?;
                let mut read = self
                    .remote_clipboard
                    .export
                    .take()
                    .ok_or("clipboard_read_expired")?;
                if read.lease != lease
                    || read.generation != self.clipboard_generation
                    || read.ticket != ticket
                    || read.target.is_some() != (request["operation"] == "poll_text")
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
    use rustix::fs::{memfd_create, MemfdFlags};
    use std::io::Write;

    fn buffer() -> File {
        memfd_create("text-test", MemfdFlags::CLOEXEC | MemfdFlags::ALLOW_SEALING)
            .unwrap()
            .into()
    }

    fn sealed(bytes: &[u8]) -> File {
        let file = buffer();
        PngClipboard::write_payload(file.try_clone().unwrap(), bytes).unwrap();
        file
    }

    #[test]
    fn only_legacy_inline_transfers_may_omit_the_lock_generation() {
        for op in [
            "send",
            "receive",
            "poll",
            "send_text",
            "receive_text",
            "poll_text",
            "send_image",
            "receive_image",
            "poll_image",
        ] {
            let mut request = json!({"operation": op});
            assert_eq!(valid_generation(&request, 1), !op.contains('_'));
            request["generation"] = json!(1);
            assert!(valid_generation(&request, 1));
            assert!(!valid_generation(&request, 2));
            request["generation"] = Value::Null;
            assert!(!valid_generation(&request, 1));
        }
    }

    #[test]
    fn import_requires_sealed_bounded_utf8() {
        let file = buffer();
        file.write_all_at(b"test", 0).unwrap();
        assert_eq!(read_text(file), Err("clipboard_unavailable"));
        assert_eq!(read_text(sealed(b"")), Err("clipboard_text_size"));
        assert_eq!(read_text(sealed(&[0xff])), Err("clipboard_text"));
        assert_eq!(read_text(sealed(b"a\0b")), Err("clipboard_text"));
        assert_eq!(
            read_text(sealed(&vec![b'x'; TEXT_BYTES + 1])),
            Err("clipboard_text_size")
        );
    }

    #[test]
    fn long_export_releases_complete_bytes_only_on_poll() {
        let mut text = "字\t\r\n\\\"".repeat(TEXT_BYTES / 8);
        assert_eq!(text.len(), TEXT_BYTES);
        for oversized in [false, true] {
            if oversized {
                text.push('x');
            }
            let file = buffer();
            let _no_spawn = crate::TEST_PROCESS_SPAWN.read().unwrap();
            let (capture, write) = ClipboardCapture::open(TEXT_BYTES).unwrap();
            let now = Instant::now();
            let mut export = Export {
                ticket: 1,
                lease: InputSource::Native,
                generation: 1,
                capture,
                html: None,
                html_deadline: now,
                text: None,
                target: Some(file.try_clone().unwrap()),
            };
            let mut writer = File::from(write);
            for chunk in text.as_bytes().chunks(4096) {
                writer.write_all(chunk).unwrap();
                export.drain(now);
            }
            drop(writer);
            export.drain(now);
            assert_eq!(file.metadata().unwrap().len(), 0);
            if oversized {
                assert_eq!(export.ready(now), Err("clipboard_text_size"));
                assert_eq!(file.metadata().unwrap().len(), 0);
            } else {
                assert_eq!(export.ready(now), Ok(Some(json!({"size": TEXT_BYTES}))));
                assert_eq!(read_text(file).unwrap().as_ref(), text.as_str());
            }
        }
    }

    #[test]
    fn remote_text_limit_counts_utf8_bytes_and_supports_line_endings() {
        assert!(text_reply(&"中文".repeat(512), None).is_ok());
        assert_eq!(
            text_reply(&"中文".repeat(513), None),
            Err("clipboard_text_size")
        );
        assert!(allowed_text("a\tb\r\nc\n"));
        assert!(!allowed_text("\0"));
        assert!(!allowed_text("\u{85}"));
        assert!(!allowed_text(""));
    }
}
