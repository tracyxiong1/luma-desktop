// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
use crate::{pointer_focus::PointerFocus, Luma};
use smithay::{
    desktop::Window,
    input::pointer::{
        AxisFrame, ButtonEvent, CursorIcon, GestureHoldBeginEvent, GestureHoldEndEvent,
        GesturePinchBeginEvent, GesturePinchEndEvent, GesturePinchUpdateEvent,
        GestureSwipeBeginEvent, GestureSwipeEndEvent, GestureSwipeUpdateEvent,
        GrabStartData as PointerGrabStartData, MotionEvent, PointerGrab, PointerInnerHandle,
        RelativeMotionEvent,
    },
    output::Output,
    reexports::{
        wayland_protocols::xdg::shell::server::xdg_toplevel,
        wayland_server::protocol::wl_surface::WlSurface,
    },
    utils::{Logical, Point, Rectangle, Serial, Size},
    wayland::{
        compositor,
        shell::xdg::{SurfaceCachedState, XdgToplevelSurfaceData},
    },
};
use std::cell::{Cell, RefCell};

use super::WindowAlignment;

bitflags::bitflags! {
    #[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
    pub struct ResizeEdge: u32 {
        const TOP          = 0b0001;
        const BOTTOM       = 0b0010;
        const LEFT         = 0b0100;
        const RIGHT        = 0b1000;

        const TOP_LEFT     = Self::TOP.bits() | Self::LEFT.bits();
        const BOTTOM_LEFT  = Self::BOTTOM.bits() | Self::LEFT.bits();

        const TOP_RIGHT    = Self::TOP.bits() | Self::RIGHT.bits();
        const BOTTOM_RIGHT = Self::BOTTOM.bits() | Self::RIGHT.bits();
    }
}

impl From<xdg_toplevel::ResizeEdge> for ResizeEdge {
    #[inline]
    fn from(x: xdg_toplevel::ResizeEdge) -> Self {
        Self::from_bits(x as u32).unwrap()
    }
}

impl ResizeEdge {
    pub(crate) fn cursor(self) -> CursorIcon {
        match self {
            Self::TOP | Self::BOTTOM => CursorIcon::NsResize,
            Self::LEFT | Self::RIGHT => CursorIcon::EwResize,
            Self::TOP_LEFT | Self::BOTTOM_RIGHT => CursorIcon::NwseResize,
            Self::TOP_RIGHT | Self::BOTTOM_LEFT => CursorIcon::NeswResize,
            _ => CursorIcon::Default,
        }
    }
}

pub struct ResizeSurfaceGrab {
    start_data: PointerGrabStartData<Luma>,
    window: Window,

    edges: ResizeEdge,

    initial_rect: Rectangle<i32, Logical>,
    preference: ResizePreference,
    output_displacement: Cell<Point<i32, Logical>>,
    motion: Cell<ResizeMotion>,
    presentation_scale: f64,
    last_window_size: Size<i32, Logical>,
    initial_x11_work_area: Option<Rectangle<i32, Logical>>,
    alignment: WindowAlignment,
}

#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
struct ResizePreference {
    size: Option<Size<i32, Logical>>,
    offset: Option<Point<i32, Logical>>,
}

#[derive(Clone, Copy)]
struct ResizeMotion {
    position: Point<f64, Logical>,
    delta: Point<f64, Logical>,
}

impl ResizeMotion {
    fn delta_at(self, position: Point<f64, Logical>) -> Point<f64, Logical> {
        self.delta + (position - self.position)
    }
}

impl Luma {
    pub(crate) fn held_resize_window(&self) -> Option<Window> {
        self.seat.get_pointer()?.with_grab(|_, grab| {
            let resize = grab.downcast_ref::<ResizeSurfaceGrab>()?;
            Some(resize.window.clone())
        })?
    }

