//! A launcher-owned, pull-based channel for the private headless display.
//! Only the final scene (including the lock screen) may be sent here.
use std::{
    cell::{Cell, RefCell},
    fs::File,
    io::IoSlice,
    mem::MaybeUninit,
    os::{
        fd::{AsFd, AsRawFd, FromRawFd, OwnedFd, RawFd},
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
            ExportMem, Renderer, TextureMapping,
        },
    },
    reexports::calloop::{
        generic::Generic, Interest, LoopHandle, Mode, PostAction, RegistrationToken,
    },
    utils::{Clock, Monotonic, Physical, Rectangle, Size},
};

use crate::{
    frame_trace::{micros, ExportSkip, ExportTiming},
    Luma,
};
use std::time::Instant;

type Error = Box<dyn std::error::Error>;

mod recovery;

pub(super) struct FrameExport {
    socket: RefCell<Option<Rc<OwnedFd>>>,
    registration: Cell<Option<RegistrationToken>>,
    request: Cell<Option<u8>>,
    request_owner: Cell<Option<u64>>,
    pending_damage: Cell<Option<Rectangle<i32, Physical>>>,
    last_size: Cell<Option<Size<i32, Physical>>>,
    trace_delivery: bool,
    software: bool,
}

fn inherited_socket(fd: RawFd) -> Result<OwnedFd, Error> {
    if fd < 3
        || !std::fs::metadata(format!("/proc/self/fd/{fd}"))?
            .file_type()
            .is_socket()
    {
        return Err("Frame export requires a private headless socket".into());
    }
    // SAFETY: the launcher transfers this dedicated socket endpoint to Core.
    let socket = unsafe { OwnedFd::from_raw_fd(fd) };
    rustix::io::fcntl_setfd(&socket, rustix::io::FdFlags::CLOEXEC)?;
    Ok(socket)
}

// Large software readbacks can allocate and fault a whole transfer
// buffer per frame. Limit the live staging area to 32 rows and preserve
// top-to-bottom output. Small updates and GPU transfers stay in one piece.
fn readback_strips(
    region: Rectangle<i32, Physical>,
    software: bool,
) -> impl Iterator<Item = Rectangle<i32, Physical>> {
    const MIB_PIXELS: i32 = 1024 * 1024 / 4;
    let step = if software && region.size.w.saturating_mul(region.size.h) >= MIB_PIXELS {
        32
    } else {
        region.size.h.max(1)
    };
    (0..region.size.h)
        .step_by(step as usize)
        .map(move |offset| {
            let mut part = region;
            part.loc.y += offset;
            part.size.h = step.min(region.size.h - offset);
            part
        })
}

impl FrameExport {
    pub fn install(state: &mut Luma, supports_export: bool) -> Result<Option<Rc<Self>>, Error> {
        let recovery = std::env::var_os("LUMA_HEADLESS_RECOVERY_FD");
        let Some(value) = std::env::var_os("LUMA_HEADLESS_FRAME_FD") else {
            if recovery.is_some() {
                return Err("Headless recovery requires frame export".into());
            }
            return Ok(None);
        };
        if !supports_export {
            return Err("Frame export requires a private headless socket".into());
        }
        let fd: RawFd = value.to_str().ok_or("Invalid frame descriptor")?.parse()?;
        let socket = inherited_socket(fd)?;
        let exporter = Rc::new(Self {
            socket: RefCell::default(),
            registration: Cell::default(),
            request: Cell::default(),
            request_owner: Cell::default(),
            pending_damage: Cell::default(),
            last_size: Cell::default(),
            software: std::env::var_os("LIBGL_ALWAYS_SOFTWARE").is_some_and(|v| v == "1"),
            trace_delivery: std::env::var_os("LUMA_TRACE_DELIVERY")
                .is_some_and(|v| v == "segments"),
        });
        if let Some(value) = recovery {
            let control: RawFd = value
                .to_str()
                .ok_or("Invalid recovery descriptor")?
                .parse()?;
            if control == fd {
                return Err("Headless recovery needs a separate socket".into());
            }
            recovery::install(state, exporter.clone(), inherited_socket(control)?, &socket)?;
        }
        exporter.attach(&state.loop_handle, socket)?;
        state.narrow_headless_input = exporter.software;
        Ok(Some(exporter))
    }

