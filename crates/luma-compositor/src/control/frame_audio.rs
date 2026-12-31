//! Only one complete audio query can make progress at a frame boundary.
//! Never run the general command pump from inside a draw or keep a grant.
use super::{protocol, Control, Peer};
use crate::remote_input::RemoteInput;
use rustix::event::{poll, PollFd, PollFlags};
use rustix::net::{recv, RecvFlags};
use serde_json::{json, Value};
use std::time::{Duration, Instant};

impl Peer {
    pub(super) fn audio_generation(
        &self,
        request: &Value,
        epoch: &str,
        input: &RemoteInput,
        unlocked: Option<u64>,
    ) -> Result<u64, &'static str> {
        if !self.authenticated || request["epoch"].as_str() != Some(epoch) {
            return Err("stale_epoch");
        }
        input.authorize_owner(self.id, self.pid, request)?;
        if !input.enabled() {
            return Err("audio_disabled");
        }
        unlocked.ok_or("audio_locked")
    }

    fn peek_audio(&self, buf: &mut [u8]) -> Option<(usize, Value)> {
        if self.closed
            || !self.authenticated
            || self.shell
            || self.input_method
            || self.subscribed_revision.is_some()
            || self.subscribed_lock.is_some()
            || self.snapshot_write.is_some()
            || !self.input.is_empty()
            || !self.output.is_empty()
        {
            return None;
        }
        let (n, _) = recv(
            &self.stream,
            &mut *buf,
            RecvFlags::PEEK | RecvFlags::DONTWAIT,
        )
        .ok()?;
        if n == 0 || n == buf.len() || buf[n - 1] != b'\n' || buf[..n - 1].contains(&b'\n') {
            return None;
        }
        let request = serde_json::from_slice::<Value>(&buf[..n]).ok()?;
        if request["command"] != "remote_audio"
            || !request["id"].is_u64()
            || request.as_object()?.len() != 7
        {
            return None;
        }
        Some((n, request))
    }
}

impl Control {
    // Only decides whether to look for work. Never use this hint to grant access.
    pub(crate) fn recent_audio(&self) -> bool {
        self.recent_audio
            .is_some_and(|(_, instant)| instant.elapsed() < Duration::from_secs(1))
    }

    // Pending peer data, hangup and supervisor commands always go through
    // normal dispatch. Check readiness only when a complete query is present.
    fn audio_only(&self, index: usize) -> bool {
        if self.peers.iter().any(|p| p.closed || !p.input.is_empty()) {
            return false;
        }
        let mut pending = Vec::with_capacity(self.peers.len() + 1);
        for (i, peer) in self.peers.iter().enumerate() {
            let mut interest = PollFlags::IN | PollFlags::RDHUP;
            // Defer an owner with a backed-up reply path to the ordinary pump.
            // Other idle peers being writable must not count as pending work.
            if i == index {
                interest |= PollFlags::OUT;
            }
            pending.push(PollFd::new(&peer.stream, interest));
        }
        pending.push(PollFd::new(&self.listener, PollFlags::IN));
        poll(&mut pending, Some(&Default::default())) == Ok(1)
            && pending[index].revents() == (PollFlags::IN | PollFlags::OUT)
    }

