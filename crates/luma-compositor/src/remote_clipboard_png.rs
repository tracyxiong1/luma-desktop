//! Side channel for clipboard bytes. The control lease authorizes each packet.
use std::{
    fs::{self, File, Permissions},
    io::{self, IoSliceMut, Read, Seek, Write},
    mem::MaybeUninit,
    os::{
        fd::{AsFd, OwnedFd},
        unix::{fs::PermissionsExt, net::UnixDatagram},
    },
    path::PathBuf,
    sync::Arc,
    time::{Duration, Instant},
};

use calloop::{generic::Generic, Interest, LoopHandle, Mode, PostAction, RegistrationToken};
use rustix::{
    fs::{fcntl_add_seals, fcntl_get_seals, SealFlags},
    net::{recvmsg, sockopt, RecvAncillaryBuffer, RecvAncillaryMessage, RecvFlags, ReturnFlags},
    pipe::{self, PipeFlags},
};

use crate::Luma;

pub(crate) const PNG: &str = "image/png";
pub(crate) const PNG_MAX_BYTES: usize = 4 * 1024 * 1024;
pub(crate) const PNG_TIMEOUT: Duration = Duration::from_secs(4);
pub(crate) const PNG_SIGNATURE: &[u8; 8] = b"\x89PNG\r\n\x1a\n";
const SEALS: SealFlags = SealFlags::WRITE
    .union(SealFlags::SHRINK)
    .union(SealFlags::GROW)
    .union(SealFlags::SEAL);
const UNAVAILABLE: &str = "clipboard_image_unavailable";
const EXPIRED: &str = "clipboard_read_expired";

#[derive(Default)]
pub(crate) struct PngClipboard {
    channel: Option<UnixDatagram>,
    capture: Option<Capture>,
    next_delivery: u64,
    deliveries: Vec<Delivery>,
}

struct Capture {
    ticket: u64,
    watch: Option<RegistrationToken>,
    expires: Instant,
    file: File,
    size: usize,
    result: Option<Result<usize, &'static str>>,
}

struct Delivery {
    id: u64,
    watch: RegistrationToken,
    expires: Instant,
}

impl PngClipboard {
    pub(crate) fn bind(&mut self) -> io::Result<()> {
        let path = std::env::var_os("XDG_RUNTIME_DIR")
            .map(PathBuf::from)
            .ok_or_else(|| io::Error::new(io::ErrorKind::NotFound, "XDG_RUNTIME_DIR"))?
            .join("clipboard-png.sock");
        let channel = UnixDatagram::bind(&path)?;
        fs::set_permissions(path, Permissions::from_mode(0o600))?;
        sockopt::set_socket_passcred(&channel, true)?;
        self.channel = Some(channel);
        Ok(())
    }

    pub(crate) fn drain_packets(&self) {
        if let Some(channel) = &self.channel {
            let mut data = [0; 32];
            for _ in 0..32 {
                // No ancillary buffer is supplied. The kernel closes rights
                // attached to these discarded packets.
                if recvmsg(
                    channel,
                    &mut [IoSliceMut::new(&mut data)],
                    &mut RecvAncillaryBuffer::default(),
                    RecvFlags::DONTWAIT,
                )
                .is_err()
                {
                    break;
                }
            }
        }
    }

