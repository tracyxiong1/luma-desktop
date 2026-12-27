//! One-shot framebuffer export for the launcher-owned screenshot portal.
use std::{
    collections::HashMap,
    fs::File,
    io::{IoSlice, IoSliceMut, Write},
    mem::MaybeUninit,
    os::fd::{FromRawFd, OwnedFd, RawFd},
    os::unix::fs::FileTypeExt,
    os::unix::net::UnixStream,
    sync::Arc,
    time::{Duration, Instant},
};

use rustix::{
    event::{poll, PollFd, PollFlags},
    fs::{fcntl_add_seals, fcntl_getfl, fstat, FileType, OFlags, SealFlags},
    net::{
        recv, recvmsg, send, RecvAncillaryBuffer, RecvAncillaryMessage, RecvFlags, ReturnFlags,
        SendFlags,
    },
};
use serde::Serialize;
use smithay::{
    backend::{
        allocator::Fourcc,
        renderer::{
            gles::{GlesMapping, GlesRenderer, GlesTarget},
            ExportMem, TextureMapping,
        },
    },
    desktop::Window,
    reexports::{
        calloop::{generic::Generic, Interest, LoopHandle, Mode, PostAction, RegistrationToken},
        wayland_server::{
            backend::{ClientId, DisconnectReason},
            protocol::wl_surface::WlSurface,
            Resource,
        },
    },
    utils::{IsAlive, Logical, Physical, Rectangle, Size},
    wayland::{compositor::with_states, seat::WaylandFocus, shell::xdg::XdgToplevelSurfaceData},
};

use crate::{state::ClientState, Luma};

const FRAME_TIMEOUT: Duration = Duration::from_secs(2);
pub(crate) const MAX_CAPTURE_SIZE: (i32, i32) = (3200, 2400);
const MAX_PIXELS: u64 = MAX_CAPTURE_SIZE.0 as u64 * MAX_CAPTURE_SIZE.1 as u64;
const MAX_CAPTURE_OUTPUTS: usize = 2;
const MAX_WINDOW_CHOICES: usize = 32;
// Eight active application choices and one serialized follow-up Launch.
const MAX_CHOICE_LIFETIMES: usize = 9;

pub(crate) fn window_capture_size(
    logical: Size<i32, Logical>,
    scale: f64,
) -> Option<Size<i32, Physical>> {
    if logical.is_empty() {
        return None;
    }
    let ratio = scale
        .min(f64::from(MAX_CAPTURE_SIZE.0) / f64::from(logical.w))
        .min(f64::from(MAX_CAPTURE_SIZE.1) / f64::from(logical.h));
    let size = logical.to_physical_precise_round(ratio);
    (!size.is_empty()).then_some(size)
}

#[derive(Default)]
pub(crate) struct Screenshot {
    epoch: u64,
    review: Option<Review>,
    pending: Option<Request>,
    selected_window: Option<Window>,
    application_choosers: Vec<ClientId>,
    choice_lifetimes: Vec<OwnedFd>,
    file_choosers: HashMap<ClientId, Option<Window>>,
    backend_lifetime: Option<RegistrationToken>,
    reveal_lifetime: Option<OwnedFd>,
}

impl Screenshot {
    fn register_choice(&mut self, writer: OwnedFd) -> bool {
        self.choice_lifetimes.retain(|fd| {
            let mut fds = [PollFd::new(fd, PollFlags::empty())];
            // An interrupted poll is no reason to revoke another request.
            poll(&mut fds, Some(&Default::default())).is_err()
                || !fds[0]
                    .revents()
                    .intersects(PollFlags::ERR | PollFlags::HUP | PollFlags::NVAL)
        });
        if self.choice_lifetimes.len() >= MAX_CHOICE_LIFETIMES {
            return false;
        }
        self.choice_lifetimes.push(writer);
        true
    }
}

struct Review {
    client: ClientId,
    kind: ReviewKind,
}

enum ReviewKind {
    Consent { omitted_clients: Vec<ClientId> },
    Region,
    WindowList(Vec<Window>),
}

#[derive(Serialize)]
pub(crate) struct WindowLabel {
    title: String,
    application: String,
}

