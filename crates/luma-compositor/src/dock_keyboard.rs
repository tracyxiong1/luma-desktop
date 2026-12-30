//! A trusted host shortcut lends keyboard focus to the real Shell surface.
//!
//! The return intent never becomes a client token or a snapshot-driven focus
//! command. Popup navigation retains the same origin and actual resources.
use crate::{focus::KeyboardFocus, ime_gate::KeyEvent, shell_input::InputOrigin, Luma};
use smithay::{
    desktop::Window,
    reexports::wayland_server::protocol::wl_surface::WlSurface,
    utils::{IsAlive, SERIAL_COUNTER},
    wayland::{input_method::InputMethodKeyboardGrab, seat::WaylandFocus},
};

use std::time::{Duration, Instant};

const MENU_ESCAPE_WINDOW: Duration = Duration::from_millis(250);
const MAX_POPUPS: usize = 64;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum ShellEntryTarget {
    Dock,
    MenuBar,
    DesktopItems,
}

impl ShellEntryTarget {
    pub(crate) fn shortcut(code: u32) -> Option<Self> {
        match code {
            68 => Some(Self::MenuBar),      // Super+F2
            69 => Some(Self::DesktopItems), // Super+F3
            72 => Some(Self::Dock),         // Super+F6
            _ => None,
        }
    }

    fn matches(self, state: &Luma, window: &Window) -> bool {
        match self {
            Self::Dock => state.is_dock(window),
            Self::MenuBar => state.is_menu_bar(window),
            Self::DesktopItems => state.is_desktop_items(window),
        }
    }

    fn name(self) -> &'static str {
        match self {
            Self::Dock => "dock",
            Self::MenuBar => "menu_bar",
            Self::DesktopItems => "desktop_items",
        }
    }
}

#[derive(Clone)]
enum DockReturn {
    Original(Window),
    Fallback(Window),
    Unfocused,
}

impl DockReturn {
    fn original(&self) -> Option<&Window> {
        match self {
            Self::Original(window) => Some(window),
            Self::Fallback(_) | Self::Unfocused => None,
        }
    }
}

struct DockSurface {
    window: Window,
    surface: WlSurface,
}

struct DockFocus {
    kind: ShellEntryTarget,
    origin: InputOrigin,
    root: Option<DockSurface>,
    target: DockReturn,
    order: u64,
    popups: Vec<WlSurface>,
    popup_escape: Option<(KeyEvent, Instant, bool)>,
    // A direct search shortcut borrows the panel just for its popup.
    direct_search: bool,
    desktop_dialog: Option<DockSurface>,
}

impl DockFocus {
    fn root_has_focus(&self, focus: Option<&KeyboardFocus>) -> bool {
        self.root
            .as_ref()
            .zip(focus)
            .is_some_and(|(root, focus)| &root.surface == focus.surface())
    }

    fn contains(&self, focus: &KeyboardFocus) -> bool {
        self.root_has_focus(Some(focus))
            || (self.root.is_some() && self.popups.contains(focus.surface()))
            || self
                .desktop_dialog
                .as_ref()
                .is_some_and(|dialog| &dialog.surface == focus.surface())
    }
}

#[derive(Default)]
pub struct DockKeyboard {
    current: Option<DockFocus>,
    generation: u64,
}

impl Luma {
    /// A consumed action may preserve the same popup's return
    /// context. Never transfer it across origins or lend it to another focus.
    pub(crate) fn continue_dock_context(&mut self, origin: InputOrigin, order: u64) {
        let focused = self.seat.get_keyboard().and_then(|k| k.current_focus());
        let valid = self.dock_keyboard.current.as_ref().is_some_and(|saved| {
            saved.origin == origin
                && self.dock_context_valid(saved)
                && focused.as_ref().is_some_and(|f| saved.contains(f))
        });
        if valid {
            self.dock_keyboard.current.as_mut().unwrap().order = order;
        } else {
            self.cancel_dock_keyboard();
        }
    }

