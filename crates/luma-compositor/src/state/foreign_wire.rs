//! Drive actual xdg-shell and xdg-foreign-v2 on private, in-memory test displays.
//! No renderer: supply the mapped bit required by Luma's parent policy. Modal
//! presentation and workspace admission stay in verify-modal-protocol.py.
use super::{
    input_popup_wire::{Event, Peer},
    ClientState, Display, EventLoop, Luma,
};
use smithay::{
    desktop::Window,
    reexports::{
        wayland_protocols::xdg::shell::server::xdg_toplevel::XdgToplevel, wayland_server::Client,
    },
};
use std::{os::unix::net::UnixStream, sync::Arc};

fn connect(state: &mut Luma, generation: u64) -> (Peer, Client) {
    connect_with(
        state,
        generation,
        &[
            (3, "wl_compositor"),
            (4, "xdg_wm_base"),
            (5, "zxdg_exporter_v2"),
            (6, "zxdg_importer_v2"),
        ],
    )
}

pub(super) fn connect_with(
    state: &mut Luma,
    generation: u64,
    bindings: &[(u32, &str)],
) -> (Peer, Client) {
    let (server, stream) = UnixStream::pair().unwrap();
    let client = state
        .display_handle
        .insert_client(
            server,
            Arc::new(ClientState {
                generation,
                ..Default::default()
            }),
        )
        .unwrap();
    let mut peer = Peer(stream);
    peer.request(1, 1, &[2]);
    let globals = peer.events(state);
    for &(id, name) in bindings {
        let (_, _, global) = globals
            .iter()
            .find(|(registry, opcode, words)| {
                (*registry, *opcode) == (2, 0)
                    && words[1] as usize == name.len() + 1
                    && words[2..]
                        .iter()
                        .flat_map(|word| word.to_ne_bytes())
                        .take(name.len())
                        .eq(name.bytes())
            })
            .unwrap();
        let mut bind = global.clone();
        *bind.last_mut().unwrap() = 1;
        bind.push(id);
        peer.request(2, 0, &bind);
    }
    (peer, client)
}

impl Peer {
    fn top(&mut self, state: &mut Luma, client: &Client, surface: u32) -> Window {
        self.request(3, 0, &[surface]);
        self.request(4, 2, &[surface + 1, surface]);
        self.role(state, client, surface)
    }

    fn role(&mut self, state: &mut Luma, client: &Client, surface: u32) -> Window {
        self.request(surface + 1, 1, &[surface + 2]);
        self.events(state);
        let top: XdgToplevel = client
            .object_from_protocol_id(&state.display_handle, surface + 2)
            .unwrap();
        let window = state
            .window_ids
            .keys()
            .find(|w| w.toplevel().is_some_and(|t| t.xdg_toplevel() == &top))
            .unwrap()
            .clone();
        assert!(state.mapped_windows.insert(window.clone()));
        window
    }

    fn export(&mut self, state: &mut Luma, id: u32, surface: u32) -> Vec<u32> {
        self.request(5, 1, &[id, surface]);
        let (_, _, handle) = self
            .events(state)
            .into_iter()
            .find(|(target, op, _)| (*target, *op) == (id, 0))
            .unwrap();
        let length = handle[0] as usize;
        assert!((2..=64).contains(&length));
        let bytes: Vec<_> = handle[1..]
            .iter()
            .flat_map(|word| word.to_ne_bytes())
            .collect();
        assert_eq!(bytes[length - 1], 0);
        assert!(bytes[..length - 1].iter().all(u8::is_ascii_alphanumeric));
        handle
    }

    fn import(&mut self, id: u32, handle: &[u32]) {
        let mut args = vec![id];
        args.extend_from_slice(handle);
        self.request(6, 1, &args);
    }
}

fn relation(state: &Luma, child: &Window, parent: Option<&Window>) {
    assert_eq!(state.window_store.parent(child), parent);
    assert_eq!(
        child.toplevel().unwrap().parent(),
        parent.map(|window| window.toplevel().unwrap().wl_surface().clone())
    );
    if let Some(parent) = parent {
        assert!(state.trusted_transient_relation(child, parent));
    }
}

fn revoked(events: Vec<Event>, imports: &[u32]) -> Vec<u32> {
    let mut ids = Vec::new();
    for (id, op, args) in events {
        if imports.contains(&id) {
            assert_eq!(op, 0);
            assert!(args.is_empty());
            ids.push(id);
        }
    }
    ids.sort_unstable();
    ids
}

