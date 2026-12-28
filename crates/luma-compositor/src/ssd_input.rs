//! Wayland server decoration hit testing in the same logical geometry as painting.
//! Pointer and touch ownership, move and resize use the existing frame grabs.
use crate::{
    grabs::resize_grab::ResizeEdge, placement_protocol::Control, tiling::wayland_size_limits,
    xdg_decoration::frame_rect, Luma,
};
use smithay::{
    desktop::Window,
    utils::{Logical, Point, Rectangle},
};

#[derive(Default)]
pub(crate) struct SsdInput {
    // Only for damage. Always resolve the target again when pressing or releasing.
    hover: Option<Window>,
}

#[derive(Clone, Copy, Eq, PartialEq, Debug)]
pub(crate) enum CaptionAction {
    Move,
    Close,
    Minimize,
    Maximize,
    Fullscreen,
    Disabled,
}

fn button_at(rect: Rectangle<i32, Logical>, point: Point<f64, Logical>) -> Option<usize> {
    let p = point - rect.loc.to_f64();
    if !rect.to_f64().contains(point) || !(12.0..72.0).contains(&p.x) || !(9.0..29.0).contains(&p.y)
    {
        return None;
    }
    Some(((p.x - 12.0) / 20.0) as usize)
}

impl Luma {
    fn ssd_green_action(&self) -> CaptionAction {
        if self
            .seat
            .get_keyboard()
            .is_some_and(|k| k.modifier_state().alt)
        {
            CaptionAction::Maximize
        } else {
            CaptionAction::Fullscreen
        }
    }

    pub(crate) fn ssd_buttons(&self, window: &Window) -> [bool; 3] {
        let controls = self.window_controls(window, self.modal_target(window) != *window);
        let green = match self.ssd_green_action() {
            CaptionAction::Maximize if controls.applied.axes == (true, true) => Control::Unmaximize,
            CaptionAction::Maximize => Control::Maximize,
            _ => Control::Fullscreen,
        };
        [
            self.can_request_window_close(window),
            controls.available.contains(Control::Minimize),
            controls.available.contains(green),
        ]
    }

    pub(crate) fn ssd_caption_action(
        &self,
        window: &Window,
        pos: Point<f64, Logical>,
    ) -> Option<CaptionAction> {
        let rect = frame_rect(self, window)?;
        if !rect.to_f64().contains(pos) || self.surface_under(pos).is_some() {
            return None;
        }
        let Some(index) = button_at(rect, pos) else {
            return Some(CaptionAction::Move);
        };
        if !self.ssd_buttons(window)[index] {
            return Some(CaptionAction::Disabled);
        }
        Some(match index {
            0 => CaptionAction::Close,
            1 => CaptionAction::Minimize,
            _ => self.ssd_green_action(),
        })
    }

    pub(crate) fn forget_ssd_window(&mut self, window: &Window) {
        if self.ssd_input.hover.as_ref() == Some(window) {
            self.ssd_input.hover = None;
            self.needs_redraw = true;
        }
        if self
            .touch_sequence
            .caption
            .as_ref()
            .is_some_and(|touch| touch.targets(window))
        {
            self.cancel_x11_caption_touch();
        }
        self.disarm_frame_press(window);
    }

    pub(crate) fn ssd_motion(&mut self, position: Option<Point<f64, Logical>>) {
        if self.ssd_windows.is_empty() {
            return;
        }
        let next = position.and_then(|pos| {
            let (window, _) = self.window_under(pos)?;
            let rect = frame_rect(self, window)?;
            button_at(rect, pos)?;
            Some(window.clone())
        });
        self.needs_redraw |= self.ssd_input.hover != next;
        self.ssd_input.hover = next;
    }

    pub(crate) fn ssd_feedback(&self, window: &Window) -> (bool, Option<usize>) {
        let Some(pointer) = self.seat.get_pointer() else {
            return (false, None);
        };
        if !self.cursor.inside || pointer.is_grabbed() || self.modal_target(window) != *window {
            return (false, None);
        }
        let pos = pointer.current_location();
        let Some(index) = frame_rect(self, window).and_then(|rect| button_at(rect, pos)) else {
            return (false, None);
        };
        if !self
            .window_under(pos)
            .is_some_and(|(target, _)| target == window)
        {
            return (false, None);
        }
        let Some(action) = self.ssd_caption_action(window, pos) else {
            return (false, None);
        };
        let held = action != CaptionAction::Disabled && self.frame_action_held(window, action);
        (true, held.then_some(index))
    }

    pub(crate) fn ssd_resize_edges(&self, window: &Window, pos: Point<f64, Logical>) -> ResizeEdge {
        let Some(rect) = frame_rect(self, window) else {
            return ResizeEdge::empty();
        };
        let x = pos.x - rect.loc.x as f64;
        let y = pos.y - rect.loc.y as f64;
        let w = rect.size.w as f64;
        // Use the projected global content corners, including fractional
        // rounding, rather than projecting a window-local rectangle.
        let Some(geometry) = self.space.element_geometry(window) else {
            return ResizeEdge::empty();
        };
        let content = self
            .presentation_fit(window)
            .map_or(geometry, |fit| fit.projected_rect(geometry));
        let h = f64::from(rect.size.h) + f64::from(content.size.h);
        let mut edges = ResizeEdge::empty();
        const MARGIN: f64 = 5.0;
        if x < -MARGIN
            || y < -MARGIN
            || x >= w + MARGIN
            || y >= h + MARGIN
            || self.window_is_constrained(window)
            || self.modal_target(window) != *window
            || self
                .window_layouts
                .get(window)
                .is_some_and(|l| l.is_pending())
        {
            return edges;
        }
        let Some((min, max)) = wayland_size_limits(window) else {
            return edges;
        };
        if max.w <= 0 || max.w > min.w {
            if x < 0.0 || (x < MARGIN && y < f64::from(rect.size.h)) {
                edges |= ResizeEdge::LEFT;
            } else if x >= w || (x >= w - MARGIN && y < f64::from(rect.size.h)) {
                edges |= ResizeEdge::RIGHT;
            }
        }
        if max.h <= 0 || max.h > min.h {
            if y < MARGIN {
                edges |= ResizeEdge::TOP;
            } else if y >= h {
                edges |= ResizeEdge::BOTTOM;
            }
        }
        // A client popup may legitimately cross the upper rim.
        if !edges.is_empty() && rect.to_f64().contains(pos) && self.surface_under(pos).is_some() {
            return ResizeEdge::empty();
        }
        edges
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn caption_hit_regions_do_not_overlap_or_extend_into_the_client() {
        let rect = Rectangle::new((110, 42).into(), (250, 38).into());
        for (x, index) in [
            (11.9, None),
            (12., Some(0)),
            (31.9, Some(0)),
            (32., Some(1)),
            (52., Some(2)),
            (72., None),
        ] {
            assert_eq!(button_at(rect, (110. + x, 61.).into()), index);
        }
        for y in [50.99, 71., 80.] {
            assert_eq!(button_at(rect, (132., y).into()), None);
        }
    }
}
