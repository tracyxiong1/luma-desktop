//! One live control connection owns the Shell registration.
//!
//! A PID identifies the existing Shell surfaces, but cannot identify a control
//! connection: one process can open multiple sockets. Keep a separate monotonic
//! registration generation for consumers that must not outlive reconnection.

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ShellRegistration {
    pub peer_id: u64,
    pub pid: i32,
    pub generation: u64,
}

#[derive(Debug, Default)]
pub struct ShellIdentity {
    current: Option<ShellRegistration>,
    last_generation: u64,
}

impl ShellIdentity {
    /// A replacement Shell must not put an existing desktop back into startup.
    pub fn awaiting_first_registration(&self) -> bool {
        self.last_generation == 0
    }

    pub fn current(&self) -> Option<ShellRegistration> {
        self.current
    }

    /// Repeating registration on the owning connection does not change its
    /// generation. Even a second socket from the same process must wait for EOF.
    pub fn register(&mut self, peer_id: u64, pid: i32) -> Result<ShellRegistration, &'static str> {
        if let Some(current) = self.current {
            return if current.peer_id == peer_id && current.pid == pid {
                Ok(current)
            } else {
                Err("shell_in_use")
            };
        }
        let generation = self
            .last_generation
            .checked_add(1)
            .ok_or("shell_generation_exhausted")?;
        let registration = ShellRegistration {
            peer_id,
            pid,
            generation,
        };
        self.last_generation = generation;
        self.current = Some(registration);
        Ok(registration)
    }

    /// Return the revoked identity only for the connection that still owns it.
    /// An unrelated or already processed EOF cannot revoke a later generation.
    pub fn closed(&mut self, peer_id: u64) -> Option<ShellRegistration> {
        if self
            .current
            .is_some_and(|current| current.peer_id == peer_id)
        {
            self.current.take()
        } else {
            None
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn owning_connection_is_idempotent() {
        let mut identity = ShellIdentity::default();
        assert!(identity.awaiting_first_registration());
        assert_eq!(identity.current(), None);
        let owner = identity.register(10, 100).unwrap();
        assert!(!identity.awaiting_first_registration());
        assert_eq!(owner.generation, 1);
        for _ in 0..32 {
            assert_eq!(identity.register(10, 100), Ok(owner));
        }
        assert_eq!(identity.current(), Some(owner));
        assert_eq!(identity.closed(10), Some(owner));
        assert!(!identity.awaiting_first_registration());
    }

    #[test]
    fn a_second_socket_from_the_same_process_cannot_replace_the_owner() {
        let mut identity = ShellIdentity::default();
        let owner = identity.register(10, 100).unwrap();
        assert_eq!(identity.register(11, 100), Err("shell_in_use"));
        assert_eq!(identity.closed(11), None);
        assert_eq!(identity.current(), Some(owner));
        assert_eq!(identity.register(10, 100), Ok(owner));
    }

    #[test]
    fn the_entire_connection_identity_must_match() {
        let mut identity = ShellIdentity::default();
        let owner = identity.register(10, 100).unwrap();
        assert_eq!(identity.register(10, 101), Err("shell_in_use"));
        assert_eq!(identity.register(11, 101), Err("shell_in_use"));
        assert_eq!(identity.current(), Some(owner));
    }

    #[test]
    fn old_eof_cannot_revoke_a_new_registration_from_the_same_pid() {
        let mut identity = ShellIdentity::default();
        let old = identity.register(10, 100).unwrap();
        assert_eq!(identity.closed(10), Some(old));
        assert_eq!(identity.current(), None);
        let new = identity.register(11, 100).unwrap();
        assert_eq!(new.generation, old.generation + 1);
        assert_eq!(identity.closed(10), None);
        assert_eq!(identity.register(10, 100), Err("shell_in_use"));
        assert_eq!(identity.current(), Some(new));
    }

    #[test]
    fn unregistered_or_repeated_eof_does_not_advance_the_generation() {
        let mut identity = ShellIdentity::default();
        assert_eq!(identity.closed(9), None);
        let old = identity.register(10, 100).unwrap();
        assert_eq!(identity.closed(10), Some(old));
        assert_eq!(identity.closed(10), None);
        let new = identity.register(11, 101).unwrap();
        assert_eq!(new.generation, 2);
    }

    #[test]
    fn generation_exhaustion_never_reuses_an_old_identity() {
        let mut identity = ShellIdentity {
            current: None,
            last_generation: u64::MAX - 1,
        };
        let last = identity.register(10, 100).unwrap();
        assert_eq!(last.generation, u64::MAX);
        assert_eq!(identity.register(10, 100), Ok(last));
        assert_eq!(identity.closed(10), Some(last));
        assert_eq!(
            identity.register(11, 100),
            Err("shell_generation_exhausted")
        );
        assert_eq!(identity.current(), None);
        assert_eq!(identity.closed(10), None);
        assert_eq!(
            identity.register(12, 101),
            Err("shell_generation_exhausted")
        );
    }
}
