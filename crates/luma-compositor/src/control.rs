//! Bounded M0 control transport. Images remain on Wayland; Shell receives state only.
use std::{
    cell::OnceCell,
    io::{self, IoSlice, Read, Write},
    os::unix::{
        fs::PermissionsExt,
        net::{UnixListener, UnixStream},
    },
    rc::Rc,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use serde::Serialize;
use serde_json::{json, Value};
use smithay::reexports::calloop::{
    generic::Generic, Interest, Mode, PostAction, RegistrationToken,
};
use smithay::{
    backend::renderer::{buffer_dimensions, utils::with_renderer_surface_state},
    desktop::Window,
    reexports::wayland_server::Resource,
    wayland::{compositor::with_states, seat::WaylandFocus, shell::xdg::XdgToplevelSurfaceData},
};

use crate::{
    dock_visibility::DockOutputLayout, focus::KeyboardFocus, grabs::move_grab::MoveSurfaceGrab,
    shell_gestures::GestureKind, Luma,
};
use smithay::wayland::input_method::InputMethodSeat;

/// These mutation RPCs carried no original input authority. Standard client
/// protocols and the registered Shell action API are separate paths.
pub(crate) const RETIRED_MUTATIONS: &[&str] = &[
    "activate",
    "activate_application",
    "minimize",
    "maximize",
    "unmaximize",
    "fullscreen",
    "unfullscreen",
    "switcher_start",
    "switcher_cycle",
    "switcher_select",
    "switcher_confirm",
    "switcher_cancel",
    "cancel_switcher_input",
];

const MAX_MESSAGE: usize = 8192;
const MAX_QUEUE: usize = 65536;
const MAX_SNAPSHOT: usize = 4 * 1024 * 1024;
// Reserve room in the frame for the snapshot envelope. Replies are separate
// frames, so their maximum size need not reduce the window preview budget.
const SWITCHER_MODEL_BUDGET: usize = MAX_QUEUE - 1024;
const MAX_PEERS: usize = 16;

fn json_bytes(value: &Value) -> usize {
    serde_json::to_vec(value)
        .expect("JSON value is serializable")
        .len()
}

fn update_field(model: &mut Value, key: &str, value: Value) -> bool {
    if let Some(previous) = model.get_mut(key) {
        if *previous == value {
            return false;
        }
        *previous = value;
    } else {
        model[key] = value;
    }
    true
}

fn update_optional_field(model: &mut Value, key: &str, value: Option<Value>) -> bool {
    match value {
        Some(value) => update_field(model, key, value),
        None => model.as_object_mut().unwrap().remove(key).is_some(),
    }
}

macro_rules! update_window_fields {
    ($window:ident, $changed:ident, {$($key:literal: $value:expr),* $(,)?}) => {
        $($changed |= update_field(&mut $window, $key, json!($value));)*
    };
}

struct SnapshotWire {
    header: Vec<u8>,
    body: Vec<u8>,
}

impl SnapshotWire {
    fn encode(epoch: &str, revision: u64, state: &Value) -> Option<Rc<Self>> {
        #[derive(Serialize)]
        struct Snapshot<'a> {
            epoch: &'a str,
            event: &'static str,
            revision: u64,
            state: &'a Value,
            version: u32,
        }

        #[derive(Default)]
        struct Body(Vec<u8>);

        impl Write for Body {
            fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
                if bytes.len() >= MAX_SNAPSHOT - self.0.len() {
                    return Err(io::Error::other("snapshot exceeds its size limit"));
                }
                self.0.extend_from_slice(bytes);
                Ok(bytes.len())
            }

            fn flush(&mut self) -> io::Result<()> {
                Ok(())
            }
        }

        let mut body = Body::default();
        serde_json::to_writer(
            &mut body,
            &Snapshot {
                epoch,
                event: "snapshot",
                revision,
                state,
                version: 1,
            },
        )
        .ok()?;
        let mut body = body.0;
        body.push(b'\n');
        let header = if body.len() > MAX_QUEUE {
            let mut bytes = serde_json::to_vec(&json!({"event":"snapshot_stream", "version":1,
                "epoch":epoch, "revision":revision, "bytes":body.len()}))
            .expect("serializable header");
            bytes.push(b'\n');
            bytes
        } else {
            Vec::new()
        };
        Some(Rc::new(Self { header, body }))
    }
}

struct SnapshotWrite {
    wire: Rc<SnapshotWire>,
    sent: usize,
    // Count of ordinary queued bytes that precede the streamed snapshot.
    prefix: usize,
}

impl SnapshotWrite {
    fn write(&self, stream: &mut UnixStream) -> io::Result<usize> {
        let header = &self.wire.header[self.sent.min(self.wire.header.len())..];
        let start = self.sent.saturating_sub(self.wire.header.len());
        let end = (start + MAX_QUEUE - header.len()).min(self.wire.body.len());
        stream.write_vectored(&[
            IoSlice::new(header),
            IoSlice::new(&self.wire.body[start..end]),
        ])
    }
}

struct Peer {
    id: u64,
    stream: UnixStream,
    input_wake: Option<RegistrationToken>,
    pid: i32,
    input: Vec<u8>,
    output: Vec<u8>,
    snapshot_write: Option<SnapshotWrite>,
    snapshot_streams: bool,
    authenticated: bool,
    subscribed_revision: Option<u64>,
    subscribed_lock: Option<bool>,
    shell: bool,
    input_method: bool,
    closed: bool,
    connected: Instant,
}

impl Peer {
    fn wants_snapshot(&self, revision: u64) -> bool {
        !self.closed
            && self.output.is_empty()
            && self.snapshot_write.is_none()
            && self
                .subscribed_revision
                .is_some_and(|queued| queued != revision)
    }

    fn queue(&mut self, message: &Value) {
        let mut bytes = serde_json::to_vec(message).expect("JSON value is serializable");
        bytes.push(b'\n');
        self.queue_frame(&bytes);
    }

    fn queue_frame(&mut self, bytes: &[u8]) {
        let Some(room_before_frame) = MAX_QUEUE.checked_sub(bytes.len()) else {
            self.closed = true;
            return;
        };
        if self.output.len() > room_before_frame && !self.closed {
            // Flush earlier frames in order before enforcing the byte limit.
            self.flush();
        }
        if self.closed || self.output.len() > room_before_frame {
            self.closed = true;
            return;
        }
        self.output.extend_from_slice(bytes);
    }

