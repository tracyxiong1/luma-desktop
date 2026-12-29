//! Standard SSD negotiation over anonymous sockets, without a renderer.
mod input;
use super::{
    input_popup_wire::{Event, Peer},
    Display, EventLoop, Luma,
};
use crate::xdg_decoration::owns_frame;
use smithay::{
    reexports::wayland_server::Client, wayland::shell::xdg::decoration::XdgDecorationState,
};

fn connect(state: &mut Luma) -> (Peer, Client) {
    state.ssd_enabled = true;
    let (mut p, client) = super::foreign_wire::connect_with(
        state,
        1,
        &[
            (3, "wl_compositor"),
            (4, "wl_shm"),
            (5, "xdg_wm_base"),
            (6, "zxdg_decoration_manager_v1"),
        ],
    );
    assert!(p
        .events(state)
        .iter()
        .all(|(id, op, _)| (*id, *op) == (4, 0)));
    (p, client)
}

const ROOT: u32 = 7;
const XDG: u32 = 8;
const TOP: u32 = 9;
const DEC: u32 = 10;
fn configure(events: &[Event]) -> u32 {
    let serials: Vec<_> = events
        .iter()
        .filter(|(id, op, _)| (*id, *op) == (XDG, 0))
        .map(|e| e.2[0])
        .collect();
    assert_eq!(serials.len(), 1, "{events:?}");
    serials[0]
}
#[test]
fn decoration_and_geometry_follow_the_same_commit() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let _global = XdgDecorationState::new::<Luma>(&s.display_handle);
    let (mut p, client) = connect(&mut s);
    p.request(3, 0, &[ROOT]);
    p.request(5, 2, &[XDG, ROOT]);
    p.request(XDG, 1, &[TOP]);
    p.request(6, 1, &[DEC, TOP]);
    p.request(DEC, 1, &[2]);
    assert!(p.events(&mut s).is_empty());
    p.request(ROOT, 6, &[]);
    let events = p.events(&mut s);
    eprintln!("initial {events:?}");
    assert!(events.contains(&(DEC, 0, vec![2])));
    let root: super::WlSurface = client
        .object_from_protocol_id(&s.display_handle, ROOT)
        .unwrap();
    let top = s
        .window_ids
        .keys()
        .find_map(|w| w.toplevel().filter(|t| t.wl_surface() == &root))
        .unwrap()
        .clone();
    p.request(XDG, 4, &[configure(&events)]);
    p.events(&mut s);
    assert!(!owns_frame(&top));
    p.request(ROOT, 6, &[]);
    p.events(&mut s);
    assert!(owns_frame(&top));

    p.request(DEC, 2, &[]);
    let first = p.events(&mut s);
    assert!(first.contains(&(DEC, 0, vec![1])));
    let older = configure(&first);
    assert!(owns_frame(&top));
    top.with_pending_state(|state| state.size = Some((740, 480).into()));
    crate::gtk_shell::send_configure(&top);
    let second = p.events(&mut s);
    eprintln!("unset {first:?} size {second:?}");
    let last = configure(&second);
    assert_ne!(older, last);
    p.request(XDG, 4, &[last]);
    p.request(ROOT, 6, &[]);
    p.events(&mut s);
    assert!(!owns_frame(&top));
    assert_eq!(top.current_state().size, Some((740, 480).into()));

    // A new preference can match the effective mode after unset_mode.
    assert!(!top.has_pending_changes());
    p.request(DEC, 1, &[1]);
    let same = p.events(&mut s);
    eprintln!("same effective mode {same:?}");
    p.request(XDG, 4, &[configure(&same)]);
    p.request(ROOT, 6, &[]);
    p.events(&mut s);

    p.request(DEC, 1, &[2]);
    let last = configure(&p.events(&mut s));
    p.request(XDG, 4, &[last]);
    p.request(ROOT, 6, &[]);
    p.events(&mut s);
    assert!(owns_frame(&top));
    p.request(DEC, 0, &[]);
    p.events(&mut s);
    assert!(owns_frame(&top));
    p.request(ROOT, 6, &[]);
    p.events(&mut s);
    assert!(!owns_frame(&top));
    eprintln!(
        "after destroy + commit raw={:?} effective_ssd={}",
        top.current_state().decoration_mode,
        owns_frame(&top)
    );
}

