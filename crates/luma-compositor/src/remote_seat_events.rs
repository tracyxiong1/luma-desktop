//! Deliver events accepted on the authenticated remote owner connection.
use serde::Deserialize;
use serde_json::Value;
use smithay::{
    backend::input::{
        AbsolutePositionEvent, Axis, AxisRelativeDirection, AxisSource, ButtonState, Device,
        DeviceCapability, Event, InputBackend, InputEvent, KeyState, KeyboardKeyEvent,
        PointerAxisEvent, PointerButtonEvent, PointerMotionAbsoluteEvent, UnusedEvent,
    },
    input::keyboard::Keycode,
};
use std::path::PathBuf;

use crate::{remote_input::TERMINAL_KEY, Luma};

const MAX_EVENTS: usize = 64;

#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum RemoteEvent {
    Key { keycode: u8, pressed: bool },
    Pointer { x: u16, y: u16, mask: u8 },
}

#[derive(PartialEq, Eq, Hash)]
struct RemoteDevice;

impl Device for RemoteDevice {
    fn id(&self) -> String {
        "remote".into()
    }

    fn name(&self) -> String {
        "Luma remote keyboard and pointer".into()
    }

    fn has_capability(&self, capability: DeviceCapability) -> bool {
        matches!(
            capability,
            DeviceCapability::Keyboard | DeviceCapability::Pointer
        )
    }

    fn usb_id(&self) -> Option<(u32, u32)> {
        None
    }

    fn syspath(&self) -> Option<PathBuf> {
        None
    }
}

struct Timed<T> {
    at: u64,
    data: T,
}

struct RemoteBackend;

impl InputBackend for RemoteBackend {
    type Device = RemoteDevice;
    type KeyboardKeyEvent = Timed<(Keycode, KeyState, u32)>;
    type PointerAxisEvent = Timed<(f64, f64)>;
    type PointerButtonEvent = Timed<(u32, ButtonState)>;
    type PointerMotionEvent = UnusedEvent;
    type PointerMotionAbsoluteEvent = Timed<(u16, u16)>;
    type GestureSwipeBeginEvent = UnusedEvent;
    type GestureSwipeUpdateEvent = UnusedEvent;
    type GestureSwipeEndEvent = UnusedEvent;
    type GesturePinchBeginEvent = UnusedEvent;
    type GesturePinchUpdateEvent = UnusedEvent;
    type GesturePinchEndEvent = UnusedEvent;
    type GestureHoldBeginEvent = UnusedEvent;
    type GestureHoldEndEvent = UnusedEvent;
    type TouchDownEvent = UnusedEvent;
    type TouchUpEvent = UnusedEvent;
    type TouchMotionEvent = UnusedEvent;
    type TouchCancelEvent = UnusedEvent;
    type TouchFrameEvent = UnusedEvent;
    type TabletToolAxisEvent = UnusedEvent;
    type TabletToolProximityEvent = UnusedEvent;
    type TabletToolTipEvent = UnusedEvent;
    type TabletToolButtonEvent = UnusedEvent;
    type SwitchToggleEvent = UnusedEvent;
    type SpecialEvent = UnusedEvent;
}

impl<T> Event<RemoteBackend> for Timed<T> {
    fn time(&self) -> u64 {
        self.at
    }

    fn device(&self) -> RemoteDevice {
        RemoteDevice
    }
}

impl KeyboardKeyEvent<RemoteBackend> for Timed<(Keycode, KeyState, u32)> {
    fn key_code(&self) -> Keycode {
        self.data.0
    }

    fn state(&self) -> KeyState {
        self.data.1
    }

    fn count(&self) -> u32 {
        self.data.2
    }
}

impl AbsolutePositionEvent<RemoteBackend> for Timed<(u16, u16)> {
    fn x(&self) -> f64 {
        f64::from(self.data.0)
    }

    fn y(&self) -> f64 {
        f64::from(self.data.1)
    }

    fn x_transformed(&self, _width: i32) -> f64 {
        self.x()
    }

    fn y_transformed(&self, _height: i32) -> f64 {
        self.y()
    }
}