    /// Safe from a seat focus callback: no seat/IME locks or input dispatch.
    pub(crate) fn cancel_dock_keyboard(&mut self) {
        if let Some(saved) = self.dock_keyboard.current.take() {
            self.shell_input
                .revoke_dock_entry(saved.origin, self.dock_keyboard.generation);
            self.needs_redraw = true;
        }
    }

    fn dock_context_valid(&self, saved: &DockFocus) -> bool {
        self.dock_origin_valid(saved) && self.dock_anchor_valid(saved)
    }

    fn dock_origin_valid(&self, saved: &DockFocus) -> bool {
        self.capture_shell_input_origin() == Some(saved.origin)
            && self.focus_choice_order() == saved.order
    }

    fn dock_anchor_valid(&self, saved: &DockFocus) -> bool {
        let anchor = match (&saved.root, &saved.desktop_dialog) {
            (Some(root), _) if saved.kind.matches(self, &root.window) => root,
            (None, Some(dialog)) if self.is_desktop_content_dialog(&dialog.window) => dialog,
            _ => return false,
        };
        anchor.surface.alive()
            && self.mapped_windows.contains(&anchor.window)
            && anchor
                .window
                .wl_surface()
                .is_some_and(|s| *s == anchor.surface)
    }

    pub(crate) fn dock_keyboard_active(&self) -> bool {
        self.dock_keyboard
            .current
            .as_ref()
            .is_some_and(|saved| self.dock_context_valid(saved))
    }

    pub(crate) fn dock_keyboard_owns_popup(&self, root: &WlSurface, popup: &WlSurface) -> bool {
        self.dock_keyboard.current.as_ref().is_some_and(|saved| {
            saved.kind == ShellEntryTarget::Dock
                && self.dock_context_valid(saved)
                && saved
                    .root
                    .as_ref()
                    .is_some_and(|dock| &dock.surface == root)
                && saved.popups.contains(popup)
        })
    }

    // A layout command may end a keyboard borrow only for the original
    // window. A different Dock selection must never steal application focus.
    pub(crate) fn layout_menu_returns_to(
        &self,
        root: &WlSurface,
        popup: &WlSurface,
        window: &Window,
    ) -> bool {
        self.dock_keyboard.current.as_ref().is_some_and(|saved| {
            matches!(
                saved.kind,
                ShellEntryTarget::Dock | ShellEntryTarget::MenuBar
            ) && self.dock_context_valid(saved)
                && saved.target.original() == Some(window)
                && saved
                    .root
                    .as_ref()
                    .is_some_and(|anchor| &anchor.surface == root)
                && saved.popups.contains(popup)
                && self.popup_return_target_valid(window)
                && self.modal_target(window) == *window
        })
    }

    pub(crate) fn desktop_items_keyboard_active(&self) -> bool {
        self.panel_keyboard_active(ShellEntryTarget::DesktopItems)
    }

    pub(crate) fn panel_keyboard_active(&self, target: ShellEntryTarget) -> bool {
        self.dock_keyboard
            .current
            .as_ref()
            .is_some_and(|saved| saved.kind == target && self.dock_context_valid(saved))
    }

    /// Retain visual depth while the menu borrows focus. A fallback for
    /// future keyboard restoration never owns the current menu.
    pub(crate) fn menu_decoration_owner(&self) -> Option<Window> {
        if let Some(saved) = self.dock_keyboard.current.as_ref() {
            if saved.kind == ShellEntryTarget::MenuBar && self.dock_context_valid(saved) {
                if let DockReturn::Original(window) = &saved.target {
                    return self
                        .popup_return_target_valid(window)
                        .then(|| window.clone());
                }
            }
            return None;
        }
        self.shell_popup_return(|root| self.is_menu_bar(root))
            .flatten()
    }

