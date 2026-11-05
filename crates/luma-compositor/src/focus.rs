use crate::Luma;
use smithay::{
    backend::input::KeyState,
    desktop::{PopupKind, Window},
    input::{
        keyboard::{KeyboardTarget, KeysymHandle, ModifiersState},
        Seat,
    },
    reexports::wayland_server::protocol::wl_surface::WlSurface,
    utils::{IsAlive, Serial},
    wayland::seat::WaylandFocus,
    xwayland::X11Surface,
};
use std::borrow::Cow;

#[derive(Clone, Debug, PartialEq)]
pub enum KeyboardFocus {
    Wayland(WlSurface),
    X11(WlSurface, Box<X11Surface>),
}

impl KeyboardFocus {
    pub fn for_window(window: &Window) -> Option<Self> {
        if let Some(x11) = window.x11_surface() {
            Some(Self::X11(x11.wl_surface()?, Box::new(x11.clone())))
        } else {
            Some(Self::Wayland(window.toplevel()?.wl_surface().clone()))
        }
    }

    pub fn surface(&self) -> &WlSurface {
        match self {
            Self::Wayland(surface) | Self::X11(surface, _) => surface,
        }
    }
}

impl IsAlive for KeyboardFocus {
    fn alive(&self) -> bool {
        self.surface().alive()
    }
}

impl WaylandFocus for KeyboardFocus {
    fn wl_surface(&self) -> Option<Cow<'_, WlSurface>> {
        Some(Cow::Borrowed(self.surface()))
    }
}

impl From<PopupKind> for KeyboardFocus {
    fn from(popup: PopupKind) -> Self {
        Self::Wayland(popup.wl_surface().clone())
    }
}

impl From<KeyboardFocus> for WlSurface {
    fn from(focus: KeyboardFocus) -> Self {
        focus.surface().clone()
    }
}

impl KeyboardTarget<Luma> for KeyboardFocus {
    fn enter(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        keys: Vec<KeysymHandle<'_>>,
        serial: Serial,
    ) {
        data.ime_gate.focus_changed();
        match self {
            Self::Wayland(surface) => KeyboardTarget::enter(surface, seat, data, keys, serial),
            Self::X11(_, window) => KeyboardTarget::enter(&**window, seat, data, keys, serial),
        }
    }
    fn leave(&self, seat: &Seat<Luma>, data: &mut Luma, serial: Serial) {
        data.ime_gate.focus_changed();
        match self {
            Self::Wayland(surface) => KeyboardTarget::leave(surface, seat, data, serial),
            Self::X11(_, window) => KeyboardTarget::leave(&**window, seat, data, serial),
        }
    }
    fn key(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        key: KeysymHandle<'_>,
        state: KeyState,
        serial: Serial,
        time: u32,
    ) {
        match self {
            Self::Wayland(surface) => {
                KeyboardTarget::key(surface, seat, data, key, state, serial, time)
            }
            Self::X11(_, window) => {
                KeyboardTarget::key(&**window, seat, data, key, state, serial, time)
            }
        }
    }
    fn modifiers(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        modifiers: ModifiersState,
        serial: Serial,
    ) {
        match self {
            Self::Wayland(surface) => {
                KeyboardTarget::modifiers(surface, seat, data, modifiers, serial)
            }
            Self::X11(_, window) => {
                KeyboardTarget::modifiers(&**window, seat, data, modifiers, serial)
            }
        }
    }
}

impl Luma {
    pub fn refresh_keyboard_grab(&mut self) {
        use smithay::wayland::input_method::{InputMethodKeyboardGrab, InputMethodSeat};
        let Some(keyboard) = self.seat.get_keyboard() else {
            return;
        };
        let current_ime = keyboard
            .with_grab(|_, grab| grab.downcast_ref::<InputMethodKeyboardGrab>().cloned())
            .flatten();
        if let Some(ime) = current_ime.as_ref() {
            self.ime_keyboard_grab = Some(ime.clone());
        }
        if !self.seat.input_method().keyboard_grabbed() {
            self.ime_keyboard_grab = None;
        }
        if let Some(popup) = self.popup_grab.as_ref().filter(|p| !p.has_ended()) {
            if current_ime.is_some() || !keyboard.is_grabbed() {
                let serial = popup.serial();
                let grab = smithay::desktop::PopupKeyboardGrab::new(popup);
                keyboard.set_grab(self, grab, serial);
            }
        } else if !keyboard.is_grabbed() {
            if let Some(ime) = self.ime_keyboard_grab.clone() {
                keyboard.set_grab(self, ime, smithay::utils::SERIAL_COUNTER.next_serial());
            }
        }
    }

