//! A launcher-owned, pull-based channel for the private headless display.
//! Only the final scene (including the lock screen) may be sent here.
use std::{
    cell::Cell,
    fs::File,
    io::IoSlice,
    mem::MaybeUninit,
    os::{
        fd::{AsFd, FromRawFd, OwnedFd, RawFd},
        unix::fs::FileTypeExt,
    },
    rc::Rc,
};

use rustix::{
    fs::{memfd_create, MemfdFlags},
    net::{
        recv, sendmsg, shutdown, RecvFlags, SendAncillaryBuffer, SendAncillaryMessage, SendFlags,
        Shutdown,
    },
};
use smithay::{
    backend::{
        allocator::Fourcc,
        renderer::{
            gles::{GlesRenderer, GlesTarget},
            ExportMem, TextureMapping,
        },
    },
    reexports::calloop::{generic::Generic, Interest, LoopHandle, Mode, PostAction},
    utils::{Physical, Rectangle, Size},
};

use crate::{
    frame_trace::{micros, ExportSkip, ExportTiming},
    Luma,
};
use std::time::Instant;

type Error = Box<dyn std::error::Error>;

pub(super) struct FrameExport {
    socket: Rc<OwnedFd>,
    request: Rc<Cell<Option<u8>>>,
    pending_damage: Rc<Cell<Option<Rectangle<i32, Physical>>>>,
    last_size: Cell<Option<Size<i32, Physical>>>,
}

impl FrameExport {
    pub fn install(
        handle: &LoopHandle<'static, Luma>,
        headless: bool,
    ) -> Result<Option<Self>, Error> {
        let Some(value) = std::env::var_os("LUMA_HEADLESS_FRAME_FD") else {
            return Ok(None);
        };
        let fd: RawFd = value.to_str().ok_or("Invalid frame descriptor")?.parse()?;
        if !headless
            || fd < 3
            || !std::fs::metadata(format!("/proc/self/fd/{fd}"))?
                .file_type()
                .is_socket()
        {
            return Err("Frame export requires a private headless socket".into());
        }
        // SAFETY: the launcher transfers this dedicated socket endpoint to Core.
        let socket = unsafe { OwnedFd::from_raw_fd(fd) };
        rustix::io::fcntl_setfd(&socket, rustix::io::FdFlags::CLOEXEC)?;
        let socket = Rc::new(socket);
        let pending = Rc::new(Cell::new(None));
        let pending_damage = Rc::new(Cell::new(None));
        let request = pending.clone();
        let changed = pending_damage.clone();
        handle.insert_source(
            Generic::new(socket.clone(), Interest::READ, Mode::Level),
            move |_, channel, state: &mut Luma| {
                let mut cmd = [0u8; 2];
                match recv(channel.as_fd(), &mut cmd, RecvFlags::DONTWAIT) {
                    Ok((1, _)) if matches!(cmd[0], b'F' | b'N') => {
                        // F requests a fresh frame on connect. N waits for a change.
                        // Coalesce any updates while the exporter was busy.
                        request.set(Some(cmd[0]));
                        state.needs_redraw |= cmd[0] == b'F' || changed.get().is_some();
                    }
                    Err(rustix::io::Errno::AGAIN) => {}
                    _ => {
                        request.set(None);
                        let _ = shutdown(channel.as_fd(), Shutdown::Both);
                        return Ok(PostAction::Remove);
                    }
                }
                Ok(PostAction::Continue)
            },
        )?;
        Ok(Some(Self {
            socket,
            request: pending,
            pending_damage,
            last_size: Cell::new(None),
        }))
    }

    // Pointer shape can change without any damage or outstanding frame pull.
    // The private seqpacket channel preserves boundaries with frame descriptors.
    pub fn cursor(&self, name: &str) {
        let mut packet = [0u8; 17];
        packet[0] = b'C';
        if name.len() <= 16 {
            packet[1..1 + name.len()].copy_from_slice(name.as_bytes());
        }
        let _ = rustix::net::send(
            self.socket.as_fd(),
            &packet,
            SendFlags::DONTWAIT | SendFlags::NOSIGNAL,
        );
    }

