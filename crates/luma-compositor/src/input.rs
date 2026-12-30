// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
use smithay::{
    backend::input::{
        AbsolutePositionEvent, Axis, AxisSource, ButtonState, Event, InputBackend, InputEvent,
        KeyState, KeyboardKeyEvent, PointerAxisEvent, PointerButtonEvent, TouchEvent,
    },
    desktop::Window,
    input::pointer::{AxisFrame, ButtonEvent, ClickGrab, GrabStartData, MotionEvent},
    utils::{Logical, Point, Transform, SERIAL_COUNTER},
    wayland::{compositor::get_parent, selection::data_device::DnDGrab},
};

use crate::scrolling::Scrolling;
use crate::shell_gestures::GestureKind;
use crate::state::Luma;

#[derive(PartialEq)]
enum FileTarget {
    Wayland,
    SameClient,
    X11,
}

impl Luma {
    pub(crate) fn note_user_activity(&mut self) {
        self.last_user_activity = Some(std::time::Instant::now());
    }

    pub fn process_input_event<I: InputBackend>(
        &mut self,
        event: InputEvent<I>,
        scroll_host_scale: f64,
    ) {
        self.cancel_dock_hover();
        // This gate precedes shortcuts, grabs, pointer accounting and IME.
        // F23 is an ordered source boundary, never an application key.
        match &event {
            InputEvent::Keyboard { event, .. } => {
                let (marker, effect) = self.remote_input.marker(
                    event.key_code().raw(),
                    event.state() == smithay::backend::input::KeyState::Pressed,
                );
                self.apply_remote_input_effect(effect);
                if marker || !self.remote_input.allows_input() {
                    return;
                }
            }
            _ if !self.remote_input.allows_input() => return,
            _ => {}
        }
        // The input source can run before the Wayland socket in the same
        // poll cycle. Drain already queued offer replies before Smithay
        // decides whether to drop. Never wait for an unresponsive target.
        if matches!(&event, InputEvent::PointerButton { event, .. }
            if event.state() == ButtonState::Released && event.button_code() == 0x110)
            && !self.system_keys.remote_input_cleanup
            && !self.session_locked()
            // An X11 source still holds its implicit ClickGrab. Require
            // the live import and an actual native offer in that case.
            && (self.client_pointer_drag_active()
                || (self.xwayland_file_offer.is_some() && self.xwayland_file_drag_has_grab()))
        {
            self.dispatch_wayland_requests();
            if !self.remote_input.allows_input() {
                return;
            }
        }
        if let InputEvent::Keyboard { event, .. } = &event {
            if !self.remote_input.enabled()
                && self.native_host_keys.input_blocked(
                    event.key_code().raw().saturating_sub(8),
                    event.state() == smithay::backend::input::KeyState::Pressed,
                )
            {
                return;
            }
            self.system_keys
                .track_remote_input_cleanup(event.key_code(), event.state());
        }
        if self.session_locked() {
            let origin = self.capture_shell_input_origin();
            match event {
                InputEvent::Keyboard { event, .. } => {
                    // Browser focus changes can send the private cancellation marker.
                    if self.system_keys.is_cancel_marker(event.key_code()) {
                        return;
                    }
                    if event.state() == KeyState::Released {
                        // Retire pre-lock gesture slots without issuing any new presses.
                        self.shell_input.observe(
                            origin,
                            GestureKind::Key,
                            event.key_code().raw().saturating_sub(8),
                            false,
                        );
                    }
                    self.lock_key(event.key_code(), event.state(), event.time_msec());
                }
                InputEvent::PointerButton { event, .. }
                    if event.state() == ButtonState::Released =>
                {
                    self.shell_input.observe(
                        origin,
                        GestureKind::Button,
                        event.button_code(),
                        false,
                    );
                }
                InputEvent::PointerAxis { event, .. } if event.source() == AxisSource::Finger => {
                    // Track physical stops while locked so unlock fences only
                    // the finger scroll that is still in progress.
                    self.scrolling.accept_finger_frame(
                        (
                            event.amount(Axis::Horizontal).unwrap_or_default(),
                            event.amount(Axis::Vertical).unwrap_or_default(),
                        ),
                        (
                            event.axis_stopped(Axis::Horizontal),
                            event.axis_stopped(Axis::Vertical),
                        ),
                    );
                }
                _ => {}
            }
            return;
        }
        if !self.system_keys.remote_input_cleanup && self.remote_input.input_source().is_some() {
            let activity = match &event {
                InputEvent::Keyboard { event, .. } => {
                    event.state() == KeyState::Pressed
                        && !self.system_keys.is_cancel_marker(event.key_code())
                }
                InputEvent::PointerButton { event, .. } => event.state() == ButtonState::Pressed,
                InputEvent::PointerAxis { event, .. } => {
                    [Axis::Horizontal, Axis::Vertical].into_iter().any(|axis| {
                        event.amount(axis).unwrap_or_default() != 0.0
                            || event.amount_v120(axis).unwrap_or_default() != 0.0
                    })
                }
                InputEvent::PointerMotionAbsolute { .. }
                | InputEvent::TouchDown { .. }
                | InputEvent::TouchMotion { .. } => true,
                _ => false,
            };
            if activity {
                self.note_user_activity();
            }
        }
        // Freeze authority before any focus, prefix or IME side effect. The
        // corresponding queue entries retain this value until actual delivery.
        let origin = self.capture_shell_input_origin();
        self.needs_redraw |= !matches!(
            &event,
            InputEvent::PointerMotion { .. } | InputEvent::PointerMotionAbsolute { .. }
        );
        match event {
            InputEvent::Keyboard { event, .. } => {
                self.cancel_wallpaper_click();
                self.cancel_hot_corner_dwell();
                let code = event.key_code().raw().saturating_sub(8);
                let pressed = event.state() == KeyState::Pressed;
                if code == 1 && pressed {
                    self.flush_xwayland_crossing();
                    self.cancel_xwayland_file_drag();
                    let cancelled = self.cancel_client_drag(Event::time_msec(&event));
                    self.discard_inactive_fullscreen_dock_reveal();
                    if cancelled {
                        self.cancel_pending_protected_paste();
                        // DnD consumes Escape before system_key can break the chord.
                        if self.system_keys.drag_lock_pending() {
                            self.flush_system_prefix();
                        }
                        return;
                    }
                }
                if !pressed && self.system_keys.remote_input_cleanup {
                    self.shell_input.cancel_held(GestureKind::Key, code);
                }
                let gesture = self
                    .shell_input
                    .observe(origin, GestureKind::Key, code, pressed);
                if origin.is_some() && code == 1 && pressed {
                    // Cancel delayed launches even after their accepted popup
                    // has closed. This is the original host Escape, before IME.
                    self.note_window_menu_escape(self.shell_input.last_order());
                }
                self.receive_key(crate::ime_gate::KeyEvent {
                    code: event.key_code(),
                    state: event.state(),
                    time: Event::time_msec(&event),
                    source: self.remote_input.input_source(),
                    origin,
                    gesture,
                });
            }
            InputEvent::PointerMotion { .. } => {}
            InputEvent::PointerMotionAbsolute { event, .. } => {
                self.cancel_file_drag_motion();
                let button_held = !self.pressed_pointer_buttons.is_empty();
                if button_held && !self.system_keys.drag_lock_pending() {
                    self.flush_system_prefix();
                }
                self.needs_redraw |= button_held || self.overview.scene.is_some();
                let Some(size) = self.host_canvas_size() else {
                    return;
                };
                let position =
                    self.host_to_logical(event.position_transformed(size).to_physical(1.0));
                self.cancel_workspace_swipe_on_motion(position);
                self.cancel_work_rail_scroll_on_motion(position);
                self.x11_title_clicks.moved(position);
                self.overview_motion(position);
                self.update_dock_reveal(position);
                self.update_menu_bar_reveal(position);
                self.wallpaper_click_motion(position);
                let Some(pos) = position else {
                    self.ssd_motion(None);
                    self.clear_tile_preview();
                    self.reset_hot_corner_visit();
                    return;
                };
                self.cursor.inside = true;
                let pointer = self.seat.get_pointer().unwrap();
                // The host moves named cursors independently of the scene.
                // Grabs and client cursor surfaces can change compositor pixels.
                self.needs_redraw |= pointer.is_grabbed() || self.cursor.scene_surface().is_some();
                let cursor_before_motion = self.host_cursor_icon();

                let serial = SERIAL_COUNTER.next_serial();
                let under = self.surface_under(pos);
                self.ssd_motion(under.is_none().then_some(pos));
                self.move_xwayland_file_drag(pos, serial, event.time_msec());

                let motion = MotionEvent {
                    location: pos,
                    serial,
                    time: event.time_msec(),
                };
                if !self.defer_browser_pinch_motion(
                    &pointer,
                    under.as_ref().map(|(focus, _)| focus),
                    motion.location,
                    motion.time,
                ) {
                    if self.popup_grab.is_some() && !button_held {
                        if let Some((focus, origin)) = &under {
                            self.remember_dock_hover(&focus.surface, &motion, *origin);
                        }
                    }
                    // Smithay sends only enter on a focus change. Native drop
                    // targets such as GTK3 wait for motion before negotiating
                    // the offer, even when the user stops at the entry point.
                    let entering = under.as_ref().is_some_and(|(focus, _)| {
                        self.file_target(pos, focus, None) == Some(FileTarget::Wayland)
                            && self
                                .surface_under(pointer.current_location())
                                .is_none_or(|(old, _)| old != *focus)
                    });
                    if entering {
                        pointer.motion(self, under.clone(), &motion);
                        self.arm_file_drag_motion(&motion);
                    }
                    pointer.motion(self, under, &motion);
                    pointer.frame(self);
                    if entering {
                        self.flush_file_drag();
                    }
                }
                self.hot_corner_motion(position);
                self.needs_redraw |= self.host_cursor_icon() != cursor_before_motion;
            }
            InputEvent::PointerButton { event, .. } => {
                if event.state() == ButtonState::Pressed {
                    self.cancel_pending_protected_paste();
                }
                self.cancel_shell_tap();
                self.cancel_touch_workspace();
                self.route_pointer_button(
                    event.button_code(),
                    event.state(),
                    event.time_msec(),
                    origin,
                );
            }
            InputEvent::PointerAxis { event, .. } => {
                self.cancel_wallpaper_click();
                self.cancel_hot_corner_dwell();
                self.finish_deferred_pointer_motion();
                let source = event.source();
                let finger = source == AxisSource::Finger;

                let horizontal_axis = event.amount(Axis::Horizontal);
                let vertical_axis = event.amount(Axis::Vertical);
                let horizontal_amount_discrete = event.amount_v120(Axis::Horizontal);
                let vertical_amount_discrete = event.amount_v120(Axis::Vertical);
                let horizontal_amount = horizontal_axis
                    .unwrap_or_else(|| horizontal_amount_discrete.unwrap_or(0.0) * 15.0 / 120.);
                let vertical_amount = vertical_axis
                    .unwrap_or_else(|| vertical_amount_discrete.unwrap_or(0.0) * 15.0 / 120.);
                let horizontal_stop = event.axis_stopped(Axis::Horizontal);
                let vertical_stop = event.axis_stopped(Axis::Vertical);
                if finger
                    && !self.scrolling.accept_finger_frame(
                        (horizontal_amount, vertical_amount),
                        (horizontal_stop, vertical_stop),
                    )
                {
                    return;
                }
                if self.overview.scene.is_some() || (finger && self.switcher.active) {
                    if finger {
                        // Drain gestures that start under a preview through
                        // their physical axis stops, even after it closes.
                        self.interrupt_finger_scroll();
                    }
                    return;
                }
                self.flush_system_prefix();
                self.cancel_switcher_input();
                let horizontal_reversed = self.scrolling.reverse_axis(
                    Axis::Horizontal,
                    source,
                    horizontal_axis,
                    horizontal_stop,
                );
                let vertical_reversed = self.scrolling.reverse_axis(
                    Axis::Vertical,
                    source,
                    vertical_axis,
                    vertical_stop,
                );
                let horizontal_sign = if horizontal_reversed { -1.0 } else { 1.0 };
                let vertical_sign = if vertical_reversed { -1.0 } else { 1.0 };
                let pointer = self.seat.get_pointer().unwrap();
                let scroll_rows = vertical_sign
                    * vertical_amount_discrete
                        .map_or(vertical_amount / 40.0, |ticks| ticks / 120.0);
                let mut frame = AxisFrame::new(event.time_msec()).source(source);
                if horizontal_amount != 0.0 {
                    frame = frame
                        .value(Axis::Horizontal, horizontal_amount * horizontal_sign)
                        .relative_direction(
                            Axis::Horizontal,
                            Scrolling::relative_direction(
                                event.relative_direction(Axis::Horizontal),
                                horizontal_reversed,
                            ),
                        );
                    if let Some(discrete) = horizontal_amount_discrete {
                        frame = frame.v120(Axis::Horizontal, (discrete * horizontal_sign) as i32);
                    }
                }
                if vertical_amount != 0.0 {
                    frame = frame
                        .value(Axis::Vertical, vertical_amount * vertical_sign)
                        .relative_direction(
                            Axis::Vertical,
                            Scrolling::relative_direction(
                                event.relative_direction(Axis::Vertical),
                                vertical_reversed,
                            ),
                        );
                    if let Some(discrete) = vertical_amount_discrete {
                        frame = frame.v120(Axis::Vertical, (discrete * vertical_sign) as i32);
                    }
                }

                if horizontal_stop {
                    frame = frame.stop(Axis::Horizontal);
                }
                if vertical_stop {
                    frame = frame.stop(Axis::Vertical);
                }

                let position = pointer.current_location();
                let (scale, transform) = self.output_at(position).map_or(
                    (scroll_host_scale, Transform::Normal),
                    |output| {
                        (
                            output.current_scale().fractional_scale(),
                            output.current_transform(),
                        )
                    },
                );
                frame = self
                    .scrolling
                    .project_frame(frame, scroll_host_scale, scale, transform);
                if !pointer.is_grabbed()
                    && self.scroll_grouped_work(position, scroll_rows, vertical_stop, finger)
                {
                    return;
                }
                if finger && self.cancel_work_rail_finger_scroll() {
                    return;
                }
                self.flush_xwayland_crossing();
                pointer.axis(self, frame);
                pointer.frame(self);
            }
            InputEvent::TouchDown { event, .. } => {
                self.clipboard_reads.end_menu_replay();
                self.cancel_pending_protected_paste();
                self.x11_title_clicks = Default::default();
                if let Some(size) = self.host_canvas_size() {
                    let position =
                        self.host_to_logical(event.position_transformed(size).to_physical(1.0));
                    self.touch_down(event.slot(), position, event.time_msec());
                }
            }
            InputEvent::TouchMotion { event, .. } => {
                if let Some(size) = self.host_canvas_size() {
                    let position =
                        self.host_to_logical(event.position_transformed(size).to_physical(1.0));
                    self.touch_motion(event.slot(), position, event.time_msec());
                }
            }
            InputEvent::TouchUp { event, .. } => self.touch_up(event.slot(), event.time_msec()),
            InputEvent::TouchCancel { .. } => self.cancel_touch_sequence(),
            _ => {}
        }
    }