    fn queue_snapshot(&mut self, wire: Option<&Rc<SnapshotWire>>) -> Result<(), &'static str> {
        let wire = wire.ok_or("snapshot_too_large")?;
        if wire.header.is_empty() {
            self.queue_frame(&wire.body);
        } else {
            if !self.snapshot_streams {
                return Err("snapshot_too_large");
            }
            if self.snapshot_write.is_some() {
                return Err("snapshot_pending");
            }
            self.snapshot_write = Some(SnapshotWrite {
                wire: Rc::clone(wire),
                sent: 0,
                prefix: self.output.len(),
            });
        }
        Ok(())
    }

    fn read(&mut self) -> Vec<Value> {
        let mut bytes = [0; MAX_MESSAGE];
        match self.stream.read(&mut bytes) {
            Ok(0) => self.closed = true,
            Ok(size) => self.input.extend_from_slice(&bytes[..size]),
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {}
            Err(_) => self.closed = true,
        }
        let mut messages = Vec::new();
        while let Some(end) = self.input.iter().position(|b| *b == b'\n') {
            if end > MAX_MESSAGE || messages.len() >= 16 {
                self.closed = true;
                break;
            }
            match serde_json::from_slice(&self.input[..end]) {
                Ok(message) => messages.push(message),
                Err(_) => self.closed = true,
            }
            self.input.drain(..=end);
        }
        if self.input.len() > MAX_MESSAGE {
            self.closed = true;
        }
        messages
    }

    fn flush(&mut self) {
        let prefix = self
            .snapshot_write
            .as_ref()
            .map_or(self.output.len(), |stream| stream.prefix);
        let written = if prefix > 0 {
            self.stream.write(&self.output[..prefix])
        } else if let Some(snapshot) = &self.snapshot_write {
            snapshot.write(&mut self.stream)
        } else {
            return;
        };
        match written {
            Ok(0) => self.closed = true,
            Ok(size) => {
                if prefix > 0 {
                    self.output.drain(..size);
                    if let Some(snapshot) = &mut self.snapshot_write {
                        snapshot.prefix -= size;
                    }
                } else if let Some(snapshot) = &mut self.snapshot_write {
                    snapshot.sent += size;
                    if snapshot.sent == snapshot.wire.header.len() + snapshot.wire.body.len() {
                        self.snapshot_write = None;
                    }
                }
            }
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {}
            Err(_) => self.closed = true,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reused_window_fields_report_changes_and_clear_optional_metadata() {
        let mut window = json!({"id": 5, "gtk_menu": {"path": "/menu"}, "buffer": null});
        assert!(!update_field(&mut window, "buffer", Value::Null));
        assert!(!update_optional_field(&mut window, "explicit_srgb", None));
        assert!(update_field(&mut window, "id", json!(6)));
        assert!(update_optional_field(&mut window, "gtk_menu", None));
        assert!(update_optional_field(
            &mut window,
            "explicit_srgb",
            Some(json!(true))
        ));
        assert_eq!(
            window,
            json!({"id": 6, "explicit_srgb": true, "buffer": null})
        );
    }

    fn local_peer() -> (Peer, UnixStream) {
        let (stream, reader) = UnixStream::pair().unwrap();
        stream.set_nonblocking(true).unwrap();
        reader
            .set_read_timeout(Some(Duration::from_secs(2)))
            .unwrap();
        (
            Peer {
                id: 1,
                stream,
                input_wake: None,
                pid: 1,
                input: Vec::new(),
                output: Vec::new(),
                snapshot_write: None,
                snapshot_streams: true,
                authenticated: true,
                subscribed_revision: Some(1),
                subscribed_lock: None,
                shell: false,
                input_method: false,
                closed: false,
                connected: Instant::now(),
            },
            reader,
        )
    }

    #[test]
    fn flushes_existing_frames_in_wire_order_before_the_queue_overflows() {
        let (mut peer, mut reader) = local_peer();
        let frames = [json!("x".repeat(40000)), json!("y".repeat(40000))];
        for frame in &frames {
            peer.queue(frame);
        }
        assert!(!peer.closed);
        peer.flush();
        let expected = frames
            .iter()
            .map(|frame| format!("{frame}\n"))
            .collect::<String>();
        let mut received = vec![0; expected.len()];
        reader.read_exact(&mut received).unwrap();
        assert_eq!(received, expected.as_bytes());
    }

    #[test]
    fn enforces_the_frame_limit_including_the_delimiter() {
        let (mut peer, _reader) = local_peer();
        peer.queue(&json!("x".repeat(MAX_QUEUE - 3)));
        assert!(!peer.closed);
        assert_eq!(peer.output.len(), MAX_QUEUE);
        peer.queue(&json!("x".repeat(MAX_QUEUE - 2)));
        assert!(peer.closed);
    }

    #[test]
    fn subscription_waits_for_queued_bytes_before_taking_the_latest_revision() {
        let (mut peer, _reader) = local_peer();
        peer.queue(&json!({"event":"reply"}));
        assert!(!peer.wants_snapshot(2));
        peer.flush();
        assert!(peer.wants_snapshot(3));
        peer.subscribed_revision = Some(3);
        assert!(!peer.wants_snapshot(3));
    }

    #[test]
    fn streamed_snapshot_keeps_complete_state_between_ordered_replies() {
        let (mut peer, mut reader) = local_peer();
        rustix::net::sockopt::set_socket_send_buffer_size(&peer.stream, 4096).unwrap();
        reader.set_nonblocking(true).unwrap();
        let state = json!({"windows":[{"title":"😀".repeat(38000)}]});
        let wire = SnapshotWire::encode("epoch", 5, &state).unwrap();
        let header: Value = serde_json::from_slice(&wire.header).unwrap();
        assert_eq!(header["bytes"], wire.body.len());
        assert_eq!(header["revision"], 5);
        let decoded: Value = serde_json::from_slice(&wire.body).unwrap();
        assert_eq!(decoded["state"], state);

        let before = json!({"event":"reply", "id":7});
        let after = json!({"event":"reply", "id":8});
        peer.queue(&before);
        peer.queue_snapshot(Some(&wire)).unwrap();
        peer.queue(&after);
        for _ in 0..4 {
            peer.flush();
        }
        let pending = peer.snapshot_write.as_ref().unwrap();
        assert!(pending.sent > 0 && pending.sent < wire.body.len());
        assert!(!peer.wants_snapshot(6));
        assert_eq!(peer.queue_snapshot(Some(&wire)), Err("snapshot_pending"));

        let mut received = Vec::new();
        for _ in 0..128 {
            peer.flush();
            let mut bytes = [0; 8192];
            loop {
                match reader.read(&mut bytes) {
                    Ok(size) if size > 0 => received.extend_from_slice(&bytes[..size]),
                    Err(error) if error.kind() == io::ErrorKind::WouldBlock => break,
                    other => panic!("unexpected read result: {other:?}"),
                }
            }
            if peer.snapshot_write.is_none() && peer.output.is_empty() {
                break;
            }
        }
        assert_eq!(
            received,
            [
                format!("{before}\n").as_bytes(),
                &wire.header,
                &wire.body,
                format!("{after}\n").as_bytes()
            ]
            .concat()
        );
        assert!(!peer.closed && peer.wants_snapshot(6));
    }

    #[test]
    fn snapshot_limits_leave_legacy_peers_connected() {
        let (mut peer, _reader) = local_peer();
        peer.snapshot_streams = false;
        let ordinary = SnapshotWire::encode("epoch", 1, &json!({"windows":[]})).unwrap();
        assert!(ordinary.header.is_empty());
        let streamed =
            SnapshotWire::encode("epoch", 2, &json!({"text":"x".repeat(MAX_QUEUE)})).unwrap();
        assert_eq!(
            peer.queue_snapshot(Some(&streamed)),
            Err("snapshot_too_large")
        );
        assert!(
            SnapshotWire::encode("epoch", 3, &json!({"text":"x".repeat(MAX_SNAPSHOT)})).is_none()
        );
        assert!(peer.queue_snapshot(Some(&ordinary)).is_ok());
        assert_eq!(peer.output, ordinary.body);
        assert!(!peer.closed);
    }
}

pub struct Control {
    listener: UnixListener,
    token: String,
    peers: Vec<Peer>,
    next_peer_id: u64,
    epoch: String,
    revision: u64,
    model: Value,
    snapshot: OnceCell<Option<Rc<SnapshotWire>>>,
}

impl Control {
    pub(crate) fn revision(&self) -> u64 {
        self.revision
    }

    pub fn new() -> Result<Self, Box<dyn std::error::Error>> {
        let path = std::path::PathBuf::from(std::env::var("XDG_RUNTIME_DIR")?).join("control.sock");
        let token = std::env::var("LUMA_CONTROL_TOKEN")?;
        if token.len() < 32 {
            return Err("LUMA_CONTROL_TOKEN must contain at least 32 characters".into());
        }
        let listener = UnixListener::bind(&path)?;
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))?;
        listener.set_nonblocking(true)?;
        Ok(Self {
            listener,
            token,
            peers: Vec::new(),
            next_peer_id: 1,
            epoch: format!(
                "{}-{}",
                std::process::id(),
                SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos()
            ),
            revision: 0,
            model: Value::Null,
            snapshot: OnceCell::new(),
        })
    }

    fn refresh(&mut self, state: &mut Luma) -> bool {
        let changed = state.update_control_model(&mut self.model);
        if changed {
            self.revision += 1;
            self.snapshot.take();
        }
        let locked = state.session_locked();
        for peer in &mut self.peers {
            if !peer.closed
                && peer
                    .subscribed_lock
                    .is_some_and(|previous| previous != locked)
            {
                peer.queue(&json!({"event":"session_lock", "epoch":self.epoch, "locked":locked}));
                peer.subscribed_lock = Some(locked);
            }
            // A full subscription snapshot supersedes earlier revisions that
            // have not been queued. Leave queued replies and partial frames in
            // order, then send the newest revision once their bytes drain.
            if peer.wants_snapshot(self.revision) {
                let wire = self
                    .snapshot
                    .get_or_init(|| SnapshotWire::encode(&self.epoch, self.revision, &self.model));
                let _ = peer.queue_snapshot(wire.as_ref());
                peer.subscribed_revision = Some(self.revision);
            }
        }
        changed
    }

    pub fn pump(&mut self, state: &mut Luma) {
        // A bounded amount of local I/O per event-loop turn. No blocking waits,
        // filesystem operations, threads or image serialization on the render path.
        for _ in 0..8 {
            match self.listener.accept() {
                Ok((stream, _)) => {
                    if self.peers.len() >= MAX_PEERS {
                        continue;
                    }
                    let Ok(credentials) = rustix::net::sockopt::socket_peercred(&stream) else {
                        continue;
                    };
                    if credentials.uid != rustix::process::getuid()
                        || stream.set_nonblocking(true).is_err()
                    {
                        continue;
                    }
                    let Some(next_peer_id) = self.next_peer_id.checked_add(1) else {
                        tracing::error!("control peer identity exhausted");
                        continue;
                    };
                    self.peers.push(Peer {
                        id: self.next_peer_id,
                        stream,
                        input_wake: None,
                        pid: credentials.pid.as_raw_nonzero().get(),
                        input: Vec::new(),
                        output: Vec::new(),
                        snapshot_write: None,
                        snapshot_streams: false,
                        authenticated: false,
                        subscribed_revision: None,
                        subscribed_lock: None,
                        shell: false,
                        input_method: false,
                        closed: false,
                        connected: Instant::now(),
                    });
                    self.next_peer_id = next_peer_id;
                }
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => break,
                Err(error) => {
                    tracing::warn!(%error, "control accept failed");
                    break;
                }
            }
        }
        state.refresh_shell_actions();
        let mut refresh_after_io = self.refresh(state);
        for peer in &mut self.peers {
            if !peer.authenticated && peer.connected.elapsed() > Duration::from_secs(2) {
                peer.closed = true;
            }
            for request in peer.read() {
                refresh_after_io = true;
                if peer.closed {
                    break;
                }
                let id = request.get("id").cloned().unwrap_or(Value::Null);
                let mut reply = json!({"event":"reply", "id":id, "epoch":self.epoch, "revision":self.revision, "status":"rejected"});
                let command = request["command"].as_str().unwrap_or("");
                if command == "shell_action" {
                    reply["action_id"] = request.get("action_id").cloned().unwrap_or(Value::Null);
                    reply["consumed"] = json!(false);
                    reply["replayed"] = json!(false);
                }
                let output_command = matches!(
                    command,
                    "configure_output"
                        | "preview_output"
                        | "preview_virtual_output"
                        | "confirm_output_preview"
                        | "revert_output_preview"
                        | "set_scale"
                        | "configure_virtual_output_scale"
                        | "configure_virtual_output"
                        | "set_virtual_secondary_connected"
                        | "set_virtual_secondary_rotation"
                );
                let remote_authorization = if output_command
                    || matches!(
                        command,
                        "remote_clipboard"
                            | "remote_audio"
                            | "remote_files"
                            | "remote_text_input"
                            | "remote_video"
                            | "remote_seat_input"
                    ) {
                    state
                        .remote_input
                        .authorize_owner(peer.id, peer.pid, &request)
                } else {
                    Ok(())
                };
                if !peer.authenticated {
                    if command == "hello"
                        && request["version"] == 1
                        && request["token"].as_str() == Some(&self.token)
                    {
                        peer.authenticated = true;
                        peer.snapshot_streams = request["snapshot_streams"].as_bool() == Some(true);
                        reply["status"] = json!("accepted");
                    } else {
                        peer.closed = true;
                        continue;
                    }
                } else if request["epoch"].as_str() != Some(&self.epoch) {
                    reply["reason"] = json!("stale_epoch");
                } else if RETIRED_MUTATIONS.contains(&command) {
                    reply["reason"] = json!("shell_action_required");
                } else if !state.remote_input.allows_input() && output_command {
                    reply["reason"] = json!("remote_input_not_active");
                } else if let Err(reason) = remote_authorization {
                    reply["reason"] = json!(reason);
                } else {
                    match command {
                        "remote_seat_input" => {
                            match state.deliver_remote_seat_events(&request["events"]) {
                                Ok(()) => reply["status"] = json!("accepted"),
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                        }
                        "register_remote_owner"
                        | "register_remote_supervisor"
                        | "remote_input_source_failed"
                        | "remote_input_acquire"
                        | "remote_input_begin_retire"
                        | "remote_input_status" => {
                            let (result, effect) = state
                                .remote_input
                                .command(peer.id, peer.pid, command, &request);
                            state.apply_remote_input_effect(effect);
                            // Wake on input instead of waiting for the periodic frame tick.
                            // The normal bounded pump still owns all reads and lease checks.
                            if result.is_ok()
                                && command == "register_remote_owner"
                                && peer.input_wake.is_none()
                                && state.remote_input.uses_control_events()
                            {
                                peer.input_wake = peer.stream.try_clone().ok().and_then(|stream| {
                                    let source = Generic::new(stream, Interest::READ, Mode::Edge);
                                    state
                                        .loop_handle
                                        .insert_source(source, |_, _, _| Ok(PostAction::Continue))
                                        .ok()
                                });
                            }
                            match result {
                                Ok(()) => reply["status"] = json!("accepted"),
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                            reply["remote_input"] = state.remote_input.snapshot();
                        }
                        "subscribe" | "snapshot" => {
                            let wire = self.snapshot.get_or_init(|| {
                                SnapshotWire::encode(&self.epoch, self.revision, &self.model)
                            });
                            match peer.queue_snapshot(wire.as_ref()) {
                                Ok(()) => {
                                    if command == "subscribe" || peer.subscribed_revision.is_some()
                                    {
                                        peer.subscribed_revision = Some(self.revision);
                                    }
                                    reply["status"] = json!("accepted");
                                }
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                        }
                        "subscribe_session_lock" => {
                            let locked = state.session_locked();
                            peer.subscribed_lock = Some(locked);
                            reply["locked"] = json!(locked);
                            reply["status"] = json!("accepted");
                        }
                        "usage_foreground" => {
                            reply["status"] = json!("accepted");
                            reply["foreground"] = state.usage_foreground().unwrap_or(Value::Null);
                            reply["idle_ms"] = json!(state
                                .last_user_activity
                                .map(|activity| activity.elapsed().as_millis() as u64));
                        }
                        "register_shell" => {
                            let fresh = state.shell_identity.current().is_none();
                            match state.shell_identity.register(peer.id, peer.pid) {
                                Ok(registration) => {
                                    state.shell_pid = Some(registration.pid);
                                    state.mark_shell_clients();
                                    peer.shell = true;
                                    if fresh {
                                        state.cancel_dock_keyboard();
                                        state.layout_shell();
                                    }
                                    reply["status"] = json!("accepted");
                                    reply["shell_generation"] = json!(registration.generation);
                                    reply["native_accessibility"] = json!(
                                        state.remote_input.input_source()
                                            == Some(crate::remote_input::InputSource::Native)
                                    );
                                }
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                        }
                        "shell_action" => {
                            state.shell_action(peer.id, peer.pid, &request, &mut reply)
                        }
                        "focus_files_content_dialog" => {
                            use crate::launch_intents::decimal;
                            if !peer.shell {
                                reply["reason"] = json!("shell_registration_required");
                            } else if let (Ok(source), Ok(dialog), Ok(choice)) = (
                                decimal(&request["source"]),
                                decimal(&request["dialog"]),
                                decimal(&request["focus_choice_generation"]),
                            ) {
                                if state.focus_files_content_dialog(source, dialog, choice) {
                                    reply["status"] = json!("accepted");
                                } else {
                                    reply["reason"] = json!("content_origin_changed");
                                }
                            } else {
                                reply["reason"] = json!("invalid_content_focus");
                            }
                        }
                        "stop_screencast" => {
                            if !peer.shell {
                                reply["reason"] = json!("shell_registration_required");
                            } else if state.screencast.active_generation().is_some_and(
                                |generation| {
                                    crate::launch_intents::decimal(&request["generation"])
                                        == Ok(generation)
                                },
                            ) {
                                state.retire_screencast();
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("stale_screencast_generation");
                            }
                        }
                        "set_menu_bar_material" => {
                            if !peer.shell {
                                reply["reason"] = json!("shell_registration_required");
                            } else if let Some(enabled) = request["enabled"].as_bool() {
                                state.needs_redraw |= enabled != state.menu_bar_material;
                                state.menu_bar_material = enabled;
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("invalid_menu_bar_material");
                            }
                        }
                        "set_menu_bar_auto_hide" => {
                            if !peer.shell {
                                reply["reason"] = json!("shell_registration_required");
                            } else if let Some(mode) = request["mode"]
                                .as_str()
                                .and_then(crate::menu_bar_visibility::MenuBarAutoHide::parse)
                            {
                                state.set_menu_bar_auto_hide(mode);
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("invalid_menu_bar_auto_hide");
                            }
                        }
                        "set_drag_layout_preferences" => {
                            if !peer.shell {
                                reply["reason"] = json!("shell_registration_required");
                            } else if let (Some(tile), Some(fill), Some(alt)) = (
                                request["tile"].as_bool(),
                                request["fill"].as_bool(),
                                request.get("alt").map_or(Some(true), Value::as_bool),
                            ) {
                                state.set_drag_layout_preferences(tile, fill, alt);
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("invalid_drag_layout_preferences");
                            }
                        }
                        "set_tile_margins" => {
                            if !peer.shell {
                                reply["reason"] = json!("shell_registration_required");
                            } else if let Some(enabled) = request["enabled"].as_bool() {
                                state.set_tile_margins(enabled);
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("invalid_tile_margins");
                            }
                        }
                        "set_title_bar_double_click" => {
                            if !peer.shell {
                                reply["reason"] = json!("shell_registration_required");
                            } else if let Ok(action) =
                                serde_json::from_value(request["action"].clone())
                            {
                                state.set_title_bar_double_click(action);
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("invalid_title_bar_double_click");
                            }
                        }
                        "set_wallpaper_click" => {
                            if !peer.shell {
                                reply["reason"] = json!("shell_registration_required");
                            } else if let Ok(mode) = serde_json::from_value(request["mode"].clone())
                            {
                                state.set_wallpaper_click_mode(mode);
                                state.desktop_slide.enabled =
                                    request["motion"].as_bool().unwrap_or(false);
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("invalid_wallpaper_click_mode");
                            }
                        }
                        "set_hot_corners" => {
                            if !peer.shell {
                                reply["reason"] = json!("shell_registration_required");
                            } else if let Ok(bindings) =
                                serde_json::from_value(request["bindings"].clone())
                            {
                                state.set_hot_corners(bindings);
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("invalid_hot_corner_bindings");
                            }
                        }
                        "set_dock_items" => {
                            if !peer.shell {
                                reply["reason"] = json!("shell_registration_required");
                            } else if let Some(count) = request["count"]
                                .as_u64()
                                .and_then(|value| u32::try_from(value).ok())
                            {
                                state.set_dock_items(count);
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("invalid_dock_items");
                            }
                        }
                        "set_dock_auto_hide" | "set_dock_layout" => {
                            if !peer.shell {
                                reply["reason"] = json!("shell_registration_required");
                            } else if command == "set_dock_auto_hide" {
                                if let Some(enabled) = request["enabled"].as_bool() {
                                    state.set_dock_layout(
                                        enabled,
                                        state.dock_size,
                                        state.dock_edge,
                                    );
                                    reply["status"] = json!("accepted");
                                } else {
                                    reply["reason"] = json!("invalid_dock_auto_hide");
                                }
                            } else if let (Some(auto_hide), Some(size), Some(edge)) = (
                                request["auto_hide"].as_bool(),
                                request["size"]
                                    .as_str()
                                    .and_then(crate::dock_visibility::DockSize::parse),
                                request
                                    .get("position")
                                    .map_or(Some(state.dock_edge), |value| {
                                        value
                                            .as_str()
                                            .and_then(crate::dock_visibility::DockEdge::parse)
                                    }),
                            ) {
                                state.set_dock_layout(auto_hide, size, edge);
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("invalid_dock_layout");
                            }
                        }
                        "set_application_material" => {
                            if !peer.shell {
                                reply["reason"] = json!("shell_registration_required");
                            } else if let Some(enabled) = request["enabled"].as_bool() {
                                state.needs_redraw |= state.background_effects.set_enabled(enabled);
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("invalid_application_material");
                            }
                        }
                        "set_reverse_scrolling" => {
                            if let Some(reversed) = request["reversed"].as_bool() {
                                state.scrolling.set(reversed);
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("invalid_scrolling_preference");
                            }
                        }
                        "set_keyboard_layout" => match state.change_keyboard_layout(&request) {
                            Ok(layout) => {
                                reply["status"] = json!("accepted");
                                reply["keyboard_layout"] = layout;
                            }
                            Err(reason) => reply["reason"] = json!(reason),
                        },
                        "set_shortcuts" => match state.apply_shortcuts(&request) {
                            Ok(()) => {
                                reply["status"] = json!("accepted");
                                reply["shortcuts"] = state.shortcuts.model();
                            }
                            Err(reason) => reply["reason"] = json!(reason),
                        },
                        "remote_keyboard_layout_status" | "remote_keyboard_layout_commit" => {
                            match state.remote_keyboard_layout(
                                peer.id,
                                peer.pid,
                                command == "remote_keyboard_layout_commit",
                                &request,
                            ) {
                                Ok(layout) => {
                                    reply["status"] = json!("accepted");
                                    reply["keyboard_layout"] = layout;
                                }
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                            reply["remote_input"] = state.remote_input.snapshot();
                        }
                        "remote_clipboard" => {
                            match state.remote_clipboard_command(&request, peer.pid) {
                                Ok(value) => {
                                    reply["status"] = json!("accepted");
                                    reply["clipboard"] = value;
                                }
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                        }
                        "remote_text_input" => match state.remote_text_input_command(&request) {
                            Ok(value) => {
                                reply["status"] = json!("accepted");
                                reply["text_input"] = value;
                            }
                            Err(reason) => reply["reason"] = json!(reason),
                        },
                        "remote_audio" | "remote_files" | "remote_video" => {
                            let kind = command.trim_start_matches("remote_");
                            if !state.remote_input.enabled() {
                                reply["reason"] = json!(format!("{kind}_disabled"));
                            } else if state.session_locked() {
                                reply["reason"] = json!(format!("{kind}_locked"));
                            } else {
                                reply["status"] = json!("accepted");
                                reply["lock_generation"] = json!(state.session_lock.generation);
                                if command == "remote_video" {
                                    reply["configuration_id"] = json!(state.output_applied_serial);
                                    reply["settled"] = json!(
                                        state.pending_output.is_none()
                                            && state.output_applied_serial
                                                == state.output_presented_serial
                                    );
                                }
                            }
                        }
                        "clipboard_history" => {
                            if !peer.shell {
                                reply["reason"] = json!("shell_registration_required");
                            } else {
                                match state.clipboard_history_command(&request) {
                                    Ok(history) => {
                                        reply["status"] = json!("accepted");
                                        reply["history"] = history;
                                    }
                                    Err(reason) => reply["reason"] = json!(reason),
                                }
                            }
                        }
                        "set_popup_columns" => {
                            let dimensions = ["width", "left_height", "right_top", "right_height"]
                                .map(|key| {
                                    if key == "right_height" && request.get(key).is_none() {
                                        return Some(0);
                                    }
                                    request[key].as_i64().filter(|n| (0..=4096).contains(n))
                                });
                            if !peer.shell {
                                reply["reason"] = json!("shell_registration_required");
                            } else if let [Some(w), Some(h), Some(y), Some(r)] = dimensions {
                                state.popup_columns =
                                    state.active_shell_popup().and_then(|(_, popup)| {
                                        (w > 0 && h > 0).then(|| {
                                            (
                                                popup.clone(),
                                                crate::state::PopupColumns {
                                                    width: w as i32,
                                                    left_height: h as i32,
                                                    right_top: y as i32,
                                                    right_height: r as i32,
                                                },
                                            )
                                        })
                                    });
                                state.needs_redraw = true;
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("invalid_popup_columns");
                            }
                        }
                        "set_dock_material" | "set_popup_material" => {
                            let radius = request["radius"]
                                .as_u64()
                                .filter(|radius| (1..=44).contains(radius))
                                .map(|radius| radius as u32);
                            if !peer.shell {
                                reply["reason"] = json!("shell_registration_required");
                            } else if radius.is_some()
                                || request.get("radius") == Some(&Value::Null)
                            {
                                let preference = if command == "set_popup_material" {
                                    let grid = radius.is_some() && request["grid"] == true;
                                    state.needs_redraw |= grid != state.popup_grid;
                                    state.popup_grid = grid;
                                    &mut state.popup_material_radius
                                } else {
                                    &mut state.dock_material_radius
                                };
                                state.needs_redraw |= radius != *preference;
                                *preference = radius;
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!(if command == "set_popup_material" {
                                    "invalid_popup_material"
                                } else {
                                    "invalid_dock_material"
                                });
                            }
                        }
                        "dock_thumbnail" => {
                            match state.dock_thumbnail_command(peer.id, peer.pid, &request) {
                                Ok(()) => reply["status"] = json!("accepted"),
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                        }
                        "minimized_dock_previews" => {
                            match state.minimized_dock_preview_command(peer.id, peer.pid, &request)
                            {
                                Ok(()) => reply["status"] = json!("accepted"),
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                        }
                        "dock_window_menu" | "dock_launcher" | "dock_workspace_menu" => match state
                            .dock_popup_resize_command(peer.id, peer.pid, &request, command)
                        {
                            Ok(()) => reply["status"] = json!("accepted"),
                            Err(reason) => reply["reason"] = json!(reason),
                        },
                        "dock_folder_reserve" | "dock_folder_deliver" | "dock_trash_accept" => {
                            reply["action_id"] = request["action_id"].clone();
                            match state.dock_folder_command(peer.id, peer.pid, &request) {
                                Ok(()) => reply["status"] = json!("accepted"),
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                        }
                        "worker_bind_native_window_owner" | "worker_retire_native_window_owner" => {
                            match state.native_window_owner_command(peer.id, peer.pid, &request) {
                                Ok(extra) => {
                                    reply["status"] = json!("accepted");
                                    reply
                                        .as_object_mut()
                                        .unwrap()
                                        .extend(extra.as_object().unwrap().clone());
                                }
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                        }
                        "worker_window_owner_challenge"
                        | "worker_bind_window_owner"
                        | "worker_poll_window_owner"
                        | "worker_cancel_window_owner_pending"
                        | "worker_retire_window_owner" => {
                            match state.window_owner_command(peer.id, peer.pid, &request) {
                                Ok(extra) => {
                                    reply["status"] = json!("accepted");
                                    reply
                                        .as_object_mut()
                                        .unwrap()
                                        .extend(extra.as_object().unwrap().clone());
                                }
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                        }
                        "worker_register"
                        | "worker_prepare_plan"
                        | "worker_finish_plan"
                        | "worker_claim_launch"
                        | "worker_complete_bus_invocation"
                        | "worker_register_instance"
                        | "worker_portal_lock_generation"
                        | "worker_register_portal_instance"
                        | "worker_adopt_instance"
                        | "worker_register_process"
                        | "worker_retire_process"
                        | "worker_bind_window"
                        | "worker_window_challenge"
                        | "worker_instance_status"
                        | "retire_instance" => {
                            if command == "worker_register"
                                && request["core_epoch"].as_str() != Some(&self.epoch)
                            {
                                reply["reason"] = json!("stale_epoch");
                            } else {
                                match state.worker_command(peer.id, peer.pid, &request) {
                                    Ok(extra) => {
                                        reply["status"] = json!("accepted");
                                        reply
                                            .as_object_mut()
                                            .unwrap()
                                            .extend(extra.as_object().unwrap().clone());
                                    }
                                    Err(reason) => reply["reason"] = json!(reason),
                                }
                            }
                            state.enforce_workspace_admission();
                        }
                        "cancel_launch_foreground" => {
                            match state.cancel_launch_foreground(peer.id, peer.pid, &request) {
                                Ok(()) => reply["status"] = json!("accepted"),
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                        }
                        "register_input_method"
                            if [0, peer.pid].contains(
                                &state
                                    .input_method_pid
                                    .load(std::sync::atomic::Ordering::Relaxed),
                            ) =>
                        {
                            state
                                .input_method_pid
                                .store(peer.pid, std::sync::atomic::Ordering::Relaxed);
                            peer.input_method = true;
                            reply["status"] = json!("accepted");
                        }
                        "bind_application" => {
                            if let Err(reason) =
                                state.authorize_launch_worker(peer.id, peer.pid, &request)
                            {
                                reply["reason"] = json!(reason);
                            } else if let Some(window) =
                                self.model["windows"].as_array().and_then(|windows| {
                                    windows.iter().find(|w| w["id"] == request["window"])
                                })
                            {
                                if state.applications.bind(window, &request) {
                                    state.needs_redraw |= state.grouped_work.enabled;
                                    reply["status"] = json!("accepted");
                                } else {
                                    reply["reason"] = json!("invalid_application_claim");
                                }
                            } else {
                                reply["reason"] = json!("unknown_window");
                            }
                        }
                        "unbind_application" => {
                            if let Err(reason) =
                                state.authorize_launch_worker(peer.id, peer.pid, &request)
                            {
                                reply["reason"] = json!(reason);
                            } else if let Some(id) = request["window"].as_u64() {
                                // A hint change can already have invalidated
                                // this claim during model refresh. Worker
                                // cleanup is idempotent even in that order.
                                state.applications.unbind(id);
                                state.needs_redraw |= state.grouped_work.enabled;
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("invalid_window");
                            }
                        }
                        "metrics" => {
                            reply["status"] = json!("accepted");
                            reply["session_lock"] = json!(state.lock_status());
                            reply["locker_retry_available"] = json!(state.locker_retry_available());
                            reply["sleep_lock"] = json!(state.sleep_lock_status());
                            reply["popup_grid"] = json!(state.popup_grid);
                            reply["shell_popup_geometry"] = json!(state.shell_popup_geometry());
                            let origin = state.capture_shell_input_origin();
                            reply["shell_input"] = state.shell_input.snapshot(origin, &state.seat);
                            reply["shell_registration"] = state
                                .shell_identity
                                .current()
                                .map(|registration| {
                                    json!({
                                        "peer_id": registration.peer_id,
                                        "pid": registration.pid,
                                        "generation": registration.generation,
                                    })
                                })
                                .unwrap_or(Value::Null);
                            let pointer = state.seat.get_pointer();
                            let location =
                                pointer.as_ref().map(|pointer| pointer.current_location());
                            reply["pointer_window"] = json!(location.and_then(|point| {
                                state
                                    .window_under(point)
                                    .and_then(|(window, _)| state.window_ids.get(window).copied())
                            }));
                            reply["pointer_move_window"] =
                                json!(pointer.as_ref().and_then(|pointer| {
                                    pointer
                                        .with_grab(|_, grab| {
                                            let window = grab
                                                .downcast_ref::<MoveSurfaceGrab>()?
                                                .window
                                                .as_ref()
                                                .filter(|window| {
                                                    state.mapped_windows.contains(*window)
                                                })?;
                                            state.window_ids.get(window).copied()
                                        })
                                        .flatten()
                                }));
                            reply["pointer_resize_window"] = json!(state
                                .held_resize_window()
                                .and_then(|window| state.window_ids.get(&window).copied()));
                            reply["pointer_grabbed"] =
                                json!(pointer.as_ref().is_some_and(|p| p.is_grabbed()));
                            if let Some((sequence, validated, elapsed)) = state.file_drag_outcome {
                                reply["file_drag_outcome"] = json!({
                                    "sequence": sequence,
                                    "validated": validated,
                                    "since_entry_us": elapsed,
                                });
                            }
                            reply["file_drag_motion_pending"] =
                                json!(state.file_drag_motion_timer.is_some());
                            reply["pointer_buttons_pressed"] =
                                json!(state.pressed_pointer_buttons.len());
                            reply["pointer_internal_pressed_count"] =
                                json!(pointer.map_or(0, |p| p.pressed_buttons().len()));
                            reply["rendered_frames"] = json!(state.rendered_frames);
                            reply["remote_key_redraw_requests"] =
                                json!(state.remote_key_redraw.requests);
                            reply["remote_pointer_redraw_enabled"] =
                                json!(state.remote_pointer_redraw.enabled);
                            reply["remote_pointer_redraw_requests"] =
                                json!(state.remote_pointer_redraw.requests);
                            reply["render_backend"] = state.render_backend.clone();
                            reply["clipboard_generation"] = json!(state.clipboard_generation);
                            reply["clipboard_snapshot_formats"] =
                                json!(state.clipboard_snapshot_formats());
                            reply["primary_generation"] = json!(state.primary_generation);
                            reply["presented_windows"] = json!(state.presented_windows);
                            reply["frame_trace"] = state.frame_trace.snapshot(state.start_time);
                            reply["ime_gate"] = state.ime_gate.snapshot();
                            reply["system_keys"] = state.system_keys.snapshot();
                            reply["overview"] = state.overview_snapshot();
                            reply["native_host_keys"] = state.native_host_keys.snapshot();
                            reply["remote_input"] = state.remote_input.snapshot();
                            let keyboard = state.seat.get_keyboard().unwrap();
                            reply["keyboard_pressed_count"] = json!(keyboard.pressed_keys().len());
                            reply["keyboard_forwarded_pressed_count"] =
                                json!(keyboard.forwarded_pressed_keys().len());
                            reply["keyboard_ctrl"] = json!(keyboard.modifier_state().ctrl);
                            let mods = keyboard.modifier_state();
                            reply["keyboard_modifiers"] = json!({
                                "ctrl": mods.ctrl, "alt": mods.alt, "shift": mods.shift,
                                "logo": mods.logo, "caps_lock": mods.caps_lock,
                                "num_lock": mods.num_lock,
                                "serialized": {
                                    "depressed": mods.serialized.depressed,
                                    "latched": mods.serialized.latched,
                                    "locked": mods.serialized.locked,
                                    "layout": mods.serialized.layout_effective,
                                },
                            });
                        }
                        "trace_frames" => {
                            if let Some(enabled) = request["enabled"].as_bool() {
                                state.frame_trace.configure(enabled);
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("invalid_enabled");
                            }
                        }
                        "set_scale" => {
                            if request["scale"]
                                .as_f64()
                                .is_some_and(|scale| state.set_scale(scale))
                            {
                                reply["status"] = json!("accepted");
                            } else {
                                reply["reason"] = json!("unsupported_scale");
                            }
                        }
                        "confirm_output_preview" => {
                            let decision = request["configuration_id"]
                                .as_u64()
                                .ok_or("stale_output_preview")
                                .and_then(|serial| state.confirm_output_preview(peer.id, serial));
                            match decision {
                                Ok(()) => reply["status"] = json!("accepted"),
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                        }
                        "revert_output_preview" => {
                            if let Some(serial) = request["configuration_id"]
                                .as_u64()
                                .and_then(|serial| state.revert_output_preview(peer.id, serial))
                            {
                                reply["status"] = json!("accepted");
                                reply["configuration_id"] = json!(serial);
                            } else {
                                reply["reason"] = json!("stale_output_preview");
                            }
                        }
                        "configure_output"
                        | "preview_output"
                        | "preview_virtual_output"
                        | "configure_virtual_output_scale"
                        | "configure_virtual_output"
                        | "set_virtual_secondary_rotation"
                        | "set_virtual_secondary_connected" => {
                            let serial = match command {
                                "preview_virtual_output" => {
                                    request["scale"].as_f64().and_then(|scale| {
                                        let rotation = match request.get("rotation") {
                                            Some(value) => Some(value.as_u64()?),
                                            None => None,
                                        };
                                        let primary_scale = match request.get("primary_scale") {
                                            Some(value) => Some(value.as_f64()?),
                                            None => None,
                                        };
                                        state.preview_virtual_output(
                                            peer.id,
                                            request["output"].as_str()?,
                                            scale,
                                            rotation,
                                            primary_scale,
                                        )
                                    })
                                }
                                "preview_output" => request["scale"].as_f64().and_then(|scale| {
                                    state.preview_output(
                                        peer.id,
                                        request["width"].as_i64()?,
                                        request["height"].as_i64()?,
                                        scale,
                                    )
                                }),
                                "set_virtual_secondary_connected" => {
                                    request["connected"].as_bool().and_then(|connected| {
                                        state.set_virtual_secondary_connected(connected)
                                    })
                                }
                                "set_virtual_secondary_rotation" => {
                                    request["rotation"].as_u64().and_then(|rotation| {
                                        state.set_virtual_secondary_rotation(rotation)
                                    })
                                }
                                "configure_virtual_output_scale" => {
                                    request["scale"].as_f64().and_then(|scale| {
                                        state.configure_virtual_output(
                                            request["output"].as_str()?,
                                            scale,
                                            None,
                                        )
                                    })
                                }
                                "configure_virtual_output" => {
                                    request["scale"].as_f64().and_then(|scale| {
                                        state.configure_virtual_output(
                                            request["output"].as_str()?,
                                            scale,
                                            Some(request["rotation"].as_u64()?),
                                        )
                                    })
                                }
                                _ => request["scale"].as_f64().and_then(|scale| {
                                    state.configure_output(
                                        request["width"].as_i64()?,
                                        request["height"].as_i64()?,
                                        scale,
                                    )
                                }),
                            };
                            if let Some(serial) = serial {
                                reply["status"] = json!("accepted");
                                reply["configuration_id"] = json!(serial);
                            } else {
                                reply["reason"] = json!("unsupported_output_configuration");
                            }
                        }
                        _ => {
                            reply["reason"] = json!("unsupported_command");
                        }
                    }
                }
                peer.queue(&reply);
            }
            peer.flush();
            // Release an EOF we have already observed before processing a
            // later connection's one-shot Shell registration in this turn.
            if peer.closed && peer.shell {
                let shell_return = state
                    .dock_context_return()
                    .or_else(|| state.shell_popup_return(|_| true));
                if state.shell_identity.closed(peer.id).is_some() {
                    state.retire_screencast();
                    state.launch_intents.revoke_foreground();
                    state.shell_input.revoke();
                    state.shell_input_delivery = None;
                    // A completed switcher confirmation belongs to Core. Shell
                    // may disappear while XWayland is still preparing its buffer.
                    if state
                        .pending_activation
                        .as_ref()
                        .is_some_and(|pending| !pending.confirmed_switcher)
                    {
                        state.cancel_pending_activation();
                    }
                    if let Some(target) = shell_return {
                        state.restore_after_borrow_loss(target);
                    } else {
                        state.cancel_dock_keyboard();
                    }
                    state.shell_pid = None;
                    state.menu_bar_material = false;
                    state.dock_material_radius = None;
                    state.minimized_dock_previews = None;
                    state.popup_columns = None;
                    state.popup_grid = false;
                    state.popup_material_radius = None;
                    state.background_effects.set_enabled(false);
                    state.shell_popup_focus = None;
                    state.cancel_switcher_input();
                    state.cancel_overview();
                    state.needs_redraw = true;
                }
            }
            if peer.closed {
                state.output_preview_peer_closed(peer.id);
                state.window_owner_peer_closed(peer.id);
                state.launch_intents.peer_closed(peer.id);
            }
        }
        for peer in self.peers.iter().filter(|p| p.closed) {
            let effect = state.remote_input.owner_closed(peer.id);
            state.apply_remote_input_effect(effect);
        }
        for peer in self.peers.iter().filter(|p| p.closed && p.input_method) {
            if state
                .input_method_pid
                .compare_exchange(
                    peer.pid,
                    0,
                    std::sync::atomic::Ordering::Relaxed,
                    std::sync::atomic::Ordering::Relaxed,
                )
                .is_ok()
            {
                // Revocation also closes already-bound privileged objects.
                // Collect first: the backend lock is held inside with_all_clients.
                let handle = state.display_handle.backend_handle();
                let mut clients = Vec::new();
                handle.with_all_clients(|id| clients.push(id));
                for client in clients {
                    if handle
                        .get_client_credentials(client.clone())
                        .is_ok_and(|c| c.pid == peer.pid)
                    {
                        if let Ok(data) = handle.get_client_data(client.clone()) {
                            if let Some(connection) = data
                                .downcast_ref::<crate::state::ClientState>()
                                .and_then(|data| data.connection.as_ref())
                            {
                                let _ = connection.shutdown(std::net::Shutdown::Both);
                            }
                        }
                        handle.kill_client(client, smithay::reexports::wayland_server::backend::DisconnectReason::ConnectionClosed);
                    }
                }
            }
        }
        self.peers.retain_mut(|peer| {
            if peer.closed {
                if let Some(token) = peer.input_wake.take() {
                    state.loop_handle.remove(token);
                }
            }
            refresh_after_io |= peer.closed;
            !peer.closed
        });
        // Settle derived state and publish command or teardown effects in
        // this turn. With a stable model and no I/O, rebuilding it adds no update.
        if refresh_after_io {
            self.refresh(state);
        }
    }
}

impl Luma {
    fn focus_files_content_dialog(&mut self, source: u64, dialog: u64, choice: u64) -> bool {
        if self.launch_intents.choice != choice
            || !self.active_window.as_ref().is_some_and(|window| {
                self.window_ids.get(window) == Some(&source)
                    && self.trusted_root_desktop(window) == Some("org.luma.Files.desktop")
            })
        {
            return false;
        }
        let Some(window) = self
            .window_ids
            .iter()
            .find(|(window, id)| {
                **id == dialog && self.shell_title_matches(window, "Luma Open With")
            })
            .map(|(window, _)| window.clone())
        else {
            return false;
        };
        if self.activate_with_authority(&window, None) == crate::shell_actions::ActionState::Applied
        {
            self.note_focus_choice_without_receipt();
            true
        } else {
            false
        }
    }

    fn usage_foreground(&self) -> Option<Value> {
        if self.session_locked() || !self.remote_input.allows_input() {
            return None;
        }
        let focus = self.seat.get_keyboard()?.current_focus()?;
        let window = self.window_for_keyboard_focus(&focus)?;
        if !self.popup_return_target_valid(&window) || !self.window_is_presented(&window) {
            return None;
        }
        let application = self
            .window_ids
            .get(&window)
            .and_then(|id| self.applications.application_for(*id))
            .and_then(|id| self.applications.model.iter().find(|app| app.id == id));
        Some(match application {
            Some(app) if app.desktop_id.is_some() => json!({"id":app.desktop_id, "name":app.name}),
            _ => json!({"id":"unidentified", "name":"Unidentified apps"}),
        })
    }

    pub fn window_pid(&self, window: &Window) -> Option<i32> {
        if let Some(x11) = window.x11_surface() {
            return x11.pid().and_then(|pid| i32::try_from(pid).ok());
        }
        let client = window.toplevel()?.wl_surface().client()?;
        client
            .get_data::<crate::state::ClientState>()
            .and_then(|data| data.pid)
            .or_else(|| {
                client
                    .get_credentials(&self.display_handle)
                    .ok()
                    .map(|c| c.pid)
            })
    }

    pub fn is_shell(&self, window: &Window) -> bool {
        // X11 properties are client supplied and cannot authenticate a Shell.
        window.toplevel().is_some()
            && self.shell_pid.is_some()
            && self.window_pid(window) == self.shell_pid
    }

    fn read_shell_title<T>(&self, window: &Window, read: impl FnOnce(&str) -> T) -> Option<T> {
        // This is a layout hint inside the authenticated Shell process, never
        // proof of Shell identity for another client's title or app_id.
        if !self.is_shell(window) {
            return None;
        }
        let top = window.toplevel()?;
        with_states(top.wl_surface(), |states| {
            let data = states
                .data_map
                .get::<XdgToplevelSurfaceData>()?
                .lock()
                .unwrap();
            data.title.as_deref().map(read)
        })
    }

    fn shell_title_matches(&self, window: &Window, title: &str) -> bool {
        self.read_shell_title(window, |actual| actual == title)
            .unwrap_or(false)
    }

    pub(crate) fn is_menu_bar(&self, window: &Window) -> bool {
        self.shell_title_matches(window, "Luma Menu Bar")
    }

    pub(crate) fn is_wallpaper(&self, window: &Window) -> bool {
        self.read_shell_title(window, |title| {
            title == "Luma Desktop Background" || title.starts_with("Luma Desktop Background: ")
        })
        .unwrap_or(false)
    }

    pub(crate) fn wallpaper_output(&self, window: &Window) -> Option<&smithay::output::Output> {
        self.read_shell_title(window, |title| {
            if title == "Luma Desktop Background" {
                return self.space.outputs().next();
            }
            let name = title.strip_prefix("Luma Desktop Background: ")?;
            self.space.outputs().find(|output| output.name() == name)
        })
        .flatten()
    }

    pub(crate) fn is_desktop_items(&self, window: &Window) -> bool {
        self.shell_title_matches(window, "Luma Desktop Items")
    }

    pub(crate) fn is_desktop_background(&self, window: &Window) -> bool {
        self.is_wallpaper(window) || self.is_desktop_items(window)
    }

    pub(crate) fn is_dock(&self, window: &Window) -> bool {
        self.is_shell(window)
            && !self.is_menu_bar(window)
            && !self.is_overview_status(window)
            && !self.is_work_rail_status(window)
            && !self.is_switcher_preview(window)
            && !self.is_notification(window)
            && !self.is_screencast_indicator(window)
            && !self.is_screen_keyboard(window)
            && !self.is_content_dialog(window)
            && !self.is_desktop_background(window)
    }

    pub(crate) fn is_overview_status(&self, window: &Window) -> bool {
        self.shell_title_matches(window, "Luma Overview")
    }
    pub(crate) fn is_switcher_preview(&self, window: &Window) -> bool {
        self.shell_title_matches(window, "Luma Switcher Preview")
    }

    pub(crate) fn is_work_rail_status(&self, window: &Window) -> bool {
        self.shell_title_matches(window, "Luma Work Rail Status")
    }
    pub(crate) fn is_notification(&self, window: &Window) -> bool {
        self.shell_title_matches(window, "Luma Notification")
    }

    pub(crate) fn is_screencast_indicator(&self, window: &Window) -> bool {
        self.shell_title_matches(window, "Luma Screen Sharing")
    }

    pub(crate) fn is_screen_keyboard(&self, window: &Window) -> bool {
        self.shell_title_matches(window, "Luma Screen Keyboard")
    }

    pub(crate) fn is_content_dialog(&self, window: &Window) -> bool {
        self.shell_title_matches(window, "Luma Open With") || self.content_dialog_on_desktop(window)
    }

    pub(crate) fn is_desktop_content_dialog(&self, window: &Window) -> bool {
        self.shell_title_matches(window, "Luma Desktop Open With")
    }

    pub(crate) fn is_search_content_dialog(&self, window: &Window) -> bool {
        self.shell_title_matches(window, "Luma Search Open With")
    }

    pub(crate) fn content_dialog_on_desktop(&self, window: &Window) -> bool {
        self.is_desktop_content_dialog(window) || self.is_search_content_dialog(window)
    }

    pub fn activate(&mut self, window: &Window) {
        self.activate_with_authority(window, None);
    }

    pub(crate) fn activate_with_authority(
        &mut self,
        window: &Window,
        authority: Option<crate::shell_actions::ActivationAuthority>,
    ) -> crate::shell_actions::ActionState {
        use crate::shell_actions::{ActionState, PendingActivation};
        if self.session_locked() {
            return ActionState::Cancelled;
        }
        self.cancel_pending_activation();
        if authority
            .as_ref()
            .is_some_and(|a| !self.activation_authority_valid(a))
        {
            return ActionState::Cancelled;
        }
        if !self.remote_input.allows_input()
            || !self.window_workspace_admitted(window)
            || !self.mapped_windows.contains(window)
            || self.is_desktop_background(window)
            || window
                .x11_surface()
                .is_some_and(|x| x.is_override_redirect())
        {
            return ActionState::Failed;
        }
        let reveal_desktop_windows = self.workspaces.desktop_shown
            && !self.is_shell(window)
            && !self.is_trusted_portal_window(window);
        if (reveal_desktop_windows && authority.is_none())
            || (self.workspaces.desktop_shown
                && self.is_content_dialog(window)
                && !self.content_dialog_on_desktop(window))
        {
            return ActionState::Failed;
        }
        if let Some(authority) = &authority {
            self.place_exec_action_window(window, authority);
            self.claim_window_workspace(window);
        }
        if !self.on_current_workspace(window)
            && (authority.is_none() || !self.enter_window_workspace(window))
        {
            return ActionState::Failed;
        }
        if reveal_desktop_windows {
            if !self.workspaces.set_desktop_shown(false) {
                return ActionState::Failed;
            }
            self.needs_redraw = true;
        }
        self.shell_popup_focus = None;
        self.cancel_dock_keyboard();
        self.restore_minimized(window);
        if self.group_is_restoring(window) {
            self.pending_activation = Some(PendingActivation {
                window: window.clone(),
                authority,
                close_after_restore: false,
                confirmed_switcher: false,
            });
            return ActionState::Deferred;
        }
        if self.space.element_location(window).is_none() || !self.window_has_buffer(window) {
            return ActionState::Failed;
        }
        let window = self.modal_activation_target(window);
        let window = &window;
        if let Some(grab) = self.popup_grab.as_mut() {
            grab.ungrab(smithay::desktop::PopupUngrabStrategy::All);
        }
        self.release_popup_grab();
        self.raise_window_ancestors(window);
        let surface = KeyboardFocus::for_window(window);
        self.set_activation_keyboard_focus(
            surface,
            authority.is_some_and(|activation| activation.launch_id.is_some()),
        );
        for window in self.space.elements() {
            if let Some(top) = window.toplevel() {
                crate::gtk_shell::send_pending_configure(top);
            }
        }
        self.layout_shell();
        self.needs_redraw = true;
        ActionState::Applied
    }

    pub fn layout_shell(&mut self) {
        let Some(output) = self.space.outputs().next().cloned() else {
            return;
        };
        let Some(geometry) = self.space.output_geometry(&output) else {
            return;
        };
        let layout = DockOutputLayout {
            scale: output.current_scale().fractional_scale(),
            transform: output.current_transform(),
            primary: output,
            geometry,
            size: self.dock_size,
            width: self.dock_bounds(geometry).size.w,
            edge: self.dock_edge,
            single: self.space.outputs().nth(1).is_none(),
        };
        let previous_layout = self.dock_output_layout.replace(layout.clone());
        let shells: Vec<_> = self
            .space
            .elements()
            .filter(|w| self.is_shell(w))
            .cloned()
            .collect();
        if let Some(old) = previous_layout.filter(|previous| *previous != layout) {
            // A canvas resize or secondary hotplug can move the same Dock
            // without changing its coordinate scale or output ownership.
            // A live press still belongs to the previous Dock layout.
            let pressed_keys = self
                .seat
                .get_keyboard()
                .map(|keyboard| keyboard.pressed_keys());
            let focused_bar_popup = self.active_shell_popup().is_some_and(|(root, popup)| {
                self.seat
                    .get_keyboard()
                    .and_then(|keyboard| keyboard.current_focus())
                    .is_some_and(|focus| focus.surface() == popup)
                    && shells.iter().any(|window| {
                        self.is_menu_bar(window) && window.wl_surface().as_deref() == Some(root)
                    })
            });
            // Adding a Dock item leaves a held menu bar command in place.
            let width_only = DockOutputLayout {
                width: layout.width,
                ..old.clone()
            } == layout;
            if focused_bar_popup && !width_only {
                // The same popup can stay open while its layout changes. Its
                // previous confirmation must be retired before the new configure.
                for key in pressed_keys.iter().flatten() {
                    let code = key.raw().saturating_sub(8);
                    if matches!(code, 28 | 57 | 96) {
                        self.shell_input.cancel_held(GestureKind::Key, code);
                    }
                }
            }
            let held_confirmation = pressed_keys
                .as_ref()
                .filter(|keys| old.single == layout.single && keys.len() == 1)
                .and_then(|keys| keys.iter().next())
                .map(|key| key.raw().saturating_sub(8))
                .filter(|key| matches!(key, 28 | 57 | 96));

            // A Dock item update can reach the compositor while a query
            // is being typed. Preserve the focused launcher on this output.
            // Never carry a held command through this text-input exception.
            let typing = width_only
                && pressed_keys.as_ref().is_some_and(|keys| {
                    !keys.is_empty()
                        && keys
                            .iter()
                            .all(|key| !matches!(key.raw().saturating_sub(8), 28 | 57 | 96))
                })
                && self.launcher_has_keyboard();
            let preserve = old.primary == layout.primary
                && old.geometry.loc == geometry.loc
                && old.scale == layout.scale
                && old.transform == layout.transform
                && old.size == layout.size
                && old.edge == layout.edge
                && self.pressed_pointer_buttons.is_empty()
                && (typing
                    || held_confirmation.is_some()
                    || pressed_keys.as_ref().is_some_and(|keys| keys.is_empty()))
                && self
                    .dock_resize_popup_root(old.single || layout.single, held_confirmation)
                    .is_some_and(|root| {
                        shells.iter().any(|window| {
                            self.is_dock(window) && window.wl_surface().as_deref() == Some(root)
                        })
                    });
            self.update_dock_reveal(None);
            if !width_only {
                self.update_menu_bar_reveal(None);
            }
            if preserve {
                if let Some(key) = held_confirmation {
                    // Release may arrive before Shell sees the new dimensions.
                    self.shell_input.cancel_held(GestureKind::Key, key);
                }
            } else {
                self.dock_thumbnail = None;
                for window in &shells {
                    if self.is_dock(window) {
                        self.cancel_window_interactions(window);
                    }
                }
            }
        }
        for window in shells {
            let dock = self.is_dock(&window).then(|| self.dock_bounds(geometry));
            let bar = self.is_menu_bar(&window);
            let content = self.is_content_dialog(&window);
            let overview = self.is_overview_status(&window);
            let work_rail = self.is_work_rail_status(&window);
            let preview = self.is_switcher_preview(&window);
            let notification = self.is_notification(&window);
            let sharing = self.is_screencast_indicator(&window);
            let keyboard = self.is_screen_keyboard(&window);
            let background = self.is_desktop_background(&window);
            let geometry = if preview {
                self.switcher_output()
                    .and_then(|output| self.space.output_geometry(output))
                    .unwrap_or(geometry)
            } else if sharing {
                self.screencast.shared_geometry().unwrap_or(geometry)
            } else if self.is_wallpaper(&window) {
                let Some(geometry) = self
                    .wallpaper_output(&window)
                    .and_then(|output| self.space.output_geometry(output))
                else {
                    continue;
                };
                geometry
            } else {
                geometry
            };
            let inset = self.inset_dock_sides(geometry);
            let rail_rect = work_rail.then(|| Self::work_rail_status_rect(inset));
            let size = if let Some(rect) = dock.or(rail_rect) {
                (rect.size.w, rect.size.h)
            } else if background {
                (geometry.size.w.max(1), geometry.size.h.max(1))
            } else if bar {
                (
                    geometry.size.w.max(1),
                    crate::window_layout::MENU_BAR_HEIGHT,
                )
            } else if content {
                (
                    (geometry.size.w - 32).clamp(1, 600),
                    (geometry.size.h - 64).clamp(1, 500),
                )
            } else if notification {
                ((geometry.size.w - 32).clamp(1, 380), 156)
            } else if sharing {
                (260.min(geometry.size.w.max(1)), 40)
            } else if keyboard {
                self.screen_keyboard_rect(geometry).size.into()
            } else if preview {
                (
                    (geometry.size.w - 24).clamp(1, 760),
                    (geometry.size.h - 32).clamp(1, 192),
                )
            } else if overview {
                self.overview_status_size(geometry.size)
            } else {
                self.dock_bounds(geometry).size.into()
            };
            if let Some(top) = window.toplevel() {
                // Content dialogs and notification banners fit their rows in Qt.
                // A banner stays right-aligned using the same capped width.
                top.with_pending_state(|s| {
                    s.size = (!content && !notification).then_some(size.into())
                });
                crate::gtk_shell::send_pending_configure(top);
            }
            self.space.map_element(
                window.clone(),
                if let Some(rect) = dock.or(rail_rect) {
                    (rect.loc.x, rect.loc.y)
                } else if bar || background {
                    (geometry.loc.x, geometry.loc.y)
                } else if notification {
                    (
                        geometry.loc.x + geometry.size.w - size.0 - 16,
                        geometry.loc.y + crate::window_layout::MENU_BAR_HEIGHT + 12,
                    )
                } else if sharing {
                    (
                        geometry.loc.x + (geometry.size.w - size.0) / 2,
                        geometry.loc.y + crate::window_layout::MENU_BAR_HEIGHT + 8,
                    )
                } else if keyboard {
                    self.screen_keyboard_rect(geometry).loc.into()
                } else if preview {
                    (
                        geometry.loc.x + (geometry.size.w - size.0) / 2,
                        geometry.loc.y + (geometry.size.h - size.1) / 2,
                    )
                } else if content {
                    (
                        (geometry.size.w - size.0) / 2,
                        (geometry.size.h - size.1) / 2,
                    )
                } else {
                    (
                        (geometry.size.w - size.0) / 2,
                        geometry.size.h - size.1 - crate::window_layout::DOCK_MARGIN,
                    )
                },
                false,
            );
            if preview {
                self.update_window_scale(&window);
            }
            if !background {
                self.space.raise_element(&window, false);
            }
            self.needs_redraw = true;
        }
    }

    pub(crate) fn control_model(&mut self) -> Value {
        let mut model = Value::Null;
        self.update_control_model(&mut model);
        model
    }

    fn update_control_model(&mut self, previous: &mut Value) -> bool {
        // Reuse the fields at each list position. A reordered or replaced
        // window updates the same fields, including its identity.
        let mut old_windows = match previous.get_mut("windows").map(Value::take) {
            Some(Value::Array(windows)) => windows,
            _ => Vec::new(),
        }
        .into_iter();
        let mut windows_changed = false;
        let mut windows: Vec<_> = self
            .space
            .elements()
            .chain(self.unmapped_windows.keys())
            .chain(self.minimized_windows.keys())
            .chain(self.restoring_windows.keys())
            .filter_map(|window| {
                let surface = window.wl_surface();
                let id = self.window_ids.get(window)?;
                let location = self.space.element_location(window)
                    .or_else(|| self.unmapped_windows.get(window).copied())
                    .or_else(|| self.minimized_windows.get(window).copied())
                    .or_else(|| self.restoring_windows.get(window).copied())?;
            let geometry = window.geometry();
            let buffer = surface.as_ref().and_then(|surface| with_renderer_surface_state(surface, |state| {
                let size = state.buffer().and_then(|buffer| buffer_dimensions(buffer));
                json!({"width":size.map(|s| s.w), "height":size.map(|s| s.h), "scale":state.buffer_scale()})
            }));
            let input_popups: Vec<_> = surface.iter().flat_map(|surface| smithay::desktop::PopupManager::popups_for_surface(surface))
                .filter_map(|(popup, offset)| {
                    let smithay::desktop::PopupKind::InputMethod(popup) = popup else { return None };
                    let bbox = smithay::desktop::utils::bbox_from_surface_tree(popup.wl_surface(), (0, 0));
                    if bbox.size.is_empty() { return None; }
                    // Nested candidates carry the enclosing Shell popup's
                    // offset as well as their own parent-relative location.
                    let origin = if popup.get_parent().is_some_and(|parent| Some(&parent.surface) != surface.as_deref()) {
                        location + offset - popup.location()
                    } else {
                        location - geometry.loc
                    };
                    let cursor = popup.text_input_rectangle();
                    let position = origin + popup.location();
                    Some(json!({"x":position.x, "y":position.y, "width":bbox.size.w, "height":bbox.size.h,
                        "cursor":{"x":origin.x + cursor.loc.x,"y":origin.y + cursor.loc.y,
                            "width":cursor.size.w,"height":cursor.size.h}}))
                }).collect();
                let (app_id, title) = if let Some(x11) = window.x11_surface() {
                    (x11.class(), x11.title())
                } else { with_states(surface.as_ref()?, |states| {
                    let attributes = states
                        .data_map
                        .get::<XdgToplevelSurfaceData>()
                        .unwrap()
                        .lock()
                        .unwrap();
                    (
                        attributes.app_id.clone().unwrap_or_default(),
                        attributes.title.clone().unwrap_or_default(),
                    )
                }) };
                let maximized = self.window_is_maximized(window);
                let fullscreen = self.window_is_fullscreen(window);
                let (x11_maximized, _) = self.x11_applied_layout(window);
                let maximized_axes = (maximized || x11_maximized.0, maximized || x11_maximized.1);
                let pending_layout = self.window_layouts.get(window).filter(|layout| layout.is_pending());
                // Menus can supersede an outstanding mode change. Transfers
                // and size-only configures keep their existing restrictions.
                let requested_mode = pending_layout.filter(|layout| {
                    layout.fullscreen_transfer || (layout.transfer_output.is_none()
                        && (layout.maximized != maximized_axes || layout.fullscreen != fullscreen))
                }).map(|layout| json!({
                    "maximized_horizontal":layout.maximized.0,
                    "maximized_vertical":layout.maximized.1,
                    "fullscreen":layout.fullscreen,
                }));
                let tile_refusals: serde_json::Map<String, Value> = crate::tiling::Tile::ALL
                    .into_iter()
                    .map(|tile| (tile.name().to_owned(), json!(self.tile_refusal(window, tile))))
                    .collect();
                let mut value = old_windows.next().unwrap_or_else(|| json!({}));
                let modal_target = self.modal_target(window);
                let can_center = self.can_center_window(window);
                let (files_receiver_version, showing_trash) = self.files_window_receiver(window);
                let visible = self.window_is_presented(window);
                let presentation = visible.then(|| self.presentation_fit(window)).flatten().map(|fit| {
                    let origin = fit.project(location.to_f64());
                    json!({"x":origin.x, "y":origin.y, "scale":fit.scale,
                           "width":f64::from(geometry.size.w) * fit.scale,
                           "height":f64::from(geometry.size.h) * fit.scale})
                });
                update_window_fields!(value, windows_changed, {"id":id, "app_id":app_id.chars().take(512).collect::<String>(),
                "app_id_truncated": app_id.chars().count() > 512,
                "title":title.chars().take(512).collect::<String>(), "pid":self.window_pid(window),
                "role": if self.is_desktop_background(window) {"background"} else if self.is_menu_bar(window) {"panel"} else if self.is_shell(window) {"shell"} else if window.x11_surface().is_some_and(|x| x.is_override_redirect()) {"popup"} else {"application"},
                "shell_panel": if self.is_wallpaper(window) {Some("wallpaper")} else if self.is_desktop_items(window) {Some("desktop_items")} else if self.is_menu_bar(window) {Some("menu_bar")} else if self.is_content_dialog(window) {Some("content_dialog")} else if self.is_overview_status(window) {Some("overview")} else if self.is_switcher_preview(window) {Some("switcher_preview")} else if self.is_work_rail_status(window) {Some("work_rail_status")} else if self.is_notification(window) {Some("notification")} else if self.is_screencast_indicator(window) {Some("screen_sharing")} else if self.is_screen_keyboard(window) {Some("screen_keyboard")} else if self.is_dock(window) {Some("dock")} else {None},
                "backend": if window.x11_surface().is_some() {"x11"} else {"wayland"},
                "parent":self.window_parents.get(window).and_then(|p| self.window_ids.get(p)),
                "modal_hint":self.modal_hint(window),
                "blocked_by": (modal_target != *window).then(|| self.window_ids.get(&modal_target)).flatten(),
                "x":location.x, "y":location.y, "width":geometry.size.w, "height":geometry.size.h,
                "popup_count":surface.iter().flat_map(|surface| smithay::desktop::PopupManager::popups_for_surface(surface)).count(),
                "x11_id":window.x11_surface().map(|x| x.window_id()),
                "client_generation":self.launch_window_client_generation(window).map(|g|g.to_string()),
                "window_generation":id.to_string(),
                "launch_instance_generation":self.launch_window_instance(window).map(|g|g.to_string()),
                "xwayland_generation":window.x11_surface().map(|_|self.xwayland_generation.to_string()),
                "mapped":self.mapped_windows.contains(window),
                "minimized":self.minimized_windows.contains_key(window),
                "restoring":self.restoring_windows.contains_key(window),
                "visible":visible,
                "workspace":self.window_workspace(window).map(|id|id.to_string()),
                "maximized":maximized,
                "maximized_horizontal":maximized_axes.0,
                "maximized_vertical":maximized_axes.1,
                "fullscreen":fullscreen,
                "tile":self.window_tile(window).map(|tile| tile.name()),
                "can_tile":self.can_tile(window),
                "can_center":can_center,
                "arrange_output":if can_center {self.window_output(window).map(|output| output.name())} else {None},
                "can_move_to_other_display": self.other_display(window).is_some(),
                "can_close": self.can_request_window_close(window),
                "can_open_files_window": files_receiver_version >= 2,
                "can_open_files_trash": files_receiver_version >= 3, "showing_trash": showing_trash,
                "tile_left_refusal": tile_refusals["left"],
                "tile_right_refusal": tile_refusals["right"],
                "layout_pending":pending_layout.is_some(),
                "active":self.active_window.as_ref() == Some(window)});
                windows_changed |= update_field(&mut value, "geometry_offset",
                    json!({"x":geometry.loc.x,"y":geometry.loc.y}));
                windows_changed |= update_optional_field(&mut value, "presentation", presentation);
                windows_changed |= update_optional_field(&mut value, "requested_mode", requested_mode);
                let x11_owner = self.window_owners.window_snapshot(window);
                let has_x11_owner = x11_owner.is_object();
                windows_changed |= update_field(&mut value, "x11_owner", x11_owner);
                windows_changed |= update_field(&mut value, "input_popups", Value::Array(input_popups));
                windows_changed |= update_field(&mut value, "buffer", buffer.unwrap_or(Value::Null));
                windows_changed |= update_field(&mut value, "tile_refusals", Value::Object(tile_refusals));
                windows_changed |= update_optional_field(&mut value, "x11_document_root",
                    window.x11_surface().map(|_| json!(self.x11_document_window_key(window).is_some())));
                windows_changed |= update_optional_field(&mut value, "explicit_srgb",
                    surface.as_deref().is_some_and(crate::color_management::explicit_srgb).then(|| json!(true)));
                let menu = match window.x11_surface() {
                    Some(x11) if has_x11_owner => crate::gtk_shell::x11_menu_export(x11),
                    Some(_) => None,
                    None => surface.as_deref().and_then(crate::gtk_shell::menu_export),
                };
                windows_changed |= update_optional_field(&mut value, "gtk_menu", menu.map(|menu| json!(menu)));
                let qt_menu = match window.x11_surface() {
                    Some(x11) if has_x11_owner => crate::qt_appmenu::x11_menu_export(x11),
                    Some(_) => None,
                    None => surface.as_deref().and_then(crate::qt_appmenu::menu_export),
                };
                windows_changed |= update_optional_field(&mut value, "dbus_menu", qt_menu.map(|menu| json!(menu)));
                Some(value)
            })
            .collect();
        windows_changed |= old_windows.len() != 0;
        self.applications.refresh(&windows);
        self.refresh_overview_after_applications();
        self.prune_grouped_work();
        for window in &mut windows {
            let application = json!(window["id"]
                .as_u64()
                .and_then(|id| self.applications.application_for(id)));
            windows_changed |= update_field(window, "application", application);
        }
        self.refresh_switcher(&windows);
        let outputs: Vec<_> = self
            .space
            .outputs()
            .filter_map(|output| {
                let geometry = self.space.output_geometry(output)?;
                Some(
                    json!({"name":output.name(), "x":geometry.loc.x, "y":geometry.loc.y,
                "primary":self.space.outputs().next() == Some(output),
                "width":geometry.size.w, "height":geometry.size.h,
                "scale":output.current_scale().fractional_scale(),
                "rotation":output.current_transform().invert().degrees(),
                "virtual_scale_editable":self.can_configure_virtual_scale(output),
                "physical_width":output.current_mode().map(|mode| mode.size.w),
                "physical_height":output.current_mode().map(|mode| mode.size.h),
                "refresh_millihz":output.current_mode().map(|mode| mode.refresh),
                "color_encoding":crate::color_management::ENCODING,
                "work_area":self.output_work_area(output).map(|r| json!({"x":r.loc.x,"y":r.loc.y,"width":r.size.w,"height":r.size.h})),
                "configuration_id":self.output_applied_serial,
                "presented_configuration_id":self.output_presented_serial,
                "pending_configuration_id":self.pending_output.map(|request| request.serial),
                "max_physical_size":[self.output_max_size.0,self.output_max_size.1]}),
                )
            })
            .collect();
        let output_canvas = if self.virtual_secondary.is_some() && !outputs.is_empty() {
            let primary = &outputs[0];
            self.host_canvas_size().map(|size| {
                let scale = primary["scale"].as_f64().unwrap_or(1.0);
                json!({
                    "width": (f64::from(size.w) / scale).ceil() as i32,
                    "height": (f64::from(size.h) / scale).ceil() as i32,
                    "physical_width": size.w,
                    "physical_height": size.h,
                    "min_width": crate::winit::MIN_DUAL_CANVAS_WIDTH,
                    "scale": scale,
                    "configuration_id": self.output_applied_serial,
                    "presented_configuration_id": self.output_presented_serial,
                    "max_physical_size": primary["max_physical_size"],
                })
            })
        } else {
            None
        };
        let mut workspace_model = self.workspaces.model(outputs.len() > 1);
        workspace_model["overview_revision"] = json!(self.overview_revision().to_string());
        if workspace_model["last_window"]
            .as_str()
            .and_then(|id| id.parse::<u64>().ok())
            .is_some_and(|id| {
                !self
                    .window_ids
                    .iter()
                    .any(|(window, n)| *n == id && self.popup_return_target_valid(window))
            })
        {
            workspace_model["last_window"] = Value::Null;
        }
        let mut model = json!({"applications":self.applications.model, "switcher":self.switcher, "shell_connected":self.shell_pid.is_some(), "xwayland_display":self.xdisplay,
            "session_lock_available":self.session_lock_available(),
            "screencast_generation": self.screencast.active_generation().map(|generation| generation.to_string()),
            "screencast_window": self.screencast.sharing_window(),
            "virtual_secondary_connected":self.virtual_secondary.as_ref().map(crate::winit::VirtualSecondary::connected),
            "x11_startup_feedback":self.external_startups.feedback(),
            "dock_auto_hide":self.dock_auto_hide,
            "menu_bar_auto_hide":self.menu_bar_auto_hide.name(),
            "hot_corners":self.hot_corners.bindings,
            "wallpaper_click":self.wallpaper_click.mode,
            "title_bar_double_click":self.title_bar_double_click,
            "tile_margins":self.tile_margins,
            "tile_by_dragging":self.tile_by_dragging,
            "fill_by_dragging":self.fill_by_dragging,
            "tile_with_alt":self.tile_with_alt,
            "dock_size":self.dock_size.name(),
            "dock_items":self.dock_items,
            "dock_icon_pitch":self.dock_size.icon_pitch(),
            "dock_bottom_thickness":self.bottom_dock_thickness(),
            "dock_bottom_edge_inset":crate::dock_visibility::BOTTOM_EDGE_INSET,
            "switcher_output":self.switcher_output().map(|output| output.name()),
            "dock_position":self.dock_edge.name(),
            "input_method_pid":self.input_method_pid.load(std::sync::atomic::Ordering::Relaxed),
            "input_method_connected":self.input_method_connected,
            "input_method_keyboard_grabbed":self.seat.input_method().keyboard_grabbed()
        });
        // These builders already return JSON. Move their trees directly instead
        // of recursively serializing every field again on each dispatch.
        model["window_placement_storage"] = self.window_placements.model();
        model["scrolling"] = self.scrolling.model();
        model["display_profile"] = self.display_profile.model();
        model["display_preview"] = self.output_preview_model();
        model["launch_intents"] = self.launch_intents.snapshot();
        model["window_owners"] = self.window_owners.snapshot();
        model["dock_keyboard"] = self.dock_keyboard_snapshot();
        model["tile_preview"] = self.tile_preview_model().unwrap_or(Value::Null);
        model["dock_thumbnail"] = self.dock_thumbnail_model();
        model["minimized_dock_previews"] = Value::Array(self.minimized_dock_preview_model());
        model["dock_folder_drop"] = self.dock_folder_model();
        model["keyboard_layout"] = self.keyboard_layout_model();
        model["shortcuts"] = self.shortcuts.model();
        // A relayout can leave the client with an obsolete local hover position.
        // Only publish the hit boundary, never the pointer coordinates.
        let over_dock = self.cursor.inside
            && self.seat.get_pointer().is_some_and(|pointer| {
                self.window_under(pointer.current_location())
                    .is_some_and(|(window, _)| self.is_dock(window))
            });
        model["pointer_over_dock"] = Value::Bool(over_dock);
        // Transfer the existing JSON trees into the snapshot. Passing them
        // through json! would serialize each window and output a second time.
        model["windows"] = Value::Array(windows);
        model["dock_fits_side_items"] = Value::Bool(true);
        model["dock_side_grows"] = Value::Bool(true);
        model["dock_fits_unpinned"] = Value::Bool(true);
        model["dock_reserves_first_app"] = Value::Bool(true);
        model["minimized_window_order"] = json!(self
            .minimized_windows
            .keys()
            .filter_map(|window| self.window_ids.get(window))
            .collect::<Vec<_>>());
        model["outputs"] = Value::Array(outputs);
        model["workspaces"] = workspace_model;
        model["output_canvas"] = output_canvas.unwrap_or(Value::Null);
        if let Some(overview) = self.overview_summary(model["windows"].as_array().unwrap()) {
            model["overview"] = overview;
        }
        if self.grouped_work.enabled {
            model["grouped_work"] = self.grouped_work_model(model["windows"].as_array().unwrap());
        }
        if self.screen_keyboard.enabled() {
            model["screen_keyboard"] = self.screen_keyboard_model();
        }
        if self.switcher.active {
            let size = json_bytes(&model);
            if size > SWITCHER_MODEL_BUDGET {
                let preview = &model["switcher"];
                let other_bytes = size - json_bytes(preview);
                let entries = &preview["entries"];
                let selected_bytes = entries
                    .as_array()
                    .and_then(|entries| {
                        entries
                            .iter()
                            .find(|entry| entry["id"] == preview["selected"])
                    })
                    .map_or(0, json_bytes);
                let minimum = size - json_bytes(entries) + selected_bytes + 2; // array delimiters
                let budget = if minimum <= SWITCHER_MODEL_BUDGET {
                    SWITCHER_MODEL_BUDGET
                } else {
                    // A complete preview is still useful when the desktop
                    // already requires a streamed snapshot. Limit its extra
                    // bytes independent of the size of the full window list.
                    (other_bytes + MAX_QUEUE).min(MAX_SNAPSHOT - 1024)
                };
                while self.switcher.active && other_bytes + json_bytes(&model["switcher"]) > budget
                {
                    if let Some(index) = self
                        .switcher
                        .entries
                        .iter()
                        .rposition(|entry| Some(entry.id) != self.switcher.selected)
                    {
                        self.switcher.entries.remove(index);
                        self.switcher.truncated = true;
                    } else {
                        self.cancel_switcher();
                    }
                    model["switcher"] = json!(self.switcher);
                }
            }
        }
        // Both values have a null window slot during the outer comparison.
        // The window list was compared field by field while updating it.
        let windows = model["windows"].take();
        let changed = windows_changed || *previous != model;
        model["windows"] = windows;
        *previous = model;
        changed
    }
}