    pub(crate) fn enter_desktop_items_dialog(&mut self, window: &Window) -> bool {
        let keyboard = self.seat.get_keyboard().unwrap();
        let focused = keyboard.current_focus();
        let Some(surface) = window.wl_surface().map(|surface| surface.into_owned()) else {
            return false;
        };
        let valid = self.dock_keyboard.current.as_ref().is_some_and(|saved| {
            saved.kind == ShellEntryTarget::DesktopItems
                && saved.desktop_dialog.is_none()
                && self.dock_context_valid(saved)
                && saved.root_has_focus(focused.as_ref())
        });
        if !valid {
            return false;
        }
        self.dock_keyboard.current.as_mut().unwrap().desktop_dialog = Some(DockSurface {
            window: window.clone(),
            surface: surface.clone(),
        });
        keyboard.set_focus(
            self,
            Some(KeyboardFocus::Wayland(surface)),
            SERIAL_COUNTER.next_serial(),
        );
        true
    }

    pub(crate) fn return_from_desktop_items_dialog(&mut self, window: &Window) -> bool {
        let Some(root) = self
            .dock_keyboard
            .current
            .as_ref()
            .filter(|saved| {
                self.dock_context_valid(saved)
                    && saved
                        .desktop_dialog
                        .as_ref()
                        .is_some_and(|dialog| &dialog.window == window)
            })
            .and_then(|saved| saved.root.as_ref())
        else {
            return false;
        };
        let surface = root.surface.clone();
        self.dock_keyboard.current.as_mut().unwrap().desktop_dialog = None;
        self.seat.get_keyboard().unwrap().set_focus(
            self,
            Some(KeyboardFocus::Wayland(surface)),
            SERIAL_COUNTER.next_serial(),
        );
        true
    }

    pub(crate) fn dock_keyboard_snapshot(&self) -> serde_json::Value {
        let saved = self
            .dock_keyboard
            .current
            .as_ref()
            .filter(|s| self.dock_context_valid(s));
        serde_json::json!({
            "active": saved.is_some(),
            "panel": saved.map(|s| s.kind.name()),
            "generation": self.dock_keyboard.generation.to_string(),
            "shell_window": saved.and_then(|s| s.root.as_ref()).and_then(|r| self.window_ids.get(&r.window)),
            "return_window": saved.and_then(|s| s.target.original()).and_then(|w| self.window_ids.get(w)),
        })
    }

    pub(crate) fn update_dock_keyboard_focus(&mut self, focused: Option<&KeyboardFocus>) {
        if self.dock_keyboard.current.as_ref().is_some_and(|saved| {
            !self.dock_context_valid(saved) || !focused.is_some_and(|f| saved.contains(f))
        }) {
            self.cancel_dock_keyboard();
        }
    }

    pub(crate) fn invalidate_dock_return(&mut self, window: &Window) {
        let Some(saved) = self.dock_keyboard.current.as_ref() else {
            return;
        };
        let dialog = saved.desktop_dialog.as_ref().map(|dialog| &dialog.window);
        if saved
            .root
            .as_ref()
            .is_some_and(|root| &root.window == window)
        {
            if dialog.is_some()
                && self.active_window.as_ref() == dialog
                && self.dock_context_valid(saved)
            {
                // Only the current chooser can outlive its grid. A later
                // remap must acquire a fresh keyboard context.
                let saved = self.dock_keyboard.current.as_mut().unwrap();
                saved.root = None;
                saved.popups.clear();
            } else {
                self.cancel_dock_keyboard();
            }
        } else if saved.root.is_none() && dialog == Some(window) {
            self.cancel_dock_keyboard();
        } else if saved.target.original() == Some(window) {
            // Resolve another eligible window when the user leaves the Shell.
            // An xdg role can remap before then without changing its identity.
            self.dock_keyboard.current.as_mut().unwrap().target =
                DockReturn::Fallback(window.clone());
        }
    }

