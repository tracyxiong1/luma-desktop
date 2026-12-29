//! A blocked virtual modifier must still be remembered by the whole seat.
//! Observe the next keymap switch at a real wl_keyboard, without inspecting
//! Smithay internals or sending another modifier request after the block.
use super::{
    Display, Event, EventLoop, KeyboardFocus, Luma, Ordering, Peer, IM, SERIAL_COUNTER, TEXT,
};
use rustix::net::{sendmsg, SendAncillaryBuffer, SendAncillaryMessage, SendFlags};
use smithay::{
    input::keyboard::{xkb, KeymapFile, XkbConfig},
    wayland::input_method::InputMethodSeat,
};
use std::{io::IoSlice, mem::MaybeUninit};

const SEAT: u32 = 4;
const KEYBOARD: u32 = 8; // editor
const MANAGER: u32 = 8; // input method
const FIRST_GRAB: u32 = 9;
const WRITER: u32 = 10;
const READER: u32 = 11;

fn install_keymap(ime: &Peer, device: u32, file: &KeymapFile) {
    file.with_fd(true, |fd, size| {
        // zwp_virtual_keyboard_v1.keymap(xkb_v1, fd, size)
        let message = [device, 16 << 16, 1, u32::try_from(size).unwrap()].map(u32::to_ne_bytes);
        let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(1))];
        let mut ancillary = SendAncillaryBuffer::new(&mut space);
        let fds = [fd];
        assert!(ancillary.push(SendAncillaryMessage::ScmRights(&fds)));
        let sent = sendmsg(
            &ime.0,
            &[IoSlice::new(message.as_flattened())],
            &mut ancillary,
            SendFlags::NOSIGNAL,
        )
        .unwrap();
        assert_eq!(sent, 16);
    })
    .unwrap();
}

fn grab(ime: &mut Peer, state: &mut Luma, id: u32) {
    ime.request(IM, 5, &[id]);
    assert!(ime
        .events(state)
        .iter()
        .any(|(object, op, _)| (*object, *op) == (id, 0)));
    assert!(state.ime_owns_focused_keyboard());
}

fn expect_map_and_mask(events: &[Event], depressed: u32) {
    let [(KEYBOARD, 0, map), (KEYBOARD, 4, mods)] = events else {
        panic!("expected keymap followed by modifiers, got {events:?}");
    };
    assert!(matches!(map.as_slice(), [1, size] if *size > 0));
    assert_eq!(&mods[1..], [depressed, 0, 0, 0]);
}

fn blocked_count(state: &Luma) -> u64 {
    state.ime_gate.snapshot()["counters"]["virtual_modifiers_blocked"]
        .as_u64()
        .unwrap()
}

fn physical() -> XkbConfig<'static> {
    XkbConfig {
        rules: "evdev",
        model: "pc105",
        layout: "us",
        variant: "",
        options: Some(String::new()),
    }
}
fn connect_editor(state: &mut Luma) -> (Peer, Peer, super::WlSurface) {
    state
        .input_method_pid
        .store(std::process::id() as i32, Ordering::Relaxed);
    let (mut editor, parent) = Peer::connect(state, false);
    let (mut ime, _) =
        Peer::connect_with(state, true, &[(MANAGER, "zwp_virtual_keyboard_manager_v1")]);
    let keyboard = state.seat.get_keyboard().unwrap();
    keyboard.set_xkb_config(state, physical()).unwrap();
    editor.request(SEAT, 1, &[KEYBOARD]);
    editor.events(state);
    keyboard.set_focus(
        state,
        Some(KeyboardFocus::Wayland(parent.clone())),
        SERIAL_COUNTER.next_serial(),
    );
    editor.events(state);
    ime.events(state);
    editor.request(TEXT, 1, &[]);
    editor.request(TEXT, 7, &[]);
    assert_eq!(ime.events(state), [(IM, 0, vec![]), (IM, 5, vec![])]);
    grab(&mut ime, state, FIRST_GRAB);
    editor.events(state);

    let map = xkb::Keymap::new_from_names(
        &xkb::Context::new(xkb::CONTEXT_NO_FLAGS),
        "evdev",
        "pc105",
        "de",
        "",
        Some(String::new()),
        xkb::KEYMAP_COMPILE_NO_FLAGS,
    )
    .unwrap();
    let file = KeymapFile::new(&map);
    for device in [WRITER, READER] {
        ime.request(MANAGER, 0, &[SEAT, device]);
        install_keymap(&ime, device, &file);
    }
    (editor, ime, parent)
}
fn exercise(previous: u32, blocked: u32) {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut state =
        Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let (mut editor, mut ime, parent) = connect_editor(&mut state);
    let keyboard = state.seat.get_keyboard().unwrap();
    ime.request(READER, 2, &[previous, 0, 0, 0]);
    expect_map_and_mask(&editor.events(&mut state), previous);
    ime.request(FIRST_GRAB, 0, &[]); // release the old grab
    ime.events(&mut state);
    assert!(!state.seat.input_method().keyboard_grabbed());
    assert_eq!(
        keyboard.current_focus(),
        Some(KeyboardFocus::Wayland(parent))
    );
    editor.events(&mut state);

    // The next authorized virtual key must switch away from this physical
    // layout. Equal keymaps would not republish the saved virtual mask.
    keyboard.set_xkb_config(&mut state, physical()).unwrap();
    expect_map_and_mask(&editor.events(&mut state), 0);
    let before = blocked_count(&state);
    ime.request(WRITER, 2, &[blocked, 0, 0, 0]);
    assert!(editor.events(&mut state).is_empty());
    assert_eq!(blocked_count(&state), before + 1);

    grab(&mut ime, &mut state, 12);
    assert!(editor.events(&mut state).is_empty());
    // The other device has received no modifier requests since the initial
    // mask. Its plain A key has to publish the writer's newer mask first.
    ime.request(READER, 1, &[100, 30, 1]);
    let events = editor.events(&mut state);
    let (key, prefix) = events.split_last().unwrap();
    expect_map_and_mask(prefix, blocked);
    assert_eq!((key.0, key.1), (KEYBOARD, 3));
    assert_eq!(&key.2[1..], [100, 30, 1]);
}

