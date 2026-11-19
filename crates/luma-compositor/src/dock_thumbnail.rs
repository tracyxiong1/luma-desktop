//! Paint the selected Dock window inside its currently focused native popup.
use serde_json::{json, Value};
use smithay::{
    desktop::{utils::bbox_from_surface_tree, PopupManager, Window},
    utils::{Logical, Rectangle},
};

use crate::{launch_intents::decimal, shell_input::InputOrigin, Luma};

#[derive(Clone, PartialEq)]
pub(crate) struct DockThumbnail {
    origin: InputOrigin,
    context: u64,
    application: u64,
    window: u64,
    viewport: Rectangle<i32, Logical>,
}

impl Luma {
    pub(crate) fn dock_thumbnail_command(
        &mut self,
        peer: u64,
        pid: i32,
        request: &Value,
    ) -> Result<(), &'static str> {
        if !self
            .shell_identity
            .current()
            .is_some_and(|identity| identity.peer_id == peer && identity.pid == pid)
        {
            return Err("shell_not_registered");
        }
        let context = decimal(&request["popup_context"])?;
        if request["window"].is_null() {
            if self
                .dock_thumbnail
                .as_ref()
                .is_some_and(|value| value.context == context)
            {
                self.dock_thumbnail = None;
                self.needs_redraw = true;
            }
            return Ok(());
        }

        let origin = self
            .capture_shell_input_origin()
            .ok_or("remote_input_not_active")?;
        let parts = request["viewport"]
            .as_array()
            .filter(|parts| parts.len() == 4)
            .ok_or("invalid_thumbnail_viewport")?;
        let coord = |index: usize, min: i64, max: i64| {
            parts[index]
                .as_i64()
                .filter(|value| (min..=max).contains(value))
                .map(|value| value as i32)
                .ok_or("invalid_thumbnail_viewport")
        };
        let viewport = Rectangle::new(
            (coord(0, 0, 320)?, coord(1, 0, 640)?).into(),
            (coord(2, 1, 320)?, coord(3, 1, 160)?).into(),
        );
        let thumbnail = DockThumbnail {
            origin,
            context,
            application: decimal(&request["application"])?,
            window: decimal(&request["window"])?,
            viewport,
        };
        let (root, _) = self
            .focused_dock_preview_popup(context, origin)
            .ok_or("popup_context_unavailable")?;
        if !self.space.elements().any(|window| {
            self.is_dock(window)
                && window
                    .toplevel()
                    .is_some_and(|top| top.xdg_toplevel() == root.xdg_toplevel())
        }) {
            return Err("dock_popup_unavailable");
        }
        self.dock_thumbnail_target(&thumbnail)
            .ok_or("thumbnail_target_unavailable")?;
        if self.dock_thumbnail.as_ref() != Some(&thumbnail) {
            self.dock_thumbnail = Some(thumbnail);
            self.needs_redraw = true;
        }
        Ok(())
    }

    fn dock_thumbnail_target(&self, thumbnail: &DockThumbnail) -> Option<&Window> {
        if self.applications.application_for(thumbnail.window) != Some(thumbnail.application) {
            return None;
        }
        self.window_ids.iter().find_map(|(window, id)| {
            (*id == thumbnail.window
                && !self.is_shell(window)
                && self.mapped_windows.contains(window)
                && ((self.window_has_buffer(window) && !window.geometry().size.is_empty())
                    || self.retained_dock_thumbnail(window).is_some())
                && !window
                    .x11_surface()
                    .is_some_and(|x11| x11.is_override_redirect()))
            .then_some(window)
        })
    }

    pub(crate) fn dock_thumbnail_region(
        &self,
    ) -> Option<(&Window, &Window, Rectangle<i32, Logical>)> {
        let thumbnail = self.dock_thumbnail.as_ref()?;
        if self.capture_shell_input_origin() != Some(thumbnail.origin) {
            return None;
        }
        let (root, popup) = self.focused_dock_preview_popup(thumbnail.context, thumbnail.origin)?;
        let dock = self.space.elements().find(|window| {
            self.is_dock(window)
                && window
                    .toplevel()
                    .is_some_and(|top| top.xdg_toplevel() == root.xdg_toplevel())
        })?;
        let (role, offset) = PopupManager::popups_for_surface(root.wl_surface())
            .find(|(role, _)| role.wl_surface() == popup.wl_surface())?;
        let mut viewport = thumbnail
            .viewport
            .intersection(bbox_from_surface_tree(popup.wl_surface(), (0, 0)))?;
        viewport.loc += self.space.element_location(dock)? + offset - role.geometry().loc;
        let target = self.dock_thumbnail_target(thumbnail)?;
        Some((dock, target, viewport))
    }

    pub(crate) fn refresh_dock_thumbnail(&mut self) {
        if self.dock_thumbnail.as_ref().is_some_and(|thumbnail| {
            self.capture_shell_input_origin() != Some(thumbnail.origin)
                || self
                    .focused_dock_preview_popup(thumbnail.context, thumbnail.origin)
                    .is_none()
                || self.dock_thumbnail_target(thumbnail).is_none()
        }) {
            self.dock_thumbnail = None;
            self.needs_redraw = true;
        }
    }

    pub(crate) fn dock_thumbnail_model(&self) -> Value {
        let Some((_, target, viewport)) = self.dock_thumbnail_region() else {
            return Value::Null;
        };
        json!({"window":self.window_ids[target],"minimized":self.minimized_windows.contains_key(target),
            "x":viewport.loc.x,"y":viewport.loc.y,"width":viewport.size.w,"height":viewport.size.h})
    }
}
