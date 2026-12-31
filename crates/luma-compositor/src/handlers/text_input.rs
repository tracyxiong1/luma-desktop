//! Native text-input-v3 and the authenticated session input method.
use crate::Luma;
use smithay::{
    desktop::{utils::bbox_from_surface_tree, PopupKind, PopupManager},
    reexports::wayland_server::{protocol::wl_surface::WlSurface, DisplayHandle},
    utils::{Logical, Rectangle},
    wayland::{
        input_method::{InputMethodHandler, InputMethodManagerState, PopupSurface},
        seat::WaylandFocus,
        text_input::TextInputManagerState,
        virtual_keyboard::VirtualKeyboardManagerState,
    },
};
use std::sync::{
    atomic::{AtomicI32, Ordering},
    Arc,
};

pub fn init(display: &DisplayHandle, authorized_pid: Arc<AtomicI32>) {
    TextInputManagerState::new::<Luma>(display);
    let pid = authorized_pid.clone();
    InputMethodManagerState::new::<Luma, _>(display, move |client| {
        let expected = pid.load(Ordering::Relaxed);
        // The backend is locked during global visibility checks. Use credentials
        // captured at accept time rather than re-entering the backend here.
        expected != 0
            && client
                .get_data::<crate::state::ClientState>()
                .and_then(|data| data.pid)
                == Some(expected)
    });
    VirtualKeyboardManagerState::new::<Luma, _>(display, move |client| {
        let expected = authorized_pid.load(Ordering::Relaxed);
        expected != 0
            && client
                .get_data::<crate::state::ClientState>()
                .and_then(|data| data.pid)
                == Some(expected)
    });
}

impl InputMethodHandler for Luma {
    fn new_popup(&mut self, mut surface: PopupSurface) {
        // A focused client can request a popup before enabling any field.
        // Smithay holds its input-method lock here. Consult only text-input.
        let (Some((owner, rect)), Some(parent), Some(handle)) = (
            &self.ime_gate.popup_caret,
            surface.get_parent(),
            self.seat.user_data().get::<TextInputHandle>(),
        ) else {
            return;
        };
        let mut active = false;
        handle.with_active_text_input(|input, focus| {
            active = &input.id() == owner && focus == &parent.surface;
        });
        if !active || !surface.alive() {
            return;
        }
        surface.set_text_input_rectangle(rect.loc.x, rect.loc.y, rect.size.w, rect.size.h);
        self.position_input_popup(&surface);
        if let Err(error) = self.popups.track_popup(PopupKind::from(surface)) {
            tracing::warn!(%error, "input method popup tracking failed");
        }
        self.needs_redraw = true;
    }

    fn dismiss_popup(&mut self, surface: PopupSurface) {
        if let Some(parent) = surface.get_parent().map(|p| p.surface.clone()) {
            let _ = PopupManager::dismiss_popup(&parent, &PopupKind::from(surface));
        }
        self.needs_redraw = true;
    }

    fn popup_repositioned(&mut self, surface: PopupSurface) {
        self.position_input_popup(&surface);
        self.needs_redraw = true;
    }

    fn parent_geometry(&self, parent: &WlSurface) -> Rectangle<i32, Logical> {
        self.space
            .elements()
            .find(|w| w.wl_surface().as_deref() == Some(parent))
            .map(|w| w.geometry())
            .unwrap_or_default()
    }
}

impl Luma {
    pub(crate) fn clear_focused_preedit(&self) {
        if let Some(text_input) = self.seat.user_data().get::<TextInputHandle>() {
            text_input.with_active_text_input(|input, _| input.preedit_string(None, 0, 0));
            text_input.done(false);
        }
    }

    pub fn refresh_input_popups(&mut self) {
        // Window moves and output scale changes need not cause a new IME commit.
        let popups: Vec<_> = self
            .space
            .elements()
            .filter_map(|w| w.wl_surface())
            .flat_map(|surface| PopupManager::popups_for_surface(&surface))
            .filter_map(|(popup, _)| match popup {
                PopupKind::InputMethod(popup) => Some(popup),
                _ => None,
            })
            .collect();
        for popup in popups {
            let old = popup.location();
            self.position_input_popup(&popup);
            self.needs_redraw |= popup.location() != old;
        }
    }

