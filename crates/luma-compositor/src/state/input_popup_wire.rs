//! Exercise the real text-input and input-method dispatchers without a renderer.
use super::{ClientState, Display, EventLoop, Luma, WlSurface};
use crate::focus::KeyboardFocus;
use smithay::{
    desktop::{PopupKind, PopupManager},
    utils::SERIAL_COUNTER,
};
use std::{
    io::{ErrorKind, Read, Write},
    os::unix::net::UnixStream,
    sync::{atomic::Ordering, Arc},
};

mod virtual_modifiers;

// IDs are local to each connection. Both use 2=registry, 3=compositor,
// 4=seat, 5=manager, 6=text_input or input_method, 7=initial wl_surface.
const TEXT: u32 = 6;
const IM: u32 = 6;
const SURFACE: u32 = 7;
const A: [u32; 4] = [118, 112, 2, 26];
const B: [u32; 4] = [53, 145, 3, 19];

pub(super) type Event = (u32, u32, Vec<u32>);
pub(super) struct Peer(pub(super) UnixStream);

impl Peer {
    fn connect(state: &mut Luma, ime: bool) -> (Self, WlSurface) {
        Self::connect_with(state, ime, &[])
    }

    fn connect_with(state: &mut Luma, ime: bool, extra: &[(u32, &str)]) -> (Self, WlSurface) {
        let (server, stream) = UnixStream::pair().unwrap();
        let client = state
            .display_handle
            .insert_client(
                server,
                Arc::new(ClientState {
                    generation: if ime { 2 } else { 1 },
                    pid: ime.then(|| std::process::id() as i32),
                    ..Default::default()
                }),
            )
            .unwrap();
        let mut peer = Self(stream);
        peer.request(1, 1, &[2]); // get_registry
        let globals = peer.events(state);
        let lookup = |name: &str| {
            globals
                .iter()
                .find(|(id, op, args)| {
                    assert_eq!((*id, *op), (2, 0));
                    let bytes = args[2..].iter().flat_map(|w| w.to_ne_bytes());
                    args[1] as usize == name.len() + 1 && bytes.take(name.len()).eq(name.bytes())
                })
                .map(|(_, _, args)| args)
        };
        let im = "zwp_input_method_manager_v2";
        assert_eq!(lookup(im).is_some(), ime);
        let manager = if ime { im } else { "zwp_text_input_manager_v3" };
        let bind = |peer: &mut Self, id, name: &str| {
            // registry.global and registry.bind share the name + string prefix.
            let mut args = lookup(name).unwrap().clone();
            *args.last_mut().unwrap() = 1;
            args.push(id);
            peer.request(2, 0, &args);
        };
        for (id, name) in [(3, "wl_compositor"), (4, "wl_seat"), (5, manager)] {
            bind(&mut peer, id, name);
        }
        if ime {
            peer.request(5, 0, &[4, IM]); // get_input_method
        } else {
            peer.request(5, 1, &[TEXT, 4]); // get_text_input
        }
        peer.request(3, 0, &[SURFACE]);
        for &(id, name) in extra {
            bind(&mut peer, id, name);
        }
        assert!(matches!(peer.events(state).as_slice(), [(4, 0, _)])); // seat.capabilities
        let surface = client
            .object_from_protocol_id(&state.display_handle, SURFACE)
            .unwrap();
        (peer, surface)
    }

    pub(super) fn request(&mut self, id: u32, opcode: u32, args: &[u32]) {
        let size = 4 * (2 + args.len() as u32);
        for word in [id, (size << 16) | opcode].iter().chain(args) {
            self.0.write_all(&word.to_ne_bytes()).unwrap();
        }
    }

