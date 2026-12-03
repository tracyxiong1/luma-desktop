//! Route a native host gesture to the pointer client or a desktop action.
use smithay::{
    backend::winit::{
        WaylandGestureKind as Kind, WaylandGesturePhase as Phase, WaylandPointerGesture,
    },
    input::pointer::{
        GestureHoldBeginEvent, GestureHoldEndEvent, GesturePinchBeginEvent, GesturePinchEndEvent,
        GesturePinchUpdateEvent, GestureSwipeBeginEvent, GestureSwipeEndEvent,
        GestureSwipeUpdateEvent,
    },
    output::Output,
    reexports::wayland_server::{backend::ObjectId, protocol::wl_surface::WlSurface, Resource},
    utils::{Logical, Point, Transform, SERIAL_COUNTER},
    wayland::{
        compositor::{get_parent, with_states},
        shell::xdg::XdgToplevelSurfaceData,
    },
};

use crate::{winit::host_delta_to_logical, Luma};

#[cfg(feature = "gesture-test-host")]
pub(crate) mod test_host;

const WORKSPACE_DISTANCE: f64 = 80.0;
const HORIZONTAL_DOMINANCE: f64 = 1.25;

pub(crate) struct ActiveHostGesture {
    pointer: u32,
    kind: Kind,
    time: u32,
    workspace: Option<WorkspaceSwipe>,
}

struct WorkspaceSwipe {
    output: Output,
    revision: u64,
    delta: Point<f64, Logical>,
}

pub(crate) struct BrowserPinch {
    surface: ObjectId,
    delta: Point<f64, Logical>,
    scale: f64,
    rotation: f64,
}

impl BrowserPinch {
    pub(crate) fn for_surface(surface: &WlSurface) -> Option<Self> {
        let mut root = surface.clone();
        while let Some(parent) = get_parent(&root) {
            root = parent;
        }
        let browser = with_states(&root, |states| {
            states
                .data_map
                .get::<XdgToplevelSurfaceData>()
                .is_some_and(|data| {
                    data.lock().unwrap().app_id.as_deref().is_some_and(|id| {
                        crate::ime_gate::chromium_app_id(id)
                            || matches!(id, "firefox" | "firefox-esr" | "org.mozilla.firefox")
                            || id.starts_with("firefox-")
                    })
                })
        });
        browser.then(|| Self {
            surface: surface.id(),
            delta: (0.0, 0.0).into(),
            scale: 1.0,
            rotation: 0.0,
        })
    }

    pub(crate) fn matches(&self, surface: &WlSurface) -> bool {
        self.surface == surface.id()
    }

    pub(crate) fn update(&mut self, event: &GesturePinchUpdateEvent) {
        self.delta += event.delta;
        self.scale = event.scale;
        self.rotation += event.rotation;
    }

    pub(crate) fn reset(self, time: u32) -> Option<GesturePinchUpdateEvent> {
        // Scale is absolute for the whole gesture. Translation and rotation are
        // incremental, so undo the deltas delivered to this particular surface.
        (self.scale != 1.0 || self.delta.x != 0.0 || self.delta.y != 0.0 || self.rotation != 0.0)
            .then(|| GesturePinchUpdateEvent {
                time,
                delta: (-self.delta.x, -self.delta.y).into(),
                scale: 1.0,
                rotation: -self.rotation,
            })
    }
}

pub(crate) fn workspace_swipe_direction(delta: Point<f64, Logical>) -> Option<bool> {
    let x = delta.x.abs();
    (x >= WORKSPACE_DISTANCE && x >= HORIZONTAL_DOMINANCE * delta.y.abs()).then_some(delta.x > 0.0)
}