    pub(crate) fn rebase_held_resize(
        &mut self,
        window: &Window,
        displacement: Point<i32, Logical>,
        remapped_pointer: Option<Point<f64, Logical>>,
    ) {
        let Some(pointer) = self.seat.get_pointer() else {
            return;
        };
        let current = pointer.current_location();
        let rebased = pointer.with_grab(|_, grab| {
            let Some(grab) = grab
                .downcast_ref::<ResizeSurfaceGrab>()
                .filter(|grab| grab.window() == window)
            else {
                return false;
            };
            if let Some(position) = remapped_pointer {
                grab.motion.set(ResizeMotion {
                    position,
                    delta: grab.motion.get().delta_at(current),
                });
            }
            grab.output_displacement
                .set(grab.output_displacement.get() + displacement);
            if let Some(top) = window.toplevel() {
                ResizeSurfaceState::with(top.wl_surface(), |state| {
                    if let ResizeSurfaceState::Resizing { initial_rect, .. } = state {
                        initial_rect.loc += displacement;
                    }
                });
            }
            true
        });
        if rebased == Some(true) && displacement != Point::default() {
            if let Some(x11) = window.x11_surface() {
                let mut rect = x11.geometry();
                rect.loc += displacement;
                let _ = x11.configure(rect);
            }
            if let Some(position) = self.space.element_location(window) {
                self.relocate_window(window, position + displacement);
            }
        }
    }

    pub(crate) fn cancel_interactive_resize(&mut self) -> bool {
        self.cancel_resize(false)
    }

    pub(crate) fn cancel_resize_for_output_change(&mut self) {
        self.cancel_resize(true);
    }

    fn cancel_resize(&mut self, output_changed: bool) -> bool {
        let Some(pointer) = self.seat.get_pointer() else {
            return false;
        };
        let Some((window, initial_rect, edges, resized, initial_x11_work_area, preference)) =
            pointer
                .with_grab(|_, grab| {
                    let resize = grab.downcast_ref::<ResizeSurfaceGrab>()?;
                    Some((
                        resize.window.clone(),
                        resize.initial_rect(),
                        resize.edges,
                        resize.last_window_size != resize.initial_rect.size,
                        resize.initial_x11_work_area,
                        resize.preference,
                    ))
                })
                .flatten()
        else {
            return false;
        };
        let wayland = window.toplevel().map(|top| {
            (
                top,
                ResizeSurfaceState::active_frame(top.wl_surface(), initial_rect.size),
            )
        });
        let output = self.window_store.resize_output(&window).cloned();
        let refit = self.window_work_area(&window) != initial_x11_work_area;
        // The cancelled grab drains the old press with no client focus.
        self.cancel_window_interactions(&window);
        if let Some((top, mut frame)) = wayland {
            if self.mapped_windows.contains(&window)
                && !self.window_is_constrained(&window)
                && !self
                    .window_layouts
                    .get(&window)
                    .is_some_and(|layout| layout.is_pending())
            {
                top.with_pending_state(|state| {
                    state.states.unset(xdg_toplevel::State::Resizing);
                    state.size = Some(initial_rect.size);
                });
                let final_configure = crate::gtk_shell::send_configure(top);
                frame.deferred_output_reflow |= output_changed;
                ResizeSurfaceState::with(top.wl_surface(), |state| {
                    *state = ResizeSurfaceState::WaitingForLastCommit {
                        edges,
                        initial_rect,
                        final_configure,
                        target_size: initial_rect.size,
                        frame,
                        save_placement: false,
                        preference,
                    };
                });
                if let Some(output) = output {
                    self.window_store.pin_resize_output(&window, output);
                }
                self.needs_redraw = true;
            }
        } else if resized || refit || preference != ResizePreference::default() {
            self.restore_x11_resize(&window, initial_rect, output, refit, preference);
        }
        true
    }

    fn restore_x11_resize(
        &mut self,
        window: &Window,
        mut rect: Rectangle<i32, Logical>,
        output: Option<Output>,
        refit: bool,
        preference: ResizePreference,
    ) {
        rect.size = preference.size.unwrap_or(rect.size);
        if let Some(offset) = preference.offset {
            self.window_store.set_floating_offset(window, Some(offset));
        }
        self.finish_x11_resize(
            window,
            rect,
            output,
            true,
            refit || preference != ResizePreference::default(),
        );
    }
}

