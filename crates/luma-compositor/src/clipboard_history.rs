//! Bounded, session-local history on the ordinary Wayland clipboard.
use std::{
    collections::VecDeque,
    io,
    os::fd::OwnedFd,
    sync::Arc,
    time::{Duration, Instant},
};

use rustix::{fs, io as fd_io, pipe};
use serde_json::{json, Value};
use smithay::wayland::selection::{data_device, SelectionTarget};
use smithay::xwayland::xwm::XwmId;

use crate::{
    remote_clipboard_png::{PNG, PNG_SIGNATURE},
    Luma,
};

const CAPACITY: usize = 32;
const MAX_BYTES: usize = 64 * 1024;
const MAX_PNG_BYTES: usize = 1024 * 1024;
const PNG_CAPACITY: usize = 8;
const MAX_IMAGE_EDGE: u32 = 4096;
const TRANSFER_BATCH: usize = 64 * 1024;
const RETENTION: Duration = Duration::from_secs(3600);
const TRANSFER_TIMEOUT: Duration = Duration::from_secs(1);
const MAX_WRITES: usize = 8;
pub(crate) const TEXT_TYPES: [&str; 2] = ["text/plain;charset=utf-8", "text/plain"];

#[derive(Clone, Debug)]
pub enum SelectionOwner {
    Xwayland(XwmId),
    History(u64),
    Remote(u64),
}

struct Entry {
    id: u64,
    at: Instant,
    payload: Payload,
}

#[derive(Clone, PartialEq, Eq)]
enum Payload {
    Text(Arc<str>),
    Png {
        bytes: Arc<[u8]>,
        width: u32,
        height: u32,
    },
}

impl Payload {
    fn is_image(&self) -> bool {
        matches!(self, Self::Png { .. })
    }

    fn bytes(&self) -> &[u8] {
        match self {
            Self::Text(text) => text.as_bytes(),
            Self::Png { bytes, .. } => bytes,
        }
    }

    fn mimes(&self) -> &[&str] {
        match self {
            Self::Text(_) => &TEXT_TYPES,
            Self::Png { .. } => &[PNG],
        }
    }

    fn preview(&self, query: &str) -> Option<String> {
        match self {
            Self::Text(text) if query.is_empty() || text.to_lowercase().contains(query) => {
                let mut preview: String = text
                    .chars()
                    .take(140)
                    .map(|character| {
                        if character.is_control() {
                            ' '
                        } else {
                            character
                        }
                    })
                    .collect();
                if text.chars().nth(140).is_some() {
                    preview.push('…');
                }
                Some(preview)
            }
            Self::Png { width, height, .. } => {
                let label = format!("PNG image, {width} × {height}");
                (query.is_empty() || label.to_lowercase().contains(query)).then_some(label)
            }
            Self::Text(_) => None,
        }
    }
}

#[derive(Clone, Copy)]
enum CaptureKind {
    Text,
    Png,
}

impl CaptureKind {
    fn payload(self, data: Vec<u8>) -> Option<Payload> {
        match self {
            Self::Text => {
                let text = clipboard_text(data).ok()?;
                (!text.trim().is_empty()).then(|| Payload::Text(text.into()))
            }
            Self::Png => {
                let (width, height) = png_dimensions(&data)?;
                Some(Payload::Png {
                    bytes: data.into(),
                    width,
                    height,
                })
            }
        }
    }
}

pub(crate) struct ClipboardCapture {
    fd: OwnedFd,
    deadline: Instant,
    data: Vec<u8>,
    limit: usize,
}

struct Delivery {
    fd: OwnedFd,
    deadline: Instant,
    payload: Payload,
    offset: usize,
}

#[derive(Default)]
pub(crate) struct ClipboardHistory {
    enabled: bool,
    images_enabled: bool,
    consent_generation: u64,
    next_id: u64,
    entries: VecDeque<Entry>,
    capture: Option<(CaptureKind, ClipboardCapture)>,
    deliveries: Vec<Delivery>,
}

pub(crate) fn clipboard_formats_allowed(mimes: &[String]) -> bool {
    !mimes.iter().any(|mime| {
        let mime = mime.trim().to_ascii_lowercase();
        matches!(
            mime.as_str(),
            "x-kde-passwordmanagerhint"
                | "application/x-kde-passwordmanagerhint"
                | "application/x-luma-sensitive"
                | "application/x-keepassxc"
                | "text/uri-list"
                | "x-special/gnome-copied-files"
        )
    })
}