    pub fn cleanup_popup_grab(&mut self) {
        if !self
            .popup_grab
            .as_ref()
            .is_some_and(|grab| grab.has_ended())
        {
            return;
        }
        self.release_popup_grab();
    }

    pub fn release_popup_grab(&mut self) {
        let Some(grab) = self.popup_grab.take() else {
            return;
        };
        let serial = smithay::utils::SERIAL_COUNTER.next_serial();
        if let Some(pointer) = self.seat.get_pointer() {
            if pointer.has_grab(grab.serial()) {
                pointer.unset_grab(self, serial, self.start_time.elapsed().as_millis() as u32);
            }
        }
        if let Some(keyboard) = self.seat.get_keyboard() {
            if keyboard.has_grab(grab.serial()) {
                keyboard.unset_grab(self);
                keyboard.set_focus(self, grab.current_grab().filter(IsAlive::alive), serial);
            }
        }
    }

    pub fn update_activation(&mut self, focused: Option<&KeyboardFocus>) {
        use smithay::{desktop::find_popup_root_surface, wayland::compositor::get_parent};
        let root = focused.map(|focus| {
            let mut surface = focus.surface().clone();
            if let Some(popup) = self.popups.find_popup(&surface) {
                if let Ok(root) = find_popup_root_surface(&popup) {
                    surface = root;
                }
            }
            while let Some(parent) = get_parent(&surface) {
                surface = parent;
            }
            surface
        });
        self.active_window = self
            .space
            .elements()
            .find(|window| {
                window
                    .wl_surface()
                    .is_some_and(|surface| Some(&*surface) == root.as_ref())
            })
            .cloned();
        for window in self.space.elements() {
            window.set_activated(self.active_window.as_ref() == Some(window));
            if let Some(top) = window.toplevel() {
                top.send_pending_configure();
            }
        }
        self.needs_redraw = true;
    }

    pub fn handle_first_map(&mut self, window: &Window) {
        use smithay::backend::renderer::utils::with_renderer_surface_state;
        let Some(surface) = window.wl_surface() else {
            return;
        };
        if !with_renderer_surface_state(&surface, |state| state.buffer().is_some()).unwrap_or(false)
            || !self.mapped_windows.insert(window.clone())
        {
            return;
        }
        if self.is_shell(window) {
            self.layout_shell();
            return;
        }
        if window
            .x11_surface()
            .is_some_and(|x| x.is_override_redirect())
        {
            return;
        }
        let parent = if let Some(top) = window.toplevel() {
            let parent_surface = top.parent();
            parent_surface.and_then(|parent| {
                self.space
                    .elements()
                    .find(|w| w.wl_surface().is_some_and(|s| *s == parent))
                    .cloned()
            })
        } else {
            let parent_id = window.x11_surface().and_then(|x| x.is_transient_for());
            parent_id.and_then(|id| {
                self.space
                    .elements()
                    .find(|w| w.x11_surface().is_some_and(|x| x.window_id() == id))
                    .cloned()
            })
        };
        if let Some(parent) = parent {
            self.window_parents.insert(window.clone(), parent.clone());
            if let Some(parent_rect) = self.space.element_geometry(&parent) {
                let size = window.geometry().size;
                let location = parent_rect.loc
                    + smithay::utils::Point::from((
                        (parent_rect.size.w - size.w) / 2,
                        (parent_rect.size.h - size.h) / 2,
                    ));
                if let Some(x11) = window.x11_surface() {
                    let _ = x11.configure(smithay::utils::Rectangle::new(location, size));
                }
                self.space.map_element(window.clone(), location, false);
            }
            // A transient of an inactive app must not steal another app's focus.
            if self.active_window.as_ref() == Some(&parent) {
                self.activate(window);
            }
        } else {
            self.activate(window);
        }
    }

    pub fn remove_window(&mut self, window: &Window) {
        let was_active = self.active_window.as_ref() == Some(window);
        let parent = self.window_parents.remove(window);
        self.window_parents.retain(|_, p| p != window);
        self.space.unmap_elem(window);
        self.window_ids.remove(window);
        self.mapped_windows.remove(window);
        if was_active {
            let next = parent
                .filter(|p| self.space.element_location(p).is_some())
                .or_else(|| {
                    self.space
                        .elements()
                        .rfind(|w| {
                            !self.is_shell(w)
                                && !w.x11_surface().is_some_and(|x| x.is_override_redirect())
                        })
                        .cloned()
                });
            if let Some(next) = next {
                self.activate(&next);
            } else {
                self.seat.get_keyboard().unwrap().set_focus(
                    self,
                    None,
                    smithay::utils::SERIAL_COUNTER.next_serial(),
                );
            }
        }
        self.needs_redraw = true;
    }
}