#[test]
fn tiling_rechecks_the_current_parent_and_live_presentation() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let (mut app, client) = connect(&mut s, 1);
    let parent = app.top(&mut s, &client, 7);
    let child = app.top(&mut s, &client, 10);

    // Supply the two observations from a control row. The actual role
    // has no buffer, so an independent command must still reject it.
    assert!(!s.can_tile_with(&child, || false, || unreachable!()));
    assert!(!s.can_tile_with(&child, || true, || parent.clone()));
    assert!(s.can_tile_with(&child, || true, || child.clone()));
    assert!(!s.can_center_with_tiling(&child, false));
    assert!(!s.can_tile(&child));
    assert!(!s.can_center_window(&child));

    app.request(12, 1, &[9]);
    app.events(&mut s);
    relation(&s, &child, Some(&parent));
    assert!(!s.can_tile_with(&child, || unreachable!(), || unreachable!()));

    app.request(12, 1, &[0]);
    app.events(&mut s);
    relation(&s, &child, None);
    assert!(s.can_tile_with(&child, || true, || child.clone()));
    assert!(!s.can_tile(&child));
}

#[test]
fn last_request_owns_an_identical_parent() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let (mut app, client) = connect(&mut s, 1);
    let p = app.top(&mut s, &client, 7);
    let c = app.top(&mut s, &client, 10);
    let handle = app.export(&mut s, 13, 7);
    for clear_first in [true, false] {
        app.import(14, &handle);
        app.request(14, 1, &[10]);
        app.events(&mut s);
        relation(&s, &c, Some(&p));
        if clear_first {
            app.request(12, 1, &[0]);
            app.events(&mut s);
            relation(&s, &c, None);
        }
        app.request(12, 1, &[9]);
        app.request(14, 0, &[]);
        app.events(&mut s);
        relation(&s, &c, Some(&p));
    }
    // In the opposite order the import really must revoke the same target.
    app.import(14, &handle);
    app.request(14, 1, &[10]);
    app.request(14, 0, &[]);
    app.events(&mut s);
    relation(&s, &c, None);
}

#[test]
fn unmapping_a_foreign_parent_detaches_without_retiring_its_role() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let (mut owner, server) = connect(&mut s, 1);
    let (mut guest, local) = connect(&mut s, 2);
    let p = owner.top(&mut s, &server, 7);
    let c = guest.top(&mut s, &local, 7);
    let handle = owner.export(&mut s, 10, 7);
    guest.import(10, &handle);
    guest.request(10, 1, &[7]);
    guest.events(&mut s);
    relation(&s, &c, Some(&p));

    s.unmap_window(&p);
    assert!(s.window_ids.contains_key(&p) && !s.mapped_windows.contains(&p));
    assert!(revoked(guest.events(&mut s), &[10]).is_empty());
    relation(&s, &c, None);
    assert!(!s
        .foreign_parents
        .is_parent(c.toplevel().unwrap(), p.toplevel().unwrap()));

    // A request while the parent is unmapped is a clear, not a deferred link.
    guest.request(10, 1, &[7]);
    assert!(revoked(guest.events(&mut s), &[10]).is_empty());
    relation(&s, &c, None);
    assert!(!s
        .foreign_parents
        .is_parent(c.toplevel().unwrap(), p.toplevel().unwrap()));
    assert!(s.mapped_windows.insert(p.clone()));
    assert!(s.refresh_window_parent(&c).is_none());
    relation(&s, &c, None);

    // Only an explicit request after remapping reuses the still-live import.
    guest.request(10, 1, &[7]);
    guest.events(&mut s);
    relation(&s, &c, Some(&p));
    owner.request(10, 0, &[]);
    owner.events(&mut s);
    assert_eq!(revoked(guest.events(&mut s), &[10]), [10]);
    relation(&s, &c, None);
}

#[test]
fn initial_workspace_keeps_the_captured_client_across_a_later_switch() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let first = s.workspaces.active;
    let second = s.workspaces.create_in_background().unwrap();
    let (mut owner, client) = connect(&mut s, 1);
    // Supply only the instance ID for placement. No presentation grant.
    client
        .get_data::<ClientState>()
        .unwrap()
        .launch_instance
        .store(41, std::sync::atomic::Ordering::Relaxed);
    let active = owner.top(&mut s, &client, 7);
    s.assign_window_workspace(&active, None);
    s.active_window = Some(active);

    let (mut guest, other) = connect(&mut s, 2);
    let waiting = guest.top(&mut s, &other, 7);
    assert!(s.mapped_windows.remove(&waiting));
    s.assign_window_workspace(&waiting, None);
    assert_eq!(s.window_workspace(&waiting), Some(first));
    s.active_window = None;
    assert!(s.workspaces.select(second));
    assert!(s.mapped_windows.insert(waiting.clone()));
    s.assign_window_workspace(&waiting, None);
    // Mirror the passive first-map placement write, with no user claim.
    s.workspaces.assign(s.window_ids[&waiting], second);
    s.assign_window_workspace(&waiting, None);
    assert_eq!(s.window_workspace(&waiting), Some(second));
    s.resolve_owner_workspace(&waiting, 41, Some(second));
    assert_eq!(s.window_workspace(&waiting), Some(first));
    assert!(!s.window_workspace_admitted(&waiting));

    // A new independent root of the active client already has a destination.
    assert!(s.workspaces.select(first));
    s.active_window = Some(waiting);
    let sibling = guest.top(&mut s, &other, 10);
    s.assign_window_workspace(&sibling, None);
    s.resolve_owner_workspace(&sibling, 41, Some(second));
    assert_eq!(s.window_workspace(&sibling), Some(first));
}