impl ResizeSurfaceGrab {
    pub fn window(&self) -> &Window {
        &self.window
    }

    fn initial_rect(&self) -> Rectangle<i32, Logical> {
        Rectangle::new(
            self.initial_rect.loc + self.output_displacement.get(),
            self.initial_rect.size,
        )
    }

    fn rect_for_size(&self, size: Size<i32, Logical>) -> Rectangle<i32, Logical> {
        let mut location = self.initial_rect().loc;
        if self.edges.intersects(ResizeEdge::LEFT) {
            location.x += self.initial_rect.size.w - size.w;
        }
        if self.edges.intersects(ResizeEdge::TOP) {
            location.y += self.initial_rect.size.h - size.h;
        }
        Rectangle::new(location, size)
    }

    pub fn start(
        data: &mut Luma,
        start_data: PointerGrabStartData<Luma>,
        serial: Serial,
        window: Window,
        edges: ResizeEdge,
        initial_window_rect: Rectangle<i32, Logical>,
    ) {
        use smithay::input::pointer::Focus;

        let initial_rect = initial_window_rect;
        let initial_x11_work_area = window
            .x11_surface()
            .and_then(|_| data.window_work_area(&window));
        let output = data.window_output(&window).cloned();
        let presentation_scale = data.presentation_fit(&window).map_or(1.0, |fit| fit.scale);
        let size = data.window_layouts.get(&window).and_then(|layout| {
            let preferred = layout.preferred_floating_size(initial_rect);
            (preferred != initial_rect.size).then_some(preferred)
        });
        let preference = ResizePreference {
            size,
            offset: data.window_store.take_floating_offset(&window),
        };
        data.window_placements.cancel_secondary_restore(&window);
        let suspended_fit = data.cancel_output_fit(&window);
        let motion = Cell::new(ResizeMotion {
            position: start_data.location,
            delta: Point::default(),
        });
        let grab = Self {
            start_data,
            window: window.clone(),
            edges,
            initial_rect,
            preference,
            output_displacement: Cell::new(Point::default()),
            motion,
            presentation_scale,
            last_window_size: initial_rect.size,
            initial_x11_work_area,
            alignment: WindowAlignment::default(),
        };
        data.seat
            .get_pointer()
            .unwrap()
            .set_grab(data, grab, serial, Focus::Clear);

        if let Some(top) = window.toplevel() {
            ResizeSurfaceState::with(top.wl_surface(), |state| {
                *state = ResizeSurfaceState::Resizing {
                    edges,
                    initial_rect,
                    frame: ResizeFrame::new(PaintedSize::initial(initial_rect.size)),
                };
            });
            top.with_pending_state(|state| {
                state.states.set(xdg_toplevel::State::Resizing);
                if suspended_fit {
                    state.size = Some(initial_rect.size);
                }
            });
            crate::gtk_shell::send_pending_configure(top);
        }

        if let Some(output) = output {
            data.window_store.pin_resize_output(&window, output);
        }
        data.set_operation_cursor(Some(edges.cursor()));
    }
    fn resize_to_pointer(&mut self, data: &mut Luma, position: Point<f64, Logical>, acquire: bool) {
        if !data.mapped_windows.contains(&self.window) {
            return;
        }

        let delta = self
            .motion
            .get()
            .delta_at(position)
            .downscale(self.presentation_scale);
        let edges = self.edges;
        let horizontal = edges.intersects(ResizeEdge::LEFT | ResizeEdge::RIGHT);
        let vertical = edges.intersects(ResizeEdge::TOP | ResizeEdge::BOTTOM);
        let sign = |edge| if edges.contains(edge) { -1 } else { 1 };
        let wanted_axis = |size, moving, delta, leading| {
            if moving {
                ((f64::from(size) + delta * f64::from(sign(leading))) as i32).max(1)
            } else {
                size
            }
        };
        let wanted = Size::from((
            wanted_axis(
                self.initial_rect.size.w,
                horizontal,
                delta.x,
                ResizeEdge::LEFT,
            ),
            wanted_axis(self.initial_rect.size.h, vertical, delta.y, ResizeEdge::TOP),
        ));
        let proposed = self.rect_for_size(wanted);
        let mut correction = Point::default();
        // Fitted windows retain their existing resize behavior while the
        // visible size and requested client size use different scales.
        if self.presentation_scale == 1.0 {
            correction = self
                .alignment
                .resize_offset(data, &self.window, proposed, edges, acquire);
        }
        let correction = [
            correction.x * sign(ResizeEdge::LEFT),
            correction.y * sign(ResizeEdge::TOP),
        ];
        let held = self.alignment.held_axes();

        let previous = self.last_window_size;
        if let Some(x11) = self.window.x11_surface() {
            let Some((size, held)) = aligned_size(wanted, correction, held, |size| {
                crate::x11_layout::constrain_x11_resize(x11, size, previous, horizontal, vertical)
            }) else {
                self.alignment.clear();
                return;
            };
            let rect = self.rect_for_size(size);
            if x11.geometry() != rect {
                if x11.configure(rect).is_err() {
                    self.alignment.clear();
                    return;
                }
                data.map_window_with_scale(&self.window, rect.loc);
            }
            self.last_window_size = size;
            self.alignment.retain_axes(held);
            return;
        }
        let xdg = self.window.toplevel().unwrap();
        let (min_size, max_size) = compositor::with_states(xdg.wl_surface(), |states| {
            let mut guard = states.cached_state.get::<SurfaceCachedState>();
            let data = guard.current();
            (data.min_size, data.max_size)
        });

        let min_width = min_size.w.max(1);
        let min_height = min_size.h.max(1);

        let max_width = if max_size.w == 0 {
            i32::MAX
        } else {
            max_size.w
        };
        let max_height = if max_size.h == 0 {
            i32::MAX
        } else {
            max_size.h
        };

        let result = aligned_size(wanted, correction, held, |size| {
            Some(Size::from((
                size.w.max(min_width).min(max_width),
                size.h.max(min_height).min(max_height),
            )))
        });
        let (size, held) = result.expect("Wayland resize constraints always produce a size");
        self.last_window_size = size;
        self.alignment.retain_axes(held);

        if acquire {
            xdg.with_pending_state(|state| {
                state.states.set(xdg_toplevel::State::Resizing);
                state.size = Some(self.last_window_size);
            });
            crate::gtk_shell::send_pending_configure(xdg);
        }
    }
}

