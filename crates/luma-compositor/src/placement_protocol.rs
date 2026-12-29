//! The owning Wayland connection declares a stable slot before mapping.
use smithay::{
    desktop::Window,
    reexports::wayland_server::{
        Client, DataInit, Dispatch, DisplayHandle, GlobalDispatch, New, Resource,
    },
    wayland::{compositor::with_states, shell::xdg::XdgToplevelSurfaceData},
};
use std::sync::atomic::{AtomicU32, Ordering};

use crate::{tiling::Tile, Luma};

mod protocol {
    #![allow(clippy::all)]
    use smithay::reexports::wayland_server::{self, protocol::*};
    mod __interfaces {
        use smithay::reexports::wayland_server::protocol::__interfaces::*;
        wayland_scanner::generate_interfaces!("../../protocols/luma-window-placement-v1.xml");
    }
    use self::__interfaces::*;
    wayland_scanner::generate_server_code!("../../protocols/luma-window-placement-v1.xml");
}
pub(crate) use protocol::luma_window_placement_v1::Control;
use protocol::luma_window_placement_v1::{Layout, LumaWindowPlacementV1, Request};

use smithay::reexports::wayland_server::protocol::wl_surface::WlSurface;

pub(crate) struct MenuWatch {
    manager: LumaWindowPlacementV1,
    surface: WlSurface,
    cookie: u32,
    presented: bool,
    control_window: Option<Window>,
    controls: Option<Control>,
    follows_controls: bool,
}

struct OfferedControls(AtomicU32);

impl Luma {
    pub(crate) fn offered_controls(window: &Window) -> Control {
        let mut available = Control::Minimize | Control::Maximize | Control::Fullscreen;
        if let Some(top) = window.toplevel() {
            with_states(top.wl_surface(), |states| {
                if let Some(value) = states.data_map.get::<OfferedControls>() {
                    available &= Control::from_bits_retain(value.0.load(Ordering::Relaxed));
                }
            });
        } else if let Some(x) = window
            .x11_surface()
            .filter(|x| x.server_caption_height() > 0)
        {
            available.set(Control::Minimize, x.server_caption_can_minimize());
            available.set(Control::Maximize, x.server_caption_can_maximize());
        }
        if available.contains(Control::Maximize) && crate::tiling::fixed_size(window) {
            available.remove(Control::Maximize);
        }
        available
    }

    pub(crate) fn refresh_menu_decorations(&mut self) {
        if self.menu_watches.is_empty() {
            return;
        }
        let owner = self.menu_decoration_owner();
        let surface = owner
            .as_ref()
            .and_then(|window| window.toplevel())
            .map(|top| top.wl_surface());
        let mut watches = std::mem::take(&mut self.menu_watches);
        watches.retain_mut(|watch| {
            if !watch.manager.is_alive() || !watch.surface.is_alive() {
                return false;
            }
            let presented = Some(&watch.surface) == surface;
            if watch.presented != presented {
                watch.manager.menu_state(watch.cookie, u32::from(presented));
                watch.presented = presented;
            }
            if watch.follows_controls {
                if watch
                    .control_window
                    .as_ref()
                    .is_none_or(|w| !self.window_ids.contains_key(w))
                {
                    watch.control_window = self
                        .window_ids
                        .keys()
                        .find(|w| {
                            w.toplevel()
                                .is_some_and(|top| top.wl_surface() == &watch.surface)
                        })
                        .cloned();
                }
                if let Some(window) = &watch.control_window {
                    let controls = self
                        .window_controls(window, self.modal_target(window) != *window)
                        .available;
                    if watch.controls != Some(controls) {
                        watch.manager.controls(watch.cookie, controls);
                        watch.controls = Some(controls);
                    }
                }
            }
            true
        });
        self.menu_watches = watches;
    }
}

pub(crate) const MAX_PROFILE_SLOTS: u32 = 8;

