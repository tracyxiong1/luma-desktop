//! Remote input leases for one supervised exporter source at a time.
//!
//! This module only decides whether input may flow. The caller must apply a
//! returned `Quarantine` before accepting more input, and must restore the seat
//! only for `Resume`. A terminal marker proves a boundary; it never grants the
//! next lease by itself. There is deliberately no timeout or reset operation.

use serde_json::{json, Value};
use std::collections::HashMap;

mod capture;

const SOURCE_ENV: &str = "LUMA_REMOTE_INPUT_SOURCE";
const SUPERVISED_ENV: &str = "LUMA_REMOTE_INPUT_SUPERVISED";
pub(crate) const POINTER_CANCEL_KEY: u8 = 200; // Private remote F22.
pub(crate) const TERMINAL_KEY: u32 = 201;
pub(crate) const INPUT_CANCEL_KEY: u8 = 202; // Private remote F24.
const MAX_BROWSER_LEASE: usize = 64;

/// Authority captured for one lease. Generations never wrap or reset.
#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize)]
pub enum InputSource {
    Native,
    Remote {
        owner_generation: u64,
        lease_generation: u64,
    },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum InputEffect {
    None,
    Quarantine,
    Resume,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
enum Phase {
    #[default]
    Disabled,
    Fenced,
    Active,
    Draining,
    Blocked,
}

impl Phase {
    fn name(self) -> &'static str {
        match self {
            Self::Disabled => "disabled",
            Self::Fenced => "fenced",
            Self::Active => "active",
            Self::Draining => "draining",
            Self::Blocked => "blocked",
        }
    }
}

#[derive(Debug)]
struct Owner {
    peer_id: u64,
    pid: i32,
    generation: u64,
}

#[derive(Debug)]
struct Lease {
    owner_generation: u64,
    generation: u64,
    browser_lease: String,
    previous_terminal: u64,
    expected_terminal: u64,
    pointer_mask: u8,
    secondary_pointer: bool,
    // RFB symbol -> (guest keycode, pressed in the secondary window).
    control_keycodes: HashMap<u32, (u8, bool)>,
}

/// Bounded state for one source, at most one owner, and its last lease.
///
/// The completed lease is retained for idempotent replies, including when its
/// marker arrived before the owner's retire command. Owner EOF does not erase
/// this identity or its preallocated terminal boundary.
#[derive(Debug, Default)]
pub struct RemoteInput {
    source_epoch: Option<String>,
    supervisor_required: bool,
    control_delivery: bool,
    supervisor_expected_pid: Option<i32>,
    supervisor_peer_id: Option<u64>,
    phase: Phase,
    owner: Option<Owner>,
    owner_generation: u64,
    lease: Option<Lease>,
    lease_generation: u64,
    terminal_count: u64,
    marker_down: bool,
    blocked_reason: Option<&'static str>,
    layout_changes_enabled: bool,
    changing_layout: bool,
    capture: Option<capture::Capture>,
}

impl RemoteInput {
    pub fn from_env() -> Result<Self, &'static str> {
        let source = match std::env::var(SOURCE_ENV) {
            Ok(source) => Some(source),
            Err(std::env::VarError::NotPresent) => None,
            Err(std::env::VarError::NotUnicode(_)) => return Err("invalid_remote_input_source"),
        };
        let required = match std::env::var(SUPERVISED_ENV) {
            Ok(value) if value == "1" => true,
            Err(std::env::VarError::NotPresent) => false,
            _ => return Err("invalid_remote_input_supervision"),
        };
        // Capture the actual parent once. A request cannot nominate another
        // supervisor, and later process reparenting cannot transfer authority.
        let parent_pid = rustix::process::getppid().map(|pid| pid.as_raw_nonzero().get());
        let mut input = Self::configured(source, required, parent_pid)?;
        input.control_delivery = match std::env::var("LUMA_REMOTE_INPUT_DELIVERY") {
            Ok(value) if value == "control" && required => true,
            Err(std::env::VarError::NotPresent) => false,
            _ => return Err("invalid_remote_input_delivery"),
        };
        input.layout_changes_enabled =
            required && std::env::var("LUMA_REMOTE_LAYOUT_CHANGES").as_deref() == Ok("1");
        Ok(input)
    }

