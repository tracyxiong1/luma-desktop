//! Route a native host gesture to the pointer client or a desktop action.
use std::time::{Duration, Instant};

use smithay::{
    backend::winit::{
        WaylandGestureKind as Kind, WaylandGesturePhase as Phase, WaylandPointerGesture,
    },
    input::pointer::{
        GestureHoldBeginEvent, GestureHoldEndEvent, GesturePinchBeginEvent, GesturePinchEndEvent,
        GesturePinchUpdateEvent, GestureSwipeBeginEvent, GestureSwipeEndEvent,
        GestureSwipeUpdateEvent, MotionEvent, PointerHandle, PointerTarget,
    },
    output::Output,
    reexports::{
        calloop::{
            timer::{TimeoutAction, Timer},
            RegistrationToken,
        },
        wayland_server::{backend::ObjectId, protocol::wl_surface::WlSurface, Resource},
    },
    utils::{Clock, Logical, Monotonic, Point, Serial, Transform, SERIAL_COUNTER},
    wayland::{
        compositor::{get_parent, with_states},
        shell::xdg::XdgToplevelSurfaceData,
    },
};

use crate::{
    output::host_delta_to_logical, pointer_focus::PointerFocus, shell_gestures::GestureKind, Luma,
};

#[cfg(feature = "gesture-test-host")]
pub(crate) mod test_host;

const WORKSPACE_DISTANCE: f64 = 80.0;
const HORIZONTAL_DOMINANCE: f64 = 1.25;
const FIREFOX_CANCEL_INTERVAL: Duration = Duration::from_millis(100);
const CHROMIUM_CANCEL_INTERVAL: Duration = Duration::from_millis(50);
const CHROMIUM_STAGED_RESET_MIN_SCALE: f64 = 1.125;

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
    firefox: bool,
    delta: Point<f64, Logical>,
    scale: f64,
    rotation: f64,
}

pub(crate) struct DeferredPinchEnd {
    surface: WlSurface,
    reset_time: u32,
    started: Instant,
    timer: Option<RegistrationToken>,
    final_update: Option<GesturePinchUpdateEvent>,
    pointer_motion: bool,
}

impl BrowserPinch {
    pub(crate) fn for_surface(surface: &WlSurface) -> Option<Self> {
        let mut root = surface.clone();
        while let Some(parent) = get_parent(&root) {
            root = parent;
        }
        let firefox = with_states(&root, |states| {
            let data = states
                .data_map
                .get::<XdgToplevelSurfaceData>()?
                .lock()
                .unwrap();
            let id = data.app_id.as_deref()?;
            let firefox = matches!(id, "firefox" | "firefox-esr" | "org.mozilla.firefox")
                || id.starts_with("firefox-");
            (firefox || crate::ime_gate::chromium_app_id(id)).then_some(firefox)
        })?;
        Some(Self {
            surface: surface.id(),
            firefox,
            delta: (0.0, 0.0).into(),
            scale: 1.0,
            rotation: 0.0,
        })
    }

    pub(crate) fn matches(&self, surface: &WlSurface) -> bool {
        self.surface == surface.id()
    }

    fn delays_cancellation(&self) -> bool {
        self.firefox || self.scale >= CHROMIUM_STAGED_RESET_MIN_SCALE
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
            self.cancel_wallpaper_click();
            self.cancel_hot_corner_dwell();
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
            Phase::End { cancelled } => self.finish_host_pointer_gesture(cancelled, true),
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
        self.finish_deferred_pinch_end(None);
        self.finish_host_pointer_gesture(true, false);
    }

    pub(crate) fn cancel_host_pointer_gesture_with_recovery(&mut self) {
        if self.deferred_pinch_end.is_none() {
            if let Some(pointer) = self.seat.get_pointer() {
                self.defer_active_browser_pinch(
                    &pointer,
                    Clock::<Monotonic>::new().now().as_millis(),
                );
            }
        }
        if let Some(pending) = self.deferred_pinch_end.as_mut() {
            // A host leave can follow an already-cancelled gesture. Preserve
            // its timer and clear guest pointer focus only if still outside.
            pending.pointer_motion |= !self.cursor.inside;
        } else {
            self.cancel_host_pointer_gesture();
        }
    }

    pub(crate) fn cancel_pointer_gestures_for_output_change(&mut self) {
        self.cancel_pending_outgoing();
        // The release can reach the chooser before its control subscription
        // reports the new geometry. Keep the actual grab until button-up, but
        // withdraw the receipt that could confirm the old button position.
        if self
            .left_button_click_grab()
            .is_some_and(|(window, _)| self.is_content_dialog(window))
        {
            self.shell_input.cancel_held(GestureKind::Button, 0x110);
        }
        self.cancel_wallpaper_click();
        self.reset_hot_corner_visit();
        self.reset_fullscreen_dock_reveal();
        self.update_menu_bar_reveal(None);
        self.cancel_host_pointer_gesture();
        self.interrupt_finger_scroll();
    }