fn aligned_size(
    wanted: Size<i32, Logical>,
    correction: [i32; 2],
    [horizontal, vertical]: [bool; 2],
    constrain: impl Fn(Size<i32, Logical>) -> Option<Size<i32, Logical>>,
) -> Option<(Size<i32, Logical>, [bool; 2])> {
    let use_edges = |[x, y]: [bool; 2]| {
        let width = wanted.w.saturating_add(if x { correction[0] } else { 0 });
        let height = wanted.h.saturating_add(if y { correction[1] } else { 0 });
        let size = constrain((width, height).into())?;
        ((!x || size.w == width) && (!y || size.h == height)).then_some((size, [x, y]))
    };
    if let Some(size) = use_edges([horizontal, vertical]) {
        return Some(size);
    }
    if horizontal && vertical {
        // Coupled X11 constraints can allow one of the two flush edges.
        let first = correction[0].abs() <= correction[1].abs();
        if let Some(size) = use_edges([first, !first]).or_else(|| use_edges([!first, first])) {
            return Some(size);
        }
    }
    (horizontal || vertical)
        .then(|| use_edges([false; 2]))
        .flatten()
}

impl PointerGrab<Luma> for ResizeSurfaceGrab {
    fn motion(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        _focus: Option<(PointerFocus, Point<f64, Logical>)>,
        event: &MotionEvent,
    ) {
        // While the grab is active, no client has pointer focus.
        handle.motion(data, None, event);
        self.resize_to_pointer(data, event.location, true);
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

        if !handle.current_pressed().contains(&BTN_LEFT) {
            if self.alignment.active() {
                self.resize_to_pointer(data, handle.current_location(), false);
            }
            let output = data.window_store.resize_output(&self.window).cloned();
            let refit = data.window_work_area(&self.window) != self.initial_x11_work_area;
            let frame = self.window.toplevel().map_or_else(
                || ResizeFrame::new(PaintedSize::initial(self.initial_rect.size)),
                |top| ResizeSurfaceState::active_frame(top.wl_surface(), self.initial_rect.size),
            );
            // No more buttons are pressed, release the grab.
            handle.unset_grab(self, data, event.serial, event.time, true);

            let Some(xdg) = self.window.toplevel() else {
                let resized = self.last_window_size != self.initial_rect.size;
                if resized {
                    data.finish_x11_resize(
                        &self.window,
                        self.rect_for_size(self.last_window_size),
                        output,
                        false,
                        refit,
                    );
                } else if refit || self.preference != ResizePreference::default() {
                    data.restore_x11_resize(
                        &self.window,
                        self.initial_rect(),
                        output,
                        refit,
                        self.preference,
                    );
                }
                return;
            };
            xdg.with_pending_state(|state| {
                state.states.unset(xdg_toplevel::State::Resizing);
                state.size = Some(self.last_window_size);
            });

            let final_configure = crate::gtk_shell::send_configure(xdg);

            ResizeSurfaceState::with(xdg.wl_surface(), |state| {
                *state = ResizeSurfaceState::WaitingForLastCommit {
                    edges: self.edges,
                    initial_rect: self.initial_rect(),
                    final_configure,
                    target_size: self.last_window_size,
                    frame,
                    save_placement: true,
                    preference: self.preference,
                };
            });
            if let Some(output) = output {
                data.window_store.pin_resize_output(&self.window, output);
            }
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
        data.window_store.take_resize_output(&self.window);
        data.set_operation_cursor(None);
        if let Some(top) = self.window.toplevel() {
            cancel(top.wl_surface());
            top.with_pending_state(|state| {
                state.states.unset(xdg_toplevel::State::Resizing);
            });
        }
    }
}

pub fn cancel(surface: &WlSurface) {
    ResizeSurfaceState::with(surface, |state| *state = ResizeSurfaceState::Idle);
}

pub(crate) fn in_progress(surface: &WlSurface) -> bool {
    compositor::with_states(surface, |states| {
        states
            .data_map
            .get::<RefCell<ResizeSurfaceState>>()
            .is_some_and(|state| *state.borrow() != ResizeSurfaceState::Idle)
    })
}

pub(crate) fn waiting_for_final_frame(surface: &WlSurface) -> bool {
    compositor::with_states(surface, |states| {
        states
            .data_map
            .get::<RefCell<ResizeSurfaceState>>()
            .is_some_and(|state| {
                matches!(
                    *state.borrow(),
                    ResizeSurfaceState::WaitingForLastCommit { .. }
                )
            })
    })
}

pub(crate) fn defer_released_resize_reflow(
    surface: &WlSurface,
    displacement: Point<i32, Logical>,
) -> bool {
    ResizeSurfaceState::with(surface, |state| {
        if let ResizeSurfaceState::WaitingForLastCommit {
            initial_rect,
            frame,
            ..
        } = state
        {
            initial_rect.loc += displacement;
            frame.deferred_output_reflow = true;
            true
        } else {
            false
        }
    })
}

pub(crate) fn defer_output_reflow(surface: &WlSurface) -> bool {
    ResizeSurfaceState::with(surface, |state| match state {
        ResizeSurfaceState::Resizing { frame, .. }
        | ResizeSurfaceState::WaitingForLastCommit { frame, .. } => {
            frame.deferred_output_reflow = true;
            true
        }
        ResizeSurfaceState::Idle => false,
    })
}

#[derive(Debug, Clone, Copy, Eq, PartialEq)]
struct PaintedSize {
    actual: Size<i32, Logical>,
    requested: Option<Size<i32, Logical>>,
}

impl PaintedSize {
    fn initial(actual: Size<i32, Logical>) -> Self {
        Self {
            actual,
            requested: None,
        }
    }

