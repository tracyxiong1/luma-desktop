//! Optional, on-demand inspection. No desktop operation depends on these fields.
use serde_json::{json, Value};

use crate::{grabs::move_grab::MoveSurfaceGrab, Luma};

pub(super) fn append(state: &mut Luma, reply: &mut Value) {
    reply["popup_grid"] = json!(state.popup_grid);
    reply["shell_popup_geometry"] = json!(state.shell_popup_geometry());
    reply["shell_popup_grab"] = json!(state.has_shell_popup_grab());
    if !reply["shell_popup_geometry"].is_null() {
        if let Some(opening) = state.launcher_input_context() {
            reply["launcher_popup"] = json!(opening.to_string());
        }
        if let Some(opening) = state.remote_launcher_search() {
            reply["launcher_search"] = json!(opening.to_string());
        }
    }
    let origin = state.capture_shell_input_origin();
    reply["shell_input"] = state.shell_input.snapshot(origin, &state.seat);
    reply["shell_registration"] = state
        .shell_identity
        .current()
        .map(|registration| {
            json!({
                "peer_id": registration.peer_id,
                "pid": registration.pid,
                "generation": registration.generation,
            })
        })
        .unwrap_or(Value::Null);
    let pointer = state.seat.get_pointer();
    let location = pointer.as_ref().map(|pointer| pointer.current_location());
    // Direct RFB events move the compositor seat, not the host X11 pointer.
    // Only expose its current canvas position during an active, unlocked lease.
    if state.remote_input.uses_control_events()
        && matches!(
            state.remote_input.input_source(),
            Some(crate::remote_input::InputSource::Remote { .. })
        )
        && state.cursor.inside
        && !state.session_locked()
    {
        if let Some(p) = state.pointer_host_position() {
            reply["remote_pointer_position"] = json!([p.x, p.y]);
        }
    }
    reply["pointer_window"] = json!(location.and_then(|point| {
        state
            .window_under(point)
            .and_then(|(window, _)| state.window_ids.get(window).copied())
    }));
    reply["pointer_move_window"] = json!(pointer.as_ref().and_then(|pointer| {
        pointer
            .with_grab(|_, grab| {
                let window = grab
                    .downcast_ref::<MoveSurfaceGrab>()?
                    .window
                    .as_ref()
                    .filter(|window| state.mapped_windows.contains(*window))?;
                state.window_ids.get(window).copied()
            })
            .flatten()
    }));
    reply["pointer_resize_window"] = json!(state
        .held_resize_window()
        .and_then(|window| state.window_ids.get(&window).copied()));
    reply["pointer_grabbed"] = json!(pointer.as_ref().is_some_and(|p| p.is_grabbed()));
    if let Some((sequence, validated, elapsed)) = state.file_drag_outcome {
        reply["file_drag_outcome"] = json!({
            "sequence": sequence,
            "validated": validated,
            "since_entry_us": elapsed,
        });
    }
    reply["file_drag_motion_pending"] = json!(state.file_drag_motion_timer.is_some());
    reply["pointer_buttons_pressed"] = json!(state.pressed_pointer_buttons.len());
    reply["pointer_internal_pressed_count"] =
        json!(pointer.map_or(0, |p| p.pressed_buttons().len()));
    reply["rendered_frames"] = json!(state.rendered_frames);
    reply["remote_key_redraw_requests"] = json!(state.remote_key_redraw.requests);
    reply["remote_pointer_redraw_enabled"] = json!(state.remote_pointer_redraw.enabled);
    reply["remote_pointer_redraw_requests"] = json!(state.remote_pointer_redraw.requests);
    reply["render_backend"] = state.render_backend.clone();
    if let Some(metrics) = state.scrolling.preview_metrics() {
        reply["scroll_preview"] = metrics;
    }
    reply["output_control"] = if state.output_control.is_remote() {
        "remote"
    } else {
        "local"
    }
    .into();
    reply["clipboard_generation"] = json!(state.clipboard_generation);
    reply["clipboard_snapshot_formats"] = json!(state.clipboard_snapshot_formats());
    reply["primary_generation"] = json!(state.primary_generation);
    reply["presented_windows"] = json!(state.presented_windows);
    reply["frame_trace"] = state.frame_trace.snapshot(state.start_time);
    reply["ime_gate"] = state.ime_gate.snapshot();
    reply["system_keys"] = state.system_keys.snapshot();
    reply["overview"] = state.overview_snapshot();
    reply["native_host_keys"] = state.native_host_keys.snapshot();
    reply["remote_input"] = state.remote_input.snapshot();
    let keyboard = state.seat.get_keyboard().unwrap();
    reply["keyboard_pressed_count"] = json!(keyboard.pressed_keys().len());
    reply["keyboard_forwarded_pressed_count"] = json!(keyboard.forwarded_pressed_keys().len());
    reply["keyboard_ctrl"] = json!(keyboard.modifier_state().ctrl);
    let mods = keyboard.modifier_state();
    reply["keyboard_modifiers"] = json!({
        "ctrl": mods.ctrl, "alt": mods.alt, "shift": mods.shift,
        "logo": mods.logo, "caps_lock": mods.caps_lock,
        "num_lock": mods.num_lock,
        "serialized": {
            "depressed": mods.serialized.depressed,
            "latched": mods.serialized.latched,
            "locked": mods.serialized.locked,
            "layout": mods.serialized.layout_effective,
        },
    });
}