    pub(super) fn events(&mut self, state: &mut Luma) -> Vec<Event> {
        state.dispatch_wayland_requests();
        // The compositor retires defunct popup nodes after every dispatch.
        // Without this a later dismissal can hit an old role on the same surface.
        state.popups.cleanup();
        state.display_handle.flush_clients().unwrap();
        self.0.set_nonblocking(true).unwrap();
        let mut data = Vec::new();
        let error = self.0.read_to_end(&mut data).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::WouldBlock);
        self.0.set_nonblocking(false).unwrap();
        let (words, tail) = data.as_chunks::<4>();
        assert!(tail.is_empty());
        let mut words = words.iter().copied().map(u32::from_ne_bytes);
        let mut events = Vec::new();
        while let Some(id) = words.next() {
            let header = words.next().unwrap();
            let size = header >> 16;
            assert!(size >= 8 && size % 4 == 0);
            let args = (2..size / 4).map(|_| words.next().unwrap()).collect();
            events.push((id, header & 0xffff, args));
        }
        events
    }
}

fn tracked(parent: &WlSurface) -> Option<(WlSurface, [u32; 4])> {
    let mut popups = PopupManager::popups_for_surface(parent);
    let (PopupKind::InputMethod(popup), _) = popups.next()? else {
        panic!("unexpected popup")
    };
    assert!(popups.next().is_none(), "duplicate popup");
    let r = popup.text_input_rectangle();
    Some((
        popup.wl_surface().clone(),
        [
            r.loc.x as u32,
            r.loc.y as u32,
            r.size.w as u32,
            r.size.h as u32,
        ],
    ))
}

fn text_source(editor: &mut Peer, id: u32, mimes: &[&str]) {
    editor.request(8, 0, &[id]); // create_data_source
    for mime in mimes {
        let mut bytes = mime.as_bytes().to_vec();
        bytes.resize((bytes.len() + 1).next_multiple_of(4), 0);
        let mut args = vec![(mime.len() + 1) as u32];
        args.extend(
            bytes
                .as_chunks::<4>()
                .0
                .iter()
                .copied()
                .map(u32::from_ne_bytes),
        );
        editor.request(id, 0, &args);
    }
}

fn offer_text(editor: &mut Peer, mimes: &[&str]) {
    editor.request(8, 1, &[9, 4]); // get_data_device
    text_source(editor, 10, mimes);
    editor.request(9, 1, &[10, SERIAL_COUNTER.next_serial().into()]); // set_selection
}

#[test]
fn refocusing_a_copy_source_cannot_displace_a_newer_selection() {
    use crate::ime_gate::KeyEvent;
    use smithay::backend::input::KeyState::{Pressed, Released};

    fn copy(state: &mut Luma, peer: &mut Peer) -> [u32; 2] {
        // Ctrl+C through the normal input path. Use the serials the client saw.
        for (code, key) in [
            (37u32, Pressed),
            (54, Pressed),
            (54, Released),
            (37, Released),
        ] {
            state.receive_key(KeyEvent {
                code: code.into(),
                state: key,
                time: 1,
                source: state.remote_input.input_source(),
                origin: None,
                gesture: None,
            });
        }
        peer.events(state)
            .into_iter()
            .filter(|(id, op, args)| (*id, *op) == (10, 3) && args[2] == 46) // wl_keyboard.key(C)
            .map(|(_, _, args)| args[0])
            .collect::<Vec<_>>()
            .try_into()
            .unwrap()
    }

    let mut event_loop = EventLoop::try_new().unwrap();
    let mut state =
        Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let manager = &[(8, "wl_data_device_manager")];
    let (mut editor, origin) = Peer::connect_with(&mut state, false, manager);
    let (mut other, target) = Peer::connect_with(&mut state, false, manager);
    editor.request(8, 1, &[9, 4]); // get_data_device
    editor.request(4, 1, &[10]); // get_keyboard
    editor.events(&mut state);
    let keyboard = state.seat.get_keyboard().unwrap();
    let focus = |state: &mut Luma, surface| {
        keyboard.set_focus(
            state,
            Some(KeyboardFocus::Wayland(surface)),
            SERIAL_COUNTER.next_serial(),
        );
    };
    focus(&mut state, origin.clone());
    let [press, release] = copy(&mut state, &mut editor);
    focus(&mut state, target);
    let leave = editor
        .events(&mut state)
        .into_iter()
        .find(|(id, op, _)| (*id, *op) == (10, 2)) // wl_keyboard.leave
        .unwrap()
        .2[0];
    offer_text(&mut other, &["text/plain"]);
    other.events(&mut state);
    let replacement = state.clipboard_generation;
    assert!(replacement > 0);
    focus(&mut state, origin);

    // A toolkit may submit several sources for the same delayed copy.
    for (id, serial) in [(11, press), (12, press), (13, release), (14, leave)] {
        text_source(&mut editor, id, &["text/plain"]);
        editor.request(9, 1, &[id, serial]);
        editor.request(9, 1, &[id, serial]);
        let replies: Vec<_> = editor
            .events(&mut state)
            .into_iter()
            .filter(|event| event.0 == id)
            .collect();
        assert_eq!(replies, [(id, 2, vec![])]); // wl_data_source.cancelled once
        assert_eq!(state.clipboard_generation, replacement);
    }
    assert_eq!(state.departed_copies.cancelled.len(), 4);
    let [fresh, _] = copy(&mut state, &mut editor);
    text_source(&mut editor, 15, &["text/plain"]);
    editor.request(9, 1, &[15, fresh]);
    editor.events(&mut state);
    assert_eq!(state.clipboard_generation, replacement + 1);
    assert!(other.events(&mut state).contains(&(10, 2, vec![])));
    for id in 11..=14 {
        editor.request(id, 1, &[]); // wl_data_source.destroy
    }
    assert_eq!(deleted_ids(editor.events(&mut state)), [11, 12, 13, 14]);
    assert!(state.departed_copies.cancelled.is_empty());
    assert_eq!(state.clipboard_generation, replacement + 1);
}

