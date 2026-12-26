//! Bound the published preview without changing the keyboard cycling order.
use serde_json::{json, Value};

use super::{json_bytes, MAX_QUEUE, MAX_SNAPSHOT};

// The largest v1 envelope (decimal PID, nanoseconds, revision and newline)
// takes 135 bytes. Keep the single-frame path available near 64 KiB.
const FRAME_MODEL: usize = MAX_QUEUE - 160;
/// Charge JSON escapes and complete UTF-8 characters against the same wire
/// budget as the rest of the model. A fixed character count can still overflow.
fn shortened(name: &str, budget: usize) -> Option<Value> {
    let offsets: Vec<_> = name.char_indices().map(|(start, _)| start).collect();
    let keep =
        offsets.partition_point(|&end| json_bytes(&json!(&name[..end])) + '…'.len_utf8() <= budget);
    let end = offsets.get(keep.checked_sub(1)?)?;
    Some(json!(format!("{}…", &name[..*end])))
}

/// Return false only when even a streamed preview cannot keep the selection.
pub(super) fn fit(model: &mut Value) -> bool {
    let original_size = json_bytes(model);
    let mut size = original_size;
    if size <= FRAME_MODEL {
        return true;
    }
    let preview = &mut model["switcher"];
    let other_bytes = size - json_bytes(preview);
    let selected = preview["selected"].clone();
    let entries = &mut preview["entries"];
    let fixed = size - json_bytes(entries) + 2; // array delimiters
    let entries = entries.as_array_mut().unwrap();
    let Some(current) = entries.iter_mut().find(|entry| entry["id"] == selected) else {
        return false;
    };
    let mut minimum = fixed + json_bytes(current);
    if minimum > FRAME_MODEL && fixed < FRAME_MODEL {
        // A long name is duplicated in the preview. Only shorten that copy
        // if it keeps the selected entry on a legacy subscriber's wire.
        let name = &mut current["name"];
        let original = json_bytes(name);
        let available = original.saturating_sub(minimum - FRAME_MODEL);
        if let Some(short) = name.as_str().and_then(|s| shortened(s, available)) {
            let saved = original - json_bytes(&short);
            *name = short;
            size -= saved;
            minimum -= saved;
        }
    }
    let budget = if minimum <= FRAME_MODEL {
        FRAME_MODEL
    } else {
        // A large desktop already needs a stream. Allow a full 64 KiB of
        // preview data, subject to the stream's overall bound.
        (other_bytes + MAX_QUEUE).min(MAX_SNAPSHOT - 1024)
    };
    while size > budget {
        let Some(index) = entries.iter().rposition(|entry| entry["id"] != selected) else {
            return false;
        };
        size -= json_bytes(&entries.remove(index)) + 1; // adjacent comma
    }
    if size < original_size {
        preview["truncated"] = json!(true);
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::control::SnapshotWire;

    fn example(padding: usize, selected: u64) -> Value {
        let entries: Vec<_> = (0..18)
            .map(|id| json!({"id":id,"name":"😀".repeat(256)}))
            .collect();
        json!({"padding":"x".repeat(padding),
            "switcher":{"selected":selected, "entries":entries, "truncated":false}})
    }

    #[test]
    fn legacy_preview_keeps_every_possible_selection_and_fits_the_largest_envelope() {
        let epoch = format!("{}-{}", u32::MAX, u128::MAX);
        for selected in [0, 9, 17] {
            let mut model = example(64400, selected);
            assert!(fit(&mut model));
            let preview = &model["switcher"];
            assert_eq!(preview["truncated"], true);
            let entries = preview["entries"].as_array().unwrap();
            assert_eq!(entries.len(), 1);
            assert_eq!(entries[0]["id"], selected);
            let prefix = entries[0]["name"]
                .as_str()
                .unwrap()
                .strip_suffix('…')
                .unwrap();
            assert!(prefix.chars().all(|c| c == '😀') && !prefix.is_empty());
            assert!(json_bytes(&model) <= FRAME_MODEL);
            let wire = SnapshotWire::encode(&epoch, u64::MAX, &model).unwrap();
            assert!(wire.header.is_empty() && wire.body.len() <= MAX_QUEUE);
        }
    }

    #[test]
    fn short_names_with_json_escapes_obey_byte_limits() {
        let name = "乐\n\u{0003}界";
        assert_eq!(shortened(name, 4), None);
        assert_eq!(shortened(name, 7), Some(json!("…")));
        assert_eq!(shortened(name, 9), Some(json!("乐…")));
        assert_eq!(shortened(name, 10), Some(json!("乐\n…")));
        assert_eq!(shortened(name, 15), Some(json!("乐\n…")));
    }

    #[test]
    fn small_and_already_streamed_models_keep_unabridged_names() {
        for padding in [0, MAX_QUEUE] {
            let mut model = example(padding, 9);
            let original = model.clone();
            assert!(fit(&mut model));
            assert_eq!(model, original);
        }
        assert!(!fit(&mut example(MAX_SNAPSHOT, 9)));
    }
}
