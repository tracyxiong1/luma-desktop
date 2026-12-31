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

use serde_json::{json, Value};
use smithay::reexports::calloop::{
    generic::Generic, Interest, LoopHandle, Mode, PostAction, RegistrationToken,
};
use smithay::{
    backend::renderer::{buffer_dimensions, utils::with_renderer_surface_state},
    desktop::Window,
    reexports::wayland_server::Resource,
    wayland::{compositor::with_states, seat::WaylandFocus, shell::xdg::XdgToplevelSurfaceData},
};

use crate::{
    dock_visibility::DockOutputLayout, focus::KeyboardFocus, shell_gestures::GestureKind,
    shell_panel::ShellPanel, Luma,
};
use smithay::wayland::input_method::InputMethodSeat;

#[cfg(test)]
mod contract_tests;
mod diagnostics;
mod frame_audio;
mod protocol;
mod window_fields;
use window_fields::{Decimal, WindowFields};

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
mod switcher_budget;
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

fn update_window_text(model: &mut Value, app_id: &str, title: &str) -> bool {
    let prefix_len = |key: &str, text: &str| {
        if text.len() <= 512 {
            return text.len();
        }
        // Reuse the UTF-8 boundary only for an exact, full-length prefix.
        // A shorter previous title may have been extended by the client.
        if let Some(previous) = model[key].as_str() {
            if (512..=4 * 512).contains(&previous.len())
                && text.starts_with(previous)
                && previous.chars().count() == 512
            {
                return previous.len();
            }
        }
        text.char_indices()
            .nth(512)
            .map_or(text.len(), |(end, _)| end)
    };
    let id = &app_id[..prefix_len("app_id", app_id)];
    let title = &title[..prefix_len("title", title)];
    let mut changed = update_field(
        model,
        "app_id_truncated",
        Value::Bool(id.len() < app_id.len()),
    );
    for (key, value) in [("app_id", id), ("title", title)] {
        if model[key].as_str() != Some(value) {
            model[key] = Value::String(value.to_owned());
            changed = true;
        }
    }
    changed
}

// Compare fixed-shape subobjects without first allocating a new JSON map
// and owned keys. A missing or stale shape must still replace the whole field.
fn update_record<const N: usize>(model: &mut Value, key: &str, fields: [(&str, Value); N]) -> bool {
    if let Some(previous) = model.get(key).and_then(Value::as_object) {
        if previous.len() == N && fields.iter().all(|(k, v)| previous.get(*k) == Some(v)) {
            return false;
        }
    }
    model[key] = Value::Object(fields.into_iter().map(|(k, v)| (k.to_owned(), v)).collect());
    true
}

fn update_optional_field(model: &mut Value, key: &str, value: Option<Value>) -> bool {
    match value {
        Some(value) => update_field(model, key, value),
        None => model.as_object_mut().unwrap().remove(key).is_some(),
    }
}

fn update_tile_refusals(
    window: &mut Value,
    refusal: impl Fn(crate::tiling::Tile) -> Option<&'static str>,
) -> bool {
    use crate::tiling::Tile;

    let entries = &mut window["tile_refusals"];
    let mut changed = false;
    for tile in Tile::ALL {
        changed |= update_field(entries, tile.name(), json!(refusal(tile)));
    }
    if changed {
        window["tile_left_refusal"] = window["tile_refusals"]["left"].clone();
        window["tile_right_refusal"] = window["tile_refusals"]["right"].clone();
    }
    changed
}

macro_rules! update_model_fields {
    ($model:ident, $changed:ident, {$($key:literal: $value:expr),* $(,)?}) => {
        $($changed |= update_field(&mut $model, $key, json!($value));)*
    };
}

struct SnapshotWire {
    header: Vec<u8>,
    body: Vec<u8>,
}

