//! The trusted locker receives a private Wayland connection from the compositor.
use std::{
    io,
    os::{
        fd::{AsRawFd, BorrowedFd, OwnedFd},
        unix::{
            net::{UnixDatagram, UnixStream},
            process::CommandExt,
        },
    },
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::Arc,
    time::{Duration, Instant},
};

use smithay::{
    backend::{
        input::{KeyState, Keycode},
        renderer::utils::with_renderer_surface_state,
    },
    desktop::Window,
    input::keyboard::FilterResult,
    output::Output,
    reexports::{
        wayland_protocols::ext::session_lock::v1::server::{
            ext_session_lock_manager_v1::ExtSessionLockManagerV1,
            ext_session_lock_surface_v1::ExtSessionLockSurfaceV1,
            ext_session_lock_v1::{Error, ExtSessionLockV1, Request},
        },
        wayland_server::{
            backend::{ClientId, DisconnectReason},
            delegate_dispatch, delegate_global_dispatch,
            protocol::{wl_output::WlOutput, wl_surface::WlSurface},
            Client, DataInit, Dispatch, DisplayHandle, Resource,
        },
    },
    utils::{Logical, Size, SERIAL_COUNTER},
    wayland::session_lock::{
        ExtLockSurfaceUserData, LockSurface, SessionLockHandler, SessionLockManagerGlobalData,
        SessionLockManagerState, SessionLockState, SessionLocker,
    },
};

use crate::{focus::KeyboardFocus, state::ClientState, Luma};

const LOCKER_RESTART_LIMIT: usize = 3;
const LOCKER_RESTART_WINDOW: Duration = Duration::from_secs(30);
const LOCKER_RESTART_DELAY: Duration = Duration::from_millis(250);
const LOCKER_START_TIMEOUT: Duration = Duration::from_secs(10);
const LOCKER_PROBE_INTERVAL: Duration = Duration::from_secs(1);
const LOCKER_PROBE_TIMEOUT: Duration = Duration::from_secs(5);

struct LockerDeadline {
    timeout: Duration,
    expires_at: Instant,
    observed_at: Instant,
    extended: bool,
}

impl LockerDeadline {
    fn new(now: Instant, timeout: Duration) -> Self {
        Self {
            timeout,
            expires_at: now + timeout,
            observed_at: now,
            extended: false,
        }
    }

    fn expired(&mut self, now: Instant) -> bool {
        if !self.extended && now.duration_since(self.observed_at) >= LOCKER_PROBE_INTERVAL {
            // Give the same locker an observed interval after Core was delayed.
            self.expires_at = now + self.timeout;
            self.extended = true;
        }
        self.observed_at = now;
        now >= self.expires_at
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn locker_deadline_extends_once_after_an_observation_gap() {
        let start = Instant::now();
        let mut deadline = LockerDeadline::new(start, LOCKER_PROBE_TIMEOUT);
        let resume = start + LOCKER_PROBE_TIMEOUT + Duration::from_secs(1);
        assert!(!deadline.expired(resume));
        let final_deadline = resume + LOCKER_PROBE_TIMEOUT;
        assert!(!deadline.expired(final_deadline - Duration::from_millis(1)));
        assert!(deadline.expired(final_deadline));
        assert!(deadline.expired(final_deadline + Duration::from_secs(2)));
    }
}

struct LockerWatchdog {
    startup: Option<LockerDeadline>,
    channel: Option<UnixDatagram>,
    probe: Option<LockerDeadline>,
    next_probe: Instant,
    sequence: u64,
}

impl LockerWatchdog {
    fn new(channel: Option<UnixDatagram>) -> Self {
        let now = Instant::now();
        Self {
            startup: Some(LockerDeadline::new(now, LOCKER_START_TIMEOUT)),
            channel,
            probe: None,
            next_probe: now,
            sequence: 0,
        }
    }

