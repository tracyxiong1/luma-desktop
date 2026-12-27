//! Exercise the actual Luma xdg-output handler over an anonymous Wayland connection.
//! Only wl_output and zxdg_output_manager_v1 are advertised. No session or renderer.
#[path = "../src/output/xdg.rs"]
mod xdg;
use smithay::{
    desktop::{Space, Window},
    output::{Mode, Output, PhysicalProperties, Subpixel},
    reexports::wayland_server::{
        backend::{ClientData, GlobalId},
        protocol::wl_surface::WlSurface,
        Client, Display,
    },
    utils::Transform,
    wayland::{
        compositor::{CompositorClientState, CompositorHandler, CompositorState},
        output::{OutputHandler, OutputManagerState},
    },
};
use std::{
    io::{ErrorKind, Read, Write},
    os::unix::net::UnixStream,
    sync::Arc,
};

#[derive(Default)]
struct Peer(CompositorClientState);
impl ClientData for Peer {}
struct Luma;
impl Luma {
    fn compositor_for_client(client: &Client) -> &CompositorClientState {
        &client.get_data::<Peer>().unwrap().0
    }
}
impl OutputHandler for Luma {}
impl CompositorHandler for Luma {
    fn compositor_state(&mut self) -> &mut CompositorState {
        unreachable!()
    }
    fn client_compositor_state<'a>(&self, client: &'a Client) -> &'a CompositorClientState {
        Self::compositor_for_client(client)
    }
    fn commit(&mut self, _: &WlSurface) {
        unreachable!()
    }
}

fn wire_words(bytes: &[u8]) -> impl Iterator<Item = u32> + '_ {
    let (words, trailing) = bytes.as_chunks::<4>();
    assert!(trailing.is_empty());
    words.iter().copied().map(u32::from_ne_bytes)
}

fn screen() -> Output {
    let output = Output::new(
        "test-2".into(),
        PhysicalProperties {
            size: (0, 0).into(),
            subpixel: Subpixel::Unknown,
            make: "test".into(),
            model: "two".into(),
        },
    );
    let mode = Mode {
        size: (800, 1000).into(),
        refresh: 60_000,
    };
    xdg::change(
        &output,
        Some(mode),
        Some(Transform::Normal),
        1.5,
        Some((641, -2).into()),
    );
    output.set_preferred(mode);
    output
}

// All messages in this tiny protocol subset consist of native-endian 32-bit
// words (including padded UTF-8 strings). Use the existing server dependency.
type Event = (u32, u32, Vec<u32>);
struct Wire {
    display: Display<Luma>,
    peer: Arc<Peer>,
    stream: UnixStream,
    output: Output,
    global: GlobalId,
    output_name: u32,
    manager_name: u32,
}
fn string(words: &[u32]) -> String {
    let bytes: Vec<_> = words[1..].iter().flat_map(|w| w.to_ne_bytes()).collect();
    String::from_utf8(bytes[..words[0] as usize - 1].to_vec()).unwrap()
}
impl Wire {
    fn new() -> Self {
        let display = Display::new().unwrap();
        let mut handle = display.handle();
        let (server, stream) = UnixStream::pair().unwrap();
        let peer = Arc::new(Peer::default());
        handle.insert_client(server, peer.clone()).unwrap();
        OutputManagerState::new_with_xdg_output::<Luma>(&handle);
        let output = screen();
        let global = output.create_global::<Luma>(&handle);
        let mut wire = Self {
            display,
            peer,
            stream,
            output,
            global,
            output_name: 0,
            manager_name: 0,
        };
        wire.request(1, 1, &[2]); // wl_display.get_registry
        for (id, op, args) in wire.events() {
            assert_eq!((id, op), (2, 0));
            match string(&args[1..]).as_str() {
                "wl_output" => wire.output_name = args[0],
                "zxdg_output_manager_v1" => wire.manager_name = args[0],
                _ => unreachable!(),
            }
        }
        assert_ne!(wire.output_name, wire.manager_name);
        wire
    }
    fn request(&mut self, id: u32, opcode: u32, args: &[u32]) {
        let size = (2 + args.len() as u32) * 4;
        for word in [id, size << 16 | opcode].iter().chain(args) {
            self.stream.write_all(&word.to_ne_bytes()).unwrap();
        }
    }
    fn bind(&mut self, id: u32, name: u32, interface: &str, version: u32) {
        let mut text = interface.as_bytes().to_vec();
        text.push(0);
        let mut args = vec![name, text.len() as u32];
        text.resize(text.len().next_multiple_of(4), 0);
        args.extend(wire_words(&text));
        args.extend([version, id]);
        self.request(2, 0, &args);
    }
    fn listen(&mut self, version: u32, wl_version: u32) -> Vec<Event> {
        self.bind(3, self.manager_name, "zxdg_output_manager_v1", version);
        self.bind(4, self.output_name, "wl_output", wl_version);
        self.events();
        self.request(3, 1, &[5, 4]); // manager.get_xdg_output
        self.events()
    }
    fn events(&mut self) -> Vec<Event> {
        self.display.dispatch_clients(&mut Luma).unwrap();
        self.display.flush_clients().unwrap();
        self.stream.set_nonblocking(true).unwrap();
        let mut data = Vec::new();
        let error = self.stream.read_to_end(&mut data).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::WouldBlock);
        self.stream.set_nonblocking(false).unwrap();
        let words: Vec<_> = wire_words(&data).collect();
        let mut events = Vec::new();
        let mut rest = words.as_slice();
        while !rest.is_empty() {
            let id = rest[0];
            let op = rest[1] & 0xffff;
            let size = (rest[1] >> 16) as usize;
            assert!(size >= 8 && size.is_multiple_of(4));
            let end = size / 4;
            assert_ne!((id, op), (1, 0), "wl_display.error {rest:?}");
            events.push((id, op, rest[2..end].to_vec()));
            rest = &rest[end..];
        }
        events
    }
}