impl SnapshotWire {
    fn encode(epoch: &str, revision: u64, state: &Value) -> Option<Rc<Self>> {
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
        let snapshot = protocol::Snapshot::new(epoch, revision, state);
        serde_json::to_writer(&mut body, &snapshot).ok()?;
        let mut body = body.0;
        body.push(b'\n');
        let header = if body.len() > MAX_QUEUE {
            let mut bytes =
                serde_json::to_vec(&snapshot.header(body.len())).expect("serializable header");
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
    fn write(&self, stream: &mut UnixStream, suffix: &[u8]) -> io::Result<usize> {
        let header = &self.wire.header[self.sent.min(self.wire.header.len())..];
        let start = self.sent.saturating_sub(self.wire.header.len());
        let end = (start + MAX_QUEUE - header.len()).min(self.wire.body.len());
        let body = &self.wire.body[start..end];
        // Send queued replies with the tail instead of waiting for another
        // event-loop turn. Keep a single bounded write, even for a short tail.
        let room = MAX_QUEUE - header.len() - body.len();
        stream.write_vectored(&[
            IoSlice::new(header),
            IoSlice::new(body),
            IoSlice::new(&suffix[..room.min(suffix.len())]),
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
    fn new(id: u64, pid: i32, stream: UnixStream) -> Self {
        Self {
            id,
            stream,
            input_wake: None,
            pid,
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
        }
    }

    // The readiness callback never reads the socket. All framing, fairness
    // limits and authority checks stay in the normal bounded control pump.
    fn wake_on_request(&mut self, handle: &LoopHandle<'static, Luma>) {
        if self.input_wake.is_none() {
            self.input_wake = self.stream.try_clone().ok().and_then(|stream| {
                let source = Generic::new(stream, Interest::READ, Mode::Edge);
                handle
                    .insert_source(source, |_, _, _| Ok(PostAction::Continue))
                    .ok()
            });
        }
    }

    fn answer_snapshot(
        &mut self,
        request: &Value,
        revision: u64,
        wire: Option<&Rc<SnapshotWire>>,
        reply: &mut Value,
    ) {
        // Only a one-shot reader of the same epoch may acknowledge a complete
        // snapshot it already holds. Keep subscriptions and size errors intact.
        let subscribe = request["command"] == "subscribe";
        if !subscribe
            && self.snapshot_streams
            && self.subscribed_revision.is_none()
            && self.snapshot_write.is_none()
            && self.output.is_empty()
            && wire.is_some()
            && request["if_revision"].as_u64() == Some(revision)
        {
            reply["status"] = json!("accepted");
            reply["unchanged"] = json!(true);
            return;
        }
        match self.queue_snapshot(wire) {
            Ok(()) => {
                if subscribe || self.subscribed_revision.is_some() {
                    self.subscribed_revision = Some(revision);
                }
                reply["status"] = json!("accepted");
            }
            Err(reason) => reply["reason"] = json!(reason),
        }
    }

    fn publish_snapshot<'a>(
        &mut self,
        revision: u64,
        snapshot: impl FnOnce() -> Option<&'a Rc<SnapshotWire>>,
    ) {
        // Preserve queued frames, including partially written streams. Once
        // they drain, only the latest complete snapshot is needed.
        if self.wants_snapshot(revision) {
            // An oversized revision cannot be delivered to this subscriber.
            // Skip it once, keeping the connection for the next revision.
            // Explicit requests always receive the error via answer_snapshot.
            let _ = self.queue_snapshot(snapshot());
            self.subscribed_revision = Some(revision);
        }
    }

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
        if !self.authenticated && self.connected.elapsed() > Duration::from_secs(2) {
            self.closed = true;
        }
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

    // Ask for another bounded turn only if the last write made progress
    // and left work. A stalled reader must never keep the loop awake.
    fn flush(&mut self) -> bool {
        let prefix = self
            .snapshot_write
            .as_ref()
            .map_or(self.output.len(), |stream| stream.prefix);
        let written = if prefix > 0 {
            self.stream.write(&self.output[..prefix])
        } else if let Some(snapshot) = &self.snapshot_write {
            snapshot.write(&mut self.stream, &self.output)
        } else {
            return false;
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
                    let remaining =
                        snapshot.wire.header.len() + snapshot.wire.body.len() - snapshot.sent;
                    if size < remaining {
                        snapshot.sent += size;
                    } else {
                        self.output.drain(..size - remaining);
                        self.snapshot_write = None;
                    }
                }
                return self.snapshot_write.is_some() || !self.output.is_empty();
            }
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {}
            Err(_) => self.closed = true,
        }
        false
    }
}

#[cfg(test)]
mod tests;

#[derive(Debug, PartialEq)]
enum AfterIo {
    Idle,
    Publish,
    Refresh,
}

impl AfterIo {
    fn observe(&mut self, command: &str, reply: &Value) {
        // Decide after authorization and execution. Never downgrade an earlier
        // change, including one from a different connection in this turn.
        if *self == Self::Refresh {
            return;
        }
        *self = if matches!(
            command,
            "snapshot"
                | "usage_foreground"
                | "remote_input_status"
                | "remote_keyboard_layout_status"
        ) && reply["status"] == "accepted"
        {
            Self::Publish
        } else {
            Self::Refresh
        };
    }
}

pub struct Control {
    listener: UnixListener,
    token: String,
    diagnostics: bool,
    peers: Vec<Peer>,
    next_peer_id: u64,
    recent_audio: Option<(u64, Instant)>,
    epoch: String,
    revision: u64,
    model: Value,
    applications_revision: Option<u64>,
    window_fields: Vec<WindowFields>,
    snapshot: OnceCell<Option<Rc<SnapshotWire>>>,
}

impl Control {
    pub(crate) fn revision(&self) -> u64 {
        self.revision
    }

    pub fn new(
        wake: Option<&LoopHandle<'static, Luma>>,
    ) -> Result<Self, Box<dyn std::error::Error>> {
        let path = std::path::PathBuf::from(std::env::var("XDG_RUNTIME_DIR")?).join("control.sock");
        let token = std::env::var("LUMA_CONTROL_TOKEN")?;
        if token.len() < 32 {
            return Err("LUMA_CONTROL_TOKEN must contain at least 32 characters".into());
        }
        let listener = UnixListener::bind(&path)?;
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))?;
        listener.set_nonblocking(true)?;
        if let Some(handle) = wake {
            // An idle headless loop may have a long heartbeat. Wake on a new
            // connection, leaving accept and authentication in the bounded pump.
            let source = Generic::new(listener.try_clone()?, Interest::READ, Mode::Edge);
            handle.insert_source(source, |_, _, _| Ok(PostAction::Continue))?;
        }
        Ok(Self {
            listener,
            token,
            diagnostics: std::env::var("LUMA_CONTROL_DIAGNOSTICS").as_deref() != Ok("0"),
            peers: Vec::new(),
            next_peer_id: 1,
            recent_audio: None,
            epoch: format!(
                "{}-{}",
                std::process::id(),
                SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos()
            ),
            revision: 0,
            model: Value::Null,
            applications_revision: None,
            window_fields: Vec::new(),
            snapshot: OnceCell::new(),
        })
    }

