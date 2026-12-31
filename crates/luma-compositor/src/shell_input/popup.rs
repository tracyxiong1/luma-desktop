//! Exact popup-role bindings. Registration is not acceptance; consume at grab.
use super::*;
use crate::shell_actions::LockEntry;
use smithay::{
    desktop::{find_popup_root_surface, PopupKind, PopupUngrabStrategy},
    input::pointer::MotionEvent,
    reexports::{
        wayland_protocols::xdg::shell::server::xdg_popup::XdgPopup,
        wayland_server::protocol::wl_seat::WlSeat,
    },
    utils::{Logical, Point, SERIAL_COUNTER},
    wayland::shell::xdg::{PopupSurface, ToplevelSurface},
};
use std::sync::atomic::Ordering;

const MAX_BINDINGS: usize = 32;
#[derive(Clone, Copy)]
enum Trigger {
    Input { kind: u32, press: u64, release: u64 },
    Accessibility { generation: u64, invocation: u64 },
}
struct Binding {
    manager: Weak<LumaShellInputManagerV1>,
    popup: PopupSurface,
    parent: WlSurface,
    parent_popup: Option<XdgPopup>,
    ancestors: Vec<XdgPopup>,
    root: ToplevelSurface,
    seat: WlSeat,
    origin: InputOrigin,
    trigger: Trigger,
    created: Instant,
    order_at_bind: u64,
}
impl Binding {
    fn alive(&self) -> bool {
        self.role_alive() && self.created.elapsed() < HOST_TTL
    }
    fn role_alive(&self) -> bool {
        self.manager.upgrade().is_ok_and(|m| m.is_alive())
            && self.popup.alive()
            && self.parent.is_alive()
            && self.root.alive()
            && self.parent_popup.as_ref().is_none_or(Resource::is_alive)
            && self.ancestors.iter().all(Resource::is_alive)
            && self.seat.is_alive()
    }
    fn descends_from(&self, role: &XdgPopup) -> bool {
        self.popup.xdg_popup() == role || self.ancestors.contains(role)
    }
}
pub(crate) struct PopupGrant {
    pub serial: Serial,
    context_id: u64,
    binding: Option<Binding>,
}
#[derive(Clone, Copy, PartialEq, Eq)]
enum DockPopup {
    Window,
    Launcher,
    Workspace,
}

#[derive(Clone, Copy)]
struct MenuHover {
    context: u64,
    position: Point<f64, Logical>,
    origin: Point<f64, Logical>,
    time: u32,
}

impl MenuHover {
    fn needs_update(
        self,
        context: u64,
        position: Point<f64, Logical>,
        origin: Point<f64, Logical>,
    ) -> bool {
        self.context == context && self.position == position && self.origin != origin
    }
}

struct Context {
    id: u64,
    binding: Binding,
    focus_order: u64,
    dock_popup: Option<DockPopup>,
    panel_search: bool,
    paged_dock_menu: bool,
    escaped: bool,
}
const MAX_CONTEXTS: usize = 64;
// Actual host observations only: cancellation may race the Shell's queued arm.
// These are not receipts and can never authorize a menu action.
struct PrimaryRelease {
    edge: GestureEdge<InputOrigin>,
    // WlSurface equality uses the full ObjectId. Keeping the surface here
    // also keeps its SHM textures alive after the client exits.
    surface_id: Option<ObjectId>,
    at: Instant,
}

#[derive(Default)]
pub(super) struct PopupAuthority {
    pending: VecDeque<Binding>,
    contexts: Vec<Context>,
    hover: Option<MenuHover>,
    primary_releases: VecDeque<PrimaryRelease>,
    last_context: u64,
    sealed: Vec<Weak<XdgPopup>>,
    native_high_water: Option<(InputOrigin, u64)>,
    accepted: u64,
    rejected: u64,
    last_reason: Option<&'static str>,
}
impl PopupAuthority {
    pub(super) fn revoke(&mut self) {
        self.pending.clear();
        self.contexts.clear();
        self.primary_releases.clear();
        self.hover = None;
    }
    pub(super) fn revoke_root(&mut self, surface: &WlSurface) {
        self.hover = None;
        self.pending
            .retain(|binding| binding.root.wl_surface() != surface);
        self.contexts
            .retain(|context| context.binding.root.wl_surface() != surface);
    }

