// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
use crate::{
    pointer_focus::PointerFocus,
    tiling::{fit_wayland_size, LayoutDrag},
    window_layout::WindowFit,
    window_state::fit_window_origin,
    Luma,
};
use smithay::{
    desktop::Window,
    input::pointer::{
        AxisFrame, ButtonEvent, GestureHoldBeginEvent, GestureHoldEndEvent, GesturePinchBeginEvent,
        GesturePinchEndEvent, GesturePinchUpdateEvent, GestureSwipeBeginEvent,
        GestureSwipeEndEvent, GestureSwipeUpdateEvent, GrabStartData as PointerGrabStartData,
        MotionEvent, PointerGrab, PointerInnerHandle, RelativeMotionEvent,
    },
    output::Output,
    utils::{Logical, Point, Rectangle, Size},
};
use std::{
    cell::{Cell, RefCell},
    collections::HashSet,
};

use super::WindowAlignment;

#[derive(Clone, Copy)]
pub(crate) struct TitleMove {
    pub rect: Rectangle<i32, Logical>,
    pub start: Point<f64, Logical>,
    pub anchor: Option<Point<f64, Logical>>,
    pub layout_drag: Option<LayoutDrag>,
}

#[derive(Clone, Copy, Default)]
pub(crate) struct MovePointerRemap {
    start_offset: Point<f64, Logical>,
    pending_position: Option<Point<f64, Logical>>,
}

pub struct MoveSurfaceGrab {
    pub start_data: PointerGrabStartData<Luma>,
    /// None drains a cancelled press sequence until all buttons are released.
    pub window: Option<Window>,
    pub initial_window_rect: Rectangle<i32, Logical>,
    pub(crate) pointer_remap: Cell<MovePointerRemap>,
    pub(crate) alignment: WindowAlignment,
    pub presentation_anchor: Option<Point<f64, Logical>>,
    pub initial_output: Option<Output>,
    pub initial_work_area: Option<Rectangle<i32, Logical>>,
    pub deferred_output_fits: RefCell<HashSet<(i32, i32)>>,
    pub layout_drag: Option<LayoutDrag>,
    pub save_move: bool,
}

impl MoveSurfaceGrab {
    fn title_move(&self) -> TitleMove {
        TitleMove {
            rect: self.initial_window_rect,
            start: self.start_data.location + self.pointer_remap.get().start_offset,
            anchor: self.presentation_anchor,
            layout_drag: self.layout_drag,
        }
    }

    pub(crate) fn move_to_pointer(&mut self, data: &mut Luma, location: Point<f64, Logical>) {
        let Some(window) = self.window.as_ref() else {
            data.clear_tile_preview();
            return;
        };
        if data.x11_title_clicks.holding(window) {
            return;
        }
        data.move_window_from_title(
            window,
            self.title_move(),
            location,
            &mut self.alignment,
            true,
        );
    }

    pub(crate) fn note_deferred_output_fit(&self, window: &Window, bounds: Size<i32, Logical>) {
        let original = self.initial_window_rect.size;
        if let Some(fitted) =
            fit_wayland_size(window, original, bounds).filter(|size| *size != original)
        {
            self.deferred_output_fits
                .borrow_mut()
                .insert((fitted.w, fitted.h));
        }
    }
}

impl Luma {
    pub(crate) fn cancel_interactive_move(&mut self) -> bool {
        let Some((window, initial, output, previous_area)) =
            self.with_held_floating_move(|grab, window| {
                (
                    window.clone(),
                    grab.initial_window_rect,
                    grab.initial_output.clone(),
                    grab.initial_work_area,
                )
            })
        else {
            return self.cancel_layout_drag();
        };
        if self.space.element_location(&window).is_none() {
            return false;
        }
        self.clear_tile_preview();
        self.restore_floating_move(&window, initial, output.as_ref(), previous_area);
        self.cancel_window_interactions(&window);
        true
    }

    fn restore_floating_move(
        &mut self,
        window: &Window,
        mut initial: Rectangle<i32, Logical>,
        output: Option<&Output>,
        previous_area: Option<Rectangle<i32, Logical>>,
    ) {
        // Until release, the old coordinates belong to the source output.
        // A moving seam can put those coordinates on another display.
        let area = output
            .and_then(|output| self.output_work_area(output))
            .or_else(|| self.work_area());
        initial.loc = if let Some((previous, area)) = previous_area.zip(area) {
            initial.loc += area.loc - previous.loc;
            if previous != area && self.can_restore_floating_position(window) {
                self.restore_floating_position(window, initial, area)
            } else {
                fit_window_origin(initial, area)
            }
        } else {
            self.clamp_window_location(window, initial.loc)
        };
        self.move_x11_floating_window(window, initial);
        self.relocate_window(window, initial.loc);
    }

    pub(crate) fn with_held_floating_move<T>(
        &self,
        f: impl FnOnce(&MoveSurfaceGrab, &Window) -> T,
    ) -> Option<T> {
        self.seat.get_pointer()?.with_grab(|_, grab| {
            let grab = grab
                .downcast_ref::<MoveSurfaceGrab>()
                .filter(|grab| grab.layout_drag.is_none())?;
            Some(f(grab, grab.window.as_ref()?))
        })?
    }