    pub fn present(
        &self,
        renderer: &mut GlesRenderer,
        target: &GlesTarget<'_>,
        size: Size<i32, Physical>,
        damage: Option<Rectangle<i32, Physical>>,
        trace: bool,
    ) -> Result<Option<ExportTiming>, ExportSkip> {
        let full = Rectangle::from_size(size);
        // Damage is relative to the last draw, not the last delivered frame.
        // Never reuse a baseline across a resize or a new viewer.
        let region = if self.request.get() == Some(b'F') || self.last_size.get() != Some(size) {
            full
        } else {
            self.pending_damage
                .take()
                .into_iter()
                .chain(damage)
                .reduce(|a, b| a.merge(b))
                .and_then(|region| region.intersection(full))
                .ok_or(ExportSkip::NoDamage)?
        };
        let Some(request) = self.request.take() else {
            self.pending_damage.set(Some(region));
            return Err(ExportSkip::AwaitingRequest);
        };
        self.pending_damage.set(None);
        self.last_size.set(Some(size));
        self.send_frame(renderer, target, size, region, request, trace)
            .map_err(|error| {
                tracing::error!(%error, "Cannot deliver headless frame");
                let _ = shutdown(self.socket.as_fd(), Shutdown::Both);
                ExportSkip::DeliveryFailed
            })
    }

    fn send_frame(
        &self,
        renderer: &mut GlesRenderer,
        target: &GlesTarget<'_>,
        size: Size<i32, Physical>,
        region: Rectangle<i32, Physical>,
        request: u8,
        trace: bool,
    ) -> Result<Option<ExportTiming>, Error> {
        let start = trace.then(Instant::now);
        let mapping = renderer.copy_framebuffer(
            target,
            Rectangle::new(
                (region.loc.x, size.h - region.loc.y - region.size.h).into(),
                (region.size.w, region.size.h).into(),
            ),
            Fourcc::Abgr8888,
        )?;
        // The copy can already wait for rendering on software drivers.
        // Keep it separate from the subsequent CPU mapping in the trace.
        let copied = start.map(|start| micros(start.elapsed()));
        let bytes = renderer.map_texture(&mapping)?;
        let mapped = start.map(|start| (micros(start.elapsed()), Instant::now()));
        let mut pixels = File::from(memfd_create(
            "luma-output",
            MemfdFlags::CLOEXEC | MemfdFlags::ALLOW_SEALING,
        )?);
        crate::screenshot::write_frame(bytes, region.size, mapping.flipped(), &mut pixels)?;
        let mut header = [request; 9];
        header[1..5].copy_from_slice(&size.w.to_le_bytes());
        header[5..].copy_from_slice(&size.h.to_le_bytes());
        if region != Rectangle::from_size(size) {
            header[0] = b'P';
            let bounds = [region.loc.x, region.loc.y, region.size.w, region.size.h];
            for (dst, value) in header[1..].chunks_exact_mut(2).zip(bounds) {
                dst.copy_from_slice(&u16::try_from(value)?.to_le_bytes());
            }
        }
        let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(1))];
        let mut ancillary = SendAncillaryBuffer::new(&mut space);
        let fds = [pixels.as_fd()];
        if !ancillary.push(SendAncillaryMessage::ScmRights(&fds)) {
            return Err("No space for headless frame descriptor".into());
        }
        sendmsg(
            self.socket.as_fd(),
            &[IoSlice::new(&header)],
            &mut ancillary,
            SendFlags::DONTWAIT | SendFlags::NOSIGNAL,
        )?;
        Ok(mapped.map(|(readback_us, published)| ExportTiming {
            readback_us,
            copy_framebuffer_us: copied.unwrap(),
            publish_us: micros(published.elapsed()),
            reversed: mapping.flipped(),
            pixels: region.size.w as u64 * region.size.h as u64,
        }))
    }
}