    fn refresh(&mut self, state: &mut Luma) -> bool {
        let changed = state.update_control_model(
            &mut self.model,
            &mut self.applications_revision,
            &mut self.window_fields,
        );
        if changed {
            self.revision += 1;
            self.snapshot.take();
        }
        self.publish(state.session_locked());
        changed
    }

    fn publish(&mut self, locked: bool) {
        for peer in &mut self.peers {
            if !peer.closed
                && peer
                    .subscribed_lock
                    .is_some_and(|previous| previous != locked)
            {
                peer.queue(&json!({"event":"session_lock", "epoch":self.epoch, "locked":locked}));
                peer.subscribed_lock = Some(locked);
            }
            peer.publish_snapshot(self.revision, || {
                self.snapshot
                    .get_or_init(|| SnapshotWire::encode(&self.epoch, self.revision, &self.model))
                    .as_ref()
            });
        }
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
                    self.peers.push(Peer::new(
                        self.next_peer_id,
                        credentials.pid.as_raw_nonzero().get(),
                        stream,
                    ));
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
        let mut after_io = if self.refresh(state) {
            AfterIo::Refresh
        } else {
            AfterIo::Idle
        };
        let mut continue_output = false;
        let dock_toggle = state.system_keys.dock_toggle.take().filter(|owner| {
            !state.session_locked() && state.shell_identity.current() == Some(*owner)
        });
        for peer in &mut self.peers {
            if let Some(owner) = dock_toggle.filter(|owner| peer.shell && owner.peer_id == peer.id)
            {
                peer.queue(&json!({
                    "event":"toggle_dock_auto_hide", "epoch":self.epoch,
                    "shell_generation":owner.generation,
                }));
            }
            for request in peer.read() {
                if peer.closed {
                    break;
                }
                let mut reply = protocol::reply(&request, &self.epoch, self.revision);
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
                            | "remote_files"
                            | "remote_text_input"
                            | "remote_video"
                            | "remote_window_action"
                            | "remote_seat_input"
                    ) {
                    state
                        .remote_input
                        .authorize_owner(peer.id, peer.pid, &request)
                } else {
                    Ok(())
                };
                if !peer.authenticated {
                    if let Some(hello) = protocol::Hello::authenticate(&request, &self.token) {
                        peer.authenticated = true;
                        peer.snapshot_streams = hello.snapshot_streams;
                        if !hello.periodic_poll {
                            peer.wake_on_request(&state.loop_handle);
                        }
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
                        "remote_window_action" => {
                            match state.remote_window_action(&request["intent"], self.revision) {
                                Ok(()) => reply["status"] = json!("accepted"),
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                        }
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
                            if command == "remote_input_acquire" {
                                // A delayed timer tick must not let a late grant cancel a due lock.
                                state.check_remote_leave_lock();
                                state.remote_input.check_capture_lock(
                                    state.session_lock.generation,
                                    state.session_locked(),
                                );
                            }
                            let (result, effect) = state
                                .remote_input
                                .command(peer.id, peer.pid, command, &request);
                            state.apply_remote_input_effect(effect);
                            if result.is_ok()
                                && command == "remote_input_begin_retire"
                                && request["handoff"] == true
                            {
                                state.session_lock.leave.handoff();
                            }
                            if result.is_ok()
                                && command == "register_remote_owner"
                                && state.remote_input.uses_control_events()
                            {
                                peer.wake_on_request(&state.loop_handle);
                            }
                            match result {
                                Ok(()) => reply["status"] = json!("accepted"),
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                            reply["remote_input"] = state.remote_input.snapshot();
                            if state.session_lock.leave.pending() {
                                reply["remote_input"]["lock_pending"] = json!(true);
                            }
                            // The browser can reach the gateway before there is a
                            // Shell to present desktop shortcuts. Keep this hint
                            // separate from lease admission and recovery.
                            if state.shell_identity.awaiting_first_registration() {
                                reply["remote_input"]["shell_starting"] = json!(true);
                            }
                        }
                        "subscribe" | "snapshot" => {
                            let wire = self.snapshot.get_or_init(|| {
                                SnapshotWire::encode(&self.epoch, self.revision, &self.model)
                            });
                            peer.answer_snapshot(
                                &request,
                                self.revision,
                                wire.as_ref(),
                                &mut reply,
                            );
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
                        "remote_audio" => {
                            let unlocked =
                                (!state.session_locked()).then_some(state.session_lock.generation);
                            match peer.audio_generation(
                                &request,
                                &self.epoch,
                                &state.remote_input,
                                unlocked,
                            ) {
                                Ok(generation) => {
                                    self.recent_audio = Some((peer.id, Instant::now()));
                                    reply["status"] = json!("accepted");
                                    reply["lock_generation"] = json!(generation);
                                }
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                        }
                        "remote_files" | "remote_video" => {
                            let kind = command.trim_start_matches("remote_");
                            if !state.remote_input.enabled() {
                                reply["reason"] = json!(format!("{kind}_disabled"));
                            } else if state.session_locked() {
                                reply["reason"] = json!(format!("{kind}_locked"));
                            } else {
                                reply["status"] = json!("accepted");
                                reply["lock_generation"] = json!(state.session_lock.generation);
                                if command == "remote_files" {
                                    if request["begin_reveal"] == true
                                        && request["lock_generation"]
                                            == state.session_lock.generation
                                    {
                                        reply["reveal_choice"] = json!(state.begin_inbox_reveal());
                                    } else if let Some(choice) = request.get("reveal_choice") {
                                        reply["focused"] = json!(state.inbox_reveal_focused(
                                            choice,
                                            request["cancel_reveal"] == true
                                        ));
                                    }
                                } else {
                                    reply["configuration_id"] = json!(state.output_applied_serial);
                                    // Label a shared preview without copying application-provided
                                    // titles, document paths or the complete window model.
                                    if request["foreground"] == true {
                                        if let Some(window) = state.active_window.as_ref() {
                                            reply["foreground"] = json!({
                                                "id": state.window_ids.get(window),
                                                "desktop": state.trusted_root_desktop(window),
                                            });
                                        }
                                    }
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
                        "dock_window_menu"
                        | "dock_launcher"
                        | "dock_workspace_menu"
                        | "panel_search" => {
                            match state.identify_panel_popup(peer.id, peer.pid, &request, command) {
                                Ok(()) => reply["status"] = json!("accepted"),
                                Err(reason) => reply["reason"] = json!(reason),
                            }
                        }
                        "dock_folder_reserve"
                        | "dock_folder_deliver"
                        | "dock_trash_accept"
                        | "dock_x11_reject" => {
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
                        | "worker_confirm_service_activation"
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
                        "runtime_status" | "metrics" => {
                            reply["session_lock_generation"] = json!(state.session_lock.generation);
                            protocol::RuntimeStatus::read(state).write(
                                &mut reply,
                                command,
                                self.diagnostics,
                                |reply| diagnostics::append(state, reply),
                            );
                        }
                        "trace_frames" => {
                            if !self.diagnostics {
                                reply["reason"] = json!("diagnostics_disabled");
                            } else if let Some(enabled) = request["enabled"].as_bool() {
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
                after_io.observe(command, &reply);
                peer.queue(&reply);
            }
            continue_output |= peer.flush() && !peer.closed;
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
                after_io = AfterIo::Refresh;
            }
            !peer.closed
        });
        // A read-only turn can drain a stalled subscriber. Offer its latest
        // snapshot and lock notification without rebuilding a stable model.
        match after_io {
            AfterIo::Refresh => {
                self.refresh(state);
            }
            AfterIo::Publish => self.publish(state.session_locked()),
            AfterIo::Idle => {}
        }
        if continue_output {
            state.loop_signal.wakeup();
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
            let same_dock = old.primary == layout.primary
                && old.geometry.loc == geometry.loc
                && old.transform == layout.transform
                && old.size == layout.size
                && old.edge == layout.edge
                && self.pressed_pointer_buttons.is_empty();
            let idle_keyboard = pressed_keys.as_ref().is_some_and(|keys| keys.is_empty());
            let preserve = same_dock
                && old.scale == layout.scale
                && (typing || held_confirmation.is_some() || idle_keyboard)
                && self
                    .dock_resize_popup_root(old.single || layout.single, held_confirmation)
                    .is_some_and(|root| {
                        shells.iter().any(|window| {
                            self.is_dock(window) && window.wl_surface().as_deref() == Some(root)
                        })
                    });
            // A new window can grow the Dock briefly before grouping with its
            // application. Keep an existing hover only if the stationary
            // pointer still hits the resized strip. Never preserve a press.
            let hover = (width_only
                && self.dock_pointer_revealed
                && self.cursor.inside
                && self.pressed_pointer_buttons.is_empty()
                && self.remote_input.allows_input()
                && self.primary_fullscreen_window().is_none())
            .then(|| self.seat.get_pointer())
            .flatten()
            .map(|pointer| pointer.current_location());
            self.update_dock_reveal(hover);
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
                if same_dock
                    && old.scale != layout.scale
                    && old.single == layout.single
                    && (idle_keyboard || matches!(held_confirmation, Some(28 | 96)))
                {
                    // Retire the focused menu before iterating the remaining popups.
                    self.dismiss_scaled_dock_menu(held_confirmation);
                }
                for window in &shells {
                    if self.is_dock(window) {
                        self.cancel_window_interactions(window);
                    }
                }
            }
        }
        for window in shells {
            let Some(panel) = self.shell_panel(&window) else {
                continue;
            };
            let dock = (panel == ShellPanel::Dock).then(|| self.dock_bounds(geometry));
            let bar = panel == ShellPanel::MenuBar;
            let content = panel.content_dialog();
            let overview = panel == ShellPanel::Overview;
            let work_rail = panel == ShellPanel::WorkRailStatus;
            let preview = panel == ShellPanel::SwitcherPreview;
            let notification = panel == ShellPanel::Notification;
            let sharing = panel == ShellPanel::ScreenSharing;
            let keyboard = panel == ShellPanel::ScreenKeyboard;
            let background = panel.background();
            let geometry = if preview {
                self.switcher_output()
                    .and_then(|output| self.space.output_geometry(output))
                    .unwrap_or(geometry)
            } else if sharing {
                self.screencast.shared_geometry().unwrap_or(geometry)
            } else if panel == ShellPanel::Wallpaper {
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
        self.update_control_model(&mut model, &mut None, &mut Vec::new());
        model
    }

    fn update_control_model(
        &mut self,
        previous: &mut Value,
        applications_revision: &mut Option<u64>,
        window_fields: &mut Vec<WindowFields>,
    ) -> bool {
        // Reuse the fields at each list position. A reordered or replaced
        // window updates the same fields, including its identity.
        let mut old_windows = match previous.get_mut("windows").map(Value::take) {
            Some(Value::Array(windows)) => windows,
            _ => Vec::new(),
        }
        .into_iter();
        // The stacking order cannot change during this snapshot. Resolve
        // fullscreen occlusion once per output, never across control turns.
        let fullscreen_by_output: Vec<_> = self
            .space
            .outputs()
            .map(|output| (output, self.foreground_fullscreen_on(output)))
            .collect();
        let mut windows_changed = false;
        let mut row_index = 0;
        let mut windows: Vec<_> = self
            .space
            .elements()
            .chain(self.window_store.unmapped_windows())
            .chain(self.minimized_windows.keys())
            .chain(self.window_store.restoring_windows())
            .filter_map(|window| {
                let surface = window.wl_surface();
                let id = self.window_ids.get(window)?;
                let location = self.space.element_location(window)
                    .or_else(|| self.window_store.unmapped(window).copied())
                    .or_else(|| self.minimized_windows.get(window).copied())
                    .or_else(|| self.window_store.restoring(window).copied())?;
            let geometry = window.geometry();
            let buffer = surface.as_ref().and_then(|surface| with_renderer_surface_state(surface, |state| {
                let size = state.buffer().and_then(|buffer| buffer_dimensions(buffer));
                [("width", json!(size.map(|s| s.w))), ("height", json!(size.map(|s| s.h))),
                 ("scale", json!(state.buffer_scale()))]
            }));
            let mut popup_count = 0;
            let input_popups: Vec<_> = surface.iter().flat_map(|surface| smithay::desktop::PopupManager::popups_for_surface(surface))
                .filter_map(|(popup, offset)| {
                    popup_count += 1;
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
                let mut row = |app_id: &str, title: &str| {
                    let mut value = old_windows.next().unwrap_or_else(|| json!({}));
                    windows_changed |= update_window_text(&mut value, app_id, title);
                    value
                };
                let mut value = if let Some(x11) = window.x11_surface() {
                    row(&x11.class(), &x11.title())
                } else { with_states(surface.as_ref()?, |states| {
                    let attributes = states
                        .data_map
                        .get::<XdgToplevelSurfaceData>()
                        .unwrap()
                        .lock()
                        .unwrap();
                    row(
                        attributes.app_id.as_deref().unwrap_or_default(),
                        attributes.title.as_deref().unwrap_or_default(),
                    )
                }) };
                use crate::placement_protocol::Control;
                let modal_target = self.modal_target(window);
                let controls = self.window_controls(window, modal_target != *window);
                let maximized_axes = controls.applied.axes;
                let maximized = maximized_axes == (true, true);
                let fullscreen = controls.applied.fullscreen;
                let requested_mode = controls.requested.map(|mode| json!({
                    "maximized_horizontal":mode.axes.0,
                    "maximized_vertical":mode.axes.1,
                    "fullscreen":mode.fullscreen,
                }));
                windows_changed |= update_tile_refusals(&mut value, self.tile_refusals(window));
                let (files_receiver_version, showing_trash) = self.files_window_receiver(window);
                let visible = fullscreen_by_output.iter().any(|(output, fullscreen)| {
                    self.window_is_presented_on(window, output, fullscreen.as_ref())
                });
                // This row already resolved presentation and modality for the
                // current scene. Commands always get their own fresh checks.
                let blocked_by = (modal_target != *window).then(|| self.window_ids.get(&modal_target)).flatten();
                let can_tile = self.can_tile_with(window, || visible, || modal_target);
                let can_center = self.can_center_with_tiling(window, can_tile);
                let presentation = visible.then(|| self.presentation_fit(window)).flatten().map(|fit| {
                    let origin = fit.project(location.to_f64());
                    json!({"x":origin.x, "y":origin.y, "scale":fit.scale,
                           "width":f64::from(geometry.size.w) * fit.scale,
                           "height":f64::from(geometry.size.h) * fit.scale})
                });
                let panel = self.shell_panel(window);
                if self.ssd_enabled {
                    let height = crate::xdg_decoration::frame_rect(self, window).map_or(0, |r| r.size.h);
                    update_model_fields!(value, windows_changed, {"ssd_height":height});
                }
                let role = match panel {
                    Some(panel) => panel.role(),
                    None if window.x11_surface().is_some_and(|x| x.is_override_redirect()) => "popup",
                    None => "application",
                };
                let fields = WindowFields {
                    id: *id,
                    pid: self.window_pid(window),
                    role,
                    shell_panel: panel.map(ShellPanel::name),
                    backend: if window.x11_surface().is_some() {
                        "x11"
                    } else {
                        "wayland"
                    },
                    parent: self
                        .window_store
                        .parent(window)
                        .and_then(|p| self.window_ids.get(p))
                        .copied(),
                    modal_hint: self.modal_hint(window),
                    blocked_by: blocked_by.copied(),
                    x: location.x,
                    y: location.y,
                    width: geometry.size.w,
                    height: geometry.size.h,
                    popup_count,
                    x11_id: window.x11_surface().map(|x| x.window_id()),
                    client_generation: self.launch_window_client_generation(window).map(Decimal),
                    window_generation: Decimal(*id),
                    launch_instance_generation: self.launch_window_instance(window).map(Decimal),
                    xwayland_generation: window
                        .x11_surface()
                        .map(|_| Decimal(self.xwayland_generation)),
                    mapped: self.mapped_windows.contains(window),
                    minimized: self.minimized_windows.contains_key(window),
                    restoring: self.window_store.restoring(window).is_some(),
                    visible,
                    workspace: self.window_workspace(window).map(Decimal),
                    maximized,
                    maximized_horizontal: maximized_axes.0,
                    maximized_vertical: maximized_axes.1,
                    fullscreen,
                    tile: self.window_tile(window).map(|tile| tile.name()),
                    can_tile,
                    can_center,
                    arrange_output: if can_center {
                        self.window_output(window).map(|output| output.name())
                    } else {
                        None
                    },
                    can_move_to_other_display: self.other_display(window).is_some(),
                    can_close: self.can_request_window_close(window),
                    can_open_files_window: files_receiver_version >= 2,
                    can_open_files_trash: files_receiver_version >= 3,
                    showing_trash,
                    can_minimize: controls.available.contains(Control::Minimize),
                    can_maximize: controls.available.contains(Control::Maximize),
                    can_unmaximize: controls.available.contains(Control::Unmaximize),
                    can_fullscreen: controls.available.contains(Control::Fullscreen),
                    can_unfullscreen: controls.available.contains(Control::Unfullscreen),
                    layout_pending: controls.pending,
                    active: self.active_window.as_ref() == Some(window),
                };
                windows_changed |= fields.update(window_fields, row_index, &mut value);
                row_index += 1;
                windows_changed |= update_record(&mut value, "geometry_offset",
                    [("x", json!(geometry.loc.x)), ("y", json!(geometry.loc.y))]);
                windows_changed |= update_optional_field(&mut value, "presentation", presentation);
                windows_changed |= update_optional_field(&mut value, "requested_mode", requested_mode);
                let x11_owner = self.window_owners.window_snapshot(window);
                let has_x11_owner = x11_owner.is_object();
                windows_changed |= update_field(&mut value, "x11_owner", x11_owner);
                windows_changed |= update_field(&mut value, "input_popups", Value::Array(input_popups));
                windows_changed |= match buffer {
                    Some(fields) => update_record(&mut value, "buffer", fields),
                    None => update_field(&mut value, "buffer", Value::Null),
                };
                windows_changed |= update_optional_field(&mut value, "x11_document_root",
                    window.x11_surface().map(|_| json!(self.x11_document_window_key(window).is_some())));
                windows_changed |= update_optional_field(&mut value, "explicit_srgb",
                    surface.as_deref().is_some_and(crate::color_management::explicit_srgb).then_some(Value::Bool(true)));
                let gtk = match window.x11_surface() {
                    Some(x11) if has_x11_owner => crate::gtk_shell::BusProperties {
                        menu: crate::gtk_shell::x11_menu_export(x11),
                        ..Default::default()
                    },
                    Some(_) => Default::default(),
                    None => surface.as_deref().map(crate::gtk_shell::bus_properties).unwrap_or_default(),
                };
                windows_changed |= update_optional_field(&mut value, "gtk_menu", gtk.menu.map(|menu| json!(menu)));
                windows_changed |= update_optional_field(&mut value, "gtk_application", gtk.application.map(|app| json!(app)));
                let qt_menu = match window.x11_surface() {
                    Some(x11) if has_x11_owner => crate::qt_appmenu::x11_menu_export(x11),
                    Some(_) => None,
                    None => surface.as_deref().and_then(crate::qt_appmenu::menu_export),
                };
                windows_changed |= update_optional_field(&mut value, "dbus_menu", qt_menu.map(|menu| json!(menu)));
                Some(value)
            })
            .collect();
        window_fields.truncate(row_index);
        windows_changed |= old_windows.len() != 0;
        let mut applications = previous
            .get_mut("applications")
            .map(Value::take)
            .unwrap_or_default();
        let applications_changed = self.applications.update_snapshot(
            &windows,
            windows_changed,
            applications_revision,
            &mut applications,
        );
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
                    "min_width": crate::output::MIN_DUAL_CANVAS_WIDTH,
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
        let mut model = previous.take();
        let mut changed = windows_changed || applications_changed;
        let old_switcher = model["switcher"].take();
        model["switcher"] = json!(self.switcher);
        update_model_fields!(model, changed, {"shell_connected":self.shell_pid.is_some(), "xwayland_display":self.xdisplay,
            "session_lock_available":self.session_lock_available(),
            "screencast_generation": self.screencast.active_generation().map(|generation| generation.to_string()),
            "screencast_window": self.screencast.sharing_window(),
            "virtual_secondary_connected":self.virtual_secondary.as_ref().map(crate::output::VirtualSecondary::connected),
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
        // Compare finished JSON subtrees directly, without allocating the
        // top-level keys again on every dispatch.
        changed |= update_field(
            &mut model,
            "window_placement_storage",
            self.window_placements.model(),
        );
        changed |= update_field(&mut model, "scrolling", self.scrolling.model());
        changed |= update_field(&mut model, "display_profile", self.display_profile.model());
        changed |= update_field(&mut model, "display_preview", self.output_preview_model());
        changed |= update_field(&mut model, "launch_intents", self.launch_intents.snapshot());
        changed |= update_field(&mut model, "window_owners", self.window_owners.snapshot());
        changed |= update_field(&mut model, "dock_keyboard", self.dock_keyboard_snapshot());
        changed |= update_field(
            &mut model,
            "tile_preview",
            self.tile_preview_model().unwrap_or(Value::Null),
        );
        changed |= update_field(&mut model, "dock_thumbnail", self.dock_thumbnail_model());
        changed |= update_field(
            &mut model,
            "minimized_dock_previews",
            Value::Array(self.minimized_dock_preview_model()),
        );
        changed |= update_field(&mut model, "dock_folder_drop", self.dock_folder_model());
        changed |= update_field(&mut model, "keyboard_layout", self.keyboard_layout_model());
        changed |= self.shortcuts.update_model(&mut model["shortcuts"]);
        // A relayout can leave the client with an obsolete local hover position.
        // Only publish the hit boundary, never the pointer coordinates.
        let over_dock = self.cursor.inside
            && self.seat.get_pointer().is_some_and(|pointer| {
                self.window_under(pointer.current_location())
                    .is_some_and(|(window, _)| self.is_dock(window))
            });
        changed |= update_field(&mut model, "pointer_over_dock", Value::Bool(over_dock));
        // The window and application lists already tracked their own changes.
        model["applications"] = applications;
        model["windows"] = Value::Array(windows);
        changed |= update_field(&mut model, "dock_fits_side_items", Value::Bool(true));
        changed |= update_field(&mut model, "dock_side_grows", Value::Bool(true));
        changed |= update_field(&mut model, "dock_fits_unpinned", Value::Bool(true));
        changed |= update_field(&mut model, "dock_reserves_first_app", Value::Bool(true));
        let minimized_order = json!(self
            .minimized_windows
            .keys()
            .filter_map(|window| self.window_ids.get(window))
            .collect::<Vec<_>>());
        changed |= update_field(&mut model, "minimized_window_order", minimized_order);
        changed |= update_field(&mut model, "outputs", Value::Array(outputs));
        changed |= update_field(&mut model, "workspaces", workspace_model);
        changed |= update_field(
            &mut model,
            "output_canvas",
            output_canvas.unwrap_or(Value::Null),
        );
        let windows = model["windows"].as_array().unwrap();
        let overview = self.overview_summary(windows);
        let grouped_work = self
            .grouped_work
            .enabled
            .then(|| self.grouped_work_model(windows));
        let keyboard = self
            .screen_keyboard
            .enabled()
            .then(|| self.screen_keyboard_model());
        changed |= update_optional_field(&mut model, "overview", overview);
        changed |= update_optional_field(&mut model, "grouped_work", grouped_work);
        changed |= update_optional_field(&mut model, "screen_keyboard", keyboard);
        if self.switcher.active && !switcher_budget::fit(&mut model) {
            self.cancel_switcher();
            model["switcher"] = json!(self.switcher);
        }
        // Compare only the final, possibly shortened switcher preview.
        changed |= old_switcher != model["switcher"];
        *previous = model;
        changed
    }
}