    pub(crate) fn rebase_held_floating_move(&self, location: Point<f64, Logical>) {
        let Some(pointer) = self.seat.get_pointer() else {
            return;
        };
        let offset = location - pointer.current_location();
        self.with_held_floating_move(|grab, _| {
            let mut remap = grab.pointer_remap.get();
            remap.start_offset += offset;
            remap.pending_position = Some(location);
            grab.pointer_remap.set(remap);
        });
    }

    pub(crate) fn refresh_held_drag_preview(&mut self) {
        let Some(pointer) = self.seat.get_pointer() else {
            return;
        };
        let position = pointer.current_location();
        let target = pointer
            .with_grab(|_, grab| {
                let moving = grab.downcast_ref::<MoveSurfaceGrab>()?;
                let window = moving.window.as_ref()?;
                let start = moving.start_data.location + moving.pointer_remap.get().start_offset;
                (position != start && !self.x11_title_clicks.holding(window))
                    .then(|| window.clone())
            })
            .flatten();
        if let Some(window) = target {
            self.update_tile_preview(&window, position);
        }
    }

    pub(crate) fn move_window_from_title(
        &mut self,
        window: &Window,
        motion: TitleMove,
        location: Point<f64, Logical>,
        alignment: &mut WindowAlignment,
        acquire: bool,
    ) {
        let delta = location - motion.start;
        let tile_zone = self.pointer_in_drag_layout_zone(location);
        if let Some(mut drag) = motion.layout_drag {
            if self.active_layout_drag(window) {
                let mut adjusted = location;
                // Use the presented mode. XWayland may still have a position-only
                // configure pending after the original floating buffer arrives.
                if !tile_zone
                    && self.window_tile(window).is_none()
                    && !self.window_is_maximized(window)
                {
                    drag.pointer = location;
                    let size = window.geometry().size;
                    let proposed = Rectangle::new(drag.location(size), size);
                    adjusted += alignment
                        .offset(self, window, location, proposed, acquire)
                        .to_f64();
                } else {
                    alignment.clear();
                }
                self.move_layout_drag(window, adjusted);
            } else {
                const DETACH_DISTANCE: f64 = 8.0;
                if delta.x.hypot(delta.y) < DETACH_DISTANCE {
                    return;
                }
                drag.pointer = location;
                if !self.begin_layout_drag(window, drag) {
                    return;
                }
            }
            if acquire {
                self.update_tile_preview(window, location);
            }
            return;
        }
        let size = window.geometry().size;
        let fitted_target = motion.anchor.and_then(|anchor| {
            self.output_at(location)
                .and_then(|output| self.output_work_area(output))
                .map(|area| (anchor, self.ssd_client_area(window, area)))
        });
        let new_location = match fitted_target {
            Some((anchor, area)) => {
                // Use the pointer's display during a fitted title drag. Raw
                // oversized geometry can cross the seam before the pointer.
                let rect = Rectangle::new(area.loc, size);
                let scale = WindowFit::floating(window, rect, area).map_or(1.0, |fit| fit.scale);
                let location = (location - anchor.upscale(scale)).to_i32_round();
                let presented_size = size.to_f64().upscale(scale).to_i32_ceil();
                fit_window_origin(Rectangle::new(location, presented_size), area)
            }
            None => (motion.rect.loc.to_f64() + delta).to_i32_round(),
        };
        let mut proposed = Rectangle::new(new_location, size);
        if !tile_zone {
            proposed.loc += alignment.offset(self, window, location, proposed, acquire);
        } else {
            alignment.clear();
        }
        self.move_x11_floating_window(window, proposed);
        self.map_window_with_scale(window, proposed.loc);
        if acquire {
            self.update_tile_preview(window, location);
        }
    }
}

impl PointerGrab<Luma> for MoveSurfaceGrab {
    fn motion(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        _focus: Option<(PointerFocus, Point<f64, Logical>)>,
        event: &MotionEvent,
    ) {
        // While the grab is active, no client has pointer focus.
        handle.motion(data, None, event);
        let mut remap = self.pointer_remap.get();
        if let Some(location) = remap.pending_position.take() {
            self.pointer_remap.set(remap);
            // Remap the cursor without moving the window or arming a tile drop.
            if location == event.location {
                return;
            }
        }
        if self
            .window
            .as_ref()
            .is_some_and(|w| !data.mapped_windows.contains(w))
        {
            self.window = None;
        }
        self.move_to_pointer(data, event.location);
    }

    fn relative_motion(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        focus: Option<(PointerFocus, Point<f64, Logical>)>,
        event: &RelativeMotionEvent,
    ) {
        handle.relative_motion(data, focus, event);
    }

