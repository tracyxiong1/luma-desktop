//! One deadline on the compositor thread, independent of the gateway's lifetime.
use std::time::{Duration, Instant};

use crate::remote_input::InputEffect;

const RECONNECT: Duration = Duration::from_secs(5);
// Cover the gateway's approved reservation (remote/collaboration.py).
const HANDOFF: Duration = Duration::from_secs(20);

pub(crate) enum LeaveLock {
    Disabled,
    Idle,
    Controlled,
    Pending { left: Instant, grace: Duration },
    Sealing,
}

impl LeaveLock {
    pub(super) fn new() -> Self {
        if std::env::var("LUMA_REMOTE_LOCK_ON_LEAVE").as_deref() == Ok("1") {
            Self::Idle
        } else {
            Self::Disabled
        }
    }

    pub(crate) fn transition(&mut self, effect: InputEffect, locked: bool, now: Instant) {
        match effect {
            InputEffect::Resume if !matches!(self, Self::Disabled) => *self = Self::Controlled,
            // Source failures can also quarantine a seat before its first grant
            // or after retirement. Neither should start or reset a deadline.
            InputEffect::Quarantine if matches!(self, Self::Controlled) => {
                *self = if locked {
                    Self::Idle
                } else {
                    Self::Pending {
                        left: now,
                        grace: RECONNECT,
                    }
                };
            }
            _ => {}
        }
    }

    pub(crate) fn handoff(&mut self) {
        // A physical terminal marker may have preceded the owner's retire RPC.
        // Repeated acknowledgements never move the original departure time.
        if let Self::Pending { grace, .. } = self {
            *grace = HANDOFF;
        }
    }

    pub(crate) fn pending(&self) -> bool {
        matches!(self, Self::Pending { .. } | Self::Sealing)
    }

    pub(super) fn sealed(&mut self) {
        if self.pending() {
            *self = Self::Sealing;
        }
    }

    pub(super) fn protected_frame(&mut self) {
        if matches!(self, Self::Sealing) {
            *self = Self::Idle;
        }
    }

    pub(super) fn due(&self, now: Instant) -> bool {
        matches!(self, Self::Pending { left, grace } if now.duration_since(*left) >= *grace)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use InputEffect::{Quarantine, Resume};

    #[test]
    fn only_loss_of_a_granted_lease_starts_a_deadline() {
        let now = Instant::now();
        let mut disabled = LeaveLock::Disabled;
        disabled.transition(Resume, false, now);
        disabled.transition(Quarantine, false, now);
        assert!(!disabled.pending());

        let mut lock = LeaveLock::Idle;
        lock.transition(Quarantine, false, now);
        assert!(!lock.pending());
        lock.transition(Resume, false, now);
        lock.transition(Quarantine, false, now);
        lock.transition(Quarantine, false, now + Duration::from_secs(1));
        assert!(!lock.due(now + RECONNECT - Duration::from_millis(1)));
        assert!(lock.due(now + RECONNECT));
        lock.sealed();
        assert!(lock.pending());
        assert!(!lock.due(now + RECONNECT));
        lock.protected_frame();
        assert!(!lock.pending());
    }

    #[test]
    fn handoff_is_bounded_and_a_fresh_grant_cancels_it() {
        let now = Instant::now();
        let mut lock = LeaveLock::Idle;
        lock.transition(Resume, false, now);
        lock.transition(Quarantine, false, now);
        lock.handoff();
        assert!(!lock.due(now + RECONNECT));
        lock.handoff();
        assert!(lock.due(now + HANDOFF));
        lock.transition(Resume, false, now + RECONNECT);
        assert!(!lock.due(now + HANDOFF));
        lock.transition(Quarantine, false, now + HANDOFF);
        assert!(lock.due(now + HANDOFF + RECONNECT));
    }

    #[test]
    fn manual_lock_clears_pending_but_preserves_a_live_controller() {
        let now = Instant::now();
        let mut lock = LeaveLock::Idle;
        lock.transition(Resume, false, now);
        lock.sealed();
        lock.transition(Quarantine, true, now);
        assert!(!lock.pending());
        lock.transition(Resume, true, now);
        lock.transition(Quarantine, false, now);
        assert!(lock.pending());
        lock.sealed();
        assert!(!lock.due(now + RECONNECT));
    }
}