    pub(crate) fn try_audio(
        &mut self,
        input: &RemoteInput,
        generation: u64,
        channel_quiet: impl FnOnce() -> bool,
    ) {
        let Some((id, _)) = self.recent_audio else {
            return;
        };
        let Some(index) = self.peers.iter().position(|p| p.id == id) else {
            return;
        };
        let peer = &self.peers[index];
        let mut line = [0u8; 512];
        let Some((n, request)) = peer.peek_audio(&mut line) else {
            return;
        };
        if !self.audio_only(index) || !channel_quiet() {
            return;
        }
        let Ok(lock) = peer.audio_generation(&request, &self.epoch, input, Some(generation)) else {
            return;
        };
        // The control pump is the only other reader and runs on this thread.
        // Keep any short read in its buffer. No speculative acknowledgments.
        let peer = &mut self.peers[index];
        let mut buf = [0u8; 512];
        let Ok((used, _)) = recv(&peer.stream, &mut buf[..n], RecvFlags::DONTWAIT) else {
            return;
        };
        if used != n || buf[..n] != line[..n] {
            peer.input.extend_from_slice(&buf[..used]);
            return;
        }
        let mut reply = protocol::reply(&request, &self.epoch, self.revision);
        reply["status"] = json!("accepted");
        reply["lock_generation"] = json!(lock);
        peer.queue(&reply);
        let size = peer.output.len();
        peer.flush();
        if !peer.output.is_empty() {
            // POLLOUT is not a reservation. Never queue a frame-time grant
            // across a later lock or retirement. A partial line cannot replay.
            if !peer.closed && peer.output.len() == size {
                peer.input.extend_from_slice(&line[..n]);
            } else {
                peer.closed = true;
            }
            peer.output.clear();
            return;
        }
        self.recent_audio = Some((id, Instant::now()));
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    use crate::remote_input::InputEffect;
    use std::io::{BufRead, BufReader, Write};
    use std::os::{
        linux::net::SocketAddrExt,
        unix::net::{SocketAddr, UnixListener, UnixStream},
    };

    fn connection(id: u64, pid: i32) -> (Peer, UnixStream) {
        let (server, client) = UnixStream::pair().unwrap();
        server.set_nonblocking(true).unwrap();
        client
            .set_read_timeout(Some(Duration::from_secs(1)))
            .unwrap();
        let mut peer = Peer::new(id, pid, server);
        peer.authenticated = true;
        (peer, client)
    }

    fn fixture() -> (Control, RemoteInput, UnixStream, Value) {
        let source = "0123456789abcdef0123456789abcdef";
        let mut input = RemoteInput::test_control_source(source);
        let identity = json!({"source_epoch":source, "owner_generation":1, "previous_terminal":0,
                              "browser_lease":"first", "lease_generation":1});
        for command in ["register_remote_owner", "remote_input_acquire"] {
            assert!(input.command(1, 2, command, &identity).0.is_ok());
        }
        let (owner, client) = connection(1, 2);
        let name = format!(
            "luma-frame-audio-{}-{:?}",
            std::process::id(),
            std::thread::current().id()
        );
        let control = Control {
            listener: UnixListener::bind_addr(
                &SocketAddr::from_abstract_name(name.as_bytes()).unwrap(),
            )
            .unwrap(),
            token: String::new(),
            epoch: "first".into(),
            revision: 11,
            next_peer_id: 2,
            peers: vec![owner],
            recent_audio: Some((1, Instant::now())),
            diagnostics: false,
            model: Value::Null,
            applications_revision: None,
            window_fields: Vec::new(),
            snapshot: Default::default(),
        };
        let request = json!({"command":"remote_audio","epoch":"first","id":12,"source_epoch":source,
            "owner_generation":1, "lease_generation":1, "browser_lease":"first"});
        (control, input, client, request)
    }

    #[test]
    fn frame_probes_require_a_fresh_unlocked_lease_and_preserve_revision() {
        let (mut c, mut input, mut client, request) = fixture();
        let before = input.snapshot();
        assert_eq!(
            c.peers[0].audio_generation(&request, &c.epoch, &input, None),
            Err("audio_locked")
        );
        writeln!(client, "{request}").unwrap();
        c.try_audio(&input, 4, || false);
        assert_eq!(c.peers[0].read().as_slice(), std::slice::from_ref(&request));
        writeln!(client, "{request}").unwrap();
        c.try_audio(&input, 4, || true);
        let mut wire = String::new();
        BufReader::new(&client).read_line(&mut wire).unwrap();
        assert_eq!(
            serde_json::from_str::<Value>(&wire).unwrap(),
            json!({"event":"reply","id":12,
            "status":"accepted","revision":11,"epoch":"first","lock_generation":4})
        );
        assert_eq!(before, input.snapshot());
        assert!(c.peers[0].read().is_empty());
        input.owner_closed(1);
        writeln!(client, "{request}").unwrap();
        c.try_audio(&input, 5, || true);
        assert_eq!(c.peers[0].read(), [request]);
    }

    fn reacquire(input: &mut RemoteInput, peer: &Peer, mut query: Value, owner: u64) -> Value {
        assert_eq!(input.snapshot()["terminal_count"], 1);
        let acquire = json!({"source_epoch":query["source_epoch"], "previous_terminal":1,
                             "owner_generation":owner, "browser_lease":"second"});
        assert_eq!(
            input.command(peer.id, peer.pid, "remote_input_acquire", &acquire),
            (Ok(()), InputEffect::Resume)
        );
        query["id"] = json!(13);
        query["owner_generation"] = json!(owner);
        query["browser_lease"] = json!("second");
        query["lease_generation"] = json!(2);
        query
    }

    fn deferred(
        c: &mut Control,
        input: &RemoteInput,
        client: &UnixStream,
        query: &Value,
    ) -> Result<u64, &'static str> {
        c.try_audio(input, 5, || true);
        assert!(c.peers[0].output.is_empty());
        assert!(matches!(
            recv(client, &mut [0u8; 1], RecvFlags::DONTWAIT),
            Err(rustix::io::Errno::AGAIN)
        ));
        let pending = c.peers[0].read();
        assert_eq!(pending.as_slice(), std::slice::from_ref(query));
        c.peers[0].audio_generation(&pending[0], &c.epoch, input, Some(5))
    }