    /// A ClickGrab keeps the first button's surface for the whole chord.
    /// The left button can join an existing grab without starting it.
    pub(crate) fn left_button_click_grab(&self) -> Option<(&Window, u32)> {
        if !self.pressed_pointer_buttons.contains(&0x110) {
            return None;
        }
        let (mut root, first_button) = self.seat.get_pointer()?.with_grab(|_, grab| {
            grab.downcast_ref::<ClickGrab<Luma>>()?;
            let start = grab.start_data();
            let (focus, _) = start.focus.as_ref()?;
            Some((focus.surface.clone(), start.button))
        })??;
        while let Some(parent) = get_parent(&root) {
            root = parent;
        }
        self.space
            .elements()
            .find(|window| {
                window
                    .toplevel()
                    .is_some_and(|top| top.wl_surface() == &root)
            })
            .map(|window| (window, first_button))
    }

    pub(crate) fn route_pointer_button(
        &mut self,
        button: u32,
        button_state: ButtonState,
        time: u32,
        origin: Option<crate::shell_input::InputOrigin>,
    ) {
        let pressed = button_state == ButtonState::Pressed;
        if pressed {
            self.cancel_pending_outgoing();
            self.cancel_hot_corner_dwell();
            self.cancel_fullscreen_dock_dwell();
            self.clipboard_reads.end_menu_replay();
            self.cancel_host_pointer_gesture();
        }
        let pointer = self.seat.get_pointer().unwrap();

        let serial = SERIAL_COUNTER.next_serial();

        if button == 0x110
            && self.screen_keyboard_pointer(button_state, pointer.current_location(), time)
        {
            self.x11_title_clicks = Default::default();
            return;
        }
        let release_held_dock = !pressed
            && button == 0x110
            && (self.dock_auto_hide || self.fullscreen_dock_shown())
            && self.held_dock_press().is_some();
        let release_held_bar = !pressed
            && button == 0x110
            && self.menu_bar_reveal.is_some()
            && self.held_panel_press(Self::is_menu_bar).is_some();
        let draining =
            !self.pressed_pointer_buttons.is_empty() && Self::draining_xwayland_click(&pointer);
        if !pressed && (self.system_keys.remote_input_cleanup || draining) {
            self.shell_input.cancel_held(GestureKind::Button, button);
        }
        // Keep ordinary X11 drags ordered if a second edge arrives before
        // the XWM confirms whether this is a file drag.
        self.flush_xwayland_crossing();
        if self.system_keys.drag_lock_pending() {
            self.flush_system_prefix();
        }
        let wallpaper_menu =
            self.wallpaper_menu_target(button, pressed, pointer.current_location(), origin);
        let gesture = self
            .shell_input
            .observe(origin, GestureKind::Button, button, pressed);
        if !draining
            && !pressed
            && self.system_keys.remote_input_cleanup
            && self.cancel_xwayland_click(time, Some(button))
        {
            self.x11_title_clicks = Default::default();
            return;
        }
        let text_click = if !pressed
            && button == 0x110
            && self.input_method_connected
            && !self.system_keys.remote_input_cleanup
            && self.pressed_pointer_buttons.len() == 1
            && origin.is_some()
            && origin == self.capture_shell_input_origin()
            && gesture.is_some_and(|edge| edge.origin() == origin)
        {
            self.left_button_click_grab().and_then(|(window, first)| {
                (first == button
                    && self
                        .window_under(pointer.current_location())
                        .is_some_and(|(hit, _)| hit == window))
                .then(|| window.clone())
            })
        } else {
            None
        };
        // Check the borrowed root before registering the press: a button
        // already down precludes a fresh keyboard handoff.
        let desktop_command = pressed
            && button == 0x110
            && self.system_keys.desktop_command_held()
            && self.focused_desktop_items().is_some_and(|desktop| {
                self.window_under(pointer.current_location())
                    .is_some_and(|(target, _)| target == desktop)
            });
        if pressed {
            self.cancel_work_rail_keyboard();
            self.pressed_pointer_buttons.insert(button);
        } else {
            self.pressed_pointer_buttons.remove(&button);
        }

        if draining {
            // Finish this sequence before hit testing, activating a window,
            // or refreshing focus under the last physical release.
            pointer.button(
                self,
                &ButtonEvent {
                    button,
                    state: button_state,
                    serial,
                    time,
                },
            );
            pointer.frame(self);
            return;
        }

        // Keep both edges of a frame-owned click out of any UI that appeared
        // while it was held, including a newly mapped client or overview.
        if !pressed && button == 0x110 && self.x11_caption_press.is_some() {
            self.finish_frame_press(time, origin);
            return;
        }
        if self.wallpaper_click_button(button, button_state, pointer.current_location(), origin)
            || self.grouped_work_pointer(button, button_state, pointer.current_location())
        {
            self.x11_title_clicks = Default::default();
            self.refresh_modal_pointer();
            return;
        }
        if self.overview_pointer(button, button_state, pointer.current_location()) {
            self.x11_title_clicks = Default::default();
            self.refresh_modal_pointer();
            return;
        }

        let location = pointer.current_location();
        let hit = self.window_under(location);
        if pressed && tracing::enabled!(tracing::Level::TRACE) && self.has_shell_popup_grab() {
            let active_popup = self.active_shell_popup();
            tracing::trace!(
                ?location,
                ?active_popup,
                popup_geometry = ?self.shell_popup_geometry(),
                hit = ?hit.and_then(|(window, _)| self.window_ids.get(window)),
                surface = ?self.surface_under(location).map(|(focus, _)| focus),
                "shell popup pointer press"
            );
        }
        let shell_target =
            wallpaper_menu.is_some() || hit.is_some_and(|(window, _)| self.is_shell(window));
        if button_state == ButtonState::Pressed && !shell_target {
            if let Some((window, _)) = self
                .window_under(pointer.current_location())
                .map(|(w, p)| (w.clone(), p))
            {
                self.claim_window_workspace(&window);
            }
            self.note_host_pointer_focus_choice();
        }
        if button_state == ButtonState::Pressed
            && !shell_target
            && self.has_shell_popup_grab()
            && self
                .popup_grab
                .as_ref()
                .is_some_and(|grab| pointer.has_grab(grab.serial()))
        {
            // A click outside the Shell is a new focus choice. End the
            // borrowed grab before routing this press to that target.
            self.popup_grab
                .as_mut()
                .unwrap()
                .ungrab(smithay::desktop::PopupUngrabStrategy::All);
            self.release_popup_grab();
        }
        if button_state == ButtonState::Pressed && !shell_target {
            self.cancel_ime_gate_for_pointer();
            self.flush_system_prefix();
            self.cancel_switcher_input();
        } else if button_state == ButtonState::Pressed && !self.switcher.active {
            // Keep Command held for a following C only when the desktop
            // already owns both inputs. Never send its prefix to another app.
            if desktop_command {
                self.flush_system_prefix();
            }
            self.cancel_switcher_input();
        }

        if button_state == ButtonState::Pressed
            && pointer.pressed_buttons().is_empty()
            && self
                .popup_grab
                .as_ref()
                .is_some_and(|grab| pointer.has_grab(grab.serial()))
        {
            // A keyboard-opened popup can replace the surface below a
            // stationary pointer. Refresh through its existing grab
            // before delivering this first press. An ongoing button
            // sequence keeps its original implicit-grab target.
            let location = pointer.current_location();
            let under = self.surface_under(location);
            pointer.motion(
                self,
                under,
                &MotionEvent {
                    location,
                    serial,
                    time,
                },
            );
        }

        let location = pointer.current_location();
        let resize = if pressed && button == 0x110 && self.pressed_pointer_buttons.len() == 1 {
            self.frame_resize_border_at(location)
                .map(|(window, edges)| (window.clone(), edges))
        } else {
            None
        };
        // Capture the original target before activation can raise a modal.
        let frame = if pressed && button == 0x110 && !pointer.is_grabbed() && resize.is_none() {
            self.frame_action_at(location)
        } else {
            None
        };
        if let Some((window, edges)) = resize {
            self.claim_window_workspace(&window);
            self.activate(&window);
            self.begin_frame_resize(
                window,
                GrabStartData {
                    focus: None,
                    button,
                    location,
                },
                edges,
            );
        } else if pressed && !pointer.is_grabbed() {
            // Resolve before raising anything: a blocked parent click
            // must not become a click in the dialog newly placed above it.
            let under = wallpaper_menu.or_else(|| self.surface_under(location));
            if let Some((window, _loc)) = self
                .window_under(pointer.current_location())
                .map(|(w, l)| (w.clone(), l))
            {
                // Dock buttons send activation intent explicitly. Keeping
                // keyboard focus here also preserves composition during
                // switcher preview; native popups obtain their own grab.
                if !self.is_shell(&window) {
                    self.activate(&window);
                }
            } else if !shell_target {
                self.seat
                    .get_keyboard()
                    .unwrap()
                    .set_focus(self, None, serial);
                self.cancel_pending_activation();
            }
            pointer.motion(
                self,
                under,
                &MotionEvent {
                    location,
                    serial,
                    time,
                },
            );
        };

        if pressed && self.begin_frame_press(button, frame, time, origin) {
            return;
        }

        let dismiss_menu = if button_state == ButtonState::Released && button == 0x110 {
            self.release_xwayland_file_drag(pointer.current_location());
            let physical = self
                .surface_under(pointer.current_location())
                .map(|(focus, _)| focus.surface);
            gesture.is_some_and(|edge| self.observe_menu_primary_release(edge, physical))
        } else {
            false
        };
        let selection_modifiers = self.desktop_selection_modifiers();
        self.with_shell_input_delivery(
            crate::shell_input::InputDelivery {
                origin,
                gesture,
                shift_f10: false,
                files_open: false,
                selection_modifiers,
                event: crate::shell_input::InputEvent {
                    kind: crate::shell_input::InputKind::Button,
                    serial: serial.into(),
                    code: button,
                    state: u32::from(button_state == ButtonState::Pressed),
                    time,
                },
            },
            |state| {
                pointer.button(
                    state,
                    &ButtonEvent {
                        button,
                        state: button_state,
                        serial,
                        time,
                    },
                )
            },
        );
        pointer.frame(self);
        if let Some(window) = text_click {
            self.begin_ime_click(&window);
        }
        if release_held_dock {
            // Deliver the held Dock gesture before restoring pointer-only visibility.
            self.update_dock_reveal(self.cursor.inside.then(|| pointer.current_location()));
        }
        if release_held_bar {
            self.update_menu_bar_reveal(self.cursor.inside.then(|| pointer.current_location()));
        }
        if button == 0x110 && !pressed {
            self.finish_title_click(time, origin);
        }
        if dismiss_menu {
            if let Some(grab) = self.popup_grab.as_mut() {
                grab.ungrab(smithay::desktop::PopupUngrabStrategy::All);
            }
            self.cleanup_popup_grab();
        }
        self.refresh_modal_pointer();
    }
}

