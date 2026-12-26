//! Paint authorized Dock popup thumbnails and previews of minimized windows.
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

const MAX_DOCK_PREVIEWS: usize = 32;

type PreviewRegion<'a> = (&'a Window, Rectangle<i32, Logical>, Rectangle<i32, Logical>);

#[derive(PartialEq)]
pub(crate) struct MinimizedDockPreviews {
    dock: u64,
    bounds: Rectangle<i32, Logical>,
    strip: Rectangle<i32, Logical>,
    tiles: Vec<(u64, Rectangle<i32, Logical>)>,
}

fn preview_rect(
    value: &Value,
    min: i64,
    max: i64,
) -> Result<Rectangle<i32, Logical>, &'static str> {
    let parts = value
        .as_array()
        .filter(|parts| parts.len() == 4)
        .ok_or("invalid_thumbnail_viewport")?;
    let coordinate = |index: usize, low, high| {
        parts[index]
            .as_i64()
            .filter(|coordinate| (low..=high).contains(coordinate))
            .map(|coordinate| coordinate as i32)
            .ok_or("invalid_thumbnail_viewport")
    };
    Ok(Rectangle::new(
        (coordinate(0, min, 3200)?, coordinate(1, min, 3200)?).into(),
        (coordinate(2, 1, max)?, coordinate(3, 1, max)?).into(),
    ))
}

impl Luma {
    pub(crate) fn minimized_dock_preview_command(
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
        let tiles = request["tiles"]
            .as_array()
            .filter(|tiles| tiles.len() <= MAX_DOCK_PREVIEWS)
            .ok_or("invalid_thumbnail_viewport")?;
        let mut previews = None;
        if !tiles.is_empty() {
            let dock = decimal(&request["dock"])?;
            let bounds = preview_rect(&request["bounds"], -3200, 3200)?;
            let window = self
                .space
                .elements()
                .find(|window| self.window_ids.get(*window) == Some(&dock) && self.is_dock(window));
            if window.and_then(|dock| self.space.element_geometry(dock)) != Some(bounds) {
                return Err("dock_layout_changed");
            }
            let strip = preview_rect(&request["strip"], 0, 3200)?;
            if !Rectangle::from_size(bounds.size).contains_rect(strip) {
                return Err("thumbnail_strip_outside_dock");
            }
            let mut regions = Vec::with_capacity(tiles.len());
            for tile in tiles {
                let id = decimal(&tile["window"])?;
                let view = preview_rect(&tile["viewport"], -160, 160)?;
                if view.intersection(strip).is_none()
                    || regions
                        .iter()
                        .any(|(known, previous): &(u64, Rectangle<i32, Logical>)| {
                            *known == id || previous.overlaps(view)
                        })
                {
                    return Err("overlapping_or_outside_thumbnail_viewport");
                }
                regions.push((id, view));
            }
            previews = Some(MinimizedDockPreviews {
                dock,
                bounds,
                strip,
                tiles: regions,
            });
        }
        if self.minimized_dock_previews != previews {
            self.minimized_dock_previews = previews;
            self.needs_redraw = true;
        }
        Ok(())
    }

    pub(crate) fn minimized_dock_preview_regions(&self, dock: &Window) -> Vec<PreviewRegion<'_>> {
        let Some(previews) = self.minimized_dock_previews.as_ref().filter(|previews| {
            !self.session_locked()
                && self.remote_input.allows_input()
                && self.is_dock(dock)
                && self.window_ids.get(dock) == Some(&previews.dock)
                && self.space.element_geometry(dock) == Some(previews.bounds)
                && self.window_has_buffer(dock)
        }) else {
            return Vec::new();
        };
        let Some(root) = dock.toplevel() else {
            return Vec::new();
        };
        let origin = previews.bounds.loc - dock.geometry().loc;
        let popups = PopupManager::popups_for_surface(root.wl_surface())
            .map(|(popup, offset)| {
                bbox_from_surface_tree(popup.wl_surface(), offset - popup.geometry().loc)
            })
            .collect::<Vec<_>>();
        previews
            .tiles
            .iter()
            .filter_map(|(id, mut viewport)| {
                let target = self.minimized_windows.keys().find(|window| {
                    self.window_ids.get(*window) == Some(id)
                        && self.mapped_windows.contains(*window)
                        && !self.is_shell(window)
                        && !window
                            .x11_surface()
                            .is_some_and(|surface| surface.is_override_redirect())
                        && (self.retained_dock_thumbnail(window).is_some()
                            || (self.window_has_buffer(window)
                                && !window.geometry().size.is_empty()))
                })?;
                let mut clip = previews.strip.intersection(viewport)?;
                // A popup can cover a card while the Dock itself stays mapped.
                if popups.iter().any(|popup| popup.overlaps(clip)) {
                    return None;
                }
                viewport.loc += origin;
                clip.loc += origin;
                Some((target, viewport, clip.intersection(previews.bounds)?))
            })
            .collect()
    }

    pub(crate) fn minimized_dock_preview_model(&self) -> Vec<Value> {
        let Some(previews) = self.minimized_dock_previews.as_ref() else {
            return Vec::new();
        };
        let Some(dock) = self
            .space
            .elements()
            .find(|window| self.window_ids.get(*window) == Some(&previews.dock))
        else {
            return Vec::new();
        };
        self.minimized_dock_preview_regions(dock)
            .into_iter()
            .map(|(window, viewport, clip)| {
                json!({"window": self.window_ids[window].to_string(),
                    "viewport": [viewport.loc.x, viewport.loc.y, viewport.size.w, viewport.size.h],
                    "clip": [clip.loc.x, clip.loc.y, clip.size.w, clip.size.h]})
            })
            .collect()
    }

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
