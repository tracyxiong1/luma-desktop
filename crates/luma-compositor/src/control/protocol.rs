//! The v1 JSON wire format. Keep the variable desktop model borrowed: its
//! encoding is shared by all subscribers to the same revision.
use serde::Serialize;
use serde_json::{json, Value};

use crate::Luma;

pub(super) const VERSION: u32 = 1;

pub(super) struct Hello {
    pub snapshot_streams: bool,
    pub periodic_poll: bool,
}

impl Hello {
    pub fn authenticate(request: &Value, token: &str) -> Option<Self> {
        if request["command"] != "hello"
            || request["version"] != VERSION
            || request["token"].as_str() != Some(token)
        {
            return None;
        }
        // Old clients omit this capability. Only a literal true opts in.
        Some(Self {
            snapshot_streams: request["snapshot_streams"].as_bool() == Some(true),
            // Dedicated background samplers can wait for regular maintenance.
            periodic_poll: request["periodic_poll"].as_bool() == Some(true),
        })
    }
}

pub(super) fn reply(request: &Value, epoch: &str, revision: u64) -> Value {
    json!({"event":"reply", "id":request["id"], "epoch":epoch,
           "revision":revision, "status":"rejected"})
}

#[derive(Serialize)]
pub(super) struct Snapshot<'a> {
    epoch: &'a str,
    event: &'static str,
    revision: u64,
    state: &'a Value,
    version: u32,
}

#[derive(Serialize)]
pub(super) struct StreamHeader<'a> {
    bytes: usize,
    epoch: &'a str,
    event: &'static str,
    revision: u64,
    version: u32,
}

impl<'a> Snapshot<'a> {
    pub fn new(epoch: &'a str, revision: u64, state: &'a Value) -> Self {
        Self {
            epoch,
            event: "snapshot",
            revision,
            state,
            version: VERSION,
        }
    }

    pub fn header(&self, bytes: usize) -> StreamHeader<'a> {
        StreamHeader {
            bytes,
            epoch: self.epoch,
            event: "snapshot_stream",
            revision: self.revision,
            version: self.version,
        }
    }
}

#[derive(Serialize)]
pub(super) struct RemoteStatus {
    pub enabled: bool,
}

/// The small, read-only subset used for operational decisions. This is also
/// the legacy metrics response when optional diagnostics are disabled.
#[derive(Serialize)]
pub(super) struct RuntimeStatus {
    pub remote_input: RemoteStatus,
    pub session_lock: &'static str,
    pub sleep_lock: &'static str,
    pub locker_retry_available: bool,
}

impl RuntimeStatus {
    pub fn read(state: &Luma) -> Self {
        Self {
            remote_input: RemoteStatus {
                enabled: state.remote_input.enabled(),
            },
            session_lock: state.lock_status(),
            sleep_lock: state.sleep_lock_status(),
            locker_retry_available: state.locker_retry_available(),
        }
    }

    pub fn write(
        &self,
        reply: &mut Value,
        command: &str,
        diagnostics: bool,
        append_diagnostics: impl FnOnce(&mut Value),
    ) {
        reply["status"] = json!("accepted");
        reply
            .as_object_mut()
            .unwrap()
            .append(json!(self).as_object_mut().unwrap());
        if command == "metrics" {
            if diagnostics {
                append_diagnostics(reply);
            } else {
                reply["diagnostics_enabled"] = json!(false);
            }
        }
    }
}
