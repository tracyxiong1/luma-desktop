//! Bounded, session-local text history on the ordinary Wayland clipboard.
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

use crate::Luma;

const CAPACITY: usize = 32;
const MAX_BYTES: usize = 64 * 1024;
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
    text: Arc<str>,
}

pub(crate) struct TextCapture {
    fd: OwnedFd,
    deadline: Instant,
    data: Vec<u8>,
    limit: usize,
}

struct Delivery {
    fd: OwnedFd,
    deadline: Instant,
    text: Arc<str>,
    offset: usize,
}

#[derive(Default)]
pub(crate) struct ClipboardHistory {
    enabled: bool,
    consent_generation: u64,
    next_id: u64,
    entries: VecDeque<Entry>,
    capture: Option<TextCapture>,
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

impl TextCapture {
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
        let mut block = [0u8; 4096];
        if self.expired(now) {
            return Err(());
        }
        loop {
            match fd_io::read(&self.fd, &mut block) {
                Ok(0) => {
                    let text = String::from_utf8(std::mem::take(&mut self.data)).map_err(|_| ())?;
                    return if text.is_empty() || text.contains('\0') {
                        Err(())
                    } else {
                        Ok(Some(text))
                    };
                }
                Ok(len) if self.data.len() + len <= self.limit => {
                    self.data.extend_from_slice(&block[..len])
                }
                Err(fd_io::Errno::AGAIN) => return Ok(None),
                Err(fd_io::Errno::INTR) => continue,
                _ => return Err(()),
            }
        }
    }
}

impl Delivery {
    fn pending(&mut self, now: Instant) -> bool {
        if now >= self.deadline {
            return false;
        }
        while self.offset < self.text.len() {
            match fd_io::write(&self.fd, &self.text.as_bytes()[self.offset..]) {
                Ok(0) => return false,
                Ok(written) => self.offset += written,
                Err(fd_io::Errno::AGAIN) => return true,
                Err(fd_io::Errno::INTR) => continue,
                Err(_) => return false,
            }
        }
        false
    }
}

impl ClipboardHistory {
    fn remember(&mut self, now: Instant, text: String) {
        let Some(id) = self.next_id.checked_add(1) else {
            return;
        };
        self.next_id = id;
        self.entries.retain(|entry| entry.text.as_ref() != text);
        self.entries.push_front(Entry {
            id,
            at: now,
            text: text.into(),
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
                if !query.is_empty() && !entry.text.to_lowercase().contains(&query) {
                    return None;
                }
                let mut preview: String = entry
                    .text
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
                if entry.text.chars().nth(140).is_some() {
                    preview.push('…');
                }
                Some(json!({"id":entry.id.to_string(), "preview":preview}))
            })
            .collect::<Vec<_>>();
        json!({"available":true, "enabled":self.enabled, "count":self.entries.len(), "rows":rows})
    }

    fn clear(&mut self) {
        self.consent_generation += 1;
        self.entries.clear();
        self.capture = None;
        self.deliveries.clear();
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
        let Some(mime) = mimes.and_then(clipboard_text_mime).map(str::to_owned) else {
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
                state.capture_history_text(&mime);
            }
        });
    }

    fn capture_history_text(&mut self, mime: &str) {
        if let Ok(read) = self.request_clipboard_text(mime, MAX_BYTES) {
            self.clipboard_history.capture = Some(read);
        }
    }

    pub(crate) fn request_clipboard_text(
        &mut self,
        mime: &str,
        limit: usize,
    ) -> Result<TextCapture, &'static str> {
        let (read, write) = TextCapture::open(limit).map_err(|_| "clipboard_unavailable")?;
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
            if let Some(capture) = self.clipboard_history.capture.as_mut() {
                match capture.ready(now) {
                    Ok(None) => {}
                    Ok(Some(text)) if !text.trim().is_empty() => {
                        self.clipboard_history.capture = None;
                        self.clipboard_history.remember(now, text);
                        completed = true;
                    }
                    Ok(Some(_)) | Err(()) => self.clipboard_history.capture = None,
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

    pub(crate) fn deliver_history_text(&mut self, id: u64, mime: &str, fd: OwnedFd) {
        if !self.clipboard_history_available()
            || !self.clipboard_history.enabled
            || !TEXT_TYPES.contains(&mime)
        {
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
        self.queue_clipboard_text(fd, entry.text.clone(), now);
    }

    pub(crate) fn cancel_clipboard_deliveries(&mut self) {
        self.clipboard_history.deliveries.clear();
    }

    pub(crate) fn queue_clipboard_text(&mut self, fd: OwnedFd, text: Arc<str>, now: Instant) {
        if self.clipboard_history.deliveries.len() >= MAX_WRITES || try_nonblocking(&fd).is_err() {
            return;
        }
        let mut delivery = Delivery {
            fd,
            text,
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
                Ok(json!({"available":false, "enabled":false, "count":0, "rows":[]}))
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
                }
                self.clipboard_history.enabled = enabled;
            }
            Some("clear") if self.clipboard_history.enabled => self.clear_clipboard_history(),
            Some("copy") if self.clipboard_history.enabled => {
                let id = request["entry"]
                    .as_str()
                    .and_then(|id| id.parse::<u64>().ok())
                    .ok_or("invalid_history_entry")?;
                if !self
                    .clipboard_history
                    .entries
                    .iter()
                    .any(|entry| entry.id == id)
                {
                    return Err("history_entry_expired");
                }
                let owner = SelectionOwner::History(id);
                let mimes = TEXT_TYPES.map(str::to_owned).to_vec();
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
            history.remember(now, format!("Text {number}"));
        }
        assert_eq!(history.entries.len(), CAPACITY);
        assert_eq!(history.list("TEXT 0")["rows"], json!([]));
        let id = history.entries.back().unwrap().id;
        history.remember(now + Duration::from_secs(1), "Text 1".into());
        assert_eq!(history.entries.len(), CAPACITY);
        assert!(history.entries.front().unwrap().id > id);
        assert_eq!(history.list("tExT 1")["rows"][0]["preview"], "Text 1");
        history.prune(now + RETENTION);
        assert_eq!(history.entries.len(), 1);
        history.prune(now + RETENTION + Duration::from_secs(1));
        assert!(history.entries.is_empty());
    }
}
