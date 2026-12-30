//! Wayland activation from a session launch or a fresh input delivered to an app.
use std::time::{Duration, Instant};

use smithay::{
    delegate_xdg_activation,
    desktop::Window,
    input::Seat,
    reexports::wayland_server::{backend::ClientId, protocol::wl_surface::WlSurface, Resource},
    utils::IsAlive,
    wayland::xdg_activation::{
        XdgActivationHandler, XdgActivationState, XdgActivationToken, XdgActivationTokenData,
    },
};

use crate::{
    focus::KeyboardFocus,
    shell_gestures::{EdgePhase, GestureEdge, GestureKind},
    shell_input::InputOrigin,
    Luma,
};

const CLIENT_INPUT_TTL: Duration = Duration::from_secs(5);

pub(crate) struct LaunchToken(pub u64);

#[derive(Clone, Copy, PartialEq, Eq)]
enum ShortcutModifier {
    Control,
    TerminalLogo,
}

struct ClientInput {
    window: Window,
    surface: WlSurface,
    client: ClientId,
    edge: GestureEdge<InputOrigin>,
    started: Instant,
    choice: u64,
    next_window_id: u64,
    pending_role: Option<u64>,
    press: u32,
    release: Option<u32>,
    modifier_press: Option<(u64, ShortcutModifier)>,
    modifier_release: Option<u32>,
    issued: bool,
}

struct ClientGrant {
    token: XdgActivationToken,
    source: Window,
    origin: InputOrigin,
    started: Instant,
    choice: u64,
    pending: Option<Window>,
    // A Terminal logo-key release can present only a new role of its own
    // Wayland client. The app ID merely identifies the shortcut convention.
    new_role: Option<(ClientId, u64)>,
}

#[derive(Default)]
pub(crate) struct ClientActivation {
    input: Option<ClientInput>,
    grant: Option<ClientGrant>,
}

impl Luma {
    pub(crate) fn note_client_activation_input(
        &mut self,
        surface: &WlSurface,
        client: ClientId,
        edge: GestureEdge<InputOrigin>,
        started: Instant,
        serial: u32,
    ) {
        if started.elapsed() >= CLIENT_INPUT_TTL || edge.entry_order() < self.focus_choice_order() {
            return;
        }
        let Some(window) = self.active_window.as_ref().filter(|w| !self.is_shell(w)) else {
            return;
        };
        if self
            .window_for_keyboard_focus(&KeyboardFocus::Wayland(surface.clone()))
            .as_ref()
            != Some(window)
        {
            return;
        }
        let choice = self.launch_intents.choice;
        match edge.phase() {
            EdgePhase::Press => {
                // GTK can dispatch a whole shortcut batch before processing
                // the press and use the last modifier release serial. Both
                // presses must have reached the same focused surface.
                let modifier_press = self
                    .client_activation
                    .input
                    .as_ref()
                    .filter(|prior| {
                        edge.kind() == GestureKind::Key
                            && prior.edge.kind() == GestureKind::Key
                            && prior.release.is_none()
                            && !prior.issued
                            && prior.choice == choice
                            && prior.client == client
                            && prior.surface == *surface
                            && prior.window == *window
                            && prior.edge.origin() == edge.origin()
                            && prior.edge.entry_order() < edge.entry_order()
                    })
                    .and_then(|prior| {
                        let adjacent =
                            prior.edge.entry_order().checked_add(1) == Some(edge.entry_order());
                        let wayland = window.x11_surface().is_none();
                        let modifier = match (prior.edge.code(), edge.code()) {
                            (29 | 97, key) if !matches!(key, 29 | 97) && (wayland || adjacent) => {
                                ShortcutModifier::Control
                            }
                            (125 | 126, 49)
                                if wayland
                                    && adjacent
                                    && KeyboardFocus::Wayland(surface.clone())
                                        .wayland_app_matches(|id| id == "org.luma.Terminal") =>
                            {
                                ShortcutModifier::TerminalLogo
                            }
                            _ => return None,
                        };
                        Some((prior.edge.id()?, modifier))
                    });
                self.client_activation.input = Some(ClientInput {
                    window: window.clone(),
                    surface: surface.clone(),
                    client,
                    edge,
                    started,
                    choice,
                    next_window_id: self.next_window_id,
                    pending_role: None,
                    press: serial,
                    release: None,
                    modifier_press,
                    modifier_release: None,
                    issued: false,
                });
            }
            EdgePhase::Release => {
                if let Some(input) = self.client_activation.input.as_mut().filter(|input| {
                    input.choice == choice && input.window == *window && input.surface == *surface
                }) {
                    if input.edge.id() == edge.id() {
                        input.release = Some(serial);
                        if edge.kind() == GestureKind::Button
                            && edge.code() == 0x110
                            && !input.issued
                            && input.edge.entry_order().checked_add(1) == Some(edge.entry_order())
                            && edge.entry_order() == self.shell_input.last_order()
                        {
                            let floor = input.next_window_id;
                            let started = input.started;
                            if let Some(origin) = edge.origin() {
                                self.remember_window_click(floor, origin, started);
                            }
                        }
                    } else if edge.id().is_some()
                        && edge.id() == input.modifier_press.map(|(id, _)| id)
                        && input.edge.origin() == edge.origin()
                        && input.client == client
                        && !input.issued
                        && input.started.elapsed() < Duration::from_millis(250)
                    {
                        // Reuse the primary key's single grant and deadline.
                        input.modifier_release = Some(serial);
                    }
                }
            }
            _ => {}
        }
    }