    fn accepted(c: &mut Control, input: &RemoteInput, mut client: &UnixStream, query: &Value) {
        writeln!(client, "{query}").unwrap();
        c.try_audio(input, 6, || true);
        let mut wire = String::new();
        BufReader::new(client).read_line(&mut wire).unwrap();
        let reply: Value = serde_json::from_str(&wire).unwrap();
        assert_eq!(reply["id"], query["id"]);
        assert_eq!(reply["status"], "accepted");
        assert_eq!(reply["lock_generation"], 6);
        assert!(c.peers[0].read().is_empty());
    }

    #[test]
    fn same_owner_cannot_reuse_retired_audio_credentials() {
        let (mut c, mut input, mut client, old) = fixture();
        assert_eq!(
            input.command(1, 2, "remote_input_begin_retire", &old),
            (Ok(()), InputEffect::Quarantine)
        );
        writeln!(client, "{old}").unwrap();
        assert_eq!(
            deferred(&mut c, &input, &client, &old),
            Err("remote_input_not_active")
        );
        let fresh = reacquire(&mut input, &c.peers[0], old.clone(), 1);
        for field in ["lease_generation", "browser_lease"] {
            let mut stale = fresh.clone();
            stale[field] = old[field].clone();
            writeln!(client, "{stale}").unwrap();
            assert_eq!(
                deferred(&mut c, &input, &client, &stale),
                Err("remote_lease_mismatch")
            );
        }
        accepted(&mut c, &input, &client, &fresh);
    }

    #[test]
    fn owner_half_close_defers_and_replacement_can_use_the_ordinary_path() {
        let (mut c, mut input, mut client, old) = fixture();
        writeln!(client, "{old}").unwrap();
        client.shutdown(std::net::Shutdown::Write).unwrap();
        // The pending line is still valid until ordinary dispatch observes owner EOF.
        assert_eq!(deferred(&mut c, &input, &client, &old), Ok(5));
        assert!(c.peers[0].read().is_empty() && c.peers[0].closed);
        assert_eq!(input.owner_closed(1), InputEffect::Quarantine);

        let (owner, mut next) = connection(2, 3);
        c.peers[0] = owner;
        assert_eq!(
            input.command(2, 3, "register_remote_owner", &old),
            (Ok(()), InputEffect::None)
        );
        let mut fresh = reacquire(&mut input, &c.peers[0], old, 2);
        // The old hint cannot consume the first query from the new connection.
        writeln!(next, "{fresh}").unwrap();
        assert_eq!(deferred(&mut c, &input, &next, &fresh), Ok(5));
        // Mirror the ordinary pump refreshing its hint after successful authorization.
        c.recent_audio = Some((c.peers[0].id, Instant::now()));
        fresh["id"] = json!(14);
        accepted(&mut c, &input, &next, &fresh);
    }

    #[test]
    fn buffered_partial_command_defers_only_until_the_other_peer_drains() {
        let (mut c, input, mut client, mut query) = fixture();
        let (mut observer, mut other) = connection(2, 3);
        other.write_all(b"{").unwrap();
        assert!(observer.read().is_empty());
        assert_eq!(observer.input.as_slice(), b"{");
        c.peers.push(observer);
        writeln!(client, "{query}").unwrap();
        assert_eq!(deferred(&mut c, &input, &client, &query), Ok(5));
        other.write_all(b"\"command\":\"snapshot\"}\n").unwrap();
        assert_eq!(c.peers[1].read(), [json!({"command":"snapshot"})]);
        query["id"] = json!(13);
        accepted(&mut c, &input, &client, &query);
    }

    #[test]
    fn never_skip_a_control_command_or_consume_a_partial_query() {
        let (mut c, input, mut client, request) = fixture();
        let earlier = json!({"command":"remote_input_begin_retire"});
        for batch in [
            vec![earlier.clone(), request.clone()],
            vec![request.clone(), earlier],
            vec![request.clone(), request.clone()],
        ] {
            for command in &batch {
                writeln!(client, "{command}").unwrap();
            }
            c.try_audio(&input, 1, || true);
            assert_eq!(c.peers[0].read(), batch);
        }
        write!(client, "{request}").unwrap();
        c.try_audio(&input, 1, || true);
        assert!(c.peers[0].read().is_empty());
        writeln!(client).unwrap();
        c.try_audio(&input, 1, || true);
        assert_eq!(c.peers[0].read(), [request]);
    }