fn ids(events: &[Event]) -> Vec<(u32, u32)> {
    events.iter().map(|&(id, op, _)| (id, op)).collect()
}

#[test]
fn versions_group_initial_and_scale_updates() {
    for version in 1..=3 {
        let mut wire = Wire::new();
        let initial = wire.listen(version, 4);
        let mut expected = vec![(5, 0), (5, 1)];
        assert_eq!(initial[0].2, [641, (-2_i32) as u32]);
        assert_eq!(initial[1].2, [534, 667]);
        if version >= 2 {
            expected.extend([(5, 3), (5, 4)]);
            assert_eq!(string(&initial[2].2), wire.output.name());
            assert_eq!(string(&initial[3].2), wire.output.description());
        }
        if version < 3 {
            expected.push((5, 2));
        }
        expected.push((4, 2));
        assert_eq!(ids(&initial), expected);
        wire.request(3, 0, &[]); // manager.destroy keeps its outputs alive
        wire.events();
        xdg::change(&wire.output, None, None, 1.25, None);
        let changed = wire.events();
        assert_eq!(changed[0].2, [640, 800]);
        let mut expected = vec![(5, 1)];
        if version < 3 {
            expected.push((5, 2));
        }
        expected.extend([(4, 3), (4, 2)]);
        assert_eq!(ids(&changed), expected);
    }
}

#[test]
fn client_scale_applies_after_space_rounding_and_updates_position() {
    let mut wire = Wire::new();
    wire.peer.0.set_client_scale(1.5);
    let initial = wire.listen(3, 2);
    assert_eq!(initial[0].2, [962, (-3_i32) as u32]);
    assert_eq!(initial[1].2, [801, 1001]);
    wire.peer.0.set_client_scale(2.0);
    xdg::change(&wire.output, None, None, 1.5, None);
    let events = wire.events();
    assert_eq!(ids(&events), [(5, 1), (5, 0), (4, 3), (4, 2)]);
    assert_eq!(events[0].2, [1068, 1334]);
    assert_eq!(events[1].2, [1282, (-4_i32) as u32]);
}

#[test]
fn only_live_bindings_receive_updates() {
    let mut wire = Wire::new();
    wire.listen(3, 4);
    wire.bind(6, wire.output_name, "wl_output", 3);
    wire.events();
    wire.request(3, 1, &[7, 6]);
    wire.request(3, 1, &[8, 4]);
    let clones = wire.events();
    assert_eq!(
        ids(&clones),
        [
            (7, 0),
            (7, 1),
            (7, 3),
            (7, 4),
            (6, 2),
            (8, 0),
            (8, 1),
            (8, 3),
            (8, 4),
            (4, 2)
        ]
    );
    xdg::change(&wire.output, None, None, 2.0, None);
    assert_eq!(
        ids(&wire.events()),
        [(5, 1), (7, 1), (8, 1), (4, 3), (4, 2), (6, 3), (6, 2)]
    );
    wire.request(5, 0, &[]); // xdg_output.destroy
    wire.request(6, 0, &[]); // wl_output.release before its v3 listener
    wire.events();
    xdg::change(&wire.output, None, None, 1.5, None);
    assert_eq!(ids(&wire.events()), [(8, 1), (4, 3), (4, 2)]);
    wire.request(8, 0, &[]);
    wire.events();
    xdg::change(&wire.output, None, None, 2.0, None);
    assert_eq!(ids(&wire.events()), [(4, 3), (4, 2)]);
}

