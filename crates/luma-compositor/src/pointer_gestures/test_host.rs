//! A private stdin source for the outer compositor in protocol tests.
use std::io::{self, BufRead};

use serde::Deserialize;
use smithay::{
    backend::input::TouchSlot,
    backend::winit::{
        WaylandGestureKind as Kind, WaylandGesturePhase as Phase, WaylandPointerGesture,
    },
    input::pointer::MotionEvent,
    reexports::calloop::{channel, LoopHandle},
    utils::SERIAL_COUNTER,
};

use crate::Luma;

#[derive(Deserialize)]
#[serde(tag = "operation", rename_all = "snake_case")]
enum Command {
    Move {
        x: f64,
        y: f64,
    },
    TouchDown {
        id: u32,
        x: f64,
        y: f64,
    },
    TouchMotion {
        id: u32,
        x: f64,
        y: f64,
    },
    TouchUp {
        id: u32,
    },
    TouchCancel,
    FocusClear,
    Begin {
        kind: String,
        fingers: u32,
    },
    Swipe {
        x: f64,
        y: f64,
    },
    Pinch {
        x: f64,
        y: f64,
        scale: f64,
        rotation: f64,
    },
    End {
        kind: String,
        cancelled: bool,
    },
}

fn kind(name: &str) -> Kind {
    match name {
        "swipe" => Kind::Swipe,
        "pinch" => Kind::Pinch,
        "hold" => Kind::Hold,
        _ => panic!("unknown fixture gesture {name}"),
    }
}

pub(crate) fn install(handle: &LoopHandle<Luma>) -> Result<(), Box<dyn std::error::Error>> {
    if std::env::var_os("LUMA_GESTURE_TEST_HOST").is_none() {
        return Ok(());
    }
    let (send, receive) = channel::channel();
    std::thread::spawn(move || {
        for line in io::stdin().lock().lines() {
            let line = line.expect("fixture stdin");
            let command: Command = serde_json::from_str(&line).expect("fixture command");
            if send.send(command).is_err() {
                break;
            }
        }
    });
    handle.insert_source(receive, |event, _, state| match event {
        channel::Event::Msg(command) => {
            run(command, state);
            println!("GESTURE_TEST_ACK");
        }
        channel::Event::Closed => state.loop_signal.stop(),
    })?;
    Ok(())
}

fn run(command: Command, state: &mut Luma) {
    let time = state.start_time.elapsed().as_millis() as u32;
    let (kind, phase) = match command {
        Command::TouchDown { id, x, y } => {
            state.touch_down(TouchSlot::from(Some(id)), Some((x, y).into()), time);
            return;
        }
        Command::TouchMotion { id, x, y } => {
            state.touch_motion(TouchSlot::from(Some(id)), Some((x, y).into()), time);
            return;
        }
        Command::TouchUp { id } => {
            state.touch_up(TouchSlot::from(Some(id)), time);
            return;
        }
        Command::TouchCancel => {
            state.cancel_touch_sequence();
            return;
        }
        Command::FocusClear => {
            state
                .seat
                .get_keyboard()
                .unwrap()
                .set_focus(state, None, SERIAL_COUNTER.next_serial());
            return;
        }
        Command::Move { x, y } => {
            let location = (x, y).into();
            let under = state.surface_under(location);
            let pointer = state.seat.get_pointer().unwrap();
            state.cursor.inside = true;
            pointer.motion(
                state,
                under,
                &MotionEvent {
                    location,
                    time,
                    serial: SERIAL_COUNTER.next_serial(),
                },
            );
            pointer.frame(state);
            return;
        }
        Command::Begin {
            kind: name,
            fingers,
        } => (kind(&name), Phase::Begin { fingers }),
        Command::Swipe { x, y } => (Kind::Swipe, Phase::Swipe { delta: (x, y) }),
        Command::Pinch {
            x,
            y,
            scale,
            rotation,
        } => (
            Kind::Pinch,
            Phase::Pinch {
                delta: (x, y),
                scale,
                rotation,
            },
        ),
        Command::End {
            kind: name,
            cancelled,
        } => (kind(&name), Phase::End { cancelled }),
    };
    state.host_pointer_gesture(WaylandPointerGesture {
        pointer: 1,
        time,
        kind,
        phase,
    });
}