    pub fn position_input_popup(&self, popup: &PopupSurface) {
        let Some(parent) = popup.get_parent() else {
            return;
        };
        // Launcher text input belongs to a nested xdg popup. Its cursor
        // rectangle is relative to that surface, not the Shell toplevel.
        let shell = self
            .active_shell_popup()
            .filter(|(_, active)| *active == &parent.surface);
        let root = shell.map_or(&parent.surface, |(root, _)| root);
        let Some(window) = self
            .space
            .elements()
            .find(|window| window.wl_surface().as_deref() == Some(root))
        else {
            return;
        };
        let Some(location) = self.space.element_location(window) else {
            return;
        };
        let Some(output) = self.window_output_rect(window) else {
            return;
        };
        // Text-input rectangles use parent surface coordinates (including CSD),
        // whereas Space locations refer to the window geometry, excluding CSD.
        let geometry = window.geometry();
        let origin = if let Some((_, active)) = shell {
            let Some((panel, offset)) = PopupManager::popups_for_surface(root)
                .find(|(panel, _)| panel.wl_surface() == active)
            else {
                return;
            };
            location + offset - panel.geometry().loc
        } else {
            location - geometry.loc
        };
        let cursor = popup.text_input_rectangle();
        let caret = origin + cursor.loc;
        let bounds = if let Some(fit) = self.presentation_fit(window) {
            // Projected windows render their candidate inside the same clip.
            fit.source_bounds()
        } else if let Some(fullscreen) = self.fullscreen_ancestor(window) {
            self.window_output_rect(fullscreen).unwrap_or(output)
        } else if !output.contains(caret) && Rectangle::new(location, geometry.size).contains(caret)
        {
            // An ordinary window can span outputs, for example during a move.
            self.output_at(caret.to_f64())
                .and_then(|output| self.space.output_geometry(output))
                .unwrap_or(output)
        } else {
            output
        };
        let size = bbox_from_surface_tree(popup.wl_surface(), (0, 0)).size;
        let x = caret.x.clamp(
            bounds.loc.x,
            (bounds.loc.x + bounds.size.w - size.w).max(bounds.loc.x),
        );
        // The Shell's wide search field surrounds its text line with
        // 12px of padding. Leave another 4px clear of the focus ring.
        // Ordinary editors keep candidates adjacent to the text line.
        let gap = if shell.is_some() { 16 } else { 0 };
        let mut y = caret.y + cursor.size.h + gap;
        if y + size.h > bounds.loc.y + bounds.size.h {
            y = caret.y - size.h - gap;
        }
        y = y.clamp(
            bounds.loc.y,
            (bounds.loc.y + bounds.size.h - size.h).max(bounds.loc.y),
        );
        popup.set_location((x - origin.x, y - origin.y).into());
    }
}

// Delegate normal protocol work to Smithay, but clear preedit before its
// destroyed callback sends leave and forgets the active text-input instance.
use smithay::reexports::{
    wayland_protocols::wp::text_input::zv3::server::{
        zwp_text_input_manager_v3::ZwpTextInputManagerV3,
        zwp_text_input_v3::{self, ZwpTextInputV3},
    },
    wayland_protocols_misc::zwp_input_method_v2::server::{
        zwp_input_method_keyboard_grab_v2::ZwpInputMethodKeyboardGrabV2,
        zwp_input_method_manager_v2::{self, ZwpInputMethodManagerV2},
        zwp_input_method_v2::{self, ZwpInputMethodV2},
        zwp_input_popup_surface_v2::ZwpInputPopupSurfaceV2,
    },
    wayland_protocols_misc::zwp_virtual_keyboard_v1::server::{
        zwp_virtual_keyboard_manager_v1::ZwpVirtualKeyboardManagerV1,
        zwp_virtual_keyboard_v1::{self, ZwpVirtualKeyboardV1},
    },
    wayland_server::{
        backend::ClientId, delegate_dispatch, delegate_global_dispatch, Client, DataInit, Dispatch,
        Resource,
    },
};
use smithay::wayland::{
    input_method::{
        InputMethodKeyboardUserData, InputMethodManagerGlobalData, InputMethodPopupSurfaceUserData,
        InputMethodUserData,
    },
    text_input::{TextInputHandle, TextInputUserData},
    virtual_keyboard::{VirtualKeyboardManagerGlobalData, VirtualKeyboardUserData},
};