    fn attach(
        self: &Rc<Self>,
        handle: &LoopHandle<'static, Luma>,
        socket: OwnedFd,
    ) -> Result<(), Error> {
        if self.socket.borrow().is_some() {
            return Err("Previous headless socket still attached".into());
        }
        let socket = Rc::new(socket);
        let exporter = self.clone();
        let token = handle.insert_source(
            Generic::new(socket.clone(), Interest::READ, Mode::Level),
            move |_, channel, state: &mut Luma| {
                // A retired registration must never mutate the new channel.
                if exporter
                    .socket
                    .borrow()
                    .as_ref()
                    .is_none_or(|s| s.as_raw_fd() != channel.as_fd().as_raw_fd())
                {
                    return Ok(PostAction::Remove);
                }
                let mut cmd = [0u8; 2];
                match recv(channel.as_fd(), &mut cmd, RecvFlags::DONTWAIT) {
                    Ok((1, _)) if matches!(cmd[0], b'F' | b'N') => {
                        // F requests a fresh frame on connect. N waits for a change.
                        // Coalesce any updates while the exporter was busy.
                        exporter.request.set(Some(cmd[0]));
                        if cmd[0] == b'F' {
                            exporter
                                .request_owner
                                .set(state.remote_input.capture_requested());
                        }
                        state.needs_redraw |=
                            cmd[0] == b'F' || exporter.pending_damage.get().is_some();
                    }
                    // The viewer retired. Keep accumulated damage and any fresh
                    // connection's F, including its recovery authorization.
                    Ok((1, _)) if cmd[0] == b'D' => {
                        if exporter.request.get() == Some(b'N') {
                            exporter.request.set(None);
                        }
                    }
                    Err(rustix::io::Errno::AGAIN | rustix::io::Errno::INTR) => {}
                    _ => {
                        exporter.registration.take();
                        exporter.disconnect();
                        let effect = state.remote_input.capture_closed();
                        state.apply_remote_input_effect(effect);
                        return Ok(PostAction::Remove);
                    }
                }
                Ok(PostAction::Continue)
            },
        )?;
        self.registration.set(Some(token));
        self.socket.replace(Some(socket));
        Ok(())
    }

    fn detach(&self, handle: &LoopHandle<'static, Luma>) {
        if let Some(token) = self.registration.take() {
            handle.remove(token);
        }
        self.disconnect();
    }

    fn disconnect(&self) {
        if let Some(socket) = self.socket.take() {
            let _ = shutdown(socket.as_fd(), Shutdown::Both);
        }
        self.request.set(None);
        self.request_owner.set(None);
        self.pending_damage.set(None);
        self.last_size.set(None);
    }

    // Leave pending capture control, errors and EOF to the normal loop.
    pub(super) fn channel_quiet(&self) -> bool {
        use rustix::event::{poll, PollFd, PollFlags};
        self.socket.borrow().as_deref().is_some_and(|socket| {
            poll(
                &mut [PollFd::new(socket, PollFlags::IN | PollFlags::RDHUP)],
                Some(&Default::default()),
            ) == Ok(0)
        })
    }

    pub fn full_requested(&self) -> bool {
        self.request.get() == Some(b'F')
    }

    // Pointer shape can change without any damage or outstanding frame pull.
    // The private seqpacket channel preserves boundaries with frame descriptors.
    pub fn cursor(&self, name: &str) {
        let socket = self.socket.borrow();
        let Some(socket) = socket.as_ref() else {
            return;
        };
        let mut packet = [0u8; 17];
        packet[0] = b'C';
        if name.len() <= 16 {
            packet[1..1 + name.len()].copy_from_slice(name.as_bytes());
        }
        let _ = rustix::net::send(
            socket.as_fd(),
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
    ) -> Result<(Option<ExportTiming>, Option<u64>), ExportSkip> {
        if self.socket.borrow().is_none() {
            return Err(ExportSkip::AwaitingRequest);
        }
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
        let owner = self.request_owner.take().filter(|_| request == b'F');
        self.send_frame(renderer, target, size, regions, request, trace)
            .map(|timing| (timing, owner))
            .map_err(|error| {
                tracing::error!(%error, "Cannot deliver headless frame");
                if let Some(socket) = self.socket.borrow().as_ref() {
                    let _ = shutdown(socket.as_fd(), Shutdown::Both);
                }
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
        if regions.iter().any(|region| region.size.is_empty()) {
            return Err("Empty headless frame region".into());
        }
        let mut chunks = regions
            .iter()
            .flat_map(|region| readback_strips(*region, self.software))
            .peekable();
        while let Some(region) = chunks.next() {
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
            if chunks.peek().is_none() {
                crate::screenshot::write_frame(bytes, region.size, reversed, &mut pixels)?;
            } else {
                crate::screenshot::append_frame_rows(bytes, region.size, reversed, &mut pixels)?;
                // Smithay defers destruction until the next cleanup. Release
                // this mapping before allocating the next transfer buffer.
                if self.software {
                    drop(mapping);
                    renderer.cleanup_texture_cache()?;
                }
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
        let socket = self.socket.borrow();
        let sent = sendmsg(
            socket.as_ref().ok_or("No headless socket")?.as_fd(),
            &[IoSlice::new(&header)],
            &mut ancillary,
            SendFlags::DONTWAIT | SendFlags::NOSIGNAL,
        )?;
        if sent != header.len() {
            return Err("Incomplete headless frame".into());
        }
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_large_software_readbacks_are_split_and_preserve_row_order() {
        for (width, height) in [(1666, 920), (2240, 1512), (1024, 256), (1024, 255), (3, 7)] {
            let whole = Rectangle::new((13, 47).into(), (width, height).into());
            assert!(readback_strips(whole, false).eq([whole]));
            if width * height < 256 * 1024 {
                assert!(readback_strips(whole, true).eq([whole]));
                continue;
            }
            let mut next = whole.loc.y;
            for part in readback_strips(whole, true) {
                assert_eq!((part.loc.x, part.size.w), (whole.loc.x, whole.size.w));
                assert_eq!(part.loc.y, next);
                assert!((1..=32).contains(&part.size.h));
                next += part.size.h;
            }
            assert_eq!(next, whole.loc.y + height);
        }
    }
}
