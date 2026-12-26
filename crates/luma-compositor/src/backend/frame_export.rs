//! A launcher-owned, pull-based channel for the private headless display.
//! Only the final scene (including the lock screen) may be sent here.
use std::{
    cell::Cell,
    fs::File,
    io::IoSlice,
    mem::MaybeUninit,
    os::{
        fd::{AsFd, FromRawFd, OwnedFd, RawFd},
        unix::fs::{FileTypeExt, MetadataExt},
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
    utils::{Clock, Monotonic, Physical, Rectangle, Size},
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
    trace_delivery: bool,
}

impl FrameExport {
    pub fn install(
        handle: &LoopHandle<'static, Luma>,
        supports_export: bool,
    ) -> Result<Option<Self>, Error> {
        let Some(value) = std::env::var_os("LUMA_HEADLESS_FRAME_FD") else {
            return Ok(None);
        };
        let fd: RawFd = value.to_str().ok_or("Invalid frame descriptor")?.parse()?;
        if !supports_export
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
            trace_delivery: std::env::var_os("LUMA_TRACE_DELIVERY")
                .is_some_and(|v| v == "segments"),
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
        bands: Option<[Rectangle<i32, Physical>; 2]>,
        trace: bool,
    ) -> Result<Option<ExportTiming>, ExportSkip> {
        let bands = bands.filter(|_| {
            self.request.get() == Some(b'N')
                && self.last_size.get() == Some(size)
                && self.pending_damage.get().is_none()
        });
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
        let regions = bands
            .as_ref()
            .map_or(std::slice::from_ref(&region), |b| &b[..]);
        self.send_frame(renderer, target, size, regions, request, trace)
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
        regions: &[Rectangle<i32, Physical>],
        request: u8,
        trace: bool,
    ) -> Result<Option<ExportTiming>, Error> {
        // A sealed memfd has the same inode at both ends of the channel.
        // Keep the wire header and normal metrics unchanged for diagnostic runs.
        let trace_start = self
            .trace_delivery
            .then(|| Clock::<Monotonic>::new().now().as_micros());
        let start = (trace || self.trace_delivery).then(Instant::now);
        let mut pixels = File::from(memfd_create(
            "luma-output",
            MemfdFlags::CLOEXEC | MemfdFlags::ALLOW_SEALING,
        )?);
        let (mut copied, mut readback, mut count, mut reversed) = (0, 0, 0, false);
        for (index, region) in regions.iter().enumerate() {
            let begin = start.is_some().then(Instant::now);
            let mapping = renderer.copy_framebuffer(
                target,
                Rectangle::new(
                    (region.loc.x, size.h - region.loc.y - region.size.h).into(),
                    (region.size.w, region.size.h).into(),
                ),
                Fourcc::Abgr8888,
            )?;
            if let Some(t) = begin {
                copied += micros(t.elapsed());
            }
            let bytes = renderer.map_texture(&mapping)?;
            if let Some(t) = begin {
                readback += micros(t.elapsed());
            }
            count += region.size.w as u64 * region.size.h as u64;
            reversed = mapping.flipped();
            if index + 1 == regions.len() {
                crate::screenshot::write_frame(bytes, region.size, reversed, &mut pixels)?;
            } else {
                crate::screenshot::append_frame_rows(bytes, region.size, reversed, &mut pixels)?;
            }
        }
        let mut header = [request; 9];
        header[1..5].copy_from_slice(&size.w.to_le_bytes());
        header[5..].copy_from_slice(&size.h.to_le_bytes());
        let partial = match regions {
            [a, b] => Some((b'B', [a.loc.y, a.size.h, b.loc.y, b.size.h])),
            [r] if *r != Rectangle::from_size(size) => {
                Some((b'P', [r.loc.x, r.loc.y, r.size.w, r.size.h]))
            }
            [_] => None,
            _ => return Err("Invalid headless frame region count".into()),
        };
        if let Some((kind, bounds)) = partial {
            header[0] = kind;
            for (dst, value) in header[1..].as_chunks_mut::<2>().0.iter_mut().zip(bounds) {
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
        let timing = start.map(|start| ExportTiming {
            readback_us: readback,
            copy_framebuffer_us: copied,
            publish_us: micros(start.elapsed()).saturating_sub(readback),
            reversed,
            pixels: count,
        });
        if let Some(begin) = trace_start {
            let end = Clock::<Monotonic>::new().now().as_micros();
            if let Ok(info) = pixels.metadata() {
                eprintln!(
                    "delivery_export {} {begin} {end} {copied} {readback} {count}",
                    info.ino()
                );
            }
        }
        Ok(timing.filter(|_| trace))
    }
}
