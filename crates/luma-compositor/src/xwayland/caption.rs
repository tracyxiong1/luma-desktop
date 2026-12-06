use crate::{shell_input::InputOrigin, Luma};
use serde::{Deserialize, Serialize};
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

const TITLE_CLICK_MS: u32 = 400;
const TITLE_CLICK_DISTANCE: f64 = 5.0;

#[derive(Clone, Copy, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum TitleBarDoubleClick {
    #[default]
    Fill,
    Minimize,
    None,
}

struct TitleClick {
    window: Window,
    origin: Option<InputOrigin>,
    position: Point<f64, Logical>,
    time: u32,
}

impl TitleClick {
    fn near(&self, position: Point<f64, Logical>) -> bool {
        let delta = position - self.position;
        delta.x.hypot(delta.y) <= TITLE_CLICK_DISTANCE
    }
}

#[derive(Default)]
pub(crate) struct TitleClicks {
    held: Option<TitleClick>,
    previous: Option<TitleClick>,
}

impl TitleClicks {
    pub(crate) fn moved(&mut self, position: Option<Point<f64, Logical>>) {
        if self
            .held
            .as_ref()
            .is_some_and(|click| position.is_none_or(|position| !click.near(position)))
        {
            *self = Self::default();
        }
    }

    pub(crate) fn holding(&self, window: &Window) -> bool {
        self.held
            .as_ref()
            .is_some_and(|click| click.window == *window)
    }

    pub(crate) fn forget(&mut self, window: &Window) {
        if self.holding(window)
            || self
                .previous
                .as_ref()
                .is_some_and(|click| click.window == *window)
        {
            *self = Self::default();
        }
    }
}

impl Luma {
    pub(crate) fn set_title_bar_double_click(&mut self, action: TitleBarDoubleClick) {
        if self.title_bar_double_click != action {
            self.x11_title_clicks = TitleClicks::default();
            self.title_bar_double_click = action;
        }
    }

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
        self.x11_title_clicks.forget(window);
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
                self.request_window_close(window);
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
        time: u32,
        origin: Option<InputOrigin>,
    ) -> bool {
        if button != 0x110 {
            if state == ButtonState::Pressed {
                self.x11_title_clicks = TitleClicks::default();
            }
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
            if press.action == X11CaptionAction::Move {
                self.finish_x11_title_click(time, origin);
                return true;
            }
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
            self.x11_title_clicks = TitleClicks::default();
            return false;
        };
        if action == X11CaptionAction::Move && self.pressed_pointer_buttons.len() == 1 {
            self.x11_title_clicks.held = Some(TitleClick {
                window: window.clone(),
                origin,
                position: location,
                time,
            });
        } else {
            self.x11_title_clicks = TitleClicks::default();
        }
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

    pub(crate) fn finish_x11_title_click(&mut self, time: u32, origin: Option<InputOrigin>) {
        let Some(click) = self.x11_title_clicks.held.take() else {
            return;
        };
        let previous = self.x11_title_clicks.previous.take();
        let location = self.seat.get_pointer().unwrap().current_location();
        if click.origin != origin
            || time.wrapping_sub(click.time) > TITLE_CLICK_MS
            || !click.near(location)
            || !self
                .x11_caption_at(location)
                .is_some_and(|(window, action)| {
                    window == click.window && action == X11CaptionAction::Move
                })
        {
            return;
        }
        let Some(surface) = click.window.x11_surface() else {
            return;
        };
        let action = match self.title_bar_double_click {
            TitleBarDoubleClick::Fill if surface.server_caption_can_maximize() => {
                X11CaptionAction::Maximize
            }
            TitleBarDoubleClick::Minimize if surface.server_caption_can_minimize() => {
                X11CaptionAction::Minimize
            }
            _ => return,
        };
        if previous.is_some_and(|last| {
            last.window == click.window
                && last.origin == origin
                && time.wrapping_sub(last.time) <= TITLE_CLICK_MS
                && last.near(click.position)
        }) {
            self.activate_x11_caption(&click.window, action);
        } else {
            self.x11_title_clicks.previous = Some(click);
        }
    }
}