#[test]
fn pending_copy_accepts_only_the_first_ordinary_ime_activation() {
    use crate::ime_gate::KeyEvent;
    use smithay::{backend::input::KeyState, input::keyboard::ModifiersState};

    for boundary in [
        "ordinary",
        "sensitive",
        "focus",
        "composition",
        "replacement",
    ] {
        let mut event_loop = EventLoop::try_new().unwrap();
        let mut state =
            Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
        state
            .input_method_pid
            .store(std::process::id() as i32, Ordering::Relaxed);
        let (mut owner, origin) =
            Peer::connect_with(&mut state, false, &[(8, "wl_data_device_manager")]);
        let (mut editor, target) = Peer::connect(&mut state, false);
        let (mut ime, _) = Peer::connect(&mut state, true);
        let keyboard = state.seat.get_keyboard().unwrap();
        keyboard.set_focus(
            &mut state,
            Some(KeyboardFocus::Wayland(origin)),
            SERIAL_COUNTER.next_serial(),
        );
        offer_text(&mut owner, &["text/plain"]);
        owner.events(&mut state);
        keyboard.set_focus(
            &mut state,
            Some(KeyboardFocus::Wayland(target)),
            SERIAL_COUNTER.next_serial(),
        );
        let event = KeyEvent {
            code: 55u32.into(),
            state: KeyState::Pressed,
            time: 1,
            source: state.remote_input.input_source(),
            origin: None,
            gesture: None,
        };
        assert!(state.defer_pending_paste(
            &keyboard,
            ModifiersState {
                ctrl: true,
                ..Default::default()
            },
            event,
            false
        ));
        editor.request(TEXT, 1, &[]);
        if boundary == "sensitive" {
            editor.request(TEXT, 5, &[0, 8]); // password
        }
        editor.request(TEXT, 7, &[]);
        editor.events(&mut state);
        ime.request(IM, 5, &[8]); // grab_keyboard
        ime.events(&mut state);
        assert!(state.ime_owns_focused_keyboard());
        match boundary {
            "focus" => state.ime_gate.focus_changed(),
            "composition" => {
                state.remote_text_input.native_edit(Some(true));
                state.remote_text_input.native_done();
            }
            "replacement" => {
                state.refresh_protected_paste();
                assert!(state.protected_paste.is_some());
                ime.request(8, 0, &[]); // release
                ime.request(IM, 5, &[9]);
                ime.events(&mut state);
            }
            _ => {}
        }
        state.refresh_protected_paste();
        assert_eq!(
            state.protected_paste.is_some(),
            boundary == "ordinary",
            "{boundary}"
        );
    }
}

