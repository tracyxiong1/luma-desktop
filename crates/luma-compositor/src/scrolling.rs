use std::path::PathBuf;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use smithay::{
    backend::input::{Axis, AxisRelativeDirection, AxisSource},
    input::pointer::{AxisFrame, PointerTarget},
    reexports::wayland_server::protocol::wl_surface::WlSurface,
    utils::Transform,
};

use crate::{
    output::host_delta_to_logical,
    profile_storage::{self, Writer},
    Luma,
};

pub(crate) mod preview;

const REMOTE_SCROLL_IDLE: Duration = Duration::from_millis(120);

#[derive(Default)]
pub(crate) struct Scrolling {
    preview: Option<preview::Preview>,
    pub(crate) profile: Option<preview::policy::Profile>,
    last_preview_scale: Option<f64>,
    last_remote_axis: Option<Instant>,
    remote_stop: Option<smithay::reexports::calloop::RegistrationToken>,
    reversed: bool,
    finger_direction: [Option<bool>; 2],
    finger_transform: Option<Transform>,
    finger_axes: (bool, bool),
    discard_finger: bool,
    delivered_finger: Option<FingerDelivery>,
    revision: u64,
    writer: Option<Writer<bool>>,
    read_failed: bool,
    storage_unavailable: bool,
}

struct FingerDelivery {
    surface: WlSurface,
    axes: (bool, bool),
    time: u32,
}

fn active_axes(previous: (bool, bool), amount: (f64, f64), stop: (bool, bool)) -> (bool, bool) {
    (
        (previous.0 || amount.0 != 0.0) && !stop.0,
        (previous.1 || amount.1 != 0.0) && !stop.1,
    )
}

impl Scrolling {
    pub(crate) fn restore(&mut self, path: PathBuf) {
        match profile_storage::load::<bool>(&path, 32) {
            Ok(Some(reversed)) => self.reversed = reversed,
            Ok(None) => (),
            Err(error) => {
                self.read_failed = true;
                tracing::warn!(%error, "Could not restore scrolling preference");
            }
        }
        match Writer::start(path) {
            Ok(writer) => self.writer = Some(writer),
            Err(error) => {
                self.storage_unavailable = true;
                tracing::warn!(%error, "Could not initialize scrolling preference storage");
            }
        }
    }

    pub(crate) fn set(&mut self, reversed: bool) {
        if let Some(writer) = &self.writer {
            self.revision = self.revision.saturating_add(1);
            writer.submit(self.revision, reversed);
        }
        self.reversed = reversed;
        self.read_failed = false;
    }

    pub(crate) fn model(&self) -> Value {
        let storage = self.writer.as_ref().map(Writer::model);
        json!({
            "reversed": self.reversed,
            "read_failed": self.read_failed,
            "storage_unavailable": self.storage_unavailable,
            "storage": storage,
        })
    }

    pub(crate) fn reverse_axis(
        &mut self,
        axis: Axis,
        source: AxisSource,
        amount: Option<f64>,
        stopped: bool,
    ) -> bool {
        // A separate scroll source uses the live preference without ending
        // either axis of the finger gesture.
        if source != AxisSource::Finger {
            return self.reversed;
        }
        let index = match axis {
            Axis::Horizontal => 0,
            Axis::Vertical => 1,
        };
        let sequence = &mut self.finger_direction[index];
        // An absent axis leaves the gesture on that axis alone.
        let direction = match amount {
            Some(amount) if amount != 0.0 => *sequence.get_or_insert(self.reversed),
            _ => sequence.unwrap_or(self.reversed),
        };
        if stopped {
            *sequence = None;
        }
        direction
    }

    pub(crate) fn cancel_sequence(&mut self) {
        self.finger_direction = [None; 2];
        self.finger_transform = None;
        self.finger_axes = (false, false);
        self.discard_finger = false;
    }

    pub(crate) fn accept_finger_frame(&mut self, amount: (f64, f64), stop: (bool, bool)) -> bool {
        let discard = self.discard_finger;
        self.finger_axes = active_axes(self.finger_axes, amount, stop);
        self.discard_finger &= self.finger_axes.0 || self.finger_axes.1;
        !discard
    }

    pub(crate) fn has_active_finger_axis(&self) -> bool {
        self.finger_axes.0 || self.finger_axes.1
    }

    // Only the first nonzero axis after idle can expedite without a missed frame.
    // Wheel releases terminate finger delivery, but not a series of notches.
    pub(crate) fn remote_scroll_started(&mut self, now: Instant) -> bool {
        self.last_remote_axis
            .replace(now)
            .is_none_or(|last| now.duration_since(last) >= REMOTE_SCROLL_IDLE)
    }

    // An input response can overlap the last wheel commit after its early
    // redraw has been consumed. Preview motion and cadence use that damage.
    pub(crate) fn awaiting_scroll_damage(&self, now: Instant) -> bool {
        self.preview.is_some()
            || self.remote_stop.is_some()
            || self
                .last_remote_axis
                .is_some_and(|last| now.saturating_duration_since(last) < REMOTE_SCROLL_IDLE)
    }