pub(crate) fn clipboard_text_mime(mimes: &[String]) -> Option<&str> {
    if !clipboard_formats_allowed(mimes) {
        return None;
    }
    TEXT_TYPES.into_iter().find_map(|preferred| {
        mimes
            .iter()
            .find(|mime| mime.eq_ignore_ascii_case(preferred))
            .map(String::as_str)
    })
}

fn try_nonblocking(fd: &OwnedFd) -> io::Result<()> {
    fs::fcntl_setfl(fd, fs::fcntl_getfl(fd)? | fs::OFlags::NONBLOCK)?;
    Ok(())
}

fn clipboard_text(data: Vec<u8>) -> Result<String, ()> {
    let text = String::from_utf8(data).map_err(|_| ())?;
    if text.is_empty() || text.contains('\0') {
        return Err(());
    }
    Ok(text)
}

fn png_dimensions(data: &[u8]) -> Option<(u32, u32)> {
    let header = data.get(..33)?;
    if !header.starts_with(PNG_SIGNATURE) || &header[8..16] != b"\0\0\0\x0dIHDR" {
        return None;
    }
    let width = u32::from_be_bytes(header[16..20].try_into().ok()?);
    let height = u32::from_be_bytes(header[20..24].try_into().ok()?);
    let valid_depth = match header[25] {
        0 => matches!(header[24], 1 | 2 | 4 | 8 | 16),
        2 | 4 | 6 => matches!(header[24], 8 | 16),
        3 => matches!(header[24], 1 | 2 | 4 | 8),
        _ => false,
    };
    if !(1..=MAX_IMAGE_EDGE).contains(&width)
        || !(1..=MAX_IMAGE_EDGE).contains(&height)
        || !valid_depth
        || header[26..28] != [0, 0]
        || header[28] > 1
    {
        return None;
    }
    // Check chunk bounds without decoding or rendering clipboard bytes in the compositor.
    let mut chunks = &data[33..];
    let mut has_image_data = false;
    while let Some(prefix) = chunks.get(..8) {
        let size = u32::from_be_bytes(prefix[..4].try_into().ok()?) as usize;
        let remaining = chunks.get(size.checked_add(12)?..)?;
        match &prefix[4..8] {
            b"IHDR" => return None,
            b"IDAT" => has_image_data |= size > 0,
            b"IEND" => {
                return (size == 0 && has_image_data && remaining.is_empty())
                    .then_some((width, height))
            }
            _ => {}
        }
        chunks = remaining;
    }
    None
}

impl ClipboardCapture {
    pub(crate) fn open(limit: usize) -> io::Result<(Self, OwnedFd)> {
        let (fd, write) = pipe::pipe_with(pipe::PipeFlags::CLOEXEC)?;
        try_nonblocking(&fd)?;
        let read = Self {
            fd,
            data: Vec::new(),
            deadline: Instant::now() + TRANSFER_TIMEOUT,
            limit,
        };
        Ok((read, write))
    }

    pub(crate) fn expired(&self, now: Instant) -> bool {
        now >= self.deadline
    }

    pub(crate) fn ready(&mut self, now: Instant) -> Result<Option<String>, ()> {
        self.ready_bytes(now)?.map(clipboard_text).transpose()
    }

    fn ready_bytes(&mut self, now: Instant) -> Result<Option<Vec<u8>>, ()> {
        let mut block = [0u8; 4096];
        if self.expired(now) {
            return Err(());
        }
        for _ in 0..TRANSFER_BATCH / block.len() {
            match fd_io::read(&self.fd, &mut block) {
                Ok(0) => return Ok(Some(std::mem::take(&mut self.data))),
                Ok(len) if self.data.len() + len <= self.limit => {
                    self.data.extend_from_slice(&block[..len])
                }
                Err(fd_io::Errno::AGAIN) => return Ok(None),
                Err(fd_io::Errno::INTR) => continue,
                _ => return Err(()),
            }
        }
        Ok(None)
    }
}

impl Delivery {
    fn pending(&mut self, now: Instant) -> bool {
        if now >= self.deadline {
            return false;
        }
        let bytes = self.payload.bytes();
        let end = (self.offset + TRANSFER_BATCH).min(bytes.len());
        while self.offset < end {
            match fd_io::write(&self.fd, &bytes[self.offset..end]) {
                Ok(0) => return false,
                Ok(written) => self.offset += written,
                Err(fd_io::Errno::AGAIN) => return true,
                Err(fd_io::Errno::INTR) => continue,
                Err(_) => return false,
            }
        }
        self.offset < bytes.len()
    }
}