    fn failure(&mut self) -> Option<&'static str> {
        let now = Instant::now();
        if let Some(startup) = self.startup.as_mut() {
            return startup.expired(now).then_some("startup_timeout");
        }
        let channel = self.channel.as_ref()?;
        if let Some(probe) = self.probe.as_mut() {
            let mut response = [0; 8];
            if matches!(channel.recv(&mut response), Ok(8))
                && response == self.sequence.to_be_bytes()
            {
                self.probe = None;
                self.next_probe = now + LOCKER_PROBE_INTERVAL;
                return None;
            }
            return probe.expired(now).then_some("health_timeout");
        }
        if now >= self.next_probe {
            self.sequence += 1;
            let _ = channel.send(&self.sequence.to_be_bytes());
            self.probe = Some(LockerDeadline::new(now, LOCKER_PROBE_TIMEOUT));
        }
        None
    }
}

enum LockerRetry {
    Idle,
    WaitingFrame,
    Scheduled(Instant),
}

enum SleepProtection {
    Awake,
    WaitingForLogind,
    WaitingFrame { socket: OwnedFd, packet: [u8; 9] },
    Covered,
    Resuming,
}

pub(crate) struct SessionProtection {
    pub(crate) frame_hint: crate::logind_lock::FrameHint,
    pub(crate) generation: u64,
    manager: SessionLockManagerState,
    executable: Option<PathBuf>,
    child: Option<Child>,
    watchdog: Option<LockerWatchdog>,
    probe_locker: bool,
    connection: Option<ClientId>,
    active: bool,
    owner: Option<ExtSessionLockV1>,
    pending: Option<SessionLocker>,
    surfaces: Vec<(Output, LockSurface)>,
    restore_focus: Option<Window>,
    sleep: SleepProtection,
    retry: LockerRetry,
    restarts: Vec<Instant>,
}

impl SessionProtection {
    pub(crate) fn new(display: &DisplayHandle) -> Self {
        Self {
            frame_hint: Default::default(),
            generation: 1,
            manager: SessionLockManagerState::new::<Luma, _>(display, |client| {
                client
                    .get_data::<ClientState>()
                    .is_some_and(|state| state.locker)
            }),
            executable: std::env::var_os("LUMA_SESSION_LOCKER").map(PathBuf::from),
            child: None,
            watchdog: None,
            probe_locker: std::env::var_os("LUMA_BUILTIN_LOCKER_WATCHDOG").is_some(),
            connection: None,
            active: false,
            owner: None,
            pending: None,
            surfaces: Vec::new(),
            restore_focus: None,
            sleep: SleepProtection::Awake,
            retry: LockerRetry::Idle,
            restarts: Vec::new(),
        }
    }

    pub(crate) fn withdraw_focus(&mut self, window: &Window) {
        if self.restore_focus.as_ref() == Some(window) {
            self.restore_focus = None;
        }
    }
}

