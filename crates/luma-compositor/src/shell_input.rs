//! Private, immutable key/button receipts at the actual Wayland delivery point.
//!
//! Receipts retain the original host gesture. A complete pair can authorize
//! one action across all feed copies; synthetic and IME virtual input cannot.
use std::{
    collections::VecDeque,
    time::{Duration, Instant},
};

use crate::shell_gestures::{
    EdgePhase, GestureEdge, GestureError, GestureKind, GestureTracker, HOST_TTL,
};
use crate::shell_panel::ShellPanel;
use crate::{remote_input::InputSource, shell_identity::ShellRegistration, Luma};
use serde_json::{json, Value};
use smithay::{
    backend::input::{ButtonState, KeyState},
    input::{
        keyboard::{keysyms, KeyboardHandle, Keysym, ModifiersState},
        pointer::{ButtonEvent, PointerHandle},
        Seat,
    },
    reexports::wayland_server::{
        backend::{ClientId, ObjectId},
        protocol::{wl_keyboard::WlKeyboard, wl_pointer::WlPointer, wl_surface::WlSurface},
        Client, DataInit, Dispatch, DisplayHandle, GlobalDispatch, New, Resource, Weak,
    },
    utils::Serial,
};

mod protocol {
    #![allow(dead_code, non_camel_case_types, unused_unsafe, unused_variables)]
    #![allow(
        non_upper_case_globals,
        non_snake_case,
        unused_imports,
        missing_docs,
        clippy::all
    )]
    use smithay::reexports::wayland_protocols::xdg::shell::server::xdg_popup;
    use smithay::reexports::wayland_server::{self, protocol::*};
    pub mod __interfaces {
        use smithay::reexports::wayland_protocols::xdg::shell::server::__interfaces::*;
        use smithay::reexports::wayland_server::protocol::__interfaces::*;
        wayland_scanner::generate_interfaces!("../../protocols/luma-shell-input-v1.xml");
    }
    use self::__interfaces::*;
    wayland_scanner::generate_server_code!("../../protocols/luma-shell-input-v1.xml");
}
pub(crate) use protocol::luma_shell_pointer_v1::SelectionModifiers;
use protocol::{
    luma_shell_input_manager_v1::{self, LumaShellInputManagerV1},
    luma_shell_keyboard_v1::{self, LumaShellKeyboardV1},
    luma_shell_pointer_v1::{self, LumaShellPointerV1},
};

mod dock_entry;
mod popup;

