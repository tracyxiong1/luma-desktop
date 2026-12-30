//! Apply a remote lease transition before acknowledging it on the control socket.
use crate::{remote_input::InputEffect, Luma};
use smithay::{
    backend::input::{ButtonState, KeyState},
    desktop::PopupUngrabStrategy,
    input::{
        keyboard::FilterResult,
        pointer::{ButtonEvent, MotionEvent},
    },
    utils::SERIAL_COUNTER,
};

impl Luma {
    pub(crate) fn apply_remote_input_effect(&mut self, effect: InputEffect) {
        let locked = self.session_locked();
        self.session_lock
            .leave
            .transition(effect, locked, std::time::Instant::now());
        match effect {
            InputEffect::None => {}
            InputEffect::Resume => {
                // Resume follows the verified exporter terminal, unlike retire
                // entry or a synthetic seat release. Host held slots are neutral.
                self.shell_input.physical_cleanup_complete();
                if !self.session_locked() {
                    if let Some(window) = self.remote_return_target.take() {
                        self.restore_remote_focus(window);
                    }
                }
            }
            InputEffect::Quarantine => {
                debug_assert!(!self.remote_input.allows_input());
                self.quarantine_seat(!self.session_locked());
            }
        }
    }

    pub(crate) fn quarantine_seat(&mut self, remember_remote_focus: bool) {
        self.remote_input.forget_secondary_input();
        self.stop_scroll_preview();
        self.finish_remote_scroll();
        self.retire_wallpaper_click();
        self.reset_hot_corner_visit();
        self.clipboard_copy = None;
        self.clipboard_menu.reset_input();
        self.protected_paste = None;
        self.clipboard_reads = Default::default();
        self.screen_keyboard.quarantine();
        self.grouped_work.reset_press();
        self.cancel_work_rail_keyboard();
        self.cancel_host_pointer_gesture();
        self.interrupt_finger_scroll();
        self.cancel_touch_sequence();
        self.cancel_interactive_resize();
        self.cancel_interactive_move();
        self.clear_clipboard_history();
        self.revoke_remote_clipboard();
        self.remote_text_input.retire_source();
        let time = self.start_time.elapsed().as_millis() as u32;
        let crossing = self.retire_xwayland_crossing();
        let xwayland_drag = self.retire_xwayland_file_drag_input(time);
        if let Some(xwm) = self.xwm.as_mut() {
            xwm.cancel_xdnd(&self.loop_handle);
        }
        // Revoke before synthesized releases, popup cleanup or the retire ACK.
        self.launch_intents.revoke_foreground();
        self.shell_input.revoke();
        self.shell_input_delivery = None;
        if (crossing || xwayland_drag) && self.pressed_pointer_buttons.remove(&0x110) {
            if let Some(pointer) = self.seat.get_pointer() {
                // The X11 source receives the paired release while its implicit grab is live.
                pointer.button(
                    self,
                    &ButtonEvent {
                        button: 0x110,
                        state: ButtonState::Released,
                        serial: SERIAL_COUNTER.next_serial(),
                        time,
                    },
                );
                pointer.frame(self);
            }
        }
        // A crossing pairs the primary up first. Another held button can
        // still keep the original X11 ClickGrab alive.
        self.cancel_xwayland_click(time, None);
        // Keep the original Dock drop site in hit testing until the X11
        // source has received its paired release through the existing grab.
        self.update_dock_reveal(None);
        self.update_menu_bar_reveal(None);
        if remember_remote_focus {
            if let Some(target) = self.remote_focus_target() {
                self.remote_return_target = Some(target);
            }
        }
        self.cancel_dock_keyboard();
        self.cancel_switcher_input();
        self.reset_overview_input();
        self.cancel_pending_activation();
        self.shell_popup_focus = None;
        if let Some(mut popup) = self.popup_grab.take() {
            popup.ungrab(PopupUngrabStrategy::All);
        }
        // Never flush a pending key or a synthetic release through a retiring
        // IME. It could echo that event asynchronously into the next lease.
        self.ime_gate.quarantine();
        self.ime_keyboard_grab = None;
        // Send the empty preedit while the old text-input object is still active.
        self.clear_focused_preedit();
        if let Some(keyboard) = self.seat.get_keyboard() {
            keyboard.unset_grab(self);
            keyboard.set_focus(self, None, SERIAL_COUNTER.next_serial());
            let mut held = keyboard.pressed_keys();
            held.extend(keyboard.forwarded_pressed_keys());
            for key in held {
                keyboard.input::<(), _>(
                    self,
                    key,
                    KeyState::Released,
                    SERIAL_COUNTER.next_serial(),
                    time,
                    |_, _, _| FilterResult::Forward,
                );
            }
            // Lock/latch state can outlive its physical key. No focus remains
            // to receive a stale modifier update; the next enter starts neutral.
            keyboard.set_modifier_state(Default::default());
        }
        self.system_keys.reset();
        if let Some(pointer) = self.seat.get_pointer() {
            let mut held = std::mem::take(&mut self.pressed_pointer_buttons);
            held.extend(pointer.pressed_buttons());
            pointer.unset_grab(self, SERIAL_COUNTER.next_serial(), time);
            pointer.motion(
                self,
                None,
                &MotionEvent {
                    location: pointer.current_location(),
                    serial: SERIAL_COUNTER.next_serial(),
                    time,
                },
            );
            for button in held {
                pointer.button(
                    self,
                    &ButtonEvent {
                        button,
                        state: ButtonState::Released,
                        serial: SERIAL_COUNTER.next_serial(),
                        time,
                    },
                );
            }
            pointer.frame(self);
        }
        self.pressed_pointer_buttons.clear();
        self.ssd_input = Default::default();
        self.x11_caption_press = None;
        self.x11_title_clicks = Default::default();
        self.needs_redraw = true;
    }
}