    /// Called only for an accepted Shell popup grab, before seat focus changes.
    /// Never copy this return intent into the older unscoped popup return path.
    pub(crate) fn remember_dock_popup(&mut self, shell: &Window, popup: &WlSurface) -> bool {
        let focused = self.seat.get_keyboard().and_then(|k| k.current_focus());
        let belongs = self.dock_keyboard.current.as_ref().is_some_and(|saved| {
            saved
                .root
                .as_ref()
                .is_some_and(|root| &root.window == shell)
                && self.dock_context_valid(saved)
                && focused.as_ref().is_some_and(|f| saved.contains(f))
        });
        if !belongs {
            return false;
        }
        let saved = self.dock_keyboard.current.as_mut().unwrap();
        saved
            .popups
            .retain(|s| s.alive() || focused.as_ref().is_some_and(|f| f.surface() == s));
        saved.popup_escape = None;
        if !saved.popups.contains(popup) {
            if saved.popups.len() >= MAX_POPUPS {
                self.cancel_dock_keyboard();
            } else {
                saved.popups.push(popup.clone());
            }
        }
        self.shell_popup_focus = None;
        true
    }

    fn resolve_dock_return(&self, target: &DockReturn) -> Option<Window> {
        match target {
            DockReturn::Original(window) if self.popup_return_target_valid(window) => {
                Some(window.clone())
            }
            DockReturn::Original(excluded) | DockReturn::Fallback(excluded) => self
                .space
                .elements()
                .rfind(|window| {
                    *window != excluded
                        && self.popup_return_target_valid(window)
                        && &self.modal_target(window) != excluded
                })
                .cloned(),
            DockReturn::Unfocused => None,
        }
    }

    /// Quarantine has already made input_source() None. Preserve only the app
    /// resource for the existing neutral resume path, never the Dock authority.
    pub(crate) fn retiring_dock_target(&self) -> Option<Window> {
        self.dock_keyboard
            .current
            .as_ref()
            .filter(|saved| {
                self.shell_identity.current() == Some(saved.origin.shell)
                    && self.dock_anchor_valid(saved)
            })
            .and_then(|saved| self.resolve_dock_return(&saved.target))
    }

    /// Copy the application return target before revoking the borrowed seat.
    /// An existing borrow can have no application to return to.
    pub(crate) fn dock_context_return(&self) -> Option<Option<Window>> {
        self.dock_keyboard
            .current
            .as_ref()
            .filter(|saved| self.dock_context_valid(saved))
            .map(|saved| self.resolve_dock_return(&saved.target))
    }

    /// Match the exact focused root (or the surviving desktop chooser) even
    /// after its Wayland resource has started to disappear.
    pub(crate) fn dock_return_on_withdrawal(&self, window: &Window) -> Option<Option<Window>> {
        self.dock_keyboard
            .current
            .as_ref()
            .filter(|saved| {
                self.active_window.as_ref() == Some(window)
                    && self.dock_origin_valid(saved)
                    && saved
                        .root
                        .as_ref()
                        .or(saved.desktop_dialog.as_ref())
                        .is_some_and(|anchor| &anchor.window == window)
            })
            .map(|saved| self.resolve_dock_return(&saved.target))
    }

    pub(crate) fn restore_after_borrow_loss(&mut self, target: Option<Window>) {
        self.cancel_dock_keyboard();
        self.system_keys.claim_dock_exit();
        if let Some(grab) = self.popup_grab.as_mut() {
            grab.ungrab(smithay::desktop::PopupUngrabStrategy::All);
        }
        self.release_popup_grab();
        self.restore_dock_keyboard_focus(target, self.start_time.elapsed().as_millis() as u32);
    }

    pub(crate) fn seat_ready_for_focus_change(&self) -> bool {
        self.popup_grab.is_none()
            && self.pressed_pointer_buttons.is_empty()
            && self.seat.get_pointer().is_some_and(|p| !p.is_grabbed())
            && self.seat.get_keyboard().is_some_and(|k| {
                !k.is_grabbed()
                    || k.with_grab(|_, g| g.downcast_ref::<InputMethodKeyboardGrab>().is_some())
                        .unwrap_or(false)
            })
    }

