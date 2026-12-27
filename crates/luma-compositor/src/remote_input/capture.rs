//! Recovery is only reachable on the inherited launcher channel. It never
//! reopens a blocked source or resets the lease and terminal counters.
use super::{InputEffect, Phase, RemoteInput};
use rustix::event::{poll, PollFd, PollFlags};
use std::os::fd::{AsRawFd, OwnedFd};

#[derive(Debug)]
struct Gateway {
    pid: i32,
    lifetime: OwnedFd,
}

impl Gateway {
    fn new(pid: i32, lifetime: OwnedFd) -> Result<Self, &'static str> {
        // A readable pidfd has exited, even if its numeric PID was reused.
        // Check fdinfo once here, never on the input or render path.
        let info = std::fs::read_to_string(format!("/proc/self/fdinfo/{}", lifetime.as_raw_fd()))
            .map_err(|_| "invalid_gateway_pidfd")?;
        let actual = info
            .lines()
            .find_map(|line| line.strip_prefix("Pid:")?.trim().parse::<i32>().ok());
        let gateway = Self { pid, lifetime };
        if pid <= 0 || actual != Some(pid) || !gateway.live(pid) {
            return Err("invalid_gateway_pidfd");
        }
        Ok(gateway)
    }

    fn live(&self, pid: i32) -> bool {
        self.pid == pid
            && poll(
                &mut [PollFd::new(&self.lifetime, PollFlags::IN)],
                Some(&Default::default()),
            ) == Ok(0)
    }
}

#[derive(Debug, Default)]
pub(super) struct Capture {
    disconnected: bool,
    replacing: bool,
    rebound: bool,
    gateway: Option<Gateway>,
    // Until EOF the old control connection can have queued messages. This
    // guard also covers a new process reusing its numeric PID.
    waiting_for_owner_exit: bool,
    // Only an F delivered to the current owner on this channel can arm one
    // acquire. Lock and unlock transitions must not cross that boundary.
    full_frame: Option<(u64, bool)>,
    frame_generation: u64,
}

impl Capture {
    pub(super) fn allows(&self, pid: i32) -> bool {
        !self.disconnected
            && !self.replacing
            && !self.waiting_for_owner_exit
            && (!self.rebound || self.gateway.as_ref().is_some_and(|g| g.live(pid)))
    }

    pub(super) fn grant(&mut self) -> bool {
        !self.rebound || self.full_frame.take().is_some()
    }

    pub(super) fn invalidate(&mut self) {
        self.full_frame = None;
    }

    pub(super) fn owner_closed(&mut self) {
        self.waiting_for_owner_exit = false;
        self.invalidate();
    }

    pub(super) fn reset_gateway(&mut self) {
        self.gateway = None;
        self.invalidate();
    }

    pub(super) fn describe(&self, state: &mut serde_json::Value) {
        state["capture_replacing"] = self.replacing.into();
        state["capture_frame_required"] = self.rebound.into();
        state["capture_frame_generation"] = self.frame_generation.into();
        state["capture_gateway_pid"] = self.gateway.as_ref().map(|g| g.pid).into();
    }
}

