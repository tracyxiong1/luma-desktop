//! Exact popup-role bindings. Registration is not acceptance; consume at grab.
use super::*;
use smithay::{
    desktop::{find_popup_root_surface, PopupKind},
    reexports::{
        wayland_protocols::xdg::shell::server::xdg_popup::XdgPopup,
        wayland_server::protocol::wl_seat::WlSeat,
    },
    utils::SERIAL_COUNTER,
    wayland::shell::xdg::{PopupSurface, ToplevelSurface},
};
use std::sync::atomic::Ordering;

const MAX_BINDINGS: usize = 32;
#[derive(Clone)]
enum Trigger {
    Input { kind: u32, press: u64, release: u64 },
    Accessibility { generation: u64, invocation: u64 },
}
struct Binding {
    popup: PopupSurface,
    parent: WlSurface,
    parent_popup: Option<XdgPopup>,
    root: ToplevelSurface,
    seat: WlSeat,
    origin: InputOrigin,
    trigger: Trigger,
    created: Instant,
    order_at_bind: u64,
}
impl Binding {
    fn alive(&self) -> bool {
        self.popup.alive()
            && self.parent.is_alive()
            && self.root.alive()
            && self.parent_popup.as_ref().is_none_or(Resource::is_alive)
            && self.seat.is_alive()
            && self.created.elapsed() < HOST_TTL
    }
}
#[derive(Default)]
pub(super) struct PopupAuthority {
    pending: VecDeque<Binding>,
    sealed: Vec<Weak<XdgPopup>>,
    native_high_water: Option<(InputOrigin, u64)>,
    accepted: u64,
    rejected: u64,
    last_reason: Option<&'static str>,
}
impl PopupAuthority {
    pub(super) fn revoke(&mut self) {
        self.pending.clear();
    }
    pub(super) fn snapshot(&self) -> Value {
        json!({"pending":self.pending.len(),"limit":MAX_BINDINGS,
            "accepted":self.accepted,"rejected":self.rejected,"last_reason":self.last_reason})
    }
}
impl Luma {
    // Per-client lifetime, independent of later PID reuse or registration EOF.
    pub(crate) fn mark_shell_clients(&self) {
        let Some(pid) = self.shell_pid else {
            return;
        };
        let handle = self.display_handle.backend_handle();
        let mut clients = Vec::new();
        handle.with_all_clients(|id| clients.push(id));
        for id in clients {
            if handle
                .get_client_credentials(id.clone())
                .is_ok_and(|c| c.pid == pid)
            {
                if let Ok(data) = handle.get_client_data(id) {
                    if let Some(data) = data.downcast_ref::<crate::state::ClientState>() {
                        data.was_shell.store(true, Ordering::Relaxed);
                    }
                }
            }
        }
    }
    fn popup_is_shell(&self, popup: &PopupSurface) -> bool {
        popup.wl_surface().client().is_some_and(|client| {
            client
                .get_data::<crate::state::ClientState>()
                .is_some_and(|data| data.was_shell.load(Ordering::Relaxed))
        })
    }
    fn seal_popup(&mut self, popup: &PopupSurface) {
        let authority = &mut self.shell_input.popup_authority;
        authority
            .sealed
            .retain(|role| role.upgrade().is_ok_and(|r| r.is_alive()));
        if authority
            .sealed
            .iter()
            .any(|role| role.upgrade().is_ok_and(|r| &r == popup.xdg_popup()))
        {
            return;
        }
        if authority.sealed.len() < 128 {
            authority.sealed.push(popup.xdg_popup().downgrade());
        } else if let Some(client) = popup.wl_surface().client() {
            if let Some(data) = client.get_data::<crate::state::ClientState>() {
                data.popup_fenced.store(true, Ordering::Relaxed);
            }
        }
    }
    fn popup_role_sealed(&mut self, popup: &PopupSurface) -> bool {
        let authority = &mut self.shell_input.popup_authority;
        authority
            .sealed
            .retain(|role| role.upgrade().is_ok_and(|r| r.is_alive()));
        authority
            .sealed
            .iter()
            .any(|role| role.upgrade().is_ok_and(|r| &r == popup.xdg_popup()))
            || popup
                .wl_surface()
                .client()
                .and_then(|c| {
                    c.get_data::<crate::state::ClientState>()
                        .map(|d| d.popup_fenced.load(Ordering::Relaxed))
                })
                .unwrap_or(true)
    }
    fn reject_popup(&mut self, popup: &PopupSurface, reason: &'static str) {
        if self.popup_is_shell(popup) {
            self.seal_popup(popup);
        }
        let authority = &mut self.shell_input.popup_authority;
        authority.rejected = authority.rejected.saturating_add(1);
        authority.last_reason = Some(reason);
        authority
            .pending
            .retain(|b| b.popup.xdg_popup() != popup.xdg_popup());
        popup.send_popup_done();
    }
    pub(super) fn bind_input_popup(
        &mut self,
        manager: &LumaShellInputManagerV1,
        popup: XdgPopup,
        seat: WlSeat,
        kind: u32,
        press: u64,
        release: u64,
    ) {
        self.bind_popup(
            manager,
            popup,
            seat,
            Trigger::Input {
                kind,
                press,
                release,
            },
        );
    }
    pub(super) fn bind_accessible_popup(
        &mut self,
        manager: &LumaShellInputManagerV1,
        popup: XdgPopup,
        seat: WlSeat,
        generation: u64,
        invocation: u64,
    ) {
        self.bind_popup(
            manager,
            popup,
            seat,
            Trigger::Accessibility {
                generation,
                invocation,
            },
        );
    }
    fn bind_popup(
        &mut self,
        manager: &LumaShellInputManagerV1,
        role: XdgPopup,
        seat: WlSeat,
        trigger: Trigger,
    ) {
        let Some(popup) = self.xdg_shell_state.get_popup(&role) else {
            return;
        };
        let result = (|| {
            if self.popup_role_sealed(&popup) {
                return Err("popup_role_retired");
            }
            let origin = self
                .capture_shell_input_origin()
                .ok_or("input_unavailable")?;
            if !manager.id().same_client_as(&role.id())
                || !seat.id().same_client_as(&role.id())
                || Seat::<Luma>::from_resource(&seat).as_ref() != Some(&self.seat)
                || !self.popup_is_shell(&popup)
                || popup
                    .wl_surface()
                    .client()
                    .and_then(|c| c.get_credentials(&self.display_handle).ok())
                    .is_none_or(|c| c.pid != origin.shell.pid)
            {
                return Err("popup_identity_mismatch");
            }
            if let Trigger::Accessibility { generation, .. } = &trigger {
                if *generation != origin.shell.generation {
                    return Err("stale_shell_generation");
                }
            }
            let parent = popup
                .get_parent_surface()
                .ok_or("popup_parent_unavailable")?;
            let root_surface = find_popup_root_surface(&PopupKind::Xdg(popup.clone()))
                .map_err(|_| "popup_root_unavailable")?;
            let root = self
                .window_ids
                .keys()
                .filter(|w| self.mapped_windows.contains(*w))
                .filter_map(|w| w.toplevel())
                .find(|top| top.wl_surface() == &root_surface)
                .cloned()
                .ok_or("popup_root_unavailable")?;
            let parent_popup = if parent == root_surface {
                None
            } else {
                match self.popups.find_popup(&parent) {
                    Some(PopupKind::Xdg(p)) => Some(p.xdg_popup().clone()),
                    _ => return Err("popup_parent_unavailable"),
                }
            };
            let order_at_bind = self.shell_input.last_order();
            let bindings = &mut self.shell_input.popup_authority.pending;
            bindings.retain(|b| b.alive() && b.origin == origin);
            if bindings.iter().any(|b| b.popup.xdg_popup() == &role) {
                return Err("popup_already_bound");
            }
            if bindings.len() >= MAX_BINDINGS {
                return Err("popup_capacity");
            }
            bindings.push_back(Binding {
                popup: popup.clone(),
                parent,
                parent_popup,
                root,
                seat,
                origin,
                trigger,
                created: Instant::now(),
                order_at_bind,
            });
            Ok(())
        })();
        if let Err(reason) = result {
            self.reject_popup(&popup, reason);
        }
    }
    /// Runs before PopupManager/seat/IME mutations, including for retired Shells.
    /// Ordinary clients keep their standard path.
    pub(crate) fn authorize_popup_grab(
        &mut self,
        popup: &PopupSurface,
        seat: &WlSeat,
        serial: Serial,
    ) -> Result<Serial, &'static str> {
        if !self.popup_is_shell(popup) {
            return Ok(serial);
        }
        let result = self.consume_popup_binding(popup, seat, serial);
        match result {
            Ok(serial) => {
                self.seal_popup(popup);
                let authority = &mut self.shell_input.popup_authority;
                authority.accepted = authority.accepted.saturating_add(1);
                authority.last_reason = None;
                Ok(serial)
            }
            Err(reason) => {
                self.reject_popup(popup, reason);
                Err(reason)
            }
        }
    }
    fn consume_popup_binding(
        &mut self,
        popup: &PopupSurface,
        seat: &WlSeat,
        serial: Serial,
    ) -> Result<Serial, &'static str> {
        if self.popup_role_sealed(popup) {
            return Err("popup_role_retired");
        }
        let origin = self
            .capture_shell_input_origin()
            .ok_or("input_unavailable")?;
        let authority = &mut self.shell_input.popup_authority;
        authority
            .pending
            .retain(|b| b.alive() && b.origin == origin);
        let index = authority
            .pending
            .iter()
            .position(|b| b.popup.xdg_popup() == popup.xdg_popup())
            .ok_or("popup_binding_missing")?;
        let binding = authority.pending.remove(index).unwrap();
        // A live resource is insufficient after its toplevel was withdrawn.
        if !self.space.elements().any(|window| {
            self.is_shell(window)
                && window
                    .toplevel()
                    .is_some_and(|top| top.xdg_toplevel() == binding.root.xdg_toplevel())
        }) {
            return Err("popup_root_unavailable");
        }
        if &binding.seat != seat
            || Seat::<Luma>::from_resource(seat).as_ref() != Some(&self.seat)
            || popup.get_parent_surface().as_ref() != Some(&binding.parent)
            || find_popup_root_surface(&PopupKind::Xdg(popup.clone()))
                .ok()
                .as_ref()
                != Some(binding.root.wl_surface())
        {
            return Err("popup_identity_mismatch");
        }
        match binding.trigger {
            Trigger::Accessibility {
                generation,
                invocation,
            } => {
                if generation != origin.shell.generation {
                    return Err("stale_shell_generation");
                }
                if self.focus_choice_order() > binding.order_at_bind {
                    return Err("stale_focus_choice");
                }
                if origin.source != InputSource::Native || invocation == 0 || u32::from(serial) != 0
                {
                    return Err("unsupported_actor");
                }
                if self
                    .shell_input
                    .popup_authority
                    .native_high_water
                    .is_some_and(|(old, high)| old == origin && invocation <= high)
                {
                    return Err("invocation_consumed");
                }
                self.shell_input.popup_authority.native_high_water = Some((origin, invocation));
                Ok(SERIAL_COUNTER.next_serial())
            }
            Trigger::Input {
                kind,
                press,
                release,
            } => {
                let focus_order = self.focus_choice_order();
                let input = &mut self.shell_input;
                input.prune(Some(origin), &self.seat);
                let p = input
                    .receipts
                    .iter()
                    .find(|r| r.id == press)
                    .cloned()
                    .ok_or("receipt_unavailable")?;
                if p.surface != binding.parent
                    || p.origin != origin
                    || p.event.state != 1
                    || p.event.serial != u32::from(serial)
                    || p.gesture.entry_order() <= focus_order
                {
                    return Err("popup_trigger_mismatch");
                }
                let now = Instant::now();
                match (kind, p.event.kind, p.event.code) {
                    (1, InputKind::Key, 108 | 127) if release == 0 => {
                        input
                            .gestures
                            .consume_press(p.gesture, Some(origin), now)
                            .map_err(gesture_reason)?;
                    }
                    (5, InputKind::Button, 0x110) if release == 0 => {
                        input
                            .gestures
                            .consume_held_press(p.gesture, Some(origin), now)
                            .map_err(gesture_reason)?;
                    }
                    (2, InputKind::Button, 0x110)
                    | (3, InputKind::Key, 57)
                    | (4, InputKind::Button, 0x111) => {
                        let r = input
                            .receipts
                            .iter()
                            .find(|r| r.id == release)
                            .cloned()
                            .ok_or("receipt_unavailable")?;
                        if p.feed != r.feed
                            || p.surface != r.surface
                            || p.origin != r.origin
                            || p.event.kind != r.event.kind
                            || p.event.code != r.event.code
                            || r.event.state != 0
                        {
                            return Err("gesture_mismatch");
                        }
                        input
                            .gestures
                            .consume_pair(p.gesture, r.gesture, Some(origin), now)
                            .map_err(gesture_reason)?;
                    }
                    _ => return Err("unsupported_trigger"),
                }
                Ok(serial)
            }
        }
    }
}