const MAX_FEEDS: usize = 64;
const MAX_CLIENT_FEEDS: usize = 4;
const MAX_RECEIPTS: usize = 256;
const RECEIPT_TTL: Duration = Duration::from_secs(30);
pub(crate) const F10_EVDEV: u32 = 68;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct InputOrigin {
    pub(crate) source: InputSource,
    pub(crate) shell: ShellRegistration,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum InputKind {
    Key,
    Button,
}

// A Files shortcut cannot authorize a window command or a Shell launch.
#[derive(Clone, Copy, PartialEq, Eq)]
enum ActionTrigger {
    Standard,
    Window,
    FilesContent,
}

fn is_return_key(code: u32) -> bool {
    matches!(code, 28 | 96) // Return or keypad Enter.
}

impl ActionTrigger {
    fn accepts(self, kind: InputKind, code: u32, files_open: bool) -> bool {
        match kind {
            InputKind::Button => code == 0x110,
            InputKind::Key => {
                code == 57
                    || (self != Self::Standard && is_return_key(code))
                    || (self == Self::FilesContent && files_open)
            }
        }
    }
}

pub(crate) fn files_open_shortcut(mods: &ModifiersState, symbol: Option<Keysym>) -> bool {
    mods.ctrl != mods.logo
        && !mods.alt
        && !mods.shift
        && !mods.iso_level3_shift
        && !mods.iso_level5_shift
        && matches!(
            symbol.map(|s| s.raw()),
            Some(keysyms::KEY_o | keysyms::KEY_Down)
        )
}

/// Present only around the synchronous seat input call; actual target handlers
/// must match the entire event before issuing a receipt. Nested calls restore
/// the outer context; queues store InputOrigin, not this transient frame.
#[derive(Clone, Copy, Debug)]
pub struct InputDelivery {
    pub origin: Option<InputOrigin>,
    pub gesture: Option<GestureEdge<InputOrigin>>,
    pub event: InputEvent,
    pub shift_f10: bool,
    pub(crate) files_open: bool,
    pub(crate) selection_modifiers: SelectionModifiers,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct InputEvent {
    pub kind: InputKind,
    pub serial: u32,
    pub code: u32,
    pub state: u32,
    pub time: u32,
}

impl From<&ButtonEvent> for InputEvent {
    fn from(event: &ButtonEvent) -> Self {
        Self {
            kind: InputKind::Button,
            serial: event.serial.into(),
            code: event.button,
            state: u32::from(event.state == ButtonState::Pressed),
            time: event.time,
        }
    }
}

#[derive(Clone)]
enum Feed {
    Keyboard(Weak<LumaShellKeyboardV1>, WlKeyboard),
    Pointer(Weak<LumaShellPointerV1>, WlPointer),
}
impl Feed {
    fn id(&self) -> ObjectId {
        match self {
            Self::Keyboard(feed, _) => feed.id(),
            Self::Pointer(feed, _) => feed.id(),
        }
    }
    fn device_id(&self) -> ObjectId {
        match self {
            Self::Keyboard(_, device) => device.id(),
            Self::Pointer(_, device) => device.id(),
        }
    }
    fn alive(&self) -> bool {
        match self {
            Self::Keyboard(feed, device) => device.is_alive() && feed.upgrade().is_ok(),
            Self::Pointer(feed, device) => device.is_alive() && feed.upgrade().is_ok(),
        }
    }
    fn belongs_to(&self, seat: &Seat<Luma>) -> bool {
        // A resource can hold the right handle but never join the delivery
        // list (for example when sending its initial keymap fails). Inspect
        // the exact list the delegate uses. Its mutex is separate from the
        // keyboard/pointer internal mutex held by this callback; the iterator
        // drops its guard here, before we delegate the standard input event.
        match self {
            Self::Keyboard(_, device) => Self::keyboard_belongs_to(device, seat),
            Self::Pointer(_, device) => Self::pointer_belongs_to(device, seat),
        }
    }
    fn keyboard_belongs_to(device: &WlKeyboard, seat: &Seat<Luma>) -> bool {
        let (Some(handle), Some(client)) = (
            KeyboardHandle::<Luma>::from_resource(device),
            device.client(),
        ) else {
            return false;
        };
        Some(&handle) == seat.get_keyboard().as_ref()
            && handle
                .client_keyboards(&client)
                .any(|known| known == *device)
    }
    fn pointer_belongs_to(device: &WlPointer, seat: &Seat<Luma>) -> bool {
        let (Some(handle), Some(client)) = (
            PointerHandle::<Luma>::from_resource(device),
            device.client(),
        ) else {
            return false;
        };
        Some(&handle) == seat.get_pointer().as_ref()
            && handle
                .client_pointers(&client)
                .any(|known| known == *device)
    }
    fn kind(&self) -> InputKind {
        match self {
            Self::Keyboard(..) => InputKind::Key,
            Self::Pointer(..) => InputKind::Button,
        }
    }
    fn send(
        &self,
        surface: &WlSurface,
        event: InputEvent,
        receipt: u64,
        selection_modifiers: Option<SelectionModifiers>,
    ) {
        let hi = (receipt >> 32) as u32;
        let lo = receipt as u32;
        match self {
            Self::Keyboard(feed, _) => {
                if let Ok(feed) = feed.upgrade() {
                    feed.input(surface, event.serial, event.code, event.state, hi, lo);
                }
            }
            Self::Pointer(feed, _) => {
                if let Ok(feed) = feed.upgrade() {
                    if let Some(modifiers) = selection_modifiers.filter(|_| feed.version() >= 6) {
                        feed.desktop_input(
                            surface,
                            event.serial,
                            event.code,
                            event.state,
                            hi,
                            lo,
                            modifiers,
                        );
                    } else {
                        feed.input(surface, event.serial, event.code, event.state, hi, lo);
                    }
                }
            }
        }
    }
}

#[derive(Clone)]
struct Receipt {
    id: u64,
    feed: ObjectId,
    surface: WlSurface,
    origin: InputOrigin,
    event: InputEvent,
    gesture: GestureEdge<InputOrigin>,
    shift_f10: bool,
    files_open: bool,
}

struct ContentPlanBinding {
    press: GestureEdge<InputOrigin>,
    worker: u64,
    plan: String,
}

/// Constructed only after checking the actual feed, surface and host pair.
pub(crate) struct GesturePermit {
    pub surface: WlSurface,
    press: GestureEdge<InputOrigin>,
    release: GestureEdge<InputOrigin>,
    pub order: u64,
    pub press_order: u64,
    pub started: Instant,
    menu_release: bool,
}

impl GesturePermit {
    pub(crate) fn is_return_key(&self) -> bool {
        self.press.kind() == GestureKind::Key && is_return_key(self.press.code())
    }
}

#[derive(Default)]
pub struct ShellInput {
    dock_entries: dock_entry::DockEntries,
    popup_authority: popup::PopupAuthority,
    gestures: GestureTracker<InputOrigin>,
    feeds: Vec<Feed>,
    receipts: VecDeque<Receipt>,
    content_plans: Vec<ContentPlanBinding>,
    last_id: u64,
    revoked: u64,
    evicted: u64,
    exhausted: bool,
}

impl ShellInput {
    pub(crate) fn gesture_started(
        &self,
        edge: GestureEdge<InputOrigin>,
        origin: Option<InputOrigin>,
    ) -> Option<Instant> {
        self.gestures
            .inspect(edge, origin, Instant::now())
            .ok()
            .map(|r| r.started())
    }

    /// A system shortcut must use the original fresh host edge, including after
    /// SystemKeys was reset while GestureTracker retained physical held slots.
    pub(crate) fn fresh_key_press(
        &self,
        event: crate::ime_gate::KeyEvent,
        current: Option<InputOrigin>,
    ) -> bool {
        event.state == KeyState::Pressed
            && event.origin == current
            && event.gesture.is_some_and(|edge| {
                edge.phase() == EdgePhase::Press
                    && edge.kind() == GestureKind::Key
                    && edge.code() == event.code.raw().saturating_sub(8)
                    && self.gestures.inspect(edge, current, Instant::now()).is_ok()
            })
    }

    // A deferred menu exit must not overtake a later key or pointer press.
    pub(crate) fn latest_press(&self, event: crate::ime_gate::KeyEvent) -> bool {
        event.gesture.is_some_and(|edge| {
            edge.phase() == EdgePhase::Press
                && self
                    .gestures
                    .inspect(edge, event.origin, Instant::now())
                    .is_ok_and(|record| {
                        edge.entry_order().checked_add(u64::from(record.released()))
                            == Some(self.last_order())
                    })
        })
    }

    pub fn revoke(&mut self) {
        self.dock_entries.revoke_all();
        self.popup_authority.revoke();
        self.gestures.cancel_all();
        self.revoked = self.revoked.saturating_add(self.receipts.len() as u64);
        self.receipts.clear();
        self.content_plans.clear();
    }

    pub(crate) fn revoke_surface(&mut self, surface: &WlSurface) {
        self.popup_authority.revoke_root(surface);
        let before = self.receipts.len();
        self.receipts.retain(|receipt| &receipt.surface != surface);
        self.revoked = self
            .revoked
            .saturating_add((before - self.receipts.len()) as u64);
    }

    fn prune(&mut self, current: Option<InputOrigin>, seat: &Seat<Luma>) {
        let now = Instant::now();
        self.gestures.prune(now);
        self.prune_content_plans(current, now);
        self.feeds
            .retain(|feed| feed.alive() && feed.belongs_to(seat));
        self.dock_entries.prune(&self.feeds, current);
        let before = self.receipts.len();
        self.receipts.retain(|receipt| {
            Some(receipt.origin) == current
                && receipt.surface.is_alive()
                && matches!(
                    self.gestures.inspect(receipt.gesture, current, now),
                    Ok(_) | Err(GestureError::Spent)
                )
                && self.feeds.iter().any(|feed| feed.id() == receipt.feed)
        });
        self.revoked = self
            .revoked
            .saturating_add((before - self.receipts.len()) as u64);
    }

    fn remove_feed(&mut self, id: &ObjectId) {
        self.dock_entries.remove_feed(id);
        self.feeds.retain(|feed| feed.id() != *id);
        let before = self.receipts.len();
        self.receipts.retain(|receipt| receipt.feed != *id);
        self.revoked = self
            .revoked
            .saturating_add((before - self.receipts.len()) as u64);
    }

    fn can_bind(&self, device: &ObjectId) -> Result<(), luma_shell_input_manager_v1::Error> {
        use luma_shell_input_manager_v1::Error;
        if self.feeds.iter().any(|feed| feed.device_id() == *device) {
            return Err(Error::DuplicateFeed);
        }
        if self.feeds.len() >= MAX_FEEDS
            || self
                .feeds
                .iter()
                .filter(|feed| feed.device_id().same_client_as(device))
                .count()
                >= MAX_CLIENT_FEEDS
        {
            return Err(Error::Limit);
        }
        Ok(())
    }

    fn issue(
        &mut self,
        surface: &WlSurface,
        delivery: InputDelivery,
        current: Option<InputOrigin>,
        seat: &Seat<Luma>,
        selection_modifiers: Option<SelectionModifiers>,
    ) {
        self.prune(current, seat);
        let Some(origin) = delivery.origin.filter(|origin| Some(*origin) == current) else {
            return;
        };
        let Some(gesture) = delivery.gesture.filter(|edge| {
            self.gestures
                .inspect(*edge, current, Instant::now())
                .or_else(|_| {
                    self.gestures
                        .inspect_menu_release(*edge, current, Instant::now())
                })
                .is_ok()
                && edge.origin() == Some(origin)
                && edge.code() == delivery.event.code
                && (edge.kind() == GestureKind::Key) == (delivery.event.kind == InputKind::Key)
                && u32::from(edge.phase() == EdgePhase::Press) == delivery.event.state
        }) else {
            return;
        };
        let event = delivery.event;
        for feed in self.feeds.iter().filter(|feed| {
            feed.kind() == event.kind && feed.device_id().same_client_as(&surface.id())
        }) {
            let Some(id) = self.last_id.checked_add(1) else {
                self.exhausted = true;
                break;
            };
            self.last_id = id;
            if self.receipts.len() == MAX_RECEIPTS {
                self.receipts.pop_front();
                self.evicted = self.evicted.saturating_add(1);
            }
            self.receipts.push_back(Receipt {
                id,
                feed: feed.id(),
                surface: surface.clone(),
                origin,
                event,
                gesture,
                shift_f10: delivery.shift_f10,
                files_open: delivery.files_open,
            });
            feed.send(surface, event, id, selection_modifiers);
        }
    }

    pub(crate) fn observe(
        &mut self,
        origin: Option<InputOrigin>,
        kind: GestureKind,
        code: u32,
        pressed: bool,
    ) -> Option<GestureEdge<InputOrigin>> {
        self.gestures
            .observe(origin, kind, code, pressed, Instant::now())
    }

    pub(crate) fn physical_cleanup_complete(&mut self) {
        self.revoke();
        self.gestures.reset_after_physical_cleanup();
    }

    pub(crate) fn cancel_held(&mut self, kind: GestureKind, code: u32) {
        self.gestures.cancel_held(kind, code);
    }

    pub(crate) fn cancelled_host_keys(
        &self,
    ) -> Vec<crate::shell_gestures::CancelledKey<InputOrigin>> {
        self.gestures.cancelled_keys()
    }

    pub(crate) fn release_cancelled_host_key(
        &mut self,
        key: crate::shell_gestures::CancelledKey<InputOrigin>,
    ) -> bool {
        self.gestures.release_cancelled_key(key)
    }

    pub(crate) fn valid_drag_release(
        &self,
        edge: GestureEdge<InputOrigin>,
        origin: InputOrigin,
    ) -> bool {
        edge.kind() == GestureKind::Button
            && edge.code() == 0x110
            && edge.phase() == EdgePhase::Release
            && self
                .gestures
                .inspect(edge, Some(origin), Instant::now())
                .is_ok()
    }

    pub(crate) fn last_order(&self) -> u64 {
        self.gestures.last_order()
    }

    pub(crate) fn inspect_pair(
        &mut self,
        press: u64,
        release: u64,
        current: InputOrigin,
        seat: &Seat<Luma>,
    ) -> Result<GesturePermit, &'static str> {
        self.inspect_action_pair(press, release, current, seat, ActionTrigger::Standard)
    }

    pub(crate) fn inspect_window_pair(
        &mut self,
        press: u64,
        release: u64,
        current: InputOrigin,
        seat: &Seat<Luma>,
    ) -> Result<GesturePermit, &'static str> {
        self.inspect_action_pair(press, release, current, seat, ActionTrigger::Window)
    }

    pub(crate) fn inspect_content_pair(
        &mut self,
        press: u64,
        release: u64,
        current: InputOrigin,
        seat: &Seat<Luma>,
    ) -> Result<GesturePermit, &'static str> {
        self.inspect_action_pair(press, release, current, seat, ActionTrigger::FilesContent)
    }

    fn inspect_action_pair(
        &mut self,
        press: u64,
        release: u64,
        current: InputOrigin,
        seat: &Seat<Luma>,
        trigger: ActionTrigger,
    ) -> Result<GesturePermit, &'static str> {
        self.prune(Some(current), seat);
        let press = self
            .receipts
            .iter()
            .find(|r| r.id == press)
            .ok_or("receipt_unavailable")?;
        let release = self
            .receipts
            .iter()
            .find(|r| r.id == release)
            .ok_or("receipt_unavailable")?;
        if press.feed != release.feed
            || press.surface != release.surface
            || press.origin != release.origin
            || press.event.kind != release.event.kind
            || press.event.code != release.event.code
            || press.event.state != 1
            || release.event.state != 0
        {
            return Err("gesture_mismatch");
        }
        if !trigger.accepts(press.event.kind, press.event.code, press.files_open) {
            return Err("unsupported_trigger");
        }
        let record = self
            .gestures
            .inspect_pair(
                press.gesture,
                release.gesture,
                Some(current),
                Instant::now(),
            )
            .map_err(gesture_reason)?;
        Ok(GesturePermit {
            surface: press.surface.clone(),
            press: press.gesture,
            release: release.gesture,
            order: release.gesture.entry_order(),
            press_order: press.gesture.entry_order(),
            started: record.started(),
            menu_release: false,
        })
    }

    fn prune_content_plans(&mut self, current: Option<InputOrigin>, now: Instant) {
        self.content_plans
            .retain(|binding| self.gestures.inspect(binding.press, current, now).is_ok());
    }

    pub(crate) fn check_content_plan_binding(
        &self,
        permit: &GesturePermit,
        worker: u64,
        plan: &str,
        required: bool,
    ) -> Result<(), &'static str> {
        self.check_content_edge_binding(permit.press, worker, plan, required)
    }

    fn check_content_edge_binding(
        &self,
        press: GestureEdge<InputOrigin>,
        worker: u64,
        plan: &str,
        required: bool,
    ) -> Result<(), &'static str> {
        match self
            .content_plans
            .iter()
            .find(|binding| binding.press == press)
        {
            Some(binding) if binding.worker == worker && binding.plan == plan => Ok(()),
            Some(_) => Err("content_gesture_plan_mismatch"),
            None if required => Err("content_gesture_plan_unavailable"),
            None if self.content_plans.len() >= MAX_RECEIPTS => Err("content_gesture_capacity"),
            None => Ok(()),
        }
    }

    /// Called immediately after successful preparation, with no intervening
    /// event dispatch. Keep the binding after plan cancellation/GC: all feed
    /// copies of the original host gesture must retain the same plan owner.
    pub(crate) fn bind_content_plan(&mut self, permit: GesturePermit, worker: u64, plan: String) {
        if !self
            .content_plans
            .iter()
            .any(|binding| binding.press == permit.press)
        {
            self.content_plans.push(ContentPlanBinding {
                press: permit.press,
                worker,
                plan,
            });
        }
    }

    pub(crate) fn consume(
        &mut self,
        permit: GesturePermit,
        current: InputOrigin,
    ) -> Result<(), &'static str> {
        if permit.menu_release {
            self.gestures.consume_menu_release(
                permit.press,
                permit.release,
                Some(current),
                Instant::now(),
            )
        } else {
            self.gestures
                .consume_pair(permit.press, permit.release, Some(current), Instant::now())
        }
        .map_err(gesture_reason)?;
        Ok(())
    }

    pub fn snapshot(&mut self, current: Option<InputOrigin>, seat: &Seat<Luma>) -> Value {
        self.prune(current, seat);
        json!({
            "action_enforcement": false,
            "content_plan_bindings": self.content_plans.len(),
            "popup_authority": self.popup_authority.snapshot(),
            "dock_entry": self.dock_entries.snapshot(),
            "enforced_commands": ["shell_action"],
            "retired_commands": crate::control::RETIRED_MUTATIONS,
            "gesture_records": self.gestures.record_count(), "held_gestures": self.gestures.held_count(),
            "gesture_exhausted": self.gestures.exhausted(), "host_ttl_ms": HOST_TTL.as_millis(),
            "feeds": self.feeds.len(), "pending_receipts": self.receipts.len(),
            "receipt_limit": MAX_RECEIPTS, "ttl_ms": RECEIPT_TTL.as_millis(),
            "issued": self.last_id, "revoked": self.revoked, "evicted": self.evicted, "exhausted": self.exhausted,
            "last": self.receipts.back().map(|receipt| json!({
                "receipt": receipt.id.to_string(), "surface": receipt.surface.id().protocol_id(),
                "gesture": receipt.gesture.id().map(|id| id.to_string()),
                "entry_order": receipt.gesture.entry_order().to_string(),
                "feed": receipt.feed.protocol_id(), "source": receipt.origin.source,
                "shell_generation": receipt.origin.shell.generation.to_string(),
                "kind": if receipt.event.kind == InputKind::Key { "key" } else { "button" },
                "serial": receipt.event.serial, "code": receipt.event.code,
                "state": receipt.event.state, "time": receipt.event.time,
            })),
        })
    }
}