impl RemoteInput {
    pub(crate) fn enable_capture_recovery(&mut self) -> Result<(), &'static str> {
        if !self.supervisor_required || !self.control_delivery || !self.enabled() {
            return Err("headless_recovery_requires_supervision");
        }
        self.capture = Some(Capture::default());
        Ok(())
    }

    pub(crate) fn authorize_capture_supervisor(
        &self,
        peer: u64,
        pid: i32,
        source: &str,
    ) -> Result<(), &'static str> {
        if self.capture.is_none()
            || self.supervisor_peer_id != Some(peer)
            || self.supervisor_expected_pid != Some(pid)
        {
            return Err("remote_supervisor_mismatch");
        }
        if self.source_epoch.as_deref() != Some(source) {
            return Err("source_epoch_mismatch");
        }
        if self.changing_layout
            || self.marker_down
            || !matches!(self.phase, Phase::Fenced | Phase::Active)
        {
            return Err("remote_input_not_fenced");
        }
        Ok(())
    }

    /// Channel loss fences input immediately, but is not evidence of process
    /// exit. Only the launcher can initiate a replacement after reaping it.
    pub(crate) fn capture_closed(&mut self) -> InputEffect {
        let Some(capture) = &mut self.capture else {
            return InputEffect::None;
        };
        capture.disconnected = true;
        capture.reset_gateway();
        if self.phase == Phase::Active {
            self.retire_active_lease()
        } else {
            InputEffect::None
        }
    }

    pub(crate) fn retire_capture(&mut self) -> Result<InputEffect, &'static str> {
        let capture = self.capture.as_mut().ok_or("capture_recovery_disabled")?;
        if capture.replacing || self.phase == Phase::Blocked || self.changing_layout {
            return Err("remote_input_not_fenced");
        }
        capture.replacing = true;
        Ok(self.capture_closed())
    }

    pub(crate) fn check_capture_bind(&self, next: &str) -> Result<(), &'static str> {
        if self.phase != Phase::Fenced
            || self.owner.is_some()
            || self.changing_layout
            || !self.capture.as_ref().is_some_and(|c| c.replacing)
        {
            return Err("remote_input_not_fenced");
        }
        if next.len() != 32
            || !next.bytes().all(|b| b.is_ascii_hexdigit())
            || self.source_epoch.as_deref() == Some(next)
        {
            return Err("invalid_remote_input_source");
        }
        Ok(())
    }

    pub(crate) fn finish_capture_bind(&mut self, next: String) {
        debug_assert!(self.check_capture_bind(&next).is_ok());
        self.source_epoch = Some(next);
        self.lease = None;
        self.capture = Some(Capture {
            rebound: true,
            ..Capture::default()
        });
    }

    pub(crate) fn permit_capture_gateway(
        &mut self,
        pid: i32,
        lifetime: OwnedFd,
    ) -> Result<InputEffect, &'static str> {
        let capture = self.capture.as_mut().ok_or("capture_recovery_disabled")?;
        if !capture.rebound
            || capture.disconnected
            || capture.replacing
            || self.phase == Phase::Blocked
            || self.changing_layout
        {
            return Err("remote_input_not_fenced");
        }
        let gateway = Gateway::new(pid, lifetime)?;
        if capture.allows(pid) {
            return Ok(InputEffect::None);
        }
        capture.gateway = Some(gateway);
        capture.waiting_for_owner_exit = self.owner.is_some();
        capture.invalidate();
        // The old control socket may still have queued bytes or an unread
        // EOF. Keep its identity until owner_closed, but revoke it now.
        if self.phase == Phase::Active {
            Ok(self.retire_active_lease())
        } else {
            Ok(InputEffect::None)
        }
    }

    pub(crate) fn capture_requested(&mut self) -> Option<u64> {
        let capture = self.capture.as_mut()?;
        capture.invalidate();
        let owner = self.owner.as_ref()?;
        (capture.rebound && self.phase == Phase::Fenced && capture.allows(owner.pid))
            .then_some(owner.generation)
    }

    pub(crate) fn capture_full_frame(&mut self, requested_by: u64, generation: u64, locked: bool) {
        if let (Some(capture), Some(owner)) = (&mut self.capture, &self.owner) {
            if capture.rebound
                && self.phase == Phase::Fenced
                && owner.generation == requested_by
                && capture.allows(owner.pid)
            {
                capture.frame_generation = capture.frame_generation.saturating_add(1);
                capture.full_frame = Some((generation, locked));
            }
        }
    }

    pub(crate) fn check_capture_lock(&mut self, generation: u64, locked: bool) {
        if let Some(capture) = &mut self.capture {
            if capture.full_frame != Some((generation, locked)) {
                capture.invalidate();
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rustix::process::{getpid, pidfd_open, PidfdFlags};
    use serde_json::{json, Value};

    const SOURCE: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    const NEXT: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    const SUPERVISOR: u64 = 1;
    const OWNER: u64 = 2;

    fn pid() -> i32 {
        getpid().as_raw_nonzero().get()
    }

    fn lifetime() -> OwnedFd {
        pidfd_open(getpid(), PidfdFlags::empty()).unwrap()
    }

    fn supervised() -> RemoteInput {
        let mut input = RemoteInput::configured(Some(SOURCE.into()), true, Some(pid())).unwrap();
        assert!(input.enable_capture_recovery().is_err());
        input.control_delivery = true;
        input.enable_capture_recovery().unwrap();
        input
            .command(
                SUPERVISOR,
                pid(),
                "register_remote_supervisor",
                &json!({"source_epoch": SOURCE}),
            )
            .0
            .unwrap();
        input
    }

    fn fields(input: &RemoteInput) -> Value {
        json!({"source_epoch":input.source_epoch,"owner_generation":input.owner_generation,
            "lease_generation":input.lease_generation,"previous_terminal":input.terminal_count,
            "browser_lease":"browser"})
    }

    fn send(input: &mut RemoteInput, op: &str) -> Result<InputEffect, &'static str> {
        let (status, effect) = input.command(OWNER, pid(), op, &fields(input));
        status.map(|_| effect)
    }

    fn rebound() -> RemoteInput {
        let mut input = supervised();
        input.retire_capture().unwrap();
        input.finish_capture_bind(NEXT.into());
        input.permit_capture_gateway(pid(), lifetime()).unwrap();
        send(&mut input, "register_remote_owner").unwrap();
        input
    }

    fn deliver(input: &mut RemoteInput, generation: u64, locked: bool) {
        let owner = input.capture_requested().unwrap();
        input.capture_full_frame(owner, generation, locked);
    }

    #[test]
    fn recovery_retires_once_and_never_grants_a_stale_lease() {
        let mut input = supervised();
        assert_eq!(input.snapshot()["capture_frame_required"], false);
        send(&mut input, "register_remote_owner").unwrap();
        assert_eq!(
            send(&mut input, "remote_input_acquire"),
            Ok(InputEffect::Resume)
        );
        let stale = fields(&input);
        assert_eq!(input.capture_closed(), InputEffect::Quarantine);
        assert_eq!(input.terminal_count, 1);
        assert_eq!(input.retire_capture(), Ok(InputEffect::None));
        assert_eq!(
            send(&mut input, "register_remote_owner"),
            Err("remote_input_not_fenced")
        );
        assert_eq!(
            send(&mut input, "remote_input_acquire"),
            Err("remote_input_not_fenced")
        );
        assert!(input.check_capture_bind(NEXT).is_err());
        assert_eq!(input.owner_closed(OWNER), InputEffect::None);
        assert!(input.check_capture_bind(SOURCE).is_err());
        assert!(input.check_capture_bind("bad").is_err());
        input.finish_capture_bind(NEXT.into());
        assert_eq!(input.snapshot()["capture_frame_required"], true);
        assert_eq!(input.snapshot()["capture_gateway_pid"], Value::Null);
        assert_eq!(
            send(&mut input, "register_remote_owner"),
            Err("remote_input_not_fenced")
        );
        assert_eq!(
            input.permit_capture_gateway(pid() + 1, lifetime()),
            Err("invalid_gateway_pidfd")
        );
        assert_eq!(
            input.permit_capture_gateway(pid(), std::fs::File::open("/dev/null").unwrap().into()),
            Err("invalid_gateway_pidfd")
        );
        input.permit_capture_gateway(pid(), lifetime()).unwrap();
        assert_eq!(
            input
                .command(OWNER, pid() + 1, "register_remote_owner", &fields(&input))
                .0,
            Err("remote_input_not_fenced")
        );
        send(&mut input, "register_remote_owner").unwrap();
        assert_eq!(
            send(&mut input, "remote_input_acquire"),
            Err("remote_frame_not_ready")
        );
        deliver(&mut input, 1, false);
        assert_eq!(
            send(&mut input, "remote_input_acquire"),
            Ok(InputEffect::Resume)
        );
        assert_eq!(
            input.authorize_owner(OWNER, pid(), &stale),
            Err("source_epoch_mismatch")
        );
        assert_eq!(input.owner_generation, 2);
        assert_eq!(input.lease_generation, 2);
        assert_eq!(input.snapshot()["expected_terminal"], 2);
        assert_eq!(input.retire_capture(), Ok(InputEffect::Quarantine));
        assert_eq!(input.terminal_count, 2);
        input.owner_closed(OWNER);
        input.finish_capture_bind("c".repeat(32));
        assert_eq!(input.snapshot()["capture_frame_generation"], 0);
        assert_eq!(
            send(&mut input, "register_remote_owner"),
            Err("remote_input_not_fenced")
        );
    }

    #[test]
    fn frames_are_single_use_and_cannot_cross_lock_or_owner_transitions() {
        let mut input = rebound();
        let stale = input.capture_requested().unwrap();
        input.owner_closed(OWNER);
        send(&mut input, "register_remote_owner").unwrap();
        input.capture_full_frame(stale, 1, false);
        assert_eq!(
            send(&mut input, "remote_input_acquire"),
            Err("remote_frame_not_ready")
        );
        deliver(&mut input, 1, false);
        input.check_capture_lock(2, false); // locked and unlocked in between
        assert_eq!(
            send(&mut input, "remote_input_acquire"),
            Err("remote_frame_not_ready")
        );
        deliver(&mut input, 2, true);
        input.check_capture_lock(2, false);
        assert_eq!(
            send(&mut input, "remote_input_acquire"),
            Err("remote_frame_not_ready")
        );
        deliver(&mut input, 3, true);
        input.check_capture_lock(3, true);
        assert_eq!(input.snapshot()["capture_frame_generation"], 3);
        assert_eq!(
            send(&mut input, "remote_input_acquire"),
            Ok(InputEffect::Resume)
        );
        assert!(input.capture_requested().is_none());
        assert_eq!(
            send(&mut input, "remote_input_begin_retire"),
            Ok(InputEffect::Quarantine)
        );
        assert_eq!(
            send(&mut input, "remote_input_acquire"),
            Err("remote_frame_not_ready")
        );
        deliver(&mut input, 3, true);
        assert_eq!(input.capture_closed(), InputEffect::None);
        assert_eq!(
            send(&mut input, "remote_input_acquire"),
            Err("remote_input_not_fenced")
        );
    }

    #[test]
    fn recovery_is_launcher_only_and_cannot_revive_a_failed_source() {
        let mut input = supervised();
        assert!(input
            .authorize_capture_supervisor(SUPERVISOR, pid(), SOURCE)
            .is_ok());
        assert!(input
            .authorize_capture_supervisor(OWNER, pid(), SOURCE)
            .is_err());
        assert!(input
            .authorize_capture_supervisor(SUPERVISOR, pid() + 1, SOURCE)
            .is_err());
        assert!(input
            .authorize_capture_supervisor(SUPERVISOR, pid(), NEXT)
            .is_err());
        input.changing_layout = true;
        assert!(input
            .authorize_capture_supervisor(SUPERVISOR, pid(), SOURCE)
            .is_err());
        assert!(input.retire_capture().is_err());
        input.changing_layout = false;
        input.retire_capture().unwrap();
        assert_eq!(input.owner_closed(SUPERVISOR), InputEffect::Quarantine);
        assert!(input.check_capture_bind(NEXT).is_err());
        assert!(input.retire_capture().is_err());
        input.capture_closed();
        assert_eq!(input.phase, Phase::Blocked);
        assert_eq!(input.blocked_reason, Some("remote_supervisor_closed"));
    }

    #[test]
    fn dead_gateway_cannot_register_and_live_replacement_waits_for_old_owner_eof() {
        let mut input = rebound();
        deliver(&mut input, 1, false);
        assert_eq!(
            send(&mut input, "remote_input_acquire"),
            Ok(InputEffect::Resume)
        );
        let mut child = {
            let _spawn = crate::TEST_PROCESS_SPAWN.write().unwrap();
            std::process::Command::new("cat")
                .stdin(std::process::Stdio::piped())
                .spawn()
                .unwrap()
        };
        let pid = i32::try_from(child.id()).unwrap();
        let lifetime = pidfd_open(
            rustix::process::Pid::from_raw(pid).unwrap(),
            PidfdFlags::empty(),
        )
        .unwrap();
        let stale = rustix::io::dup(&lifetime).unwrap();
        assert_eq!(
            input.permit_capture_gateway(pid, lifetime),
            Ok(InputEffect::Quarantine)
        );
        assert_eq!(
            send(&mut input, "remote_input_acquire"),
            Err("remote_input_not_fenced")
        );
        assert_eq!(
            input
                .command(3, pid, "register_remote_owner", &fields(&input))
                .0,
            Err("remote_input_not_fenced")
        );
        input.owner_closed(OWNER);
        assert_eq!(
            input
                .command(3, pid, "register_remote_owner", &fields(&input))
                .0,
            Ok(())
        );
        child.wait().unwrap();
        assert_eq!(
            input.permit_capture_gateway(pid, stale),
            Err("invalid_gateway_pidfd")
        );
        assert!(input.capture_requested().is_none());
        assert_eq!(
            input
                .command(3, pid, "register_remote_owner", &fields(&input))
                .0,
            Err("remote_input_not_fenced")
        );
    }
}