#[test]
fn replacement_with_the_same_name_cannot_inherit_an_old_subscription() {
    let mut wire = Wire::new();
    wire.listen(3, 4);
    let handle = wire.display.handle();
    xdg::retire(&wire.output);
    handle.disable_global::<Luma>(wire.global.clone());
    let replacement = screen();
    replacement.create_global::<Luma>(&handle);
    let announcements = wire.events();
    assert_eq!(ids(&announcements), [(2, 1), (2, 0)]);
    let new_name = announcements[1].2[0];
    assert_ne!(new_name, wire.output_name);
    wire.bind(6, new_name, "wl_output", 4);
    wire.events();
    wire.request(3, 1, &[7, 6]);
    wire.request(3, 1, &[8, 4]); // late bind to the disabled output
    let late = wire.events();
    assert_eq!(&ids(&late)[5..], &[(8, 0), (8, 1), (8, 3), (8, 4), (4, 2)]);
    // Replaying a local update on a retired Output must reach no xdg object.
    xdg::change(&wire.output, None, None, 2.0, None);
    assert_eq!(ids(&wire.events()), [(4, 3), (4, 2)]);
    xdg::change(&replacement, None, None, 1.25, None);
    assert_eq!(ids(&wire.events()), [(7, 1), (6, 3), (6, 2)]);
    handle.remove_global::<Luma>(wire.global.clone());
    let old = wire.output.downgrade();
    wire.output = replacement;
    assert!(old.upgrade().is_none());

    // The client still has the old wl_output object, but its global and
    // physical Output are gone. It cannot acquire the replacement's identity.
    wire.request(3, 1, &[9, 4]);
    wire.request(3, 1, &[10, 6]);
    assert_eq!(
        ids(&wire.events()),
        [(10, 0), (10, 1), (10, 3), (10, 4), (6, 2)]
    );
}

#[test]
fn legacy_wl_output_cannot_receive_done_or_redirect_it_to_a_sibling() {
    let mut wire = Wire::new();
    wire.bind(3, wire.manager_name, "zxdg_output_manager_v1", 3);
    wire.bind(4, wire.output_name, "wl_output", 1);
    wire.bind(5, wire.output_name, "wl_output", 4);
    wire.events();
    wire.request(3, 1, &[6, 4]);
    // Compatibility observation only. A v1 wl_output cannot complete a v3 batch.
    assert_eq!(
        ids(&wire.events()),
        [(6, 0), (6, 1), (6, 3), (6, 4), (6, 2)]
    );
    xdg::change(&wire.output, None, None, 1.25, None);
    assert_eq!(ids(&wire.events()), [(6, 1), (6, 2), (5, 3), (5, 2)]);
}

#[test]
fn rotated_odd_modes_match_space_even_after_repeated_updates() {
    let mut wire = Wire::new();
    wire.listen(3, 4);
    let mut space = Space::<Window>::default();
    for transform in [
        Transform::Normal,
        Transform::_90,
        Transform::_180,
        Transform::_270,
    ] {
        for scale in [1.0, 1.25, 1.5, 2.0] {
            let mode = Mode {
                size: (959, 1055).into(),
                refresh: 60_000,
            };
            xdg::change(
                &wire.output,
                Some(mode),
                Some(transform),
                scale,
                Some((512, 0).into()),
            );
            space.map_output(&wire.output, (512, 0));
            let area = space.output_geometry(&wire.output).unwrap();
            let events = wire.events();
            assert_eq!(
                ids(&events),
                [(5, 1), (5, 0), (4, 1), (4, 0), (4, 3), (4, 2)]
            );
            assert_eq!(events[0].2, [area.size.w as u32, area.size.h as u32]);
            assert_eq!(events[1].2, [area.loc.x as u32, area.loc.y as u32]);
        }
    }
}