delegate_global_dispatch!(Luma: [ZwpVirtualKeyboardManagerV1: VirtualKeyboardManagerGlobalData] => VirtualKeyboardManagerState);
delegate_dispatch!(Luma: [ZwpVirtualKeyboardManagerV1: ()] => VirtualKeyboardManagerState);

impl Dispatch<ZwpVirtualKeyboardV1, VirtualKeyboardUserData<Luma>> for Luma {
    fn request(
        state: &mut Self,
        client: &Client,
        resource: &ZwpVirtualKeyboardV1,
        request: zwp_virtual_keyboard_v1::Request,
        data: &VirtualKeyboardUserData<Self>,
        display: &DisplayHandle,
        init: &mut DataInit<'_, Self>,
    ) {
        let key = match &request {
            zwp_virtual_keyboard_v1::Request::Key { time, key, state } => {
                Some((*time, *key, *state))
            }
            _ => None,
        };
        if key.is_some() || matches!(&request, zwp_virtual_keyboard_v1::Request::Modifiers { .. }) {
            let current_ime = client
                .get_data::<crate::state::ClientState>()
                .and_then(|data| data.pid)
                == Some(state.input_method_pid.load(Ordering::Relaxed));
            let allowed = state.allow_ime_virtual_input(current_ime, key);
            state.begin_window_key_reply(allowed, key.map(|(time, _, _)| time));
            // Still process modifier masks internally, including releases.
            // Dropping the entire request would preserve stale virtual mods
            // that could be sent with a later keymap after the new grab.
            data.set_forwarding_blocked(!allowed);
        }
        <VirtualKeyboardManagerState as Dispatch<
            ZwpVirtualKeyboardV1,
            VirtualKeyboardUserData<Self>,
            Self,
        >>::request(state, client, resource, request, data, display, init);
        state.ime_gate.reply_time = None;
    }

    fn destroyed(
        state: &mut Self,
        client: ClientId,
        resource: &ZwpVirtualKeyboardV1,
        data: &VirtualKeyboardUserData<Self>,
    ) {
        <VirtualKeyboardManagerState as Dispatch<
            ZwpVirtualKeyboardV1,
            VirtualKeyboardUserData<Self>,
            Self,
        >>::destroyed(state, client, resource, data);
    }
}

delegate_global_dispatch!(Luma: [ZwpTextInputManagerV3: ()] => TextInputManagerState);
delegate_dispatch!(Luma: [ZwpTextInputManagerV3: ()] => TextInputManagerState);

