//! Receive lock requests from the launcher's private logind connection.
use std::{
    io::{self, Read},
    os::{
        fd::{FromRawFd, RawFd},
        unix::{fs::FileTypeExt, net::UnixStream},
    },
};

use smithay::reexports::calloop::{generic::Generic, Interest, LoopHandle, Mode, PostAction};

use crate::Luma;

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
    // The launcher passes this socket exclusively to the Core before workers start.
    let socket = unsafe { UnixStream::from_raw_fd(fd) };
    rustix::io::fcntl_setfd(&socket, rustix::io::FdFlags::CLOEXEC)?;
    socket.set_nonblocking(true)?;
    handle.insert_source(
        Generic::new(socket, Interest::READ, Mode::Level),
        |_, socket, state| {
            let mut socket: &UnixStream = socket;
            let mut requests = [0; 64];
            match socket.read(&mut requests) {
                Ok(0) => Ok(PostAction::Remove),
                Ok(length) => {
                    if requests[..length].contains(&b'L') {
                        state.start_session_lock();
                    }
                    Ok(PostAction::Continue)
                }
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => Ok(PostAction::Continue),
                Err(error) => {
                    tracing::warn!(%error, "Logind lock channel closed");
                    Ok(PostAction::Remove)
                }
            }
        },
    )?;
    Ok(())
}
