use smithay::{
    input::pointer::{CursorIcon, CursorImageStatus},
    output::Output,
    reexports::wayland_server::{protocol::wl_surface::WlSurface, Resource},
    utils::{Logical, Point, Size, Transform},
};

use crate::Luma;

pub(crate) struct Cursor {
    pub image: CursorImageStatus,
    pub operation: Option<CursorIcon>,
    pub inside: bool,
    pub viewer_local: bool,
}

impl Default for Cursor {
    fn default() -> Self {
        Self {
            image: CursorImageStatus::default_named(),
            operation: None,
            inside: false,
            viewer_local: false,
        }
    }
}

impl Cursor {
    // The interactive viewer owns the pointer. A client bitmap (including
    // XWayland's ordinary arrow) must not trail it in the video. Keep
    // surface() independent so clients still get scale and frame callbacks.
    pub fn scene_surface(&self) -> Option<&WlSurface> {
        if self.viewer_local {
            return None;
        }
        self.surface()
    }

    pub fn host_icon(&self) -> Option<CursorIcon> {
        if let Some(icon) = self.operation {
            return Some(icon);
        }
        match &self.image {
            CursorImageStatus::Named(icon) => Some(*icon),
            CursorImageStatus::Hidden => None,
            CursorImageStatus::Surface(surface) if surface.is_alive() => None,
            CursorImageStatus::Surface(_) => Some(CursorIcon::Default),
        }
    }

    pub fn surface(&self) -> Option<&WlSurface> {
        if self.inside && self.operation.is_none() {
            if let CursorImageStatus::Surface(surface) = &self.image {
                return surface.is_alive().then_some(surface);
            }
        }
        None
    }
}

impl Luma {
    pub(crate) fn host_cursor_icon(&self) -> Option<CursorIcon> {
        let border_cursor = || {
            if !self.cursor.inside {
                return None;
            }
            let pointer = self.seat.get_pointer()?;
            if pointer.current_focus().is_some() {
                return None;
            }
            let pos = pointer.current_location();
            self.frame_resize_border_at(pos)
                .map(|(_, edges)| edges.cursor())
        };
        self.cursor
            .operation
            .or_else(border_cursor)
            .or_else(|| self.cursor.host_icon())
            .map(|icon| {
                physical_resize_icon(icon, || {
                    self.cursor_output()
                        .map_or(Transform::Normal, Output::current_transform)
                })
            })
    }

    pub(crate) fn cursor_output(&self) -> Option<&Output> {
        let location = self.seat.get_pointer()?.current_location();
        self.host_output_regions().find_map(|(output, _)| {
            self.space
                .output_geometry(output)?
                .to_f64()
                .contains(location)
                .then_some(output)
        })
    }

    pub(crate) fn set_operation_cursor(&mut self, icon: Option<CursorIcon>) {
        self.cursor.operation = icon;
        self.needs_redraw = true;
    }
}

fn physical_resize_icon(icon: CursorIcon, output: impl FnOnce() -> Transform) -> CursorIcon {
    use CursorIcon::*;

    let direction = match icon {
        EwResize | NsResize | ColResize | RowResize => {
            if output()
                .transform_size(Size::<i32, Logical>::from((2, 1)))
                .w
                == 1
            {
                return match icon {
                    EwResize => NsResize,
                    NsResize => EwResize,
                    ColResize => RowResize,
                    RowResize => ColResize,
                    _ => unreachable!(),
                };
            }
            return icon;
        }
        NeswResize | NwseResize => {
            let point = if icon == NwseResize { (2, 2) } else { (2, 0) };
            let physical = output()
                .invert()
                .transform_point_in(Point::<i32, Logical>::from(point), &(2, 2).into());
            return if physical.x == physical.y {
                NwseResize
            } else {
                NeswResize
            };
        }
        NwResize => (0, 0),
        NResize => (1, 0),
        NeResize => (2, 0),
        WResize => (0, 1),
        EResize => (2, 1),
        SwResize => (0, 2),
        SResize => (1, 2),
        SeResize => (2, 2),
        _ => return icon,
    };

    // The output transform maps host pixels to the client's logical axes.
    // Place the named direction on a unit square about the pointer and invert it.
    let physical = output()
        .invert()
        .transform_point_in(Point::<i32, Logical>::from(direction), &(2, 2).into());
    [
        [NwResize, NResize, NeResize],
        [WResize, Default, EResize],
        [SwResize, SResize, SeResize],
    ][physical.y as usize][physical.x as usize]
}

#[cfg(test)]
mod tests {
    use super::*;
    use CursorIcon::*;

    #[test]
    fn axes_follow_host_coordinates() {
        for (turn, axes) in [
            (
                Transform::Normal,
                [EwResize, NsResize, NwseResize, NeswResize, ColResize],
            ),
            (
                Transform::_270,
                [NsResize, EwResize, NeswResize, NwseResize, RowResize],
            ),
            (
                Transform::_180,
                [EwResize, NsResize, NwseResize, NeswResize, ColResize],
            ),
            (
                Transform::_90,
                [NsResize, EwResize, NeswResize, NwseResize, RowResize],
            ),
        ] {
            let inputs = [EwResize, NsResize, NwseResize, NeswResize, ColResize];
            assert_eq!(inputs.map(|icon| physical_resize_icon(icon, || turn)), axes);
        }
    }

    #[test]
    fn one_sided_shapes_point_at_the_rotated_target() {
        assert_eq!(physical_resize_icon(EResize, || Transform::_270), SResize);
        assert_eq!(physical_resize_icon(NeResize, || Transform::_270), SeResize);
        assert_eq!(physical_resize_icon(NResize, || Transform::_180), SResize);
        assert_eq!(physical_resize_icon(NeResize, || Transform::_90), NwResize);
        assert_eq!(physical_resize_icon(Wait, || unreachable!()), Wait);
    }
}
