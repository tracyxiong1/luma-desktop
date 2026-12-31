//! Continuous framebuffer access for the launcher-owned screen sharing backend.
use std::{
    io::IoSliceMut,
    mem::MaybeUninit,
    os::{
        fd::{FromRawFd, OwnedFd, RawFd},
        unix::{fs::FileTypeExt, net::UnixStream},
    },
    sync::Arc,
    time::{Duration, Instant},
};

use rustix::net::{
    recvmsg, send, sockopt, RecvAncillaryBuffer, RecvAncillaryMessage, RecvFlags, ReturnFlags,
    SendFlags, SocketType,
};
use serde::Serialize;
use smithay::{
    desktop::Window,
    output::Output,
    reexports::{
        calloop::{generic::Generic, Interest, LoopHandle, Mode, PostAction},
        wayland_server::{
            backend::{ClientId, DisconnectReason},
            protocol::wl_surface::WlSurface,
            Resource,
        },
    },
    utils::{Logical, Physical, Rectangle, Size, Transform},
    wayland::seat::WaylandFocus,
};

use crate::{
    screenshot::{peer_waiting, window_capture_size, Request, WindowLabel, MAX_CAPTURE_SIZE},
    state::ClientState,
    Luma,
};

const REVIEW_TIMEOUT: Duration = Duration::from_secs(90);
const MIN_FRAME_INTERVAL: Duration = Duration::from_millis(34);
const MAX_MONITORS: usize = 2;
const MONITOR_SOURCE: u8 = 1;
const WINDOW_SOURCE: u8 = 2;

#[derive(PartialEq)]
struct Monitor {
    output: Output,
    region: Rectangle<i32, Physical>,
    logical: Rectangle<i32, Logical>,
    scale: f64,
    transform: Transform,
}

struct Review {
    client: ClientId,
    monitors: Vec<Monitor>,
    choices: Vec<Option<Choice>>,
    seen: bool,
    expires: Instant,
}

enum Choice {
    Monitor(usize),
    Window(Window),
}

#[derive(Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum ChoiceLabel {
    Display {
        width: i32,
        height: i32,
    },
    Window {
        #[serde(flatten)]
        label: WindowLabel,
    },
}

struct Stream {
    review_client: ClientId,
    monitors: Vec<Monitor>,
    output_index: usize,
    window: Option<Window>,
    logical_size: Size<i32, Logical>,
    lifetime: OwnedFd,
    next_frame: Instant,
}

impl Stream {
    fn monitor(&self) -> &Monitor {
        &self.monitors[self.output_index]
    }
}

#[derive(Default)]
pub(crate) struct Screencast {
    generation: u64,
    review: Option<Review>,
    stream: Option<Stream>,
    pending: Option<Request>,
    require_indicator: bool,
}

impl Screencast {
    pub(crate) fn for_session() -> Self {
        Self {
            require_indicator: std::env::var_os("LUMA_SCREENCAST_REQUIRE_INDICATOR").is_some(),
            ..Self::default()
        }
    }

    pub(crate) fn needs_tick(&self) -> bool {
        self.review.is_some() || self.stream.is_some() || self.pending.is_some()
    }

    pub(crate) fn active_generation(&self) -> Option<u64> {
        self.stream.as_ref().map(|_| self.generation)
    }

    pub(crate) fn sharing_window(&self) -> bool {
        self.stream
            .as_ref()
            .is_some_and(|stream| stream.window.is_some())
    }

    pub(crate) fn shared_geometry(&self) -> Option<Rectangle<i32, Logical>> {
        self.stream.as_ref().map(|stream| stream.monitor().logical)
    }

    pub(crate) fn shared_output(&self) -> Option<&Output> {
        self.stream.as_ref().map(|stream| &stream.monitor().output)
    }

    pub(crate) fn review_surface(&self, surface: &WlSurface) -> bool {
        self.review.as_ref().is_some_and(|review| {
            surface
                .client()
                .is_some_and(|client| client.id() == review.client)
        })
    }
}

fn review_presented(windows: &[Window], review: &ClientId) -> bool {
    windows.iter().any(|window| {
        window
            .wl_surface()
            .and_then(|surface| surface.client())
            .is_some_and(|client| client.id() == *review)
    })
}

