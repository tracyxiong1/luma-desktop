//! Keep GTK drag images transparent to pointer input, including the
//! animation after a refused drop. These short-lived windows often disappear
//! before a request reaches XWayland. Keep them off the XWM lifecycle stream.
use rustix::{
    net::{self, AddressFamily, SocketAddrUnix, SocketFlags, SocketType},
    process::{getpid, getuid},
};
use std::{
    fs::File,
    io::{self, Read},
    os::unix::{fs::MetadataExt, net::UnixStream},
    sync::mpsc::{self, SyncSender},
    thread,
};
use x11rb::{
    errors::ReplyError,
    protocol::{
        shape::{ConnectionExt as _, SK, SO},
        xproto::{Atom, AtomEnum, ClipOrdering, ConnectionExt as _, MapState, Window},
        ErrorKind,
    },
    rust_connection::{DefaultStream, RustConnection},
};

type Error = Box<dyn std::error::Error>;

// run-session writes one local MIT cookie per private XWayland server.
// Do not change process-wide XAUTHORITY (it may point to a nested host).
const METHOD: &[u8] = b"MIT-MAGIC-COOKIE-1";

fn cookie(mut bytes: &[u8], display: u32) -> Option<Vec<u8>> {
    fn field<'a>(bytes: &mut &'a [u8]) -> Option<&'a [u8]> {
        let (len, rest) = bytes.split_at_checked(2)?;
        let (value, rest) = rest.split_at_checked(u16::from_be_bytes([len[0], len[1]]) as usize)?;
        *bytes = rest;
        Some(value)
    }
    bytes = bytes.strip_prefix(&256u16.to_be_bytes())?; // FamilyLocal
    field(&mut bytes)?; // host name
    if field(&mut bytes)? != display.to_string().as_bytes() || field(&mut bytes)? != METHOD {
        return None;
    }
    let value = field(&mut bytes)?;
    (value.len() == 16 && bytes.is_empty()).then(|| value.to_vec())
}

fn connect(stream: UnixStream, display: u32) -> Result<RustConnection, Error> {
    let file = File::open(std::env::var_os("LUMA_XWAYLAND_AUTH").ok_or("No XWayland authority")?)?;
    let meta = file.metadata()?;
    if !meta.is_file() || meta.uid() != getuid().as_raw() || meta.mode() & 0o077 != 0 {
        return Err("Expected a private XWayland authority file".into());
    }
    let mut data = Vec::new();
    file.take(4096).read_to_end(&mut data)?;
    let key = cookie(&data, display).ok_or("Unexpected private XWayland authority")?;
    let (stream, _) = DefaultStream::from_unix_stream(stream)?;
    Ok(RustConnection::connect_to_stream_with_auth_info(
        stream,
        0,
        METHOD.to_vec(),
        key,
    )?)
}

pub(super) struct DragIcons(SyncSender<Window>);

impl DragIcons {
    pub(super) fn start(display: u32) -> io::Result<Self> {
        // Pin the connection to this generation before starting the worker.
        // The listening socket was created by this compositor, then inherited
        // by its XWayland child. Never send a cookie to a replacement socket.
        let socket = net::socket_with(
            AddressFamily::UNIX,
            SocketType::STREAM,
            SocketFlags::CLOEXEC | SocketFlags::NONBLOCK,
            None,
        )?;
        let addr = SocketAddrUnix::new(format!("/tmp/.X11-unix/X{display}").as_bytes())?;
        net::connect(&socket, &addr)?;
        let peer = net::sockopt::socket_peercred(&socket)?;
        if peer.uid != getuid() || peer.pid != getpid() {
            return Err(io::Error::other("Unexpected XWayland listener"));
        }
        let (tx, rx) = mpsc::sync_channel(32);
        thread::Builder::new()
            .name("x11-drag-icons".into())
            .spawn(move || {
                if let Err(error) = serve(socket.into(), display, rx) {
                    tracing::warn!(%error, "XWayland drag icon connection closed");
                }
            })?;
        Ok(Self(tx))
    }

    pub(super) fn mapped(&self, window: Window) {
        if let Err(error) = self.0.try_send(window) {
            tracing::warn!(%error, "Could not queue X11 drag icon");
        }
    }
}

// A toolkit may list a private type first and EWMH fallbacks after it.
// Match the first recognized role, never a DND atom behind a normal menu.
struct WindowTypes {
    property: Atom,
    dnd: Atom,
    other: Vec<Atom>,
}