impl Dispatch<ZwpTextInputV3, TextInputUserData> for Luma {
    fn request(
        state: &mut Self,
        client: &Client,
        resource: &ZwpTextInputV3,
        request: zwp_text_input_v3::Request,
        data: &TextInputUserData,
        display: &DisplayHandle,
        init: &mut DataInit<'_, Self>,
    ) {
        use zwp_text_input_v3::Request;
        // The focused client can own several distinct text-input objects.
        let id = resource.id();
        let focused = state.input_method_connected
            && state
                .seat
                .user_data()
                .get::<TextInputHandle>()
                .and_then(TextInputHandle::focus)
                .is_some_and(|surface| surface.is_alive() && surface.id().same_client_as(&id));
        let observe = focused;
        if observe {
            state
                .remote_text_input
                .observe_context(id.clone(), &request);
        }
        if !matches!(request, Request::Commit | Request::Destroy) {
            if focused {
                state
                    .ime_gate
                    .pending_text_input
                    .entry(id)
                    .or_default()
                    .update(request);
            }
            return;
        }
        let committing = matches!(request, Request::Commit);
        let updates = state.ime_gate.pending_text_input.remove(&id);
        let mut enabling = false;
        let mut previous_caret = None;
        if let Some(mut field) = updates.filter(|_| committing && focused) {
            if field.changes_field() {
                state.ime_gate.field_changed(&id);
            }
            enabling = field.enabling();
            // new_popup can run synchronously inside Commit. Roll back if
            // another text-input owns this field and the commit is ignored.
            if let Some(rect) = field.prepare_popup() {
                previous_caret = Some(state.ime_gate.popup_caret.replace((id.clone(), rect)));
            }
            for update in field.into_updates() {
                <TextInputManagerState as Dispatch<ZwpTextInputV3, TextInputUserData, Self>>::request(
                    state, client, resource, update, data, display, init,
                );
            }
        }
        // Even an empty or unfocused commit advances the client's serial.
        <TextInputManagerState as Dispatch<ZwpTextInputV3, TextInputUserData, Self>>::request(
            state, client, resource, request, data, display, init,
        );
        if committing && (observe || enabling || previous_caret.is_some()) {
            let mut active = false;
            if let Some(handle) = state.seat.user_data().get::<TextInputHandle>() {
                handle.with_active_text_input(|input, _| active = input == resource);
            }
            if !active {
                if let Some(previous) = previous_caret {
                    state.ime_gate.popup_caret = previous;
                }
            }
            if observe {
                state.remote_text_input.finish_context(id, active);
            }
            if enabling && active {
                state.ime_gate.required_grab_generation = state
                    .ime_gate
                    .required_grab_generation
                    .max(state.ime_gate.grab_generation)
                    + 1;
            }
        }
    }

    fn destroyed(
        state: &mut Self,
        client: ClientId,
        resource: &ZwpTextInputV3,
        data: &TextInputUserData,
    ) {
        state.ime_gate.field_changed(&resource.id());
        state.ime_gate.pending_text_input.remove(&resource.id());
        state.remote_text_input.destroyed(&resource.id());
        <TextInputManagerState as Dispatch<ZwpTextInputV3, TextInputUserData, Self>>::destroyed(
            state, client, resource, data,
        );
    }
}

delegate_global_dispatch!(Luma: [ZwpInputMethodManagerV2: InputMethodManagerGlobalData] => InputMethodManagerState);
mod children;
delegate_dispatch!(Luma: [ZwpInputMethodKeyboardGrabV2: InputMethodKeyboardUserData<Self>] => children::MethodChild);
delegate_dispatch!(Luma: [ZwpInputPopupSurfaceV2: InputMethodPopupSurfaceUserData] => children::MethodChild);

// An unavailable method can already have requests in flight. Initialize
// their object IDs, but never assign a surface role or install a grab.
struct UnavailableMethod;
struct InertChild(smithay::reexports::wayland_server::backend::ObjectId);

impl Dispatch<ZwpInputMethodV2, UnavailableMethod> for Luma {
    fn request(
        state: &mut Self,
        client: &Client,
        method: &ZwpInputMethodV2,
        request: zwp_input_method_v2::Request,
        _: &UnavailableMethod,
        display: &DisplayHandle,
        init: &mut DataInit<'_, Self>,
    ) {
        use zwp_input_method_v2::Request;
        match request {
            Request::GetInputPopupSurface { id, .. } => {
                init.init(id, InertChild(method.id()));
            }
            Request::GrabKeyboard { keyboard } => {
                init.init(keyboard, InertChild(method.id()));
            }
            Request::Destroy => children::retire_children(state, client, method, display),
            _ => {}
        }
    }
}

// Both children have only a destructor. Neither owns any active seat state.
impl<I: Resource> Dispatch<I, InertChild> for Luma {
    fn request(
        _: &mut Self,
        _: &Client,
        _: &I,
        _: I::Request,
        _: &InertChild,
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
    }
}