    pub(crate) fn file(&self, packet: &str, pid: i32) -> Result<File, &'static str> {
        let channel = self.channel.as_ref().ok_or(UNAVAILABLE)?;
        if packet.len() != 32 || !packet.bytes().all(|byte| byte.is_ascii_hexdigit()) {
            return Err(UNAVAILABLE);
        }
        for _ in 0..32 {
            let mut data = [0; 32];
            let mut space =
                [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(1), ScmCredentials(1))];
            let mut ancillary = RecvAncillaryBuffer::new(&mut space);
            let message = recvmsg(
                channel,
                &mut [IoSliceMut::new(&mut data)],
                &mut ancillary,
                RecvFlags::DONTWAIT | RecvFlags::CMSG_CLOEXEC,
            )
            .map_err(|_| UNAVAILABLE)?;
            if message.bytes != data.len()
                || message
                    .flags
                    .intersects(ReturnFlags::TRUNC | ReturnFlags::CTRUNC)
                || data != packet.as_bytes()
            {
                continue;
            }
            let mut file = None;
            let mut sender = None;
            for attachment in ancillary.drain() {
                match attachment {
                    RecvAncillaryMessage::ScmRights(mut rights) => {
                        file = rights.next().filter(|_| rights.next().is_none());
                    }
                    RecvAncillaryMessage::ScmCredentials(cred) => {
                        sender = Some(cred.pid.as_raw_pid())
                    }
                    _ => {}
                }
            }
            if sender == Some(pid) {
                return file.map(File::from).ok_or(UNAVAILABLE);
            }
        }
        Err(UNAVAILABLE)
    }

    pub(crate) fn sealed_size(file: &File) -> Result<u64, &'static str> {
        if !fcntl_get_seals(file).is_ok_and(|flags| flags.contains(SEALS)) {
            return Err(UNAVAILABLE);
        }
        Ok(file.metadata().map_err(|_| UNAVAILABLE)?.len())
    }

    pub(crate) fn read_import(mut file: File) -> Result<Arc<[u8]>, &'static str> {
        let size = Self::sealed_size(&file)?;
        if !(45..=PNG_MAX_BYTES as u64).contains(&size) {
            return Err("clipboard_image_size");
        }
        let mut bytes = Vec::with_capacity(size as usize);
        file.rewind().map_err(|_| UNAVAILABLE)?;
        Read::by_ref(&mut file)
            .take(size)
            .read_to_end(&mut bytes)
            .map_err(|_| UNAVAILABLE)?;
        if bytes.len() != size as usize || !bytes.starts_with(PNG_SIGNATURE) {
            return Err("clipboard_image_format");
        }
        Ok(bytes.into())
    }

    pub(crate) fn check_target(file: &File) -> Result<(), &'static str> {
        if fcntl_get_seals(file).is_ok_and(|flags| flags.is_empty())
            && file.metadata().is_ok_and(|metadata| metadata.len() == 0)
        {
            Ok(())
        } else {
            Err(UNAVAILABLE)
        }
    }

    pub(crate) fn write_payload(mut file: File, bytes: &[u8]) -> Result<usize, &'static str> {
        file.write_all(bytes).map_err(|_| UNAVAILABLE)?;
        fcntl_add_seals(&file, SEALS).map_err(|_| UNAVAILABLE)?;
        Ok(bytes.len())
    }

    pub(crate) fn receive(
        &mut self,
        handle: &LoopHandle<'static, Luma>,
        file: File,
        ticket: u64,
    ) -> Result<OwnedFd, &'static str> {
        let (read, write) = pipe::pipe_with(PipeFlags::CLOEXEC).map_err(|_| UNAVAILABLE)?;
        let flags = rustix::fs::fcntl_getfl(&read).map_err(|_| UNAVAILABLE)?;
        rustix::fs::fcntl_setfl(&read, flags | rustix::fs::OFlags::NONBLOCK)
            .map_err(|_| UNAVAILABLE)?;
        let watch = handle
            .insert_source(
                Generic::new(read, Interest::READ, Mode::Level),
                move |_, fd, state| {
                    let Some(capture) = state.remote_clipboard.png.capture.as_mut() else {
                        return Ok(PostAction::Remove);
                    };
                    if capture.ticket != ticket {
                        return Ok(PostAction::Remove);
                    }
                    if let Some(result) = capture.drain(fd.as_fd()) {
                        capture.result = Some(result);
                        capture.watch = None;
                        Ok(PostAction::Remove)
                    } else {
                        Ok(PostAction::Continue)
                    }
                },
            )
            .map_err(|_| UNAVAILABLE)?;
        self.capture = Some(Capture {
            ticket,
            file,
            watch: Some(watch),
            expires: Instant::now() + PNG_TIMEOUT,
            size: 0,
            result: None,
        });
        Ok(write)
    }

    pub(crate) fn deliver(
        &mut self,
        handle: &LoopHandle<'static, Luma>,
        fd: OwnedFd,
        data: Arc<[u8]>,
        now: Instant,
    ) {
        if self.deliveries.len() >= 8 {
            return;
        }
        let Ok(flags) = rustix::fs::fcntl_getfl(&fd) else {
            return;
        };
        if rustix::fs::fcntl_setfl(&fd, flags | rustix::fs::OFlags::NONBLOCK).is_err() {
            return;
        }
        let Some(id) = self.next_delivery.checked_add(1) else {
            return;
        };
        let expires = now + PNG_TIMEOUT;
        let mut offset = 0;
        let Ok(watch) = handle.insert_source(
            Generic::new(fd, Interest::WRITE, Mode::Level),
            move |_, fd, state| {
                if Instant::now() < expires && write_batch(fd.as_fd(), &data, &mut offset) {
                    return Ok(PostAction::Continue);
                }
                state
                    .remote_clipboard
                    .png
                    .deliveries
                    .retain(|delivery| delivery.id != id);
                Ok(PostAction::Remove)
            },
        ) else {
            return;
        };
        self.next_delivery = id;
        self.deliveries.push(Delivery { id, watch, expires });
    }

    pub(crate) fn poll(&mut self, ticket: u64) -> Result<Option<usize>, &'static str> {
        let capture = self
            .capture
            .as_mut()
            .filter(|capture| capture.ticket == ticket)
            .ok_or(EXPIRED)?;
        match capture.result {
            Some(result) => {
                self.capture = None;
                result.map(Some)
            }
            None => Ok(None),
        }
    }

    pub(crate) fn clear_read(&mut self, handle: &LoopHandle<'static, Luma>) {
        if let Some(watch) = self.capture.take().and_then(|capture| capture.watch) {
            handle.remove(watch);
        }
    }

    pub(crate) fn clear(&mut self, handle: &LoopHandle<'static, Luma>) {
        self.clear_read(handle);
        for delivery in self.deliveries.drain(..) {
            handle.remove(delivery.watch);
        }
    }

    pub(crate) fn expire(&mut self, handle: &LoopHandle<'static, Luma>) {
        let now = Instant::now();
        if self
            .capture
            .as_ref()
            .is_some_and(|capture| capture.expires <= now)
        {
            self.clear_read(handle);
        }
        self.deliveries.retain(|delivery| {
            if delivery.expires > now {
                return true;
            }
            handle.remove(delivery.watch);
            false
        });
    }
}