impl Drop for SessionProtection {
    fn drop(&mut self) {
        if let Some(child) = self.child.as_mut() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

fn configure(surface: &LockSurface, size: Size<i32, Logical>) {
    surface.with_pending_state(|state| state.size = Some((size.w as u32, size.h as u32).into()));
    surface.send_configure();
}

fn spawn(
    executable: &Path,
    socket: &UnixStream,
    health: Option<&UnixDatagram>,
) -> io::Result<Child> {
    let fd = socket.as_raw_fd();
    let health_fd = health.map(AsRawFd::as_raw_fd);
    let parent = rustix::process::getpid();
    let mut command = Command::new(executable);
    command.env_clear();
    for name in [
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LOGNAME",
        "LUMA_LOCK_ACCESSIBILITY_HELPER",
        "LUMA_LOCK_ACCESSIBILITY_BUS",
        "PATH",
        "USER",
        "XDG_CONFIG_HOME",
        "XDG_RUNTIME_DIR",
    ] {
        if let Some(value) = std::env::var_os(name) {
            command.env(name, value);
        }
    }
    command
        .env("WAYLAND_SOCKET", fd.to_string())
        .stdin(Stdio::null());
    if let Some(health_fd) = health_fd {
        command.env("LUMA_LOCK_HEALTH_FD", health_fd.to_string());
    }
    // SAFETY: after fork, make only async-signal-safe syscalls. The parent
    // retains close-on-exec and the locker must retire with its Core.
    unsafe {
        command.pre_exec(move || {
            rustix::process::set_parent_process_death_signal(Some(rustix::process::Signal::KILL))?;
            if rustix::process::getppid() != Some(parent) {
                return Err(io::Error::from_raw_os_error(
                    rustix::io::Errno::SRCH.raw_os_error(),
                ));
            }
            rustix::io::fcntl_setfd(BorrowedFd::borrow_raw(fd), rustix::io::FdFlags::empty())?;
            if let Some(health_fd) = health_fd {
                rustix::io::fcntl_setfd(
                    BorrowedFd::borrow_raw(health_fd),
                    rustix::io::FdFlags::empty(),
                )?;
            }
            Ok(())
        });
    }
    command.spawn()
}

impl Luma {
    pub(crate) fn session_lock_available(&self) -> bool {
        self.session_lock.executable.is_some()
    }

    pub(crate) fn session_locked(&self) -> bool {
        self.session_lock.active
    }

    pub(crate) fn wait_for_logind_in_recovery(&mut self) -> bool {
        if !self.session_lock_available() {
            return false;
        }
        self.session_lock.sleep = SleepProtection::WaitingForLogind;
        self.seal_session();
        true
    }

    pub(crate) fn start_session_lock(&mut self) -> bool {
        if !self.session_lock_available() {
            return false;
        }
        if self.session_locked() {
            return true;
        }
        self.seal_session();
        self.launch_session_locker();
        true
    }

    fn seal_session(&mut self) {
        // A disconnected seat already saved its focus before clearing the keyboard.
        let disconnected_focus = self.remote_return_target.take();
        self.session_lock.restore_focus = self.remote_focus_target().or(disconnected_focus);
        self.quarantine_seat(false);
        self.discard_clipboard_snapshot();
        self.cancel_clipboard_deliveries();
        self.session_lock.active = true;
        self.session_lock.restarts.clear();
        self.session_lock.generation = self.session_lock.generation.saturating_add(1);
        self.restore_output_preview();
        self.revoke_screenshot_on_lock();
        self.retire_screencast();
        self.dock_thumbnail = None;
        self.needs_redraw = true;
    }

    fn launch_session_locker(&mut self) {
        let Some(executable) = self.session_lock.executable.clone() else {
            return;
        };
        self.retire_locker_connection();
        if let Some(mut previous) = self.session_lock.child.take() {
            let _ = previous.kill();
            let _ = previous.wait();
        }
        let started = (|| {
            let (server, client) = UnixStream::pair()?;
            let (health, child_health) = if self.session_lock.probe_locker {
                let (parent, child) = UnixDatagram::pair()?;
                parent.set_nonblocking(true)?;
                child.set_nonblocking(true)?;
                (Some(parent), Some(child))
            } else {
                (None, None)
            };
            let mut child = spawn(&executable, &client, child_health.as_ref())?;
            let client_state = Arc::new(ClientState {
                locker: true,
                ..Default::default()
            });
            let connection = match self.display_handle.insert_client(server, client_state) {
                Ok(connection) => connection,
                Err(error) => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(error);
                }
            };
            self.session_lock.child = Some(child);
            self.session_lock.watchdog = Some(LockerWatchdog::new(health));
            self.session_lock.connection = Some(connection.id());
            Ok::<(), io::Error>(())
        })();
        if let Err(error) = started {
            tracing::warn!(%error, "Session remains locked after the locker could not start");
            self.retry_locker_after_frame();
        }
    }

    fn retire_locker_connection(&mut self) {
        self.session_lock.watchdog = None;
        if let Some(connection) = self.session_lock.connection.take() {
            self.display_handle
                .backend_handle()
                .kill_client(connection, DisconnectReason::ConnectionClosed);
        }
    }

    fn retry_locker_after_frame(&mut self) {
        let now = Instant::now();
        self.session_lock
            .restarts
            .retain(|started| now.duration_since(*started) < LOCKER_RESTART_WINDOW);
        if self.session_lock.restarts.len() < LOCKER_RESTART_LIMIT {
            self.session_lock.retry = LockerRetry::WaitingFrame;
            self.needs_redraw = true;
        }
    }

    pub(crate) fn locker_retry_available(&self) -> bool {
        self.session_locked()
            && matches!(self.session_lock.sleep, SleepProtection::Awake)
            && self.session_lock.child.is_none()
            && matches!(self.session_lock.retry, LockerRetry::Idle)
            && self.session_lock.restarts.len() >= LOCKER_RESTART_LIMIT
    }

    pub(crate) fn retry_session_locker(&mut self) {
        if self.locker_retry_available() {
            self.session_lock.restarts.clear();
            self.retry_locker_after_frame();
        }
    }

    pub(crate) fn prepare_session_sleep(&mut self, replies: OwnedFd, packet: [u8; 9]) {
        if !self.session_locked() {
            self.seal_session();
        } else {
            self.quarantine_seat(false);
        }
        self.session_lock.sleep = SleepProtection::WaitingFrame {
            socket: replies,
            packet,
        };
        self.session_lock.owner = None;
        self.session_lock.pending = None;
        self.session_lock.surfaces.clear();
        self.session_lock.retry = LockerRetry::Idle;
        self.retire_locker_connection();
        if let Some(child) = self.session_lock.child.as_mut() {
            let _ = child.kill();
        }
        self.needs_redraw = true;
    }

    pub(crate) fn resume_session_from_sleep(&mut self) {
        if matches!(
            self.session_lock.sleep,
            SleepProtection::WaitingForLogind
                | SleepProtection::WaitingFrame { .. }
                | SleepProtection::Covered
        ) {
            self.session_lock.sleep = SleepProtection::Resuming;
        }
    }

    pub(crate) fn sleep_lock_status(&self) -> &'static str {
        match self.session_lock.sleep {
            SleepProtection::Awake => "awake",
            SleepProtection::WaitingForLogind => "waiting_for_logind",
            SleepProtection::WaitingFrame { .. } => "waiting_frame",
            SleepProtection::Covered => "covered",
            SleepProtection::Resuming => "resuming",
        }
    }