impl Luma {
    // Smithay has already validated and queued the drop. Give the source
    // a chance to service the URI pipe before the receiver sees drop/leave.
    // Never hold the grab, dispatch new accept requests or sleep here.
    pub(crate) fn schedule_file_drop_flush(
        &mut self,
        client: smithay::reexports::wayland_server::backend::ClientId,
        entered: std::time::Instant,
    ) {
        use smithay::reexports::calloop::timer::{TimeoutAction, Timer};
        let deadline = entered + std::time::Duration::from_millis(4);
        if deadline <= std::time::Instant::now() || self.file_drop_flush.is_some() {
            return;
        }
        // Wake the normal end-of-dispatch flush even on an idle desktop.
        if self
            .loop_handle
            .insert_source(Timer::from_deadline(deadline), |_, _, _| {
                TimeoutAction::Drop
            })
            .is_ok()
        {
            self.file_drop_flush = Some((client, deadline));
        }
    }

    pub(crate) fn flush_desktop_clients(&mut self) {
        if let Some((receiver, deadline)) = &self.file_drop_flush {
            if std::time::Instant::now() < *deadline && !self.session_locked() {
                let mut backend = self.display_handle.backend_handle();
                let mut others = Vec::new();
                backend.with_all_clients(|id| {
                    if id != *receiver {
                        others.push(id);
                    }
                });
                for id in others {
                    let _ = backend.flush(Some(id));
                }
                return;
            }
            self.file_drop_flush = None;
        }
        if let Err(error) = self.display_handle.flush_clients() {
            tracing::warn!(%error, "Wayland client flush failed");
        }
    }