fn write_batch(fd: std::os::fd::BorrowedFd<'_>, data: &[u8], offset: &mut usize) -> bool {
    let end = (*offset + 65536).min(data.len());
    while *offset < end {
        match rustix::io::write(fd, &data[*offset..end]) {
            Ok(0) => return false,
            Ok(count) => *offset += count,
            Err(rustix::io::Errno::AGAIN) => return true,
            Err(rustix::io::Errno::INTR) => continue,
            Err(_) => return false,
        }
    }
    *offset < data.len()
}

impl Capture {
    fn drain(&mut self, fd: std::os::fd::BorrowedFd<'_>) -> Option<Result<usize, &'static str>> {
        let mut block = [0; 16 * 1024];
        // Let input, frame scheduling and control messages run between batches.
        for _ in 0..4 {
            match rustix::io::read(fd, &mut block[..]) {
                Ok(0) if self.size < 45 => return Some(Err("clipboard_image_format")),
                Ok(0) => {
                    return Some(
                        fcntl_add_seals(&self.file, SEALS)
                            .map(|()| self.size)
                            .map_err(|_| UNAVAILABLE),
                    )
                }
                Ok(count) if self.size + count <= PNG_MAX_BYTES => {
                    if self.file.write_all(&block[..count]).is_err() {
                        return Some(Err(UNAVAILABLE));
                    }
                    self.size += count;
                }
                Ok(_) => return Some(Err("clipboard_image_size")),
                Err(rustix::io::Errno::AGAIN) => break,
                Err(rustix::io::Errno::INTR) => continue,
                Err(_) => return Some(Err(UNAVAILABLE)),
            }
        }
        None
    }
}
