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
use smithay::reexports::calloop::{
    generic::Generic, Interest, LoopHandle, Mode, PostAction, RegistrationToken,
};
use smithay::wayland::selection::{data_device, SelectionTarget};
use smithay::xwayland::xwm::XwmId;

use crate::{
    remote_clipboard_png::{PNG, PNG_SIGNATURE},
    Luma,
};

const CAPACITY: usize = 32;
pub(crate) const MAX_BYTES: usize = 64 * 1024;
const MAX_PNG_BYTES: usize = 1024 * 1024;
const PNG_CAPACITY: usize = 8;
const MAX_IMAGE_EDGE: u32 = 4096;
const TRANSFER_BATCH: usize = 64 * 1024;
const RETENTION: Duration = Duration::from_secs(3600);
const TRANSFER_TIMEOUT: Duration = Duration::from_secs(1);
const MAX_WRITES: usize = 8;
pub(crate) const TEXT_TYPES: [&str; 2] = ["text/plain;charset=utf-8", "text/plain"];
const FORMATTING_TYPES: [&str; 2] = ["text/html", "text/markdown"];

#[derive(Clone, Debug)]
pub enum SelectionOwner {
    Xwayland { xwm: XwmId, generation: u64 },
    History(u64),
    Remote(u64),
    Snapshot(u64),
}