impl Luma {
    pub(crate) fn withdraw_screencast_window(&mut self, window: &Window) {
        if self
            .screencast
            .stream
            .as_ref()
            .and_then(|stream| stream.window.as_ref())
            == Some(window)
        {
            self.retire_screencast();
        }
        if let Some(review) = self.screencast.review.as_mut() {
            for choice in &mut review.choices {
                if matches!(choice, Some(Choice::Window(candidate)) if candidate == window) {
                    *choice = None;
                }
            }
        }
    }

    fn screencast_window_live(&self, stream: &Stream) -> bool {
        stream.window.as_ref().is_none_or(|window| {
            self.window_capture_candidate(window)
                && window.geometry().size == stream.logical_size
                && self.window_output(window) == Some(&stream.monitor().output)
        })
    }

    fn screencast_monitors(&self) -> Option<Vec<Monitor>> {
        let monitors: Vec<_> = self
            .host_output_regions()
            .take(MAX_MONITORS + 1)
            .map(|(output, region)| {
                let logical = self.space.output_geometry(output)?;
                if region.size.w <= 0
                    || region.size.h <= 0
                    || region.size.w > MAX_CAPTURE_SIZE.0
                    || region.size.h > MAX_CAPTURE_SIZE.1
                    || logical.size.w <= 0
                    || logical.size.h <= 0
                {
                    return None;
                }
                Some(Monitor {
                    output: output.clone(),
                    region,
                    logical,
                    scale: output.current_scale().fractional_scale(),
                    transform: output.current_transform(),
                })
            })
            .collect::<Option<_>>()?;
        (1..=MAX_MONITORS)
            .contains(&monitors.len())
            .then_some(monitors)
    }

    pub(crate) fn retire_screencast(&mut self) {
        self.screencast.pending = None;
        if self.screencast.stream.take().is_some() {
            tracing::info!("Retired the screen sharing stream");
        }
        if let Some(review) = self.screencast.review.take() {
            self.display_handle
                .backend_handle()
                .kill_client(review.client, DisconnectReason::ConnectionClosed);
        }
    }

    pub(crate) fn refresh_screencast(&mut self) {
        if let Some(review) = self.screencast.review.as_ref() {
            if self.session_locked()
                || review.expires <= Instant::now()
                || self.screencast_monitors().as_ref() != Some(&review.monitors)
            {
                self.retire_screencast();
            }
        }
        if let Some(stream) = self.screencast.stream.as_ref() {
            if self.session_locked()
                || !peer_waiting(&stream.lifetime)
                || self.screencast_monitors().as_ref() != Some(&stream.monitors)
                || !self.screencast_window_live(stream)
            {
                self.retire_screencast();
            }
        }
        if self
            .screencast
            .pending
            .as_ref()
            .is_some_and(|pending| !pending.waiting())
        {
            self.screencast.pending = None;
        }
        self.needs_redraw |= self.screencast.pending.is_some();
    }

    pub(crate) fn observe_screencast_review(&mut self, presented: &[Window]) {
        if let Some(review) = self.screencast.review.as_mut() {
            review.seen |= review_presented(presented, &review.client);
        }
    }

    pub(crate) fn take_screencast_frame(
        &mut self,
        presented: &[Window],
        size: Size<i32, Physical>,
    ) -> Option<Request> {
        let stream = self.screencast.stream.as_ref()?;
        let monitor = stream.monitor();
        let region = monitor.region;
        if self.session_locked()
            || !peer_waiting(&stream.lifetime)
            || self.host_canvas_size().map(|canvas| canvas.to_physical(1)) != Some(size)
            || !Rectangle::from_size(size).contains_rect(region)
            || self.screencast_monitors().as_ref() != Some(&stream.monitors)
            || !self.screencast_window_live(stream)
        {
            self.retire_screencast();
            return None;
        }
        if review_presented(presented, &stream.review_client) {
            return None;
        }
        if self.screencast.require_indicator
            && !presented.iter().any(|window| {
                self.is_screencast_indicator(window)
                    && self.window_is_presented_on(window, &monitor.output, None)
                    && self
                        .space
                        .element_geometry(window)
                        .is_some_and(|geometry| monitor.logical.contains_rect(geometry))
            })
        {
            return None;
        }
        self.screencast.pending.take().filter(Request::waiting)
    }