impl Dispatch<ZwpInputMethodManagerV2, ()> for Luma {
    fn request(
        state: &mut Self,
        client: &Client,
        resource: &ZwpInputMethodManagerV2,
        request: zwp_input_method_manager_v2::Request,
        data: &(),
        display: &DisplayHandle,
        init: &mut DataInit<'_, Self>,
    ) {
        // Luma advertises one seat. A second method on that seat must
        // receive unavailable without resetting the active field or serial.
        if state.input_method_connected {
            if let zwp_input_method_manager_v2::Request::GetInputMethod { input_method, .. } =
                request
            {
                init.init(input_method, UnavailableMethod).unavailable();
                return;
            }
        }
        let connected = matches!(
            &request,
            zwp_input_method_manager_v2::Request::GetInputMethod { .. }
        );
        <InputMethodManagerState as Dispatch<ZwpInputMethodManagerV2, (), Self>>::request(
            state, client, resource, request, data, display, init,
        );
        if connected {
            state.remote_text_input.reset();
            state.ime_gate.reset_click();
            state.ime_gate.ime_epoch += 1;
            state.ime_gate.required_grab_generation = state.ime_gate.grab_generation;
            state.ime_gate.clear_text_fields();
            state.input_method_connected = true;
        }
    }
}

impl Dispatch<ZwpInputMethodV2, InputMethodUserData<Luma>> for Luma {
    fn request(
        state: &mut Self,
        client: &Client,
        resource: &ZwpInputMethodV2,
        request: zwp_input_method_v2::Request,
        data: &InputMethodUserData<Self>,
        display: &DisplayHandle,
        init: &mut DataInit<'_, Self>,
    ) {
        if matches!(&request, zwp_input_method_v2::Request::Destroy) {
            children::retire_children(state, client, resource, display);
        }
        let grabbed = matches!(&request, zwp_input_method_v2::Request::GrabKeyboard { .. });
        if matches!(
            &request,
            zwp_input_method_v2::Request::CommitString { .. }
                | zwp_input_method_v2::Request::SetPreeditString { .. }
                | zwp_input_method_v2::Request::DeleteSurroundingText { .. }
                | zwp_input_method_v2::Request::Commit { .. }
        ) {
            let current_ime = client
                .get_data::<crate::state::ClientState>()
                .and_then(|data| data.pid)
                == Some(state.input_method_pid.load(Ordering::Relaxed));
            if !state.allow_ime_text_input(current_ime) {
                return;
            }
            if matches!(
                &request,
                zwp_input_method_v2::Request::CommitString { .. }
                    | zwp_input_method_v2::Request::DeleteSurroundingText { .. }
            ) {
                state.cancel_pending_protected_paste();
            }
            {
                match &request {
                    zwp_input_method_v2::Request::SetPreeditString { text, .. } => {
                        state.remote_text_input.native_edit(Some(!text.is_empty()));
                    }
                    zwp_input_method_v2::Request::CommitString { .. }
                    | zwp_input_method_v2::Request::DeleteSurroundingText { .. } => {
                        state.remote_text_input.native_edit(None);
                    }
                    zwp_input_method_v2::Request::Commit { .. } => {
                        state.remote_text_input.native_done()
                    }
                    _ => {}
                }
            }
        }
        <InputMethodManagerState as Dispatch<ZwpInputMethodV2, InputMethodUserData<Self>, Self>>::request(
            state, client, resource, request, data, display, init);
        if grabbed {
            state.ime_gate.new_keyboard_grab();
            if !state.remote_input.allows_input() {
                state.refresh_keyboard_grab();
            }
        }
    }

    fn destroyed(
        state: &mut Self,
        client: ClientId,
        resource: &ZwpInputMethodV2,
        data: &InputMethodUserData<Self>,
    ) {
        state.input_method_connected = false;
        state.remote_text_input.reset();
        state.ime_gate.reset_click();
        state.ime_gate.ime_epoch += 1;
        state.ime_gate.required_grab_generation = state.ime_gate.grab_generation;
        state.ime_gate.clear_text_fields();
        state.clear_focused_preedit();
        <InputMethodManagerState as Dispatch<ZwpInputMethodV2, InputMethodUserData<Self>, Self>>::destroyed(
            state, client, resource, data);
        state.needs_redraw = true;
    }
}