fn gesture_reason(error: GestureError) -> &'static str {
    match error {
        GestureError::Spent => "gesture_consumed",
        GestureError::PairMismatch | GestureError::EdgeMismatch => "gesture_mismatch",
        GestureError::OriginMismatch | GestureError::Cancelled => "stale_input_origin",
        GestureError::UnsupportedEdge => "unsupported_trigger",
        _ => "receipt_unavailable",
    }
}

pub fn init(display: &DisplayHandle) {
    display.create_global::<Luma, LumaShellInputManagerV1, _>(6, ());
}

impl Luma {
    pub(crate) fn desktop_selection_modifiers(&mut self) -> SelectionModifiers {
        let mut modifiers = SelectionModifiers::empty();
        let state = self.pointer_modifier_state();
        modifiers.set(SelectionModifiers::Shift, state.shift);
        modifiers.set(SelectionModifiers::Control, state.ctrl);
        modifiers
    }

    pub fn capture_shell_input_origin(&self) -> Option<InputOrigin> {
        Some(InputOrigin {
            source: self.remote_input.input_source()?,
            shell: self.shell_identity.current()?,
        })
    }

    pub fn with_shell_input_delivery(
        &mut self,
        event: InputDelivery,
        deliver: impl FnOnce(&mut Self),
    ) {
        let previous = self.shell_input_delivery.replace(event);
        deliver(self);
        self.shell_input_delivery = previous;
    }

