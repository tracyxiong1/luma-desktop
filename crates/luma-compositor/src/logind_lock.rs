//! Receive lock requests from the launcher's private logind connection.
use std::os::{
    fd::{AsFd, FromRawFd, OwnedFd, RawFd},
    unix::fs::FileTypeExt,
};
use std::{io::IoSliceMut, mem::MaybeUninit};

use rustix::net::{
    recvmsg, sockopt, AddressFamily, RecvAncillaryBuffer, RecvAncillaryMessage, RecvFlags,
    ReturnFlags, SocketType,
};
use smithay::reexports::calloop::{
    generic::Generic, Interest, LoopHandle, Mode, PostAction, RegistrationToken,
};

use crate::Luma;

#[derive(Default)]
pub(crate) struct FrameHint {
    presented: Option<bool>,
    subscriber: Option<(OwnedFd, [u8; 8])>,
    sent: Option<bool>,
}

impl FrameHint {
    pub(crate) fn subscribe(&mut self, socket: OwnedFd, generation: [u8; 8], locked: bool) {
        self.subscriber = Some((socket, generation));
        self.sent = None;
        self.publish(locked);
    }

    pub(crate) fn disconnected(&mut self) {
        self.subscriber = None;
    }

    pub(crate) fn submitted(&mut self, locked: bool) {
        self.presented = Some(locked);
        self.publish(locked);
    }

    pub(crate) fn publish(&mut self, locked: bool) {
        if self.presented != Some(locked) || self.sent == Some(locked) {
            return;
        }
        let Some((socket, generation)) = &self.subscriber else {
            return;
        };
        let mut packet = [0; 10];
        packet[0] = b'H';
        packet[1..9].copy_from_slice(generation);
        packet[9] = u8::from(locked);
        match rustix::io::write(socket, &packet) {
            Ok(length) if length == packet.len() => self.sent = Some(locked),
            Err(rustix::io::Errno::AGAIN) => {}
            result => {
                tracing::warn!(?result, "Logind frame hint channel closed");
                self.disconnected();
            }
        }
    }
}

pub(crate) fn install(
    handle: &LoopHandle<'static, Luma>,
) -> Result<(), Box<dyn std::error::Error>> {
    let Some(value) = std::env::var_os("LUMA_LOGIND_LOCK_FD") else {
        return Ok(());
    };
    let fd: RawFd = value
        .to_str()
        .ok_or("Invalid logind lock descriptor")?
        .parse()?;
    if fd < 3
        || !std::fs::metadata(format!("/proc/self/fd/{fd}"))?
            .file_type()
            .is_socket()
    {
        return Err("Logind lock descriptor is not an inherited socket".into());
    }
    // Only the launcher can install a new monitor on this inherited channel.
    let socket = unsafe { OwnedFd::from_raw_fd(fd) };
    rustix::io::fcntl_setfd(&socket, rustix::io::FdFlags::CLOEXEC)?;
    let mut monitor = None;
    handle.insert_source(
        Generic::new(socket, Interest::READ, Mode::Level),
        move |_, socket, state| {
            let mut request = [0; 1];
            let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(2))];
            let mut ancillary = RecvAncillaryBuffer::new(&mut space);
            let received = recvmsg(
                socket,
                &mut [IoSliceMut::new(&mut request)],
                &mut ancillary,
                RecvFlags::CMSG_CLOEXEC | RecvFlags::DONTWAIT,
            );
            let message = match received {
                Ok(message) if message.bytes > 0 => message,
                Err(rustix::io::Errno::AGAIN | rustix::io::Errno::INTR) => {
                    return Ok(PostAction::Continue);
                }
                _ => {
                    if let Some(previous) = monitor.take() {
                        state.loop_handle.remove(previous);
                    }
                    state.session_lock.frame_hint.disconnected();
                    return Ok(PostAction::Remove);
                }
            };
            if &request != b"M"
                || message
                    .flags
                    .intersects(ReturnFlags::TRUNC | ReturnFlags::CTRUNC)
            {
                return Ok(PostAction::Continue);
            }
            let mut peers = ancillary
                .drain()
                .filter_map(|message| match message {
                    RecvAncillaryMessage::ScmRights(fds) => Some(fds),
                    _ => None,
                })
                .flatten();
            let Some(peer) = peers.next() else {
                return Ok(PostAction::Continue);
            };
            if peers.next().is_some()
                || sockopt::socket_domain(&peer) != Ok(AddressFamily::UNIX)
                || sockopt::socket_type(&peer) != Ok(SocketType::SEQPACKET)
            {
                return Ok(PostAction::Continue);
            }
            match attach_monitor(&state.loop_handle, peer) {
                Ok(current) => {
                    if let Some(previous) = monitor.replace(current) {
                        state.loop_handle.remove(previous);
                    }
                    state.session_lock.frame_hint.disconnected();
                }
                Err(error) => {
                    tracing::warn!(%error, "Cannot attach the replacement logind monitor")
                }
            }
            Ok(PostAction::Continue)
        },
    )?;
    Ok(())
}

fn attach_monitor(
    handle: &LoopHandle<'static, Luma>,
    socket: OwnedFd,
) -> Result<RegistrationToken, Box<dyn std::error::Error>> {
    rustix::fs::fcntl_setfl(&socket, rustix::fs::OFlags::NONBLOCK)?;
    let registration = handle.insert_source(
        Generic::new(socket, Interest::READ, Mode::Level),
        |_, socket, state| {
            let mut request = [0; 16];
            match rustix::io::read(socket.as_fd(), &mut request) {
                Ok(0) => {
                    state.session_lock.frame_hint.disconnected();
                    Ok(PostAction::Remove)
                }
                Ok(length) => {
                    match &request[..length] {
                        [b'L'] => {
                            state.start_session_lock();
                        }
                        [b'S', sequence @ ..] if sequence.len() == 8 => {
                            let socket = socket.as_fd().try_clone_to_owned()?;
                            let mut reply = [0; 9];
                            reply[0] = b'F';
                            reply[1..].copy_from_slice(sequence);
                            state.prepare_session_sleep(socket, reply);
                        }
                        [b'W'] => state.resume_session_from_sleep(),
                        [b'H', generation @ ..] if generation.len() == 8 => {
                            let locked = state.session_locked();
                            state.session_lock.frame_hint.subscribe(
                                socket.as_fd().try_clone_to_owned()?,
                                generation.try_into().unwrap(),
                                locked,
                            );
                        }
                        _ => {}
                    }
                    Ok(PostAction::Continue)
                }
                Err(rustix::io::Errno::AGAIN | rustix::io::Errno::INTR) => Ok(PostAction::Continue),
                Err(error) => {
                    tracing::warn!(%error, "Logind lock channel closed");
                    state.session_lock.frame_hint.disconnected();
                    Ok(PostAction::Remove)
                }
            }
        },
    )?;
    Ok(registration)
}