    fn satisfies(self, actual: Size<i32, Logical>, target: Size<i32, Logical>) -> bool {
        // Some clients round the requested size to an application-specific grid.
        self.actual == actual && (self.actual == target || self.requested == Some(target))
    }
}

#[derive(Debug, Clone, Copy, Eq, PartialEq)]
struct ResizeFrame {
    last_painted: PaintedSize,
    deferred_output_reflow: bool,
}

impl ResizeFrame {
    fn new(last_painted: PaintedSize) -> Self {
        Self {
            last_painted,
            deferred_output_reflow: false,
        }
    }
}

/// State of the resize operation.
///
/// It is stored inside of WlSurface,
/// and can be accessed using [`ResizeSurfaceState::with`]
#[derive(Debug, Clone, Copy, Eq, PartialEq, Default)]
enum ResizeSurfaceState {
    #[default]
    Idle,
    Resizing {
        edges: ResizeEdge,
        /// The initial window size and location.
        initial_rect: Rectangle<i32, Logical>,
        frame: ResizeFrame,
    },
    /// The pointer was released, but the client may still commit earlier sizes.
    WaitingForLastCommit {
        edges: ResizeEdge,
        initial_rect: Rectangle<i32, Logical>,
        final_configure: Serial,
        target_size: Size<i32, Logical>,
        frame: ResizeFrame,
        save_placement: bool,
        preference: ResizePreference,
    },
}

impl ResizeSurfaceState {
    fn with<F, T>(surface: &WlSurface, cb: F) -> T
    where
        F: FnOnce(&mut Self) -> T,
    {
        compositor::with_states(surface, |states| {
            states.data_map.insert_if_missing(RefCell::<Self>::default);
            let state = states.data_map.get::<RefCell<Self>>().unwrap();

            cb(&mut state.borrow_mut())
        })
    }