    fn issue_shell_delivery(
        &mut self,
        seat: &Seat<Self>,
        surface: &WlSurface,
        expected: InputEvent,
    ) {
        if seat != &self.seat || !surface.is_alive() {
            return;
        }
        let Some(event) = self
            .shell_input_delivery
            .filter(|delivery| delivery.event == expected)
        else {
            return;
        };
        let current = self.capture_shell_input_origin();
        let Some(origin) = current.filter(|current| event.origin == Some(*current)) else {
            return;
        };
        let Some(client) = surface.client() else {
            return;
        };
        if let Some((edge, started)) = event
            .gesture
            .filter(|_| expected.kind != InputKind::Key || expected.code != 1)
            .and_then(|edge| {
                self.shell_input
                    .gesture_started(edge, current)
                    .map(|started| (edge, started))
            })
        {
            // These iterators use the resource list locks, like the Wayland
            // target that sends the event immediately after this callback.
            let delivered = match expected.kind {
                InputKind::Key => seat
                    .get_keyboard()
                    .is_some_and(|keyboard| keyboard.client_keyboards(&client).next().is_some()),
                InputKind::Button => seat
                    .get_pointer()
                    .is_some_and(|pointer| pointer.client_pointers(&client).next().is_some()),
            };
            if delivered {
                let terminal_shortcut = self.direct_window_key(surface, edge, expected.serial);
                self.note_client_activation_input(
                    surface,
                    client.id(),
                    edge,
                    started,
                    expected.serial,
                    terminal_shortcut,
                );
            }
        }
        let pid = client
            .get_credentials(&self.display_handle)
            .ok()
            .map(|credentials| credentials.pid);
        if pid != Some(origin.shell.pid) && self.content_input_window(surface).is_none() {
            return;
        }
        if expected.kind == InputKind::Key
            && expected.code == 1
            && expected.state == 1
            && event.gesture.is_some_and(|edge| {
                edge.phase() == EdgePhase::Press
                    && self
                        .shell_input
                        .gestures
                        .inspect(edge, current, Instant::now())
                        .is_ok()
            })
            && matches!(
                self.popups.find_popup(surface),
                Some(smithay::desktop::PopupKind::Xdg(_))
            )
        {
            let order = event.gesture.unwrap().entry_order();
            self.note_window_menu_escape(order);
            self.cancel_popup_context(surface);
        }
        // An implicit grab can deliver other buttons to the wallpaper while
        // the secondary button is held. Only that button may open a menu.
        // The menu itself has its own surface and uses ordinary receipts.
        let panel = if pid == Some(origin.shell.pid)
            && !(expected.kind == InputKind::Button && expected.code == 0x111)
        {
            self.space.elements().find_map(|window| {
                window
                    .toplevel()
                    .filter(|top| top.wl_surface() == surface)?;
                self.shell_panel(window)
            })
        } else {
            None
        };
        if panel == Some(ShellPanel::Wallpaper) {
            return;
        }
        let selection_modifiers = (expected.kind == InputKind::Button
            && expected.code == 0x110
            && matches!(panel, Some(ShellPanel::DesktopItems | ShellPanel::Dock)))
        .then(|| {
            let mut modifiers = event.selection_modifiers;
            // Reuse the desktop's additive selection bit. Never project Super
            // onto the seat or the Dock, where Control-click opens a menu.
            if panel == Some(ShellPanel::DesktopItems) && self.system_keys.desktop_command_held() {
                modifiers.insert(SelectionModifiers::Control);
                if self.system_keys.shift_held() {
                    modifiers.insert(SelectionModifiers::Shift);
                }
            }
            modifiers
        });
        self.shell_input
            .issue(surface, event, current, seat, selection_modifiers);
    }