    pub(crate) fn continuing_remote_scroll(&self) -> bool {
        // Chromium receives Continuous axes and needs no synthetic finger
        // stop. Track the incoming gesture independently of stop delivery.
        self.remote_stop.is_some() && self.has_active_finger_axis() && !self.discard_finger
    }

    pub(crate) fn has_finger_delivery(&self) -> bool {
        self.delivered_finger.is_some()
    }

    fn interrupt_finger_sequence(&mut self) {
        self.discard_finger = self.finger_axes.0 || self.finger_axes.1;
        self.finger_direction = [None; 2];
        self.finger_transform = None;
    }

    pub(crate) fn record_finger_delivery(&mut self, surface: &WlSurface, frame: &AxisFrame) {
        if frame.source != Some(AxisSource::Finger) {
            return;
        }
        let previous = self
            .delivered_finger
            .as_ref()
            .filter(|delivery| &delivery.surface == surface)
            .map_or((false, false), |delivery| delivery.axes);
        let axes = active_axes(previous, frame.axis, frame.stop);
        self.delivered_finger = (axes.0 || axes.1).then(|| FingerDelivery {
            surface: surface.clone(),
            axes,
            time: frame.time,
        });
    }

    pub(crate) fn uses_surface_units(frame: &AxisFrame) -> bool {
        matches!(
            frame.source,
            Some(AxisSource::Finger | AxisSource::Continuous)
        ) && frame.v120.is_none()
    }

    pub(crate) fn project_frame(
        &mut self,
        mut frame: AxisFrame,
        host_scale: f64,
        output_scale: f64,
        output_transform: Transform,
    ) -> AxisFrame {
        let transform = if frame.source == Some(AxisSource::Finger) {
            // A stop still belongs to the original axis if the output rotated mid-scroll.
            *self.finger_transform.get_or_insert(output_transform)
        } else {
            output_transform
        };
        if self.finger_direction.iter().all(Option::is_none) {
            self.finger_transform = None;
        }
        if Self::uses_surface_units(&frame) {
            frame.axis =
                host_delta_to_logical(frame.axis, host_scale, output_scale, transform).into();
            if matches!(
                transform,
                Transform::_90 | Transform::_270 | Transform::Flipped90 | Transform::Flipped270
            ) {
                frame.relative_direction = (frame.relative_direction.1, frame.relative_direction.0);
                frame.stop = (frame.stop.1, frame.stop.0);
            }
        }
        frame
    }

    pub(crate) fn relative_direction(
        direction: AxisRelativeDirection,
        reverse: bool,
    ) -> AxisRelativeDirection {
        match (direction, reverse) {
            (AxisRelativeDirection::Identical, true) => AxisRelativeDirection::Inverted,
            (AxisRelativeDirection::Inverted, true) => AxisRelativeDirection::Identical,
            (_, false) => direction,
        }
    }
}

impl Luma {
    pub(crate) fn finish_remote_scroll(&mut self) {
        if let Some(token) = self.scrolling.remote_stop.take() {
            self.loop_handle.remove(token);
            self.end_finger_scroll_delivery();
            self.scrolling.cancel_sequence();
        }
    }

    pub(crate) fn schedule_remote_scroll_stop(&mut self) {
        use smithay::reexports::calloop::timer::{TimeoutAction, Timer};
        // DOM wheel streams have no end event. Stop the original recipient
        // even if the cursor leaves or the viewer disconnects.
        if let Some(token) = self.scrolling.remote_stop.take() {
            self.loop_handle.remove(token);
        }
        self.scrolling.remote_stop = self
            .loop_handle
            .insert_source(Timer::from_duration(REMOTE_SCROLL_IDLE), |_, _, state| {
                state.scrolling.remote_stop = None;
                state.end_finger_scroll_delivery();
                state.scrolling.cancel_sequence();
                TimeoutAction::Drop
            })
            .ok();
        if self.scrolling.remote_stop.is_none() {
            self.end_finger_scroll_delivery();
            self.scrolling.cancel_sequence();
        }
    }

    pub(crate) fn interrupt_finger_scroll(&mut self) {
        self.scrolling.interrupt_finger_sequence();
        self.end_finger_scroll_delivery();
    }

    pub(crate) fn interrupt_finger_scroll_for_surface(&mut self, surface: &WlSurface) {
        if self
            .scrolling
            .delivered_finger
            .as_ref()
            .is_some_and(|delivery| &delivery.surface == surface)
        {
            self.interrupt_finger_scroll();
        }
    }