#[test]
fn blocked_shift_release_clears_the_shared_virtual_mask() {
    exercise(1, 0);
}

#[test]
fn blocked_shift_press_survives_until_the_next_virtual_key() {
    exercise(0, 1);
}

#[test]
fn blocked_control_replaces_shift_across_virtual_devices() {
    exercise(1, 4);
}
#[test]
fn only_physical_key_echoes_survive_a_same_surface_ime_restart() {
    use crate::ime_gate::KeyEvent;
    use smithay::backend::input::KeyState;

    for boundary in ["restart", "sensitive", "pointer", "focus"] {
        let mut event_loop = EventLoop::try_new().unwrap();
        let mut state =
            Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
        let (mut editor, mut ime, _) = connect_editor(&mut state);
        for (time, key_state) in [(100, KeyState::Pressed), (101, KeyState::Released)] {
            state.receive_ime_key(KeyEvent {
                code: 38u32.into(),
                state: key_state,
                time,
                source: state.remote_input.input_source(),
                origin: None,
                gesture: None,
            });
        }
        let presses = ime.events(&mut state);
        assert_eq!(
            presses
                .iter()
                .filter(|(id, op, _)| (*id, *op) == (FIRST_GRAB, 1))
                .count(),
            2
        );
        editor.events(&mut state);
        if boundary == "pointer" {
            state.cancel_ime_gate_for_pointer();
        }
        if boundary == "focus" {
            state.ime_gate.focus_changed();
        }
        // The same surface re-enables text-input before Fcitx has replied.
        editor.request(TEXT, 2, &[]);
        editor.request(TEXT, 7, &[]);
        editor.request(TEXT, 1, &[]);
        if boundary == "sensitive" {
            editor.request(TEXT, 5, &[0, 8]); // password
        }
        editor.request(TEXT, 7, &[]);
        ime.events(&mut state);
        assert!(!state.ime_owns_focused_keyboard());

        ime.request(READER, 1, &[99, 30, 1]); // mismatched timestamp
        ime.request(READER, 1, &[100, 31, 1]); // another key
        ime.request(READER, 1, &[100, 30, 1]);
        ime.request(READER, 1, &[100, 30, 1]); // duplicate
        ime.request(READER, 1, &[101, 30, 0]);
        let keys: Vec<_> = editor
            .events(&mut state)
            .into_iter()
            .filter(|(id, op, _)| (*id, *op) == (KEYBOARD, 3))
            .map(|(_, _, args)| args[1..].to_vec())
            .collect();
        if boundary == "restart" {
            assert_eq!(keys, [[100, 30, 1], [101, 30, 0]]);
        } else {
            assert!(keys.is_empty(), "{boundary}: {keys:?}");
        }
    }
}
