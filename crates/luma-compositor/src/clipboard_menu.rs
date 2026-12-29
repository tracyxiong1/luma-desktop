//! Dismiss a browser context menu whose sensitive clipboard offer has expired.

use std::time::{Duration, Instant};

use smithay::{
    desktop::{PopupKind, PopupManager},
    input::Seat,
    reexports::wayland_server::protocol::wl_surface::WlSurface,
    utils::Serial,
    wayland::{compositor::get_parent, shell::xdg::PopupSurface},
};

use crate::{
    focus::KeyboardFocus,
    protected_paste::{chromium_clipboard_window, sensitive_plain_clipboard},
    remote_input::InputSource,
    Luma,
};

const MENU_REQUEST_TIMEOUT: Duration = Duration::from_millis(750);

struct MenuRequest {
    root: WlSurface,
    generation: u64,
    input: InputSource,
    started: Instant,
}

#[derive(Default)]
pub(crate) struct ClipboardMenu {
    sensitive_generation: Option<u64>,
    request: Option<MenuRequest>,
    open: Option<(MenuRequest, PopupSurface)>,
}

impl ClipboardMenu {
    pub(crate) fn tracks_generation(&self, generation: u64) -> bool {
        self.sensitive_generation == Some(generation)
    }

    pub(crate) fn reset_input(&mut self) {
        self.request = None;
        self.open = None;
    }
}

impl Luma {
    pub(crate) fn observe_clipboard_menu_input(
        &mut self,
        seat: &Seat<Self>,
        surface: &WlSurface,
        serial: Serial,
        opens_menu: bool,
    ) {
        if seat != &self.seat
            || self.session_locked()
            || !self
                .clipboard_menu
                .tracks_generation(self.clipboard_generation)
        {
            return;
        }
        let Some(input) = self
            .shell_input_delivery
            .filter(|delivery| delivery.event.serial == u32::from(serial))
            .and_then(|delivery| delivery.origin)
            .map(|origin| origin.source)
            .filter(|source| Some(*source) == self.remote_input.input_source())
        else {
            return;
        };
        self.clipboard_menu.request = None;
        if !opens_menu {
            return;
        }
        let mut root = surface.clone();
        while let Some(parent) = get_parent(&root) {
            root = parent;
        }
        if !chromium_clipboard_window(&KeyboardFocus::Wayland(root.clone()))
            || self
                .clipboard_menu
                .open
                .as_ref()
                .is_some_and(|(request, popup)| request.root == root && popup.alive())
        {
            return;
        }
        self.clipboard_menu.request = Some(MenuRequest {
            root,
            generation: self.clipboard_generation,
            input,
            started: Instant::now(),
        });
    }

    pub(crate) fn track_clipboard_menu(&mut self, popup: &PopupSurface) {
        let Some(request) = self
            .clipboard_menu
            .request
            .take_if(|request| popup.get_parent_surface().as_ref() == Some(&request.root))
        else {
            return;
        };
        // An xdg_popup carries no menu role. Associate only the direct child
        // created in response to a recent context-menu gesture on this window.
        if request.started.elapsed() <= MENU_REQUEST_TIMEOUT
            && request.generation == self.clipboard_generation
            && Some(request.input) == self.remote_input.input_source()
        {
            self.clipboard_menu.open = Some((request, popup.clone()));
        }
    }

    pub(crate) fn forget_clipboard_menu(&mut self, popup: &PopupSurface) {
        self.clipboard_menu
            .open
            .take_if(|(_, tracked)| tracked.xdg_popup() == popup.xdg_popup());
    }

    pub(crate) fn clipboard_menu_selection_changed(&mut self, mimes: Option<&[String]>) {
        let clipboard_menu = std::mem::take(&mut self.clipboard_menu);
        self.clipboard_menu.sensitive_generation = mimes
            .filter(|mimes| sensitive_plain_clipboard(mimes))
            .map(|_| self.clipboard_generation + 1);
        let Some((request, popup)) = clipboard_menu.open.filter(|(request, popup)| {
            mimes.is_none()
                && request.generation == self.clipboard_generation
                && Some(request.input) == self.remote_input.input_source()
                && popup.alive()
        }) else {
            return;
        };
        let focused_root = self
            .seat
            .get_keyboard()
            .and_then(|keyboard| keyboard.current_focus())
            .and_then(|focus| self.window_for_keyboard_focus(&focus));
        if focused_root.is_some_and(|window| {
            window
                .toplevel()
                .is_some_and(|top| top.wl_surface() == &request.root)
        }) {
            let _ = PopupManager::dismiss_popup(&request.root, &PopupKind::Xdg(popup));
            self.needs_redraw = true;
        }
    }
}
