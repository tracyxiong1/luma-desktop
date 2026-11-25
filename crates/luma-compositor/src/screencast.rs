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
    utils::{Logical, Physical, Size, Transform},
    wayland::seat::WaylandFocus,
};

use crate::{
    screenshot::{peer_waiting, Request, MAX_CAPTURE_SIZE},
    state::ClientState,
    Luma,
};

const REVIEW_TIMEOUT: Duration = Duration::from_secs(90);
const MIN_FRAME_INTERVAL: Duration = Duration::from_millis(34);

#[derive(PartialEq)]
struct Monitor {
    output: Output,
    size: Size<i32, Physical>,
    logical_size: Size<i32, Logical>,
    scale: f64,
    transform: Transform,
}

struct Review {
    client: ClientId,
    monitor: Monitor,
    seen: bool,
    expires: Instant,
}

struct Stream {
    review: Review,
    lifetime: OwnedFd,
    next_frame: Instant,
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

    pub(crate) fn active_generation(&self) -> Option<u64> {
        self.stream.as_ref().map(|_| self.generation)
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
    fn screencast_monitor(&self) -> Option<Monitor> {
        let mut outputs = self.host_output_regions();
        let (output, region) = outputs.next()?;
        if outputs.next().is_some()
            || region.size.w <= 0
            || region.size.h <= 0
            || region.size.w > MAX_CAPTURE_SIZE.0
            || region.size.h > MAX_CAPTURE_SIZE.1
        {
            return None;
        }
        Some(Monitor {
            output: output.clone(),
            size: region.size,
            logical_size: self.space.output_geometry(output)?.size,
            scale: output.current_scale().fractional_scale(),
            transform: output.current_transform(),
        })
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
                || self.screencast_monitor().as_ref() != Some(&review.monitor)
            {
                self.retire_screencast();
            }
        }
        if let Some(stream) = self.screencast.stream.as_ref() {
            if self.session_locked()
                || !peer_waiting(&stream.lifetime)
                || self.screencast_monitor().as_ref() != Some(&stream.review.monitor)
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
        if self.session_locked()
            || !peer_waiting(&stream.lifetime)
            || size != stream.review.monitor.size
            || self.screencast_monitor().as_ref() != Some(&stream.review.monitor)
        {
            self.retire_screencast();
            return None;
        }
        if review_presented(presented, &stream.review.client) {
            return None;
        }
        if self.screencast.require_indicator
            && !presented
                .iter()
                .any(|window| self.is_screencast_indicator(window))
        {
            return None;
        }
        self.screencast.pending.take().filter(Request::waiting)
    }

    fn start_screencast_review(&mut self, socket: OwnedFd) -> Option<u64> {
        if self.screencast.stream.is_some()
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
        let monitor = self.screencast_monitor()?;
        let generation = self.screencast.generation.checked_add(1)?;
        let client = self
            .display_handle
            .insert_client(UnixStream::from(socket), Arc::new(ClientState::default()))
            .ok()?;
        self.screencast.generation = generation;
        self.screencast.review = Some(Review {
            client: client.id(),
            monitor,
            seen: false,
            expires: Instant::now() + REVIEW_TIMEOUT,
        });
        Some(generation)
    }

    fn approve_screencast(&mut self, lifetime: OwnedFd) -> Option<Response> {
        let review = self.screencast.review.as_ref()?;
        if !review.seen
            || (self.screencast.require_indicator && self.shell_identity.current().is_none())
            || self.screencast_monitor().as_ref() != Some(&review.monitor)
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
        let review = self.screencast.review.take()?;
        let size = review.monitor.size;
        let logical_size = review.monitor.logical_size;
        self.screencast.stream = Some(Stream {
            review,
            lifetime,
            next_frame: Instant::now(),
        });
        Some(Response::Size(size, logical_size))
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
        self.screencast.pending =
            Some(Request::desktop(peer, pixels, stream.review.client.clone()));
        self.needs_redraw = true;
    }
}

enum Response {
    Waiting,
    Size(Size<i32, Physical>, Size<i32, Logical>),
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
            let mut data = [0u8; 9];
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
                ([b'P'], Some(review), None) => {
                    if let Some(generation) = state.start_screencast_review(review) {
                        let _ = send(&peer, &generation.to_le_bytes(), flags);
                    }
                }
                ([b'A', generation @ ..], Some(lifetime), None) if generation == expected => {
                    if let Some(response) = state.approve_screencast(lifetime) {
                        match response {
                            Response::Waiting => {
                                let _ = send(&peer, b"W", flags);
                            }
                            Response::Size(size, logical) => {
                                let dimensions = [size.w, size.h, logical.w, logical.h]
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