    pub fn issue_shell_key(
        &mut self,
        seat: &Seat<Self>,
        surface: &WlSurface,
        code: u32,
        state: KeyState,
        serial: Serial,
        time: u32,
    ) {
        self.issue_shell_delivery(
            seat,
            surface,
            InputEvent {
                kind: InputKind::Key,
                serial: serial.into(),
                code,
                state: u32::from(state == KeyState::Pressed),
                time,
            },
        );
    }

    pub fn issue_shell_button(
        &mut self,
        seat: &Seat<Self>,
        surface: &WlSurface,
        event: &ButtonEvent,
    ) {
        self.issue_shell_delivery(seat, surface, InputEvent::from(event));
    }
}

impl GlobalDispatch<LumaShellInputManagerV1, ()> for Luma {
    fn bind(
        _: &mut Self,
        _: &DisplayHandle,
        _: &Client,
        resource: New<LumaShellInputManagerV1>,
        _: &(),
        data: &mut DataInit<'_, Self>,
    ) {
        data.init(resource, ());
    }
}

impl Dispatch<LumaShellInputManagerV1, ()> for Luma {
    fn request(
        state: &mut Self,
        _: &Client,
        manager: &LumaShellInputManagerV1,
        request: luma_shell_input_manager_v1::Request,
        _: &(),
        _: &DisplayHandle,
        data: &mut DataInit<'_, Self>,
    ) {
        use luma_shell_input_manager_v1::{Error, Request};
        let current = state.capture_shell_input_origin();
        state.shell_input.prune(current, &state.seat);
        match request {
            Request::GetKeyboard { id, keyboard } => {
                let valid = keyboard.is_alive()
                    && keyboard.id().same_client_as(&manager.id())
                    && Feed::keyboard_belongs_to(&keyboard, &state.seat);
                let result = if valid {
                    state.shell_input.can_bind(&keyboard.id())
                } else {
                    Err(Error::InvalidDevice)
                };
                let feed = data.init(id, ());
                match result {
                    Ok(()) => state
                        .shell_input
                        .feeds
                        .push(Feed::Keyboard(feed.downgrade(), keyboard)),
                    Err(error) => {
                        manager.post_error(error, "invalid or duplicate Shell input feed")
                    }
                }
            }
            Request::GetPointer { id, pointer } => {
                let valid = pointer.is_alive()
                    && pointer.id().same_client_as(&manager.id())
                    && Feed::pointer_belongs_to(&pointer, &state.seat);
                let result = if valid {
                    state.shell_input.can_bind(&pointer.id())
                } else {
                    Err(Error::InvalidDevice)
                };
                let feed = data.init(id, ());
                match result {
                    Ok(()) => state
                        .shell_input
                        .feeds
                        .push(Feed::Pointer(feed.downgrade(), pointer)),
                    Err(error) => {
                        manager.post_error(error, "invalid or duplicate Shell input feed")
                    }
                }
            }
            Request::BindPopup {
                popup,
                seat,
                trigger,
                press_hi,
                press_lo,
                release_hi,
                release_lo,
            } => {
                state.bind_input_popup(
                    manager,
                    popup,
                    seat,
                    trigger.into(),
                    (u64::from(press_hi) << 32) | u64::from(press_lo),
                    (u64::from(release_hi) << 32) | u64::from(release_lo),
                );
            }
            Request::BindAccessiblePopup {
                popup,
                seat,
                generation_hi,
                generation_lo,
                invocation_hi,
                invocation_lo,
            } => {
                state.bind_accessible_popup(
                    manager,
                    popup,
                    seat,
                    (u64::from(generation_hi) << 32) | u64::from(generation_lo),
                    (u64::from(invocation_hi) << 32) | u64::from(invocation_lo),
                );
            }
            Request::Destroy => {}
        }
    }
}