    pub(crate) fn refresh_session_lock(&mut self) {
        let locked = self.session_locked();
        self.session_lock.frame_hint.publish(locked);
        let exited = self
            .session_lock
            .child
            .as_mut()
            .is_some_and(|child| child.try_wait().is_ok_and(|status| status.is_some()));
        let disconnected = self.session_lock.connection.as_ref().is_some_and(|id| {
            self.display_handle
                .backend_handle()
                .get_client_data(id.clone())
                .is_err()
        });
        let stalled = self
            .session_lock
            .watchdog
            .as_mut()
            .and_then(LockerWatchdog::failure);
        if exited || disconnected || stalled.is_some() {
            if let Some(reason) = stalled {
                tracing::warn!(reason, "Replacing an unresponsive session locker");
            }
            self.retire_locker_connection();
            if let Some(mut child) = self.session_lock.child.take() {
                if !exited {
                    let _ = child.kill();
                    let _ = child.wait();
                }
            }
            if self.session_locked() {
                self.session_lock.owner = None;
                self.session_lock.pending = None;
                self.session_lock.surfaces.clear();
                self.quarantine_seat(false);
                self.needs_redraw = true;
                if matches!(self.session_lock.sleep, SleepProtection::Awake) {
                    self.retry_locker_after_frame();
                }
            }
        }
        if self.session_locked() && self.session_lock.child.is_none() {
            match self.session_lock.sleep {
                SleepProtection::Resuming => {
                    self.session_lock.sleep = SleepProtection::Awake;
                    self.session_lock.restarts.clear();
                    self.launch_session_locker();
                }
                SleepProtection::Awake => {
                    if let LockerRetry::Scheduled(at) = self.session_lock.retry {
                        let now = Instant::now();
                        if now >= at {
                            self.session_lock.retry = LockerRetry::Idle;
                            self.session_lock.restarts.push(now);
                            self.launch_session_locker();
                        }
                    }
                }
                _ => {}
            }
        }
        let surface_count = self.session_lock.surfaces.len();
        let space = &self.space;
        self.session_lock
            .surfaces
            .retain(|(output, surface)| surface.alive() && space.output_geometry(output).is_some());
        self.needs_redraw |= self.session_lock.surfaces.len() != surface_count;
        if !self.session_locked() {
            return;
        }
        for (output, surface) in &self.session_lock.surfaces {
            if let Some(geometry) = self.space.output_geometry(output) {
                configure(surface, geometry.size);
            }
        }
    }