    // Some clients open a separate presenter or unparented file chooser
    // without an activation request. This is a single delivered gesture,
    // rechecked when the new window and its ownership are both ready.
    pub(crate) fn take_gesture_focus(&mut self, target: &Window) -> bool {
        let Some(input) = self.client_activation.input.as_ref() else {
            return false;
        };
        let x11 = input.window.x11_surface().is_some();
        let eligible = match (input.edge.kind(), input.edge.code()) {
            (GestureKind::Key, 63) => self.window_is_fullscreen(target), // F5
            (GestureKind::Button, 0x110) if x11 => self.window_is_fullscreen(target),
            (GestureKind::Key, 24) if x11 && input.modifier_press.is_some() => {
                target.x11_surface().is_some_and(|x| {
                    x.window_type() == Some(smithay::xwayland::xwm::WmWindowType::Dialog)
                })
            }
            _ => false,
        };
        if input.issued
            || !eligible
            || input.started.elapsed() >= Duration::from_secs(1)
            || input.edge.entry_order().checked_add(
                u64::from(input.release.is_some()) + u64::from(input.modifier_release.is_some()),
            ) != Some(self.shell_input.last_order())
            || input.edge.origin().is_none()
            || input.edge.origin() != self.capture_shell_input_origin()
            || input.choice != self.launch_intents.choice
            || self.active_window.as_ref() != Some(&input.window)
            || !self.popup_return_target_valid(&input.window)
            || KeyboardFocus::for_window(&input.window)
                .is_none_or(|focus| focus.surface() != &input.surface)
            || self
                .window_ids
                .get(target)
                .is_none_or(|id| *id < input.next_window_id)
            || !self.on_current_workspace(target)
        {
            return false;
        }
        if x11 {
            // All X11 clients use the same Wayland connection. Require
            // independent XRes admission and the same live launch or X client.
            if target
                .x11_surface()
                .is_none_or(|x| x.is_override_redirect())
                || self.verified_x11_owner_process(&input.window).is_none()
                || self.verified_x11_owner_process(target).is_none()
                || !self.trusted_transient_relation(target, &input.window)
            {
                return false;
            }
        } else if target
            .toplevel()
            .and_then(|top| top.wl_surface().client())
            .is_none_or(|client| client.id() != input.client)
        {
            return false;
        }
        // External apps can attach their first buffer before the owner
        // check completes. Reserve one role, then recheck the entire input
        // and workspace decision when its owner is admitted.
        let id = self.window_ids[target];
        if input.pending_role.is_some_and(|pending| pending != id) {
            return false;
        }
        if !self.window_workspace_admitted(target) {
            self.client_activation.input.as_mut().unwrap().pending_role = Some(id);
            return false;
        }
        self.client_activation.input.as_mut().unwrap().issued = true;
        self.note_focus_choice_without_receipt();
        true
    }

