use std::{
    io,
    os::{
        fd::{FromRawFd, RawFd},
        unix::{fs::FileTypeExt, net::UnixDatagram},
    },
};

use smithay::reexports::calloop::{generic::Generic, Interest, LoopHandle, Mode, PostAction};

use crate::Luma;

pub fn install(
    handle: &LoopHandle<'static, Luma>,
) -> Result<Option<UnixDatagram>, Box<dyn std::error::Error>> {
    let Some(value) = std::env::var_os("LUMA_CORE_HEALTH_FD") else {
        return Ok(None);
    };
    let fd: RawFd = value
        .to_str()
        .ok_or("Invalid Core watchdog descriptor")?
        .parse()?;
    if fd < 3
        || !std::fs::metadata(format!("/proc/self/fd/{fd}"))?
            .file_type()
            .is_socket()
    {
        return Err("Core watchdog descriptor is not an inherited socket".into());
    }
    // The session launcher passes this open descriptor exclusively to the Core.
    // It is adopted before the compositor starts any workers or XWayland.
    let channel = unsafe { UnixDatagram::from_raw_fd(fd) };
    rustix::io::fcntl_setfd(&channel, rustix::io::FdFlags::CLOEXEC)?;
    channel.set_nonblocking(true)?;
    let requests = channel.try_clone()?;
    handle.insert_source(
        Generic::new(channel, Interest::READ, Mode::Level),
        |_, channel, state: &mut Luma| {
            let mut request = [0; 2];
            match channel.recv(&mut request) {
                Ok(1) if request[0] == b'P' => {
                    if let Err(error) = channel.send(b"A") {
                        tracing::debug!(%error, "Session watchdog probe response unavailable");
                    }
                }
                Ok(1) if request[0] == b'R' => state.retry_session_locker(),
                Ok(_) => {}
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => {}
                Err(error) => tracing::debug!(%error, "Session watchdog probe unavailable"),
            }
            Ok(PostAction::Continue)
        },
    )?;
    Ok(Some(requests))
}

impl Luma {
    pub(crate) fn request_emergency_exit(&self) -> bool {
        let Some(channel) = &self.session_requests else {
            return false;
        };
        match channel.send(b"S") {
            Ok(1) => true,
            Ok(_) => false,
            Err(error) => {
                tracing::warn!(%error, "Cannot request supervised session shutdown");
                false
            }
        }
    }
}
