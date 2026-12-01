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
use std::cell::RefCell;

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
    presentation_scale: f64,
    last_window_size: Size<i32, Logical>,
}

impl Luma {
    pub(crate) fn cancel_interactive_resize(&mut self) -> bool {
        let Some(pointer) = self.seat.get_pointer() else {
            return false;
        };
        let Some((window, initial_rect, edges, x11_resized)) = pointer
            .with_grab(|_, grab| {
                let resize = grab.downcast_ref::<ResizeSurfaceGrab>()?;
                Some((
                    resize.window.clone(),
                    resize.initial_rect,
                    resize.edges,
                    resize.window.x11_surface().is_some()
                        && resize.last_window_size != resize.initial_rect.size,
                ))
            })
            .flatten()
        else {
            return false;
        };
        let wayland = window.toplevel().map(|top| {
            let painted_size = ResizeSurfaceState::with(top.wl_surface(), |state| match *state {
                ResizeSurfaceState::Resizing { painted_size, .. } => painted_size,
                _ => window.geometry().size,
            });
            (top, painted_size)
        });
        // The cancelled grab drains the old press with no client focus.
        self.cancel_window_interactions(&window);
        if let Some((top, painted_size)) = wayland {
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
                ResizeSurfaceState::with(top.wl_surface(), |state| {
                    *state = ResizeSurfaceState::WaitingForLastCommit {
                        edges,
                        initial_rect,
                        final_configure,
                        restoring: Some(painted_size),
                    };
                });
                self.needs_redraw = true;
            }
        } else if x11_resized {
            self.restore_cancelled_x11_resize(&window, initial_rect);
        }
        true
    }
}

impl ResizeSurfaceGrab {
    pub fn window(&self) -> &Window {
        &self.window
    }

    fn x11_rect(&self, size: Size<i32, Logical>) -> Rectangle<i32, Logical> {
        let mut location = self.initial_rect.loc;
        if self.edges.intersects(ResizeEdge::LEFT) {
            location.x += self.initial_rect.size.w - size.w;
        }
        if self.edges.intersects(ResizeEdge::TOP) {
            location.y += self.initial_rect.size.h - size.h;
        }
        Rectangle::new(location, size)
    }

    pub fn start(
        start_data: PointerGrabStartData<Luma>,
        window: Window,
        edges: ResizeEdge,
        initial_window_rect: Rectangle<i32, Logical>,
        presentation_scale: f64,
    ) -> Self {
        let initial_rect = initial_window_rect;

        if let Some(top) = window.toplevel() {
            ResizeSurfaceState::with(top.wl_surface(), |state| {
                *state = ResizeSurfaceState::Resizing {
                    edges,
                    initial_rect,
                    painted_size: initial_rect.size,
                };
            });
        }

        Self {
            start_data,
            window,
            edges,
            initial_rect,
            presentation_scale,
            last_window_size: initial_rect.size,
        }
    }
}