impl ClipboardHistory {
    fn remember(&mut self, now: Instant, payload: Payload) {
        let Some(id) = self.next_id.checked_add(1) else {
            return;
        };
        self.next_id = id;
        self.entries.retain(|entry| entry.payload != payload);
        if payload.is_image() {
            let expired = self
                .entries
                .iter()
                .enumerate()
                .filter(|(_, entry)| entry.payload.is_image())
                .nth(PNG_CAPACITY - 1)
                .map(|(index, _)| index);
            if let Some(index) = expired {
                self.entries.remove(index);
            }
        }
        self.entries.push_front(Entry {
            id,
            at: now,
            payload,
        });
        self.entries.truncate(CAPACITY);
    }

    fn prune(&mut self, now: Instant) {
        while self
            .entries
            .back()
            .is_some_and(|entry| now.duration_since(entry.at) >= RETENTION)
        {
            self.entries.pop_back();
        }
    }

    fn list(&self, query: &str) -> Value {
        let query = query.to_lowercase();
        let rows = self
            .entries
            .iter()
            .filter_map(|entry| {
                entry
                    .payload
                    .preview(&query)
                    .map(|preview| json!({"id":entry.id.to_string(), "preview":preview}))
            })
            .collect::<Vec<_>>();
        json!({"available":true, "enabled":self.enabled, "images_enabled":self.images_enabled,
               "count":self.entries.len(), "rows":rows})
    }

    fn clear(&mut self) {
        self.consent_generation += 1;
        self.entries.clear();
        self.capture = None;
        self.deliveries.clear();
    }

    fn configure_images(&mut self, enabled: bool) {
        if self.images_enabled == enabled {
            return;
        }
        self.images_enabled = enabled;
        self.consent_generation += 1;
        if !enabled {
            self.entries.retain(|entry| !entry.payload.is_image());
            self.deliveries
                .retain(|delivery| !delivery.payload.is_image());
            if matches!(self.capture, Some((CaptureKind::Png, _))) {
                self.capture = None;
            }
        }
    }
}

impl Luma {
    fn clipboard_history_available(&self) -> bool {
        !self.remote_input.enabled() && !self.session_locked()
    }

    pub(crate) fn observe_history_selection(&mut self, mimes: Option<&[String]>) {
        self.clipboard_history.capture = None;
        if !self.clipboard_history.enabled || !self.clipboard_history_available() {
            return;
        }
        let Some(mimes) = mimes.filter(|mimes| clipboard_formats_allowed(mimes)) else {
            return;
        };
        let png = self
            .clipboard_history
            .images_enabled
            .then(|| mimes.iter().find(|mime| mime.eq_ignore_ascii_case(PNG)))
            .flatten();
        let (kind, mime, limit) = if let Some(mime) = png {
            (CaptureKind::Png, mime.clone(), MAX_PNG_BYTES)
        } else if let Some(mime) = clipboard_text_mime(mimes) {
            (CaptureKind::Text, mime.to_owned(), MAX_BYTES)
        } else {
            return;
        };
        let selection = self.clipboard_generation;
        let consent = self.clipboard_history.consent_generation;
        self.loop_handle.insert_idle(move |state| {
            if selection == state.clipboard_generation
                && consent == state.clipboard_history.consent_generation
                && state.clipboard_history.enabled
                && state.clipboard_history_available()
            {
                if let Ok(read) = state.request_clipboard_capture(&mime, limit) {
                    state.clipboard_history.capture = Some((kind, read));
                }
            }
        });
    }