#[test]
fn sensitive_paste_uses_only_the_current_noncomposing_input_method_grab() {
    use crate::ime_gate::KeyEvent;
    use smithay::{backend::input::KeyState, input::keyboard::ModifiersState};

    let mut event_loop = EventLoop::try_new().unwrap();
    let mut state =
        Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    state
        .input_method_pid
        .store(std::process::id() as i32, Ordering::Relaxed);
    let (mut editor, parent) =
        Peer::connect_with(&mut state, false, &[(8, "wl_data_device_manager")]);
    let (mut ime, _) = Peer::connect(&mut state, true);
    let keyboard = state.seat.get_keyboard().unwrap();
    keyboard.set_focus(
        &mut state,
        Some(KeyboardFocus::Wayland(parent)),
        SERIAL_COUNTER.next_serial(),
    );
    editor.request(TEXT, 1, &[]);
    editor.request(TEXT, 7, &[]);
    offer_text(&mut editor, &["text/plain", "application/x-luma-sensitive"]);
    editor.events(&mut state);
    ime.request(IM, 5, &[8]); // grab_keyboard
    ime.events(&mut state);
    assert!(state.ime_owns_focused_keyboard());
    let start = |state: &mut Luma| {
        state.begin_protected_paste(
            &keyboard,
            ModifiersState {
                ctrl: true,
                ..Default::default()
            },
            KeyEvent {
                code: 55u32.into(),
                state: KeyState::Pressed,
                time: 1,
                source: state.remote_input.input_source(),
                origin: None,
                gesture: None,
            },
        )
    };
    assert!(start(&mut state));
    state.refresh_protected_paste();
    assert!(state.protected_paste.is_some());
    state.remote_text_input.native_edit(Some(true));
    state.remote_text_input.native_done();
    state.refresh_protected_paste();
    assert!(state.protected_paste.is_none());
    assert!(!start(&mut state));
    state.remote_text_input.native_edit(Some(false));
    state.remote_text_input.native_done();
    assert!(start(&mut state));
    ime.request(8, 0, &[]); // release
    ime.events(&mut state);
    state.refresh_protected_paste();
    assert!(state.protected_paste.is_none());
}

#[test]
fn late_popup_tracks_only_committed_active_caret() {
    exercise(false);
}

// input-method-unstable-v2.xml specifies a protocol error for a surface
// that already has a role. Smithay 0.7 permits assigning the *same* role.
// Keep this implementation-specific observation out of the conformance test.
#[test]
#[ignore = "Smithay 0.7 compatibility observation only"]
fn same_surface_after_popup_destroy() {
    exercise(true);
}