impl Dispatch<LumaShellKeyboardV1, ()> for Luma {
    fn request(
        state: &mut Self,
        _: &Client,
        feed: &LumaShellKeyboardV1,
        _: luma_shell_keyboard_v1::Request,
        _: &(),
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
        state.shell_input.remove_feed(&feed.id());
    }
    fn destroyed(state: &mut Self, _: ClientId, feed: &LumaShellKeyboardV1, _: &()) {
        state.shell_input.remove_feed(&feed.id());
    }
}
impl Dispatch<LumaShellPointerV1, ()> for Luma {
    fn request(
        state: &mut Self,
        _: &Client,
        feed: &LumaShellPointerV1,
        _: luma_shell_pointer_v1::Request,
        _: &(),
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
        state.shell_input.remove_feed(&feed.id());
    }
    fn destroyed(state: &mut Self, _: ClientId, feed: &LumaShellPointerV1, _: &()) {
        state.shell_input.remove_feed(&feed.id());
    }
}

#[cfg(test)]
mod shortcut_tests {
    use super::*;
    use crate::ime_gate::KeyEvent;

    fn origin(generation: u64) -> InputOrigin {
        InputOrigin {
            source: InputSource::Native,
            shell: ShellRegistration {
                peer_id: 1,
                pid: 42,
                generation,
            },
        }
    }