pub(crate) struct Request {
    peer: OwnedFd,
    pixels: OwnedFd,
    review: ClientId,
    expires: Instant,
    regions: Option<Vec<Rectangle<i32, Physical>>>,
    crop: Option<Rectangle<i32, Physical>>,
    window: Option<Window>,
    omitted_clients: Vec<ClientId>,
}

pub(crate) struct Captured {
    peer: OwnedFd,
    pixels: OwnedFd,
    mapping: Option<GlesMapping>,
    size: Size<i32, Physical>,
    reverse_rows: bool,
    regions: Option<Vec<Rectangle<i32, Physical>>>,
}

impl Screenshot {
    pub(crate) fn invalidate(&mut self) {
        self.epoch = self.epoch.saturating_add(1);
        self.pending = None;
        self.selected_window = None;
    }

    pub(crate) fn trusted_portal_surface(&self, surface: &WlSurface) -> bool {
        surface.client().is_some_and(|client| {
            let id = client.id();
            self.review
                .as_ref()
                .is_some_and(|review| id == review.client)
                || self.application_choosers.contains(&id)
                || self.file_choosers.contains_key(&id)
        })
    }

    pub(crate) fn is_file_chooser(&self, surface: &WlSurface) -> bool {
        surface
            .client()
            .is_some_and(|client| self.file_choosers.contains_key(&client.id()))
    }

    pub(crate) fn file_chooser_parent(&self, window: &Window) -> Option<&Window> {
        let client = window.toplevel()?.wl_surface().client()?;
        self.file_choosers.get(&client.id())?.as_ref()
    }

    pub(crate) fn retire_file_chooser_parent(&mut self, window: &Window) {
        for parent in self.file_choosers.values_mut() {
            if parent.as_ref() == Some(window) {
                *parent = None;
            }
        }
    }
}

pub(crate) fn peer_waiting(peer: &OwnedFd) -> bool {
    // Each request has a fresh return socket. EOF retires a canceled request,
    // and the caller never sends any bytes on this return channel.
    matches!(
        recv(peer, &mut [0u8; 1], RecvFlags::DONTWAIT | RecvFlags::PEEK),
        Err(rustix::io::Errno::AGAIN)
    )
}

impl Luma {
    fn screenshot_requester_clients(&self, pid: i32) -> Vec<ClientId> {
        // Bind the private request to the caller's current Wayland connections
        // when consent starts. Window titles and X11 PID properties are untrusted.
        self.mapped_windows
            .iter()
            .filter_map(|window| window.toplevel()?.wl_surface().client())
            .filter(|client| {
                client
                    .get_credentials(&self.display_handle)
                    .is_ok_and(|credentials| credentials.pid == pid)
            })
            .map(|client| client.id())
            .collect()
    }

    fn retire_screenshot_backend(&mut self) {
        self.screenshot.reveal_lifetime = None;
        self.screenshot.invalidate();
        self.revoke_application_choosers();
        if let Some(review) = self.screenshot.review.take() {
            self.display_handle
                .backend_handle()
                .kill_client(review.client, DisconnectReason::ConnectionClosed);
        }
    }

    fn register_screenshot_backend(&mut self, lifetime: OwnedFd) -> bool {
        if let Some(old) = self.screenshot.backend_lifetime.take() {
            self.loop_handle.remove(old);
        }
        self.retire_screenshot_backend();
        let source = Generic::new(lifetime, Interest::READ, Mode::Level);
        self.screenshot.backend_lifetime = self
            .loop_handle
            .insert_source(source, |_, _, state| {
                state.screenshot.backend_lifetime = None;
                state.retire_screenshot_backend();
                Ok(PostAction::Remove)
            })
            .ok();
        self.screenshot.backend_lifetime.is_some()
    }

    fn close_screenshot_channel(&mut self) {
        if let Some(token) = self.screenshot.backend_lifetime.take() {
            self.loop_handle.remove(token);
        }
        self.retire_screenshot_backend();
    }

    pub(crate) fn revoke_screenshot_on_lock(&mut self) {
        self.screenshot.reveal_lifetime = None;
        self.screenshot.invalidate();
        self.revoke_application_choosers();
        self.revoke_screenshot_picker();
    }