fn exercise(reuse_surface: bool) {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut state =
        Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    state
        .input_method_pid
        .store(std::process::id() as i32, Ordering::Relaxed);
    let (mut editor, parent) = Peer::connect(&mut state, false);
    let (mut ime, original) = Peer::connect(&mut state, true);
    let keyboard = state.seat.get_keyboard().unwrap();
    keyboard.set_focus(
        &mut state,
        Some(KeyboardFocus::Wayland(parent.clone())),
        SERIAL_COUNTER.next_serial(),
    );
    assert_eq!(editor.events(&mut state), [(TEXT, 0, vec![SURFACE])]); // enter
    let inactive = [(IM, 1, vec![]), (IM, 5, vec![])]; // deactivate, done
    assert_eq!(ime.events(&mut state), inactive);

    // No role yet. The first role must immediately receive the committed caret.
    editor.request(TEXT, 1, &[]); // enable
    editor.request(TEXT, 6, &A);
    editor.request(TEXT, 7, &[]); // commit
    assert_eq!(ime.events(&mut state), [(IM, 0, vec![]), (IM, 5, vec![])]);
    ime.request(IM, 4, &[8, SURFACE]);
    assert_eq!(ime.events(&mut state), [(8, 0, A.to_vec())]);
    assert_eq!(tracked(&parent), Some((original.clone(), A)));

    // Cursor-only and empty commits advance only the editor serial.
    editor.request(TEXT, 6, &B);
    assert!(ime.events(&mut state).is_empty());
    assert_eq!(tracked(&parent), Some((original.clone(), A)));
    editor.request(TEXT, 7, &[]);
    assert_eq!(ime.events(&mut state), [(8, 0, B.to_vec())]);
    assert_eq!(tracked(&parent), Some((original.clone(), B)));
    editor.request(TEXT, 7, &[]);
    assert!(ime.events(&mut state).is_empty());
    ime.request(IM, 3, &[2]); // commit the two done events received so far
    assert_eq!(editor.events(&mut state), [(TEXT, 5, vec![3])]);

    ime.request(8, 0, &[]); // destroy the role before its surface
    assert_eq!(ime.events(&mut state), [(1, 1, vec![8])]); // delete_id
    assert_eq!(tracked(&parent), None);
    // A second text-input on this focused client cannot displace the active
    // one. Its rejected transaction must not seed the next popup's geometry.
    const OTHER: u32 = 8;
    editor.request(5, 1, &[OTHER, 4]);
    editor.request(OTHER, 1, &[]);
    editor.request(OTHER, 6, &A);
    editor.request(OTHER, 7, &[]);
    assert!(ime.events(&mut state).is_empty());
    assert_eq!(tracked(&parent), None);

    let (role, surface) = if reuse_surface {
        (9, SURFACE)
    } else {
        ime.request(3, 0, &[9]);
        (10, 9)
    };
    ime.request(IM, 4, &[role, surface]);
    assert_eq!(ime.events(&mut state), [(role, 0, B.to_vec())]);
    let (actual, rect) = tracked(&parent).unwrap();
    assert_eq!(actual == original, reuse_surface);
    assert_eq!(rect, B);

    // Existing role: exactly one new-field default between activate and done.
    editor.request(TEXT, 1, &[]);
    editor.request(TEXT, 7, &[]);
    assert_eq!(
        ime.events(&mut state),
        [(IM, 0, vec![]), (role, 0, vec![0; 4]), (IM, 5, vec![])]
    );
    assert_eq!(tracked(&parent), Some((actual, [0; 4])));
    editor.request(TEXT, 2, &[]); // disable
    editor.request(TEXT, 7, &[]);
    assert_eq!(ime.events(&mut state), inactive);
    assert_eq!(tracked(&parent), None);

    // Still focused, but not active. A new role cannot receive the previous
    // field's geometry or a new pending rectangle before commit.
    editor.request(TEXT, 6, &B);
    editor.request(TEXT, 7, &[]);
    assert!(ime.events(&mut state).is_empty());
    assert_eq!(tracked(&parent), None);
    ime.request(role, 0, &[]);
    assert_eq!(ime.events(&mut state), [(1, 1, vec![role])]);
    editor.request(TEXT, 1, &[]);
    editor.request(TEXT, 6, &A);
    assert!(ime.events(&mut state).is_empty());
    ime.request(3, 0, &[role + 1]);
    let last = role + 2;
    ime.request(IM, 4, &[last, role + 1]);
    assert!(ime.events(&mut state).is_empty());
    assert_eq!(tracked(&parent), None);
    editor.request(TEXT, 7, &[]);
    assert_eq!(
        ime.events(&mut state),
        [(IM, 0, vec![]), (last, 0, A.to_vec()), (IM, 5, vec![])]
    );
    assert_eq!(tracked(&parent).unwrap().1, A);
}

