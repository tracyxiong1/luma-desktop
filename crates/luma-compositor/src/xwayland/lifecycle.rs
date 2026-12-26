use crate::Luma;
use rustix::process::{pidfd_open, pidfd_send_signal, Pid, PidfdFlags, Signal};
use smithay::{
    reexports::calloop::{
        generic::Generic,
        timer::{TimeoutAction, Timer},
        Interest, Mode, PostAction, RegistrationToken,
    },
    wayland::selection::{current_selection_mime_types, SelectionTarget},
    xwayland::{X11Wm, XWayland, XWaylandClientData, XWaylandEvent, XwmHandler},
};
use std::{
    collections::VecDeque,
    fs, io,
    os::fd::OwnedFd,
    path::PathBuf,
    process::Stdio,
    time::{Duration, Instant},
};

const START_TIMEOUT: Duration = Duration::from_secs(10);
const RETRY_DELAY: Duration = Duration::from_millis(350);
const RETRY_WINDOW: Duration = Duration::from_secs(20);
const RETRY_LIMIT: usize = 3;

struct Server {
    drag_icons: Option<super::drag_icon::DragIcons>,
    pid: u32,
    process: OwnedFd,
    spawned_for_recovery: bool,
    ready: bool,
    source: RegistrationToken,
    exited: RegistrationToken,
    deadline: Option<RegistrationToken>,
}

pub(crate) struct XwaylandRuntime {
    display: u32,
    xim: bool,
    receipt: PathBuf,
    server: Option<Server>,
    retry: Option<RegistrationToken>,
    attempts: VecDeque<Instant>,
}

impl XwaylandRuntime {
    pub(super) fn drag_icon_mapped(&self, window: u32) {
        if let Some(icons) = self.server.as_ref().and_then(|s| s.drag_icons.as_ref()) {
            icons.mapped(window);
        }
    }
}

impl Luma {
    pub(crate) fn start_xwayland(&mut self) -> Result<(), Box<dyn std::error::Error>> {
        self.xwayland_runtime = Some(XwaylandRuntime {
            display: std::env::var("LUMA_XWAYLAND_DISPLAY")?.parse()?,
            xim: std::env::var("LUMA_XWAYLAND_XIM").as_deref() == Ok("1"),
            receipt: PathBuf::from(std::env::var_os("XDG_RUNTIME_DIR").ok_or_else(|| {
                io::Error::new(io::ErrorKind::NotFound, "XDG_RUNTIME_DIR for XWayland")
            })?)
            .join("xwayland-state.json"),
            server: None,
            retry: None,
            attempts: VecDeque::new(),
        });
        self.spawn_xwayland(false)
    }

    fn spawn_xwayland(&mut self, recovering: bool) -> Result<(), Box<dyn std::error::Error>> {
        let config = self.xwayland_runtime.as_ref().unwrap();
        debug_assert!(config.server.is_none());
        let xim = config.xim;
        let environment = ["LUMA_XWAYLAND_AUTH", "LD_LIBRARY_PATH"]
            .into_iter()
            .filter_map(|key| std::env::var_os(key).map(|value| (key, value)));
        let (server, client) = XWayland::spawn(
            &self.display_handle,
            Some(config.display),
            environment,
            false,
            Stdio::inherit(),
            Stdio::inherit(),
            |_| (),
        )?;
        let pid = client
            .get_data::<XWaylandClientData>()
            .and_then(XWaylandClientData::server_pid)
            .ok_or_else(|| io::Error::other("XWayland child is missing"))?;
        let process = pidfd_open(Pid::from_raw(pid as i32).unwrap(), PidfdFlags::empty())?;
        let monitored = process.try_clone()?;
        let wm_handle = self.loop_handle.clone();
        let source = self.loop_handle.insert_source(server, move |event, _, state| {
            match event {
                XWaylandEvent::Ready {
                    x11_socket,
                    display_number,
                } => match X11Wm::start_wm(wm_handle.clone(), x11_socket, client.clone()) {
                    Ok(mut wm) => {
                        wm.set_caption_renderer(super::caption_text::rasterize);
                        if xim {
                            let settings = std::iter::once((
                                "Gtk/IMModule".into(),
                                String::from("fcitx:xim").into(),
                            ));
                            if let Err(error) = wm.set_xsettings(settings) {
                                tracing::error!(%error, "Could not publish XWayland input method setting");
                                wm.shutdown(&wm_handle);
                                state.retire_xwayland_process();
                                return;
                            }
                        }
                        state.xwayland_ready(wm, display_number);
                    }
                    Err(error) => {
                        tracing::error!(%error, "X11 WM startup failed");
                        state.retire_xwayland_process();
                    }
                },
                XWaylandEvent::Error => {
                    tracing::error!("XWayland startup failed");
                    state.retire_xwayland_process();
                }
            }
        })?;
        let exited = self
            .loop_handle
            .insert_source(
                Generic::new(monitored, Interest::READ, Mode::Level),
                |_, _, state| {
                    state.xwayland_exited();
                    Ok(PostAction::Remove)
                },
            )
            .inspect_err(|_| {
                self.loop_handle.remove(source);
                let _ = pidfd_send_signal(&process, Signal::KILL);
            })?;
        let deadline = self
            .loop_handle
            .insert_source(Timer::from_duration(START_TIMEOUT), |_, _, state| {
                if let Some(server) = state
                    .xwayland_runtime
                    .as_mut()
                    .and_then(|cfg| cfg.server.as_mut())
                {
                    server.deadline = None;
                }
                tracing::error!("XWayland startup timed out");
                state.retire_xwayland_process();
                TimeoutAction::Drop
            })
            .inspect_err(|_| {
                self.loop_handle.remove(exited);
                self.loop_handle.remove(source);
                let _ = pidfd_send_signal(&process, Signal::KILL);
            })?;
        self.xwayland_runtime.as_mut().unwrap().server = Some(Server {
            drag_icons: None,
            pid,
            process,
            spawned_for_recovery: recovering,
            ready: false,
            source,
            exited,
            deadline: Some(deadline),
        });
        self.publish_xwayland_state("starting");
        Ok(())
    }