    pub(crate) fn confirm_session_lock_frame(&mut self, locked: bool) {
        if let SleepProtection::WaitingFrame { socket, packet } = &self.session_lock.sleep {
            match rustix::io::write(socket, packet) {
                Err(rustix::io::Errno::AGAIN) => self.needs_redraw = true,
                result => {
                    if result != Ok(packet.len()) {
                        tracing::warn!(?result, "Protected sleep frame could not be acknowledged");
                    }
                    self.session_lock.sleep = SleepProtection::Covered;
                }
            }
        }
        if let Some(pending) = self.session_lock.pending.take() {
            if pending.ext_session_lock().is_alive() {
                pending.lock();
                if let Some(watchdog) = self.session_lock.watchdog.as_mut() {
                    watchdog.startup = None;
                }
            }
        }
        if self.session_locked() {
            self.focus_locker();
        }
        if locked && matches!(self.session_lock.retry, LockerRetry::WaitingFrame) {
            self.session_lock.retry = LockerRetry::Scheduled(Instant::now() + LOCKER_RESTART_DELAY);
        }
        self.session_lock.frame_hint.submitted(locked);
    }

    pub(crate) fn lock_role_surface(&self, output: &Output) -> Option<&WlSurface> {
        self.session_lock
            .surfaces
            .iter()
            .find(|(candidate, lock)| candidate == output && lock.alive())
            .map(|(_, lock)| lock.wl_surface())
    }

    pub(crate) fn lock_surface(&self, output: &Output) -> Option<&WlSurface> {
        let surface = self.lock_role_surface(output)?;
        let actual =
            with_renderer_surface_state(surface, |state| state.surface_size()).flatten()?;
        (actual == self.space.output_geometry(output)?.size).then_some(surface)
    }

    fn lock_keyboard_surface(&self) -> Option<&WlSurface> {
        if !self.session_locked()
            || self.session_lock.pending.is_some()
            || self
                .session_lock
                .owner
                .as_ref()
                .is_none_or(|owner| !owner.is_alive())
        {
            return None;
        }
        self.space
            .outputs()
            .find_map(|output| self.lock_surface(output))
    }

    fn focus_locker(&mut self) {
        let focus = self
            .lock_keyboard_surface()
            .cloned()
            .map(KeyboardFocus::Wayland);
        let Some(keyboard) = self.seat.get_keyboard() else {
            return;
        };
        if keyboard.current_focus() != focus {
            keyboard.set_focus(self, focus, SERIAL_COUNTER.next_serial());
        }
    }

    pub(crate) fn lock_key(&mut self, key: Keycode, state: KeyState, time: u32) {
        self.focus_locker();
        let Some(keyboard) = self.seat.get_keyboard() else {
            return;
        };
        // Accept presses only for a ready locker. Still retire keys pressed in
        // this lock seat when resizing leaves it temporarily without a focus.
        let deliver = match state {
            KeyState::Pressed => keyboard.current_focus().is_some(),
            KeyState::Released => keyboard.pressed_keys().contains(&key),
        };
        if deliver {
            keyboard.input::<(), _>(
                self,
                key,
                state,
                SERIAL_COUNTER.next_serial(),
                time,
                |_, _, _| FilterResult::Forward,
            );
        }
    }