    pub(crate) fn resume_gesture_focus(&mut self, target: &Window) {
        if self.client_activation.input.as_ref().is_some_and(|input| {
            // X11 can request fullscreen after its first buffer, and
            // its independent XRes check may finish after either event.
            input.window.x11_surface().is_some() && target.x11_surface().is_some()
                || input
                    .pending_role
                    .is_some_and(|id| self.window_ids.get(target) == Some(&id))
        }) && self.mapped_windows.contains(target)
            && self.window_has_buffer(target)
            && self.window_store.parent(target).is_none()
            && !self.minimized_windows.contains_key(target)
            && self.take_gesture_focus(target)
        {
            self.activate(target);
        }
    }

    pub(crate) fn revoke_client_activation(&mut self) {
        self.client_activation.input = None;
        self.clear_client_activation_grant("revoked");
    }

    // Trace input age and window IDs only. Never log the bearer token.
    fn trace_client_activation(&self, grant: &ClientGrant, stage: &'static str) {
        tracing::debug!(
            source = ?self.window_ids.get(&grant.source),
            target = ?grant.pending.as_ref().and_then(|window| self.window_ids.get(window)),
            choice = grant.choice,
            age_ms = grant.started.elapsed().as_millis() as u64,
            "client activation {stage}"
        );
    }

    fn clear_client_activation_grant(&mut self, reason: &'static str) {
        if let Some(grant) = self.client_activation.grant.take() {
            self.trace_client_activation(&grant, reason);
            self.xdg_activation_state.remove_token(&grant.token);
        }
    }

    pub(crate) fn refresh_client_activation(&mut self) {
        let Some(grant) = self.client_activation.grant.as_ref() else {
            return;
        };
        let reason = if self.capture_shell_input_origin() != Some(grant.origin) {
            Some("origin-changed")
        } else if self.launch_intents.choice != grant.choice {
            Some("choice-changed")
        } else if grant.started.elapsed() >= CLIENT_INPUT_TTL {
            Some("expired")
        } else if self.active_window.as_ref() != Some(&grant.source) {
            Some("focus-changed")
        } else if !self.popup_return_target_valid(&grant.source) {
            Some("source-invalid")
        } else {
            None
        };
        if let Some(reason) = reason {
            self.clear_client_activation_grant(reason);
            return;
        }
        let Some(window) = grant.pending.as_ref() else {
            return;
        };
        if !window.alive() || !self.window_ids.contains_key(window) {
            self.clear_client_activation_grant("target-invalid");
            return;
        }
        // Finish only after the exact Wayland role can take focus. Entering
        // the workspace clears the source seat and invalidates its grants.
        if !self.mapped_windows.contains(window)
            || !self.window_workspace_admitted(window)
            || !self.window_has_buffer(window)
            || self.retained_geometry(window).is_none()
            || self.group_is_restoring(window)
        {
            return;
        }
        let window = window.clone();
        self.clear_client_activation_grant("consumed");
        if self.enter_window_workspace(&window) {
            self.note_focus_choice_without_receipt();
            self.claim_window_workspace(&window);
            self.activate(&window);
            tracing::debug!(target = ?self.window_ids.get(&window), "client activation entered");
        } else {
            tracing::debug!(target = ?self.window_ids.get(&window), "client activation workspace-denied");
        }
    }