    // A release can be queued in the same input batch as entry. Send the
    // offer and any requested source writes without waiting for redraw.
    pub(crate) fn flush_file_drag(&mut self) {
        if self.dock_file_drag_source.is_some() {
            if let Err(error) = self.display_handle.flush_clients() {
                tracing::warn!(%error, "Wayland file drag flush failed");
            }
        }
    }

    fn file_target(
        &self,
        pos: Point<f64, Logical>,
        focus: &crate::pointer_focus::PointerFocus,
        start: Option<GrabStartData<Self>>,
    ) -> Option<FileTarget> {
        use smithay::reexports::wayland_server::Resource;
        use smithay::wayland::seat::WaylandFocus;
        let source = self.dock_file_drag_source.as_ref()?;
        let same_client = source.id().same_client_as(&focus.surface.id());
        if (same_client && start.is_none())
            || !source.is_alive()
            || !self.client_pointer_drag_active()
        {
            return None;
        }
        let (window, _) = self.window_under(pos)?;
        if self.is_shell(window) {
            return None;
        }
        if same_client {
            // The last motion may already have reached another window or
            // a target in the source toplevel (for example a folder tab).
            // Do not redirect a subsurface grab into its parent.
            let start = start?;
            let origin = start.focus?.0.surface;
            if start.button != 0x110
                || !origin.is_alive()
                || !source.id().same_client_as(&origin.id())
                || window.toplevel()?.wl_surface() != &focus.surface
            {
                return None;
            }
            let from = self
                .window_for_keyboard_focus(&crate::focus::KeyboardFocus::Wayland(origin.clone()))?;
            if from == *window && (origin != focus.surface || start.location == pos) {
                return None;
            }
            return (from.toplevel().is_some() && !self.is_shell(&from))
                .then_some(FileTarget::SameClient);
        }
        if window.x11_surface().is_some() {
            return (window.wl_surface().as_deref() == Some(&focus.surface))
                .then_some(FileTarget::X11);
        }
        Some(FileTarget::Wayland)
    }