#[test]
fn second_input_method_is_inert_and_leaves_the_active_field_untouched() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut state =
        Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    state
        .input_method_pid
        .store(std::process::id() as i32, Ordering::Relaxed);
    let (mut editor, parent) = Peer::connect(&mut state, false);
    let (mut ime, original) = Peer::connect(&mut state, true);
    let keyboard = state.seat.get_keyboard().unwrap();
    keyboard.set_focus(
        &mut state,
        Some(KeyboardFocus::Wayland(parent.clone())),
        SERIAL_COUNTER.next_serial(),
    );
    assert_eq!(editor.events(&mut state), [(TEXT, 0, vec![SURFACE])]);
    assert_eq!(ime.events(&mut state), [(IM, 1, vec![]), (IM, 5, vec![])]);
    editor.request(TEXT, 1, &[]); // enable
    editor.request(TEXT, 6, &A);
    editor.request(TEXT, 7, &[]);
    assert_eq!(ime.events(&mut state), [(IM, 0, vec![]), (IM, 5, vec![])]);
    ime.request(IM, 4, &[8, SURFACE]);
    assert_eq!(ime.events(&mut state), [(8, 0, A.to_vec())]);
    let epoch = state.ime_gate.ime_epoch;
    let grab = state.ime_gate.grab_generation;

    const SECOND: u32 = 9;
    ime.request(5, 0, &[4, SECOND]);
    // Requests queued before the client learns it was refused can include
    // new object IDs. They must not bind a popup, grab or text transaction.
    ime.request(3, 0, &[10]);
    ime.request(SECOND, 4, &[11, 10]);
    ime.request(SECOND, 5, &[12]);
    ime.request(SECOND, 3, &[2]);
    assert_eq!(ime.events(&mut state), [(SECOND, 6, vec![])]); // unavailable
    assert!(editor.events(&mut state).is_empty()); // no extra enter or done
    assert_eq!(state.ime_gate.ime_epoch, epoch);
    assert_eq!(state.ime_gate.grab_generation, grab);
    assert_eq!(tracked(&parent), Some((original.clone(), A)));
    for id in [12, 11, SECOND] {
        ime.request(id, if id == SECOND { 6 } else { 0 }, &[]);
        assert_eq!(ime.events(&mut state), [(1, 1, vec![id])]);
    }
    assert!(state.input_method_connected);
    assert_eq!(state.ime_gate.ime_epoch, epoch);
    assert!(editor.events(&mut state).is_empty()); // no leave
    editor.request(TEXT, 6, &B);
    editor.request(TEXT, 7, &[]);
    assert_eq!(ime.events(&mut state), [(8, 0, B.to_vec())]);
    assert_eq!(tracked(&parent), Some((original, B)));
    ime.request(IM, 3, &[2]);
    assert_eq!(editor.events(&mut state), [(TEXT, 5, vec![2])]);

    // Leave a refused object alive while the actual input method restarts.
    ime.request(5, 0, &[4, 13]);
    assert_eq!(ime.events(&mut state), [(13, 6, vec![])]);
    // After the real method has retired, the same seat is available again.
    ime.request(8, 0, &[]);
    ime.request(IM, 6, &[]);
    assert_eq!(ime.events(&mut state), [(1, 1, vec![8]), (1, 1, vec![IM])]);
    assert!(!state.input_method_connected);
    editor.events(&mut state);
    ime.request(5, 0, &[4, SECOND]);
    assert!(ime.events(&mut state).is_empty());
    assert!(state.input_method_connected);
    assert_eq!(editor.events(&mut state), [(TEXT, 0, vec![SURFACE])]);
    let replacement_epoch = state.ime_gate.ime_epoch;
    ime.request(13, 6, &[]);
    assert_eq!(ime.events(&mut state), [(1, 1, vec![13])]);
    assert!(state.input_method_connected);
    assert_eq!(state.ime_gate.ime_epoch, replacement_epoch);
    assert!(editor.events(&mut state).is_empty());
    editor.request(TEXT, 1, &[]);
    editor.request(TEXT, 7, &[]);
    assert_eq!(
        ime.events(&mut state),
        [(SECOND, 0, vec![]), (SECOND, 5, vec![])]
    );
}

#[test]
fn destroying_input_method_retires_its_popup_and_keyboard() {
    destroy_with_children(false);
}

#[test]
fn destroying_input_method_cannot_retire_the_replacement_grab() {
    destroy_with_children(true);
}

fn deleted_ids(events: Vec<Event>) -> Vec<u32> {
    let mut deleted: Vec<_> = events
        .into_iter()
        .filter(|(id, op, _)| (*id, *op) == (1, 1))
        .map(|(_, _, args)| args[0])
        .collect();
    deleted.sort_unstable();
    deleted
}

