use crate::{shell_input::InputOrigin, Luma};
use smithay::{
    backend::input::ButtonState,
    desktop::Window,
    input::pointer::GrabStartData,
    utils::{Logical, Point},
    xwayland::xwm::X11CaptionAction,
};

pub(crate) struct CaptionPress {
    window: Window,
    action: X11CaptionAction,
    origin: Option<InputOrigin>,
    armed: bool,
}

impl Luma {
    pub(crate) fn refresh_deferred_x11_captions(&mut self) {
        let ready: Vec<_> = self
            .deferred_x11_captions
            .iter()
            .filter(|window| {
                !self.window_ids.contains_key(*window) || !self.x11_geometry_grab_active(window)
            })
            .cloned()
            .collect();
        for window in ready {
            self.deferred_x11_captions.remove(&window);
            if self.window_ids.contains_key(&window) {
                self.refresh_x11_caption(&window);
            }
        }
    }

    pub(super) fn refresh_x11_caption(&mut self, window: &Window) {
        if self.x11_geometry_grab_active(window) {
            // The grab measures its geometry using the inset captured at press time.
            self.deferred_x11_captions.insert(window.clone());
            return;
        }
        let Some(surface) = window.x11_surface() else {
            return;
        };
        let Some(delta) = surface.update_server_caption() else {
            return;
        };
        if let Some(press) = self
            .x11_caption_press
            .as_mut()
            .filter(|press| press.window == *window)
        {
            // Consume the old release even if a later update brings the button back.
            press.armed = false;
        }
        if let Some(touch) = self
            .touch_sequence
            .caption
            .as_mut()
            .filter(|touch| touch.window == *window)
        {
            touch.armed = false;
        }
        if delta == 0 {
            if let Err(error) = surface.draw_server_caption() {
                tracing::warn!(%error, "X11 caption repaint failed");
            }
            return;
        }

        let layout = self.window_layouts.entry(window.clone()).or_default();
        let mut floating = layout.floating.unwrap_or_else(|| surface.geometry());
        if let Some(preferred) = layout.before_output_fit.take() {
            floating.size = preferred;
        }
        // Store the frame around the same floating content. A constrained
        // frame keeps its output bounds while the restoration size is updated.
        floating.size.h = floating.size.h.saturating_add(delta).max(1);
        layout.floating = Some(floating);
        self.configure_x11_layout(window);
    }

    pub(super) fn x11_caption_at(
        &self,
        location: Point<f64, Logical>,
    ) -> Option<(Window, X11CaptionAction)> {
        let (window, origin) = self.window_under(location)?;
        if self.modal_target(window) != *window
            || self
                .window_layouts
                .get(window)
                .is_some_and(|layout| layout.is_pending())
        {
            return None;
        }
        let position = self
            .presentation_fit(window)
            .map_or(location, |fit| fit.unproject(location))
            - origin.to_f64();
        let action = window
            .x11_surface()?
            .server_caption_action(position.x, position.y)?;
        Some((window.clone(), action))
    }

    pub(super) fn activate_x11_caption(&mut self, window: &Window, action: X11CaptionAction) {
        match action {
            X11CaptionAction::Close => {
                if let Some(surface) = window.x11_surface() {
                    if let Err(error) = surface.close() {
                        tracing::warn!(%error, "X11 caption close failed");
                    }
                }
            }
            X11CaptionAction::Maximize => {
                let action = if self.window_is_maximized(window) {
                    "unmaximize"
                } else {
                    "maximize"
                };
                self.set_window_layout(window, action);
            }
            X11CaptionAction::Minimize => {
                self.minimize_window(window);
            }
            X11CaptionAction::Move => {}
        }
    }

    pub(crate) fn x11_caption_button(
        &mut self,
        button: u32,
        state: ButtonState,
        origin: Option<InputOrigin>,
    ) -> bool {
        if button != 0x110 {
            return false;
        }
        if state == ButtonState::Pressed {
            self.cancel_x11_caption_touch();
        }
        let pointer = self.seat.get_pointer().unwrap();
        let location = pointer.current_location();
        let hit = self.x11_caption_at(location);
        if state == ButtonState::Released {
            let Some(press) = self.x11_caption_press.take() else {
                return false;
            };
            if press.armed
                && origin == press.origin
                && hit.is_some_and(|(window, action)| {
                    window == press.window && action == press.action
                })
            {
                self.activate_x11_caption(&press.window, press.action);
            }
            return true;
        }
        self.x11_caption_press = None;
        let Some((window, action)) = hit.filter(|_| !pointer.is_grabbed()) else {
            return false;
        };
        if action == X11CaptionAction::Move
            && self.begin_x11_move(
                window.clone(),
                GrabStartData {
                    focus: None,
                    button,
                    location,
                },
            )
        {
            // Deliver this press through the move grab with client focus cleared.
            return false;
        }
        self.x11_caption_press = Some(CaptionPress {
            window,
            action,
            origin,
            armed: true,
        });
        true
    }
}
