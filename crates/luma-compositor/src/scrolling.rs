use std::path::PathBuf;

use serde_json::{json, Value};
use smithay::backend::input::{Axis, AxisRelativeDirection, AxisSource};

use crate::profile_storage::{self, Writer};

#[derive(Default)]
pub(crate) struct Scrolling {
    reversed: bool,
    finger_direction: [Option<bool>; 2],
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
}