    fn active_frame(surface: &WlSurface, fallback: Size<i32, Logical>) -> ResizeFrame {
        Self::with(surface, |state| match *state {
            Self::Resizing { frame, .. } => frame,
            _ => ResizeFrame::new(PaintedSize::initial(fallback)),
        })
    }

    fn commit(
        &mut self,
        committed: Option<Serial>,
        size: PaintedSize,
        painted: bool,
    ) -> Option<(ResizeEdge, Rectangle<i32, Logical>, bool)> {
        match *self {
            Self::Resizing {
                edges,
                initial_rect,
                mut frame,
            } => {
                if !painted {
                    return None;
                }
                frame.last_painted = size;
                *self = Self::Resizing {
                    edges,
                    initial_rect,
                    frame,
                };
                Some((edges, initial_rect, false))
            }
            Self::WaitingForLastCommit {
                edges,
                initial_rect,
                final_configure,
                target_size,
                mut frame,
                save_placement,
                preference,
            } => {
                let final_commit = committed.is_some_and(|serial| serial >= final_configure);
                // An acknowledgement alone does not change the displayed size.
                // Reuse only a frame that already satisfies the final request.
                if !painted
                    && (!final_commit || !frame.last_painted.satisfies(size.actual, target_size))
                {
                    return None;
                }
                if final_commit {
                    *self = Self::Idle;
                } else {
                    frame.last_painted = size;
                    *self = Self::WaitingForLastCommit {
                        edges,
                        initial_rect,
                        final_configure,
                        target_size,
                        frame,
                        save_placement,
                        preference,
                    };
                }

                Some((edges, initial_rect, final_commit && save_placement))
            }
            Self::Idle => None,
        }
    }
}

/// Only the native toplevel itself can advance its resize.
pub fn handle_commit(data: &mut Luma, window: Window, painted: bool) -> Option<()> {
    let surface = window.toplevel()?.wl_surface();
    if !in_progress(surface) {
        return None;
    }
    // Registration survives withdrawal and minimization. Require a current
    // Space location before consuming any resize acknowledgement.
    let location = data.space.element_location(&window)?;
    let (committed, requested) = compositor::with_states(surface, |states| {
        let attributes = states
            .data_map
            .get::<XdgToplevelSurfaceData>()
            .unwrap()
            .lock()
            .unwrap();
        (attributes.current_serial, attributes.current.size)
    });
    let size = window.geometry().size;
    let (edges, initial_rect, save, reflow, finished, preference) =
        ResizeSurfaceState::with(surface, |state| {
            let deferred = match *state {
                ResizeSurfaceState::Resizing { frame, .. }
                | ResizeSurfaceState::WaitingForLastCommit { frame, .. } => {
                    frame.deferred_output_reflow
                }
                ResizeSurfaceState::Idle => false,
            };
            let preference = match *state {
                ResizeSurfaceState::WaitingForLastCommit {
                    preference,
                    initial_rect,
                    save_placement,
                    ..
                } if !save_placement || size == initial_rect.size => preference,
                _ => ResizePreference::default(),
            };
            let (edges, initial_rect, save) = state.commit(
                committed,
                PaintedSize {
                    actual: size,
                    requested,
                },
                painted,
            )?;
            let finished = *state == ResizeSurfaceState::Idle;
            let reflow = finished && (deferred || preference != ResizePreference::default());
            Some((edges, initial_rect, save, reflow, finished, preference))
        })?;
    let mut anchored = if reflow { initial_rect.loc } else { location };
    if edges.contains(ResizeEdge::LEFT) {
        anchored.x = initial_rect.loc.x + initial_rect.size.w - size.w;
    }
    if edges.contains(ResizeEdge::TOP) {
        anchored.y = initial_rect.loc.y + initial_rect.size.h - size.h;
    }
    if reflow {
        if !data.can_restore_floating_position(&window) {
            anchored = data.clamp_window_location(&window, anchored);
        } else if let Some(area) = data.window_work_area(&window) {
            // The offset from the output change described the old buffer.
            // Use the geometry from the just-completed drag as the preference.
            data.window_store
                .set_floating_offset(&window, preference.offset);
            let preferred_size = preference.size.unwrap_or(size);
            anchored = data.restore_floating_position(
                &window,
                Rectangle::new(anchored, preferred_size),
                area,
            );
        }
    }
    if anchored != location {
        data.relocate_window(&window, anchored);
    }
    if save && size != initial_rect.size {
        data.save_window_placement(&window);
    }
    if reflow {
        data.reflow_floating_window_from(&window, preference.size);
        data.refresh_modal_pointer();
        data.needs_redraw = true;
    }
    if finished && data.window_store.take_resize_output(&window).is_some() {
        data.update_window_scale(&window);
    }

    Some(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn idle_resize_has_no_commit_effects() {
        for painted in [false, true] {
            let mut state = ResizeSurfaceState::default();
            let size = PaintedSize::initial((640, 480).into());
            assert_eq!(state.commit(Some(Serial::from(1)), size, painted), None);
            assert_eq!(state, ResizeSurfaceState::Idle);
        }
    }

    #[test]
    fn release_retains_anchor_until_the_final_or_newer_serial_commits() {
        let initial_rect = Rectangle::new((10, 20).into(), (640, 480).into());
        let earlier_frame = PaintedSize::initial((600, 440).into());
        let final_frame = PaintedSize::initial((540, 400).into());
        let waiting = ResizeSurfaceState::WaitingForLastCommit {
            edges: ResizeEdge::TOP_LEFT,
            initial_rect,
            final_configure: Serial::from(1),
            target_size: final_frame.actual,
            frame: ResizeFrame::new(earlier_frame),
            save_placement: true,
            preference: ResizePreference::default(),
        };
        // Include an earlier commit across the serial counter wrap.
        for final_commit in [1, 2] {
            let mut state = waiting;
            for older in [None, Some(Serial::from(u32::MAX)), Some(Serial::from(0))] {
                assert_eq!(
                    state.commit(older, earlier_frame, true),
                    Some((ResizeEdge::TOP_LEFT, initial_rect, false))
                );
                assert_eq!(state, waiting);
            }
            assert_eq!(
                state.commit(Some(Serial::from(final_commit)), final_frame, false),
                None
            );
            assert_eq!(state, waiting);
            assert_eq!(
                state.commit(Some(Serial::from(final_commit)), final_frame, true),
                Some((ResizeEdge::TOP_LEFT, initial_rect, true))
            );
            assert_eq!(state.commit(Some(Serial::from(3)), final_frame, true), None);
        }
    }

    #[test]
    fn cancel_anchors_an_older_frame_and_waits_for_restored_contents() {
        let initial_rect = Rectangle::new((10, 20).into(), (640, 480).into());
        let narrower = PaintedSize::initial((540, 400).into());
        let original = PaintedSize::initial(initial_rect.size);
        let final_serial = Serial::from(15);
        let preference = ResizePreference {
            size: Some((800, 520).into()),
            offset: Some((96, 72).into()),
        };
        let mut state = ResizeSurfaceState::WaitingForLastCommit {
            edges: ResizeEdge::TOP_LEFT,
            initial_rect,
            final_configure: final_serial,
            target_size: original.actual,
            frame: ResizeFrame::new(original),
            save_placement: false,
            preference,
        };

        assert_eq!(
            state.commit(Some(Serial::from(14)), narrower, true),
            Some((ResizeEdge::TOP_LEFT, initial_rect, false))
        );
        assert!(matches!(
            state,
            ResizeSurfaceState::WaitingForLastCommit { preference: saved, .. } if saved == preference
        ));
        // Even matching xdg window geometry can describe the previous buffer.
        assert_eq!(state.commit(Some(final_serial), original, false), None);
        assert_ne!(state, ResizeSurfaceState::Idle);
        assert_eq!(
            state.commit(Some(final_serial), original, true),
            Some((ResizeEdge::TOP_LEFT, initial_rect, false))
        );
        assert_eq!(state, ResizeSurfaceState::Idle);
    }

    #[test]
    fn cancel_reuses_a_frame_already_at_the_original_size() {
        let initial_rect = Rectangle::new((10, 20).into(), (640, 480).into());
        let original = PaintedSize::initial(initial_rect.size);
        let final_configure = Serial::from(15);
        let mut state = ResizeSurfaceState::WaitingForLastCommit {
            edges: ResizeEdge::TOP_LEFT,
            initial_rect,
            final_configure,
            target_size: original.actual,
            frame: ResizeFrame::new(original),
            save_placement: false,
            preference: ResizePreference::default(),
        };
        assert_eq!(
            state.commit(Some(final_configure), original, false),
            Some((ResizeEdge::TOP_LEFT, initial_rect, false))
        );
        assert_eq!(state, ResizeSurfaceState::Idle);
    }

    #[test]
    fn release_reuses_the_frame_painted_for_the_target_at_a_client_rounded_size() {
        let initial_rect = Rectangle::new((10, 20).into(), (640, 480).into());
        let target_size = (530, 400).into();
        let rounded = PaintedSize {
            actual: (520, 396).into(),
            requested: Some(target_size),
        };
        let final_configure = Serial::from(15);
        let mut state = ResizeSurfaceState::WaitingForLastCommit {
            edges: ResizeEdge::TOP_LEFT,
            initial_rect,
            final_configure,
            target_size,
            frame: ResizeFrame::new(rounded),
            save_placement: true,
            preference: ResizePreference::default(),
        };
        assert_eq!(
            state.commit(Some(final_configure), rounded, false),
            Some((ResizeEdge::TOP_LEFT, initial_rect, true))
        );
        assert_eq!(state, ResizeSurfaceState::Idle);
    }
}