    fn released_outside(&self, binding: &Binding, press: GestureEdge<InputOrigin>) -> Option<bool> {
        self.primary_releases
            .iter()
            .find(|r| {
                press.id().is_some()
                    && r.edge.id() == press.id()
                    && r.edge.origin() == press.origin()
                    && r.edge.entry_order() > press.entry_order()
                    && r.at.elapsed() < HOST_TTL
            })
            .map(|r| {
                r.surface_id != Some(binding.parent.id())
                    && r.surface_id != Some(binding.popup.wl_surface().id())
            })
    }
    pub(super) fn snapshot(&self) -> Value {
        json!({"pending":self.pending.len(),"limit":MAX_BINDINGS,
            "contexts":self.contexts.len(),"context_limit":MAX_CONTEXTS,"context_counter":self.last_context.to_string(),
            "accepted":self.accepted,"rejected":self.rejected,"last_reason":self.last_reason})
    }
}
impl Luma {
    pub(crate) fn active_shell_popup(&self) -> Option<(&WlSurface, &WlSurface)> {
        let context = self.active_shell_popup_context()?;
        Some((
            context.binding.root.wl_surface(),
            context.binding.popup.wl_surface(),
        ))
    }

    pub(crate) fn dismiss_dock_menu_after_layout(
        &mut self,
        return_to: Option<&smithay::desktop::Window>,
        id: Option<u64>,
        receipt_surface: Option<&WlSurface>,
    ) {
        // A submitted layout action closes its menu. End that exact grab
        // before the next physical key, even if the client has not yet
        // processed the action reply or destroyed the popup role.
        let Some(context) = self.active_shell_popup_context() else {
            return;
        };
        let popup = context.binding.popup.wl_surface();
        let root = context.binding.root.wl_surface();
        let same_popup = match id {
            Some(id) => context.id == id,
            None => receipt_surface == Some(popup),
        };
        if !same_popup || context.binding.parent_popup.is_some() {
            return;
        }
        if let Some(original) = return_to.filter(|w| self.layout_menu_returns_to(root, popup, w)) {
            self.restore_after_borrow_loss(Some(original.clone()));
        } else if self.dock_keyboard_owns_popup(root, popup) {
            self.dismiss_borrowed_dock_grab();
        }
    }

    pub(crate) fn dismiss_scaled_dock_menu(&mut self, held: Option<u32>) {
        let Some(context) = self.active_shell_popup_context() else {
            return;
        };
        // Only a keyboard-opened window menu can return to the borrowed Dock.
        if context.dock_popup != Some(DockPopup::Window)
            || !matches!(context.binding.trigger, Trigger::Input { kind: 1 | 3, .. })
        {
            return;
        }
        let Some((root, popup)) =
            self.focused_dock_preview_popup(context.id, context.binding.origin)
        else {
            return;
        };
        if !self.dock_keyboard_owns_popup(root.wl_surface(), popup.wl_surface()) {
            return;
        }
        if let Some(key) = held {
            self.shell_input.cancel_held(GestureKind::Key, key);
        }
        // A later keyboard leave after Qt restores the opener would clear
        // that control again. End the grab in the same turn as popup_done.
        self.dismiss_borrowed_dock_grab();
    }

    fn dismiss_borrowed_dock_grab(&mut self) {
        if let Some(grab) = self.popup_grab.as_mut() {
            grab.ungrab(PopupUngrabStrategy::All);
            // Smithay keeps the dismissed role in its grab until the client
            // destroys it. Release the seat now so Escape reaches the Dock root.
            self.release_popup_grab();
        }
    }

    fn focused_launcher(&self) -> Option<&Context> {
        let context = self.active_shell_popup_context()?;
        let focus = self.seat.get_keyboard()?.current_focus()?;
        ((context.dock_popup == Some(DockPopup::Launcher) || context.panel_search)
            && focus.surface() == context.binding.popup.wl_surface())
        .then_some(context)
    }

    pub(crate) fn launcher_has_keyboard(&self) -> bool {
        self.focused_launcher().is_some_and(|c| !c.panel_search)
    }

