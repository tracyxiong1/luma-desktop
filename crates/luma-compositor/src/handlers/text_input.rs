//! Native text-input-v3 and the authenticated session input method.
use crate::Luma;
use smithay::{
    delegate_text_input_manager, delegate_virtual_keyboard_manager,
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
    fn new_popup(&mut self, surface: PopupSurface) {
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
        let Some(window) = self
            .space
            .elements()
            .find(|window| window.wl_surface().as_deref() == Some(&parent.surface))
        else {
            return;
        };
        let Some(location) = self.space.element_location(window) else {
            return;
        };
        let Some(output) = self
            .space
            .outputs()
            .find_map(|output| self.space.output_geometry(output))
        else {
            return;
        };
        // Text-input rectangles use parent surface coordinates (including CSD),
        // whereas Space locations refer to the window geometry, excluding CSD.
        let origin = location - window.geometry().loc;
        let cursor = popup.text_input_rectangle();
        let size = bbox_from_surface_tree(popup.wl_surface(), (0, 0)).size;
        let x = (origin.x + cursor.loc.x).clamp(
            output.loc.x,
            (output.loc.x + output.size.w - size.w).max(output.loc.x),
        );
        let mut y = origin.y + cursor.loc.y + cursor.size.h;
        if y + size.h > output.loc.y + output.size.h {
            y = origin.y + cursor.loc.y - size.h;
        }
        y = y.clamp(
            output.loc.y,
            (output.loc.y + output.size.h - size.h).max(output.loc.y),
        );
        popup.set_location((x - origin.x, y - origin.y).into());
    }
}

delegate_text_input_manager!(Luma);
delegate_virtual_keyboard_manager!(Luma);

// Delegate normal protocol work to Smithay, but clear preedit before its
// destroyed callback sends leave and forgets the active text-input instance.
use smithay::reexports::{
    wayland_protocols_misc::zwp_input_method_v2::server::{
        zwp_input_method_keyboard_grab_v2::ZwpInputMethodKeyboardGrabV2,
        zwp_input_method_manager_v2::{self, ZwpInputMethodManagerV2},
        zwp_input_method_v2::{self, ZwpInputMethodV2},
        zwp_input_popup_surface_v2::ZwpInputPopupSurfaceV2,
    },
    wayland_server::{
        backend::ClientId, delegate_dispatch, delegate_global_dispatch, Client, DataInit, Dispatch,
    },
};
use smithay::wayland::{
    input_method::{
        InputMethodKeyboardUserData, InputMethodManagerGlobalData, InputMethodPopupSurfaceUserData,
        InputMethodUserData,
    },
    text_input::TextInputHandle,
};

delegate_global_dispatch!(Luma: [ZwpInputMethodManagerV2: InputMethodManagerGlobalData] => InputMethodManagerState);
delegate_dispatch!(Luma: [ZwpInputMethodKeyboardGrabV2: InputMethodKeyboardUserData<Self>] => InputMethodManagerState);
delegate_dispatch!(Luma: [ZwpInputPopupSurfaceV2: InputMethodPopupSurfaceUserData] => InputMethodManagerState);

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
        let connected = matches!(
            &request,
            zwp_input_method_manager_v2::Request::GetInputMethod { .. }
        );
        <InputMethodManagerState as Dispatch<ZwpInputMethodManagerV2, (), Self>>::request(
            state, client, resource, request, data, display, init,
        );
        if connected {
            state.ime_gate.ime_epoch += 1;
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
        let grabbed = matches!(&request, zwp_input_method_v2::Request::GrabKeyboard { .. });
        <InputMethodManagerState as Dispatch<ZwpInputMethodV2, InputMethodUserData<Self>, Self>>::request(
            state, client, resource, request, data, display, init);
        if grabbed {
            state.ime_gate.grab_generation += 1;
        }
    }

    fn destroyed(
        state: &mut Self,
        client: ClientId,
        resource: &ZwpInputMethodV2,
        data: &InputMethodUserData<Self>,
    ) {
        state.input_method_connected = false;
        state.ime_gate.ime_epoch += 1;
        if let Some(text_input) = state.seat.user_data().get::<TextInputHandle>() {
            text_input.with_active_text_input(|input, _| input.preedit_string(None, 0, 0));
            text_input.done(false);
        }
        <InputMethodManagerState as Dispatch<ZwpInputMethodV2, InputMethodUserData<Self>, Self>>::destroyed(
            state, client, resource, data);
        state.needs_redraw = true;
    }
}
