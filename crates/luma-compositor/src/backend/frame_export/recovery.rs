//! The inherited launcher socket is the only path that accepts replacement
//! descriptors. The ordinary control socket cannot grant this capability.
use super::{Error, FrameExport};
use crate::Luma;
use rustix::{
    event::{poll, PollFd, PollFlags},
    net::{
        recvmsg, send, sockopt, AddressFamily, RecvAncillaryBuffer, RecvAncillaryMessage,
        RecvFlags, ReturnFlags, SendFlags, SocketType,
    },
    process::{getppid, getuid},
};
use serde_json::json;
use smithay::reexports::calloop::{generic::Generic, Interest, Mode, PostAction};
use std::{
    io::IoSliceMut,
    mem::MaybeUninit,
    os::fd::{AsFd, BorrowedFd, OwnedFd},
    rc::Rc,
};

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    op: String,
    source_epoch: String,
    supervisor_peer_id: u64,
    next_source: Option<String>,
    gateway_pid: Option<i32>,
}

fn launcher_socket(fd: &OwnedFd, pid: i32) -> bool {
    sockopt::socket_domain(fd) == Ok(AddressFamily::UNIX)
        && sockopt::socket_type(fd) == Ok(SocketType::SEQPACKET)
        && sockopt::socket_peercred(fd)
            .is_ok_and(|cred| cred.uid == getuid() && cred.pid.as_raw_nonzero().get() == pid)
}

pub(super) fn install(
    state: &mut Luma,
    exporter: Rc<FrameExport>,
    socket: OwnedFd,
    frame: &OwnedFd,
) -> Result<(), Error> {
    let pid = getppid()
        .ok_or("Missing headless launcher")?
        .as_raw_nonzero()
        .get();
    if !launcher_socket(&socket, pid) || !launcher_socket(frame, pid) {
        return Err("Headless recovery requires private launcher sockets".into());
    }
    state.remote_input.enable_capture_recovery()?;
    state.loop_handle.insert_source(
        Generic::new(socket, Interest::READ, Mode::Level),
        move |_, socket, state| {
            match dispatch(state, &exporter, socket.as_fd(), pid) {
                Ok(()) | Err(rustix::io::Errno::INTR | rustix::io::Errno::AGAIN) => {
                    Ok(PostAction::Continue)
                }
                Err(_) => {
                    // A lost acknowledgement must never expose an unconfirmed
                    // replacement. The first permanent failure remains visible.
                    exporter.detach(&state.loop_handle);
                    let effect = state.remote_input.block("capture_recovery_closed");
                    state.apply_remote_input_effect(effect);
                    Ok(PostAction::Remove)
                }
            }
        },
    )?;
    Ok(())
}

fn dispatch(
    state: &mut Luma,
    exporter: &Rc<FrameExport>,
    socket: BorrowedFd<'_>,
    pid: i32,
) -> rustix::io::Result<()> {
    let mut packet = [0; 1024];
    let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(2))];
    let mut ancillary = RecvAncillaryBuffer::new(&mut space);
    let received = recvmsg(
        socket,
        &mut [IoSliceMut::new(&mut packet)],
        &mut ancillary,
        RecvFlags::CMSG_CLOEXEC | RecvFlags::DONTWAIT,
    )?;
    if received.bytes == 0 {
        return Err(rustix::io::Errno::PIPE);
    }
    let request = if received
        .flags
        .intersects(ReturnFlags::TRUNC | ReturnFlags::CTRUNC)
    {
        None
    } else {
        serde_json::from_slice::<Request>(&packet[..received.bytes]).ok()
    };
    let mut rights = ancillary
        .drain()
        .filter_map(|item| match item {
            RecvAncillaryMessage::ScmRights(fds) => Some(fds),
            _ => None,
        })
        .flatten();
    let fd = rights.next();
    let op = request
        .as_ref()
        .map(|request| request.op.as_str())
        .unwrap_or("invalid");
    let result = match &request {
        Some(request) if rights.next().is_none() => {
            apply(state, exporter, socket, pid, request, fd)
        }
        _ => Err("invalid_capture_recovery_request"),
    };
    let mut reply = json!({
        "op": op,
        "status": if result.is_ok() { "accepted" } else { "rejected" },
        "remote_input": state.remote_input.snapshot(),
    });
    if let Err(reason) = result {
        reply["reason"] = reason.into();
    }
    let bytes = reply.to_string();
    // Never retry a request whose state transition has already run.
    if send(
        socket,
        bytes.as_bytes(),
        SendFlags::DONTWAIT | SendFlags::NOSIGNAL,
    ) != Ok(bytes.len())
    {
        return Err(rustix::io::Errno::PIPE);
    }
    Ok(())
}

fn apply(
    state: &mut Luma,
    exporter: &Rc<FrameExport>,
    socket: BorrowedFd<'_>,
    pid: i32,
    request: &Request,
    fd: Option<OwnedFd>,
) -> Result<(), &'static str> {
    state.remote_input.authorize_capture_supervisor(
        request.supervisor_peer_id,
        pid,
        &request.source_epoch,
    )?;
    match (
        request.op.as_str(),
        &request.next_source,
        request.gateway_pid,
        fd,
    ) {
        ("retire", None, None, None) => {
            let effect = state.remote_input.retire_capture()?;
            exporter.detach(&state.loop_handle);
            state.apply_remote_input_effect(effect);
        }
        ("bind", Some(next), None, Some(frame)) => {
            state.remote_input.check_capture_bind(next)?;
            // A fresh socket has no queued requests, EOF, or pending errors.
            if !launcher_socket(&frame, pid)
                || rustix::fs::fstat(&frame).map(|s| s.st_ino)
                    == rustix::fs::fstat(socket).map(|s| s.st_ino)
                || poll(
                    &mut [PollFd::new(&frame, PollFlags::IN)],
                    Some(&Default::default()),
                ) != Ok(0)
            {
                return Err("invalid_headless_frame_socket");
            }
            exporter
                .attach(&state.loop_handle, frame)
                .map_err(|_| "headless_frame_attach_failed")?;
            state.remote_input.finish_capture_bind(next.clone());
            state.needs_redraw = true;
        }
        ("gateway", None, Some(gateway), Some(lifetime)) => {
            let effect = state
                .remote_input
                .permit_capture_gateway(gateway, lifetime)?;
            state.apply_remote_input_effect(effect);
        }
        _ => return Err("invalid_capture_recovery_request"),
    }
    Ok(())
}