impl Luma {
    pub(crate) fn host_pointer_gesture(&mut self, event: WaylandPointerGesture, host_scale: f64) {
        if self.remote_input.enabled()
            || self.session_locked()
            || !self.cursor.inside
            || self.overview.scene.is_some()
            || self.switcher.active
        {
            return;
        }
        if let Phase::Begin { fingers } = event.phase {
            if !self.pressed_pointer_buttons.is_empty() {
                return;
            }
            self.cancel_host_pointer_gesture();
            self.cancel_touch_workspace();
            let Some(pointer) = self.seat.get_pointer() else {
                return;
            };
            let workspace =
                if event.kind == Kind::Swipe && fingers == 3 && self.workspaces.ids().len() > 1 {
                    self.desktop_gesture_output().map(|output| WorkspaceSwipe {
                        output: output.clone(),
                        revision: self.workspaces.revision,
                        delta: (0.0, 0.0).into(),
                    })
                } else {
                    None
                };
            if workspace.is_none() {
                let serial = SERIAL_COUNTER.next_serial();
                let time = event.time;
                match event.kind {
                    Kind::Swipe => pointer.gesture_swipe_begin(
                        self,
                        &GestureSwipeBeginEvent {
                            serial,
                            time,
                            fingers,
                        },
                    ),
                    Kind::Pinch => pointer.gesture_pinch_begin(
                        self,
                        &GesturePinchBeginEvent {
                            serial,
                            time,
                            fingers,
                        },
                    ),
                    Kind::Hold => pointer.gesture_hold_begin(
                        self,
                        &GestureHoldBeginEvent {
                            serial,
                            time,
                            fingers,
                        },
                    ),
                }
            }
            self.host_pointer_gesture = Some(ActiveHostGesture {
                pointer: event.pointer,
                kind: event.kind,
                time: event.time,
                workspace,
            });
            return;
        }
        let Some(active) = self
            .host_pointer_gesture
            .as_mut()
            .filter(|active| active.pointer == event.pointer && active.kind == event.kind)
        else {
            return;
        };
        active.time = event.time;
        match event.phase {
            Phase::Swipe { delta } if event.kind == Kind::Swipe => {
                if let Some(workspace) = active.workspace.as_mut() {
                    workspace.delta += host_delta_to_logical(
                        delta,
                        host_scale,
                        workspace.output.current_scale().fractional_scale(),
                        Transform::Normal,
                    );
                } else if let Some(pointer) = self.seat.get_pointer() {
                    let delta =
                        self.client_gesture_delta(pointer.current_location(), delta, host_scale);
                    pointer.gesture_swipe_update(
                        self,
                        &GestureSwipeUpdateEvent {
                            time: event.time,
                            delta,
                        },
                    );
                }
            }
            Phase::Pinch {
                delta,
                scale,
                rotation,
            } if event.kind == Kind::Pinch => {
                if let Some(pointer) = self.seat.get_pointer() {
                    let delta =
                        self.client_gesture_delta(pointer.current_location(), delta, host_scale);
                    pointer.gesture_pinch_update(
                        self,
                        &GesturePinchUpdateEvent {
                            time: event.time,
                            delta,
                            scale,
                            rotation,
                        },
                    );
                }
            }
            Phase::End { cancelled } => self.finish_host_pointer_gesture(cancelled),
            _ => {}
        }
    }

    fn client_gesture_delta(
        &self,
        position: Point<f64, Logical>,
        delta: (f64, f64),
        host_scale: f64,
    ) -> Point<f64, Logical> {
        self.output_at(position).map_or(delta.into(), |output| {
            host_delta_to_logical(
                delta,
                host_scale,
                output.current_scale().fractional_scale(),
                output.current_transform(),
            )
        })
    }

    fn desktop_gesture_output(&self) -> Option<&Output> {
        let pointer = self
            .seat
            .get_pointer()
            .filter(|pointer| !pointer.is_grabbed())?;
        self.desktop_swipe_output_at(pointer.current_location())
    }

    pub(crate) fn cancel_workspace_swipe_on_motion(&mut self, point: Option<Point<f64, Logical>>) {
        let Some(swipe) = self
            .host_pointer_gesture
            .as_ref()
            .and_then(|gesture| gesture.workspace.as_ref())
        else {
            return;
        };
        // An interrupted desktop swipe must not resume if the pointer later
        // returns to the empty desktop where the gesture started.
        if point.and_then(|point| self.desktop_swipe_output_at(point)) != Some(&swipe.output) {
            self.cancel_host_pointer_gesture();
        }
    }

    pub(crate) fn desktop_swipe_output_at(&self, point: Point<f64, Logical>) -> Option<&Output> {
        if self.overview.scene.is_some()
            || self.switcher.active
            || self.window_under(point).is_some()
            || self.grouped_work_card_at(point).is_some()
        {
            return None;
        }
        self.output_at(point)
    }

