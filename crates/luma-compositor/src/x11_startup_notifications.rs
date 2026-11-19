//! Startup feedback for other X11 launchers. Wire messages carry no activation authority.
use crate::Luma;
use serde::Serialize;
use smithay::desktop::Window;
use std::{
    collections::{HashMap, HashSet},
    time::{Duration, Instant},
};

const MAX_FRAGMENTS: usize = 32;
const MAX_MESSAGE_BYTES: usize = 4096;
const MAX_SEQUENCES: usize = 128;
const FRAGMENT_TTL: Duration = Duration::from_secs(2);
const ACTIVE_TTL: Duration = Duration::from_secs(15);
const RECORD_TTL: Duration = Duration::from_secs(60);

struct PartialMessage {
    data: Vec<u8>,
    deadline: Instant,
}

#[derive(Default)]
struct Fields {
    name: Option<String>,
    silent: Option<bool>,
    wm_class: Option<String>,
}

impl Fields {
    fn apply(&mut self, update: Self) {
        if update.name.is_some() {
            self.name = update.name;
        }
        if update.silent.is_some() {
            self.silent = update.silent;
        }
        if update.wm_class.is_some() {
            self.wm_class = update.wm_class;
        }
    }
}

enum Message {
    New(Fields),
    Change(Fields),
    Remove,
}

fn parse_message(data: &[u8]) -> Option<(String, Message)> {
    let (message, mut pairs) = std::str::from_utf8(data).ok()?.split_once(':')?;
    let mut fields = HashMap::new();
    loop {
        pairs = pairs.trim_start_matches(' ');
        if pairs.is_empty() {
            break;
        }
        let (key, rest) = pairs.split_once('=')?;
        if key.is_empty()
            || !key
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
        {
            return None;
        }
        let mut value = String::new();
        let mut quoted = false;
        let mut escaped = false;
        let mut end = rest.len();
        for (offset, ch) in rest.char_indices() {
            if escaped {
                value.push(ch);
                escaped = false;
            } else {
                match ch {
                    '\\' => escaped = true,
                    '"' => quoted = !quoted,
                    ' ' if !quoted => {
                        end = offset;
                        break;
                    }
                    _ => value.push(ch),
                }
            }
        }
        if escaped || quoted || fields.insert(key, value).is_some() {
            return None;
        }
        pairs = &rest[end..];
    }
    let id = fields.remove("ID")?;
    if id.is_empty() || id.len() > 1024 || id.chars().any(char::is_control) {
        return None;
    }
    let screen = fields.remove("SCREEN");
    if screen
        .as_ref()
        .is_some_and(|screen| screen.parse::<u32>() != Ok(0))
    {
        return None;
    }
    if message == "remove" {
        return Some((id, Message::Remove));
    }
    let name = fields.remove("NAME").map(|name| {
        // The wire name is display text. Ignore control characters and bound
        // its effect on the snapshot and the menu-bar layout.
        name.chars()
            .filter(|ch| !ch.is_control())
            .take(80)
            .collect::<String>()
    });
    let silent = match fields.get("SILENT").map(String::as_str) {
        Some("0") => Some(false),
        Some("1") => Some(true),
        Some(_) => return None,
        None => None,
    };
    let fields = Fields {
        name,
        silent,
        wm_class: fields.remove("WMCLASS"),
    };
    let message = match message {
        "new" if screen.is_some() && fields.name.as_ref().is_some_and(|name| !name.is_empty()) => {
            Message::New(fields)
        }
        "change" => Message::Change(fields),
        _ => return None,
    };
    Some((id, message))
}

struct Active {
    fields: Fields,
    order: u64,
    window_floor: u64,
}

enum Sequence {
    Waiting(Fields),
    Active(Active),
    Finished,
}

struct Record {
    sequence: Sequence,
    deadline: Instant,
}

#[derive(Default)]
pub(crate) struct ExternalStartups {
    partials: HashMap<u32, PartialMessage>,
    records: HashMap<String, Record>,
    observed_windows: HashSet<Window>,
    order: u64,
}

#[derive(Serialize)]
pub(crate) struct Feedback<'a> {
    count: usize,
    name: &'a str,
}

impl ExternalStartups {
    pub(crate) fn fragment(
        &mut self,
        sender: u32,
        begin: bool,
        bytes: [u8; 20],
        window_floor: u64,
        now: Instant,
    ) {
        self.expire(now);
        if begin {
            self.partials.remove(&sender);
            if self.partials.len() >= MAX_FRAGMENTS {
                return;
            }
            self.partials.insert(
                sender,
                PartialMessage {
                    data: Vec::new(),
                    deadline: now + FRAGMENT_TTL,
                },
            );
        }
        let Some(fragment) = self.partials.get_mut(&sender) else {
            return;
        };
        let end = bytes.iter().position(|&b| b == 0);
        let length = end.unwrap_or(bytes.len());
        if fragment.data.len() + length > MAX_MESSAGE_BYTES {
            self.partials.remove(&sender);
            return;
        }
        fragment.data.extend_from_slice(&bytes[..length]);
        if end.is_some() {
            let message = self.partials.remove(&sender).unwrap();
            if let Some((id, update)) = parse_message(&message.data) {
                self.update(id, update, window_floor, now);
            }
        }
    }