    pub(crate) fn end_finger_scroll_delivery(&mut self) {
        self.grouped_work.end_finger_scroll();
        if let Some(delivery) = self.scrolling.delivered_finger.take() {
            let seat = self.seat.clone();
            let frame = AxisFrame {
                stop: delivery.axes,
                ..AxisFrame::new(delivery.time).source(AxisSource::Finger)
            };
            PointerTarget::<Luma>::axis(&delivery.surface, &seat, self, frame);
            PointerTarget::<Luma>::frame(&delivery.surface, &seat, self);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn remote_scroll_only_starts_after_idle() {
        let mut scrolling = Scrolling::default();
        let start = Instant::now();
        assert!(!scrolling.awaiting_scroll_damage(start));
        assert!(scrolling.remote_scroll_started(start));
        for ms in [0, 40, 80, 120, 239] {
            assert!(!scrolling.remote_scroll_started(start + Duration::from_millis(ms)));
        }
        assert!(scrolling.awaiting_scroll_damage(start + Duration::from_millis(358)));
        assert!(!scrolling.awaiting_scroll_damage(start + Duration::from_millis(359)));
        assert!(scrolling.remote_scroll_started(start + Duration::from_millis(359)));
    }

    #[test]
    fn finger_axes_latch_independently_until_their_stop() {
        let mut scrolling = Scrolling::default();
        assert!(!scrolling.reverse_axis(Axis::Vertical, AxisSource::Finger, Some(3.0), false));
        scrolling.set(true);
        assert!(scrolling.reverse_axis(Axis::Horizontal, AxisSource::Finger, Some(-5.0), false));
        assert!(!scrolling.reverse_axis(Axis::Vertical, AxisSource::Finger, None, false));
        assert!(!scrolling.reverse_axis(Axis::Vertical, AxisSource::Finger, Some(3.0), false));
        scrolling.reverse_axis(Axis::Vertical, AxisSource::Finger, Some(0.0), true);
        assert!(scrolling.reverse_axis(Axis::Vertical, AxisSource::Finger, Some(3.0), false));
        assert!(scrolling.reverse_axis(Axis::Horizontal, AxisSource::Wheel, Some(1.0), false));
        scrolling.set(false);
        assert!(!scrolling.reverse_axis(
            Axis::Horizontal,
            AxisSource::Continuous,
            Some(1.0),
            false
        ));
        assert!(scrolling.reverse_axis(Axis::Horizontal, AxisSource::Finger, Some(-5.0), false));
        scrolling.reverse_axis(Axis::Horizontal, AxisSource::Finger, None, true);
        assert!(!scrolling.reverse_axis(Axis::Horizontal, AxisSource::Finger, Some(-5.0), false));
        scrolling.cancel_sequence();
        assert!(!scrolling.reverse_axis(Axis::Vertical, AxisSource::Finger, Some(3.0), false));
    }

    #[test]
    fn precise_scroll_keeps_the_rotated_axis_until_its_stop() {
        let mut scrolling = Scrolling::default();
        let horizontal = Axis::Horizontal;
        let finger = AxisSource::Finger;
        let frame = AxisFrame::new(0)
            .source(finger)
            .value(horizontal, 9.0)
            .relative_direction(horizontal, AxisRelativeDirection::Inverted);
        scrolling.reverse_axis(horizontal, finger, Some(9.0), false);
        let projected = scrolling.project_frame(frame, 2.0, 1.5, Transform::_90);
        assert_eq!(projected.axis, (0.0, 12.0));
        assert_eq!(
            projected.relative_direction.1,
            AxisRelativeDirection::Inverted
        );
        scrolling.reverse_axis(horizontal, AxisSource::Continuous, Some(3.0), false);
        let independent = AxisFrame::new(1)
            .source(AxisSource::Continuous)
            .value(horizontal, 3.0);
        assert_eq!(
            scrolling
                .project_frame(independent, 2.0, 1.5, Transform::Normal)
                .axis,
            (4.0, 0.0)
        );
        assert_eq!(
            scrolling
                .project_frame(frame, 2.0, 1.5, Transform::Normal)
                .axis,
            projected.axis
        );

        scrolling.reverse_axis(horizontal, finger, Some(0.0), true);
        let stop = AxisFrame::new(1).source(finger).stop(horizontal);
        assert_eq!(
            scrolling
                .project_frame(stop, 2.0, 1.5, Transform::Normal)
                .stop,
            (false, true)
        );

        scrolling.reverse_axis(horizontal, finger, Some(9.0), false);
        assert_eq!(
            scrolling
                .project_frame(frame, 2.0, 1.5, Transform::Normal)
                .axis,
            (12.0, 0.0)
        );
    }

    #[test]
    fn an_interrupted_finger_sequence_drains_all_axes_before_resuming() {
        let mut scrolling = Scrolling::default();
        assert!(scrolling.accept_finger_frame((3.0, 0.0), (false, false)));
        scrolling.interrupt_finger_sequence();
        assert!(!scrolling.accept_finger_frame((0.0, 4.0), (false, false)));
        assert!(!scrolling.accept_finger_frame((0.0, 0.0), (true, false)));
        assert!(!scrolling.accept_finger_frame((0.0, 2.0), (false, false)));
        assert!(!scrolling.accept_finger_frame((0.0, 0.0), (false, true)));
        assert!(scrolling.accept_finger_frame((5.0, 1.0), (false, false)));
    }
}