impl PointerGrab<Luma> for ResizeSurfaceGrab {
    fn motion(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        _focus: Option<(PointerFocus, Point<f64, Logical>)>,
        event: &MotionEvent,
    ) {
        // While the grab is active, no client has pointer focus
        handle.motion(data, None, event);
        if !data.mapped_windows.contains(&self.window) {
            return;
        }

        let mut delta =
            (event.location - self.start_data.location).downscale(self.presentation_scale);

        let mut new_window_width = self.initial_rect.size.w;
        let mut new_window_height = self.initial_rect.size.h;

        if self.edges.intersects(ResizeEdge::LEFT | ResizeEdge::RIGHT) {
            if self.edges.intersects(ResizeEdge::LEFT) {
                delta.x = -delta.x;
            }

            new_window_width = (self.initial_rect.size.w as f64 + delta.x) as i32;
        }

        if self.edges.intersects(ResizeEdge::TOP | ResizeEdge::BOTTOM) {
            if self.edges.intersects(ResizeEdge::TOP) {
                delta.y = -delta.y;
            }

            new_window_height = (self.initial_rect.size.h as f64 + delta.y) as i32;
        }

        if let Some(x11) = self.window.x11_surface() {
            let Some(size) = crate::x11_layout::constrain_x11_resize(
                x11,
                (new_window_width.max(1), new_window_height.max(1)).into(),
                self.last_window_size,
                self.edges.intersects(ResizeEdge::LEFT | ResizeEdge::RIGHT),
                self.edges.intersects(ResizeEdge::TOP | ResizeEdge::BOTTOM),
            ) else {
                return;
            };
            let rect = self.x11_rect(size);
            if x11.geometry() != rect {
                if x11.configure(rect).is_err() {
                    return;
                }
                data.map_window_with_scale(&self.window, rect.loc);
            }
            self.last_window_size = size;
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

        self.last_window_size = Size::from((
            new_window_width.max(min_width).min(max_width),
            new_window_height.max(min_height).min(max_height),
        ));

        xdg.with_pending_state(|state| {
            state.states.set(xdg_toplevel::State::Resizing);
            state.size = Some(self.last_window_size);
        });

        crate::gtk_shell::send_pending_configure(xdg);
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
            // No more buttons are pressed, release the grab.
            handle.unset_grab(self, data, event.serial, event.time, true);

            let Some(xdg) = self.window.toplevel() else {
                if self.last_window_size != self.initial_rect.size {
                    data.checkpoint_x11_document_resize(
                        &self.window,
                        self.x11_rect(self.last_window_size),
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
                    initial_rect: self.initial_rect,
                    final_configure,
                    restoring: None,
                };
            });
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
        painted_size: Size<i32, Logical>,
    },
    /// The pointer was released, but the client may still commit earlier sizes.
    WaitingForLastCommit {
        edges: ResizeEdge,
        initial_rect: Rectangle<i32, Logical>,
        final_configure: Serial,
        /// The last painted size while cancelling an in-flight resize.
        restoring: Option<Size<i32, Logical>>,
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

    fn commit(
        &mut self,
        committed: Option<Serial>,
        size: Size<i32, Logical>,
        painted: bool,
    ) -> Option<(ResizeEdge, Rectangle<i32, Logical>, bool)> {
        match *self {
            Self::Resizing {
                edges,
                initial_rect,
                painted_size,
            } => {
                if painted && size != painted_size {
                    *self = Self::Resizing {
                        edges,
                        initial_rect,
                        painted_size: size,
                    };
                }
                Some((edges, initial_rect, false))
            }
            Self::WaitingForLastCommit {
                edges,
                initial_rect,
                final_configure,
                restoring,
            } => {
                // A client can skip configures. Keep the opposite edge anchored
                // until the release configure or a newer one actually commits.
                let final_commit = committed.is_some_and(|serial| serial >= final_configure);
                if let Some(painted_size) = restoring {
                    if !painted
                        && (!final_commit || size != initial_rect.size || painted_size != size)
                    {
                        return None;
                    }
                    if painted && !final_commit {
                        *self = Self::WaitingForLastCommit {
                            edges,
                            initial_rect,
                            final_configure,
                            restoring: Some(size),
                        };
                    }
                }
                if final_commit {
                    *self = Self::Idle;
                }

                Some((edges, initial_rect, final_commit && restoring.is_none()))
            }
            Self::Idle => None,
        }
    }
}

/// Should be called on `WlSurface::commit`
pub fn handle_commit(data: &mut Luma, surface: &WlSurface, painted: bool) -> Option<()> {
    let window = data
        .space
        .elements()
        .find(|w| w.toplevel().is_some_and(|top| top.wl_surface() == surface))
        .cloned()?;

    let location = data.space.element_location(&window)?;
    let committed = compositor::with_states(surface, |states| {
        states
            .data_map
            .get::<XdgToplevelSurfaceData>()
            .unwrap()
            .lock()
            .unwrap()
            .current_serial
    });
    let size = window.geometry().size;
    let (edges, initial_rect, save) =
        ResizeSurfaceState::with(surface, |state| state.commit(committed, size, painted))?;
    let mut anchored = location;
    if edges.contains(ResizeEdge::LEFT) {
        anchored.x = initial_rect.loc.x + initial_rect.size.w - size.w;
    }
    if edges.contains(ResizeEdge::TOP) {
        anchored.y = initial_rect.loc.y + initial_rect.size.h - size.h;
    }
    if anchored != location {
        data.relocate_window(&window, anchored);
    }
    if save && size != initial_rect.size {
        data.save_window_placement(&window);
    }

    Some(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn release_retains_anchor_until_the_final_or_newer_serial_commits() {
        let initial_rect = Rectangle::new((10, 20).into(), (640, 480).into());
        let waiting = ResizeSurfaceState::WaitingForLastCommit {
            edges: ResizeEdge::TOP_LEFT,
            initial_rect,
            final_configure: Serial::from(1),
            restoring: None,
        };
        // Include an earlier commit across the serial counter wrap.
        for final_commit in [1, 2] {
            let mut state = waiting;
            for older in [None, Some(Serial::from(u32::MAX)), Some(Serial::from(0))] {
                assert_eq!(
                    state.commit(older, initial_rect.size, true),
                    Some((ResizeEdge::TOP_LEFT, initial_rect, false))
                );
                assert_eq!(state, waiting);
            }
            assert_eq!(
                state.commit(Some(Serial::from(final_commit)), initial_rect.size, true),
                Some((ResizeEdge::TOP_LEFT, initial_rect, true))
            );
            assert_eq!(
                state.commit(Some(Serial::from(3)), initial_rect.size, true),
                None
            );
        }
    }

    #[test]
    fn cancel_anchors_an_older_frame_and_waits_for_restored_contents() {
        let initial_rect = Rectangle::new((10, 20).into(), (640, 480).into());
        let narrower = (540, 400).into();
        let final_serial = Some(Serial::from(15));
        let mut state = ResizeSurfaceState::WaitingForLastCommit {
            edges: ResizeEdge::TOP_LEFT,
            initial_rect,
            final_configure: final_serial.unwrap(),
            restoring: Some(initial_rect.size),
        };

        assert_eq!(
            state.commit(Some(Serial::from(14)), narrower, true),
            Some((ResizeEdge::TOP_LEFT, initial_rect, false))
        );
        // Even matching xdg window geometry can describe the previous buffer.
        assert_eq!(state.commit(final_serial, initial_rect.size, false), None);
        assert_ne!(state, ResizeSurfaceState::Idle);
        assert_eq!(
            state.commit(final_serial, initial_rect.size, true),
            Some((ResizeEdge::TOP_LEFT, initial_rect, false))
        );
        assert_eq!(state, ResizeSurfaceState::Idle);
    }

    #[test]
    fn cancel_reuses_a_frame_already_at_the_original_size() {
        let initial_rect = Rectangle::new((10, 20).into(), (640, 480).into());
        let final_configure = Serial::from(15);
        let mut state = ResizeSurfaceState::WaitingForLastCommit {
            edges: ResizeEdge::TOP_LEFT,
            initial_rect,
            final_configure,
            restoring: Some(initial_rect.size),
        };
        assert_eq!(
            state.commit(Some(final_configure), initial_rect.size, false),
            Some((ResizeEdge::TOP_LEFT, initial_rect, false))
        );
        assert_eq!(state, ResizeSurfaceState::Idle);
    }
}