// Real wl_shm pool and opaque XRGB8888 buffers, without a GPU or a renderer.
fn attach(p: &mut Peer, pool: u32, w: u32, h: u32) {
    use rustix::{
        fs::{ftruncate, memfd_create, MemfdFlags},
        net::{sendmsg, SendAncillaryBuffer, SendAncillaryMessage, SendFlags},
    };
    use std::{io::IoSlice, mem::MaybeUninit, os::fd::AsFd};
    let fd = memfd_create("luma-ssd-test", MemfdFlags::CLOEXEC).unwrap();
    let size = 4 * w * h;
    ftruncate(&fd, size.into()).unwrap();
    let msg = [4, 16 << 16, pool, size].map(u32::to_ne_bytes);
    let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(1))];
    let mut cmsg = SendAncillaryBuffer::new(&mut space);
    let fds = [fd.as_fd()];
    assert!(cmsg.push(SendAncillaryMessage::ScmRights(&fds)));
    assert_eq!(
        sendmsg(
            &p.0,
            &[IoSlice::new(msg.as_flattened())],
            &mut cmsg,
            SendFlags::NOSIGNAL
        )
        .unwrap(),
        16
    );
    p.request(pool, 0, &[pool + 1, 0, w, h, w * 4, 1]);
    p.request(pool, 1, &[]);
    p.request(ROOT, 1, &[pool + 1, 0, 0]);
}

fn mapped_fixture(s: &mut Luma) -> (Peer, smithay::desktop::Window) {
    use smithay::output::{Mode as OutputMode, Output, PhysicalProperties, Subpixel};
    let output = Output::new(
        "SSD".into(),
        PhysicalProperties {
            size: (0, 0).into(),
            subpixel: Subpixel::Unknown,
            make: "Test".into(),
            model: "Virtual".into(),
        },
    );
    output.change_current_state(
        Some(OutputMode {
            size: (940, 940).into(),
            refresh: 60000,
        }),
        None,
        None,
        None,
    );
    s.space.map_output(&output, (0, 0));
    let _global = XdgDecorationState::new::<Luma>(&s.display_handle);
    let (mut p, client) = connect(s);
    // Use the existing test launch ledger so workspace admission and hit
    // testing run with their normal production checks.
    s.launch_intents = crate::launch_intents::tests::ledger().0;
    client
        .get_data::<super::ClientState>()
        .unwrap()
        .launch_instance
        .store(1, std::sync::atomic::Ordering::Relaxed);
    p.request(3, 0, &[ROOT]);
    p.request(5, 2, &[XDG, ROOT]);
    p.request(XDG, 1, &[TOP]);
    p.request(6, 1, &[DEC, TOP]);
    p.request(DEC, 1, &[2]);
    p.request(ROOT, 6, &[]);
    let serial = configure(&p.events(s));
    p.request(XDG, 4, &[serial]);
    attach(&mut p, 11, 640, 480);
    p.request(ROOT, 6, &[]);
    let mapped = p.events(s);
    eprintln!("map {mapped:?}");
    let window = s.mapped_windows.iter().next().unwrap().clone();
    (p, window)
}

#[test]
fn fixed_toplevel_refuses_fill_until_the_limits_are_lifted() {
    use crate::placement_protocol::Control;
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut state =
        Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let (mut peer, window) = mapped_fixture(&mut state);
    let origin = state.space.element_location(&window);
    assert!(state.allows_control(&window, Control::Maximize));
    peer.request(TOP, 7, &[640, 480]); // set_max_size
    peer.request(TOP, 8, &[640, 480]); // set_min_size
    peer.request(ROOT, 6, &[]);
    peer.events(&mut state);
    assert!(!state.allows_control(&window, Control::Maximize));
    assert!(state.allows_control(&window, Control::Minimize));
    assert!(!state.set_window_layout(&window, "maximize"));

    // The client request still requires a configure response, even if refused.
    peer.request(TOP, 9, &[]);
    let serial = configure(&peer.events(&mut state));
    peer.request(XDG, 4, &[serial]);
    peer.request(ROOT, 6, &[]);
    peer.events(&mut state);
    assert_eq!(state.space.element_location(&window), origin);
    assert!(!state.window_is_maximized(&window));

    peer.request(TOP, 7, &[0, 0]); // an unlimited maximum with a real minimum
    peer.request(ROOT, 6, &[]);
    peer.events(&mut state);
    assert!(state.allows_control(&window, Control::Maximize));
    assert!(state.set_window_layout(&window, "maximize"));
}