    pub(crate) fn select_adjacent_workspace(&mut self, previous: bool) {
        let offset = if previous { -1 } else { 1 };
        let ids = self.workspaces.ids();
        if let Some(destination) = ids
            .iter()
            .position(|&id| id == self.workspaces.active)
            .and_then(|index| index.checked_add_signed(offset))
            .and_then(|index| ids.get(index).copied())
        {
            self.select_workspace(destination);
        }
    }

    pub(crate) fn cancel_host_pointer_gesture(&mut self) {
        self.finish_host_pointer_gesture(true);
    }

    pub(crate) fn cancel_pointer_gestures_for_output_change(&mut self) {
        self.cancel_host_pointer_gesture();
        self.interrupt_finger_scroll();
    }

    fn finish_host_pointer_gesture(&mut self, cancelled: bool) {
        let Some(active) = self.host_pointer_gesture.take() else {
            return;
        };
        if let Some(swipe) = active.workspace {
            if !cancelled
                && swipe.revision == self.workspaces.revision
                && self.desktop_gesture_output() == Some(&swipe.output)
            {
                if let Some(previous) = workspace_swipe_direction(swipe.delta) {
                    self.select_adjacent_workspace(previous);
                }
            }
            return;
        }
        let Some(pointer) = self.seat.get_pointer() else {
            return;
        };
        let serial = SERIAL_COUNTER.next_serial();
        let time = active.time;
        match active.kind {
            Kind::Swipe => pointer.gesture_swipe_end(
                self,
                &GestureSwipeEndEvent {
                    serial,
                    time,
                    cancelled,
                },
            ),
            Kind::Pinch => pointer.gesture_pinch_end(
                self,
                &GesturePinchEndEvent {
                    serial,
                    time,
                    cancelled,
                },
            ),
            Kind::Hold => pointer.gesture_hold_end(
                self,
                &GestureHoldEndEvent {
                    serial,
                    time,
                    cancelled,
                },
            ),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn browser_cancellation_resets_absolute_scale_and_reverses_incremental_motion() {
        let mut pinch = BrowserPinch {
            surface: ObjectId::null(),
            delta: (0.0, 0.0).into(),
            scale: 1.0,
            rotation: 0.0,
        };
        pinch.update(&GesturePinchUpdateEvent {
            time: 10,
            delta: (6.0, -4.0).into(),
            scale: 1.5,
            rotation: 20.0,
        });
        pinch.update(&GesturePinchUpdateEvent {
            time: 11,
            delta: (-2.0, 3.0).into(),
            scale: 1.25,
            rotation: -5.0,
        });

        let reset = pinch.reset(12).unwrap();
        assert_eq!((reset.time, reset.scale, reset.rotation), (12, 1.0, -15.0));
        assert_eq!(reset.delta, (-4.0, 1.0).into());
    }

    #[test]
    fn workspace_swipe_uses_net_horizontal_displacement() {
        let mut delta = (-90.0, 6.0).into();
        assert_eq!(workspace_swipe_direction(delta), Some(false));
        delta += (40.0, 2.0).into();
        assert_eq!(workspace_swipe_direction(delta), None);
        delta += (140.0, 3.0).into();
        assert_eq!(workspace_swipe_direction(delta), Some(true));
        delta += (0.0, 110.0).into();
        assert_eq!(workspace_swipe_direction(delta), None);
    }

    #[test]
    fn workspace_swipe_distance_uses_both_host_and_output_scales() {
        let displacement = |x, host, output| {
            workspace_swipe_direction(host_delta_to_logical(
                (x, 3.0),
                host,
                output,
                Transform::Normal,
            ))
        };
        assert_eq!(displacement(-100.0, 1.0, 1.0), Some(false));
        assert_eq!(displacement(-100.0, 1.0, 1.5), None);
        assert_eq!(displacement(-100.0, 2.0, 1.5), Some(false));
        assert_eq!(displacement(-120.0, 1.0, 1.5), Some(false));
    }

    #[test]
    fn gesture_translation_rotates_in_output_space_without_a_position_offset() {
        assert_eq!(
            host_delta_to_logical((18.0, -6.0), 2.0, 1.5, Transform::_270),
            (-8.0, -24.0).into()
        );
        assert_eq!(
            host_delta_to_logical((18.0, -6.0), 2.0, 1.5, Transform::_90),
            (8.0, 24.0).into()
        );
    }
}