    // A slow source may start its drag after the last real motion has
    // already crossed into another window. Give that grab its first focus.
    pub(crate) fn enter_stationary_file_target(&mut self, origin: crate::shell_input::InputOrigin) {
        if self.session_locked()
            || !self.cursor.inside
            || !self.remote_input.allows_input()
            || self.system_keys.remote_input_cleanup
            || self.capture_shell_input_origin() != Some(origin)
            || !self.pressed_pointer_buttons.contains(&0x110)
        {
            return;
        }
        let Some(pointer) = self.seat.get_pointer() else {
            return;
        };
        let pos = pointer.current_location();
        let Some(target) = self.surface_under(pos) else {
            return;
        };
        let Some(kind) = self.file_target(pos, &target.0, pointer.grab_start_data()) else {
            return;
        };
        let motion = MotionEvent {
            location: pos,
            serial: SERIAL_COUNTER.next_serial(),
            time: self.start_time.elapsed().as_millis() as u32,
        };
        // XDND sends both Enter and Position on the first motion. Only a
        // native target needs a second motion after the Wayland enter.
        if kind != FileTarget::X11 {
            pointer.motion(self, Some(target.clone()), &motion);
            if kind == FileTarget::Wayland {
                self.arm_file_drag_motion(&motion);
            }
        }
        pointer.motion(self, Some(target), &motion);
        pointer.frame(self);
    }