    fn key(
        input: &mut ShellInput,
        origin: Option<InputOrigin>,
        code: u32,
        pressed: bool,
    ) -> KeyEvent {
        KeyEvent {
            code: (code + 8).into(),
            state: if pressed {
                KeyState::Pressed
            } else {
                KeyState::Released
            },
            time: 0,
            source: origin.map(|origin| origin.source),
            origin,
            gesture: input.observe(origin, GestureKind::Key, code, pressed),
        }
    }

    #[test]
    fn files_open_requires_exact_shortcut_and_content_source() {
        use ActionTrigger::{FilesContent, Standard, Window};
        for (code, sym) in [(24, keysyms::KEY_o), (108, keysyms::KEY_Down)] {
            for mask in 0u8..64 {
                let mods = ModifiersState {
                    ctrl: mask & 1 != 0,
                    logo: mask & 2 != 0,
                    alt: mask & 4 != 0,
                    shift: mask & 8 != 0,
                    iso_level3_shift: mask & 16 != 0,
                    iso_level5_shift: mask & 32 != 0,
                    ..Default::default()
                };
                let open = files_open_shortcut(&mods, Some(Keysym::new(sym)));
                assert_eq!(open, matches!(mask, 1 | 2));
                assert_eq!(FilesContent.accepts(InputKind::Key, code, open), open);
                assert!(!Standard.accepts(InputKind::Key, code, open));
                assert!(!Window.accepts(InputKind::Key, code, open));
                assert!(!files_open_shortcut(
                    &mods,
                    Some(Keysym::new(keysyms::KEY_Up))
                ));
                assert!(!files_open_shortcut(
                    &mods,
                    Some(Keysym::new(keysyms::KEY_v))
                ));
            }
        }
    }

    #[test]
    fn deferred_escape_allows_only_its_own_release() {
        let mut input = ShellInput::default();
        let source = Some(origin(1));
        let escape = key(&mut input, source, 1, true);
        assert!(input.latest_press(escape));
        key(&mut input, source, 1, false);
        assert!(input.latest_press(escape));
        let next = key(&mut input, source, 1, true);
        assert!(!input.latest_press(escape));
        key(&mut input, source, 30, true);
        assert!(!input.latest_press(next));
        input.revoke();
        assert!(!input.latest_press(next));
    }