    pub(crate) fn launcher_input_context(&self) -> Option<u64> {
        self.focused_launcher().map(|context| context.id)
    }

    pub(crate) fn dock_resize_popup_root(
        &self,
        single_output: bool,
        held_confirmation: Option<u32>,
    ) -> Option<&WlSurface> {
        let context = self.active_shell_popup_context()?;
        if let Some(key) = held_confirmation {
            let focus = self.seat.get_keyboard()?.current_focus()?;
            return (context.dock_popup.is_some()
                && (key != 57 || context.dock_popup == Some(DockPopup::Workspace))
                && focus.surface() == context.binding.popup.wl_surface())
            .then(|| context.binding.root.wl_surface());
        }
        (single_output || context.dock_popup.is_some()).then(|| context.binding.root.wl_surface())
    }

    fn active_shell_popup_context(&self) -> Option<&Context> {
        let origin = self.capture_shell_input_origin()?;
        let grabbed = self
            .popup_grab
            .as_ref()
            .filter(|grab| !grab.has_ended())?
            .current_grab()?;
        self.shell_input
            .popup_authority
            .contexts
            .iter()
            .find(|context| {
                context.binding.origin == origin
                    && context.binding.popup.wl_surface() == grabbed.surface()
                    && context.binding.role_alive()
            })
    }

    // Only an unpressed host motion can arm this. Any later host event,
    // including a key or scroll, takes precedence over the old hover.
    pub(crate) fn cancel_dock_hover(&mut self) {
        self.shell_input.popup_authority.hover = None;
    }

    pub(crate) fn remember_dock_hover(
        &mut self,
        surface: &WlSurface,
        motion: &MotionEvent,
        origin: Point<f64, Logical>,
    ) {
        let Some(menu) = self.active_shell_popup_context() else {
            return;
        };
        if menu.dock_popup == Some(DockPopup::Window) && menu.binding.popup.wl_surface() == surface
        {
            self.shell_input.popup_authority.hover = Some(MenuHover {
                context: menu.id,
                position: motion.location,
                origin,
                time: motion.time,
            });
        }
    }

    pub(crate) fn refresh_dock_hover(&mut self, surface: &WlSurface) {
        let Some(hover) = self.shell_input.popup_authority.hover else {
            return;
        };
        let Some(menu) = self.active_shell_popup_context() else {
            return;
        };
        if menu.dock_popup != Some(DockPopup::Window)
            || menu.binding.popup.wl_surface() != surface
            || self.session_locked()
            || !self.remote_input.allows_input()
            || self.has_deferred_pointer_motion()
        {
            return;
        }
        let Some(pointer) = self.seat.get_pointer() else {
            return;
        };
        if !self
            .popup_grab
            .as_ref()
            .is_some_and(|grab| pointer.has_grab(grab.serial()))
            || !pointer.pressed_buttons().is_empty()
            || pointer
                .current_focus()
                .is_none_or(|focus| focus.surface != *surface)
        {
            return;
        }
        let location = pointer.current_location();
        let Some((target, origin)) = self.surface_under(location) else {
            return;
        };
        if target.surface != *surface || !hover.needs_update(menu.id, location, origin) {
            return;
        }
        // Reproject this motion once when the same popup commits its new
        // origin. Preserve the host clock and never issue a button event.
        self.cancel_dock_hover();
        pointer.motion(
            self,
            Some((target, origin)),
            &MotionEvent {
                location,
                serial: SERIAL_COUNTER.next_serial(),
                time: hover.time,
            },
        );
        pointer.frame(self);
    }

    pub(crate) fn shell_popup_geometry(&self) -> Option<Value> {
        let (root, active) = self.active_shell_popup()?;
        let window = self.space.elements().find(|window| {
            window
                .toplevel()
                .is_some_and(|top| top.wl_surface() == root)
        })?;
        let (popup, offset) = smithay::desktop::PopupManager::popups_for_surface(root)
            .find(|(popup, _)| popup.wl_surface() == active)?;
        let origin = self.space.element_location(window)? + offset;
        let size = popup.geometry().size;
        Some(json!({"x":origin.x,"y":origin.y,"width":size.w,"height":size.h}))
    }