    pub(crate) fn defer_browser_pinch_motion(
        &mut self,
        pointer: &PointerHandle<Self>,
        focus: Option<&PointerFocus>,
        location: Point<f64, Logical>,
        time: u32,
    ) -> bool {
        if self.has_deferred_pointer_motion() {
            pointer.set_location(location);
            self.needs_redraw = true;
            return true;
        }
        if !self
            .browser_pinch
            .as_ref()
            .is_some_and(|pinch| focus.is_none_or(|focus| !pinch.matches(&focus.surface)))
            || !self.defer_active_browser_pinch(pointer, time)
        {
            return false;
        }
        let Some(pending) = self.deferred_pinch_end.as_mut() else {
            return false;
        };
        // Keep the cursor at the hardware position while the original
        // Wayland target finishes restoring its viewport.
        pending.pointer_motion = true;
        pointer.set_location(location);
        self.needs_redraw = true;
        true
    }

    fn defer_active_browser_pinch(&mut self, pointer: &PointerHandle<Self>, time: u32) -> bool {
        if !self
            .host_pointer_gesture
            .as_ref()
            .is_some_and(|gesture| gesture.kind == Kind::Pinch)
            || pointer.is_grabbed()
            || !self.defer_browser_pinch_end(pointer, time)
        {
            return false;
        }
        self.host_pointer_gesture = None;
        true
    }

    pub(crate) fn has_deferred_pointer_motion(&self) -> bool {
        self.deferred_pinch_end
            .as_ref()
            .is_some_and(|pending| pending.pointer_motion)
    }

    pub(crate) fn finish_deferred_pointer_motion(&mut self) {
        if self.has_deferred_pointer_motion() {
            self.finish_deferred_pinch_end(None);
        }
    }

    pub(crate) fn finish_deferred_pinch_end(&mut self, leave: Option<(&WlSurface, Serial)>) {
        let Some(pending) = self
            .deferred_pinch_end
            .take_if(|pending| leave.is_none_or(|(surface, _)| surface == &pending.surface))
        else {
            return;
        };
        if let Some(timer) = pending.timer {
            self.loop_handle.remove(timer);
        }
        let time = pending
            .reset_time
            .wrapping_add(pending.started.elapsed().as_millis() as u32);
        if pending.surface.is_alive() {
            let seat = self.seat.clone();
            if let Some(mut update) = pending.final_update {
                update.time = time;
                PointerTarget::<Luma>::gesture_pinch_update(&pending.surface, &seat, self, &update);
            }
            PointerTarget::<Luma>::gesture_pinch_end(
                &pending.surface,
                &seat,
                self,
                &GesturePinchEndEvent {
                    serial: leave
                        .map_or_else(|| SERIAL_COUNTER.next_serial(), |(_, serial)| serial),
                    time,
                    cancelled: true,
                },
            );
        }
        // A leave callback already belongs to a motion being delivered by
        // Smithay. Replay only when outside that callback and its pointer lock.
        if pending.pointer_motion && leave.is_none() {
            if let Some(pointer) = self.seat.get_pointer() {
                let location = pointer.current_location();
                let focus = if self.cursor.inside {
                    self.surface_under(location)
                } else {
                    None
                };
                pointer.motion(
                    self,
                    focus,
                    &MotionEvent {
                        location,
                        serial: SERIAL_COUNTER.next_serial(),
                        time,
                    },
                );
                pointer.frame(self);
            }
        }
    }

    fn defer_browser_pinch_end(&mut self, pointer: &PointerHandle<Self>, time: u32) -> bool {
        let Some(focus) = pointer.current_focus() else {
            return false;
        };
        let Some(pinch) = self
            .browser_pinch
            .take_if(|pinch| pinch.matches(&focus.surface) && pinch.delays_cancellation())
        else {
            return false;
        };
        let firefox = pinch.firefox;
        let scale = pinch.scale;
        let Some(reset) = pinch.reset(time) else {
            return false;
        };
        let (delay, first_update, final_update) = if firefox {
            // Firefox can ignore the reset if the cancelled end follows immediately.
            (FIREFOX_CANCEL_INTERVAL, reset, None)
        } else {
            // Chromium can clamp the scroll offset when a zoom rollback shrinks
            // the visual viewport's scroll range. Split the scale into equal
            // ratios and let the first step reach the compositor before the last.
            (
                CHROMIUM_CANCEL_INTERVAL,
                GesturePinchUpdateEvent {
                    time,
                    delta: (0.0, 0.0).into(),
                    scale: scale.sqrt(),
                    rotation: 0.0,
                },
                Some(reset),
            )
        };
        let seat = self.seat.clone();
        PointerTarget::<Luma>::gesture_pinch_update(&focus.surface, &seat, self, &first_update);
        let started = Instant::now();
        let timer = self
            .loop_handle
            .insert_source(Timer::from_deadline(started + delay), move |_, _, state| {
                if let Some(pending) = state
                    .deferred_pinch_end
                    .as_mut()
                    .filter(|pending| pending.started == started)
                {
                    pending.timer = None;
                    state.finish_deferred_pinch_end(None);
                }
                TimeoutAction::Drop
            })
            .ok();
        self.deferred_pinch_end = Some(DeferredPinchEnd {
            surface: focus.surface,
            reset_time: time,
            started,
            timer,
            final_update,
            pointer_motion: false,
        });
        if timer.is_none() {
            self.finish_deferred_pinch_end(None);
        }
        true
    }

    fn finish_host_pointer_gesture(&mut self, cancelled: bool, host_end: bool) {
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
        let time = active.time;
        if active.kind == Kind::Pinch
            && host_end
            && cancelled
            && self.defer_browser_pinch_end(&pointer, time)
        {
            return;
        }
        let serial = SERIAL_COUNTER.next_serial();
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
            firefox: false,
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
