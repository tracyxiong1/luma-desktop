//! Receive lock requests from the launcher's private logind connection.
use std::os::{
    fd::{AsFd, FromRawFd, OwnedFd, RawFd},
    unix::fs::FileTypeExt,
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
    let socket = unsafe { OwnedFd::from_raw_fd(fd) };
    rustix::io::fcntl_setfd(&socket, rustix::io::FdFlags::CLOEXEC)?;
    rustix::fs::fcntl_setfl(&socket, rustix::fs::OFlags::NONBLOCK)?;
    handle.insert_source(
        Generic::new(socket, Interest::READ, Mode::Level),
        |_, socket, state| {
            let mut request = [0; 16];
            match rustix::io::read(socket.as_fd(), &mut request) {
                Ok(0) => Ok(PostAction::Remove),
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
                        _ => {}
                    }
                    Ok(PostAction::Continue)
                }
                Err(rustix::io::Errno::AGAIN) => Ok(PostAction::Continue),
                Err(error) => {
                    tracing::warn!(%error, "Logind lock channel closed");
                    Ok(PostAction::Remove)
                }
            }
        },
    )?;
    Ok(())
}
