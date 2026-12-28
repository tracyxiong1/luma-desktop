use crate::ssd_input::CaptionAction;
use smithay::{
    backend::input::TouchSlot,
    desktop::Window,
    utils::{Logical, Point},
};

use crate::{
    grabs::{move_grab::TitleMove, WindowAlignment},
    remote_input::InputSource,
    Luma,
};

use super::FrameMoveGeometry;

const DRAG_SLOP: f64 = 8.0;
const TAP_SLOP: f64 = 12.0;
const TAP_MILLIS: u32 = 700;

pub(crate) struct CaptionTouch {
    slot: TouchSlot,
    pub(super) window: Window,
    action: CaptionAction,
    start: Point<f64, Logical>,
    current: Point<f64, Logical>,
    time: u32,
    focus_epoch: u64,
    pub(super) armed: bool,
    drag: Option<FrameMoveGeometry>,
    alignment: WindowAlignment,
    moved: bool,
}

impl CaptionTouch {
    pub(crate) fn targets(&self, window: &Window) -> bool {
        &self.window == window
    }

    pub(super) fn moves(&self, window: &Window) -> bool {
        self.targets(window) && self.drag.is_some()
    }
}

impl Luma {
    fn x11_caption_touch_available(&self) -> bool {
        self.remote_input.input_source() == Some(InputSource::Native)
            && !self.session_locked()
            && self.overview.scene.is_none()
            && self.popup_grab.is_none()
            && !self.switcher.active
            && self.pressed_pointer_buttons.is_empty()
            && self
                .seat
                .get_pointer()
                .is_some_and(|pointer| !pointer.is_grabbed())
    }

    pub(crate) fn begin_x11_caption_touch(
        &mut self,
        slot: TouchSlot,
        location: Point<f64, Logical>,
        time: u32,
    ) -> bool {
        let Some((window, action)) = self.frame_action_at(location) else {
            return false;
        };
        if !self.x11_caption_touch_available() {
            return true;
        }
        self.focus_touched_window(&window);
        let drag = (action == CaptionAction::Move)
            .then(|| self.frame_move_geometry(&window, location))
            .flatten();
        self.touch_sequence.caption = Some(CaptionTouch {
            slot,
            window,
            action,
            start: location,
            current: location,
            time,
            focus_epoch: self.ime_gate.focus_epoch(),
            armed: true,
            drag,
            alignment: WindowAlignment::default(),
            moved: false,
        });
        true
    }

    pub(crate) fn x11_caption_touch_valid(&self) -> bool {
        self.touch_sequence.caption.as_ref().is_none_or(|touch| {
            self.x11_caption_touch_available()
                && self.ime_gate.focus_epoch() == touch.focus_epoch
                && self.window_is_presented(&touch.window)
                && self.modal_target(&touch.window) == touch.window
        })
    }

    pub(crate) fn update_x11_caption_touch(
        &mut self,
        slot: TouchSlot,
        location: Option<Point<f64, Logical>>,
    ) {
        let Some(touch) = self
            .touch_sequence
            .caption
            .as_mut()
            .filter(|touch| touch.slot == slot)
        else {
            return;
        };
        let Some(location) = location else {
            self.cancel_x11_caption_touch();
            return;
        };
        touch.current = location;
        let delta = location - touch.start;
        let distance = delta.x.hypot(delta.y);
        if let Some(geometry) = touch.drag.filter(|_| touch.moved || distance >= DRAG_SLOP) {
            let (window, start) = (touch.window.clone(), touch.start);
            if !touch.moved {
                touch.moved = true;
                self.window_placements.cancel_secondary_restore(&window);
            }
            let mut alignment = std::mem::take(&mut touch.alignment);
            self.move_window_from_title(
                &window,
                TitleMove {
                    rect: geometry.rect,
                    start,
                    anchor: geometry.anchor,
                    layout_drag: geometry.layout_drag,
                },
                location,
                &mut alignment,
                true,
            );
            if let Some(touch) = self
                .touch_sequence
                .caption
                .as_mut()
                .filter(|touch| touch.slot == slot)
            {
                touch.alignment = alignment;
            }
        } else if distance > TAP_SLOP {
            touch.armed = false;
        }
    }

    pub(crate) fn finish_x11_caption_touch(&mut self, slot: TouchSlot, time: u32) {
        let Some(touch) = self
            .touch_sequence
            .caption
            .take_if(|touch| touch.slot == slot)
        else {
            return;
        };
        if touch.drag.is_some() {
            self.finish_caption_drag(touch, true);
        } else if touch.armed
            && touch.action != CaptionAction::Move
            && time.wrapping_sub(touch.time) <= TAP_MILLIS
            && [touch.start, touch.current].into_iter().all(|point| {
                self.frame_action_at(point).is_some_and(|(window, action)| {
                    window == touch.window && action == touch.action
                })
            })
        {
            self.activate_frame_action(&touch.window, touch.action);
        }
    }

    pub(crate) fn cancel_x11_caption_touch(&mut self) {
        if let Some(touch) = self.touch_sequence.caption.take() {
            self.finish_caption_drag(touch, false);
        }
    }

    fn finish_caption_drag(&mut self, mut touch: CaptionTouch, released: bool) {
        let Some(geometry) = touch.drag.filter(|_| touch.moved) else {
            return;
        };
        let window = &touch.window;
        let mapped = self.window_is_presented(window);
        if released && mapped {
            if let Some((layout, output)) = self.drag_layout_at_release(window, touch.current) {
                self.clear_tile_preview();
                self.arrange_window(window, layout, geometry.rect, Some(output));
                return;
            }
        }
        let commit = released && mapped && self.tile_preview.is_none();
        self.clear_tile_preview();
        if commit && touch.alignment.active() {
            self.move_window_from_title(
                window,
                TitleMove {
                    rect: geometry.rect,
                    start: touch.start,
                    anchor: geometry.anchor,
                    layout_drag: geometry.layout_drag,
                },
                touch.current,
                &mut touch.alignment,
                false,
            );
        }
        if geometry.layout_drag.is_some() {
            self.finish_layout_drag(window, commit);
        } else if mapped {
            if commit {
                if geometry.work_area != self.window_work_area(window) {
                    self.window_store.set_floating_offset(window, None);
                    self.reflow_floating_window(window);
                }
                self.save_moved_window_placement(window);
            } else {
                self.move_x11_floating_window(window, geometry.rect);
                self.relocate_window(window, geometry.rect.loc);
            }
        }
    }
}