    fn start_screencast_review(&mut self, socket: OwnedFd, types: u8) -> Option<Vec<u8>> {
        if self.screencast.stream.is_some()
            || types == 0
            || types & !(MONITOR_SOURCE | WINDOW_SOURCE) != 0
            || sockopt::socket_type(&socket).ok() != Some(SocketType::STREAM)
            || self.screencast.review.as_ref().is_some_and(|review| {
                self.display_handle
                    .backend_handle()
                    .get_client_data(review.client.clone())
                    .is_ok()
            })
        {
            return None;
        }
        let monitors = self.screencast_monitors()?;
        let generation = self.screencast.generation.checked_add(1)?;
        let mut choices = Vec::new();
        let mut labels = Vec::new();
        if types & MONITOR_SOURCE != 0 {
            for (index, monitor) in monitors.iter().enumerate() {
                choices.push(Some(Choice::Monitor(index)));
                labels.push(ChoiceLabel::Display {
                    width: monitor.region.size.w,
                    height: monitor.region.size.h,
                });
            }
        }
        if types & WINDOW_SOURCE != 0 {
            let (windows, window_labels) = self.window_choices(None);
            choices.extend(
                windows
                    .into_iter()
                    .map(|window| Some(Choice::Window(window))),
            );
            labels.extend(
                window_labels
                    .into_iter()
                    .map(|label| ChoiceLabel::Window { label }),
            );
        }
        let mut reply = generation.to_le_bytes().to_vec();
        reply.extend(serde_json::to_vec(&labels).ok()?);
        let client = self
            .display_handle
            .insert_client(UnixStream::from(socket), Arc::new(ClientState::default()))
            .ok()?;
        self.screencast.generation = generation;
        self.screencast.review = Some(Review {
            client: client.id(),
            monitors,
            choices,
            seen: false,
            expires: Instant::now() + REVIEW_TIMEOUT,
        });
        Some(reply)
    }

    fn approve_screencast(&mut self, lifetime: OwnedFd, selected: usize) -> Option<Response> {
        let review = self.screencast.review.as_ref()?;
        let choice = review.choices.get(selected)?.as_ref()?;
        if !review.seen
            || (self.screencast.require_indicator && self.shell_identity.current().is_none())
            || self.screencast_monitors().as_ref() != Some(&review.monitors)
            || sockopt::socket_type(&lifetime).ok() != Some(SocketType::SEQPACKET)
            || !peer_waiting(&lifetime)
        {
            return None;
        }
        if self
            .display_handle
            .backend_handle()
            .get_client_data(review.client.clone())
            .is_ok()
        {
            // Only the trusted chooser's completed decision can be promoted.
            // Its Wayland disconnect can arrive one dispatch after its stdout.
            return Some(Response::Waiting);
        }
        let (output_index, size, logical, window) = match choice {
            Choice::Monitor(index) => {
                let monitor = review.monitors.get(*index)?;
                (*index, monitor.region.size, monitor.logical, None)
            }
            Choice::Window(window) => {
                if !self.window_capture_candidate(window) {
                    return None;
                }
                let output = self.window_output(window)?;
                let index = review
                    .monitors
                    .iter()
                    .position(|monitor| &monitor.output == output)?;
                let logical = window.geometry().size;
                let size = window_capture_size(logical, review.monitors[index].scale)?;
                (
                    index,
                    size,
                    Rectangle::from_size(logical),
                    Some(window.clone()),
                )
            }
        };
        let review = self.screencast.review.take()?;
        self.screencast.stream = Some(Stream {
            review_client: review.client,
            monitors: review.monitors,
            output_index,
            window,
            logical_size: logical.size,
            lifetime,
            next_frame: Instant::now(),
        });
        self.layout_shell();
        Some(Response::Geometry(size, logical))
    }

    fn request_screencast_frame(&mut self, peer: OwnedFd, pixels: OwnedFd) {
        let Some(stream) = self.screencast.stream.as_mut() else {
            return;
        };
        let now = Instant::now();
        if now < stream.next_frame || self.screencast.pending.is_some() {
            let _ = send(&peer, b"W", SendFlags::DONTWAIT | SendFlags::NOSIGNAL);
            return;
        }
        stream.next_frame = now + MIN_FRAME_INTERVAL;
        let review = stream.review_client.clone();
        self.screencast.pending = Some(match &stream.window {
            Some(window) => Request::window_snapshot(peer, pixels, review, window.clone()),
            None => Request::display(peer, pixels, review, stream.monitor().region),
        });
        self.needs_redraw = true;
    }
}