#[test]
fn mapped_window_drops_decoration_without_unmapping_and_restores_after_fullscreen() {
    use smithay::reexports::wayland_protocols::xdg::shell::server::xdg_toplevel::State;
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let (mut p, window) = mapped_fixture(&mut s);
    let top = window.toplevel().unwrap();
    assert!(s.window_has_buffer(&window) && owns_frame(top));
    let original = s.space.element_geometry(&window).unwrap();
    assert_eq!(original.size, (640, 480).into());
    let area = s.work_area().unwrap();
    let client_height = area.size.h - crate::xdg_decoration::HEIGHT;
    let bar = crate::xdg_decoration::frame_rect(&s, &window).unwrap();
    assert_eq!(bar.loc.y + bar.size.h, original.loc.y);
    assert_eq!(s.window_under(bar.loc.to_f64()).unwrap().0, &window);
    assert!(s.surface_under(bar.loc.to_f64()).is_none());
    for (command, full, w, h, pool) in [
        ("fullscreen", true, 940, 940, 13),
        ("unfullscreen", false, 640, 480, 15),
        (
            "maximize",
            false,
            area.size.w as u32,
            client_height as u32,
            17,
        ),
        ("unmaximize", false, 640, 480, 19),
    ] {
        assert!(s.set_window_layout(&window, command));
        let events = p.events(&mut s);
        eprintln!("{command} {events:?}");
        assert!(events
            .iter()
            .any(|(id, op, args)| (*id, *op) == (TOP, 0) && args[..2] == [w, h]));
        p.request(XDG, 4, &[configure(&events)]);
        p.events(&mut s);
        assert_eq!(
            top.current_state().states.contains(State::Fullscreen),
            command == "unfullscreen"
        );
        assert_eq!(
            top.current_state().states.contains(State::Maximized),
            command == "unmaximize"
        );
        attach(&mut p, pool, w, h);
        p.request(ROOT, 6, &[]);
        p.events(&mut s);
        assert_eq!(top.current_state().states.contains(State::Fullscreen), full);
        assert_eq!(
            top.current_state().states.contains(State::Maximized),
            command == "maximize"
        );
        assert!(owns_frame(top));
        let rect = crate::xdg_decoration::frame_rect(&s, &window);
        assert_eq!(rect.is_none(), full);
        if command == "maximize" {
            let maximized_bar = rect.unwrap();
            assert_eq!(maximized_bar.loc, area.loc);
            let point = maximized_bar.loc.to_f64() + smithay::utils::Point::from((133., 19.));
            let drag = s
                .new_layout_drag(&window, point, s.space.element_geometry(&window).unwrap())
                .unwrap();
            assert_eq!(
                drag.location(original.size).y,
                area.loc.y + crate::xdg_decoration::HEIGHT
            );
            assert_eq!(
                s.space.element_geometry(&window).unwrap().size.h,
                client_height
            );
        }
        assert!(s
            .window_layouts
            .get(&window)
            .is_none_or(|layout| !layout.is_pending()));
    }
    assert_eq!(s.space.element_geometry(&window), Some(original));
    p.request(DEC, 0, &[]);
    p.events(&mut s);
    assert!(owns_frame(top));
    p.request(ROOT, 6, &[]);
    p.events(&mut s);
    assert!(s.mapped_windows.contains(&window) && s.window_has_buffer(&window));
    assert!(!owns_frame(top));
    assert!(crate::xdg_decoration::frame_rect(&s, &window).is_none());
    assert!(s.window_under(bar.loc.to_f64()).is_none());
    eprintln!("restored {original:?}, mapped after decoration destroy");
}