    pub(crate) fn cancel_file_drag_motion(&mut self) {
        if let Some(timer) = self.file_drag_motion_timer.take() {
            self.loop_handle.remove(timer);
        }
    }

    // A browser can consume the entry motion while asynchronously reading
    // the URI offer. Repeat the position once if this drag is still there.
    fn arm_file_drag_motion(&mut self, motion: &MotionEvent) {
        use smithay::reexports::calloop::timer::{TimeoutAction, Timer};
        use std::time::{Duration, Instant};
        self.file_drag_entered = Some(Instant::now());
        let pos = motion.location;
        let Some(target) = self.surface_under(pos) else {
            return;
        };
        let Some(source) = self.dock_file_drag_source.clone() else {
            return;
        };
        let Some(origin) = self.capture_shell_input_origin() else {
            return;
        };
        let start = Instant::now();
        let time = motion.time;
        self.cancel_file_drag_motion();
        self.file_drag_motion_timer = self
            .loop_handle
            .insert_source(
                Timer::from_duration(Duration::from_millis(50)),
                move |_, _, state| {
                    state.file_drag_motion_timer = None;
                    let Some(pointer) = state.seat.get_pointer() else {
                        return TimeoutAction::Drop;
                    };
                    if !state.session_locked()
                        && state.cursor.inside
                        && state.remote_input.allows_input()
                        && state.capture_shell_input_origin() == Some(origin)
                        && state.client_pointer_drag_active()
                        && source.is_alive()
                        && state
                            .dock_file_drag_source
                            .as_ref()
                            .is_some_and(|s| s.id() == source.id())
                        && state.surface_under(pos).as_ref() == Some(&target)
                        && pointer.current_location() == pos
                    {
                        pointer.motion(
                            state,
                            Some(target.clone()),
                            &MotionEvent {
                                location: pos,
                                serial: SERIAL_COUNTER.next_serial(),
                                time: time.wrapping_add(start.elapsed().as_millis() as u32),
                            },
                        );
                        pointer.frame(state);
                        state.flush_file_drag();
                    }
                    TimeoutAction::Drop
                },
            )
            .ok();
    }

    pub(crate) fn client_pointer_drag_active(&self) -> bool {
        self.seat.get_pointer().is_some_and(|pointer| {
            pointer.with_grab(|_, grab| grab.downcast_ref::<DnDGrab<Self>>().is_some())
                == Some(true)
        })
    }

    pub(crate) fn cancel_client_drag(&mut self, time: u32) -> bool {
        if self.cancel_pending_outgoing() {
            return true;
        }
        if !self.client_pointer_drag_active() {
            return false;
        }
        let pointer = self.seat.get_pointer().unwrap();
        pointer.unset_grab(self, SERIAL_COUNTER.next_serial(), time);
        true
    }
}