#[test]
fn initial_workspace_distinguishes_a_parent_without_membership_from_a_new_root() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let first = s.workspaces.active;
    let second = s.workspaces.create_in_background().unwrap();
    let (mut app, client) = connect(&mut s, 1);
    let parent = app.top(&mut s, &client, 7);
    let child = app.top(&mut s, &client, 10);
    let old_id = s.window_ids[&parent];
    assert_eq!(s.window_workspace(&parent), None);
    app.request(12, 1, &[9]);
    app.events(&mut s);
    relation(&s, &child, Some(&parent));
    assert_eq!(s.window_workspace(&child), Some(first));

    app.request(9, 0, &[]);
    app.events(&mut s);
    relation(&s, &child, None);
    assert_eq!(s.workspaces.window(old_id), None);
    s.resolve_owner_workspace(&child, 42, Some(second));
    assert_eq!(s.window_workspace(&child), Some(first));

    let replacement = app.role(&mut s, &client, 7);
    assert_ne!(s.window_ids[&replacement], old_id);
    assert_eq!(s.window_workspace(&replacement), None);
    s.assign_window_workspace(&replacement, None);
    s.resolve_owner_workspace(&replacement, 42, Some(second));
    assert_eq!(s.window_workspace(&replacement), Some(second));
    app.request(12, 1, &[9]);
    app.events(&mut s);
    relation(&s, &child, Some(&replacement));
    assert_eq!(s.window_workspace(&child), Some(second));
}

#[test]
fn window_group_keeps_id_order_across_parent_replacement() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let (mut app, client) = connect(&mut s, 1);
    // Register in the opposite order to the parent chain.
    let leaf = app.top(&mut s, &client, 7);
    let parent = app.top(&mut s, &client, 10);
    let root = app.top(&mut s, &client, 13);
    app.request(12, 1, &[15]);
    app.request(9, 1, &[12]);
    app.events(&mut s);
    assert_eq!(
        s.window_group(&leaf),
        [leaf.clone(), parent.clone(), root.clone()]
    );

    assert_eq!(s.window_group_root(&leaf), root);
    assert!(s.is_window_descendant(&leaf, &leaf));
    assert!(s.is_window_descendant(&leaf, &parent));
    assert!(s.is_window_descendant(&leaf, &root));
    assert!(!s.is_window_descendant(&root, &leaf));

    // Isolate membership filtering from the effects of unmap_window.
    assert!(s.mapped_windows.remove(&parent));
    assert_eq!(s.window_group_root(&leaf), root);
    assert!(s.is_window_descendant(&leaf, &root));
    assert_eq!(s.window_group(&root), [leaf.clone(), root.clone()]);
    assert!(s.mapped_windows.insert(parent.clone()));

    app.request(12, 0, &[]);
    app.events(&mut s);
    relation(&s, &leaf, Some(&root));
    assert!(s.window_group(&parent).is_empty());
    assert_eq!(s.window_group_root(&leaf), root);
    assert!(!s.is_window_descendant(&leaf, &parent));
    let replacement = app.role(&mut s, &client, 10);
    assert!(!s.is_window_descendant(&leaf, &replacement));
    assert_eq!(s.window_group_root(&replacement), replacement);
    assert_eq!(
        s.window_group(&replacement),
        std::slice::from_ref(&replacement)
    );
    assert_eq!(s.window_group(&root), [leaf, root.clone()]);
}