#[test]
fn mixed_windows_on_one_connection_keep_their_own_preferences() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let _global = XdgDecorationState::new::<Luma>(&s.display_handle);
    let (mut p, client) = connect(&mut s);
    // root, requested mode (0 = unset), expected decoration.configure
    for (root, preference, expected) in [
        (7, Some(2), Some(2)),
        (11, Some(1), Some(1)),
        (15, Some(0), Some(1)),
        (19, None, None),
    ] {
        let (xdg, top, dec) = (root + 1, root + 2, root + 3);
        p.request(3, 0, &[root]);
        p.request(5, 2, &[xdg, root]);
        p.request(xdg, 1, &[top]);
        if let Some(mode) = preference {
            p.request(6, 1, &[dec, top]);
            if mode != 0 {
                p.request(dec, 1, &[mode]);
            }
        }
        p.request(root, 6, &[]);
        let events = p.events(&mut s);
        eprintln!("root={root} preference={preference:?} events={events:?}");
        let observed: Vec<_> = events
            .iter()
            .filter(|(id, _, _)| *id == dec)
            .map(|(_, _, args)| args[0])
            .collect();
        assert_eq!(observed, expected.into_iter().collect::<Vec<_>>());
        let serial = events
            .iter()
            .find(|(id, op, _)| (*id, *op) == (xdg, 0))
            .unwrap()
            .2[0];
        p.request(xdg, 4, &[serial]);
        p.request(root, 6, &[]);
        p.events(&mut s);
    }
    let first: super::WlSurface = client
        .object_from_protocol_id(&s.display_handle, ROOT)
        .unwrap();
    assert_eq!(s.window_ids.len(), 4);
    for w in s.window_ids.keys() {
        let top = w.toplevel().unwrap();
        assert_eq!(owns_frame(top), top.wl_surface() == &first);
    }
}

// The client generation is a synthetic test discriminator, not an app identity.
#[test]
fn global_visibility_is_decided_before_creating_windows() {
    fn advertised(s: &mut Luma, generation: u64) -> bool {
        let (mut p, _client) = super::foreign_wire::connect_with(s, generation, &[]);
        p.request(1, 1, &[3]); // enumerate again on an otherwise empty connection
        let name = "zxdg_decoration_manager_v1";
        p.events(s).iter().any(|(id, op, args)| {
            (*id, *op) == (3, 0)
                && args[1] as usize == name.len() + 1
                && args[2..]
                    .iter()
                    .flat_map(|w| w.to_ne_bytes())
                    .take(name.len())
                    .eq(name.bytes())
        })
    }
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    assert!(!advertised(&mut s, 1));
    let _global = XdgDecorationState::new_with_filter::<Luma, _>(&s.display_handle, |client| {
        client
            .get_data::<super::ClientState>()
            .is_some_and(|data| data.generation == 2)
    });
    assert!(advertised(&mut s, 2));
    assert!(!advertised(&mut s, 3));
    assert!(s.window_ids.is_empty());
}

#[test]
fn bottom_tile_reserves_the_caption_inside_its_own_half() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let (mut p, window) = mapped_fixture(&mut s);
    let work = s.work_area().unwrap();
    s.set_tile_margins(false);
    assert!(s.set_window_layout(&window, "tile_bottom"));
    let events = p.events(&mut s);
    let target = work.size.h - work.size.h / 2 - crate::xdg_decoration::HEIGHT;
    assert!(events
        .iter()
        .any(|(id, op, args)| (*id, *op) == (TOP, 0)
            && args[..2] == [work.size.w as u32, target as u32]));
    p.request(XDG, 4, &[configure(&events)]);
    attach(&mut p, 13, work.size.w as u32, target as u32);
    p.request(ROOT, 6, &[]);
    p.events(&mut s);
    let bar = crate::xdg_decoration::frame_rect(&s, &window).unwrap();
    assert_eq!(bar.loc.y, work.loc.y + work.size.h / 2);
    let client = s.space.element_geometry(&window).unwrap();
    assert_eq!(client.loc.y + client.size.h, work.loc.y + work.size.h);
}
