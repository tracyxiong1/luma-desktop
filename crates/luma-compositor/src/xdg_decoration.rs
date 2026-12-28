//! Opt-in, preference-respecting xdg-decoration v1 policy. Window origins
//! stay in client geometry coordinates. Only the outer frame extends above.
use crate::state::Luma;
use smithay::{
    desktop::Window,
    utils::{Logical, Rectangle},
};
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
struct DecorationRequest(Option<Mode>);
impl Cacheable for DecorationRequest {
    fn commit(&mut self, _: &DisplayHandle) -> Self {
        *self
    }
    fn merge_into(self, into: &mut Self, _: &DisplayHandle) {
        *into = self;
    }
}
fn set_request(top: &ToplevelSurface, mode: Option<Mode>) {
    with_states(top.wl_surface(), |s| {
        s.cached_state.get::<DecorationRequest>().pending().0 = mode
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
            set_request(top, None);
        }
        <XdgDecorationState as Dispatch<Decoration, ToplevelSurface, Luma>>::request(
            state, client, resource, request, top, dh, init,
        );
    }
}

impl XdgDecorationHandler for Luma {
    fn new_decoration(&mut self, top: ToplevelSurface) {
        self.unset_mode(top);
    }
    fn request_mode(&mut self, top: ToplevelSurface, mode: Mode) {
        // Group D tests whether a client actually drops its own buttons.
        // Never change the initial/no-preference policy or a release build.
        #[cfg(all(feature = "decoration-test-host", debug_assertions))]
        let mode = if self.ssd_enabled
            && mode == Mode::ClientSide
            && std::env::var_os("LUMA_TEST_CSD_OVERRIDE").as_deref()
                == Some(std::ffi::OsStr::new("1"))
        {
            Mode::ServerSide
        } else {
            mode
        };
        self.configure_decoration(top, mode);
    }
    fn unset_mode(&mut self, top: ToplevelSurface) {
        self.configure_decoration(top, Mode::ClientSide);
    }
}

impl Luma {
    fn configure_decoration(&mut self, top: ToplevelSurface, mode: Mode) {
        set_request(&top, Some(mode));
        let previous = top.with_pending_state(|state| state.decoration_mode.replace(mode));
        // A changed preference still requires a reply if its effective mode
        // is unchanged. Before the first commit, use Luma's initial configure.
        if top.is_initial_configure_sent() {
            if previous != Some(mode) {
                if let Some(window) = self
                    .window_layouts
                    .keys()
                    .find(|w| w.toplevel() == Some(&top))
                    .cloned()
                {
                    self.configure_window_layout(&window);
                    return;
                }
            }
            crate::gtk_shell::send_configure(&top);
        }
    }
}

pub(crate) fn owns_frame(top: &ToplevelSurface) -> bool {
    let present = with_states(top.wl_surface(), |s| {
        s.cached_state.get::<DecorationRequest>().current().0
    });
    present.is_some() && top.current_state().decoration_mode == Some(Mode::ServerSide)
}

pub(crate) const HEIGHT: i32 = 38;
type Rect = Rectangle<i32, Logical>;

pub(crate) fn client_area(mut outer: Rect, height: i32) -> Rect {
    outer.loc.y += height;
    outer.size.h = (outer.size.h - height).max(1);
    outer
}

// Reserve space for the requested mode on the first configure as well as
// later layout transactions. Never use it for drawing or hit-testing.
pub(crate) fn requested_height(state: &Luma, window: &Window) -> i32 {
    if state.ssd_enabled {
        if let Some(top) = window.toplevel() {
            let mode = with_states(top.wl_surface(), |s| {
                s.cached_state.get::<DecorationRequest>().pending().0
            });
            if mode == Some(Mode::ServerSide) {
                return HEIGHT;
            }
        }
    }
    0
}

pub(crate) fn frame_rect(state: &Luma, window: &Window) -> Option<Rect> {
    if !state.ssd_windows.contains(window) || state.window_is_fullscreen(window) {
        return None;
    }
    let geometry = state.space.element_geometry(window)?;
    let content = state
        .presentation_fit(window)
        .map_or(geometry, |fit| fit.projected_rect(geometry));
    Some(Rect::new(
        (content.loc.x, content.loc.y - HEIGHT).into(),
        (content.size.w, HEIGHT).into(),
    ))
}

impl Luma {
    pub(crate) fn ssd_client_area(&self, window: &Window, area: Rect) -> Rect {
        if self.ssd_windows.contains(window) {
            client_area(area, HEIGHT)
        } else {
            area
        }
    }

    pub(crate) fn reflow_decoration(&mut self, window: &Window) {
        if self.window_is_constrained(window) {
            // Destroy has no mode negotiation. At the next commit Smithay
            // can still report ServerSide even though the object is gone.
            if !self.ssd_windows.contains(window)
                && window.toplevel().is_some_and(|top| {
                    top.current_state().decoration_mode == Some(Mode::ServerSide)
                })
            {
                self.configure_window_layout(window);
            }
        } else if let Some(origin) = self.space.element_location(window) {
            let clamped = self.clamp_window_location(window, origin);
            self.relocate_window(window, clamped);
            self.reflow_floating_window(window);
        }
    }

    // Only a root commit may change frame ownership. The set is an index
    // for hot input/render paths, not a second queue of configure serials.
    pub(crate) fn commit_decoration(&mut self, window: &Window, top: &ToplevelSurface) -> bool {
        if !self.ssd_enabled {
            return false;
        }
        if !top.is_initial_configure_sent() {
            // Unmap resets xdg-shell state, while the decoration object can
            // outlive the mapping. Restore its preference before configuring.
            let mode = with_states(top.wl_surface(), |s| {
                s.cached_state.get::<DecorationRequest>().current().0
            });
            if let Some(mode) = mode {
                top.with_pending_state(|pending| pending.decoration_mode = Some(mode));
            }
        }
        let owns = owns_frame(top) && !self.is_shell(window);
        if owns == self.ssd_windows.contains(window) {
            return false;
        }
        self.forget_ssd_window(window);
        if owns {
            self.ssd_windows.insert(window.clone());
        } else {
            self.ssd_windows.remove(window);
        }
        self.mapped_windows.contains(window)
    }
}