struct Entry {
    id: u64,
    at: Instant,
    payload: Payload,
    formatting: Vec<(&'static str, Arc<str>)>,
}

impl Entry {
    fn mimes(&self) -> Vec<String> {
        self.payload
            .mimes()
            .iter()
            .copied()
            .chain(self.formatting.iter().map(|(mime, _)| *mime))
            .map(str::to_owned)
            .collect()
    }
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
    wake: Option<ClipboardWake>,
    deadline: Instant,
    data: Vec<u8>,
    limit: usize,
}

pub(crate) struct ClipboardWake {
    handle: LoopHandle<'static, Luma>,
    token: RegistrationToken,
}

impl ClipboardWake {
    pub(crate) fn watch(
        handle: &LoopHandle<'static, Luma>,
        fd: &OwnedFd,
        interest: Interest,
    ) -> Option<Self> {
        // The existing dispatch pass moves the bytes. Watch readiness edges
        // so an idle or backed-up pipe cannot drive an always-ready loop.
        let wake = Generic::new(fd.try_clone().ok()?, interest, Mode::Edge);
        let token = handle
            .insert_source(wake, |_, _, _| Ok(PostAction::Continue))
            .ok()?;
        Some(Self {
            handle: handle.clone(),
            token,
        })
    }
}

impl Drop for ClipboardWake {
    fn drop(&mut self) {
        self.handle.remove(self.token);
    }
}

pub(crate) enum ClipboardReadError {
    Unavailable,
    TooLarge,
}

struct HistoryCapture {
    primary: Option<(CaptureKind, ClipboardCapture)>,
    pending_formats: Vec<(&'static str, ClipboardCapture)>,
    finished_formats: Vec<(&'static str, Arc<str>)>,
    entry: Option<u64>,
}

struct Delivery {
    fd: OwnedFd,
    _wake: Option<ClipboardWake>,
    deadline: Instant,
    payload: Payload,
    formatted: bool,
    offset: usize,
}

#[derive(Default)]
pub(crate) struct ClipboardHistory {
    enabled: bool,
    images_enabled: bool,
    formatting_enabled: bool,
    consent_generation: u64,
    next_id: u64,
    entries: VecDeque<Entry>,
    capture: Option<HistoryCapture>,
    deliveries: Vec<Delivery>,
}

pub(crate) fn sensitive_clipboard_marker(mime: &str) -> bool {
    [
        "x-kde-passwordmanagerhint",
        "application/x-kde-passwordmanagerhint",
        "application/x-luma-sensitive",
        "application/x-keepassxc",
    ]
    .iter()
    .any(|kind| mime.trim().eq_ignore_ascii_case(kind))
}

pub(crate) fn clipboard_formats_allowed(mimes: &[String]) -> bool {
    !mimes.iter().any(|mime| {
        sensitive_clipboard_marker(mime)
            || ["text/uri-list", "x-special/gnome-copied-files"]
                .iter()
                .any(|kind| mime.trim().eq_ignore_ascii_case(kind))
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

fn formatting_source(mimes: &[String], canonical: &str) -> Option<String> {
    mimes
        .iter()
        .find(|mime| {
            let (kind, parameters) = mime.split_once(';').unwrap_or((mime, ""));
            kind.trim().eq_ignore_ascii_case(canonical)
                && (parameters.is_empty()
                    || parameters.trim().eq_ignore_ascii_case("charset=utf-8"))
        })
        .cloned()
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
            wake: None,
            data: Vec::new(),
            deadline: Instant::now() + TRANSFER_TIMEOUT,
            limit,
        };
        Ok((read, write))
    }

    pub(crate) fn expired(&self, now: Instant) -> bool {
        now >= self.deadline
    }

    pub(crate) fn wake_on_readable(&mut self, handle: &LoopHandle<'static, Luma>) {
        self.wake = ClipboardWake::watch(handle, &self.fd, Interest::READ);
    }

    pub(crate) fn ready(&mut self, now: Instant) -> Result<Option<String>, ()> {
        self.ready_bytes(now)?.map(clipboard_text).transpose()
    }

    pub(crate) fn poll_text(&mut self) -> Result<Option<String>, ClipboardReadError> {
        self.poll_bytes()?
            .map(|bytes| {
                if bytes.is_empty() {
                    Ok(String::new())
                } else {
                    clipboard_text(bytes).map_err(|_| ClipboardReadError::Unavailable)
                }
            })
            .transpose()
    }

    fn ready_bytes(&mut self, now: Instant) -> Result<Option<Vec<u8>>, ()> {
        if self.expired(now) {
            return Err(());
        }
        self.poll_bytes().map_err(|_| ())
    }

    pub(crate) fn ready_paste_text(
        &mut self,
        now: Instant,
    ) -> Result<Option<String>, ClipboardReadError> {
        if self.expired(now) {
            return Err(ClipboardReadError::Unavailable);
        }
        self.poll_text()
    }

    pub(crate) fn into_stream(self) -> (OwnedFd, Vec<u8>) {
        (self.fd, self.data)
    }

    fn poll_bytes(&mut self) -> Result<Option<Vec<u8>>, ClipboardReadError> {
        let mut block = [0u8; 4096];
        for _ in 0..TRANSFER_BATCH / block.len() {
            // Keep the first byte beyond the capture limit so a protected
            // paste can continue consuming this same pipe without a new send.
            let remaining = self.limit.saturating_sub(self.data.len());
            let read_len = block.len().min(remaining.saturating_add(1));
            match fd_io::read(&self.fd, &mut block[..read_len]) {
                Ok(0) => return Ok(Some(std::mem::take(&mut self.data))),
                Ok(len) => {
                    self.data.extend_from_slice(&block[..len]);
                    if len > remaining {
                        return Err(ClipboardReadError::TooLarge);
                    }
                }
                Err(fd_io::Errno::AGAIN) => return Ok(None),
                Err(fd_io::Errno::INTR) => continue,
                _ => return Err(ClipboardReadError::Unavailable),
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
    fn remember(&mut self, now: Instant, payload: Payload) -> Option<u64> {
        let id = self.next_id.checked_add(1)?;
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
            formatting: Vec::new(),
        });
        self.entries.truncate(CAPACITY);
        Some(id)
    }

    fn refresh_capture(&mut self, now: Instant) -> bool {
        let Some(mut capture) = self.capture.take() else {
            return false;
        };
        let mut remembered = false;
        if let Some((kind, read)) = capture.primary.as_mut() {
            match read.ready_bytes(now) {
                Ok(None) => {}
                Ok(Some(bytes)) => {
                    let Some(payload) = kind.payload(bytes) else {
                        return false;
                    };
                    let Some(id) = self.remember(now, payload) else {
                        return false;
                    };
                    capture.entry = Some(id);
                    capture.primary = None;
                    remembered = true;
                }
                Err(()) => return false,
            }
        }
        capture
            .pending_formats
            .retain_mut(|(mime, read)| match read.ready_bytes(now) {
                Ok(None) => true,
                Ok(Some(bytes)) => {
                    if let Ok(text) = clipboard_text(bytes) {
                        if !text.trim().is_empty() {
                            capture.finished_formats.push((*mime, text.into()));
                        }
                    }
                    false
                }
                Err(()) => false,
            });
        if let Some(id) = capture.entry {
            let Some(entry) = self.entries.iter_mut().find(|entry| entry.id == id) else {
                return remembered;
            };
            entry.formatting.append(&mut capture.finished_formats);
        }
        if capture.primary.is_some() || !capture.pending_formats.is_empty() {
            self.capture = Some(capture);
        }
        remembered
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
               "formatting_enabled":self.formatting_enabled,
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
            if self
                .capture
                .as_ref()
                .is_some_and(|capture| matches!(capture.primary, Some((CaptureKind::Png, _))))
            {
                self.capture = None;
            }
        }
    }

    fn configure_formatting(&mut self, enabled: bool) {
        if self.formatting_enabled == enabled {
            return;
        }
        self.formatting_enabled = enabled;
        self.consent_generation += 1;
        if !enabled {
            for entry in &mut self.entries {
                entry.formatting.clear();
            }
            self.deliveries.retain(|delivery| !delivery.formatted);
            if let Some(capture) = &mut self.capture {
                capture.pending_formats.clear();
                capture.finished_formats.clear();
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
        let formats =
            if self.clipboard_history.formatting_enabled && matches!(kind, CaptureKind::Text) {
                FORMATTING_TYPES
                    .into_iter()
                    .filter_map(|format| {
                        formatting_source(mimes, format).map(|source| (format, source))
                    })
                    .collect::<Vec<_>>()
            } else {
                Vec::new()
            };
        let selection = self.clipboard_generation;
        let consent = self.clipboard_history.consent_generation;
        self.loop_handle.insert_idle(move |state| {
            if selection == state.clipboard_generation
                && consent == state.clipboard_history.consent_generation
                && state.clipboard_history.enabled
                && state.clipboard_history_available()
            {
                if let Ok(mut read) = state.request_clipboard_capture(&mime, limit) {
                    read.wake_on_readable(&state.loop_handle);
                    let pending_formats = formats
                        .into_iter()
                        .filter_map(|(format, source)| {
                            state
                                .request_clipboard_capture(&source, MAX_BYTES)
                                .ok()
                                .map(|read| (format, read))
                        })
                        .collect();
                    state.clipboard_history.capture = Some(HistoryCapture {
                        primary: Some((kind, read)),
                        pending_formats,
                        finished_formats: Vec::new(),
                        entry: None,
                    });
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
        let Some(write) = self.deliver_clipboard_snapshot(self.clipboard_generation, mime, write)
        else {
            return Ok(());
        };
        let owner = data_device::current_data_device_selection_userdata(&self.seat)
            .as_deref()
            .cloned();
        if matches!(owner, Some(SelectionOwner::Snapshot(_))) {
            return Err("clipboard_unavailable");
        }
        if let Some(SelectionOwner::Xwayland { xwm, .. }) = owner {
            let xwm = self
                .xwm
                .as_mut()
                .filter(|state| state.id() == xwm)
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
            let completed = self.clipboard_history.refresh_capture(now);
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
        let Some(entry) = self
            .clipboard_history
            .entries
            .iter()
            .find(|entry| entry.id == id && now.duration_since(entry.at) < RETENTION)
        else {
            return;
        };
        if entry.payload.mimes().contains(&mime) {
            let _ = self.queue_clipboard_payload(fd, entry.payload.clone(), now, false);
        } else if let Some((_, value)) = entry.formatting.iter().find(|(format, _)| *format == mime)
        {
            let _ = self.queue_clipboard_payload(fd, Payload::Text(value.clone()), now, true);
        }
    }

    pub(crate) fn cancel_clipboard_deliveries(&mut self) {
        self.clipboard_history.deliveries.clear();
    }

    pub(crate) fn queue_clipboard_text(&mut self, fd: OwnedFd, text: Arc<str>, now: Instant) {
        let _ = self.try_queue_clipboard_text(fd, text, now);
    }

    pub(crate) fn try_queue_clipboard_text(
        &mut self,
        fd: OwnedFd,
        text: Arc<str>,
        now: Instant,
    ) -> Option<OwnedFd> {
        self.queue_clipboard_payload(fd, Payload::Text(text), now, false)
    }

    fn queue_clipboard_payload(
        &mut self,
        fd: OwnedFd,
        payload: Payload,
        now: Instant,
        formatted: bool,
    ) -> Option<OwnedFd> {
        if self.clipboard_history.deliveries.len() >= MAX_WRITES || try_nonblocking(&fd).is_err() {
            return Some(fd);
        }
        let mut delivery = Delivery {
            _wake: ClipboardWake::watch(&self.loop_handle, &fd, Interest::WRITE),
            fd,
            payload,
            formatted,
            offset: 0,
            deadline: now + TRANSFER_TIMEOUT,
        };
        if delivery.pending(now) {
            self.clipboard_history.deliveries.push(delivery);
        }
        None
    }

    fn publish_history_entry(&mut self, id: u64, mimes: Vec<String>) {
        self.clipboard_generation += 1;
        data_device::set_data_device_selection(
            &self.display_handle,
            &self.seat,
            mimes.clone(),
            SelectionOwner::History(id),
        );
        self.publish_xwayland_selection(SelectionTarget::Clipboard, Some(mimes));
    }

    pub(crate) fn clipboard_history_command(
        &mut self,
        request: &Value,
    ) -> Result<Value, &'static str> {
        if !self.clipboard_history_available() {
            return if request["operation"] == "list" {
                Ok(
                    json!({"available":false, "enabled":false, "images_enabled":false,
                           "formatting_enabled":false, "count":0, "rows":[]}),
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
                    self.clipboard_history.formatting_enabled = false;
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
            Some("configure_formatting") if self.clipboard_history.enabled => {
                let enabled = request["enabled"]
                    .as_bool()
                    .ok_or("invalid_history_setting")?;
                let retire_formatting =
                    data_device::current_data_device_selection_userdata(&self.seat)
                        .as_deref()
                        .and_then(|owner| {
                            let SelectionOwner::History(id) = owner else {
                                return None;
                            };
                            if !enabled
                                && self
                                    .clipboard_history
                                    .entries
                                    .iter()
                                    .any(|entry| entry.id == *id && !entry.formatting.is_empty())
                            {
                                Some(*id)
                            } else {
                                None
                            }
                        });
                self.clipboard_history.configure_formatting(enabled);
                if let Some(id) = retire_formatting {
                    self.publish_history_entry(
                        id,
                        TEXT_TYPES.iter().map(|mime| (*mime).into()).collect(),
                    );
                }
            }
            Some("clear") if self.clipboard_history.enabled => self.clear_clipboard_history(),
            Some(operation @ ("copy" | "remove")) if self.clipboard_history.enabled => {
                let id = request["entry"]
                    .as_str()
                    .and_then(|id| id.parse::<u64>().ok())
                    .ok_or("invalid_history_entry")?;
                let index = self
                    .clipboard_history
                    .entries
                    .iter()
                    .position(|entry| entry.id == id)
                    .ok_or("history_entry_expired")?;
                if operation == "remove" {
                    self.clipboard_history.entries.remove(index);
                    if self
                        .clipboard_history
                        .capture
                        .as_ref()
                        .is_some_and(|capture| capture.entry == Some(id))
                    {
                        self.clipboard_history.capture = None;
                    }
                    self.drop_retired_history_selection();
                } else {
                    let mimes = self.clipboard_history.entries[index].mimes();
                    self.cancel_clipboard_deliveries();
                    self.clipboard_history.capture = None;
                    self.publish_history_entry(id, mimes);
                }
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

    #[test]
    fn formatting_requires_utf8_offers() {
        let offers = [
            "text/html;charset=ISO-8859-1",
            "Text/HTML; charset=UTF-8",
            "text/markdown",
        ]
        .map(str::to_owned);
        assert_eq!(
            formatting_source(&offers, "text/html").as_deref(),
            Some("Text/HTML; charset=UTF-8")
        );
        assert_eq!(
            formatting_source(&offers, "text/markdown").as_deref(),
            Some("text/markdown")
        );
        assert!(formatting_source(&offers[..1], "text/html").is_none());
    }

    #[test]
    fn pending_or_oversized_formatting_keeps_plain_text_immediately() {
        let mut history = ClipboardHistory {
            enabled: true,
            formatting_enabled: true,
            ..Default::default()
        };
        let _no_spawn = crate::TEST_PROCESS_SPAWN.read().unwrap();
        let (primary, plain) = ClipboardCapture::open(16).unwrap();
        let (markup, html) = ClipboardCapture::open(16).unwrap();
        let (oversized, markdown) = ClipboardCapture::open(4).unwrap();
        history.capture = Some(HistoryCapture {
            primary: Some((CaptureKind::Text, primary)),
            pending_formats: vec![("text/html", markup), ("text/markdown", oversized)],
            finished_formats: Vec::new(),
            entry: None,
        });
        assert_eq!(fd_io::write(&plain, b"sample").unwrap(), 6);
        drop(plain);
        assert_eq!(fd_io::write(&markdown, b"exceeds").unwrap(), 7);
        drop(markdown);
        assert!(history.refresh_capture(Instant::now()));
        let id = history.entries[0].id;
        assert!(history.entries[0].formatting.is_empty());
        assert_eq!(fd_io::write(&html, b"<b>sample</b>").unwrap(), 13);
        drop(html);
        assert!(!history.refresh_capture(Instant::now()));
        assert!(history.capture.is_none());
        assert_eq!(history.entries[0].id, id);
        assert_eq!(
            history.entries[0].formatting,
            vec![("text/html", Arc::from("<b>sample</b>"))]
        );
        history.configure_formatting(false);
        assert!(history.entries[0].formatting.is_empty());
        assert!(history.entries[0].payload == Payload::Text(Arc::from("sample")));
    }
}