    #[test]
    fn x11_drop_requires_the_live_primary_release_from_the_original_seat() {
        let mut input = ShellInput::default();
        let current = origin(1);
        let button = |input: &mut ShellInput, code, pressed| {
            input
                .observe(Some(current), GestureKind::Button, code, pressed)
                .unwrap()
        };
        let orphan = button(&mut input, 0x110, false);
        assert!(!input.valid_drag_release(orphan, current));
        let press = button(&mut input, 0x110, true);
        assert!(!input.valid_drag_release(press, current));
        let release = button(&mut input, 0x110, false);
        assert!(input.valid_drag_release(release, current));
        assert!(!input.valid_drag_release(release, origin(2)));
        button(&mut input, 0x111, true);
        let right = button(&mut input, 0x111, false);
        assert!(!input.valid_drag_release(right, current));
        input.revoke();
        assert!(!input.valid_drag_release(release, current));
    }

    #[test]
    fn host_reset_cannot_promote_a_retained_held_key_to_a_new_shortcut() {
        let mut input = ShellInput::default();
        let source = Some(origin(1));
        let first = key(&mut input, source, 125, true);
        assert!(input.fresh_key_press(first, source));
        input.revoke(); // SystemKeys may reset; physical host ownership does not.
        assert!(!input.fresh_key_press(first, source));
        let repeated = key(&mut input, source, 125, true);
        assert!(!input.fresh_key_press(repeated, source));
        let released = key(&mut input, source, 125, false);
        assert!(!input.fresh_key_press(released, source));
        let fresh = key(&mut input, source, 125, true);
        assert!(input.fresh_key_press(fresh, source));
    }

    #[test]
    fn a_new_registration_cannot_relabel_a_prefix_or_synthetic_key() {
        let mut input = ShellInput::default();
        let old = key(&mut input, Some(origin(1)), 125, true);
        let current = Some(origin(2));
        let f6 = key(&mut input, current, 64, true);
        assert!(input.fresh_key_press(f6, current));
        assert!(!input.fresh_key_press(old, current));
        assert!(!input.fresh_key_press(
            KeyEvent {
                origin: current,
                ..old
            },
            current
        ));
        assert!(!input.fresh_key_press(
            KeyEvent {
                gesture: None,
                ..f6
            },
            current
        ));
        assert!(!input.fresh_key_press(
            KeyEvent {
                code: 73u32.into(),
                ..f6
            },
            current
        ));
    }

    #[test]
    fn neutral_keys_and_repeats_cannot_enter_the_dock() {
        let mut input = ShellInput::default();
        let neutral = key(&mut input, None, 64, true);
        assert!(!input.fresh_key_press(neutral, None));
        input.physical_cleanup_complete();
        let source = Some(origin(1));
        let fresh = key(&mut input, source, 64, true);
        assert!(input.fresh_key_press(fresh, source));
        let repeat = key(&mut input, source, 64, true);
        assert!(!input.fresh_key_press(repeat, source));
    }

    #[test]
    fn content_gesture_keeps_its_first_plan_until_the_original_edge_is_unavailable() {
        let mut input = ShellInput::default();
        let current = Some(origin(1));
        let now = Instant::now();
        let press = input
            .gestures
            .observe(current, GestureKind::Key, 28, true, now)
            .unwrap();
        let release = input
            .gestures
            .observe(current, GestureKind::Key, 28, false, now)
            .unwrap();
        assert!(input
            .check_content_edge_binding(press, 1, "original", false)
            .is_ok());
        assert!(input
            .check_content_edge_binding(press, 1, "original", true)
            .is_err());
        input.content_plans.push(ContentPlanBinding {
            press,
            worker: 1,
            plan: "original".into(),
        });
        // Receipt feeds carry copies of this same host edge, not new authority.
        let copied_press = press;
        assert!(input
            .check_content_edge_binding(copied_press, 1, "original", true)
            .is_ok());
        assert_eq!(
            input.check_content_edge_binding(copied_press, 1, "replacement", false),
            Err("content_gesture_plan_mismatch")
        );
        assert!(input
            .check_content_edge_binding(press, 2, "original", false)
            .is_err());
        input.prune_content_plans(current, now);
        assert_eq!(input.content_plans.len(), 1);
        input
            .gestures
            .consume_pair(press, release, current, now)
            .unwrap();
        input.prune_content_plans(current, now);
        assert!(input.content_plans.is_empty());
        assert_eq!(
            input.gestures.inspect(press, current, now),
            Err(GestureError::Spent)
        );
    }

    #[test]
    fn content_plan_bindings_expire_with_the_host_gesture_and_revoke_with_registration() {
        let mut input = ShellInput::default();
        let current = Some(origin(1));
        let now = Instant::now();
        let press = input
            .gestures
            .observe(current, GestureKind::Button, 0x110, true, now)
            .unwrap();
        input.content_plans.push(ContentPlanBinding {
            press,
            worker: 1,
            plan: "original".into(),
        });
        input.prune_content_plans(current, now + HOST_TTL);
        assert!(input.content_plans.is_empty());
        assert_eq!(
            input.gestures.inspect(press, current, now + HOST_TTL),
            Err(GestureError::Expired)
        );
        let press = input
            .gestures
            .observe(current, GestureKind::Key, 28, true, now)
            .unwrap();
        input.content_plans.push(ContentPlanBinding {
            press,
            worker: 1,
            plan: "original".into(),
        });
        input.revoke();
        assert!(input.content_plans.is_empty());
        assert!(input.gestures.inspect(press, current, now).is_err());
    }
}