enum Response {
    Waiting,
    Geometry(Size<i32, Physical>, Rectangle<i32, Logical>),
}

pub(crate) fn install(
    handle: &LoopHandle<'static, Luma>,
) -> Result<(), Box<dyn std::error::Error>> {
    let Some(value) = std::env::var_os("LUMA_SCREENCAST_FD") else {
        return Ok(());
    };
    let fd: RawFd = value
        .to_str()
        .ok_or("Invalid screencast descriptor")?
        .parse()?;
    if fd < 3
        || !std::fs::metadata(format!("/proc/self/fd/{fd}"))?
            .file_type()
            .is_socket()
    {
        return Err("The screencast descriptor must be an inherited socket".into());
    }
    let socket = unsafe { OwnedFd::from_raw_fd(fd) };
    if sockopt::socket_type(&socket)? != SocketType::SEQPACKET {
        return Err("The screencast channel must preserve packet boundaries".into());
    }
    rustix::io::fcntl_setfd(&socket, rustix::io::FdFlags::CLOEXEC)?;
    handle.insert_source(
        Generic::new(socket, Interest::READ, Mode::Level),
        |_, socket, state| {
            let mut data = [0u8; 10];
            let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(2))];
            let mut ancillary = RecvAncillaryBuffer::new(&mut space);
            let message = match recvmsg(
                socket,
                &mut [IoSliceMut::new(&mut data)],
                &mut ancillary,
                RecvFlags::CMSG_CLOEXEC | RecvFlags::DONTWAIT,
            ) {
                Ok(message) if message.bytes != 0 => message,
                Err(rustix::io::Errno::AGAIN | rustix::io::Errno::INTR) => {
                    return Ok(PostAction::Continue)
                }
                _ => {
                    state.retire_screencast();
                    return Ok(PostAction::Remove);
                }
            };
            if message
                .flags
                .intersects(ReturnFlags::TRUNC | ReturnFlags::CTRUNC)
                || state.session_locked()
            {
                return Ok(PostAction::Continue);
            }
            state.refresh_screencast();
            let mut fds = ancillary
                .drain()
                .filter_map(|msg| match msg {
                    RecvAncillaryMessage::ScmRights(descriptors) => Some(descriptors),
                    _ => None,
                })
                .flatten();
            let Some(peer) = fds.next().filter(peer_waiting) else {
                return Ok(PostAction::Continue);
            };
            let flags = SendFlags::DONTWAIT | SendFlags::NOSIGNAL;
            let expected = state.screencast.generation.to_le_bytes();
            match (&data[..message.bytes], fds.next(), fds.next()) {
                ([b'P', types], Some(review), None) => {
                    if let Some(reply) = state.start_screencast_review(review, *types) {
                        let _ = send(&peer, &reply, flags);
                    }
                }
                ([b'A', generation @ .., selected], Some(lifetime), None)
                    if generation == expected =>
                {
                    if let Some(response) =
                        state.approve_screencast(lifetime, usize::from(*selected))
                    {
                        match response {
                            Response::Waiting => {
                                let _ = send(&peer, b"W", flags);
                            }
                            Response::Geometry(size, logical) => {
                                let dimensions = [
                                    size.w,
                                    size.h,
                                    logical.size.w,
                                    logical.size.h,
                                    logical.loc.x,
                                    logical.loc.y,
                                ]
                                .map(i32::to_le_bytes)
                                .concat();
                                let _ = send(&peer, &dimensions, flags);
                            }
                        }
                    }
                }
                ([b'S', generation @ ..], Some(pixels), None) if generation == expected => {
                    state.request_screencast_frame(peer, pixels);
                }
                ([b'Z', generation @ ..], None, None) if generation == expected => {
                    state.retire_screencast();
                    let _ = send(&peer, &expected, flags);
                }
                _ => (),
            }
            Ok(PostAction::Continue)
        },
    )?;
    Ok(())
}