    fn update(&mut self, id: String, message: Message, window_floor: u64, now: Instant) {
        if let Some(record) = self.records.get_mut(&id) {
            match (&mut record.sequence, message) {
                (Sequence::Active(active), Message::New(fields) | Message::Change(fields)) => {
                    active.fields.apply(fields)
                }
                (Sequence::Waiting(amendment), Message::Change(fields)) => amendment.apply(fields),
                (Sequence::Waiting(amendment), Message::New(mut fields)) => {
                    fields.apply(std::mem::take(amendment));
                    self.order = self.order.saturating_add(1);
                    *record = Record {
                        sequence: Sequence::Active(Active {
                            fields,
                            order: self.order,
                            window_floor,
                        }),
                        deadline: now + ACTIVE_TTL,
                    };
                }
                (Sequence::Active(_), Message::Remove) => {
                    record.sequence = Sequence::Finished;
                    record.deadline = now + RECORD_TTL;
                }
                _ => {}
            }
            return;
        }
        if self.records.len() >= MAX_SEQUENCES {
            return;
        }
        let (sequence, deadline) = match message {
            Message::New(fields) => {
                self.order = self.order.saturating_add(1);
                (
                    Sequence::Active(Active {
                        fields,
                        order: self.order,
                        window_floor,
                    }),
                    now + ACTIVE_TTL,
                )
            }
            Message::Change(fields) => (Sequence::Waiting(fields), now + RECORD_TTL),
            Message::Remove => return,
        };
        self.records.insert(id, Record { sequence, deadline });
    }

    fn expire(&mut self, now: Instant) {
        self.partials.retain(|_, fragment| now < fragment.deadline);
        self.records.retain(|_, record| {
            if now < record.deadline {
                return true;
            }
            if matches!(record.sequence, Sequence::Active(_)) {
                record.sequence = Sequence::Finished;
                record.deadline = now + RECORD_TTL;
                return true;
            }
            false
        });
    }

    pub(crate) fn feedback(&self) -> Feedback<'_> {
        let mut latest = (0, "");
        let mut count = 0;
        for record in self.records.values() {
            if let Sequence::Active(active) = &record.sequence {
                if active.fields.silent != Some(true) {
                    count += 1;
                    if active.order > latest.0 {
                        latest = (
                            active.order,
                            active.fields.name.as_deref().unwrap_or_default(),
                        );
                    }
                }
            }
        }
        Feedback {
            count,
            name: latest.1,
        }
    }

    fn active(&self) -> impl Iterator<Item = (&str, &Active)> {
        self.records
            .iter()
            .filter_map(|(id, record)| match &record.sequence {
                Sequence::Active(active) => Some((id.as_str(), active)),
                _ => None,
            })
    }
}

impl Luma {
    pub(crate) fn refresh_external_startups(&mut self) {
        let now = Instant::now();
        let state = &mut self.external_startups;
        state.expire(now);
        state
            .observed_windows
            .retain(|window| self.window_ids.contains_key(window));
        if state.active().next().is_none() {
            return;
        }
        // An XRes-admitted application can finish feedback. A startup message
        // itself never associates a process, changes its workspace, or focuses it.
        let mut windows: Vec<_> = self
            .mapped_windows
            .iter()
            .filter_map(|window| {
                let surface = window.x11_surface().filter(|x| !x.is_override_redirect())?;
                self.window_workspace_admitted(window)
                    .then(|| (self.window_ids[window], window.clone(), surface.clone()))
            })
            .collect();
        windows.sort_unstable_by_key(|(id, _, _)| *id);
        for (window_id, window, surface) in windows {
            let startup_id = self.x11_window_startup_id(&window);
            let state = &mut self.external_startups;
            let sequence = if let Some(id) = startup_id.as_deref() {
                state.active().find(|(active_id, _)| *active_id == id)
            } else if !state.observed_windows.contains(&window) {
                let instance = surface.instance();
                let class = surface.class();
                state
                    .active()
                    .filter(|(_, active)| {
                        window_id >= active.window_floor
                            && active.fields.wm_class.as_ref().is_some_and(|hint| {
                                !hint.is_empty() && (hint == &class || hint == &instance)
                            })
                    })
                    .min_by_key(|(_, active)| active.order)
            } else {
                None
            };
            if let Some((id, active)) = sequence {
                let acknowledge = active
                    .fields
                    .wm_class
                    .as_ref()
                    .is_some_and(|hint| !hint.is_empty());
                let id = id.to_owned();
                state.observed_windows.insert(window);
                state.update(id.clone(), Message::Remove, 0, now);
                if acknowledge {
                    self.send_x11_startup_remove(&id);
                }
            }
        }
    }
}