    pub(crate) fn retire_selected_screenshot_window(&mut self, window: &Window) {
        if self.screenshot.selected_window.as_ref() == Some(window) {
            self.screenshot.invalidate();
            self.revoke_screenshot_picker();
        }
    }

    fn revoke_screenshot_picker(&mut self) {
        if let Some(review) = self
            .screenshot
            .review
            .take_if(|review| !matches!(review.kind, ReviewKind::Consent { .. }))
        {
            self.display_handle
                .backend_handle()
                .kill_client(review.client, DisconnectReason::ConnectionClosed);
        }
    }

    fn attach_screenshot_review(&mut self, socket: OwnedFd, kind: ReviewKind) -> bool {
        let Ok(client) = self
            .display_handle
            .insert_client(UnixStream::from(socket), Arc::new(ClientState::default()))
        else {
            return false;
        };
        self.screenshot.review = Some(Review {
            client: client.id(),
            kind,
        });
        true
    }

    fn revoke_application_choosers(&mut self) {
        // A selection can outlive its Wayland client while the portal checks
        // grants or the worker prepares delivery. Revoke those requests too.
        self.screenshot.choice_lifetimes.clear();
        let backend = self.display_handle.backend_handle();
        let clients = self.screenshot.application_choosers.drain(..).chain(
            self.screenshot
                .file_choosers
                .drain()
                .map(|(client, _)| client),
        );
        for client in clients {
            backend.kill_client(client, DisconnectReason::ConnectionClosed);
        }
    }

    fn attach_application_chooser(&mut self, socket: OwnedFd) -> bool {
        let backend = self.display_handle.backend_handle();
        self.screenshot
            .application_choosers
            .retain(|client| backend.get_client_data(client.clone()).is_ok());
        if self.screenshot.application_choosers.len() >= 8 {
            return false;
        }
        let Ok(client) = self
            .display_handle
            .insert_client(UnixStream::from(socket), Arc::new(ClientState::default()))
        else {
            return false;
        };
        self.screenshot.application_choosers.push(client.id());
        true
    }

    fn attach_x11_file_chooser(
        &mut self,
        socket: OwnedFd,
        xid: u32,
        pid: i32,
        birth: u64,
        chooser_pid: i32,
    ) -> bool {
        let backend = self.display_handle.backend_handle();
        self.screenshot
            .file_choosers
            .retain(|client, _| backend.get_client_data(client.clone()).is_ok());
        if self.screenshot.file_choosers.len() >= 8 || chooser_pid <= 0 {
            return false;
        }
        let Some(parent) = self
            .mapped_windows
            .iter()
            .find(|window| {
                window
                    .x11_surface()
                    .is_some_and(|x| x.window_id() == xid && !x.is_override_redirect())
                    && self
                        .verified_x11_owner_process(window)
                        .is_some_and(|(_, owner, start)| (owner, start) == (pid, birth))
            })
            .cloned()
        else {
            return false;
        };
        let Ok(client) = self.display_handle.insert_client(
            UnixStream::from(socket),
            Arc::new(ClientState {
                pid: Some(chooser_pid),
                ..Default::default()
            }),
        ) else {
            return false;
        };
        self.screenshot
            .file_choosers
            .insert(client.id(), Some(parent));
        true
    }

    pub(crate) fn is_trusted_portal_window(&self, window: &Window) -> bool {
        window
            .wl_surface()
            .is_some_and(|surface| self.trusted_portal_surface(&surface))
    }

    pub(crate) fn trusted_portal_surface(&self, surface: &WlSurface) -> bool {
        self.screenshot.trusted_portal_surface(surface) || self.screencast.review_surface(surface)
    }

    pub(crate) fn window_capture_candidate(&self, window: &Window) -> bool {
        window.alive()
            && self.window_ids.contains_key(window)
            && !self.is_shell(window)
            && !self.is_trusted_portal_window(window)
            && window
                .x11_surface()
                .is_none_or(|x11| !x11.is_override_redirect())
            && self.window_is_presented(window)
    }

    fn selected_window_live(&self) -> bool {
        self.screenshot
            .selected_window
            .as_ref()
            .is_none_or(|window| self.window_capture_candidate(window))
    }

