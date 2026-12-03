//! A private stdin source for the outer compositor in protocol tests.
use std::io::{self, BufRead};

use serde::Deserialize;
use smithay::{
    backend::input::{Axis, AxisRelativeDirection, AxisSource, ButtonState, TouchSlot},
    backend::winit::{
        WaylandGestureKind as Kind, WaylandGesturePhase as Phase, WaylandPointerGesture,
    },
    input::pointer::{AxisFrame, ButtonEvent, MotionEvent},
    reexports::calloop::{channel, LoopHandle},
    utils::{Clock, Monotonic, SERIAL_COUNTER},
};

use crate::Luma;

#[derive(Deserialize)]
#[serde(tag = "operation", rename_all = "snake_case")]
enum Command {
    Move {
        x: f64,
        y: f64,
    },
    Button {
        pressed: bool,
    },
    Scroll {
        source: String,
        horizontal: ScrollAxis,
        vertical: ScrollAxis,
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

#[derive(Deserialize)]
struct ScrollAxis {
    #[serde(default)]
    value: f64,
    #[serde(default)]
    ticks: i32,
    #[serde(default)]
    inverted: bool,
    #[serde(default)]
    stop: bool,
}

impl ScrollAxis {
    fn apply(self, axis: Axis, mut frame: AxisFrame) -> AxisFrame {
        frame = frame.value(axis, self.value).relative_direction(
            axis,
            if self.inverted {
                AxisRelativeDirection::Inverted
            } else {
                AxisRelativeDirection::Identical
            },
        );
        if self.ticks != 0 {
            frame = frame.v120(axis, self.ticks);
        }
        if self.stop {
            frame = frame.stop(axis);
        }
        frame
    }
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
    // Match the Winit pointer motion clock on the outer and nested seats.
    let time = Clock::<Monotonic>::new().now().as_millis();
    let (kind, phase) = match command {
        Command::Button { pressed } => {
            // Emit through the host seat so the nested compositor decides arbitration.
            let pointer = state.seat.get_pointer().unwrap();
            pointer.button(
                state,
                &ButtonEvent {
                    button: 0x110,
                    state: if pressed {
                        ButtonState::Pressed
                    } else {
                        ButtonState::Released
                    },
                    serial: SERIAL_COUNTER.next_serial(),
                    time,
                },
            );
            pointer.frame(state);
            return;
        }
        Command::Scroll {
            source,
            horizontal,
            vertical,
        } => {
            let frame = AxisFrame::new(time).source(match source.as_str() {
                "wheel" => AxisSource::Wheel,
                "finger" => AxisSource::Finger,
                "continuous" => AxisSource::Continuous,
                "wheel_tilt" => AxisSource::WheelTilt,
                _ => panic!("unknown fixture scroll source {source}"),
            });
            let frame = horizontal.apply(Axis::Horizontal, frame);
            let frame = vertical.apply(Axis::Vertical, frame);
            let pointer = state.seat.get_pointer().unwrap();
            pointer.axis(state, frame);
            pointer.frame(state);
            return;
        }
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
    state.host_pointer_gesture(
        WaylandPointerGesture {
            pointer: 1,
            time,
            kind,
            phase,
        },
        1.0,
    );
}