fn destroy_with_children(rebind: bool) {
    use smithay::{
        backend::input::KeyState, input::keyboard::FilterResult,
        reexports::wayland_server::Resource, wayland::input_method::InputMethodSeat,
    };
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut state =
        Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    state
        .input_method_pid
        .store(std::process::id() as i32, Ordering::Relaxed);
    let (mut editor, parent) = Peer::connect(&mut state, false);
    let (mut ime, original) = Peer::connect(&mut state, true);
    let keyboard = state.seat.get_keyboard().unwrap();
    keyboard.set_focus(
        &mut state,
        Some(KeyboardFocus::Wayland(parent.clone())),
        SERIAL_COUNTER.next_serial(),
    );
    editor.events(&mut state);
    ime.events(&mut state);
    editor.request(TEXT, 1, &[]);
    editor.request(TEXT, 6, &A);
    editor.request(TEXT, 7, &[]);
    assert_eq!(ime.events(&mut state), [(IM, 0, vec![]), (IM, 5, vec![])]);
    ime.request(IM, 4, &[8, SURFACE]); // popup
    ime.request(IM, 5, &[9]); // grab
    let events = ime.events(&mut state);
    assert!(events.iter().any(|(id, op, _)| (*id, *op) == (9, 0)));
    assert_eq!(tracked(&parent), Some((original.clone(), A)));
    assert!(state.seat.input_method().keyboard_grabbed());
    state.refresh_keyboard_grab();
    assert!(state.ime_keyboard_grab.is_some());

    // Another, refused, method can have inert objects on the same client.
    ime.request(5, 0, &[4, 10]);
    ime.request(3, 0, &[11]);
    ime.request(10, 4, &[12, 11]);
    ime.request(10, 5, &[13]);
    assert_eq!(ime.events(&mut state), [(10, 6, vec![])]);

    if !rebind {
        // The manager itself owns no active keyboard or popup.
        ime.request(5, 1, &[]);
        assert_eq!(ime.events(&mut state), [(1, 1, vec![5])]);
        assert!(state.input_method_connected);
        assert!(state.seat.input_method().keyboard_grabbed());
        assert_eq!(tracked(&parent), Some((original.clone(), A)));
    }

    // Keep both child objects live. Destroy the parent and, optionally,
    // bind its replacement before any deferred cleanup can run.
    ime.request(IM, 6, &[]);
    if rebind {
        ime.request(5, 0, &[4, 14]);
        ime.request(3, 0, &[15]);
        ime.request(14, 4, &[16, 15]);
        ime.request(14, 5, &[17]);
    }
    assert_eq!(deleted_ids(ime.events(&mut state)), [IM, 8, 9]);
    assert!(state.ime_gate.retired_children.is_empty());
    assert!(original.is_alive());
    assert_eq!(tracked(&parent), None);
    // Retiring the refused parent must only clean up its own children.
    ime.request(10, 6, &[]);
    assert_eq!(deleted_ids(ime.events(&mut state)), [10, 12, 13]);
    state.refresh_keyboard_grab();
    assert_eq!(state.input_method_connected, rebind);
    assert_eq!(state.seat.input_method().keyboard_grabbed(), rebind);
    assert_eq!(keyboard.is_grabbed(), rebind);
    assert_eq!(state.ime_keyboard_grab.is_some(), rebind);
    if !rebind {
        return;
    }
    editor.events(&mut state);
    editor.request(TEXT, 1, &[]);
    editor.request(TEXT, 6, &B);
    editor.request(TEXT, 7, &[]);
    assert_eq!(
        ime.events(&mut state),
        [(14, 0, vec![]), (16, 0, B.to_vec()), (14, 5, vec![])]
    );
    assert_eq!(tracked(&parent).unwrap().1, B);
    for key in [KeyState::Pressed, KeyState::Released] {
        keyboard.input::<(), _>(
            &mut state,
            38u32.into(),
            key,
            SERIAL_COUNTER.next_serial(),
            7,
            |_, _, _| FilterResult::Forward,
        );
    }
    let keys: Vec<_> = ime
        .events(&mut state)
        .into_iter()
        .filter(|(_, op, _)| *op == 1)
        .map(|(id, _, args)| (id, args[2], args[3]))
        .collect();
    assert_eq!(keys, [(17, 30, 1), (17, 30, 0)]);
}
