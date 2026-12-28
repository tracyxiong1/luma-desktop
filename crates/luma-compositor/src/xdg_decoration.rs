//! Test-display adapter for the standard, preference-respecting policy.
//! Keep registration out of normal sessions until frame rendering and input
//! are ready. Seeing the global alone can change how a client draws.
use crate::state::Luma;
use smithay::{
    reexports::{
        wayland_protocols::xdg::decoration::zv1::server::{
            zxdg_decoration_manager_v1::ZxdgDecorationManagerV1 as Manager,
            zxdg_toplevel_decoration_v1::{Mode, Request, ZxdgToplevelDecorationV1 as Decoration},
        },
        wayland_server::{Client, DataInit, Dispatch, DisplayHandle},
    },
    wayland::{
        compositor::{with_states, Cacheable},
        shell::xdg::{
            decoration::{
                XdgDecorationHandler, XdgDecorationManagerGlobalData, XdgDecorationState,
            },
            ToplevelSurface,
        },
    },
};

smithay::reexports::wayland_server::delegate_global_dispatch!(Luma: [Manager: XdgDecorationManagerGlobalData] => XdgDecorationState);
smithay::reexports::wayland_server::delegate_dispatch!(Luma: [Manager: ()] => XdgDecorationState);

// Object lifetime is double-buffered separately from the mode in xdg-shell.
// Destroy does not imply another configure/ack round trip.
#[derive(Default, Clone, Copy)]
struct HasDecoration(bool);
impl Cacheable for HasDecoration {
    fn commit(&mut self, _: &DisplayHandle) -> Self {
        *self
    }
    fn merge_into(self, into: &mut Self, _: &DisplayHandle) {
        *into = self;
    }
}
fn set_presence(top: &ToplevelSurface, present: bool) {
    with_states(top.wl_surface(), |s| {
        s.cached_state.get::<HasDecoration>().pending().0 = present
    });
}

impl Dispatch<Decoration, ToplevelSurface> for Luma {
    fn request(
        state: &mut Self,
        client: &Client,
        resource: &Decoration,
        request: Request,
        top: &ToplevelSurface,
        dh: &DisplayHandle,
        init: &mut DataInit<'_, Self>,
    ) {
        if matches!(request, Request::Destroy) {
            set_presence(top, false);
        }
        <XdgDecorationState as Dispatch<Decoration, ToplevelSurface, Luma>>::request(
            state, client, resource, request, top, dh, init,
        );
    }
}

impl XdgDecorationHandler for Luma {
    fn new_decoration(&mut self, top: ToplevelSurface) {
        set_presence(&top, true);
        self.unset_mode(top);
    }
    fn request_mode(&mut self, top: ToplevelSurface, mode: Mode) {
        top.with_pending_state(|state| state.decoration_mode = Some(mode));
        // A changed preference still requires a reply if its effective mode
        // is unchanged. Before the first commit, use Luma's initial configure.
        if top.is_initial_configure_sent() {
            crate::gtk_shell::send_configure(&top);
        }
    }
    fn unset_mode(&mut self, top: ToplevelSurface) {
        self.request_mode(top, Mode::ClientSide);
    }
}

pub(crate) fn owns_frame(top: &ToplevelSurface) -> bool {
    let present = with_states(top.wl_surface(), |s| {
        s.cached_state.get::<HasDecoration>().current().0
    });
    present && top.current_state().decoration_mode == Some(Mode::ServerSide)
}

pub(crate) fn visible_frame(top: &ToplevelSurface) -> bool {
    use smithay::reexports::wayland_protocols::xdg::shell::server::xdg_toplevel::State;
    owns_frame(top) && !top.current_state().states.contains(State::Fullscreen)
}