    pub(crate) fn window_choices(&self, requester: Option<i32>) -> (Vec<Window>, Vec<WindowLabel>) {
        self.space
            .elements()
            .rev()
            .filter(|window| {
                self.window_capture_candidate(window)
                    && requester.is_none_or(|pid| self.window_pid(window) != Some(pid))
            })
            .take(MAX_WINDOW_CHOICES)
            .map(|window| (window.clone(), window_label(window)))
            .unzip()
    }

    pub(crate) fn take_screenshot_request(&mut self) -> Option<Request> {
        let mut request = self.screenshot.pending.take()?;
        if self.session_locked()
            || request.expires <= Instant::now()
            || !peer_waiting(&request.peer)
            || !self.selected_window_live()
        {
            tracing::info!(
                locked = self.session_locked(),
                "Retired a screenshot frame request"
            );
            return None;
        }

        // The Qt confirmation process has exited. Its Wayland disconnect can
        // be dispatched after the request arrives on the other socket. Check
        // mapped windows too: a filtered scene can expose a window previously
        // suppressed by fullscreen.
        if self.mapped_windows.iter().any(|window| {
            window
                .wl_surface()
                .and_then(|surface| surface.client())
                .is_some_and(|client| client.id() == request.review)
        }) {
            self.screenshot.pending = Some(request);
            self.needs_redraw = true;
            return None;
        }
        if let Some(regions) = &mut request.regions {
            regions.extend(self.host_output_regions().map(|(_, region)| region));
            if regions.is_empty() || regions.len() > MAX_CAPTURE_OUTPUTS {
                return None;
            }
        }
        Some(request)
    }
}

fn window_label(window: &Window) -> WindowLabel {
    let (title, application) = if let Some(x11) = window.x11_surface() {
        (x11.title(), x11.class())
    } else {
        window
            .wl_surface()
            .map(|surface| {
                with_states(&surface, |states| {
                    states
                        .data_map
                        .get::<XdgToplevelSurfaceData>()
                        .map(|data| {
                            let data = data.lock().unwrap();
                            (
                                data.title.clone().unwrap_or_default(),
                                data.app_id.clone().unwrap_or_default(),
                            )
                        })
                        .unwrap_or_default()
                })
            })
            .unwrap_or_default()
    };
    fn display_label(text: &str, fallback: &str) -> String {
        let display: String = text.chars().filter(|c| !c.is_control()).take(64).collect();
        if display.trim().is_empty() {
            fallback.to_owned()
        } else {
            display
        }
    }
    WindowLabel {
        title: display_label(&title, "Untitled window"),
        application: display_label(&application, "Application"),
    }
}

impl Request {
    pub(crate) fn display(
        peer: OwnedFd,
        pixels: OwnedFd,
        review: ClientId,
        crop: Rectangle<i32, Physical>,
    ) -> Self {
        Self {
            peer,
            pixels,
            review,
            expires: Instant::now() + FRAME_TIMEOUT,
            regions: None,
            crop: Some(crop),
            window: None,
            omitted_clients: Vec::new(),
        }
    }

    pub(crate) fn waiting(&self) -> bool {
        self.expires > Instant::now() && peer_waiting(&self.peer)
    }

    pub(crate) fn window_snapshot(
        peer: OwnedFd,
        pixels: OwnedFd,
        review: ClientId,
        window: Window,
    ) -> Self {
        Self {
            peer,
            pixels,
            review,
            expires: Instant::now() + FRAME_TIMEOUT,
            regions: None,
            crop: None,
            window: Some(window),
            omitted_clients: Vec::new(),
        }
    }

    pub(crate) fn window(&self) -> Option<&Window> {
        self.window.as_ref()
    }

    pub(crate) fn omitted_clients(&self) -> &[ClientId] {
        &self.omitted_clients
    }