    pub(crate) fn request_clipboard_capture(
        &mut self,
        mime: &str,
        limit: usize,
    ) -> Result<ClipboardCapture, &'static str> {
        let (read, write) = ClipboardCapture::open(limit).map_err(|_| "clipboard_unavailable")?;
        self.request_clipboard_data(mime, write)?;
        Ok(read)
    }

    pub(crate) fn request_clipboard_data(
        &mut self,
        mime: &str,
        write: OwnedFd,
    ) -> Result<(), &'static str> {
        let owner = data_device::current_data_device_selection_userdata(&self.seat);
        if let Some(SelectionOwner::Xwayland(id)) = owner.as_deref() {
            let xwm = self
                .xwm
                .as_mut()
                .filter(|xwm| xwm.id() == *id)
                .ok_or("clipboard_unavailable")?;
            xwm.send_selection(
                SelectionTarget::Clipboard,
                mime.into(),
                write,
                self.loop_handle.clone(),
            )
            .map_err(|_| "clipboard_unavailable")?;
        } else {
            data_device::request_data_device_client_selection(&self.seat, mime.into(), write)
                .map_err(|_| "clipboard_unavailable")?;
        }
        Ok(())
    }

    pub(crate) fn refresh_clipboard_history(&mut self) {
        let now = Instant::now();
        if self.clipboard_history.enabled {
            let previous_len = self.clipboard_history.entries.len();
            let mut completed = false;
            if let Some((kind, capture)) = self.clipboard_history.capture.as_mut() {
                match capture.ready_bytes(now) {
                    Ok(None) => {}
                    Ok(Some(bytes)) => {
                        let payload = kind.payload(bytes);
                        self.clipboard_history.capture = None;
                        if let Some(payload) = payload {
                            self.clipboard_history.remember(now, payload);
                            completed = true;
                        }
                    }
                    Err(()) => self.clipboard_history.capture = None,
                }
            }
            self.clipboard_history.prune(now);
            if completed || self.clipboard_history.entries.len() != previous_len {
                self.drop_retired_history_selection();
            }
        }
        self.clipboard_history
            .deliveries
            .retain_mut(|delivery| delivery.pending(now));
    }

    fn drop_retired_history_selection(&mut self) {
        let retired =
            data_device::current_data_device_selection_userdata(&self.seat).is_some_and(|owner| {
                matches!(&*owner, SelectionOwner::History(id)
                if !self.clipboard_history.entries.iter().any(|entry| entry.id == *id))
            });
        if retired {
            self.cancel_clipboard_deliveries();
            self.clipboard_generation += 1;
            data_device::clear_data_device_selection(&self.display_handle, &self.seat);
            self.publish_xwayland_selection(SelectionTarget::Clipboard, None);
        }
    }

    pub(crate) fn clear_clipboard_history(&mut self) {
        if self.clipboard_history.enabled {
            self.clipboard_history.clear();
            self.drop_retired_history_selection();
        }
    }

    pub(crate) fn deliver_history_entry(&mut self, id: u64, mime: &str, fd: OwnedFd) {
        if !self.clipboard_history_available() || !self.clipboard_history.enabled {
            return;
        }
        let current = data_device::current_data_device_selection_userdata(&self.seat)
            .is_some_and(|owner| matches!(&*owner, SelectionOwner::History(value) if *value == id));
        if !current {
            return;
        }
        let now = Instant::now();
        let Some(entry) = self.clipboard_history.entries.iter().find(|entry| {
            entry.id == id
                && now.duration_since(entry.at) < RETENTION
                && entry.payload.mimes().contains(&mime)
        }) else {
            return;
        };
        self.queue_clipboard_payload(fd, entry.payload.clone(), now);
    }

    pub(crate) fn cancel_clipboard_deliveries(&mut self) {
        self.clipboard_history.deliveries.clear();
    }

    pub(crate) fn queue_clipboard_text(&mut self, fd: OwnedFd, text: Arc<str>, now: Instant) {
        self.queue_clipboard_payload(fd, Payload::Text(text), now);
    }

    fn queue_clipboard_payload(&mut self, fd: OwnedFd, payload: Payload, now: Instant) {
        if self.clipboard_history.deliveries.len() >= MAX_WRITES || try_nonblocking(&fd).is_err() {
            return;
        }
        let mut delivery = Delivery {
            fd,
            payload,
            offset: 0,
            deadline: now + TRANSFER_TIMEOUT,
        };
        if delivery.pending(now) {
            self.clipboard_history.deliveries.push(delivery);
        }
    }

    pub(crate) fn clipboard_history_command(
        &mut self,
        request: &Value,
    ) -> Result<Value, &'static str> {
        if !self.clipboard_history_available() {
            return if request["operation"] == "list" {
                Ok(
                    json!({"available":false, "enabled":false, "images_enabled":false, "count":0, "rows":[]}),
                )
            } else {
                Err("clipboard_history_unavailable")
            };
        }
        let query = request
            .get("query")
            .map_or(Some(""), Value::as_str)
            .filter(|query| query.len() <= 1024)
            .ok_or("invalid_history_query")?;
        self.clipboard_history.prune(Instant::now());
        self.drop_retired_history_selection();
        match request["operation"].as_str() {
            Some("list") => {}
            Some("configure") => {
                let enabled = request["enabled"]
                    .as_bool()
                    .ok_or("invalid_history_setting")?;
                if !enabled {
                    self.clear_clipboard_history();
                    self.clipboard_history.images_enabled = false;
                }
                self.clipboard_history.enabled = enabled;
            }
            Some("configure_images") if self.clipboard_history.enabled => {
                let enabled = request["enabled"]
                    .as_bool()
                    .ok_or("invalid_history_setting")?;
                self.clipboard_history.configure_images(enabled);
                self.drop_retired_history_selection();
            }
            Some("clear") if self.clipboard_history.enabled => self.clear_clipboard_history(),
            Some("copy") if self.clipboard_history.enabled => {
                let id = request["entry"]
                    .as_str()
                    .and_then(|id| id.parse::<u64>().ok())
                    .ok_or("invalid_history_entry")?;
                let entry = self
                    .clipboard_history
                    .entries
                    .iter()
                    .find(|entry| entry.id == id)
                    .ok_or("history_entry_expired")?;
                let mimes = entry
                    .payload
                    .mimes()
                    .iter()
                    .map(|mime| (*mime).to_owned())
                    .collect::<Vec<_>>();
                let owner = SelectionOwner::History(id);
                self.cancel_clipboard_deliveries();
                self.clipboard_history.capture = None;
                self.clipboard_generation += 1;
                data_device::set_data_device_selection(
                    &self.display_handle,
                    &self.seat,
                    mimes.clone(),
                    owner,
                );
                self.publish_xwayland_selection(SelectionTarget::Clipboard, Some(mimes));
            }
            _ => return Err("invalid_history_operation"),
        }
        Ok(self.clipboard_history.list(query))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn formats_exclude_sensitive_and_non_text_offers() {
        let mimes = |items: &[&str]| {
            items
                .iter()
                .map(|mime| (*mime).to_owned())
                .collect::<Vec<_>>()
        };
        assert_eq!(clipboard_text_mime(&mimes(&["image/png"])), None);
        assert_eq!(
            clipboard_text_mime(&mimes(&["text/plain", "X-KDE-passwordManagerHint"])),
            None
        );
        assert_eq!(
            clipboard_text_mime(&mimes(&["text/plain", "text/plain;charset=utf-8"])),
            Some(TEXT_TYPES[0])
        );
    }

    #[test]
    fn history_deduplicates_searches_caps_and_expires() {
        let mut history = ClipboardHistory::default();
        let now = Instant::now();
        for number in 0..CAPACITY + 1 {
            history.remember(now, Payload::Text(format!("Text {number}").into()));
        }
        assert_eq!(history.entries.len(), CAPACITY);
        assert_eq!(history.list("TEXT 0")["rows"], json!([]));
        let id = history.entries.back().unwrap().id;
        history.remember(now + Duration::from_secs(1), Payload::Text("Text 1".into()));
        assert_eq!(history.entries.len(), CAPACITY);
        assert!(history.entries.front().unwrap().id > id);
        assert_eq!(history.list("tExT 1")["rows"][0]["preview"], "Text 1");
        history.prune(now + RETENTION);
        assert_eq!(history.entries.len(), 1);
        history.prune(now + RETENTION + Duration::from_secs(1));
        assert!(history.entries.is_empty());
    }

    #[test]
    fn history_limits_images_separately_and_disabling_them_retains_text() {
        let mut history = ClipboardHistory {
            enabled: true,
            images_enabled: true,
            ..Default::default()
        };
        let now = Instant::now();
        history.remember(now, Payload::Text("original text".into()));
        let image = |seed| Payload::Png {
            bytes: Arc::from([seed]),
            width: 9,
            height: 7,
        };
        for seed in 0..=PNG_CAPACITY as u8 {
            history.remember(now, image(seed));
        }
        assert_eq!(history.entries.len(), PNG_CAPACITY + 1);
        assert!(!history
            .entries
            .iter()
            .any(|entry| entry.payload == image(0)));
        history.remember(now, image(1));
        assert_eq!(history.entries.len(), PNG_CAPACITY + 1);
        assert!(history.entries.front().unwrap().payload == image(1));
        assert_eq!(
            history.list("png IMAGE")["rows"].as_array().unwrap().len(),
            PNG_CAPACITY
        );
        history.configure_images(false);
        assert_eq!(history.entries.len(), 1);
        assert_eq!(history.list("")["rows"][0]["preview"], "original text");
    }
}
