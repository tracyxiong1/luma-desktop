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
}

impl Luma {
    fn x11_caption_at(&self, location: Point<f64, Logical>) -> Option<(Window, X11CaptionAction)> {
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

    pub(crate) fn x11_caption_button(
        &mut self,
        button: u32,
        state: ButtonState,
        origin: Option<InputOrigin>,
    ) -> bool {
        if button != 0x110 {
            return false;
        }
        let pointer = self.seat.get_pointer().unwrap();
        let location = pointer.current_location();
        let hit = self.x11_caption_at(location);
        if state == ButtonState::Released {
            let Some(press) = self.x11_caption_press.take() else {
                return false;
            };
            if origin == press.origin
                && hit.is_some_and(|(window, action)| {
                    window == press.window && action == press.action
                })
            {
                match press.action {
                    X11CaptionAction::Close => {
                        if let Some(surface) = press.window.x11_surface() {
                            if let Err(error) = surface.close() {
                                tracing::warn!(%error, "X11 caption close failed");
                            }
                        }
                    }
                    X11CaptionAction::Maximize => {
                        let action = if self.window_is_maximized(&press.window) {
                            "unmaximize"
                        } else {
                            "maximize"
                        };
                        self.set_window_layout(&press.window, action);
                    }
                    X11CaptionAction::Minimize => {
                        self.minimize_window(&press.window);
                    }
                    X11CaptionAction::Move => {}
                }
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
        });
        true
    }
}
