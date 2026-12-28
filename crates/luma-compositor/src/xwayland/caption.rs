use crate::ssd_input::CaptionAction;
use crate::{shell_input::InputOrigin, Luma};
use serde::{Deserialize, Serialize};
use smithay::{
    desktop::Window,
    input::pointer::GrabStartData,
    utils::{Logical, Point},
};

pub(crate) struct CaptionPress {
    window: Window,
    action: CaptionAction,
    origin: Option<InputOrigin>,
    armed: bool,
    focus_epoch: u64,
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
        self.disarm_frame_press(window);
        self.needs_redraw = true;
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

    pub(crate) fn frame_action_at(
        &self,
        location: Point<f64, Logical>,
    ) -> Option<(Window, CaptionAction)> {
        let (window, origin) = self.window_under(location)?;
        if self.modal_target(window) != *window
            || self
                .window_layouts
                .get(window)
                .is_some_and(|layout| layout.is_pending())
        {
            return None;
        }
        if self.ssd_windows.contains(window)
            || (self.system_caption_ready && window.x11_surface().is_some())
        {
            return self
                .ssd_caption_action(window, location)
                .map(|action| (window.clone(), action));
        }
        let position = self
            .presentation_fit(window)
            .map_or(location, |fit| fit.unproject(location))
            - origin.to_f64();
        let action = window
            .x11_surface()?
            .server_caption_action(position.x, position.y)?;
        use smithay::xwayland::xwm::X11CaptionAction as X;
        Some((
            window.clone(),
            match action {
                X::Move => CaptionAction::Move,
                X::Close => CaptionAction::Close,
                X::Minimize => CaptionAction::Minimize,
                X::Maximize => CaptionAction::Maximize,
            },
        ))
    }

    pub(super) fn activate_frame_action(&mut self, window: &Window, action: CaptionAction) {
        use crate::placement_protocol::Control;
        let allowed =
            |control| window.x11_surface().is_some() || self.allows_control(window, control);
        match action {
            CaptionAction::Fullscreen if self.allows_control(window, Control::Fullscreen) => {
                self.set_window_layout(window, "fullscreen");
            }
            CaptionAction::Close => {
                self.request_window_close(window);
            }
            CaptionAction::Maximize => {
                let (action, control) = if self.window_is_maximized(window) {
                    ("unmaximize", Control::Unmaximize)
                } else {
                    ("maximize", Control::Maximize)
                };
                if allowed(control) {
                    self.set_window_layout(window, action);
                }
            }
            CaptionAction::Minimize if allowed(Control::Minimize) => {
                self.minimize_window(window);
            }
            _ => {}
        }
    }

    pub(crate) fn frame_action_held(&self, window: &Window, action: CaptionAction) -> bool {
        self.x11_caption_press
            .as_ref()
            .is_some_and(|press| press.armed && press.window == *window && press.action == action)
    }

    // Keep ownership of the release even if a later update restores the button.
    pub(crate) fn disarm_frame_press(&mut self, window: &Window) {
        self.x11_title_clicks.forget(window);
        if let Some(press) = self
            .x11_caption_press
            .as_mut()
            .filter(|press| press.window == *window)
        {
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
    }

    pub(crate) fn finish_frame_press(&mut self, time: u32, origin: Option<InputOrigin>) {
        let Some(press) = self.x11_caption_press.take() else {
            return;
        };
        if press.action == CaptionAction::Move {
            self.finish_title_click(time, origin);
            return;
        }
        self.needs_redraw = true;
        let pointer = self.seat.get_pointer().unwrap();
        if !press.armed
            || origin != press.origin
            || self.system_keys.remote_input_cleanup
            || ((press.window.toplevel().is_some() || self.system_caption_ready)
                && (self.ime_gate.focus_epoch() != press.focus_epoch
                    || pointer.is_grabbed()
                    || self.popup_grab.is_some()
                    || !self.cursor.inside
                    || self.overview.scene.is_some()
                    || self.switcher.active))
        {
            return;
        }
        if self
            .frame_action_at(pointer.current_location())
            .is_some_and(|(window, action)| window == press.window && action == press.action)
        {
            self.activate_frame_action(&press.window, press.action);
        }
    }

    pub(crate) fn begin_frame_press(
        &mut self,
        button: u32,
        hit: Option<(Window, CaptionAction)>,
        time: u32,
        origin: Option<InputOrigin>,
    ) -> bool {
        if button != 0x110 {
            self.x11_title_clicks = TitleClicks::default();
            if let Some(press) = self.x11_caption_press.as_mut() {
                press.armed = false;
            }
            return false;
        }
        self.cancel_x11_caption_touch();
        let pointer = self.seat.get_pointer().unwrap();
        let location = pointer.current_location();
        self.needs_redraw |= hit.is_some();
        self.x11_caption_press = None;
        let Some((window, action)) = hit.filter(|_| !pointer.is_grabbed()) else {
            self.x11_title_clicks = TitleClicks::default();
            return false;
        };
        if action == CaptionAction::Move && self.pressed_pointer_buttons.len() == 1 {
            self.x11_title_clicks.held = Some(TitleClick {
                window: window.clone(),
                origin,
                position: location,
                time,
            });
        } else {
            self.x11_title_clicks = TitleClicks::default();
        }
        if action == CaptionAction::Move
            && self.begin_frame_move(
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
            focus_epoch: self.ime_gate.focus_epoch(),
        });
        true
    }

    pub(crate) fn finish_title_click(&mut self, time: u32, origin: Option<InputOrigin>) {
        let Some(click) = self.x11_title_clicks.held.take() else {
            return;
        };
        let previous = self.x11_title_clicks.previous.take();
        let location = self.seat.get_pointer().unwrap().current_location();
        if click.origin != origin
            || time.wrapping_sub(click.time) > TITLE_CLICK_MS
            || !click.near(location)
            || !self
                .frame_action_at(location)
                .is_some_and(|(window, action)| {
                    window == click.window && action == CaptionAction::Move
                })
        {
            return;
        }
        let surface = click.window.x11_surface();
        let action = match self.title_bar_double_click {
            TitleBarDoubleClick::Fill
                if surface.is_none_or(|s| s.server_caption_can_maximize()) =>
            {
                CaptionAction::Maximize
            }
            TitleBarDoubleClick::Minimize
                if surface.is_none_or(|s| s.server_caption_can_minimize()) =>
            {
                CaptionAction::Minimize
            }
            _ => return,
        };
        if previous.is_some_and(|last| {
            last.window == click.window
                && last.origin == origin
                && time.wrapping_sub(last.time) <= TITLE_CLICK_MS
                && last.near(click.position)
        }) {
            self.activate_frame_action(&click.window, action);
        } else {
            self.x11_title_clicks.previous = Some(click);
        }
    }
}