    pub(crate) fn lock_allows_keyboard(&self, surface: &WlSurface) -> bool {
        !self.session_locked() || self.lock_keyboard_surface() == Some(surface)
    }

    pub(crate) fn lock_status(&self) -> &'static str {
        if !self.session_locked() {
            "unlocked"
        } else if !matches!(self.session_lock.sleep, SleepProtection::Awake) {
            "sleep_protected"
        } else if !matches!(self.session_lock.retry, LockerRetry::Idle) {
            "locker_recovering"
        } else if self.session_lock.child.is_none() {
            "locker_unavailable"
        } else if self.session_lock.owner.is_none() || self.session_lock.pending.is_some() {
            "locking"
        } else {
            "locked"
        }
    }
}

impl SessionLockHandler for Luma {
    fn lock_state(&mut self) -> &mut SessionLockManagerState {
        &mut self.session_lock.manager
    }

    fn lock(&mut self, confirmation: SessionLocker) {
        if self.session_locked()
            && matches!(self.session_lock.sleep, SleepProtection::Awake)
            && self.session_lock.owner.is_none()
            && self.session_lock.child.is_some()
            && self
                .session_lock
                .connection
                .as_ref()
                .is_some_and(|connection| {
                    confirmation
                        .ext_session_lock()
                        .client()
                        .is_some_and(|client| client.id() == *connection)
                })
        {
            self.session_lock.owner = Some(confirmation.ext_session_lock().clone());
            self.session_lock.pending = Some(confirmation);
            self.needs_redraw = true;
        }
    }

    fn unlock(&mut self) {
        self.quarantine_seat(false);
        self.session_lock.owner = None;
        self.session_lock.surfaces.clear();
        self.session_lock.active = false;
        self.session_lock.retry = LockerRetry::Idle;
        self.session_lock.watchdog = None;
        self.note_user_activity();
        if self.remote_input.allows_input() {
            if let Some(window) = self.session_lock.restore_focus.take() {
                self.restore_remote_focus(window);
            }
        } else {
            self.remote_return_target = self.session_lock.restore_focus.take();
        }
        self.needs_redraw = true;
    }

    fn new_surface(&mut self, surface: LockSurface, output: WlOutput) {
        let Some(output) = Output::from_resource(&output) else {
            return;
        };
        if !self.session_locked() || self.session_lock.owner.is_none() {
            return;
        }
        let Some(geometry) = self.space.output_geometry(&output) else {
            return;
        };
        output.enter(surface.wl_surface());
        configure(&surface, geometry.size);
        self.session_lock.surfaces.push((output, surface));
        self.needs_redraw = true;
    }
}

delegate_global_dispatch!(Luma: [ExtSessionLockManagerV1: SessionLockManagerGlobalData] => SessionLockManagerState);
delegate_dispatch!(Luma: [ExtSessionLockManagerV1: ()] => SessionLockManagerState);
delegate_dispatch!(Luma: [ExtSessionLockSurfaceV1: ExtLockSurfaceUserData] => SessionLockManagerState);

impl Dispatch<ExtSessionLockV1, SessionLockState> for Luma {
    fn request(
        state: &mut Self,
        client: &Client,
        lock: &ExtSessionLockV1,
        request: Request,
        data: &SessionLockState,
        display: &DisplayHandle,
        init: &mut DataInit<'_, Self>,
    ) {
        let owner = state.session_lock.owner.as_ref() == Some(lock);
        match request {
            Request::UnlockAndDestroy if !owner || state.session_lock.pending.is_some() => {
                lock.post_error(
                    Error::InvalidUnlock,
                    "Only the confirmed active locker can unlock",
                );
                return;
            }
            Request::GetLockSurface { id, .. } if !owner => {
                init.post_error(
                    id,
                    Error::InvalidUnlock,
                    "Only the active locker can create a surface",
                );
                return;
            }
            _ => {}
        }
        <SessionLockManagerState as Dispatch<ExtSessionLockV1, SessionLockState, Self>>::request(
            state, client, lock, request, data, display, init,
        );
    }
}