#[test]
fn old_xdg_versions_complete_without_a_wl_output_done() {
    for version in [1, 2] {
        for wl_version in [1, 3] {
            let mut wire = Wire::new();
            let initial = wire.listen(version, wl_version);
            let mut expected = vec![(5, 0), (5, 1)];
            if version == 2 {
                expected.extend([(5, 3), (5, 4)]);
            }
            expected.push((5, 2));
            if wl_version == 3 {
                expected.push((4, 2));
            }
            assert_eq!(ids(&initial), expected);
            if wl_version == 3 {
                wire.request(4, 0, &[]); // wl_output.release
                assert_eq!(wire.events(), [(1, 1, vec![4])]); // wl_display.delete_id
            }
            xdg::change(&wire.output, None, None, 1.25, None);
            assert_eq!(ids(&wire.events()), [(5, 1), (5, 2)]);
        }
    }
}

#[test]
fn wl_output_id_reuse_does_not_revive_a_v3_listener() {
    let mut wire = Wire::new();
    wire.listen(3, 4);
    wire.request(4, 0, &[]);
    assert_eq!(wire.events(), [(1, 1, vec![4])]);
    wire.bind(4, wire.output_name, "wl_output", 4);
    wire.events();
    wire.request(3, 1, &[6, 4]);
    wire.events();
    xdg::change(&wire.output, None, None, 1.25, None);
    assert_eq!(ids(&wire.events()), [(6, 1), (4, 3), (4, 2)]);
}

#[test]
fn two_clients_can_use_identical_ids_with_different_scales() {
    let mut wire = Wire::new();
    wire.listen(3, 4);
    let (server, mut other) = UnixStream::pair().unwrap();
    let peer = Arc::new(Peer::default());
    peer.0.set_client_scale(2.0);
    wire.display
        .handle()
        .insert_client(server, peer.clone())
        .unwrap();
    std::mem::swap(&mut other, &mut wire.stream);
    wire.request(1, 1, &[2]);
    wire.events();
    let initial = wire.listen(3, 4);
    assert_eq!(initial[1].2, [1068, 1334]);
    xdg::change(&wire.output, None, None, 1.25, None);
    let second = wire.events();
    assert_eq!(second[0].2, [1280, 1600]);
    wire.request(4, 0, &[]);
    assert_eq!(wire.events(), [(1, 1, vec![4])]);
    std::mem::swap(&mut other, &mut wire.stream);
    let first = wire.events();
    assert_eq!(first[0].2, [640, 800]);
    assert_eq!(ids(&first), ids(&second));
    xdg::change(&wire.output, None, None, 1.5, None);
    assert_eq!(ids(&wire.events()), [(5, 1), (4, 3), (4, 2)]);
    std::mem::swap(&mut other, &mut wire.stream);
    assert_eq!(wire.events(), []);
}

#[test]
fn v3_with_only_a_v1_core_binding_is_a_legacy_observation() {
    let mut wire = Wire::new();
    let initial = wire.listen(3, 1);
    assert_eq!(ids(&initial), [(5, 0), (5, 1), (5, 3), (5, 4), (5, 2)]);
    xdg::change(&wire.output, None, None, 1.25, None);
    assert_eq!(ids(&wire.events()), [(5, 1), (5, 2)]);
}

#[test]
fn rebinding_after_a_scale_change_uses_the_current_client_not_the_old_listener() {
    let mut wire = Wire::new();
    wire.listen(3, 4);
    for (scale, size, position) in [
        (1.5, [801, 1001], [962, (-3i32) as u32]),
        (2.0, [1068, 1334], [1282, (-4i32) as u32]),
        (1.0, [534, 667], [641, (-2i32) as u32]),
    ] {
        wire.peer.0.set_client_scale(scale);
        wire.request(3, 1, &[6, 4]);
        let initial = wire.events();
        assert_eq!(ids(&initial), [(6, 0), (6, 1), (6, 3), (6, 4), (4, 2)]);
        assert_eq!(initial[0].2, position);
        assert_eq!(initial[1].2, size);

        // Only the older listener needs a position correction. Both see the
        // same scaled extent and the same final wl_output.done.
        xdg::change(&wire.output, None, None, 1.5, None);
        let changed = wire.events();
        assert_eq!(ids(&changed), [(5, 1), (5, 0), (6, 1), (4, 3), (4, 2)]);
        assert_eq!(changed[0].2, size);
        assert_eq!(changed[1].2, position);
        assert_eq!(changed[2].2, size);
        wire.request(6, 0, &[]);
        assert_eq!(wire.events(), [(1, 1, vec![6])]);
    }
}