    /// The caller has validated and claimed the complete fresh Super prefix.
    /// Do not borrow focus through somebody else's popup or interactive grab.
    pub(crate) fn dock_entry_ready(&self, kind: ShellEntryTarget) -> bool {
        self.remote_input.allows_input()
            && !self.switcher.active
            && self.seat_ready_for_focus_change()
            && self.space.elements().any(|w| {
                kind.matches(self, w)
                    && self.mapped_windows.contains(w)
                    && self.space.element_location(w).is_some()
                    && self.window_has_buffer(w)
            })
            && self.dock_keyboard.generation < u64::MAX
    }

    pub(crate) fn enter_dock_keyboard(
        &mut self,
        event: KeyEvent,
        kind: ShellEntryTarget,
        direct_search: bool,
    ) {
        let keyboard = self.seat.get_keyboard().unwrap();
        let focused = keyboard.current_focus();
        if self.dock_keyboard.current.as_ref().is_some_and(|s| {
            s.kind == kind && self.dock_context_valid(s) && s.root_has_focus(focused.as_ref())
        }) {
            // Already there: keep the user's local navigation and generation.
            let mut saved = self.dock_keyboard.current.take().unwrap();
            self.discard_pending_ime_keys();
            self.note_input_focus_choice(event.gesture);
            saved.order = self.focus_choice_order();
            saved.direct_search = direct_search;
            self.dock_keyboard.current = Some(saved);
            return;
        }
        let shell = self
            .space
            .elements()
            .find(|w| {
                kind.matches(self, w)
                    && self.mapped_windows.contains(w)
                    && self.space.element_location(w).is_some()
                    && self.window_has_buffer(w)
            })
            .cloned()
            .unwrap();
        let surface = shell.wl_surface().unwrap().into_owned();
        let original_target = self
            .dock_keyboard
            .current
            .as_ref()
            .filter(|saved| {
                self.dock_context_valid(saved)
                    && focused.as_ref().is_some_and(|f| saved.contains(f))
            })
            .map(|saved| saved.target.clone());
        let target = original_target.unwrap_or_else(|| {
            focused
                .as_ref()
                .and_then(|f| self.window_for_keyboard_focus(f))
                .filter(|w| self.popup_return_target_valid(w))
                .map_or(DockReturn::Unfocused, DockReturn::Original)
        });
        self.cancel_dock_keyboard();
        self.discard_pending_ime_keys();
        self.note_input_focus_choice(event.gesture);
        self.shell_popup_focus = None;
        // A new borrow can start while the seat is already at this root but
        // the previous Dock context is absent/invalid. Produce a real native
        // leave/enter; valid repeated shortcuts took the earlier return path.
        if focused.as_ref().is_some_and(|f| f.surface() == &surface) {
            keyboard.set_focus(self, None, SERIAL_COUNTER.next_serial());
        }
        self.dock_keyboard.generation += 1; // readiness checked exhaustion
        self.dock_keyboard.current = Some(DockFocus {
            kind,
            origin: event.origin.unwrap(),
            root: Some(DockSurface {
                window: shell,
                surface: surface.clone(),
            }),
            target,
            order: self.focus_choice_order(),
            popups: Vec::new(),
            popup_escape: None,
            direct_search,
            desktop_dialog: None,
        });
        self.layout_shell();
        let serial = SERIAL_COUNTER.next_serial();
        self.shell_input.prepare_dock_entry(
            &surface,
            serial,
            event.origin.unwrap(),
            self.dock_keyboard.generation,
            &self.seat,
        );
        keyboard.set_focus(self, Some(KeyboardFocus::Wayland(surface)), serial);
        self.shell_input.finish_dock_entry();
        self.needs_redraw = true;
    }

    fn focused_dock_root(&self) -> Option<&DockFocus> {
        if !self.seat_ready_for_focus_change() {
            return None;
        }
        let focus = self.seat.get_keyboard()?.current_focus();
        self.dock_keyboard
            .current
            .as_ref()
            .filter(|saved| self.dock_context_valid(saved) && saved.root_has_focus(focus.as_ref()))
    }

