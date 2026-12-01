//! Immutable host-input gestures, retained across focus and IME queues.
//!
//! The caller observes every physical key/button edge before focus, system-key
//! or IME queues. It retains the returned edge in those queues. Actual Shell
//! delivery later calls `inspect`, while a complete-click action calls
//! `consume_pair` after separately validating its feed/client/seat/surface.
//!
//! No serial, feed, surface, JSON authority, or seat mutation lives here. An
//! origin is an opaque Copy + Eq value supplied by the compositor, not a client.
//! `None` means unattributed input; native input uses a real native origin.

use std::{
    collections::{BTreeMap, VecDeque},
    time::{Duration, Instant},
};

pub const MAX_GESTURES: usize = 256;
pub const HOST_TTL: Duration = Duration::from_secs(30);
pub const MAX_KEY_CODE: u32 = 0x2ff;
pub const FIRST_BUTTON_CODE: u32 = 0x110;
pub const LAST_BUTTON_CODE: u32 = 0x11f;
pub const MAX_HELD_SLOTS: usize =
    (MAX_KEY_CODE + 1) as usize + (LAST_BUTTON_CODE - FIRST_BUTTON_CODE + 1) as usize;

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum GestureKind {
    Key,
    Button,
}

impl GestureKind {
    fn supports(self, code: u32) -> bool {
        match self {
            Self::Key => code <= MAX_KEY_CODE,
            Self::Button => (FIRST_BUTTON_CODE..=LAST_BUTTON_CODE).contains(&code),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum EdgePhase {
    Press,
    Repeat,
    Release,
    OrphanRelease,
}

/// An immutable stamp from one observed host edge. Its fields are private so
/// callers cannot accidentally replace the captured origin or pair identifier.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct GestureEdge<O> {
    id: Option<u64>,
    entry_order: u64,
    kind: GestureKind,
    code: u32,
    phase: EdgePhase,
    origin: Option<O>,
}

impl<O: Copy> GestureEdge<O> {
    pub fn id(self) -> Option<u64> {
        self.id
    }

    pub fn entry_order(self) -> u64 {
        self.entry_order
    }

    pub fn kind(self) -> GestureKind {
        self.kind
    }

    pub fn code(self) -> u32 {
        self.code
    }

    pub fn phase(self) -> EdgePhase {
        self.phase
    }

    pub fn origin(self) -> Option<O> {
        self.origin
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum GestureStatus {
    Pressed,
    Released,
    Cancelled,
    Spent,
    MenuReserved,
}

/// Immutable when borrowed/returned to a caller. `Released` is host state: the
/// earlier press may still be queued and not yet delivered to a Shell client.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct GestureRecord<O> {
    id: u64,
    kind: GestureKind,
    code: u32,
    origin: Option<O>,
    started: Instant,
    press_order: u64,
    release_order: Option<u64>,
    status: GestureStatus,
}

impl<O: Copy> GestureRecord<O> {
    pub fn released(self) -> bool {
        self.release_order.is_some()
    }

    pub fn started(self) -> Instant {
        self.started
    }

    #[cfg(test)]
    pub fn status(self) -> GestureStatus {
        self.status
    }

    fn live_at(&self, now: Instant) -> bool {
        now.checked_duration_since(self.started)
            .is_some_and(|age| age < HOST_TTL)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum GestureError {
    Exhausted,
    Unattributed,
    UnsupportedEdge,
    Unavailable,
    Expired,
    OriginMismatch,
    Cancelled,
    Spent,
    EdgeMismatch,
    PairMismatch,
    NotHeld,
}

#[derive(Clone, Copy)]
struct Held<O> {
    id: u64,
    origin: Option<O>,
    cancelled: bool,
}

/// A specific cancelled key slot, captured only after revoking its authority.
/// This is not an input edge: a separately ordered host-up observation may
/// remove this exact slot without making its old record consumable again.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct CancelledKey<O> {
    code: u32,
    id: u64,
    origin: Option<O>,
}

impl<O> CancelledKey<O> {
    pub fn code(&self) -> u32 {
        self.code
    }
}

/// One seat / one ordered host source. The fixed code domains bound held slots
/// even if all gesture records are evicted. A dropped record never forgets that
/// its physical code remains held, so a repeat cannot become a new gesture.
pub struct GestureTracker<O> {
    records: VecDeque<GestureRecord<O>>,
    held: BTreeMap<(GestureKind, u32), Held<O>>,
    current_origin: Option<O>,
    last_id: u64,
    last_order: u64,
    exhausted: bool,
}

impl<O: Copy + Eq> Default for GestureTracker<O> {
    fn default() -> Self {
        Self::new()
    }
}

impl<O: Copy + Eq> GestureTracker<O> {
    pub fn new() -> Self {
        Self {
            records: VecDeque::new(),
            held: BTreeMap::new(),
            current_origin: None,
            last_id: 0,
            last_order: 0,
            exhausted: false,
        }
    }

    /// Observe a physical edge, after the source fence but before input queues.
    ///
    /// `None` means unsupported code or permanent counter exhaustion. The caller
    /// may still route ordinary input; it must not fabricate a replacement stamp.
    /// Repeat/orphan/unattributed edges are returned for truthful diagnostics but
    /// are not issuable. Queued edges must be retained without reconstruction.
    pub fn observe(
        &mut self,
        origin: Option<O>,
        kind: GestureKind,
        code: u32,
        pressed: bool,
        now: Instant,
    ) -> Option<GestureEdge<O>> {
        if origin != self.current_origin {
            self.cancel_all();
            self.current_origin = origin;
        }
        self.prune(now);
        let slot = (kind, code);
        if self.exhausted {
            if !pressed {
                self.held.remove(&slot);
            }
            return None;
        }
        let Some(order) = self.last_order.checked_add(1) else {
            self.exhaust();
            if !pressed {
                self.held.remove(&slot);
            }
            return None;
        };
        self.last_order = order;
        if !kind.supports(code) {
            return None;
        }

        if pressed {
            if let Some(held) = self.held.get(&slot) {
                return Some(GestureEdge {
                    id: Some(held.id),
                    entry_order: order,
                    kind,
                    code,
                    phase: EdgePhase::Repeat,
                    origin: held.origin,
                });
            }
            let Some(id) = self.last_id.checked_add(1) else {
                self.exhaust();
                return None;
            };
            self.last_id = id;
            if self.records.len() == MAX_GESTURES {
                // The held slot of an evicted press deliberately survives.
                self.records.pop_front();
            }
            self.records.push_back(GestureRecord {
                id,
                kind,
                code,
                origin,
                started: now,
                press_order: order,
                release_order: None,
                status: GestureStatus::Pressed,
            });
            self.held.insert(
                slot,
                Held {
                    id,
                    origin,
                    cancelled: false,
                },
            );
            debug_assert!(self.held.len() <= MAX_HELD_SLOTS);
            Some(GestureEdge {
                id: Some(id),
                entry_order: order,
                kind,
                code,
                phase: EdgePhase::Press,
                origin,
            })
        } else if let Some(held) = self.held.remove(&slot) {
            if let Some(record) = self.records.iter_mut().find(|r| r.id == held.id) {
                record.release_order = Some(order);
                if record.status == GestureStatus::Pressed {
                    record.status = GestureStatus::Released;
                }
            }
            Some(GestureEdge {
                id: Some(held.id),
                entry_order: order,
                kind,
                code,
                phase: EdgePhase::Release,
                origin: held.origin,
            })
        } else {
            Some(GestureEdge {
                id: None,
                entry_order: order,
                kind,
                code,
                phase: EdgePhase::OrphanRelease,
                origin: None,
            })
        }
    }

    /// Validate an edge at actual delivery or receipt consumption. This does not
    /// validate a feed/surface and does not authorize an application action.
    /// In particular, a Released record may still issue its earlier queued press.
    pub fn inspect(
        &self,
        edge: GestureEdge<O>,
        current: Option<O>,
        now: Instant,
    ) -> Result<&GestureRecord<O>, GestureError> {
        self.inspect_record(edge, current, now, false)
    }

    fn inspect_record(
        &self,
        edge: GestureEdge<O>,
        current: Option<O>,
        now: Instant,
        menu_release: bool,
    ) -> Result<&GestureRecord<O>, GestureError> {
        if self.exhausted {
            return Err(GestureError::Exhausted);
        }
        if !matches!(edge.phase, EdgePhase::Press | EdgePhase::Release) {
            return Err(GestureError::UnsupportedEdge);
        }
        let id = edge.id.ok_or(GestureError::Unattributed)?;
        let record = self
            .records
            .iter()
            .find(|record| record.id == id)
            .ok_or(GestureError::Unavailable)?;
        if !record.live_at(now) {
            return Err(GestureError::Expired);
        }
        if record.origin.is_none() {
            return Err(GestureError::Unattributed);
        }
        if record.origin != current || self.current_origin != current {
            return Err(GestureError::OriginMismatch);
        }
        match record.status {
            GestureStatus::Cancelled => return Err(GestureError::Cancelled),
            GestureStatus::Spent => return Err(GestureError::Spent),
            GestureStatus::MenuReserved if menu_release && edge.phase == EdgePhase::Release => {}
            GestureStatus::MenuReserved => return Err(GestureError::Spent),
            GestureStatus::Pressed | GestureStatus::Released if menu_release => {
                return Err(GestureError::Spent)
            }
            GestureStatus::Pressed | GestureStatus::Released => {}
        }
        if edge.kind != record.kind || edge.code != record.code || edge.origin != record.origin {
            return Err(GestureError::EdgeMismatch);
        }
        let matching_order = match edge.phase {
            EdgePhase::Press => edge.entry_order == record.press_order,
            EdgePhase::Release => record.release_order == Some(edge.entry_order),
            EdgePhase::Repeat | EdgePhase::OrphanRelease => false,
        };
        if !matching_order {
            return Err(GestureError::EdgeMismatch);
        }
        Ok(record)
    }

    /// A queued original press remains usable after its real release. Repeat
    /// and release edges cannot stand in for that original press.
    pub fn inspect_press(
        &self,
        press: GestureEdge<O>,
        current: Option<O>,
        now: Instant,
    ) -> Result<&GestureRecord<O>, GestureError> {
        if press.phase != EdgePhase::Press {
            return Err(GestureError::UnsupportedEdge);
        }
        self.inspect(press, current, now)
    }

    /// A long-press opening additionally needs the exact physical slot to be
    /// held now. A later press of the same key/button cannot extend its life.
    pub fn inspect_held_press(
        &self,
        press: GestureEdge<O>,
        current: Option<O>,
        now: Instant,
    ) -> Result<&GestureRecord<O>, GestureError> {
        let record = self.inspect_press(press, current, now)?;
        let held = self.held.get(&(press.kind, press.code));
        if record.status != GestureStatus::Pressed
            || !held.is_some_and(|held| {
                held.id == record.id && held.origin == record.origin && !held.cancelled
            })
        {
            return Err(GestureError::NotHeld);
        }
        Ok(record)
    }

    /// Caller checks the delivered receipt, trigger type and target first.
    /// Consumption is per physical gesture, including all feed copies/pairs.
    pub fn consume_press(
        &mut self,
        press: GestureEdge<O>,
        current: Option<O>,
        now: Instant,
    ) -> Result<GestureRecord<O>, GestureError> {
        let id = self.inspect_press(press, current, now)?.id;
        Ok(self.spend(id))
    }

    pub fn consume_held_press(
        &mut self,
        press: GestureEdge<O>,
        current: Option<O>,
        now: Instant,
    ) -> Result<GestureRecord<O>, GestureError> {
        let id = self.inspect_held_press(press, current, now)?.id;
        Ok(self.spend(id))
    }

    /// A pointer-menu opening consumes the original press for all ordinary
    /// actors, retaining only a one-shot continuation for its real release.
    /// A queued press may arrive after up: that can open a latched menu, but
    /// the caller must separately require the release's actual popup surface.
    pub fn reserve_menu_press(
        &mut self,
        press: GestureEdge<O>,
        current: Option<O>,
        now: Instant,
    ) -> Result<GestureRecord<O>, GestureError> {
        if press.kind != GestureKind::Button || press.code != FIRST_BUTTON_CODE {
            return Err(GestureError::UnsupportedEdge);
        }
        let id = self.inspect_press(press, current, now)?.id;
        let record = self.records.iter_mut().find(|r| r.id == id).unwrap();
        record.status = GestureStatus::MenuReserved;
        Ok(*record)
    }

    pub fn inspect_menu_release(
        &self,
        release: GestureEdge<O>,
        current: Option<O>,
        now: Instant,
    ) -> Result<&GestureRecord<O>, GestureError> {
        if release.phase != EdgePhase::Release
            || release.kind != GestureKind::Button
            || release.code != FIRST_BUTTON_CODE
        {
            return Err(GestureError::UnsupportedEdge);
        }
        self.inspect_record(release, current, now, true)
    }

    pub fn inspect_menu_pair(
        &self,
        press: GestureEdge<O>,
        release: GestureEdge<O>,
        current: Option<O>,
        now: Instant,
    ) -> Result<&GestureRecord<O>, GestureError> {
        if press.phase != EdgePhase::Press
            || press.id != release.id
            || press.entry_order >= release.entry_order
            || press.kind != release.kind
            || press.code != release.code
            || press.origin != release.origin
        {
            return Err(GestureError::PairMismatch);
        }
        let record = self.inspect_menu_release(release, current, now)?;
        if press.entry_order != record.press_order {
            return Err(GestureError::EdgeMismatch);
        }
        Ok(record)
    }

    pub fn consume_menu_release(
        &mut self,
        press: GestureEdge<O>,
        release: GestureEdge<O>,
        current: Option<O>,
        now: Instant,
    ) -> Result<GestureRecord<O>, GestureError> {
        let id = self.inspect_menu_pair(press, release, current, now)?.id;
        Ok(self.spend(id))
    }

    /// Read-only validation used before reserving an action result/target.
    /// A caller must additionally validate exact same feed/client/seat/surface.
    pub fn inspect_pair(
        &self,
        press: GestureEdge<O>,
        release: GestureEdge<O>,
        current: Option<O>,
        now: Instant,
    ) -> Result<&GestureRecord<O>, GestureError> {
        if press.phase != EdgePhase::Press
            || release.phase != EdgePhase::Release
            || press.id != release.id
            || press.entry_order >= release.entry_order
        {
            return Err(GestureError::PairMismatch);
        }
        self.inspect(press, current, now)?;
        self.inspect(release, current, now)
    }

    /// The caller performs this only after all action/feed/target validation,
    /// in the same core dispatch as reserving the accepted intent. Spent is per
    /// physical gesture, so alternate feed receipt copies cannot consume again.
    pub fn consume_pair(
        &mut self,
        press: GestureEdge<O>,
        release: GestureEdge<O>,
        current: Option<O>,
        now: Instant,
    ) -> Result<GestureRecord<O>, GestureError> {
        let id = self.inspect_pair(press, release, current, now)?.id;
        Ok(self.spend(id))
    }

    fn spend(&mut self, id: u64) -> GestureRecord<O> {
        let record = self
            .records
            .iter_mut()
            .find(|record| record.id == id)
            .expect("validated record cannot disappear within one exclusive call");
        record.status = GestureStatus::Spent;
        *record
    }

    /// Withdraw confirmation before routing the browser's cleanup release.
    pub fn cancel_held(&mut self, kind: GestureKind, code: u32) {
        let Some(held) = self.held.get_mut(&(kind, code)) else {
            return;
        };
        held.cancelled = true;
        if let Some(record) = self.records.iter_mut().find(|record| record.id == held.id) {
            if record.status != GestureStatus::Spent {
                record.status = GestureStatus::Cancelled;
            }
        }
    }

    /// Revoke pending authority, retaining physical held slots until real up.
    /// A synthetic seat release is not evidence that a host key has gone up.
    pub fn cancel_all(&mut self) {
        for held in self.held.values_mut() {
            held.cancelled = true;
        }
        for record in &mut self.records {
            if record.status != GestureStatus::Spent {
                record.status = GestureStatus::Cancelled;
            }
        }
    }

    /// Cancellation remains attached to the bounded held slots after their
    /// records expire or are evicted. Buttons are deliberately not returned.
    pub fn cancelled_keys(&self) -> Vec<CancelledKey<O>> {
        self.held
            .iter()
            .filter_map(|(&(kind, code), held)| {
                (kind == GestureKind::Key && held.cancelled).then_some(CancelledKey {
                    code,
                    id: held.id,
                    origin: held.origin,
                })
            })
            .collect()
    }

    /// Only a caller with separate, ordered proof of real host up may use this.
    /// A late observation cannot remove a replacement slot with the same code.
    /// No edge, order, ID, record status or exhaustion state is changed.
    pub fn release_cancelled_key(&mut self, key: CancelledKey<O>) -> bool {
        let slot = (GestureKind::Key, key.code);
        let matches = self
            .held
            .get(&slot)
            .is_some_and(|held| held.cancelled && held.id == key.id && held.origin == key.origin);
        if matches {
            self.held.remove(&slot);
        }
        matches
    }

    /// Only for a separately proven neutral source boundary (for example the
    /// actual exporter terminal), not begin_retire or native host-focus loss.
    /// Does not reset monotonic counters or recover counter exhaustion.
    pub fn reset_after_physical_cleanup(&mut self) {
        self.cancel_all();
        self.held.clear();
    }

    /// Expiry/eviction never removes a held slot. A repeat remains a repeat even
    /// if its original record no longer exists and cannot be inspected.
    pub fn prune(&mut self, now: Instant) {
        self.records.retain(|record| record.live_at(now));
    }

    pub fn last_order(&self) -> u64 {
        self.last_order
    }

    pub fn record_count(&self) -> usize {
        self.records.len()
    }

    pub fn held_count(&self) -> usize {
        self.held.len()
    }

    pub fn exhausted(&self) -> bool {
        self.exhausted
    }

    fn exhaust(&mut self) {
        self.exhausted = true;
        self.cancel_all();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[derive(Clone, Copy, Debug, PartialEq, Eq)]
    enum Origin {
        Native,
        Lease(u64),
    }

    type Tracker = GestureTracker<Origin>;
    type Edge = GestureEdge<Origin>;

    fn key(
        tracker: &mut Tracker,
        origin: Option<Origin>,
        code: u32,
        down: bool,
        now: Instant,
    ) -> Edge {
        tracker
            .observe(origin, GestureKind::Key, code, down, now)
            .unwrap()
    }

    fn click(tracker: &mut Tracker, origin: Option<Origin>, now: Instant) -> (Edge, Edge) {
        let down = tracker
            .observe(origin, GestureKind::Button, FIRST_BUTTON_CODE, true, now)
            .unwrap();
        let up = tracker
            .observe(origin, GestureKind::Button, FIRST_BUTTON_CODE, false, now)
            .unwrap();
        (down, up)
    }

    #[test]
    fn queued_press_can_be_consumed_after_up_but_hold_cannot() {
        let now = Instant::now();
        let origin = Some(Origin::Native);
        let mut tracker = Tracker::new();
        let (down, up) = click(&mut tracker, origin, now);
        assert_eq!(
            tracker.consume_held_press(down, origin, now),
            Err(GestureError::NotHeld)
        );
        assert_eq!(
            tracker.consume_press(up, origin, now),
            Err(GestureError::UnsupportedEdge)
        );
        assert!(tracker.consume_press(down, origin, now).is_ok());
        assert_eq!(
            tracker.consume_pair(down, up, origin, now),
            Err(GestureError::Spent)
        );
        assert_eq!(
            tracker.consume_press(down, origin, now),
            Err(GestureError::Spent)
        );
    }

    #[test]
    fn consuming_a_hold_keeps_physical_repeat_and_real_up_cleanup() {
        let now = Instant::now();
        let origin = Some(Origin::Lease(1));
        let mut tracker = Tracker::new();
        let down = key(&mut tracker, origin, 108, true, now);
        assert!(tracker.consume_held_press(down, origin, now).is_ok());
        assert_eq!(tracker.held_count(), 1);
        let repeat = key(&mut tracker, origin, 108, true, now);
        assert_eq!(repeat.phase(), EdgePhase::Repeat);
        assert_eq!(
            tracker.consume_press(repeat, origin, now),
            Err(GestureError::UnsupportedEdge)
        );
        let up = key(&mut tracker, origin, 108, false, now);
        assert_eq!(tracker.held_count(), 0);
        assert_eq!(
            tracker.consume_pair(down, up, origin, now),
            Err(GestureError::Spent)
        );
        let fresh = key(&mut tracker, origin, 108, true, now);
        assert_ne!(fresh.id(), down.id());
        assert!(tracker.consume_press(fresh, origin, now).is_ok());
    }

    #[test]
    fn pair_consumption_prevents_press_and_hold_reuse_of_the_same_gesture() {
        let now = Instant::now();
        let origin = Some(Origin::Native);
        let mut tracker = Tracker::new();
        let (down, up) = click(&mut tracker, origin, now);
        assert!(tracker.consume_pair(down, up, origin, now).is_ok());
        assert_eq!(
            tracker.consume_press(down, origin, now),
            Err(GestureError::Spent)
        );
        assert_eq!(
            tracker.consume_held_press(down, origin, now),
            Err(GestureError::Spent)
        );
    }

    #[test]
    fn press_consumption_preserves_origin_cancel_and_expiry_checks() {
        let now = Instant::now();
        let origin = Some(Origin::Lease(1));
        let mut tracker = Tracker::new();
        let down = key(&mut tracker, origin, 139, true, now);
        assert_eq!(
            tracker.consume_press(down, Some(Origin::Lease(2)), now),
            Err(GestureError::OriginMismatch)
        );
        assert_eq!(
            tracker.consume_held_press(down, origin, now + HOST_TTL),
            Err(GestureError::Expired)
        );
        tracker.cancel_all();
        assert_eq!(
            tracker.consume_press(down, origin, now),
            Err(GestureError::Cancelled)
        );
        assert_eq!(
            tracker.consume_held_press(down, origin, now),
            Err(GestureError::Cancelled)
        );
    }

    #[test]
    fn duplicate_down_is_repeat_and_cannot_replace_the_true_press() {
        let now = Instant::now();
        let origin = Some(Origin::Lease(1));
        let mut tracker = Tracker::new();
        let down = key(&mut tracker, origin, 30, true, now);
        let repeat = key(&mut tracker, origin, 30, true, now);
        let up = key(&mut tracker, origin, 30, false, now);
        assert_eq!(repeat.id(), down.id());
        assert_eq!(repeat.phase(), EdgePhase::Repeat);
        assert_eq!(
            tracker.inspect(repeat, origin, now),
            Err(GestureError::UnsupportedEdge)
        );
        assert_eq!(
            tracker.consume_pair(repeat, up, origin, now),
            Err(GestureError::PairMismatch)
        );
        assert!(tracker.consume_pair(down, up, origin, now).is_ok());
        assert_eq!(tracker.held_count(), 0);
    }

    #[test]
    fn orphan_or_unattributed_input_cannot_gain_a_later_origin() {
        let now = Instant::now();
        let mut tracker = Tracker::new();
        let orphan = key(&mut tracker, None, 30, false, now);
        assert_eq!(orphan.phase(), EdgePhase::OrphanRelease);
        assert_eq!(orphan.id(), None);
        let down = key(&mut tracker, None, 30, true, now);
        assert_eq!(
            tracker.inspect(down, None, now),
            Err(GestureError::Unattributed)
        );
        let origin = Some(Origin::Native);
        let repeat = key(&mut tracker, origin, 30, true, now);
        let up = key(&mut tracker, origin, 30, false, now);
        assert_eq!(repeat.id(), down.id());
        assert_eq!(up.origin(), None);
        assert!(tracker.consume_pair(down, up, origin, now).is_err());
        let fresh = key(&mut tracker, origin, 30, true, now);
        assert_ne!(fresh.id(), down.id());
        assert!(tracker.inspect(fresh, origin, now).is_ok());
    }

    #[test]
    fn changing_origin_cancels_all_old_held_gestures_not_only_current_code() {
        let now = Instant::now();
        let old = Some(Origin::Lease(1));
        let new = Some(Origin::Lease(2));
        let mut tracker = Tracker::new();
        let first = key(&mut tracker, old, 30, true, now);
        let second = key(&mut tracker, old, 31, true, now);
        let fresh = key(&mut tracker, new, 32, true, now);
        let late = key(&mut tracker, new, 30, false, now);
        assert_eq!(late.origin(), old);
        assert_eq!(late.id(), first.id());
        assert_eq!(
            tracker.consume_pair(first, late, new, now),
            Err(GestureError::OriginMismatch)
        );
        assert_eq!(
            tracker.inspect(second, old, now),
            Err(GestureError::OriginMismatch)
        );
        assert!(tracker.inspect(fresh, new, now).is_ok());
    }

    #[test]
    fn two_clicks_in_one_lease_are_not_a_single_gesture() {
        let now = Instant::now();
        let origin = Some(Origin::Lease(8));
        let mut tracker = Tracker::new();
        let (first_down, first_up) = click(&mut tracker, origin, now);
        let (second_down, second_up) = click(&mut tracker, origin, now);
        assert_eq!(
            tracker.consume_pair(first_down, second_up, origin, now),
            Err(GestureError::PairMismatch)
        );
        assert!(tracker
            .consume_pair(first_down, first_up, origin, now)
            .is_ok());
        assert!(tracker
            .consume_pair(second_down, second_up, origin, now)
            .is_ok());
    }

    #[test]
    fn expiry_does_not_rearm_a_held_code_and_release_does_not_refresh_ttl() {
        let now = Instant::now();
        let expiry = now + HOST_TTL;
        let origin = Some(Origin::Native);
        let mut tracker = Tracker::new();
        let down = key(&mut tracker, origin, 30, true, now);
        let up = key(
            &mut tracker,
            origin,
            30,
            false,
            expiry - Duration::from_nanos(1),
        );
        assert_eq!(
            tracker.inspect_pair(down, up, origin, expiry),
            Err(GestureError::Expired)
        );
        let held = key(&mut tracker, origin, 31, true, now);
        let repeat = key(&mut tracker, origin, 31, true, expiry);
        assert_eq!(repeat.id(), held.id());
        assert_eq!(repeat.phase(), EdgePhase::Repeat);
        let late_up = key(&mut tracker, origin, 31, false, expiry);
        assert_eq!(
            tracker.consume_pair(held, late_up, origin, expiry),
            Err(GestureError::Unavailable)
        );
        let fresh = key(&mut tracker, origin, 31, true, expiry);
        assert_ne!(fresh.id(), held.id());
        assert!(tracker.inspect(fresh, origin, expiry).is_ok());
    }

    #[test]
    fn ring_pressure_cannot_turn_an_evicted_held_button_into_a_new_press() {
        let now = Instant::now();
        let origin = Some(Origin::Lease(1));
        let mut tracker = Tracker::new();
        let down = tracker
            .observe(origin, GestureKind::Button, FIRST_BUTTON_CODE, true, now)
            .unwrap();
        for code in 0..MAX_GESTURES as u32 {
            key(&mut tracker, origin, code, true, now);
            key(&mut tracker, origin, code, false, now);
        }
        assert_eq!(tracker.record_count(), MAX_GESTURES);
        assert_eq!(tracker.held_count(), 1);
        let repeat = tracker
            .observe(origin, GestureKind::Button, FIRST_BUTTON_CODE, true, now)
            .unwrap();
        let up = tracker
            .observe(origin, GestureKind::Button, FIRST_BUTTON_CODE, false, now)
            .unwrap();
        assert_eq!(repeat.phase(), EdgePhase::Repeat);
        assert_eq!(repeat.id(), down.id());
        assert_eq!(
            tracker.consume_pair(down, up, origin, now),
            Err(GestureError::Unavailable)
        );
        let (fresh_down, fresh_up) = click(&mut tracker, origin, now);
        assert!(tracker
            .consume_pair(fresh_down, fresh_up, origin, now)
            .is_ok());
        assert_eq!(tracker.record_count(), MAX_GESTURES);
    }

    #[test]
    fn one_physical_gesture_cannot_be_consumed_again_through_another_receipt_copy() {
        let now = Instant::now();
        let origin = Some(Origin::Native);
        let mut tracker = Tracker::new();
        let (down, up) = click(&mut tracker, origin, now);
        let alternate_feed_down = down;
        let alternate_feed_up = up;
        assert_eq!(
            tracker
                .consume_pair(down, up, origin, now)
                .unwrap()
                .status(),
            GestureStatus::Spent
        );
        assert_eq!(
            tracker.consume_pair(alternate_feed_down, alternate_feed_up, origin, now),
            Err(GestureError::Spent)
        );
        assert_eq!(tracker.inspect(down, origin, now), Err(GestureError::Spent));
        assert_eq!(tracker.inspect(up, origin, now), Err(GestureError::Spent));
    }

    #[test]
    fn cancellation_preserves_held_until_real_release() {
        let now = Instant::now();
        let origin = Some(Origin::Native);
        let mut tracker = Tracker::new();
        let down = key(&mut tracker, origin, 30, true, now);
        tracker.cancel_all();
        let repeat = key(&mut tracker, origin, 30, true, now);
        let up = key(&mut tracker, origin, 30, false, now);
        assert_eq!(repeat.id(), down.id());
        assert_eq!(repeat.phase(), EdgePhase::Repeat);
        assert_eq!(
            tracker.consume_pair(down, up, origin, now),
            Err(GestureError::Cancelled)
        );
        let fresh = key(&mut tracker, origin, 30, true, now);
        assert_ne!(fresh.id(), down.id());
        assert!(tracker.inspect(fresh, origin, now).is_ok());
    }

    #[test]
    fn cleanup_release_withdraws_only_the_matching_held_key() {
        let now = Instant::now();
        let origin = Some(Origin::Native);
        let mut tracker = Tracker::new();
        let enter = key(&mut tracker, origin, 28, true, now);
        let space = key(&mut tracker, origin, 57, true, now);
        tracker.cancel_held(GestureKind::Key, 28);
        let enter_up = key(&mut tracker, origin, 28, false, now);
        let space_up = key(&mut tracker, origin, 57, false, now);
        assert_eq!(
            tracker.consume_pair(enter, enter_up, origin, now),
            Err(GestureError::Cancelled)
        );
        assert!(tracker.consume_pair(space, space_up, origin, now).is_ok());
        let fresh = key(&mut tracker, origin, 28, true, now);
        let fresh_up = key(&mut tracker, origin, 28, false, now);
        assert!(tracker.consume_pair(fresh, fresh_up, origin, now).is_ok());
    }

    #[test]
    fn host_release_does_not_invalidate_an_earlier_press_still_in_the_ime_queue() {
        let now = Instant::now();
        let origin = Some(Origin::Native);
        let mut tracker = Tracker::new();
        let down = key(&mut tracker, origin, 30, true, now);
        let up = key(&mut tracker, origin, 30, false, now);
        assert_eq!(
            tracker.inspect(down, origin, now).unwrap().status(),
            GestureStatus::Released
        );
        assert!(tracker.inspect(up, origin, now).is_ok());
        assert!(tracker.consume_pair(down, up, origin, now).is_ok());
    }

    #[test]
    fn clean_boundary_cancels_old_stamps_without_reusing_their_identity() {
        let now = Instant::now();
        let origin = Some(Origin::Lease(1));
        let mut tracker = Tracker::new();
        let old = key(&mut tracker, origin, 30, true, now);
        tracker.reset_after_physical_cleanup();
        assert_eq!(tracker.held_count(), 0);
        assert_eq!(
            tracker.inspect(old, origin, now),
            Err(GestureError::Cancelled)
        );
        let fresh = key(&mut tracker, origin, 30, true, now);
        assert!(fresh.id() > old.id());
        assert!(fresh.entry_order() > old.entry_order());
        assert!(tracker.inspect(fresh, origin, now).is_ok());
    }

    #[test]
    fn gesture_counter_exhaustion_is_permanent_across_origin_and_cleanup() {
        let now = Instant::now();
        let mut tracker = Tracker::new();
        let origin = Some(Origin::Lease(1));
        let down = key(&mut tracker, origin, 30, true, now);
        let up = key(&mut tracker, origin, 30, false, now);
        tracker.last_id = u64::MAX;
        assert!(tracker
            .observe(origin, GestureKind::Key, 31, true, now)
            .is_none());
        assert!(tracker.exhausted());
        assert_eq!(
            tracker.consume_pair(down, up, origin, now),
            Err(GestureError::Exhausted)
        );
        tracker.reset_after_physical_cleanup();
        assert!(tracker
            .observe(Some(Origin::Lease(2)), GestureKind::Key, 31, true, now)
            .is_none());
        assert_eq!(tracker.last_id, u64::MAX);
    }

    #[test]
    fn entry_counter_exhaustion_never_wraps_even_on_release() {
        let now = Instant::now();
        let origin = Some(Origin::Native);
        let mut tracker = Tracker::new();
        let down = key(&mut tracker, origin, 30, true, now);
        tracker.last_order = u64::MAX;
        assert!(tracker
            .observe(origin, GestureKind::Key, 30, false, now)
            .is_none());
        assert!(tracker.exhausted());
        assert_eq!(tracker.held_count(), 0);
        assert_eq!(
            tracker.inspect(down, origin, now),
            Err(GestureError::Exhausted)
        );
        tracker.reset_after_physical_cleanup();
        assert!(tracker
            .observe(origin, GestureKind::Key, 30, true, now)
            .is_none());
        assert_eq!(tracker.last_order, u64::MAX);
    }

    #[test]
    fn proven_cancelled_key_up_preserves_old_revocation_and_cannot_clear_a_replacement() {
        let now = Instant::now();
        let origin = Some(Origin::Native);
        let mut tracker = Tracker::new();
        let old = key(&mut tracker, origin, 125, true, now);
        tracker.observe(origin, GestureKind::Button, FIRST_BUTTON_CODE, true, now);
        assert!(tracker.cancelled_keys().is_empty());
        tracker.cancel_all();
        let guards = tracker.cancelled_keys();
        assert_eq!(guards.len(), 1);
        assert_eq!(guards[0].code(), 125);
        let order = tracker.last_order();
        let id = tracker.last_id;
        assert!(tracker.release_cancelled_key(guards[0]));
        assert_eq!(tracker.held_count(), 1); // The button was not touched.
        assert_eq!((tracker.last_order(), tracker.last_id), (order, id));
        assert_eq!(
            tracker.inspect(old, origin, now),
            Err(GestureError::Cancelled)
        );
        let fresh = key(&mut tracker, origin, 125, true, now);
        assert!(fresh.id() > old.id());
        assert!(!tracker.release_cancelled_key(guards[0]));
        tracker.cancel_all();
        assert!(!tracker.release_cancelled_key(guards[0]));
        assert_eq!(tracker.held_count(), 2);
        let current = tracker.cancelled_keys()[0];
        assert!(tracker.release_cancelled_key(current));
        assert_eq!(tracker.held_count(), 1);
    }

    #[test]
    fn cancelled_key_identity_survives_record_expiry_eviction_and_origin_change() {
        let now = Instant::now();
        let origin = Some(Origin::Native);
        let mut tracker = Tracker::new();
        key(&mut tracker, origin, 125, true, now);
        for _ in 0..MAX_GESTURES {
            key(&mut tracker, origin, 30, true, now);
            key(&mut tracker, origin, 30, false, now);
        }
        tracker.prune(now + HOST_TTL);
        assert_eq!(tracker.record_count(), 0);
        tracker.cancel_all();
        let guard = tracker.cancelled_keys()[0];
        assert!(tracker.release_cancelled_key(guard));
        let new_origin = Some(Origin::Lease(3));
        key(&mut tracker, new_origin, 125, true, now + HOST_TTL);
        tracker.cancel_all();
        assert!(!tracker.release_cancelled_key(guard));
        assert_eq!(tracker.held_count(), 1);
    }

    #[test]
    fn cancelled_host_cleanup_never_recovers_counter_exhaustion() {
        let now = Instant::now();
        let origin = Some(Origin::Native);
        let mut tracker = Tracker::new();
        key(&mut tracker, origin, 125, true, now);
        tracker.last_order = u64::MAX;
        assert!(tracker
            .observe(origin, GestureKind::Key, 30, true, now)
            .is_none());
        assert!(tracker.exhausted());
        let guard = tracker.cancelled_keys()[0];
        assert!(tracker.release_cancelled_key(guard));
        assert_eq!(tracker.last_order(), u64::MAX);
        assert!(tracker.exhausted());
        assert!(tracker
            .observe(origin, GestureKind::Key, 125, true, now)
            .is_none());
    }

    #[test]
    fn unsupported_codes_do_not_create_unbounded_held_slots() {
        let now = Instant::now();
        let origin = Some(Origin::Native);
        let mut tracker = Tracker::new();
        for code in [MAX_KEY_CODE + 1, u32::MAX, u32::MAX - 1] {
            assert!(tracker
                .observe(origin, GestureKind::Key, code, true, now)
                .is_none());
        }
        for code in [0, FIRST_BUTTON_CODE - 1, LAST_BUTTON_CODE + 1, u32::MAX] {
            assert!(tracker
                .observe(origin, GestureKind::Button, code, true, now)
                .is_none());
        }
        assert_eq!(tracker.held_count(), 0);
        assert_eq!(tracker.record_count(), 0);
        let down = key(&mut tracker, origin, MAX_KEY_CODE, true, now);
        assert!(tracker.inspect(down, origin, now).is_ok());
    }
}

#[cfg(test)]
mod pointer_menu_tests {
    use super::*;
    fn edge(t: &mut GestureTracker<u64>, down: bool, now: Instant) -> GestureEdge<u64> {
        t.observe(Some(1), GestureKind::Button, FIRST_BUTTON_CODE, down, now)
            .unwrap()
    }
    #[test]
    fn reserved_menu_release_is_one_shot_and_never_an_ordinary_pair() {
        let mut t = GestureTracker::default();
        let now = Instant::now();
        let p = edge(&mut t, true, now);
        t.reserve_menu_press(p, Some(1), now).unwrap();
        assert_eq!(t.inspect(p, Some(1), now).unwrap_err(), GestureError::Spent);
        let r = edge(&mut t, false, now);
        assert_eq!(
            t.inspect_pair(p, r, Some(1), now).unwrap_err(),
            GestureError::Spent
        );
        t.consume_menu_release(p, r, Some(1), now).unwrap();
        assert_eq!(
            t.consume_menu_release(p, r, Some(1), now).unwrap_err(),
            GestureError::Spent
        );
    }
    #[test]
    fn delayed_menu_press_keeps_only_its_original_release() {
        let mut t = GestureTracker::default();
        let now = Instant::now();
        let p = edge(&mut t, true, now);
        let r = edge(&mut t, false, now);
        t.reserve_menu_press(p, Some(1), now).unwrap();
        let other_p = edge(&mut t, true, now);
        let other_r = edge(&mut t, false, now);
        assert_eq!(
            t.inspect_menu_pair(p, other_r, Some(1), now).unwrap_err(),
            GestureError::PairMismatch
        );
        assert_eq!(
            t.inspect_menu_pair(other_p, other_r, Some(1), now)
                .unwrap_err(),
            GestureError::Spent
        );
        t.consume_menu_release(p, r, Some(1), now).unwrap();
    }

    #[test]
    fn pointer_cleanup_cancels_a_reserved_menu_release_and_preserves_the_held_key() {
        let mut tracker = GestureTracker::default();
        let now = Instant::now();
        let origin = Some(1);
        let press = edge(&mut tracker, true, now);
        tracker.reserve_menu_press(press, origin, now).unwrap();
        let key_down = tracker
            .observe(origin, GestureKind::Key, 28, true, now)
            .unwrap();
        tracker.cancel_held(GestureKind::Button, FIRST_BUTTON_CODE);
        let release = edge(&mut tracker, false, now);
        assert_eq!(
            tracker.consume_menu_release(press, release, origin, now),
            Err(GestureError::Cancelled)
        );
        let key_up = tracker
            .observe(origin, GestureKind::Key, 28, false, now)
            .unwrap();
        assert!(tracker.consume_pair(key_down, key_up, origin, now).is_ok());
        let fresh_press = edge(&mut tracker, true, now);
        tracker
            .reserve_menu_press(fresh_press, origin, now)
            .unwrap();
        let fresh_release = edge(&mut tracker, false, now);
        assert!(tracker
            .consume_menu_release(fresh_press, fresh_release, origin, now)
            .is_ok());
    }
    #[test]
    fn old_held_openings_do_not_gain_menu_release_authority() {
        let mut t = GestureTracker::default();
        let now = Instant::now();
        let p = edge(&mut t, true, now);
        t.consume_held_press(p, Some(1), now).unwrap();
        let r = edge(&mut t, false, now);
        assert_eq!(
            t.inspect_menu_release(r, Some(1), now).unwrap_err(),
            GestureError::Spent
        );
    }
    #[test]
    fn reservation_rejects_source_change_cancel_and_expiry() {
        let mut t = GestureTracker::default();
        let now = Instant::now();
        let p = edge(&mut t, true, now);
        t.reserve_menu_press(p, Some(1), now).unwrap();
        let r = edge(&mut t, false, now);
        assert_eq!(
            t.inspect_menu_release(r, Some(2), now).unwrap_err(),
            GestureError::OriginMismatch
        );
        assert_eq!(
            t.inspect_menu_release(r, Some(1), now + HOST_TTL)
                .unwrap_err(),
            GestureError::Expired
        );
        t.cancel_all();
        assert_eq!(
            t.inspect_menu_release(r, Some(1), now).unwrap_err(),
            GestureError::Cancelled
        );
    }
}
