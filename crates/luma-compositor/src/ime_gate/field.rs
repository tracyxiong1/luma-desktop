//! Hold only the latest uncommitted values for one text-input-v3 object.
use smithay::reexports::wayland_protocols::wp::text_input::zv3::server::zwp_text_input_v3::Request;

#[derive(Default)]
pub(crate) struct PendingField {
    updates: Vec<Request>,
}

impl PendingField {
    pub(crate) fn update(&mut self, request: Request) {
        match request {
            Request::Enable | Request::Disable => self.updates.clear(),
            Request::SetSurroundingText { .. }
            | Request::SetContentType { .. }
            | Request::SetTextChangeCause { .. }
            | Request::SetCursorRectangle { .. } => {
                let kind = std::mem::discriminant(&request);
                self.updates
                    .retain(|old| std::mem::discriminant(old) != kind);
            }
            _ => return,
        }
        self.updates.push(request);
    }

    pub(crate) fn changes_field(&self) -> bool {
        matches!(
            self.updates.first(),
            Some(Request::Enable | Request::Disable)
        )
    }

    pub(crate) fn enabling(&self) -> bool {
        matches!(self.updates.first(), Some(Request::Enable))
    }

    pub(crate) fn into_updates(self) -> Vec<Request> {
        self.updates
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use smithay::reexports::{
        wayland_protocols::wp::text_input::zv3::server::zwp_text_input_v3::{
            ChangeCause, ContentHint, ContentPurpose,
        },
        wayland_server::WEnum,
    };

    fn update_all(field: &mut PendingField, x: i32) {
        field.update(Request::SetCursorRectangle {
            x,
            y: 0,
            width: 1,
            height: 16,
        });
        field.update(Request::SetSurroundingText {
            text: x.to_string(),
            cursor: 0,
            anchor: 0,
        });
        field.update(Request::SetTextChangeCause {
            cause: WEnum::Value(ChangeCause::InputMethod),
        });
        field.update(Request::SetContentType {
            hint: WEnum::Value(ContentHint::SensitiveData),
            purpose: WEnum::Value(ContentPurpose::Password),
        });
    }

    #[test]
    fn field_boundaries_discard_every_pending_property() {
        let mut field = PendingField::default();
        update_all(&mut field, 1);
        assert!(!field.changes_field());
        field.update(Request::Enable);
        assert!(field.enabling() && field.changes_field());
        assert_eq!(field.updates.len(), 1);
        update_all(&mut field, 2);
        field.update(Request::Disable);
        assert!(!field.enabling() && field.changes_field());
        assert!(matches!(field.updates.as_slice(), [Request::Disable]));
        update_all(&mut field, 3);
        field.update(Request::Enable);
        assert!(matches!(field.into_updates().as_slice(), [Request::Enable]));
    }

    #[test]
    fn repeated_edits_keep_only_the_last_value_per_property() {
        let mut first = PendingField::default();
        let mut second = PendingField::default();
        first.update(Request::Enable);
        update_all(&mut second, 8);
        for i in 0..100 {
            update_all(&mut first, i);
        }
        assert!(first.enabling());
        assert!(!second.enabling());
        let updates = first.into_updates();
        assert_eq!(updates.len(), 5);
        assert!(matches!(
            updates[1],
            Request::SetCursorRectangle { x: 99, .. }
        ));
        assert!(matches!(&updates[2], Request::SetSurroundingText { text, .. } if text == "99"));
        assert!(matches!(
            second.into_updates()[0],
            Request::SetCursorRectangle { x: 8, .. }
        ));
    }
}
