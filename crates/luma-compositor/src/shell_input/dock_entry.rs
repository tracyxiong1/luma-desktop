//! Navigation notices for a new trusted Dock borrow, never action receipts.
use super::*;

struct Entry {
    feed: Weak<LumaShellKeyboardV1>,
    device: WlKeyboard,
    surface: WlSurface,
    origin: InputOrigin,
    generation: u64,
}
impl Entry {
    fn revoke(&self) {
        if let Some(feed) = self.feed.upgrade().ok().filter(|feed| feed.version() >= 4) {
            feed.dock_entry_revoked(
                (self.origin.shell.generation >> 32) as u32,
                self.origin.shell.generation as u32,
                (self.generation >> 32) as u32,
                self.generation as u32,
            );
        }
    }
}

#[derive(Default)]
pub(super) struct DockEntries {
    entries: Vec<Entry>,
    pending: Option<Delivery>,
    issued: u64,
    revoked: u64,
}
struct Delivery {
    surface: WlSurface,
    serial: Serial,
    origin: InputOrigin,
    generation: u64,
    feeds: Vec<Feed>,
}
impl DockEntries {
    pub(super) fn revoke_all(&mut self) {
        self.pending = None;
        for entry in self.entries.drain(..) {
            entry.revoke();
            self.revoked = self.revoked.saturating_add(1);
        }
    }
    pub(super) fn prune(&mut self, feeds: &[Feed], current: Option<InputOrigin>) {
        if self
            .pending
            .as_ref()
            .is_some_and(|plan| Some(plan.origin) != current || !plan.surface.is_alive())
        {
            self.pending = None;
        }
        self.entries.retain(|entry| {
            let keep = Some(entry.origin) == current
                && entry.surface.is_alive()
                && entry.device.is_alive()
                && entry.feed.upgrade().is_ok_and(|feed| feed.is_alive())
                && feeds.iter().any(|feed| feed.id() == entry.feed.id());
            if !keep {
                entry.revoke();
                self.revoked = self.revoked.saturating_add(1);
            }
            keep
        });
    }
    pub(super) fn remove_feed(&mut self, feed: &ObjectId) {
        if let Some(plan) = self.pending.as_mut() {
            plan.feeds.retain(|f| f.id() != *feed);
        }
        // Destroyed client proxies are retired locally; do not send to one.
        let before = self.entries.len();
        self.entries.retain(|entry| entry.feed.id() != *feed);
        self.revoked = self
            .revoked
            .saturating_add((before - self.entries.len()) as u64);
    }
    pub(super) fn snapshot(&self) -> Value {
        json!({"live":self.entries.len(),"limit":MAX_FEEDS,"pending":self.pending.is_some(),
            "issued":self.issued,"revoked":self.revoked,
            "entries":self.entries.iter().map(|entry| json!({
                "feed":entry.feed.id().protocol_id(),
                "keyboard":entry.device.id().protocol_id(),
                "surface":entry.surface.id().protocol_id(),
                "shell_generation":entry.origin.shell.generation.to_string(),
                "entry_generation":entry.generation.to_string(),
                "source":entry.origin.source,
            })).collect::<Vec<_>>()})
    }
}

impl ShellInput {
    /// Prepare validated feeds outside keyboard internal locks. Sending here
    /// would put metadata before an old same-client leave inside set_focus.
    pub(crate) fn prepare_dock_entry(
        &mut self,
        surface: &WlSurface,
        serial: Serial,
        origin: InputOrigin,
        generation: u64,
        seat: &Seat<Luma>,
    ) {
        self.prune(Some(origin), seat);
        // Even an independently cancelled old borrow cannot acquire this one.
        self.dock_entries.revoke_all();
        if generation == 0 || origin.shell.generation == 0 || !surface.is_alive() {
            return;
        }
        let feeds = self
            .feeds
            .iter()
            .filter(|feed| {
                let Feed::Keyboard(resource, keyboard) = feed else {
                    return false;
                };
                resource.upgrade().is_ok_and(|r| r.version() >= 4)
                    && keyboard.id().same_client_as(&surface.id())
            })
            .cloned()
            .collect();
        self.dock_entries.pending = Some(Delivery {
            surface: surface.clone(),
            serial,
            origin,
            generation,
            feeds,
        });
    }

    /// Exact KeyboardTarget::enter callback, immediately before the standard
    /// event. The prepared device list avoids reentering any seat locks here.
    fn deliver_dock_entry(
        &mut self,
        surface: &WlSurface,
        serial: Serial,
        current: Option<InputOrigin>,
    ) {
        let Some(plan) = self.dock_entries.pending.take() else {
            return;
        };
        if plan.surface != *surface
            || plan.serial != serial
            || Some(plan.origin) != current
            || !surface.is_alive()
        {
            return;
        }
        let origin = plan.origin;
        let generation = plan.generation;
        for feed in &plan.feeds {
            let Feed::Keyboard(resource, keyboard) = feed else {
                continue;
            };
            let Ok(resource) = resource.upgrade() else {
                continue;
            };
            if resource.version() < 4 || !resource.is_alive() || !keyboard.is_alive() {
                continue;
            }
            // One entry per already-bounded, validated live device feed.
            resource.dock_entry(
                Some(surface),
                serial.into(),
                (origin.shell.generation >> 32) as u32,
                origin.shell.generation as u32,
                (generation >> 32) as u32,
                generation as u32,
            );
            self.dock_entries.entries.push(Entry {
                feed: resource.downgrade(),
                device: keyboard.clone(),
                surface: surface.clone(),
                origin,
                generation,
            });
            self.dock_entries.issued = self.dock_entries.issued.saturating_add(1);
        }
    }

    pub(crate) fn finish_dock_entry(&mut self) {
        // A redirected/missing enter must not lend its plan to a later event.
        self.dock_entries.pending = None;
    }

    /// Also called from seat callbacks: never query focus/grab or reenter seat.
    pub(crate) fn revoke_dock_entry(&mut self, origin: InputOrigin, generation: u64) {
        if self
            .dock_entries
            .pending
            .as_ref()
            .is_some_and(|plan| plan.origin == origin && plan.generation == generation)
        {
            self.dock_entries.pending = None;
        }
        self.dock_entries.entries.retain(|entry| {
            let keep = entry.origin != origin || entry.generation != generation;
            if !keep {
                entry.revoke();
                self.dock_entries.revoked = self.dock_entries.revoked.saturating_add(1);
            }
            keep
        });
    }
}

impl Luma {
    pub(crate) fn issue_dock_entry(
        &mut self,
        seat: &Seat<Self>,
        surface: &WlSurface,
        serial: Serial,
    ) {
        if seat == &self.seat {
            let current = self.capture_shell_input_origin();
            self.shell_input
                .deliver_dock_entry(surface, serial, current);
        }
    }
}