    fn request_client_activation(&mut self, token: XdgActivationToken, surface: &WlSurface) {
        self.refresh_client_activation();
        if !self
            .client_activation
            .grant
            .as_ref()
            .is_some_and(|grant| grant.token == token && grant.pending.is_none())
        {
            return;
        };
        let Some(window) = self
            .window_ids
            .keys()
            .find(|window| {
                window
                    .toplevel()
                    .is_some_and(|top| top.wl_surface() == surface)
            })
            .cloned()
        else {
            return;
        };
        let grant = self.client_activation.grant.as_ref().unwrap();
        if self.is_shell(&window)
            || grant.new_role.as_ref().is_some_and(|(client, floor)| {
                surface.client().is_none_or(|target| target.id() != *client)
                    || self.window_ids[&window] < *floor
            })
        {
            return;
        }
        let grant = self.client_activation.grant.as_mut().unwrap();
        grant.pending = Some(window);
        self.trace_client_activation(self.client_activation.grant.as_ref().unwrap(), "requested");
        self.xdg_activation_state.remove_token(&token);
        self.refresh_client_activation();
    }
}

impl XdgActivationHandler for Luma {
    fn activation_state(&mut self) -> &mut XdgActivationState {
        &mut self.xdg_activation_state
    }

    fn token_created(&mut self, token: XdgActivationToken, data: XdgActivationTokenData) -> bool {
        let (Some((serial, seat)), Some(client), Some(origin), Some(input)) = (
            data.serial,
            data.client_id,
            self.capture_shell_input_origin(),
            self.client_activation.input.as_ref(),
        ) else {
            return false;
        };
        if Seat::from_resource(&seat).as_ref() != Some(&self.seat)
            || input.window.x11_surface().is_some()
            || seat.client().is_none_or(|owner| owner.id() != client)
            || input.client != client
            || input.issued
            || input.edge.origin() != Some(origin)
            || input.choice != self.launch_intents.choice
            || input.started.elapsed() >= CLIENT_INPUT_TTL
            || (input.press != u32::from(serial)
                && input.release != Some(serial.into())
                && input.modifier_release != Some(serial.into()))
            || self.active_window.as_ref() != Some(&input.window)
            || !self.popup_return_target_valid(&input.window)
            || data.surface.as_ref().is_some_and(|surface| {
                surface != &input.surface
                    && input
                        .window
                        .toplevel()
                        .is_none_or(|top| top.wl_surface() != surface)
            })
        {
            return false;
        }

        let mut new_role = None;
        if input.modifier_release == Some(serial.into())
            && matches!(
                input.modifier_press,
                Some((_, ShortcutModifier::TerminalLogo))
            )
        {
            // Reject any intervening host input, including a key filtered
            // before client delivery. Both release orders share one grant.
            if input
                .edge
                .entry_order()
                .checked_add(1 + u64::from(input.release.is_some()))
                != Some(self.shell_input.last_order())
            {
                return false;
            }
            new_role = Some((client, input.next_window_id));
        }
        let grant = ClientGrant {
            token,
            source: input.window.clone(),
            origin,
            started: input.started,
            choice: input.choice,
            pending: None,
            new_role,
        };
        self.trace_client_activation(&grant, "issued");
        self.cancel_window_click();
        self.client_activation.input.as_mut().unwrap().issued = true;
        if let Some(previous) = self.client_activation.grant.replace(grant) {
            self.trace_client_activation(&previous, "superseded");
            self.xdg_activation_state.remove_token(&previous.token);
        }
        true
    }

    fn request_activation(
        &mut self,
        token: XdgActivationToken,
        data: XdgActivationTokenData,
        surface: WlSurface,
    ) {
        if let Some(launch) = data.user_data.get::<LaunchToken>() {
            if self.request_launch_activation(launch.0, &surface) {
                self.xdg_activation_state.remove_token(&token);
            }
        } else {
            self.request_client_activation(token, &surface);
        }
    }
}

delegate_xdg_activation!(Luma);