impl WindowTypes {
    fn load(conn: &RustConnection) -> Result<Self, ReplyError> {
        let property = conn.intern_atom(false, b"_NET_WM_WINDOW_TYPE")?;
        let dnd = conn.intern_atom(false, b"_NET_WM_WINDOW_TYPE_DND")?;
        let other = [
            "NORMAL",
            "DIALOG",
            "MENU",
            "POPUP_MENU",
            "DROPDOWN_MENU",
            "NOTIFICATION",
            "TOOLTIP",
            "UTILITY",
            "TOOLBAR",
            "SPLASH",
            "DESKTOP",
            "DOCK",
            "COMBO",
        ]
        .into_iter()
        .map(|kind| conn.intern_atom(false, format!("_NET_WM_WINDOW_TYPE_{kind}").as_bytes()))
        .collect::<Result<Vec<_>, _>>()?;
        Ok(Self {
            property: property.reply()?.atom,
            dnd: dnd.reply()?.atom,
            other: other
                .into_iter()
                .map(|cookie| cookie.reply().map(|r| r.atom))
                .collect::<Result<_, _>>()?,
        })
    }

    fn drag(&self, mut atoms: impl Iterator<Item = Atom>) -> bool {
        atoms.find(|a| *a == self.dnd || self.other.contains(a)) == Some(self.dnd)
    }
}

fn serve(stream: UnixStream, display: u32, windows: mpsc::Receiver<Window>) -> Result<(), Error> {
    let conn = connect(stream, display)?;
    let shape = conn.shape_query_version()?;
    let types = WindowTypes::load(&conn)?;
    let version = shape.reply()?;
    if (version.major_version, version.minor_version) < (1, 1) {
        return Err("XWayland lacks input shapes".into());
    }
    for window in windows {
        match clear_input(&conn, window, &types) {
            Ok(true) => tracing::debug!(window, "cleared X11 drag icon input"),
            Ok(false) => (),
            Err(ReplyError::X11Error(error)) if error.error_kind == ErrorKind::Window => {
                tracing::debug!(window, "X11 drag icon already retired");
            }
            Err(error) => return Err(error.into()),
        }
    }
    Ok(())
}

fn clear_input(
    conn: &RustConnection,
    window: Window,
    kinds: &WindowTypes,
) -> Result<bool, ReplyError> {
    // A queued XID may now belong to an ordinary menu. Check its *current*
    // type and map state atomically with the shape request. No compositor
    // work or other client request is needed while the server is grabbed.
    let grab = conn.grab_server()?;
    let result: Result<_, ReplyError> = (|| {
        let attrs = conn.get_window_attributes(window)?;
        let types = conn.get_property(false, window, kinds.property, AtomEnum::ATOM, 0, 2048)?;
        let attrs = attrs.reply();
        let types = types.reply();
        grab.check()?;
        let attrs = attrs?;
        if !attrs.override_redirect
            || attrs.map_state != MapState::VIEWABLE
            || !types?.value32().is_some_and(|atoms| kinds.drag(atoms))
        {
            return Ok(None);
        }
        Ok(Some(conn.shape_rectangles(
            SO::SET,
            SK::INPUT,
            ClipOrdering::UNSORTED,
            window,
            0,
            0,
            &[],
        )?))
    })();
    // Release even on BadWindow, before waiting for the Shape reply.
    conn.ungrab_server()?.check()?;
    if let Some(sent) = result? {
        sent.check()?;
        return Ok(true);
    }
    Ok(false)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn respect_the_first_known_popup_role() {
        let kinds = WindowTypes {
            property: 1,
            dnd: 2,
            other: vec![3, 4],
        };
        assert!(kinds.drag([2].into_iter()));
        assert!(kinds.drag([99, 2, 3].into_iter()));
        assert!(!kinds.drag([99, 3, 2].into_iter()));
        assert!(!kinds.drag([4].into_iter()));
        assert!(!kinds.drag([99].into_iter()));
        assert!(!kinds.drag([].into_iter()));
    }

    #[test]
    fn a_cookie_only_matches_the_single_private_display() {
        let mut bytes = 256u16.to_be_bytes().to_vec();
        for value in [&b"localhost"[..], b"113", METHOD, &[7; 16]] {
            bytes.extend((value.len() as u16).to_be_bytes());
            bytes.extend(value);
        }
        assert_eq!(cookie(&bytes, 113), Some(vec![7; 16]));
        assert!(cookie(&bytes, 114).is_none());
        for end in 0..bytes.len() {
            assert!(cookie(&bytes[..end], 113).is_none());
        }
        bytes.push(0);
        assert!(cookie(&bytes, 113).is_none());
        bytes.pop();
        bytes[0] = 0;
        assert!(cookie(&bytes, 113).is_none());
    }
}