impl PointerMotionAbsoluteEvent<RemoteBackend> for Timed<(u16, u16)> {}

impl PointerButtonEvent<RemoteBackend> for Timed<(u32, ButtonState)> {
    fn button_code(&self) -> u32 {
        self.data.0
    }

    fn state(&self) -> ButtonState {
        self.data.1
    }
}

impl PointerAxisEvent<RemoteBackend> for Timed<(f64, f64)> {
    fn amount(&self, _axis: Axis) -> Option<f64> {
        None
    }

    fn amount_v120(&self, axis: Axis) -> Option<f64> {
        let ticks = match axis {
            Axis::Horizontal => self.data.0,
            Axis::Vertical => self.data.1,
        };
        (ticks != 0.0).then_some(ticks)
    }

    fn source(&self) -> AxisSource {
        AxisSource::Wheel
    }

    fn relative_direction(&self, _axis: Axis) -> AxisRelativeDirection {
        AxisRelativeDirection::Identical
    }
}

impl Luma {
    pub(crate) fn deliver_remote_seat_events(&mut self, value: &Value) -> Result<(), &'static str> {
        if !self.remote_input.uses_control_events() {
            return Err("remote_seat_input_disabled");
        }
        let values = value
            .as_array()
            .filter(|values| (1..=MAX_EVENTS).contains(&values.len()))
            .ok_or("invalid_remote_seat_batch")?;
        // Validate the entire batch before forwarding its first event.
        let events: Vec<RemoteEvent> = values
            .iter()
            .map(|value| serde_json::from_value(value.clone()))
            .collect::<Result<_, _>>()
            .map_err(|_| "invalid_remote_seat_event")?;
        if events.iter().any(|event| {
            matches!(event, RemoteEvent::Key { keycode, .. } if *keycode < 8 || u32::from(*keycode) == TERMINAL_KEY)
        }) {
            return Err("invalid_remote_seat_keycode");
        }
        for event in events {
            let at = self.start_time.elapsed().as_micros() as u64;
            match event {
                RemoteEvent::Key { keycode, pressed } => {
                    let code = Keycode::new(u32::from(keycode));
                    let keys = self.seat.get_keyboard().unwrap().pressed_keys();
                    let count =
                        keys.len() - usize::from(keys.contains(&code)) + usize::from(pressed);
                    let state = if pressed {
                        KeyState::Pressed
                    } else {
                        KeyState::Released
                    };
                    self.process_input_event::<RemoteBackend>(
                        InputEvent::Keyboard {
                            event: Timed {
                                at,
                                data: (code, state, count as u32),
                            },
                        },
                        1.0,
                    );
                }
                RemoteEvent::Pointer { x, y, mask } => self.deliver_remote_pointer(x, y, mask, at),
            }
        }
        Ok(())
    }

    fn deliver_remote_pointer(&mut self, x: u16, y: u16, mask: u8, at: u64) {
        let previous = self.remote_input.set_control_pointer_mask(mask);
        self.process_input_event::<RemoteBackend>(
            InputEvent::PointerMotionAbsolute {
                event: Timed { at, data: (x, y) },
            },
            1.0,
        );
        let inside = self
            .host_to_logical((f64::from(x), f64::from(y)).into())
            .is_some();
        for (bit, code) in [(1, 0x110), (2, 0x112), (4, 0x111), (128, 0x116)] {
            if (previous ^ mask) & bit == 0 {
                continue;
            }
            let state = if mask & bit == 0 {
                ButtonState::Released
            } else if inside {
                ButtonState::Pressed
            } else {
                continue;
            };
            self.process_input_event::<RemoteBackend>(
                InputEvent::PointerButton {
                    event: Timed {
                        at,
                        data: (code, state),
                    },
                },
                1.0,
            );
        }
        let pressed = mask & !previous;
        let step = |bit| if pressed & bit != 0 { 120.0 } else { 0.0 };
        let wheel = (step(64) - step(32), step(16) - step(8));
        if inside && wheel != (0.0, 0.0) {
            self.process_input_event::<RemoteBackend>(
                InputEvent::PointerAxis {
                    event: Timed { at, data: wheel },
                },
                1.0,
            );
        }
    }
}
