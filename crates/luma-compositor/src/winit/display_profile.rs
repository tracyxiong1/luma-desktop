//! Last manually applied display configurations for native sessions.
use crate::profile_storage::{self, Writer};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::path::PathBuf;

use super::checked_output_size;

#[derive(Clone, Copy, Deserialize, PartialEq, Serialize)]
#[serde(tag = "topology", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum DisplayMode {
    Single {
        width: i64,
        height: i64,
        scale: f64,
    },
    Virtual {
        connected: bool,
        #[serde(default = "default_scale", skip_serializing_if = "is_default_scale")]
        primary_scale: f64,
        scale: f64,
        rotation: u64,
    },
}

fn default_scale() -> f64 {
    1.0
}

fn is_default_scale(scale: &f64) -> bool {
    *scale == default_scale()
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Record {
    version: u32,
    mode: DisplayMode,
}

#[derive(Default)]
pub(crate) struct DisplayProfile {
    writer: Option<Writer<Record>>,
    load_status: Option<&'static str>,
    pending: Option<(u64, DisplayMode)>,
}

impl DisplayProfile {
    pub(super) fn open(
        directory: PathBuf,
        dual: bool,
        maximum: (i32, i32),
    ) -> (Self, Option<DisplayMode>) {
        let path = directory.join(if dual {
            "display-virtual.json"
        } else {
            "display-single.json"
        });
        let (load_status, mode) = match profile_storage::load::<Record>(&path, 2048) {
            Ok(None) => ("missing", None),
            Ok(Some(Record { version: 1, mode }))
                if match mode {
                    DisplayMode::Single {
                        width,
                        height,
                        scale,
                    } => !dual && checked_output_size(width, height, scale, 640, maximum).is_some(),
                    DisplayMode::Virtual {
                        primary_scale,
                        scale,
                        rotation,
                        ..
                    } => {
                        dual && super::OUTPUT_SCALES.contains(&primary_scale)
                            && super::OUTPUT_SCALES.contains(&scale)
                            && matches!(rotation, 0 | 90 | 180 | 270)
                    }
                } =>
            {
                ("loaded", Some(mode))
            }
            Ok(Some(_)) => ("invalid", None),
            Err(error) => {
                tracing::warn!(%error, path = %path.display(), "Could not read display profile");
                ("invalid", None)
            }
        };
        let writer = match Writer::start(path) {
            Ok(writer) => Some(writer),
            Err(error) => {
                tracing::warn!(%error, "Could not start display profile writer");
                None
            }
        };
        (
            Self {
                writer,
                load_status: Some(load_status),
                pending: None,
            },
            mode,
        )
    }

    pub(super) fn prepare(&mut self, serial: u64, mode: DisplayMode) {
        if self.writer.is_some() {
            self.pending = Some((serial, mode));
        }
    }

    pub(super) fn presented(&mut self, serial: u64, current: Option<DisplayMode>) {
        if self.pending.is_some_and(|(pending, _)| pending <= serial) {
            let (pending, mode) = self.pending.take().unwrap();
            if pending == serial && current == Some(mode) {
                if let Some(writer) = &self.writer {
                    writer.submit(serial, Record { version: 1, mode });
                }
            }
        }
    }

    pub(crate) fn model(&self) -> Value {
        let Some(load_status) = self.load_status else {
            return json!({"status": "disabled"});
        };
        let mut value = self
            .writer
            .as_ref()
            .map_or_else(|| json!({"status": "unavailable"}), Writer::model);
        value["startup"] = json!(load_status);
        value
    }
}