    fn configured(
        source: Option<String>,
        supervisor_required: bool,
        parent_pid: Option<i32>,
    ) -> Result<Self, &'static str> {
        let Some(source) = source else {
            return if supervisor_required {
                Err("remote_supervisor_requires_source")
            } else {
                Ok(Self::default())
            };
        };
        let mut input = Self::from_source(source)?;
        input.supervisor_required = supervisor_required;
        input.supervisor_expected_pid = parent_pid.filter(|pid| *pid > 0);
        if supervisor_required && input.supervisor_expected_pid.is_none() {
            return Err("remote_supervisor_parent_unavailable");
        }
        Ok(input)
    }

    #[cfg(test)]
    pub(crate) fn test_control_source(source: &str) -> Self {
        let mut input = Self::from_source(source.to_owned()).unwrap();
        input.control_delivery = true;
        input
    }

    fn from_source(source: String) -> Result<Self, &'static str> {
        if source.len() != 32 || !source.bytes().all(|byte| byte.is_ascii_hexdigit()) {
            return Err("invalid_remote_input_source");
        }
        Ok(Self {
            source_epoch: Some(source),
            phase: Phase::Fenced,
            ..Self::default()
        })
    }

    pub fn enabled(&self) -> bool {
        self.source_epoch.is_some()
    }

    pub(crate) fn uses_control_events(&self) -> bool {
        self.control_delivery
    }

    pub(crate) fn set_control_pointer_mask(&mut self, mask: u8, secondary: bool) -> u8 {
        let lease = self
            .lease
            .as_mut()
            .expect("authorized remote pointer event");
        lease.secondary_pointer = secondary && mask != 0;
        std::mem::replace(&mut lease.pointer_mask, mask)
    }

    // The seat synthesizes releases at lock. Subsequent secondary-window
    // releases are now stale, while the primary can still release held keys.
    pub(crate) fn forget_secondary_input(&mut self) {
        if let Some(lease) = self.lease.as_mut() {
            lease
                .control_keycodes
                .retain(|_, (_, secondary)| !*secondary);
            if lease.secondary_pointer {
                lease.pointer_mask = 0;
                lease.secondary_pointer = false;
            }
        }
    }

    pub(crate) fn control_keycodes(&mut self) -> &mut HashMap<u32, (u8, bool)> {
        &mut self
            .lease
            .as_mut()
            .expect("authorized remote key event")
            .control_keycodes
    }

    pub(crate) fn layout_changes_enabled(&self) -> bool {
        self.layout_changes_enabled
    }

    pub(crate) fn layout_changing(&self) -> bool {
        self.changing_layout
    }

    pub(crate) fn begin_layout_change(&mut self) -> Result<InputEffect, &'static str> {
        if !self.layout_changes_enabled
            || self.supervisor_peer_id.is_none()
            || self.phase != Phase::Active
        {
            return Err("remote_input_not_active");
        }
        self.changing_layout = true;
        Ok(self.retire_active_lease())
    }

    pub(crate) fn authorize_layout_supervisor(
        &self,
        peer: u64,
        pid: i32,
        request: &Value,
    ) -> Result<(), &'static str> {
        if !self.layout_changes_enabled
            || self.supervisor_expected_pid != Some(pid)
            || self.supervisor_peer_id != Some(peer)
        {
            return Err("remote_supervisor_mismatch");
        }
        if request["source_epoch"].as_str() != self.source_epoch.as_deref() {
            return Err("source_epoch_mismatch");
        }
        Ok(())
    }

    pub(crate) fn check_layout_source(&self, next_source: &str) -> Result<(), &'static str> {
        if !self.changing_layout
            || self.phase != Phase::Fenced
            || self.owner.is_some()
            || self.marker_down
        {
            return Err("remote_layout_not_fenced");
        }
        if next_source.len() != 32
            || !next_source.bytes().all(|b| b.is_ascii_hexdigit())
            || Some(next_source) == self.source_epoch.as_deref()
        {
            return Err("invalid_remote_input_source");
        }
        Ok(())
    }

    pub(crate) fn finish_layout_change(&mut self, next_source: String) {
        if let Some(capture) = &mut self.capture {
            capture.reset_gateway();
        }
        self.source_epoch = Some(next_source);
        self.lease = None;
        self.changing_layout = false;
    }

    pub fn allows_input(&self) -> bool {
        matches!(self.phase, Phase::Disabled | Phase::Active)
    }

    /// Capture at host receipt, before any prefix, IME or client queue. Never
    /// use this method to assign a newer source to an already queued event.
    pub fn input_source(&self) -> Option<InputSource> {
        match self.phase {
            Phase::Disabled => Some(InputSource::Native),
            Phase::Active => {
                let owner = self.owner.as_ref()?;
                let lease = self.lease.as_ref()?;
                (owner.generation == lease.owner_generation).then_some(InputSource::Remote {
                    owner_generation: owner.generation,
                    lease_generation: lease.generation,
                })
            }
            _ => None,
        }
    }

    /// Compare only for paired seat cleanup. This is never input permission:
    /// the lease is retained through fencing even after its owner disconnects.
    pub(crate) fn same_cleanup_source(&self, input: InputSource) -> bool {
        match input {
            InputSource::Native => self.phase == Phase::Disabled,
            InputSource::Remote {
                owner_generation,
                lease_generation,
            } => self.lease.as_ref().is_some_and(|lease| {
                owner_generation == lease.owner_generation && lease_generation == lease.generation
            }),
        }
    }

    /// Authorize a gateway action against its live lease without mutating it.
    /// Native sessions retain their existing control-command authorization.
    pub fn authorize_owner(
        &self,
        peer_id: u64,
        pid: i32,
        request: &Value,
    ) -> Result<(), &'static str> {
        if !self.enabled() {
            return Ok(());
        }
        if self.phase != Phase::Active {
            return Err("remote_input_not_active");
        }
        if request.get("source_epoch").and_then(Value::as_str) != self.source_epoch.as_deref() {
            return Err("source_epoch_mismatch");
        }
        if !self.matches_owner(peer_id, pid, request)
            || self.capture.as_ref().is_some_and(|c| !c.allows(pid))
        {
            return Err("remote_owner_mismatch");
        }
        if !self.lease.as_ref().is_some_and(|lease| {
            lease.owner_generation == self.owner_generation
                && Some(lease.browser_lease.as_str()) == Self::browser_lease(request)
                && request.get("lease_generation").and_then(Value::as_u64) == Some(lease.generation)
        }) {
            return Err("remote_lease_mismatch");
        }
        Ok(())
    }

    /// The source and last lease remain visible after EOF or a fatal failure.
    /// Generation counters never move backwards; absent owner fields mean the
    /// previous owner no longer has command authority.
    pub fn snapshot(&self) -> Value {
        let mut state = json!({
            "enabled": self.enabled(),
            "phase": self.phase.name(),
            "allows_input": self.allows_input(),
            "source_epoch": self.source_epoch,
            "delivery": if self.control_delivery { "control" } else { "host" },
            "pixel_scroll": self.control_delivery,
            "supervisor_required": self.supervisor_required,
            "supervisor_expected_pid": self.supervisor_expected_pid,
            "supervisor_peer_id": self.supervisor_peer_id,
            "supervisor_pid": self.supervisor_peer_id.and(self.supervisor_expected_pid),
            "owner_peer_id": self.owner.as_ref().map(|owner| owner.peer_id),
            "owner_pid": self.owner.as_ref().map(|owner| owner.pid),
            "owner_generation": self.owner_generation,
            "lease_generation": self.lease_generation,
            "lease_owner_generation": self.lease.as_ref().map(|lease| lease.owner_generation),
            "browser_lease": self.lease.as_ref().map(|lease| &lease.browser_lease),
            "previous_terminal": self.lease.as_ref().map(|lease| lease.previous_terminal),
            "expected_terminal": self.lease.as_ref().map(|lease| lease.expected_terminal),
            "terminal_count": self.terminal_count,
            "marker_down": self.marker_down,
            "blocked_reason": self.blocked_reason,
            "changing_layout": self.changing_layout,
        });
        if let Some(capture) = &self.capture {
            capture.describe(&mut state);
        }
        state
    }

    /// `peer_id` must be unique for the lifetime of a control connection; `pid`
    /// comes from its peer credentials, never from the request body. Status is
    /// read-only and may be queried before registering an owner.
    pub fn command(
        &mut self,
        peer_id: u64,
        pid: i32,
        command: &str,
        request: &Value,
    ) -> (Result<(), &'static str>, InputEffect) {
        if command == "remote_input_status" {
            return (Ok(()), InputEffect::None);
        }
        if !matches!(
            command,
            "register_remote_owner"
                | "remote_input_acquire"
                | "remote_input_begin_retire"
                | "register_remote_supervisor"
                | "remote_input_source_failed"
        ) {
            return (Err("unknown_remote_input_command"), InputEffect::None);
        }
        if !self.enabled() {
            return (Err("remote_input_disabled"), InputEffect::None);
        }
        // A trusted supervisor may retry a failure notification after an ACK
        // was lost. Validate its authority even when the source is blocked.
        if command == "remote_input_source_failed" {
            if request.get("source_epoch").and_then(Value::as_str) != self.source_epoch.as_deref() {
                return (Err("source_epoch_mismatch"), InputEffect::None);
            }
            return self.source_failed(peer_id, pid, request);
        }
        if self.phase == Phase::Blocked {
            return (Err("remote_input_blocked"), InputEffect::None);
        }
        if request.get("source_epoch").and_then(Value::as_str) != self.source_epoch.as_deref() {
            return (Err("source_epoch_mismatch"), InputEffect::None);
        }
        match command {
            "register_remote_supervisor" => self.register_supervisor(peer_id, pid),
            "register_remote_owner" => self.register_owner(peer_id, pid),
            "remote_input_acquire" => self.acquire(peer_id, pid, request),
            "remote_input_begin_retire" => self.begin_retire(peer_id, pid, request),
            _ => unreachable!("remote input command was checked above"),
        }
    }

    fn register_supervisor(
        &mut self,
        peer_id: u64,
        pid: i32,
    ) -> (Result<(), &'static str>, InputEffect) {
        if pid <= 0 || self.supervisor_expected_pid != Some(pid) {
            return (Err("remote_supervisor_pid_mismatch"), InputEffect::None);
        }
        if let Some(current) = self.supervisor_peer_id {
            return if current == peer_id {
                (Ok(()), InputEffect::None)
            } else {
                (Err("remote_supervisor_in_use"), InputEffect::None)
            };
        }
        if self.phase != Phase::Fenced {
            return (Err("remote_input_not_fenced"), InputEffect::None);
        }
        self.supervisor_peer_id = Some(peer_id);
        (Ok(()), InputEffect::None)
    }

    fn source_failed(
        &mut self,
        peer_id: u64,
        pid: i32,
        request: &Value,
    ) -> (Result<(), &'static str>, InputEffect) {
        if pid <= 0
            || self.supervisor_expected_pid != Some(pid)
            || self.supervisor_peer_id != Some(peer_id)
        {
            return (Err("remote_supervisor_mismatch"), InputEffect::None);
        }
        let reason = match request.get("reason").and_then(Value::as_str) {
            Some("exporter_exited") => "exporter_exited",
            Some("session_shutdown") => "session_shutdown",
            Some("source_identity_mismatch") => "source_identity_mismatch",
            Some("source_configuration_changed") => "source_configuration_changed",
            _ => return (Err("invalid_remote_source_failure"), InputEffect::None),
        };
        (Ok(()), self.block(reason))
    }

    fn register_owner(
        &mut self,
        peer_id: u64,
        pid: i32,
    ) -> (Result<(), &'static str>, InputEffect) {
        if pid <= 0 {
            return (Err("invalid_owner_pid"), InputEffect::None);
        }
        if self.capture.as_ref().is_some_and(|c| !c.allows(pid)) {
            return (Err("remote_input_not_fenced"), InputEffect::None);
        }
        if let Some(owner) = &self.owner {
            return if owner.peer_id == peer_id && owner.pid == pid {
                (Ok(()), InputEffect::None)
            } else {
                (Err("remote_owner_in_use"), InputEffect::None)
            };
        }
        if self.phase != Phase::Fenced || self.changing_layout {
            return (Err("remote_input_not_fenced"), InputEffect::None);
        }
        let Some(generation) = self.owner_generation.checked_add(1) else {
            return self.fail("owner_generation_overflow");
        };
        self.owner_generation = generation;
        self.owner = Some(Owner {
            peer_id,
            pid,
            generation,
        });
        (Ok(()), InputEffect::None)
    }

    fn matches_owner(&self, peer_id: u64, pid: i32, request: &Value) -> bool {
        self.owner.as_ref().is_some_and(|owner| {
            owner.peer_id == peer_id
                && owner.pid == pid
                && request.get("owner_generation").and_then(Value::as_u64) == Some(owner.generation)
        })
    }

    fn browser_lease(request: &Value) -> Option<&str> {
        request
            .get("browser_lease")
            .and_then(Value::as_str)
            .filter(|lease| {
                !lease.is_empty()
                    && lease.len() <= MAX_BROWSER_LEASE
                    && lease
                        .bytes()
                        .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_'))
            })
    }

    fn acquire(
        &mut self,
        peer_id: u64,
        pid: i32,
        request: &Value,
    ) -> (Result<(), &'static str>, InputEffect) {
        if !self.matches_owner(peer_id, pid, request) {
            return (Err("remote_owner_mismatch"), InputEffect::None);
        }
        if self.supervisor_required && self.supervisor_peer_id.is_none() {
            return (Err("remote_supervisor_not_registered"), InputEffect::None);
        }
        let Some(browser_lease) = Self::browser_lease(request) else {
            return (Err("invalid_browser_lease"), InputEffect::None);
        };
        let Some(previous_terminal) = request.get("previous_terminal").and_then(Value::as_u64)
        else {
            return (Err("terminal_count_mismatch"), InputEffect::None);
        };
        if self.capture.as_ref().is_some_and(|c| !c.allows(pid)) {
            return (Err("remote_input_not_fenced"), InputEffect::None);
        }
        // A retry must not turn a completed or draining lease active again.
        if self.lease.as_ref().is_some_and(|lease| {
            lease.owner_generation == self.owner_generation
                && lease.browser_lease == browser_lease
                && lease.previous_terminal == previous_terminal
        }) {
            return (Ok(()), InputEffect::None);
        }
        if self.phase != Phase::Fenced || self.changing_layout {
            return (Err("remote_input_not_fenced"), InputEffect::None);
        }
        if previous_terminal != self.terminal_count {
            return (Err("terminal_count_mismatch"), InputEffect::None);
        }
        let Some(expected_terminal) = self.terminal_count.checked_add(1) else {
            return self.fail("terminal_count_overflow");
        };
        let Some(generation) = self.lease_generation.checked_add(1) else {
            return self.fail("lease_generation_overflow");
        };
        if self.capture.as_mut().is_some_and(|c| !c.grant()) {
            return (Err("remote_frame_not_ready"), InputEffect::None);
        }
        self.lease_generation = generation;
        self.lease = Some(Lease {
            owner_generation: self.owner_generation,
            generation,
            browser_lease: browser_lease.to_owned(),
            previous_terminal,
            expected_terminal,
            pointer_mask: 0,
            secondary_pointer: false,
            control_keycodes: HashMap::new(),
        });
        self.marker_down = false;
        self.phase = Phase::Active;
        (Ok(()), InputEffect::Resume)
    }

    fn begin_retire(
        &mut self,
        peer_id: u64,
        pid: i32,
        request: &Value,
    ) -> (Result<(), &'static str>, InputEffect) {
        if !self.matches_owner(peer_id, pid, request) {
            return (Err("remote_owner_mismatch"), InputEffect::None);
        }
        let Some(browser_lease) = Self::browser_lease(request) else {
            return (Err("invalid_browser_lease"), InputEffect::None);
        };
        if !self.lease.as_ref().is_some_and(|lease| {
            lease.owner_generation == self.owner_generation
                && lease.browser_lease == browser_lease
                && request.get("lease_generation").and_then(Value::as_u64) == Some(lease.generation)
        }) {
            return (Err("remote_lease_mismatch"), InputEffect::None);
        }
        match self.phase {
            Phase::Active => (Ok(()), self.retire_active_lease()),
            Phase::Draining | Phase::Fenced => (Ok(()), InputEffect::None),
            _ => unreachable!("disabled and blocked were rejected before checking the lease"),
        }
    }

    fn retire_active_lease(&mut self) -> InputEffect {
        if self.control_delivery {
            // Control input and quarantine run on the same event loop. Future
            // messages must pass lease authorization before they reach the seat.
            self.terminal_count = self.lease.as_ref().expect("active lease").expected_terminal;
            self.phase = Phase::Fenced;
        } else {
            self.phase = Phase::Draining;
        }
        InputEffect::Quarantine
    }

    /// Consume the reserved physical marker only in a remote session. Its press
    /// fences input immediately, even if the retire command has not arrived.
    /// Its release confirms exactly the boundary allocated by `acquire`.
    pub fn marker(&mut self, code: u32, pressed: bool) -> (bool, InputEffect) {
        if code != TERMINAL_KEY || !self.enabled() || self.control_delivery {
            return (false, InputEffect::None);
        }
        if self.phase == Phase::Blocked {
            return (true, InputEffect::None);
        }
        if pressed {
            if self.marker_down {
                return (true, self.block("duplicate_terminal_press"));
            }
            if !matches!(self.phase, Phase::Active | Phase::Draining) || self.lease.is_none() {
                return (true, self.block("unexpected_terminal_press"));
            }
            self.marker_down = true;
            let effect = if self.phase == Phase::Active {
                self.phase = Phase::Draining;
                InputEffect::Quarantine
            } else {
                InputEffect::None
            };
            return (true, effect);
        }
        if !self.marker_down {
            return (true, self.block("orphan_terminal_release"));
        }
        let Some(lease) = self.lease.as_ref() else {
            return (true, self.block("invalid_terminal_state"));
        };
        if self.phase != Phase::Draining {
            return (true, self.block("invalid_terminal_state"));
        }
        let Some(expected_terminal) = self.terminal_count.checked_add(1) else {
            return (true, self.block("terminal_count_overflow"));
        };
        if lease.expected_terminal != expected_terminal {
            return (true, self.block("terminal_count_mismatch"));
        }
        self.terminal_count = expected_terminal;
        self.marker_down = false;
        self.phase = Phase::Fenced;
        (true, InputEffect::None)
    }

    /// Closing the owner revokes its authority. The host path must still
    /// observe the exporter boundary. Losing supervision blocks either path.
    pub fn owner_closed(&mut self, peer_id: u64) -> InputEffect {
        let effect = if self.supervisor_peer_id == Some(peer_id) {
            self.supervisor_peer_id = None;
            self.block("remote_supervisor_closed")
        } else {
            InputEffect::None
        };
        if !self
            .owner
            .as_ref()
            .is_some_and(|owner| owner.peer_id == peer_id)
        {
            return effect;
        }
        self.owner = None;
        if let Some(capture) = &mut self.capture {
            capture.owner_closed();
        }
        if self.phase == Phase::Active {
            self.retire_active_lease()
        } else {
            effect
        }
    }

    /// Permanently close this core's remote source after a trusted supervisor
    /// failure. Keep the first cause and identity for diagnosis. Native sessions
    /// are unaffected; neither a new owner nor a marker can reset a blocked one.
    pub fn block(&mut self, reason: &'static str) -> InputEffect {
        if !self.enabled() || self.phase == Phase::Blocked {
            return InputEffect::None;
        }
        self.phase = Phase::Blocked;
        self.changing_layout = false;
        self.blocked_reason = Some(reason);
        InputEffect::Quarantine
    }

    fn fail(&mut self, reason: &'static str) -> (Result<(), &'static str>, InputEffect) {
        (Err(reason), self.block(reason))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const SOURCE: &str = "0123456789abcdef0123456789abcdef";
    const PEER: u64 = 10;
    const PID: i32 = 123;

    fn remote() -> RemoteInput {
        RemoteInput::from_source(SOURCE.to_owned()).unwrap()
    }

    #[test]
    fn control_cleanup_markers_do_not_require_an_x11_keymap() {
        use crate::switcher_input::SystemKeys;
        use smithay::backend::input::{KeyState, Keycode};

        let pointer = Keycode::new(200);
        let terminal = Keycode::new(201);
        let cleanup = Keycode::new(202);
        let mut native = SystemKeys::for_input(&RemoteInput::default());
        for code in [pointer, terminal, cleanup] {
            assert!(!native.is_cancel_marker(code));
            native.track_remote_input_cleanup(code, KeyState::Pressed);
            assert!(!native.remote_input_cleanup);
        }

        let mut input = remote();
        input.control_delivery = true;
        let mut keys = SystemKeys::for_input(&input);
        assert!(keys.is_cancel_marker(pointer));
        assert!(!keys.is_cancel_marker(terminal));
        assert!(keys.is_cancel_marker(cleanup));
        keys.track_remote_input_cleanup(pointer, KeyState::Pressed);
        assert!(!keys.remote_input_cleanup);
        keys.track_remote_input_cleanup(cleanup, KeyState::Pressed);
        assert!(keys.remote_input_cleanup);
        keys.track_remote_input_cleanup(cleanup, KeyState::Released);
        assert!(!keys.remote_input_cleanup);
        keys.track_remote_input_cleanup(cleanup, KeyState::Pressed);
        keys.reset();
        assert!(!keys.remote_input_cleanup);
        assert!(keys.is_cancel_marker(cleanup));
    }

    fn identity() -> Value {
        json!({
            "source_epoch": SOURCE,
            "owner_generation": 1,
            "browser_lease": "browser-a",
            "previous_terminal": 0,
            "lease_generation": 1,
        })
    }

    fn send(
        input: &mut RemoteInput,
        command: &str,
        request: &Value,
    ) -> (Result<(), &'static str>, InputEffect) {
        input.command(PEER, PID, command, request)
    }

    fn registered() -> RemoteInput {
        let mut input = remote();
        assert_eq!(
            send(&mut input, "register_remote_owner", &identity()),
            (Ok(()), InputEffect::None)
        );
        input
    }

    fn active() -> RemoteInput {
        let mut input = registered();
        assert_eq!(
            send(&mut input, "remote_input_acquire", &identity()),
            (Ok(()), InputEffect::Resume)
        );
        input
    }

    fn terminal(input: &mut RemoteInput) {
        assert!(input.marker(TERMINAL_KEY, true).0);
        assert_eq!(input.marker(TERMINAL_KEY, false), (true, InputEffect::None));
        assert_eq!(input.phase, Phase::Fenced);
        assert!(!input.allows_input());
    }

    #[test]
    fn layout_replacement_requires_terminal_and_owner_eof_and_preserves_generations() {
        const NEXT: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
        const SUPERVISOR: u64 = 12;
        let mut input =
            RemoteInput::configured(Some(SOURCE.to_owned()), true, Some(PID + 1)).unwrap();
        input.layout_changes_enabled = true;
        assert_eq!(input.register_supervisor(SUPERVISOR, PID + 1).0, Ok(()));
        assert_eq!(
            send(&mut input, "register_remote_owner", &identity()).0,
            Ok(())
        );
        assert_eq!(
            send(&mut input, "remote_input_acquire", &identity()).0,
            Ok(())
        );
        assert_eq!(
            input.authorize_layout_supervisor(PEER, PID, &identity()),
            Err("remote_supervisor_mismatch")
        );
        assert_eq!(
            input.authorize_layout_supervisor(SUPERVISOR, PID + 1, &identity()),
            Ok(())
        );
        assert_eq!(input.begin_layout_change(), Ok(InputEffect::Quarantine));
        assert_eq!(
            input.check_layout_source(NEXT),
            Err("remote_layout_not_fenced")
        );
        terminal(&mut input);
        assert_eq!(
            input.check_layout_source(NEXT),
            Err("remote_layout_not_fenced")
        );
        input.owner_closed(PEER);
        assert_eq!(
            send(&mut input, "register_remote_owner", &identity()).0,
            Err("remote_input_not_fenced")
        );
        assert_eq!(
            input.check_layout_source(SOURCE),
            Err("invalid_remote_input_source")
        );
        assert_eq!(input.check_layout_source(NEXT), Ok(()));
        input.finish_layout_change(NEXT.to_owned());
        let replacement = json!({"source_epoch":NEXT,"owner_generation":2,
                                 "browser_lease":"browser-b","previous_terminal":1});
        assert_eq!(
            send(&mut input, "register_remote_owner", &identity()).0,
            Err("source_epoch_mismatch")
        );
        assert_eq!(
            send(&mut input, "register_remote_owner", &replacement).0,
            Ok(())
        );
        assert_eq!(
            send(&mut input, "remote_input_acquire", &replacement).0,
            Ok(())
        );
        assert_eq!(
            (
                input.owner_generation,
                input.lease_generation,
                input.terminal_count
            ),
            (2, 2, 1)
        );
    }

    #[test]
    fn captured_source_is_absent_during_retirement_and_distinct_after_reacquire() {
        assert_eq!(
            RemoteInput::default().input_source(),
            Some(InputSource::Native)
        );
        assert_eq!(remote().input_source(), None);
        let mut input = active();
        let old = input.input_source().unwrap();
        assert_eq!(
            send(&mut input, "remote_input_begin_retire", &identity()),
            (Ok(()), InputEffect::Quarantine)
        );
        assert_eq!(input.input_source(), None);
        assert!(input.same_cleanup_source(old));
        assert!(!input.same_cleanup_source(InputSource::Native));
        terminal(&mut input);
        assert_eq!(input.input_source(), None);
        let mut next = identity();
        next["previous_terminal"] = json!(1);
        next["browser_lease"] = json!("browser-b");
        assert_eq!(
            send(&mut input, "remote_input_acquire", &next),
            (Ok(()), InputEffect::Resume)
        );
        assert_eq!(
            input.input_source(),
            Some(InputSource::Remote {
                owner_generation: 1,
                lease_generation: 2
            })
        );
        assert_ne!(input.input_source(), Some(old));
        assert!(!input.same_cleanup_source(old));
        assert_eq!(input.block("source_died"), InputEffect::Quarantine);
        assert_eq!(input.input_source(), None);
    }

    #[test]
    fn captured_source_never_survives_owner_eof_and_rebind() {
        let mut input = active();
        let old = input.input_source().unwrap();
        assert_eq!(input.owner_closed(PEER), InputEffect::Quarantine);
        assert_eq!(input.input_source(), None);
        assert!(input.same_cleanup_source(old));
        assert!(!input.same_cleanup_source(InputSource::Native));
        terminal(&mut input);
        assert_eq!(
            input.command(PEER + 1, PID, "register_remote_owner", &identity()),
            (Ok(()), InputEffect::None)
        );
        assert_eq!(input.input_source(), None);
        let mut next = identity();
        next["owner_generation"] = json!(2);
        next["previous_terminal"] = json!(1);
        next["browser_lease"] = json!("browser-b");
        assert_eq!(
            input.command(PEER + 1, PID, "remote_input_acquire", &next),
            (Ok(()), InputEffect::Resume)
        );
        assert_eq!(
            input.input_source(),
            Some(InputSource::Remote {
                owner_generation: 2,
                lease_generation: 2
            })
        );
        assert_ne!(input.input_source(), Some(old));
        assert!(!input.same_cleanup_source(old));
    }

    #[test]
    fn native_default_does_not_reserve_keys_or_gate_input() {
        let mut input = RemoteInput::default();
        assert!(!input.enabled());
        assert!(input.allows_input());
        for code in [30, TERMINAL_KEY, 202] {
            for pressed in [true, false] {
                assert_eq!(input.marker(code, pressed), (false, InputEffect::None));
            }
        }
        assert_eq!(input.block("source_died"), InputEffect::None);
        assert_eq!(input.owner_closed(PEER), InputEffect::None);
        assert_eq!(
            send(&mut input, "remote_input_status", &Value::Null),
            (Ok(()), InputEffect::None)
        );
        assert_eq!(
            send(&mut input, "register_remote_owner", &identity()),
            (Err("remote_input_disabled"), InputEffect::None)
        );
        assert_eq!(input.snapshot()["phase"], "disabled");
    }

    #[test]
    fn source_is_exact_bounded_ascii_hex_and_initially_fenced() {
        for source in [
            "",
            "0123456789abcdef0123456789abcde",
            "0123456789abcdef0123456789abcdef0",
            "g123456789abcdef0123456789abcdef",
            "é123456789abcdef0123456789abcde",
        ] {
            assert_eq!(
                RemoteInput::from_source(source.to_owned()).unwrap_err(),
                "invalid_remote_input_source"
            );
        }
        let input = RemoteInput::from_source(SOURCE.to_uppercase()).unwrap();
        assert!(input.enabled());
        assert!(!input.allows_input());
        assert_eq!(input.phase, Phase::Fenced);
        assert_eq!(input.terminal_count, 0);
        assert_eq!(input.snapshot()["source_epoch"], SOURCE.to_uppercase());
        assert!(input.snapshot()["expected_terminal"].is_null());
    }

    #[test]
    fn owner_is_bound_to_both_connection_and_peer_credentials() {
        let mut input = registered();
        let before = input.snapshot();
        assert_eq!(
            send(&mut input, "register_remote_owner", &identity()),
            (Ok(()), InputEffect::None)
        );
        for (peer, pid) in [(PEER + 1, PID), (PEER, PID + 1)] {
            assert_eq!(
                input.command(peer, pid, "register_remote_owner", &identity()),
                (Err("remote_owner_in_use"), InputEffect::None)
            );
            assert_eq!(
                input.command(peer, pid, "remote_input_acquire", &identity()),
                (Err("remote_owner_mismatch"), InputEffect::None)
            );
        }
        assert_eq!(input.snapshot(), before);
        assert_eq!(
            remote().command(PEER, 0, "register_remote_owner", &identity()),
            (Err("invalid_owner_pid"), InputEffect::None)
        );
    }

    #[test]
    fn source_and_owner_replays_cannot_mutate_state() {
        let mut input = active();
        let before = input.snapshot();
        let mut request = identity();
        request["source_epoch"] = json!(SOURCE.to_uppercase());
        for command in [
            "register_remote_owner",
            "remote_input_acquire",
            "remote_input_begin_retire",
        ] {
            assert_eq!(
                send(&mut input, command, &request),
                (Err("source_epoch_mismatch"), InputEffect::None)
            );
        }
        request = identity();
        request["owner_generation"] = json!(0);
        for command in ["remote_input_acquire", "remote_input_begin_retire"] {
            assert_eq!(
                send(&mut input, command, &request),
                (Err("remote_owner_mismatch"), InputEffect::None)
            );
        }
        assert_eq!(input.snapshot(), before);
    }

    #[test]
    fn browser_lease_validation_does_not_consume_a_generation() {
        let mut input = registered();
        let before = input.snapshot();
        for browser in ["".to_owned(), "a".repeat(65), "a/b".into(), "浏览器".into()] {
            let mut request = identity();
            request["browser_lease"] = json!(browser);
            assert_eq!(
                send(&mut input, "remote_input_acquire", &request),
                (Err("invalid_browser_lease"), InputEffect::None)
            );
        }
        assert_eq!(input.snapshot(), before);
        let mut request = identity();
        request["browser_lease"] = json!(format!("Az09-_{}", "a".repeat(58)));
        assert_eq!(
            send(&mut input, "remote_input_acquire", &request),
            (Ok(()), InputEffect::Resume)
        );
        assert_eq!(input.lease_generation, 1);
    }

    #[test]
    fn acquire_requires_exact_terminal_and_registered_owner() {
        let mut input = remote();
        assert_eq!(
            send(&mut input, "remote_input_acquire", &identity()),
            (Err("remote_owner_mismatch"), InputEffect::None)
        );
        input = registered();
        let before = input.snapshot();
        for previous in [Value::Null, json!(-1), json!(0.0), json!(1), json!("0")] {
            let mut request = identity();
            request["previous_terminal"] = previous;
            assert_eq!(
                send(&mut input, "remote_input_acquire", &request),
                (Err("terminal_count_mismatch"), InputEffect::None)
            );
        }
        assert_eq!(input.snapshot(), before);
    }

    #[test]
    fn retire_first_keeps_one_boundary_and_retries_never_resume() {
        let mut input = active();
        assert!(input.allows_input());
        assert_eq!(input.snapshot()["expected_terminal"], 1);
        assert_eq!(
            send(&mut input, "register_remote_owner", &identity()),
            (Ok(()), InputEffect::None)
        );
        assert_eq!(
            send(&mut input, "remote_input_acquire", &identity()),
            (Ok(()), InputEffect::None)
        );
        assert_eq!(
            send(&mut input, "remote_input_begin_retire", &identity()),
            (Ok(()), InputEffect::Quarantine)
        );
        for command in ["remote_input_acquire", "remote_input_begin_retire"] {
            assert_eq!(
                send(&mut input, command, &identity()),
                (Ok(()), InputEffect::None)
            );
            assert_eq!(input.phase, Phase::Draining);
        }
        assert_eq!(input.marker(TERMINAL_KEY, true), (true, InputEffect::None));
        assert!(!input.allows_input());
        assert_eq!(input.terminal_count, 0);
        assert_eq!(input.marker(TERMINAL_KEY, false), (true, InputEffect::None));
        for command in ["remote_input_acquire", "remote_input_begin_retire"] {
            assert_eq!(
                send(&mut input, command, &identity()),
                (Ok(()), InputEffect::None)
            );
            assert_eq!(input.phase, Phase::Fenced);
        }
        assert_eq!(input.terminal_count, 1);
        assert_eq!(input.lease_generation, 1);
    }

    #[test]
    fn marker_before_retire_confirms_the_preallocated_boundary() {
        let mut input = active();
        assert_eq!(
            input.marker(TERMINAL_KEY, true),
            (true, InputEffect::Quarantine)
        );
        assert_eq!(input.phase, Phase::Draining);
        assert_eq!(input.terminal_count, 0);
        assert_eq!(input.marker(TERMINAL_KEY, false), (true, InputEffect::None));
        assert_eq!(input.terminal_count, 1);
        let before = input.snapshot();
        assert_eq!(
            send(&mut input, "remote_input_begin_retire", &identity()),
            (Ok(()), InputEffect::None)
        );
        assert_eq!(input.snapshot(), before);
    }

    #[test]
    fn retire_between_marker_halves_does_not_rebaseline() {
        let mut input = active();
        input.marker(TERMINAL_KEY, true);
        assert_eq!(
            send(&mut input, "remote_input_begin_retire", &identity()),
            (Ok(()), InputEffect::None)
        );
        assert_eq!(input.snapshot()["expected_terminal"], 1);
        assert_eq!(input.marker(TERMINAL_KEY, false), (true, InputEffect::None));
        assert_eq!(input.terminal_count, 1);
    }

    #[test]
    fn a_new_lease_needs_fenced_state_and_its_exact_previous_terminal() {
        let mut input = active();
        let mut next = identity();
        next["browser_lease"] = json!("browser-b");
        assert_eq!(
            send(&mut input, "remote_input_acquire", &next),
            (Err("remote_input_not_fenced"), InputEffect::None)
        );
        terminal(&mut input);
        assert_eq!(
            send(&mut input, "remote_input_acquire", &next),
            (Err("terminal_count_mismatch"), InputEffect::None)
        );
        next["previous_terminal"] = json!(1);
        assert_eq!(
            send(&mut input, "remote_input_acquire", &next),
            (Ok(()), InputEffect::Resume)
        );
        assert_eq!(input.lease_generation, 2);
        assert_eq!(input.snapshot()["expected_terminal"], 2);
        assert_eq!(
            send(&mut input, "remote_input_begin_retire", &identity()),
            (Err("remote_lease_mismatch"), InputEffect::None)
        );
        assert!(input.allows_input());
    }

    #[test]
    fn wrong_lease_cannot_retire_the_current_one() {
        let mut input = active();
        let before = input.snapshot();
        for (field, value) in [
            ("browser_lease", json!("browser-b")),
            ("lease_generation", json!(0)),
            ("lease_generation", json!(2)),
            ("lease_generation", Value::Null),
        ] {
            let mut request = identity();
            request[field] = value;
            assert_eq!(
                send(&mut input, "remote_input_begin_retire", &request),
                (Err("remote_lease_mismatch"), InputEffect::None)
            );
        }
        assert_eq!(input.snapshot(), before);
    }

    #[test]
    fn eof_quarantines_and_new_owner_cannot_skip_the_terminal() {
        let mut input = active();
        assert_eq!(input.owner_closed(PEER + 1), InputEffect::None);
        assert!(input.allows_input());
        assert_eq!(input.owner_closed(PEER), InputEffect::Quarantine);
        assert_eq!(input.owner_closed(PEER), InputEffect::None);
        assert_eq!(input.phase, Phase::Draining);
        assert!(input.snapshot()["owner_peer_id"].is_null());
        assert_eq!(input.snapshot()["lease_owner_generation"], 1);
        assert_eq!(
            input.command(PEER + 1, PID, "register_remote_owner", &identity()),
            (Err("remote_input_not_fenced"), InputEffect::None)
        );
        assert_eq!(
            send(&mut input, "remote_input_begin_retire", &identity()),
            (Err("remote_owner_mismatch"), InputEffect::None)
        );
        terminal(&mut input);
        assert_eq!(
            input.command(PEER + 1, PID, "register_remote_owner", &identity()),
            (Ok(()), InputEffect::None)
        );
        assert_eq!(input.owner_generation, 2);
        assert_eq!(
            send(&mut input, "remote_input_acquire", &identity()),
            (Err("remote_owner_mismatch"), InputEffect::None)
        );
        let mut next = identity();
        next["owner_generation"] = json!(2);
        next["previous_terminal"] = json!(1);
        assert_eq!(
            input.command(PEER + 1, PID, "remote_input_acquire", &next),
            (Ok(()), InputEffect::Resume)
        );
        assert_eq!(input.snapshot()["expected_terminal"], 2);
        assert_eq!(input.snapshot()["lease_owner_generation"], 2);
    }

    #[test]
    fn eof_between_marker_halves_keeps_the_pending_boundary() {
        let mut input = active();
        input.marker(TERMINAL_KEY, true);
        assert_eq!(input.owner_closed(PEER), InputEffect::None);
        assert!(input.marker_down);
        assert_eq!(input.marker(TERMINAL_KEY, false), (true, InputEffect::None));
        assert_eq!(input.phase, Phase::Fenced);
        assert_eq!(input.terminal_count, 1);
        assert!(input.owner.is_none());
    }

    #[test]
    fn eof_after_fence_allows_rebind_without_an_extra_marker() {
        let mut input = active();
        terminal(&mut input);
        assert_eq!(input.owner_closed(PEER), InputEffect::None);
        assert_eq!(
            input.command(PEER + 1, PID + 1, "register_remote_owner", &identity()),
            (Ok(()), InputEffect::None)
        );
        assert_eq!(input.owner_generation, 2);
        assert_eq!(input.terminal_count, 1);
        assert!(!input.allows_input());
    }

    #[test]
    fn marker_without_a_lease_or_without_press_permanently_blocks() {
        for (mut input, pressed, reason) in [
            (remote(), true, "unexpected_terminal_press"),
            (registered(), true, "unexpected_terminal_press"),
            (remote(), false, "orphan_terminal_release"),
            (active(), false, "orphan_terminal_release"),
        ] {
            assert_eq!(
                input.marker(TERMINAL_KEY, pressed),
                (true, InputEffect::Quarantine)
            );
            assert_eq!(input.phase, Phase::Blocked);
            assert_eq!(input.blocked_reason, Some(reason));
            assert_eq!(input.terminal_count, 0);
            assert!(!input.allows_input());
        }
    }

    #[test]
    fn duplicate_press_and_extra_marker_cannot_grant_another_boundary() {
        let mut input = active();
        input.marker(TERMINAL_KEY, true);
        assert_eq!(
            input.marker(TERMINAL_KEY, true),
            (true, InputEffect::Quarantine)
        );
        assert_eq!(input.blocked_reason, Some("duplicate_terminal_press"));
        assert_eq!(input.marker(TERMINAL_KEY, false), (true, InputEffect::None));
        assert_eq!(input.terminal_count, 0);
        for pressed in [true, false] {
            let mut input = active();
            terminal(&mut input);
            assert_eq!(
                input.marker(TERMINAL_KEY, pressed),
                (true, InputEffect::Quarantine)
            );
            assert_eq!(input.phase, Phase::Blocked);
            assert_eq!(input.terminal_count, 1);
        }
    }

    #[test]
    fn unrelated_keys_never_change_the_lease_state() {
        let mut input = active();
        let before = input.snapshot();
        for code in [0, 30, 200, 202, u32::MAX] {
            for pressed in [true, false] {
                assert_eq!(input.marker(code, pressed), (false, InputEffect::None));
            }
        }
        assert_eq!(input.snapshot(), before);
    }

    #[test]
    fn trusted_source_failure_cannot_be_cleared_by_any_peer_or_marker() {
        let mut input = active();
        assert_eq!(input.block("source_died"), InputEffect::Quarantine);
        assert_eq!(input.block("later_failure"), InputEffect::None);
        assert_eq!(input.blocked_reason, Some("source_died"));
        input.owner_closed(PEER);
        for command in [
            "register_remote_owner",
            "remote_input_acquire",
            "remote_input_begin_retire",
        ] {
            assert_eq!(
                send(&mut input, command, &identity()),
                (Err("remote_input_blocked"), InputEffect::None)
            );
        }
        for pressed in [true, false] {
            assert_eq!(
                input.marker(TERMINAL_KEY, pressed),
                (true, InputEffect::None)
            );
        }
        assert_eq!(
            send(&mut input, "remote_input_status", &Value::Null),
            (Ok(()), InputEffect::None)
        );
        assert_eq!(input.phase, Phase::Blocked);
        assert_eq!(input.terminal_count, 0);
    }

    #[test]
    fn owner_and_lease_generation_overflow_block_without_wrapping() {
        let mut input = remote();
        input.owner_generation = u64::MAX;
        assert_eq!(
            send(&mut input, "register_remote_owner", &identity()),
            (Err("owner_generation_overflow"), InputEffect::Quarantine)
        );
        assert_eq!(input.owner_generation, u64::MAX);
        assert!(input.owner.is_none());
        assert_eq!(input.phase, Phase::Blocked);

        let mut input = registered();
        input.lease_generation = u64::MAX;
        assert_eq!(
            send(&mut input, "remote_input_acquire", &identity()),
            (Err("lease_generation_overflow"), InputEffect::Quarantine)
        );
        assert_eq!(input.lease_generation, u64::MAX);
        assert!(input.lease.is_none());
        assert_eq!(input.phase, Phase::Blocked);
    }

    #[test]
    fn terminal_overflow_blocks_acquisition_and_cannot_wrap_on_release() {
        let mut input = registered();
        input.terminal_count = u64::MAX;
        let mut request = identity();
        request["previous_terminal"] = json!(u64::MAX);
        assert_eq!(
            send(&mut input, "remote_input_acquire", &request),
            (Err("terminal_count_overflow"), InputEffect::Quarantine)
        );
        assert_eq!(input.terminal_count, u64::MAX);
        assert_eq!(input.lease_generation, 0);
        assert_eq!(input.phase, Phase::Blocked);

        let mut input = active();
        input.marker(TERMINAL_KEY, true);
        // Fault injection exercises the checked release path independently of
        // acquire's earlier overflow check.
        input.terminal_count = u64::MAX;
        assert_eq!(
            input.marker(TERMINAL_KEY, false),
            (true, InputEffect::Quarantine)
        );
        assert_eq!(input.blocked_reason, Some("terminal_count_overflow"));
        assert_eq!(input.terminal_count, u64::MAX);
    }

    #[test]
    fn terminal_release_requires_the_preallocated_exact_boundary() {
        let mut input = active();
        input.marker(TERMINAL_KEY, true);
        input.lease.as_mut().unwrap().expected_terminal = 2;
        assert_eq!(
            input.marker(TERMINAL_KEY, false),
            (true, InputEffect::Quarantine)
        );
        assert_eq!(input.blocked_reason, Some("terminal_count_mismatch"));
        assert_eq!(input.terminal_count, 0);
    }

    #[test]
    fn owner_action_authorization_preserves_native_behavior_and_requires_active_lease() {
        assert_eq!(
            RemoteInput::default().authorize_owner(0, 0, &Value::Null),
            Ok(())
        );
        let mut input = registered();
        assert_eq!(
            input.authorize_owner(PEER, PID, &identity()),
            Err("remote_input_not_active")
        );
        assert_eq!(
            send(&mut input, "remote_input_acquire", &identity()),
            (Ok(()), InputEffect::Resume)
        );
        let before = input.snapshot();
        assert_eq!(input.authorize_owner(PEER, PID, &identity()), Ok(()));
        assert_eq!(input.snapshot(), before);
        assert_eq!(
            send(&mut input, "remote_input_begin_retire", &identity()),
            (Ok(()), InputEffect::Quarantine)
        );
        assert_eq!(
            input.authorize_owner(PEER, PID, &identity()),
            Err("remote_input_not_active")
        );
        terminal(&mut input);
        assert_eq!(
            input.authorize_owner(PEER, PID, &identity()),
            Err("remote_input_not_active")
        );
        input.block("source_died");
        assert_eq!(
            input.authorize_owner(PEER, PID, &identity()),
            Err("remote_input_not_active")
        );
    }

    #[test]
    fn owner_actions_validate_source_connection_pid_and_complete_lease_identity() {
        let input = active();
        let before = input.snapshot();
        for (field, value, reason) in [
            ("source_epoch", Value::Null, "source_epoch_mismatch"),
            ("owner_generation", json!(2), "remote_owner_mismatch"),
            ("browser_lease", json!("browser-b"), "remote_lease_mismatch"),
            ("browser_lease", Value::Null, "remote_lease_mismatch"),
            ("lease_generation", json!(2), "remote_lease_mismatch"),
            ("lease_generation", Value::Null, "remote_lease_mismatch"),
        ] {
            let mut request = identity();
            request[field] = value;
            assert_eq!(input.authorize_owner(PEER, PID, &request), Err(reason));
        }
        for (peer, pid) in [(PEER + 1, PID), (PEER, PID + 1)] {
            assert_eq!(
                input.authorize_owner(peer, pid, &identity()),
                Err("remote_owner_mismatch")
            );
        }
        let mut request = identity();
        request.as_object_mut().unwrap().remove("previous_terminal");
        assert_eq!(input.authorize_owner(PEER, PID, &request), Ok(()));
        assert_eq!(input.snapshot(), before);
    }

    #[test]
    fn late_owner_actions_cannot_cross_a_lease_or_connection_generation() {
        let mut input = active();
        terminal(&mut input);
        let mut next = identity();
        next["previous_terminal"] = json!(1);
        assert_eq!(
            send(&mut input, "remote_input_acquire", &next),
            (Ok(()), InputEffect::Resume)
        );
        assert_eq!(
            input.authorize_owner(PEER, PID, &identity()),
            Err("remote_lease_mismatch")
        );
        next["lease_generation"] = json!(2);
        assert_eq!(input.authorize_owner(PEER, PID, &next), Ok(()));
        input.owner_closed(PEER);
        terminal(&mut input);
        assert_eq!(
            input.command(PEER + 1, PID, "register_remote_owner", &identity()),
            (Ok(()), InputEffect::None)
        );
        let mut rebound = identity();
        rebound["owner_generation"] = json!(2);
        rebound["previous_terminal"] = json!(2);
        assert_eq!(
            input.command(PEER + 1, PID, "remote_input_acquire", &rebound),
            (Ok(()), InputEffect::Resume)
        );
        assert_eq!(
            input.authorize_owner(PEER, PID, &next),
            Err("remote_owner_mismatch")
        );
        rebound["lease_generation"] = json!(3);
        assert_eq!(input.authorize_owner(PEER + 1, PID, &rebound), Ok(()));
    }

    const SUPERVISOR: u64 = 20;
    const PARENT_PID: i32 = 456;

    fn supervised() -> RemoteInput {
        RemoteInput::configured(Some(SOURCE.to_owned()), true, Some(PARENT_PID)).unwrap()
    }

    fn supervised_registered() -> RemoteInput {
        let mut input = supervised();
        assert_eq!(
            input.command(
                SUPERVISOR,
                PARENT_PID,
                "register_remote_supervisor",
                &identity()
            ),
            (Ok(()), InputEffect::None)
        );
        assert_eq!(
            send(&mut input, "register_remote_owner", &identity()),
            (Ok(()), InputEffect::None)
        );
        input
    }

    fn failure(reason: &str) -> Value {
        json!({"source_epoch": SOURCE, "reason": reason})
    }

    #[test]
    fn quarantine_forgets_only_secondary_edges_before_reusing_the_seat() {
        let mut input = supervised_registered();
        input.control_delivery = true;
        assert_eq!(
            send(&mut input, "remote_input_acquire", &identity()),
            (Ok(()), InputEffect::Resume)
        );
        input.control_keycodes().insert(97, (38, true));
        input.control_keycodes().insert(98, (56, false));
        input.set_control_pointer_mask(1, true);
        input.forget_secondary_input();
        assert_eq!(input.set_control_pointer_mask(1, false), 0);
        assert!(!input.control_keycodes().contains_key(&97));
        assert_eq!(input.control_keycodes().get(&98), Some(&(56, false)));
        input.forget_secondary_input();
        assert_eq!(input.set_control_pointer_mask(0, false), 1);
    }

    #[test]
    fn control_events_retire_once_without_a_host_marker() {
        let mut input = supervised_registered();
        input.control_delivery = true;
        assert_eq!(
            send(&mut input, "remote_input_acquire", &identity()),
            (Ok(()), InputEffect::Resume)
        );
        assert_eq!(input.set_control_pointer_mask(1, false), 0);
        assert_eq!(input.marker(TERMINAL_KEY, true), (false, InputEffect::None));
        assert_eq!(
            send(&mut input, "remote_input_begin_retire", &identity()),
            (Ok(()), InputEffect::Quarantine)
        );
        assert_eq!(
            send(&mut input, "remote_input_begin_retire", &identity()),
            (Ok(()), InputEffect::None)
        );
        assert_eq!(input.phase, Phase::Fenced);
        assert_eq!(input.terminal_count, 1);
        assert!(input.input_source().is_none());
        assert_eq!(input.owner_closed(PEER), InputEffect::None);
    }

    #[test]
    fn control_owner_eof_retires_the_lease_before_rebinding() {
        let mut input = supervised_registered();
        input.control_delivery = true;
        assert_eq!(
            send(&mut input, "remote_input_acquire", &identity()),
            (Ok(()), InputEffect::Resume)
        );
        input.set_control_pointer_mask(4, false);
        assert_eq!(input.owner_closed(PEER), InputEffect::Quarantine);
        assert_eq!(input.phase, Phase::Fenced);
        assert_eq!(input.terminal_count, 1);
        assert!(input.owner.is_none());
        assert_eq!(
            input.command(PEER + 1, PID, "register_remote_owner", &identity()),
            (Ok(()), InputEffect::None)
        );
        let mut replacement = identity();
        replacement["owner_generation"] = json!(2);
        replacement["previous_terminal"] = json!(1);
        replacement["browser_lease"] = json!("replacement");
        assert_eq!(
            input.command(PEER + 1, PID, "remote_input_acquire", &replacement),
            (Ok(()), InputEffect::Resume)
        );
        assert_eq!(input.set_control_pointer_mask(0, false), 0);
        assert_eq!(input.lease_generation, 2);
        assert_eq!(input.terminal_count, 1);
    }

    #[test]
    fn supervision_requires_a_source_and_a_real_parent_without_changing_native_mode() {
        assert_eq!(
            RemoteInput::configured(None, true, Some(PARENT_PID)).unwrap_err(),
            "remote_supervisor_requires_source"
        );
        for parent in [None, Some(0), Some(-1)] {
            assert_eq!(
                RemoteInput::configured(Some(SOURCE.to_owned()), true, parent).unwrap_err(),
                "remote_supervisor_parent_unavailable"
            );
        }
        let native = RemoteInput::configured(None, false, Some(PARENT_PID)).unwrap();
        assert!(native.allows_input());
        assert!(native.snapshot()["supervisor_expected_pid"].is_null());
        let raw = RemoteInput::configured(Some(SOURCE.to_owned()), false, None).unwrap();
        assert!(!raw.supervisor_required);
        assert_eq!(raw.phase, Phase::Fenced);
    }

    #[test]
    fn owner_cannot_acquire_before_required_supervisor_is_bound() {
        let mut input = supervised();
        send(&mut input, "register_remote_owner", &identity())
            .0
            .unwrap();
        let before = input.snapshot();
        assert_eq!(
            send(&mut input, "remote_input_acquire", &identity()),
            (Err("remote_supervisor_not_registered"), InputEffect::None)
        );
        assert_eq!(input.snapshot(), before);
        input
            .command(
                SUPERVISOR,
                PARENT_PID,
                "register_remote_supervisor",
                &identity(),
            )
            .0
            .unwrap();
        assert_eq!(
            send(&mut input, "remote_input_acquire", &identity()),
            (Ok(()), InputEffect::Resume)
        );
        assert_eq!(input.snapshot()["supervisor_required"], true);
        assert_eq!(input.snapshot()["supervisor_expected_pid"], PARENT_PID);
        assert_eq!(input.snapshot()["supervisor_pid"], PARENT_PID);
        assert_eq!(input.snapshot()["supervisor_peer_id"], SUPERVISOR);
    }

    #[test]
    fn supervisor_authority_comes_from_parent_credentials_and_one_connection() {
        let mut input = supervised();
        let mut spoofed = identity();
        spoofed["supervisor_pid"] = json!(PARENT_PID);
        for pid in [0, PID, PARENT_PID + 1] {
            assert_eq!(
                input.command(SUPERVISOR, pid, "register_remote_supervisor", &spoofed),
                (Err("remote_supervisor_pid_mismatch"), InputEffect::None)
            );
        }
        assert!(input.supervisor_peer_id.is_none());
        input = supervised_registered();
        send(&mut input, "remote_input_acquire", &identity())
            .0
            .unwrap();
        let before = input.snapshot();
        assert_eq!(
            input.command(
                SUPERVISOR,
                PARENT_PID,
                "register_remote_supervisor",
                &identity()
            ),
            (Ok(()), InputEffect::None)
        );
        assert_eq!(
            input.command(
                SUPERVISOR + 1,
                PARENT_PID,
                "register_remote_supervisor",
                &identity()
            ),
            (Err("remote_supervisor_in_use"), InputEffect::None)
        );
        assert_eq!(input.owner_closed(SUPERVISOR + 1), InputEffect::None);
        assert_eq!(input.snapshot(), before);
    }

    #[test]
    fn untrusted_source_failure_and_invalid_reason_cannot_quarantine_input() {
        let mut input = supervised_registered();
        send(&mut input, "remote_input_acquire", &identity())
            .0
            .unwrap();
        let before = input.snapshot();
        for (peer, pid) in [(PEER, PID), (SUPERVISOR + 1, PARENT_PID), (SUPERVISOR, PID)] {
            assert_eq!(
                input.command(
                    peer,
                    pid,
                    "remote_input_source_failed",
                    &failure("exporter_exited")
                ),
                (Err("remote_supervisor_mismatch"), InputEffect::None)
            );
        }
        let mut wrong_source = failure("exporter_exited");
        wrong_source["source_epoch"] = json!("ffffffffffffffffffffffffffffffff");
        assert_eq!(
            input.command(
                SUPERVISOR,
                PARENT_PID,
                "remote_input_source_failed",
                &wrong_source
            ),
            (Err("source_epoch_mismatch"), InputEffect::None)
        );
        for reason in [Value::Null, json!(""), json!("reset"), json!(true)] {
            let mut request = failure("");
            request["reason"] = reason;
            assert_eq!(
                input.command(
                    SUPERVISOR,
                    PARENT_PID,
                    "remote_input_source_failed",
                    &request
                ),
                (Err("invalid_remote_source_failure"), InputEffect::None)
            );
        }
        assert_eq!(input.snapshot(), before);
        assert!(input.allows_input());
    }

    #[test]
    fn trusted_source_failure_is_permanent_and_retries_preserve_the_first_reason() {
        for reason in [
            "exporter_exited",
            "session_shutdown",
            "source_identity_mismatch",
            "source_configuration_changed",
        ] {
            let mut input = supervised_registered();
            send(&mut input, "remote_input_acquire", &identity())
                .0
                .unwrap();
            assert_eq!(
                input.command(
                    SUPERVISOR,
                    PARENT_PID,
                    "remote_input_source_failed",
                    &failure(reason)
                ),
                (Ok(()), InputEffect::Quarantine)
            );
            for retry in [reason, "session_shutdown"] {
                assert_eq!(
                    input.command(
                        SUPERVISOR,
                        PARENT_PID,
                        "remote_input_source_failed",
                        &failure(retry)
                    ),
                    (Ok(()), InputEffect::None)
                );
            }
            assert_eq!(
                input.command(
                    SUPERVISOR + 1,
                    PARENT_PID,
                    "remote_input_source_failed",
                    &failure(reason)
                ),
                (Err("remote_supervisor_mismatch"), InputEffect::None)
            );
            assert_eq!(input.blocked_reason, Some(reason));
            assert_eq!(input.owner_closed(SUPERVISOR), InputEffect::None);
            assert_eq!(input.blocked_reason, Some(reason));
            assert!(!input.allows_input());
        }
    }

    #[test]
    fn supervisor_eof_blocks_fenced_active_and_draining_without_losing_lease_identity() {
        for phase in [Phase::Fenced, Phase::Active, Phase::Draining] {
            let mut input = supervised_registered();
            if phase != Phase::Fenced {
                send(&mut input, "remote_input_acquire", &identity())
                    .0
                    .unwrap();
            }
            if phase == Phase::Draining {
                send(&mut input, "remote_input_begin_retire", &identity())
                    .0
                    .unwrap();
            }
            let expected = input.snapshot()["expected_terminal"].clone();
            assert_eq!(input.owner_closed(SUPERVISOR), InputEffect::Quarantine);
            assert_eq!(input.owner_closed(SUPERVISOR), InputEffect::None);
            assert_eq!(input.phase, Phase::Blocked);
            assert_eq!(input.blocked_reason, Some("remote_supervisor_closed"));
            assert!(input.snapshot()["supervisor_peer_id"].is_null());
            assert!(input.snapshot()["supervisor_pid"].is_null());
            assert_eq!(input.snapshot()["supervisor_expected_pid"], PARENT_PID);
            assert_eq!(input.snapshot()["expected_terminal"], expected);
            assert_eq!(input.marker(TERMINAL_KEY, true), (true, InputEffect::None));
            assert_eq!(input.marker(TERMINAL_KEY, false), (true, InputEffect::None));
            assert_eq!(
                input.command(
                    SUPERVISOR + 1,
                    PARENT_PID,
                    "register_remote_supervisor",
                    &identity()
                ),
                (Err("remote_input_blocked"), InputEffect::None)
            );
            assert_eq!(
                send(&mut input, "remote_input_acquire", &identity()),
                (Err("remote_input_blocked"), InputEffect::None)
            );
        }
    }

    #[test]
    fn a_shared_owner_and_supervisor_connection_revokes_both_on_eof() {
        let mut input = supervised();
        for command in [
            "register_remote_supervisor",
            "register_remote_owner",
            "remote_input_acquire",
        ] {
            input
                .command(SUPERVISOR, PARENT_PID, command, &identity())
                .0
                .unwrap();
        }
        assert_eq!(input.owner_closed(SUPERVISOR), InputEffect::Quarantine);
        assert!(input.owner.is_none());
        assert!(input.supervisor_peer_id.is_none());
        assert_eq!(input.phase, Phase::Blocked);
        assert_eq!(input.snapshot()["lease_owner_generation"], 1);
    }
}