    pub(crate) fn focused_dock_accepts_return(&self, surface: &WlSurface, press: u64) -> bool {
        self.focused_dock_root().is_some_and(|saved| {
            saved.kind == ShellEntryTarget::Dock
                && press > saved.order
                && saved
                    .root
                    .as_ref()
                    .is_some_and(|root| &root.surface == surface)
        })
    }

    pub(crate) fn focused_desktop_items(&self) -> Option<&Window> {
        let saved = self
            .focused_dock_root()
            .filter(|saved| saved.kind == ShellEntryTarget::DesktopItems)?;
        Some(&saved.root.as_ref()?.window)
    }

    /// A live borrowed root can hand off even when no application can regain focus.
    pub(crate) fn focused_dock_return(&self) -> Option<Option<Window>> {
        self.focused_dock_root()
            .map(|saved| self.resolve_dock_return(&saved.target))
    }

    // Both Escape presses can reach the same popup before Qt destroys it.
    // Keep the second intent local to this borrow. Never replay a key to an app.
    pub(crate) fn note_menu_popup_escape(&mut self, event: KeyEvent) {
        let Some(saved) = self.dock_keyboard.current.as_ref() else {
            return;
        };
        if saved.kind != ShellEntryTarget::MenuBar
            || self.popup_grab.is_none()
            || !self.dock_context_valid(saved)
            || !self.shell_input.fresh_key_press(event, Some(saved.origin))
        {
            return;
        }
        let focus = self.seat.get_keyboard().and_then(|k| k.current_focus());
        if !focus.is_some_and(|f| saved.popups.contains(f.surface())) {
            return;
        }
        let saved = self.dock_keyboard.current.as_mut().unwrap();
        let consecutive = saved.popup_escape.is_some_and(|(previous, at, _)| {
            at.elapsed() < MENU_ESCAPE_WINDOW
                && previous.gesture.unwrap().entry_order().checked_add(2)
                    == Some(event.gesture.unwrap().entry_order())
        });
        saved.popup_escape = Some((event, Instant::now(), consecutive));
    }

    pub(crate) fn finish_menu_popup_escape(&mut self) {
        // Direct Search borrowed the panel only to open one popup. Whether
        // Escape, the shortcut, or a click dismissed it, never leave keyboard
        // navigation on the first menu. An intervening focus choice wins.
        if self.pending_activation.is_none()
            && self
                .focused_dock_root()
                .is_some_and(|saved| saved.direct_search)
        {
            let saved = self.dock_keyboard.current.take().unwrap();
            let target = self.resolve_dock_return(&saved.target);
            self.system_keys.claim_dock_exit();
            self.restore_dock_keyboard_focus(target, self.start_time.elapsed().as_millis() as u32);
            return;
        }
        let Some((event, at, true)) = self
            .dock_keyboard
            .current
            .as_mut()
            .and_then(|saved| saved.popup_escape.take())
        else {
            return;
        };
        // Only the matching release may follow before the grab ends.
        if at.elapsed() < MENU_ESCAPE_WINDOW
            && self.shell_input.latest_press(event)
            && self.dock_escape_ready(event)
        {
            self.system_keys.claim_dock_exit();
            self.leave_dock_keyboard(event);
        }
    }

    pub(crate) fn dock_escape_ready(&self, event: KeyEvent) -> bool {
        self.focused_dock_root().is_some()
            && self
                .shell_input
                .fresh_key_press(event, self.capture_shell_input_origin())
    }

    /// The caller drains all held host keys. Clear the old seat without giving
    /// synthetic releases to either Shell controls or the returning application.
    pub(crate) fn leave_dock_keyboard(&mut self, event: KeyEvent) {
        let saved = self.dock_keyboard.current.take().unwrap();
        let target = self.resolve_dock_return(&saved.target);
        self.note_input_focus_choice(event.gesture);
        self.restore_dock_keyboard_focus(target, event.time);
    }

    pub(crate) fn restore_dock_keyboard_focus(&mut self, target: Option<Window>, time: u32) {
        self.drain_dock_keyboard_seat(time);
        if let Some(target) = target {
            self.restore_remote_focus(target);
        }
        self.needs_redraw = true;
    }
}