    /// Record the physical hit before delivery; never retarget the release to
    /// the application below an active popup grab. Return only a dismissal flag.
    pub(crate) fn observe_menu_primary_release(
        &mut self,
        edge: GestureEdge<InputOrigin>,
        surface: Option<WlSurface>,
    ) -> bool {
        if edge.phase() != EdgePhase::Release
            || edge.kind() != GestureKind::Button
            || edge.code() != 0x110
            || edge.origin().is_none()
        {
            return false;
        }
        let now = Instant::now();
        let current = self
            .popup_grab
            .as_ref()
            .filter(|g| !g.has_ended())
            .and_then(|g| g.current_grab())
            .map(|focus| focus.surface().clone());
        let input = &mut self.shell_input;
        let authority = &mut input.popup_authority;
        authority
            .primary_releases
            .retain(|r| r.edge.origin() == edge.origin() && r.at.elapsed() < HOST_TTL);
        if authority.primary_releases.len() >= MAX_RECEIPTS {
            authority.primary_releases.pop_front();
        }
        authority.primary_releases.push_back(PrimaryRelease {
            edge,
            surface_id: surface.as_ref().map(Resource::id),
            at: now,
        });
        authority.contexts.iter().any(|context| {
            let binding = &context.binding;
            let Trigger::Input {
                kind: 6,
                press,
                release: 0,
            } = binding.trigger
            else {
                return false;
            };
            current.as_ref() == Some(binding.popup.wl_surface())
                && binding.role_alive()
                && Some(binding.origin) == edge.origin()
                && input
                    .receipts
                    .iter()
                    .find(|r| r.id == press)
                    .is_some_and(|r| {
                        r.gesture.id() == edge.id()
                            && authority.released_outside(binding, r.gesture) == Some(true)
                    })
        })
    }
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
            .retain(|b| !b.descends_from(popup.xdg_popup()));
        // popup_done does not destroy a client's role. Retire the server-side
        // contexts before sending it, including already-bound descendants.
        authority
            .contexts
            .retain(|c| !c.binding.descends_from(popup.xdg_popup()));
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
            let mut ancestors = Vec::new();
            let mut ancestor_surface = parent.clone();
            while ancestor_surface != root_surface {
                let Some(PopupKind::Xdg(ancestor)) = self.popups.find_popup(&ancestor_surface)
                else {
                    return Err("popup_parent_unavailable");
                };
                if ancestors.len() >= 128 || ancestors.contains(ancestor.xdg_popup()) {
                    return Err("popup_parent_unavailable");
                }
                ancestors.push(ancestor.xdg_popup().clone());
                ancestor_surface = ancestor
                    .get_parent_surface()
                    .ok_or("popup_parent_unavailable")?;
            }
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
                manager: manager.downgrade(),
                popup: popup.clone(),
                parent,
                parent_popup,
                ancestors,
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
    ) -> Result<PopupGrant, &'static str> {
        if !self.popup_is_shell(popup) {
            return Ok(PopupGrant {
                serial,
                context_id: 0,
                binding: None,
            });
        }
        let result = self.consume_popup_binding(popup, seat, serial);
        match result {
            Ok((serial, binding)) => {
                self.seal_popup(popup);
                let authority = &mut self.shell_input.popup_authority;
                authority.accepted = authority.accepted.saturating_add(1);
                authority.last_reason = None;
                let context_id = if binding.manager.upgrade().is_ok_and(|m| m.version() >= 3) {
                    authority.last_context = authority
                        .last_context
                        .checked_add(1)
                        .ok_or("popup_context_exhausted")?;
                    authority.last_context
                } else {
                    0
                };
                Ok(PopupGrant {
                    serial,
                    context_id,
                    binding: Some(binding),
                })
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
    ) -> Result<(Serial, Binding), &'static str> {
        if self.popup_role_sealed(popup) {
            return Err("popup_role_retired");
        }
        let origin = self
            .capture_shell_input_origin()
            .ok_or("input_unavailable")?;
        let focus_order = self.focus_choice_order();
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
        if binding.manager.upgrade().is_ok_and(|m| m.version() >= 3) {
            authority.contexts.retain(|c| {
                c.binding.role_alive() && c.binding.origin == origin && c.focus_order == focus_order
            });
            if authority.contexts.len() >= MAX_CONTEXTS {
                return Err("popup_context_capacity");
            }
            if authority.last_context == u64::MAX {
                return Err("popup_context_exhausted");
            }
        }
        // A live resource is insufficient after its toplevel was withdrawn.
        let Some(root) = self.space.elements().find(|window| {
            self.is_shell(window)
                && window
                    .toplevel()
                    .is_some_and(|top| top.xdg_toplevel() == binding.root.xdg_toplevel())
        }) else {
            return Err("popup_root_unavailable");
        };
        let root_parent = &binding.parent == binding.root.wl_surface();
        let desktop_items = root_parent && self.is_desktop_items(root);
        let dock_root = root_parent && self.is_dock(root);
        let menu_bar = root_parent && self.is_menu_bar(root);
        if self.is_wallpaper(root)
            && !(root_parent && matches!(binding.trigger, Trigger::Input { kind: 4, .. }))
        {
            return Err("unsupported_trigger");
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
                Ok((SERIAL_COUNTER.next_serial(), binding))
            }
            Trigger::Input {
                kind,
                press,
                release,
            } => {
                let focus_order = self.focus_choice_order();
                let cancel_order = self.window_menu_cancel_order();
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
                    || p.gesture.entry_order() <= cancel_order
                {
                    return Err("popup_trigger_mismatch");
                }
                let now = Instant::now();
                let menu_key = matches!(p.event.code, 108 | 127)
                    || (menu_bar && matches!(p.event.code, 28 | 96)) // Enter and keypad Enter.
                    || ((desktop_items || dock_root) && p.shift_f10);
                match (kind, p.event.kind, p.event.code) {
                    (1, InputKind::Key, _) if release == 0 && menu_key => {
                        input
                            .gestures
                            .consume_press(p.gesture, Some(origin), now)
                            .map_err(gesture_reason)?;
                    }
                    (6, InputKind::Button, 0x110)
                        if release == 0
                            && binding.manager.upgrade().is_ok_and(|m| m.version() >= 5) =>
                    {
                        let released = input
                            .gestures
                            .inspect_press(p.gesture, Some(origin), now)
                            .map_err(gesture_reason)?
                            .released();
                        match input.popup_authority.released_outside(&binding, p.gesture) {
                            Some(true) => return Err("pointer_menu_released_outside"),
                            None if released => return Err("pointer_release_unavailable"),
                            _ => {}
                        }
                        input
                            .gestures
                            .reserve_menu_press(p.gesture, Some(origin), now)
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
                Ok((serial, binding))
            }
        }
    }
    /// Publish only after both actual seat grabs were installed successfully.
    pub(crate) fn publish_popup_context(&mut self, grant: PopupGrant) {
        let Some(binding) = grant.binding else {
            return;
        };
        if !binding.role_alive() || self.capture_shell_input_origin() != Some(binding.origin) {
            return;
        }
        // The user has entered a new Shell menu. Retire older launch focus
        // while keeping the seat context used by this popup and its return.
        self.launch_intents.revoke_foreground();
        if grant.context_id == 0 {
            return;
        }
        let Ok(manager) = binding.manager.upgrade() else {
            return;
        };
        let order = self.focus_choice_order();
        manager.popup_context(
            Some(binding.popup.xdg_popup()),
            (grant.context_id >> 32) as u32,
            grant.context_id as u32,
        );
        self.cancel_dock_hover();
        self.shell_input.popup_authority.contexts.push(Context {
            id: grant.context_id,
            binding,
            focus_order: order,
            dock_popup: None,
            panel_search: false,
            paged_dock_menu: false,
            escaped: false,
        });
    }
    pub(crate) fn cancel_popup_context(&mut self, surface: &WlSurface) {
        self.cancel_dock_hover();
        let authority = &mut self.shell_input.popup_authority;
        authority.contexts.retain_mut(|context| {
            if context.binding.popup.wl_surface() != surface {
                return true;
            }
            // Escape may go back one page inside the exact same live Dock
            // grab. Keep its layout anchor but retire command authority.
            // A subsequent launch requires a fresh physical gesture below.
            context.escaped = true;
            context.paged_dock_menu && context.dock_popup == Some(DockPopup::Window)
        });
        // Any already-bound but not yet accepted popup intent is older than Esc.
        authority.pending.clear();
    }

    pub(crate) fn continue_launch_popup(&mut self, id: u64, origin: InputOrigin, next_order: u64) {
        let order = self.focus_choice_order();
        if let Some(context) =
            self.shell_input
                .popup_authority
                .contexts
                .iter_mut()
                .find(|context| {
                    context.id == id
                        && context.binding.origin == origin
                        && context.focus_order == order
                })
        {
            // This launch may fail with the popup still open. Keep only its
            // own grab context current; each next action needs fresh input.
            context.focus_order = next_order;
        }
    }
    pub(crate) fn validate_popup_context(
        &mut self,
        id: u64,
        origin: InputOrigin,
    ) -> Result<(), &'static str> {
        self.validate_popup_binding(id, origin, None)
    }

    fn validate_popup_binding(
        &mut self,
        id: u64,
        origin: InputOrigin,
        launch: Option<&GesturePermit>,
    ) -> Result<(), &'static str> {
        let order = self.focus_choice_order();
        let cancelled = self.window_menu_cancel_order();
        let authority = &mut self.shell_input.popup_authority;
        authority.contexts.retain(|c| {
            c.binding.role_alive() && c.binding.origin == origin && c.focus_order == order
        });
        let context = authority
            .contexts
            .iter()
            .find(|c| c.id == id)
            .ok_or("popup_context_unavailable")?;
        let root = context.binding.root.clone();
        let popup = context.binding.popup.clone();
        if context.escaped
            && !launch.is_some_and(|permit| {
                permit.press_order > cancelled && permit.surface == *popup.wl_surface()
            })
        {
            return Err("popup_context_unavailable");
        }
        // A resource may outlive server dismissal/ungrab. Check the actual
        // managed role and current grab root, without consulting a seat lock.
        let managed = matches!(self.popups.find_popup(popup.wl_surface()),
            Some(PopupKind::Xdg(ref current)) if current.xdg_popup() == popup.xdg_popup());
        let grabbed_root = self
            .popup_grab
            .as_ref()
            .filter(|grab| !grab.has_ended())
            .and_then(|grab| grab.current_grab())
            .and_then(|focus| self.popups.find_popup(focus.surface()))
            .and_then(|popup| find_popup_root_surface(&popup).ok());
        if !managed || grabbed_root.as_ref() != Some(root.wl_surface()) {
            return Err("popup_context_unavailable");
        }
        if !self.space.elements().any(|w| {
            self.is_shell(w)
                && w.toplevel()
                    .is_some_and(|t| t.xdg_toplevel() == root.xdg_toplevel())
        }) {
            return Err("popup_root_unavailable");
        }
        Ok(())
    }

    pub(crate) fn arm_pointer_menu(
        &mut self,
        id: u64,
        press: u64,
        origin: InputOrigin,
    ) -> Result<(), &'static str> {
        self.validate_popup_context(id, origin)?;
        self.shell_input.prune(Some(origin), &self.seat);
        let context = self
            .shell_input
            .popup_authority
            .contexts
            .iter()
            .find(|c| c.id == id)
            .ok_or("popup_context_unavailable")?;
        if !context
            .binding
            .manager
            .upgrade()
            .is_ok_and(|m| m.version() >= 5)
        {
            return Err("pointer_menu_required");
        }
        let receipt = self
            .shell_input
            .receipts
            .iter()
            .find(|r| r.id == press)
            .ok_or("receipt_unavailable")?;
        if receipt.origin != origin
            || receipt.surface != context.binding.parent
            || receipt.event.kind != InputKind::Button
            || receipt.event.code != 0x110
            || receipt.event.state != 1
            || receipt.gesture.entry_order() <= self.focus_choice_order()
            || receipt.gesture.entry_order() <= self.window_menu_cancel_order()
        {
            return Err("pointer_menu_press_mismatch");
        }
        let released = self
            .shell_input
            .gestures
            .inspect_press(receipt.gesture, Some(origin), Instant::now())
            .map_err(gesture_reason)?
            .released();
        match self
            .shell_input
            .popup_authority
            .released_outside(&context.binding, receipt.gesture)
        {
            Some(true) => return Err("pointer_menu_released_outside"),
            None if released => return Err("pointer_release_unavailable"),
            _ => {}
        }
        self.shell_input
            .gestures
            .reserve_menu_press(receipt.gesture, Some(origin), Instant::now())
            .map_err(gesture_reason)?;
        // Validation and reservation happened in this one exclusive dispatch.
        let context = self
            .shell_input
            .popup_authority
            .contexts
            .iter_mut()
            .find(|c| c.id == id)
            .unwrap();
        context.binding.trigger = Trigger::Input {
            kind: 6,
            press,
            release: 0,
        };
        Ok(())
    }

    pub(crate) fn inspect_pointer_menu_release(
        &mut self,
        id: u64,
        release: u64,
        origin: InputOrigin,
    ) -> Result<GesturePermit, &'static str> {
        self.validate_popup_context(id, origin)?;
        self.shell_input.prune(Some(origin), &self.seat);
        let context = self
            .shell_input
            .popup_authority
            .contexts
            .iter()
            .find(|c| c.id == id)
            .ok_or("popup_context_unavailable")?;
        let press_id = match context.binding.trigger {
            Trigger::Input {
                kind: 6,
                press,
                release: 0,
            } => press,
            _ => return Err("pointer_menu_required"),
        };
        let press = self
            .shell_input
            .receipts
            .iter()
            .find(|r| r.id == press_id)
            .ok_or("receipt_unavailable")?;
        let release = self
            .shell_input
            .receipts
            .iter()
            .find(|r| r.id == release)
            .ok_or("receipt_unavailable")?;
        if press.feed != release.feed
            || press.origin != origin
            || release.origin != origin
            || press.surface != context.binding.parent
            || release.surface != *context.binding.popup.wl_surface()
            || press.event.kind != InputKind::Button
            || release.event.kind != InputKind::Button
            || press.event.code != 0x110
            || release.event.code != 0x110
            || press.event.state != 1
            || release.event.state != 0
        {
            return Err("pointer_menu_release_mismatch");
        }
        let record = self
            .shell_input
            .gestures
            .inspect_menu_pair(press.gesture, release.gesture, Some(origin), Instant::now())
            .map_err(gesture_reason)?;
        Ok(GesturePermit {
            surface: release.surface.clone(),
            press: press.gesture,
            release: release.gesture,
            order: release.gesture.entry_order(),
            press_order: press.gesture.entry_order(),
            started: record.started(),
            menu_release: true,
        })
    }

    pub(crate) fn validate_launch_popup_surface(
        &mut self,
        id: u64,
        origin: InputOrigin,
        surface: &WlSurface,
        launch: Option<&GesturePermit>,
    ) -> Result<(), &'static str> {
        self.validate_popup_binding(id, origin, launch)?;
        if self
            .shell_input
            .popup_authority
            .contexts
            .iter()
            .any(|c| c.id == id && c.binding.popup.wl_surface() == surface)
        {
            Ok(())
        } else {
            Err("popup_surface_mismatch")
        }
    }

    pub(crate) fn validate_lock_popup(
        &mut self,
        id: u64,
        origin: InputOrigin,
        input: Option<&GesturePermit>,
        entry: LockEntry,
    ) -> Result<(), &'static str> {
        self.validate_popup_context(id, origin)?;
        let focus = self
            .seat
            .get_keyboard()
            .and_then(|seat| seat.current_focus());
        let authority = &self.shell_input.popup_authority;
        if authority.contexts.iter().any(|context| {
            let popup = context.binding.popup.wl_surface();
            context.id == id
                && input.is_none_or(|permit| {
                    permit.surface == *popup
                        && (permit.release.kind() != GestureKind::Button
                            || authority.primary_releases.iter().any(|release| {
                                release.edge == permit.release
                                    && release.surface_id == Some(popup.id())
                            }))
                })
                && focus
                    .as_ref()
                    .is_some_and(|target| target.surface() == popup)
                && self.space.elements().any(|window| {
                    let allowed = match entry {
                        LockEntry::MenuBar => self.is_menu_bar(window),
                        LockEntry::Launcher => self.is_dock(window),
                    };
                    allowed
                        && window.toplevel().is_some_and(|root| {
                            root.xdg_toplevel() == context.binding.root.xdg_toplevel()
                        })
                })
        }) {
            Ok(())
        } else {
            Err(match entry {
                LockEntry::MenuBar => "menu_bar_popup_required",
                LockEntry::Launcher => "launcher_popup_required",
            })
        }
    }

    pub(crate) fn identify_panel_popup(
        &mut self,
        peer: u64,
        pid: i32,
        request: &Value,
        command: &str,
    ) -> Result<(), &'static str> {
        if !self
            .shell_identity
            .current()
            .is_some_and(|identity| identity.peer_id == peer && identity.pid == pid)
        {
            return Err("shell_not_registered");
        }
        let id = crate::launch_intents::decimal(&request["popup_context"])?;
        let origin = self
            .capture_shell_input_origin()
            .ok_or("remote_input_not_active")?;
        let (root, _) = self
            .focused_dock_preview_popup(id, origin)
            .ok_or("popup_context_unavailable")?;
        let panel_search = command == "panel_search";
        if !self.space.elements().any(|window| {
            (if panel_search {
                self.is_menu_bar(window)
            } else {
                self.is_dock(window)
            }) && window
                .toplevel()
                .is_some_and(|top| top.xdg_toplevel() == root.xdg_toplevel())
        }) {
            return Err("dock_popup_unavailable");
        }
        let context = self
            .shell_input
            .popup_authority
            .contexts
            .iter_mut()
            .find(|context| context.id == id)
            .ok_or("popup_context_unavailable")?;
        if panel_search {
            // Search is not a Dock menu. It must not acquire Dock resize privileges.
            context.panel_search = true;
            return Ok(());
        }
        context.paged_dock_menu = command == "dock_window_menu" && request["paged"] == true;
        context.dock_popup = Some(match command {
            "dock_launcher" => DockPopup::Launcher,
            "dock_workspace_menu" => DockPopup::Workspace,
            "dock_window_menu" => DockPopup::Window,
            _ => return Err("dock_popup_unavailable"),
        });
        Ok(())
    }

    pub(crate) fn focused_dock_preview_popup(
        &self,
        id: u64,
        origin: InputOrigin,
    ) -> Option<(ToplevelSurface, PopupSurface)> {
        let context = self
            .shell_input
            .popup_authority
            .contexts
            .iter()
            .find(|context| {
                context.id == id
                    && context.binding.origin == origin
                    && context.focus_order == self.focus_choice_order()
                    && context.binding.role_alive()
                    && context.binding.parent_popup.is_none()
            })?;
        let popup = &context.binding.popup;
        let focus = self.seat.get_keyboard()?.current_focus()?;
        if focus.surface() != popup.wl_surface()
            || !matches!(self.popups.find_popup(popup.wl_surface()),
                Some(PopupKind::Xdg(ref current)) if current.xdg_popup() == popup.xdg_popup())
            || !self
                .popup_grab
                .as_ref()
                .is_some_and(|grab| !grab.has_ended())
        {
            return None;
        }
        Some((context.binding.root.clone(), popup.clone()))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hover_follows_only_the_same_menu_at_a_stationary_pointer() {
        let hover = MenuHover {
            context: 3,
            position: (574.0, 573.0).into(),
            origin: (434.0, 190.0).into(),
            time: 123,
        };
        let new_origin = (434.0, 298.0).into();
        assert!(hover.needs_update(3, hover.position, new_origin));
        assert!(!hover.needs_update(3, hover.position, hover.origin));
        assert!(!hover.needs_update(4, hover.position, new_origin));
        assert!(!hover.needs_update(3, (575.0, 573.0).into(), new_origin));
        let mut authority = PopupAuthority {
            hover: Some(hover),
            ..Default::default()
        };
        authority.revoke();
        assert!(authority.hover.is_none());
    }
}