    fn button(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &ButtonEvent,
    ) {
        handle.button(data, event);

        // The button is a button code as defined in the
        // Linux kernel's linux/input-event-codes.h header file, e.g. BTN_LEFT.
        const BTN_LEFT: u32 = 0x110;

        if (self.window.is_none() && handle.current_pressed().is_empty())
            || (self.window.is_some() && !handle.current_pressed().contains(&BTN_LEFT))
        {
            if let Some(window) = &self.window {
                if let Some((layout, output)) =
                    data.drag_layout_at_release(window, handle.current_location())
                {
                    data.clear_tile_preview();
                    data.arrange_window(window, layout, self.initial_window_rect, Some(output));
                } else if data.tile_preview.is_none() {
                    if self.alignment.active() {
                        data.move_window_from_title(
                            window,
                            self.title_move(),
                            handle.current_location(),
                            &mut self.alignment,
                            false,
                        );
                    }
                    data.finish_layout_drag(window, true);
                    self.save_move = self.layout_drag.is_none()
                        && data
                            .space
                            .element_location(window)
                            .is_some_and(|location| location != self.initial_window_rect.loc);
                }
            }
            handle.unset_grab(self, data, event.serial, event.time, true);
        }
    }

    fn axis(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        details: AxisFrame,
    ) {
        handle.axis(data, details)
    }

    fn frame(&mut self, data: &mut Luma, handle: &mut PointerInnerHandle<'_, Luma>) {
        handle.frame(data);
    }

    fn gesture_swipe_begin(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GestureSwipeBeginEvent,
    ) {
        handle.gesture_swipe_begin(data, event)
    }

    fn gesture_swipe_update(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GestureSwipeUpdateEvent,
    ) {
        handle.gesture_swipe_update(data, event)
    }

    fn gesture_swipe_end(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GestureSwipeEndEvent,
    ) {
        handle.gesture_swipe_end(data, event)
    }

    fn gesture_pinch_begin(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GesturePinchBeginEvent,
    ) {
        handle.gesture_pinch_begin(data, event)
    }

    fn gesture_pinch_update(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GesturePinchUpdateEvent,
    ) {
        handle.gesture_pinch_update(data, event)
    }

    fn gesture_pinch_end(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GesturePinchEndEvent,
    ) {
        handle.gesture_pinch_end(data, event)
    }

    fn gesture_hold_begin(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GestureHoldBeginEvent,
    ) {
        handle.gesture_hold_begin(data, event)
    }

    fn gesture_hold_end(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GestureHoldEndEvent,
    ) {
        handle.gesture_hold_end(data, event)
    }

    fn start_data(&self) -> &PointerGrabStartData<Luma> {
        &self.start_data
    }

    fn unset(&mut self, data: &mut Luma) {
        data.set_operation_cursor(None);
        if let Some(window) = self.window.as_ref().filter(|_| self.layout_drag.is_some()) {
            data.finish_layout_drag(window, false);
        } else if let Some(window) = self
            .window
            .as_ref()
            .filter(|w| data.mapped_windows.contains(*w))
        {
            if data
                .tile_preview
                .as_ref()
                .is_some_and(|p| p.window == *window)
                && data.space.element_location(window).is_some()
            {
                // A refused tile drop still belongs to the starting output.
                data.restore_floating_move(
                    window,
                    self.initial_window_rect,
                    self.initial_output.as_ref(),
                    self.initial_work_area,
                );
            }
            if self.initial_work_area != data.window_work_area(window)
                || !self.deferred_output_fits.get_mut().is_empty()
            {
                // Reflow after Smithay releases the pointer lock, including when an
                // output changed in place while this drag was held.
                let dragged = window;
                let window = dragged.clone();
                let save_move = self.save_move;
                let original = self.initial_window_rect.size;
                let deferred_fits = std::mem::take(self.deferred_output_fits.get_mut());
                let fit = data.loop_handle.insert_idle(move |state| {
                    state.window_store.begin_move_fit(&window);
                    if save_move {
                        state.window_store.set_floating_offset(&window, None);
                    }
                    // A Wayland client may have fitted itself to an earlier or
                    // current work area while the compositor deferred its own fit.
                    let before_fit = state.retained_geometry(&window).and_then(|rect| {
                        let matches_current_area = state
                            .window_work_area(&window)
                            .is_some_and(|area| rect.size == original.clamp((0, 0), area.size));
                        (window.toplevel().is_some()
                            && (matches_current_area
                                || deferred_fits.contains(&(rect.size.w, rect.size.h))))
                        .then_some(original)
                    });
                    if !state.reflow_floating_window_from(&window, before_fit)
                        && window.toplevel().is_some()
                        && !state.window_is_constrained(&window)
                    {
                        if let Some(location) = state.space.element_location(&window) {
                            let position = state.clamp_window_location(&window, location);
                            if position != location {
                                state.relocate_window(&window, position);
                            }
                        }
                    }
                    if save_move {
                        state.save_moved_window_placement(&window);
                    }
                });
                data.window_store.defer_move_fit(dragged, fit);
            } else if self.save_move {
                data.save_moved_window_placement(window);
            }
        }
        data.clear_tile_preview();
    }
}
