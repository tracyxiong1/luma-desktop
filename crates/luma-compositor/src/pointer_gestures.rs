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
    utils::{Logical, Point, SERIAL_COUNTER},
};

use crate::Luma;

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
    revision: u64,
    delta: Point<f64, Logical>,
}

impl WorkspaceSwipe {
    fn direction(&self) -> Option<bool> {
        workspace_swipe_direction(self.delta)
    }
}

pub(crate) fn workspace_swipe_direction(delta: Point<f64, Logical>) -> Option<bool> {
    let x = delta.x.abs();
    (x >= WORKSPACE_DISTANCE && x >= HORIZONTAL_DOMINANCE * delta.y.abs()).then_some(delta.x > 0.0)
}

impl Luma {
    pub(crate) fn host_pointer_gesture(&mut self, event: WaylandPointerGesture) {
        if self.remote_input.enabled() || self.session_locked() || !self.cursor.inside {
            return;
        }
        if let Phase::Begin { fingers } = event.phase {
            self.cancel_host_pointer_gesture();
            self.cancel_touch_workspace();
            let Some(pointer) = self.seat.get_pointer() else {
                return;
            };
            let workspace = (event.kind == Kind::Swipe
                && fingers == 3
                && self.workspaces.ids().len() > 1
                && self.desktop_gesture_target())
            .then_some(WorkspaceSwipe {
                revision: self.workspaces.revision,
                delta: (0.0, 0.0).into(),
            });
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
                    workspace.delta += Point::from(delta);
                } else if let Some(pointer) = self.seat.get_pointer() {
                    pointer.gesture_swipe_update(
                        self,
                        &GestureSwipeUpdateEvent {
                            time: event.time,
                            delta: delta.into(),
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
                    pointer.gesture_pinch_update(
                        self,
                        &GesturePinchUpdateEvent {
                            time: event.time,
                            delta: delta.into(),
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

    fn desktop_gesture_target(&self) -> bool {
        self.seat.get_pointer().is_some_and(|pointer| {
            !pointer.is_grabbed()
                && self
                    .desktop_swipe_output_at(pointer.current_location())
                    .is_some()
        })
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

    fn finish_host_pointer_gesture(&mut self, cancelled: bool) {
        let Some(active) = self.host_pointer_gesture.take() else {
            return;
        };
        if let Some(swipe) = active.workspace {
            if !cancelled
                && swipe.revision == self.workspaces.revision
                && self.desktop_gesture_target()
            {
                if let Some(previous) = swipe.direction() {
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
    fn workspace_swipe_uses_net_horizontal_displacement() {
        let mut swipe = WorkspaceSwipe {
            revision: 1,
            delta: (-90.0, 6.0).into(),
        };
        assert_eq!(swipe.direction(), Some(false));
        swipe.delta += (40.0, 2.0).into();
        assert_eq!(swipe.direction(), None);
        swipe.delta += (140.0, 3.0).into();
        assert_eq!(swipe.direction(), Some(true));
        swipe.delta += (0.0, 110.0).into();
        assert_eq!(swipe.direction(), None);
    }
}