    pub(crate) fn read(
        self,
        renderer: &mut GlesRenderer,
        target: &GlesTarget<'_>,
        size: Size<i32, Physical>,
    ) -> Captured {
        let frame = Rectangle::from_size(size);
        let extent = self.crop.unwrap_or(frame);
        let mapping = (extent.size.w > 0
            && extent.size.h > 0
            && extent.size.w as u64 * extent.size.h as u64 <= MAX_PIXELS
            && frame.contains_rect(extent))
        .then(|| {
            // For display crops the target is an EGL host window. GLES reads
            // from the bottom edge, while the compositor stores top-left extents.
            let x = extent.loc.x;
            let y = size.h - extent.loc.y - extent.size.h;
            renderer
                .copy_framebuffer(
                    target,
                    Rectangle::new((x, y).into(), (extent.size.w, extent.size.h).into()),
                    Fourcc::Abgr8888,
                )
                .map_err(|error| tracing::warn!(%error, "Cannot copy the screenshot framebuffer"))
                .ok()
        })
        .flatten();
        // The GLES renderer uses opposite projections for EGL windows and
        // bound textures. An offscreen texture is already top-first here.
        let reverse_rows =
            self.window.is_none() && mapping.as_ref().is_some_and(TextureMapping::flipped);
        Captured {
            peer: self.peer,
            pixels: self.pixels,
            mapping,
            size: extent.size,
            reverse_rows,
            regions: self.regions,
        }
    }
}

pub(crate) fn read_frame(
    renderer: &mut GlesRenderer,
    mapping: &GlesMapping,
    size: Size<i32, Physical>,
    reverse_rows: bool,
    file: &mut File,
) -> Result<(), Box<dyn std::error::Error>> {
    // This wire format is tightly packed RGBA8888 with the top scanline first.
    let bytes = renderer.map_texture(mapping)?;
    write_frame(bytes, size, reverse_rows, file)
}

pub(crate) fn append_frame_rows(
    bytes: &[u8],
    size: Size<i32, Physical>,
    reverse_rows: bool,
    file: &mut File,
) -> Result<(), Box<dyn std::error::Error>> {
    let stride = size.w as usize * 4;
    if bytes.len() != stride * size.h as usize {
        return Err("The framebuffer layout does not match RGBA8888".into());
    }
    if reverse_rows {
        // Preserve top-first output without a syscall per scanline or a second
        // full-size pixel buffer. Short writes may split a row.
        let mut batch = [IoSlice::new(&[]); 128];
        for block in bytes.rchunks(stride * batch.len()) {
            let rows = &mut batch[..block.len() / stride];
            for (slot, row) in rows.iter_mut().zip(block.chunks_exact(stride).rev()) {
                *slot = IoSlice::new(row);
            }
            let mut pending = rows;
            while !pending.is_empty() {
                match file.write_vectored(pending) {
                    Ok(0) => return Err(std::io::Error::from(std::io::ErrorKind::WriteZero).into()),
                    Ok(n) => IoSlice::advance_slices(&mut pending, n),
                    Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                    Err(e) => return Err(e.into()),
                }
            }
        }
    } else {
        file.write_all(bytes)?;
    }
    Ok(())
}

pub(crate) fn write_frame(
    bytes: &[u8],
    size: Size<i32, Physical>,
    reverse_rows: bool,
    file: &mut File,
) -> Result<(), Box<dyn std::error::Error>> {
    append_frame_rows(bytes, size, reverse_rows, file)?;
    fcntl_add_seals(
        file,
        SealFlags::WRITE | SealFlags::GROW | SealFlags::SHRINK | SealFlags::SEAL,
    )?;
    Ok(())
}

impl Captured {
    pub(crate) fn deliver(self, renderer: &mut GlesRenderer) {
        let Some(mapping) = self.mapping else {
            return;
        };
        // Mapping the pixel buffer may unbind the EGL window. Wait until after
        // submit so the readback cannot destroy the current window surface.
        if let Err(error) = read_frame(
            renderer,
            &mapping,
            self.size,
            self.reverse_rows,
            &mut File::from(self.pixels),
        ) {
            tracing::warn!(%error, "Cannot read the screenshot framebuffer");
            return;
        }
        let mut reply = [self.size.w.to_le_bytes(), self.size.h.to_le_bytes()].concat();
        if let Some(regions) = self.regions {
            for region in regions {
                for edge in [region.loc.x, region.loc.y, region.size.w, region.size.h] {
                    reply.extend(edge.to_le_bytes());
                }
            }
        }
        if let Err(error) = send(
            &self.peer,
            &reply,
            SendFlags::DONTWAIT | SendFlags::NOSIGNAL,
        ) {
            tracing::debug!(%error, "Screenshot receiver closed");
        }
    }
}