pub(crate) fn valid_identity(identity: &str) -> bool {
    identity.len() == 32
        && identity
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

pub(crate) struct ProfileSlot {
    pub slot: u32,
    pub identity: String,
}

pub(crate) fn init(display: &DisplayHandle) {
    display.create_global::<Luma, LumaWindowPlacementV1, _>(6, ());
}

impl GlobalDispatch<LumaWindowPlacementV1, ()> for Luma {
    fn bind(
        _: &mut Self,
        _: &DisplayHandle,
        _: &Client,
        resource: New<LumaWindowPlacementV1>,
        _: &(),
        data: &mut DataInit<'_, Self>,
    ) {
        data.init(resource, ());
    }
}

impl Dispatch<LumaWindowPlacementV1, ()> for Luma {
    fn request(
        state: &mut Self,
        _: &Client,
        manager: &LumaWindowPlacementV1,
        request: Request,
        _: &(),
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
        if let Request::WatchMenu { surface, cookie } = request {
            state
                .menu_watches
                .retain(|w| w.manager != *manager || w.surface != surface);
            state.menu_watches.push(MenuWatch {
                manager: manager.clone(),
                surface,
                cookie,
                presented: false,
                control_window: None,
                follows_controls: false,
                controls: None,
            });
            return;
        }
        if let Request::SetControls { surface, offered } = request {
            if let (Some(watch), Ok(offered)) = (
                state
                    .menu_watches
                    .iter_mut()
                    .find(|w| w.manager == *manager && w.surface == surface),
                offered.into_result(),
            ) {
                watch.follows_controls = true;
                with_states(&surface, |states| {
                    states
                        .data_map
                        .insert_if_missing_threadsafe(|| OfferedControls(AtomicU32::new(0)));
                    states
                        .data_map
                        .get::<OfferedControls>()
                        .unwrap()
                        .0
                        .store(offered.bits(), Ordering::Relaxed);
                });
            }
            return;
        }
        if let Request::SetFullscreen { surface, enabled } = request {
            let (control, command) = match enabled {
                0 => (Control::Unfullscreen, "unfullscreen"),
                1 => (Control::Fullscreen, "fullscreen"),
                _ => return,
            };
            if let Some(window) = state.active_window.clone().filter(|window| {
                window
                    .toplevel()
                    .is_some_and(|top| top.wl_surface() == &surface)
                    && state
                        .seat
                        .get_keyboard()
                        .and_then(|k| k.current_focus())
                        .and_then(|focus| state.window_for_keyboard_focus(&focus))
                        .as_ref()
                        == Some(window)
                    && state.allows_control(window, control)
            }) {
                state.set_window_layout(&window, command);
            }
            return;
        }
        // Wayland resolves the surface argument in the requesting client's
        // object namespace. Only the active, keyboard-focused root qualifies.
        if let Request::QueryLayout { surface } | Request::ApplyLayout { surface, .. } = &request {
            let window = state.active_window.clone().filter(|window| {
                window
                    .toplevel()
                    .is_some_and(|top| top.wl_surface() == surface)
                    && state.can_center_window(window)
                    && state
                        .seat
                        .get_keyboard()
                        .and_then(|keyboard| keyboard.current_focus())
                        .and_then(|focus| state.window_for_keyboard_focus(&focus))
                        .as_ref()
                        == Some(window)
            });
            let mut available = Layout::empty();
            let tiles = [
                (Layout::Left, Tile::Left),
                (Layout::Right, Tile::Right),
                (Layout::Top, Tile::Top),
                (Layout::Bottom, Tile::Bottom),
                (Layout::TopLeft, Tile::TopLeft),
                (Layout::TopRight, Tile::TopRight),
                (Layout::BottomLeft, Tile::BottomLeft),
                (Layout::BottomRight, Tile::BottomRight),
            ];
            if let Some(window) = &window {
                let current = state.window_tile(window);
                if manager.version() >= 5 {
                    available |= Layout::Center;
                }
                for (flag, tile) in tiles {
                    if manager.version() < 3 && flag.bits() > Layout::Restore.bits() {
                        continue;
                    }
                    if current != Some(tile) && state.tile_refusal(window, tile).is_none() {
                        available |= flag;
                    }
                }
                if current.is_some() {
                    available |= Layout::Restore;
                }
            }
            if let Request::ApplyLayout { choice, .. } = request {
                if let (Some(window), Ok(choice)) = (window, choice.into_result()) {
                    if available.contains(choice) {
                        if choice == Layout::Center {
                            state.set_window_layout(&window, "center");
                        } else if choice == Layout::Restore {
                            state.set_window_layout(&window, "untile");
                        } else if let Some((_, tile)) =
                            tiles.iter().find(|(flag, _)| *flag == choice)
                        {
                            state.set_window_layout(&window, tile.command());
                        }
                    }
                }
            } else {
                manager.layouts(available);
            }
            return;
        }
        if let Request::SetSlot {
            surface,
            slot,
            identity,
        } = request
        {
            if state.window_placements.enabled()
                && (1..=MAX_PROFILE_SLOTS).contains(&slot)
                && (valid_identity(&identity) || (slot == 1 && identity.is_empty()))
            {
                with_states(&surface, |states| {
                    // Admission is deferred until the actual root has its desktop ID
                    // and the compositor has bound the registered launch process.
                    if states.data_map.get::<XdgToplevelSurfaceData>().is_none() {
                        states
                            .data_map
                            .insert_if_missing_threadsafe(|| ProfileSlot { slot, identity });
                    }
                });
            }
        }
    }
}
