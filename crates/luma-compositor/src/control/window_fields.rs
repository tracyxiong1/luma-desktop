//! Compare scalar window properties before constructing their JSON representation.
use serde::{Serialize, Serializer};
use serde_json::Value;

/// These identifiers are decimal strings in the protocol, even when the
/// underlying integer could be represented exactly by a JavaScript number.
#[derive(Default, PartialEq)]
pub(super) struct Decimal(pub u64);

impl Serialize for Decimal {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.collect_str(&self.0)
    }
}

#[derive(Default, PartialEq, Serialize)]
pub(super) struct WindowFields {
    pub id: u64,
    pub pid: Option<i32>,
    pub role: &'static str,
    pub shell_panel: Option<&'static str>,
    pub backend: &'static str,
    pub parent: Option<u64>,
    pub modal_hint: bool,
    pub blocked_by: Option<u64>,
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
    pub popup_count: usize,
    pub x11_id: Option<u32>,
    pub client_generation: Option<Decimal>,
    pub window_generation: Decimal,
    pub launch_instance_generation: Option<Decimal>,
    pub xwayland_generation: Option<Decimal>,
    pub mapped: bool,
    pub minimized: bool,
    pub restoring: bool,
    pub visible: bool,
    pub workspace: Option<Decimal>,
    pub maximized: bool,
    pub maximized_horizontal: bool,
    pub maximized_vertical: bool,
    pub fullscreen: bool,
    pub tile: Option<&'static str>,
    pub can_tile: bool,
    pub can_center: bool,
    pub arrange_output: Option<String>,
    pub can_move_to_other_display: bool,
    pub can_close: bool,
    pub can_open_files_window: bool,
    pub can_open_files_trash: bool,
    pub showing_trash: bool,
    pub can_minimize: bool,
    pub can_maximize: bool,
    pub can_unmaximize: bool,
    pub can_fullscreen: bool,
    pub can_unfullscreen: bool,
    pub layout_pending: bool,
    pub active: bool,
}

impl WindowFields {
    /// Keep one entry per existing JSON row. Identity and ordering changes
    /// participate in equality. Dynamic subobjects are updated independently.
    pub(super) fn update(self, rows: &mut Vec<Self>, index: usize, row: &mut Value) -> bool {
        if rows.get(index) == Some(&self) {
            return false;
        }
        let Value::Object(fields) = serde_json::to_value(&self).expect("serializable window")
        else {
            unreachable!()
        };
        row.as_object_mut().unwrap().extend(fields);
        if let Some(entry) = rows.get_mut(index) {
            *entry = self;
        } else {
            rows.push(self);
        }
        true
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn window(id: u64, active: bool) -> WindowFields {
        WindowFields {
            id,
            active,
            window_generation: Decimal(id),
            client_generation: Some(Decimal(u64::MAX)),
            ..Default::default()
        }
    }

    #[test]
    fn changing_or_reordering_rows_preserves_unrelated_fields() {
        let mut rows = Vec::new();
        let mut a = json!({"title":"first", "geometry_offset":{"x":1}});
        let mut b = json!({"title":"second"});
        assert!(window(5, true).update(&mut rows, 0, &mut a));
        assert!(window(6, false).update(&mut rows, 1, &mut b));
        assert!(!window(5, true).update(&mut rows, 0, &mut a));
        assert!(window(5, false).update(&mut rows, 0, &mut a));
        assert!(!a["active"].as_bool().unwrap());
        assert!(window(6, false).update(&mut rows, 0, &mut a));
        assert!(window(5, true).update(&mut rows, 1, &mut b));
        assert_eq!(a["id"], 6);
        assert_eq!(a["window_generation"], "6");
        assert_eq!(a["client_generation"], u64::MAX.to_string());
        assert_eq!(a["geometry_offset"]["x"], 1);
        assert_eq!(b["title"], "second");
        let mut replacement = window(6, false);
        replacement.client_generation = None;
        assert!(replacement.update(&mut rows, 0, &mut a));
        assert_eq!(a.get("client_generation"), Some(&Value::Null));
    }
}