    fn xwayland_ready(&mut self, wm: X11Wm, display: u32) {
        let server = self
            .xwayland_runtime
            .as_mut()
            .unwrap()
            .server
            .as_mut()
            .unwrap();
        if let Some(deadline) = server.deadline.take() {
            self.loop_handle.remove(deadline);
        }
        server.ready = true;
        server.drag_icons = super::drag_icon::DragIcons::start(display)
            .inspect_err(
                |error| tracing::warn!(%error, "Could not connect XWayland drag icon worker"),
            )
            .ok();
        self.invalidate_window_owner_source();
        self.xwayland_generation = self
            .xwayland_generation
            .checked_add(1)
            .expect("XWayland identity exhausted");
        self.xwm = Some(wm);
        self.xdisplay = Some(display);
        for target in [SelectionTarget::Clipboard, SelectionTarget::Primary] {
            if let Some(mimes) = current_selection_mime_types(&self.seat, target) {
                self.publish_xwayland_selection(target, Some(mimes));
            }
        }
        self.publish_xwayland_state("running");
        println!("LUMA_XWAYLAND_READY :{display}");
    }

    pub(super) fn retire_xwayland_process(&self) {
        if let Some(server) = self
            .xwayland_runtime
            .as_ref()
            .and_then(|cfg| cfg.server.as_ref())
        {
            if let Err(error) = pidfd_send_signal(&server.process, Signal::KILL) {
                if error != rustix::io::Errno::SRCH {
                    tracing::warn!(%error, "Could not retire owned XWayland child");
                }
            }
        }
    }

    fn xwayland_exited(&mut self) {
        let server = self
            .xwayland_runtime
            .as_mut()
            .unwrap()
            .server
            .take()
            .unwrap();
        if let Some(wm) = self.xwm.as_mut() {
            let id = wm.id();
            wm.shutdown(&self.loop_handle);
            XwmHandler::disconnected(self, id);
        }
        self.loop_handle.remove(server.source);
        if let Some(deadline) = server.deadline {
            self.loop_handle.remove(deadline);
        }
        if server.ready || server.spawned_for_recovery {
            self.schedule_xwayland_restart();
        } else {
            self.publish_xwayland_state("failed");
            self.loop_signal.stop();
        }
    }

    fn schedule_xwayland_restart(&mut self) {
        let history = &mut self.xwayland_runtime.as_mut().unwrap().attempts;
        let now = Instant::now();
        while history
            .front()
            .is_some_and(|attempt| now.duration_since(*attempt) >= RETRY_WINDOW)
        {
            history.pop_front();
        }
        if history.len() >= RETRY_LIMIT {
            self.publish_xwayland_state("restart_limited");
            tracing::error!("XWayland restart limit reached");
            return;
        }
        history.push_back(now);
        match self
            .loop_handle
            .insert_source(Timer::from_duration(RETRY_DELAY), |_, _, state| {
                state.xwayland_runtime.as_mut().unwrap().retry = None;
                if let Err(error) = state.spawn_xwayland(true) {
                    tracing::error!(%error, "Could not restart XWayland");
                    state.schedule_xwayland_restart();
                }
                TimeoutAction::Drop
            }) {
            Ok(token) => {
                self.xwayland_runtime.as_mut().unwrap().retry = Some(token);
                self.publish_xwayland_state("restarting");
            }
            Err(error) => {
                tracing::error!(%error, "Could not schedule XWayland restart");
                self.publish_xwayland_state("failed");
            }
        }
    }

    pub(crate) fn retry_xwayland(&mut self) {
        if let Some(runtime) = &mut self.xwayland_runtime {
            if runtime.server.is_none() && runtime.retry.is_none() {
                runtime.attempts.clear();
                self.schedule_xwayland_restart();
            }
        }
    }

    fn publish_xwayland_state(&self, phase: &str) {
        let runtime = self.xwayland_runtime.as_ref().unwrap();
        let record = serde_json::json!({
            "phase": phase,
            "pid": runtime.server.as_ref().map(|server| server.pid),
            "generation": self.xwayland_generation,
        });
        let temporary = runtime.receipt.with_extension("tmp");
        if let Err(error) = fs::write(&temporary, record.to_string())
            .and_then(|()| fs::rename(&temporary, &runtime.receipt))
        {
            tracing::warn!(%error, "Could not publish XWayland state");
        }
    }

    pub(crate) fn shutdown_xwayland(&mut self) {
        self.cancel_pending_outgoing();
        // Tear down the reader and transfer callbacks before the loop goes away.
        if let Some(mut wm) = self.xwm.take() {
            wm.shutdown(&self.loop_handle);
            tracing::info!("LUMA_XWM_SHUTDOWN_COMPLETE");
        }
        let Some(runtime) = &mut self.xwayland_runtime else {
            return;
        };
        if let Some(retry) = runtime.retry.take() {
            self.loop_handle.remove(retry);
        }
        if let Some(server) = runtime.server.take() {
            self.loop_handle.remove(server.exited);
            if let Some(deadline) = server.deadline {
                self.loop_handle.remove(deadline);
            }
            // Break the cycle between the XWayland source and its loop handle.
            self.loop_handle.remove(server.source);
            let _ = pidfd_send_signal(&server.process, Signal::KILL);
        }
    }
}
