//! Remote input leases for one immutable exporter source.
//!
//! This module only decides whether input may flow. The caller must apply a
//! returned `Quarantine` before accepting more input, and must restore the seat
//! only for `Resume`. A terminal marker proves a boundary; it never grants the
//! next lease by itself. There is deliberately no timeout or reset operation.

use serde_json::{json, Value};

const SOURCE_ENV: &str = "LUMA_REMOTE_INPUT_SOURCE";
const TERMINAL_KEY: u32 = 201;
const MAX_BROWSER_LEASE: usize = 64;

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
}

/// Bounded state for one source, at most one owner, and its last lease.
///
/// The completed lease is retained for idempotent replies, including when its
/// marker arrived before the owner's retire command. Owner EOF does not erase
/// this identity or its preallocated terminal boundary.
#[derive(Debug, Default)]
pub struct RemoteInput {
    source_epoch: Option<String>,
    phase: Phase,
    owner: Option<Owner>,
    owner_generation: u64,
    lease: Option<Lease>,
    lease_generation: u64,
    terminal_count: u64,
    marker_down: bool,
    blocked_reason: Option<&'static str>,
}

impl RemoteInput {
    pub fn from_env() -> Result<Self, &'static str> {
        match std::env::var(SOURCE_ENV) {
            Ok(source) => Self::from_source(source),
            Err(std::env::VarError::NotPresent) => Ok(Self::default()),
            Err(std::env::VarError::NotUnicode(_)) => Err("invalid_remote_input_source"),
        }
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

    pub fn allows_input(&self) -> bool {
        matches!(self.phase, Phase::Disabled | Phase::Active)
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
        if !self.matches_owner(peer_id, pid, request) {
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
        json!({
            "enabled": self.enabled(),
            "phase": self.phase.name(),
            "allows_input": self.allows_input(),
            "source_epoch": self.source_epoch,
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
        })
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
            "register_remote_owner" | "remote_input_acquire" | "remote_input_begin_retire"
        ) {
            return (Err("unknown_remote_input_command"), InputEffect::None);
        }
        if !self.enabled() {
            return (Err("remote_input_disabled"), InputEffect::None);
        }
        if self.phase == Phase::Blocked {
            return (Err("remote_input_blocked"), InputEffect::None);
        }
        if request.get("source_epoch").and_then(Value::as_str) != self.source_epoch.as_deref() {
            return (Err("source_epoch_mismatch"), InputEffect::None);
        }
        match command {
            "register_remote_owner" => self.register_owner(peer_id, pid),
            "remote_input_acquire" => self.acquire(peer_id, pid, request),
            "remote_input_begin_retire" => self.begin_retire(peer_id, pid, request),
            _ => unreachable!("remote input command was checked above"),
        }
    }

    fn register_owner(
        &mut self,
        peer_id: u64,
        pid: i32,
    ) -> (Result<(), &'static str>, InputEffect) {
        if pid <= 0 {
            return (Err("invalid_owner_pid"), InputEffect::None);
        }
        if let Some(owner) = &self.owner {
            return if owner.peer_id == peer_id && owner.pid == pid {
                (Ok(()), InputEffect::None)
            } else {
                (Err("remote_owner_in_use"), InputEffect::None)
            };
        }
        if self.phase != Phase::Fenced {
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
        let Some(browser_lease) = Self::browser_lease(request) else {
            return (Err("invalid_browser_lease"), InputEffect::None);
        };
        let Some(previous_terminal) = request.get("previous_terminal").and_then(Value::as_u64)
        else {
            return (Err("terminal_count_mismatch"), InputEffect::None);
        };
        // A retry must not turn a completed or draining lease active again.
        if self.lease.as_ref().is_some_and(|lease| {
            lease.owner_generation == self.owner_generation
                && lease.browser_lease == browser_lease
                && lease.previous_terminal == previous_terminal
        }) {
            return (Ok(()), InputEffect::None);
        }
        if self.phase != Phase::Fenced {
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
        self.lease_generation = generation;
        self.lease = Some(Lease {
            owner_generation: self.owner_generation,
            generation,
            browser_lease: browser_lease.to_owned(),
            previous_terminal,
            expected_terminal,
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
            Phase::Active => {
                self.phase = Phase::Draining;
                (Ok(()), InputEffect::Quarantine)
            }
            Phase::Draining | Phase::Fenced => (Ok(()), InputEffect::None),
            _ => unreachable!("disabled and blocked were rejected before checking the lease"),
        }
    }

    /// Consume the reserved physical marker only in a remote session. Its press
    /// fences input immediately, even if the retire command has not arrived.
    /// Its release confirms exactly the boundary allocated by `acquire`.
    pub fn marker(&mut self, code: u32, pressed: bool) -> (bool, InputEffect) {
        if code != TERMINAL_KEY || !self.enabled() {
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

    /// Closing the controlling peer revokes its authority, but cannot certify
    /// that exporter input has stopped. Keep the last lease until its marker.
    pub fn owner_closed(&mut self, peer_id: u64) -> InputEffect {
        if !self
            .owner
            .as_ref()
            .is_some_and(|owner| owner.peer_id == peer_id)
        {
            return InputEffect::None;
        }
        self.owner = None;
        if self.phase == Phase::Active {
            self.phase = Phase::Draining;
            InputEffect::Quarantine
        } else {
            InputEffect::None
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
}
