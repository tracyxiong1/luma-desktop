use std::path::PathBuf;

use serde_json::{json, Value};
use smithay::{
    backend::input::{Axis, AxisRelativeDirection, AxisSource},
    input::pointer::AxisFrame,
    utils::Transform,
};

use crate::{
    profile_storage::{self, Writer},
    winit::host_delta_to_logical,
};

#[derive(Default)]
pub(crate) struct Scrolling {
    reversed: bool,
    finger_direction: [Option<bool>; 2],
    finger_transform: Option<Transform>,
    revision: u64,
    writer: Option<Writer<bool>>,
    read_failed: bool,
    storage_unavailable: bool,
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
        let index = match axis {
            Axis::Horizontal => 0,
            Axis::Vertical => 1,
        };
        let sequence = &mut self.finger_direction[index];
        if source != AxisSource::Finger {
            *sequence = None;
            return self.reversed;
        }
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

#[cfg(test)]
mod tests {
    use super::*;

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
}