pub(crate) fn install(
    handle: &LoopHandle<'static, Luma>,
) -> Result<(), Box<dyn std::error::Error>> {
    let Some(value) = std::env::var_os("LUMA_SCREENSHOT_FD") else {
        return Ok(());
    };
    let fd: RawFd = value
        .to_str()
        .ok_or("Invalid screenshot descriptor")?
        .parse()?;
    if fd < 3
        || !std::fs::metadata(format!("/proc/self/fd/{fd}"))?
            .file_type()
            .is_socket()
    {
        return Err("Screenshot descriptor is not an inherited socket".into());
    }
    // The launcher retains the peer to start a replacement portal backend.
    let socket = unsafe { OwnedFd::from_raw_fd(fd) };
    rustix::io::fcntl_setfd(&socket, rustix::io::FdFlags::CLOEXEC)?;
    handle.insert_source(
        Generic::new(socket, Interest::READ, Mode::Level),
        |_, socket, state| {
            let mut data = [0u8; 21];
            let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(2))];
            let mut ancillary = RecvAncillaryBuffer::new(&mut space);
            let message = match recvmsg(
                socket,
                &mut [IoSliceMut::new(&mut data)],
                &mut ancillary,
                RecvFlags::CMSG_CLOEXEC | RecvFlags::DONTWAIT,
            ) {
                Ok(message) if message.bytes == 0 => {
                    state.close_screenshot_channel();
                    return Ok(PostAction::Remove);
                }
                Ok(message) => message,
                Err(rustix::io::Errno::AGAIN | rustix::io::Errno::INTR) => {
                    return Ok(PostAction::Continue)
                }
                Err(error) => {
                    tracing::warn!(%error, "Screenshot portal channel closed");
                    state.close_screenshot_channel();
                    return Ok(PostAction::Remove);
                }
            };
            if message
                .flags
                .intersects(ReturnFlags::TRUNC | ReturnFlags::CTRUNC)
            {
                return Ok(PostAction::Continue);
            }
            let mut fds = ancillary
                .drain()
                .filter_map(|message| match message {
                    RecvAncillaryMessage::ScmRights(fds) => Some(fds),
                    _ => None,
                })
                .flatten();
            let Some(peer) = fds.next() else {
                return Ok(PostAction::Continue);
            };
            if !peer_waiting(&peer)
                || (data[0] != b'B'
                    && (state.screenshot.backend_lifetime.is_none()
                        || (state.session_locked() && data[0] != b'I')))
            {
                return Ok(PostAction::Continue);
            }
            match (&data[..message.bytes], fds.next(), fds.next()) {
                ([b'B'], Some(lifetime), None) => {
                    if state.register_screenshot_backend(lifetime) {
                        let _ = send(&peer, &[0; 8], SendFlags::DONTWAIT | SendFlags::NOSIGNAL);
                    }
                }
                ([b'G' | b'A'], Some(writer), None)
                    if fstat(&writer).is_ok_and(|info| {
                        FileType::from_raw_mode(info.st_mode) == FileType::Fifo
                    }) && fcntl_getfl(&writer)
                        .is_ok_and(|flags| flags & OFlags::ACCMODE == OFlags::WRONLY) =>
                {
                    let reply = if data[0] == b'G' {
                        // File manager reveals are serialized.
                        state.screenshot.reveal_lifetime = Some(writer);
                        [0; 8]
                    } else {
                        if !state.screenshot.register_choice(writer) {
                            return Ok(PostAction::Continue);
                        }
                        state.session_lock.generation.to_le_bytes()
                    };
                    let _ = send(&peer, &reply, SendFlags::DONTWAIT | SendFlags::NOSIGNAL);
                }
                ([b'I', epoch @ ..], None, None) if epoch.len() == 8 => {
                    let reply: &[u8] = if !state.session_locked()
                        && epoch == state.screenshot.epoch.to_le_bytes()
                        && state.selected_window_live()
                    {
                        epoch
                    } else {
                        &[0]
                    };
                    let _ = send(&peer, reply, SendFlags::DONTWAIT | SendFlags::NOSIGNAL);
                }
                ([b'D', generation @ ..], Some(chooser_socket), None)
                    if generation == state.session_lock.generation.to_le_bytes() =>
                {
                    if state.attach_application_chooser(chooser_socket) {
                        let _ = send(&peer, &[0; 8], SendFlags::DONTWAIT | SendFlags::NOSIGNAL);
                    }
                }
                ([b'F', identity @ ..], Some(chooser_socket), None) if identity.len() == 20 => {
                    let xid = u32::from_le_bytes(identity[..4].try_into().unwrap());
                    let pid = i32::from_le_bytes(identity[4..8].try_into().unwrap());
                    let birth = u64::from_le_bytes(identity[8..16].try_into().unwrap());
                    let chooser_pid = i32::from_le_bytes(identity[16..20].try_into().unwrap());
                    if state.attach_x11_file_chooser(chooser_socket, xid, pid, birth, chooser_pid) {
                        let _ = send(&peer, &[0; 8], SendFlags::DONTWAIT | SendFlags::NOSIGNAL);
                    }
                }
                ([b'P', requester @ ..], Some(review_socket), None)
                    if matches!(requester.len(), 0 | 4) && state.screenshot.pending.is_none() =>
                {
                    let omitted_clients = requester
                        .try_into()
                        .ok()
                        .map(i32::from_le_bytes)
                        .map_or_else(Vec::new, |pid| state.screenshot_requester_clients(pid));
                    if !state.attach_screenshot_review(
                        review_socket,
                        ReviewKind::Consent { omitted_clients },
                    ) {
                        return Ok(PostAction::Continue);
                    }
                    state.screenshot.invalidate();
                    tracing::info!(
                        epoch = state.screenshot.epoch,
                        "Registered screenshot consent surface"
                    );
                    let _ = send(
                        &peer,
                        &state.screenshot.epoch.to_le_bytes(),
                        SendFlags::DONTWAIT | SendFlags::NOSIGNAL,
                    );
                }
                ([b'L', pid @ ..], Some(review_socket), None)
                    if pid.len() == 4 && state.screenshot.pending.is_none() =>
                {
                    let requester = i32::from_le_bytes(pid.try_into().unwrap());
                    let (windows, labels) = state.window_choices(Some(requester));
                    let Ok(labels) = serde_json::to_vec(&labels) else {
                        return Ok(PostAction::Continue);
                    };
                    if !state
                        .attach_screenshot_review(review_socket, ReviewKind::WindowList(windows))
                    {
                        return Ok(PostAction::Continue);
                    }
                    state.screenshot.invalidate();
                    let mut reply = state.screenshot.epoch.to_le_bytes().to_vec();
                    reply.extend(labels);
                    let _ = send(&peer, &reply, SendFlags::DONTWAIT | SendFlags::NOSIGNAL);
                }
                ([opcode @ (b'S' | b'T'), epoch @ ..], Some(pixels), None)
                    if epoch == state.screenshot.epoch.to_le_bytes()
                        && state.screenshot.pending.is_none() =>
                {
                    if let Some(review) = state
                        .screenshot
                        .review
                        .take_if(|review| matches!(review.kind, ReviewKind::Consent { .. }))
                    {
                        let ReviewKind::Consent { omitted_clients } = review.kind else {
                            unreachable!()
                        };
                        tracing::info!(
                            epoch = state.screenshot.epoch,
                            "Queued a screenshot frame request"
                        );
                        state.screenshot.pending = Some(Request {
                            peer,
                            pixels,
                            review: review.client,
                            expires: Instant::now() + FRAME_TIMEOUT,
                            regions: (*opcode == b'T').then(Vec::new),
                            crop: None,
                            window: None,
                            omitted_clients,
                        });
                        state.needs_redraw = true;
                    }
                }
                ([b'W', payload @ ..], Some(pixels), None)
                    if payload.len() == 16
                        && payload[..8] == state.screenshot.epoch.to_le_bytes()
                        && state.screenshot.pending.is_none() =>
                {
                    let choice = u64::from_le_bytes(payload[8..].try_into().unwrap());
                    if let Some(review) = state
                        .screenshot
                        .review
                        .take_if(|review| matches!(review.kind, ReviewKind::WindowList(_)))
                    {
                        let ReviewKind::WindowList(windows) = review.kind else {
                            unreachable!()
                        };
                        if let Some(window) = usize::try_from(choice)
                            .ok()
                            .and_then(|index| windows.get(index))
                            .filter(|window| state.window_capture_candidate(window))
                        {
                            state.screenshot.selected_window = Some(window.clone());
                            state.screenshot.pending = Some(Request::window_snapshot(
                                peer,
                                pixels,
                                review.client,
                                window.clone(),
                            ));
                            state.needs_redraw = true;
                        }
                    }
                }
                ([b'V', epoch @ ..], Some(review_socket), None)
                    if epoch == state.screenshot.epoch.to_le_bytes()
                        && state.screenshot.pending.is_none()
                        && state.screenshot.review.is_none()
                        && state.selected_window_live() =>
                {
                    if state.attach_screenshot_review(review_socket, ReviewKind::Region) {
                        let _ = send(&peer, epoch, SendFlags::DONTWAIT | SendFlags::NOSIGNAL);
                    }
                }
                ([b'C', epoch @ ..], None, None)
                    if epoch == state.screenshot.epoch.to_le_bytes()
                        && state.selected_window_live() =>
                {
                    if state
                        .screenshot
                        .review
                        .take_if(|review| matches!(review.kind, ReviewKind::Region))
                        .is_some()
                    {
                        let _ = send(&peer, epoch, SendFlags::DONTWAIT | SendFlags::NOSIGNAL);
                    }
                }
                _ => tracing::info!(bytes = message.bytes, "Rejected a screenshot portal packet"),
            }
            Ok(PostAction::Continue)
        },
    )?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use rustix::fs::{memfd_create, MemfdFlags};
    use std::os::unix::fs::FileExt;

    #[test]
    fn concurrent_choices_only_reuse_retired_slots() {
        let _no_spawn = crate::TEST_PROCESS_SPAWN.read().unwrap();
        let mut portal = Screenshot::default();
        let mut readers = Vec::new();
        for _ in 0..MAX_CHOICE_LIFETIMES {
            let (reader, writer) = rustix::pipe::pipe().unwrap();
            assert!(portal.register_choice(writer));
            readers.push(reader);
        }
        let (last, extra) = rustix::pipe::pipe().unwrap();
        assert!(!portal.register_choice(extra));
        assert_eq!(rustix::io::read(&last, &mut [0u8; 1]).unwrap(), 0);
        drop(readers.remove(1));
        let (reader, writer) = rustix::pipe::pipe().unwrap();
        assert!(portal.register_choice(writer));
        readers.push(reader);
        let mut fds: Vec<_> = readers
            .iter()
            .map(|fd| PollFd::new(fd, PollFlags::IN))
            .collect();
        assert_eq!(poll(&mut fds, Some(&Default::default())), Ok(0));
        portal.choice_lifetimes.clear();
        assert_eq!(poll(&mut fds, Some(&Default::default())), Ok(readers.len()));
        assert!(fds.iter().all(|fd| fd.revents().contains(PollFlags::HUP)));
    }

    #[test]
    fn sealed_frame_preserves_scanlines_across_batch_boundaries() {
        for height in [1, 127, 128, 129, 1424] {
            let pixels: Vec<_> = (0..height * 3u32).flat_map(u32::to_le_bytes).collect();
            for reverse in [false, true] {
                let flags = MemfdFlags::CLOEXEC | MemfdFlags::ALLOW_SEALING;
                let mut file = File::from(memfd_create("frame-test", flags).unwrap());
                write_frame(&pixels, (3, height as i32).into(), reverse, &mut file).unwrap();
                assert!(file.write_at(&[1], 0).is_err());
                let mut output = vec![0; pixels.len()];
                file.read_exact_at(&mut output, 0).unwrap();
                for (y, row) in output.as_chunks::<12>().0.iter().enumerate() {
                    let src = if reverse { height as usize - 1 - y } else { y };
                    assert_eq!(row, &pixels[src * 12..][..12]);
                }
            }
        }
    }
}