#[test]
fn replacing_either_role_cannot_revive_an_old_owner() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let (mut app, client) = connect(&mut s, 1);
    let p = app.top(&mut s, &client, 7);
    let c = app.top(&mut s, &client, 10);
    let old = app.export(&mut s, 13, 7);
    app.import(14, &old);
    app.request(14, 1, &[10]);
    app.events(&mut s);
    relation(&s, &c, Some(&p));
    app.request(12, 0, &[]);
    app.events(&mut s);
    assert!(!s.window_ids.contains_key(&c));
    let c = app.role(&mut s, &client, 10);
    relation(&s, &c, None);
    app.request(12, 1, &[9]);
    app.request(14, 0, &[]);
    app.events(&mut s);
    relation(&s, &c, Some(&p));
    app.import(14, &old);
    app.request(14, 1, &[10]);
    app.request(9, 0, &[]);
    assert_eq!(revoked(app.events(&mut s), &[14]), [14]);
    relation(&s, &c, None);
    let p = app.role(&mut s, &client, 7);
    let new = app.export(&mut s, 15, 7);
    assert_ne!(old, new);
    app.import(16, &new);
    app.request(16, 1, &[10]);
    app.request(13, 0, &[]); // delayed destruction of the old export
    app.request(14, 1, &[10]); // inert import
    app.request(14, 0, &[]);
    assert!(revoked(app.events(&mut s), &[14, 16]).is_empty());
    relation(&s, &c, Some(&p));
    app.request(15, 0, &[]);
    assert_eq!(revoked(app.events(&mut s), &[16]), [16]);
    relation(&s, &c, None);
}

#[test]
fn imports_survive_managers_and_retire_only_their_own_children() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let (mut owner, server) = connect(&mut s, 1);
    let (mut guest, local) = connect(&mut s, 2);
    let p = owner.top(&mut s, &server, 7);
    let a = guest.top(&mut s, &local, 7);
    let b = guest.top(&mut s, &local, 10);
    assert!(!s.trusted_transient_relation(&a, &p));
    let one = owner.export(&mut s, 10, 7);
    let two = owner.export(&mut s, 11, 7);
    assert_ne!(one, two);
    owner.request(5, 0, &[]);
    owner.events(&mut s);
    guest.import(13, &one);
    guest.import(14, &two);
    guest.import(15, &one); // idle
    guest.request(6, 0, &[]);
    guest.request(13, 1, &[7]);
    guest.request(13, 1, &[10]);
    guest.request(14, 1, &[7]);
    let imports = [13, 14, 15];
    assert!(revoked(guest.events(&mut s), &imports).is_empty());
    relation(&s, &a, Some(&p));
    relation(&s, &b, Some(&p));
    owner.request(10, 0, &[]);
    owner.events(&mut s);
    assert_eq!(revoked(guest.events(&mut s), &imports), [13, 15]);
    relation(&s, &a, Some(&p));
    relation(&s, &b, None);
    assert!(!s.trusted_transient_relation(&b, &p));
    guest.request(13, 1, &[10]);
    guest.request(13, 0, &[]);
    assert!(revoked(guest.events(&mut s), &imports).is_empty());
    relation(&s, &b, None);
    drop(owner);
    assert_eq!(revoked(guest.events(&mut s), &imports), [14]);
    relation(&s, &a, None);
}

// Protocol errors are fatal, so a fresh, isolated client owns each case.
// Read the wire header directly, as Peer::events expects a usable client.
fn invalid_surface(s: &mut Luma, app: &mut Peer, offending: u32) {
    use std::io::Read;
    s.dispatch_wayland_requests();
    s.display_handle.flush_clients().unwrap();
    app.0.set_nonblocking(true).unwrap();
    let mut message = [0; 16];
    app.0.read_exact(&mut message).unwrap();
    let (words, tail) = message.as_chunks::<4>();
    assert!(tail.is_empty());
    let header = words
        .iter()
        .copied()
        .map(u32::from_ne_bytes)
        .collect::<Vec<_>>();
    assert_eq!(header[0], 1); // wl_display
    assert_eq!(header[1] & 0xffff, 0); // error
    assert_eq!(header[2], offending);
    assert_eq!(header[3], 0); // invalid_surface on exporter or imported
}

#[test]
fn a_roleless_surface_cannot_export_or_receive_a_parent() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let (mut app, _) = connect(&mut s, 1);
    app.request(3, 0, &[7]); // only a wl_surface
    app.request(5, 1, &[8, 7]);
    invalid_surface(&mut s, &mut app, 5);

    let (mut app, client) = connect(&mut s, 2);
    app.top(&mut s, &client, 7);
    let handle = app.export(&mut s, 10, 7);
    app.import(11, &handle);
    app.request(3, 0, &[12]); // only a wl_surface
    app.request(11, 1, &[12]);
    invalid_surface(&mut s, &mut app, 11);
}

#[test]
fn imported_parent_cannot_close_an_existing_native_chain() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let (mut app, client) = connect(&mut s, 1);
    let p = app.top(&mut s, &client, 7);
    let c = app.top(&mut s, &client, 10);
    app.request(12, 1, &[9]); // C -> P
    app.events(&mut s);
    relation(&s, &c, Some(&p));
    let handle = app.export(&mut s, 13, 10);
    app.import(14, &handle);
    app.request(14, 1, &[7]); // attempted P -> C
    invalid_surface(&mut s, &mut app, 14);
}