    #[test]
    fn pending_disconnect_or_another_peer_always_defers_to_pump() {
        let (mut c, input, mut client, request) = fixture();
        let (other, mut pending) = UnixStream::pair().unwrap();
        c.peers.push(Peer::new(2, 3, other));
        writeln!(pending, "{{}}").unwrap();
        writeln!(client, "{request}").unwrap();
        c.try_audio(&input, 1, || true);
        assert_eq!(c.peers[0].read().as_slice(), std::slice::from_ref(&request));
        assert_eq!(c.peers[1].read(), [json!({})]);
        drop(pending);
        writeln!(client, "{request}").unwrap();
        c.try_audio(&input, 1, || true);
        assert_eq!(c.peers[0].read(), [request]);
    }

    fn fill_reply_path(mut socket: &UnixStream) {
        loop {
            match socket.write(b"{\"event\":\"reply\",\"id\":0}\n") {
                Ok(0) => panic!("owner socket closed"),
                Ok(_) => {}
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => break,
                Err(e) => panic!("cannot fill owner socket: {e}"),
            }
        }
    }

    #[test]
    fn backed_up_kernel_replies_leave_the_query_for_the_ordinary_pump() {
        let (mut c, input, mut client, request) = fixture();
        // Previous replies already handed to the kernel leave Peer::output empty.
        // The owner can still write a new query in the opposite direction.
        fill_reply_path(&c.peers[0].stream);
        writeln!(client, "{request}").unwrap();
        c.try_audio(&input, 4, || true);
        assert!(c.peers[0].output.is_empty());
        assert_eq!(c.peers[0].read(), [request]);
    }

    #[test]
    fn lost_writability_after_poll_restores_the_request_instead_of_a_grant() {
        let (mut c, input, mut client, request) = fixture();
        let socket = c.peers[0].stream.try_clone().unwrap();
        writeln!(client, "{request}").unwrap();
        c.try_audio(&input, 4, || {
            // Model a write that would block despite the previous readiness.
            // The production compositor has no other writer on this connection.
            fill_reply_path(&socket);
            true
        });
        assert!(!c.peers[0].closed && c.peers[0].output.is_empty());
        assert!(!c.peers[0].input.is_empty());
        assert_eq!(c.peers[0].read(), [request]);
        assert!(c.peers[0].read().is_empty());
    }

    #[test]
    fn an_idle_writable_observer_is_not_competing_input() {
        let (mut c, input, mut client, request) = fixture();
        let (observer, _idle) = UnixStream::pair().unwrap();
        c.peers.push(Peer::new(2, 3, observer));
        writeln!(client, "{request}").unwrap();
        c.try_audio(&input, 4, || true);
        let mut wire = String::new();
        BufReader::new(&client).read_line(&mut wire).unwrap();
        let reply = serde_json::from_str::<Value>(&wire).unwrap();
        assert_eq!(reply["status"], "accepted");
        assert_eq!(reply["id"], request["id"]);
        assert_eq!(reply["lock_generation"], 4);
        assert!(c.peers[0].read().is_empty());
    }

    #[test]
    fn no_fast_reply_for_stale_fields_or_an_occupied_stream() {
        let (mut c, input, mut client, request) = fixture();
        for (field, bad) in [
            ("command", json!("remote_files")),
            ("id", Value::Null),
            ("epoch", json!("old")),
            ("source_epoch", json!("old")),
            ("owner_generation", json!(2)),
            ("browser_lease", json!("old")),
            ("lease_generation", json!(2)),
        ] {
            let mut altered = request.clone();
            altered[field] = bad;
            writeln!(client, "{altered}").unwrap();
            c.try_audio(&input, 1, || true);
            assert_eq!(c.peers[0].read(), [altered]);
        }
        for reset in 0..7 {
            let peer = &mut c.peers[0];
            peer.authenticated = reset != 0;
            peer.shell = reset == 1;
            peer.input_method = reset == 2;
            peer.subscribed_revision = (reset == 3).then_some(1);
            peer.subscribed_lock = (reset == 4).then_some(false);
            peer.output = if reset == 5 { vec![1] } else { Vec::new() };
            peer.pid = if reset == 6 { 3 } else { 2 };
            writeln!(client, "{request}").unwrap();
            c.try_audio(&input, 1, || true);
            assert_eq!(c.peers[0].read().as_slice(), std::slice::from_ref(&request));
        }
    }
}
