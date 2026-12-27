//! Hold only the latest uncommitted values for one text-input-v3 object.
use smithay::reexports::wayland_protocols::wp::text_input::zv3::server::zwp_text_input_v3::Request;
use smithay::utils::{Logical, Rectangle};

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

    /// Activation calls new_popup before the other field updates. Only that
    /// callback should send the first rectangle. Later moves stay delegated.
    pub(crate) fn prepare_popup(&mut self) -> Option<Rectangle<i32, Logical>> {
        if matches!(self.updates.first(), Some(Request::Disable)) {
            return None;
        }
        let enabling = self.enabling();
        let mut caret = enabling.then(Rectangle::default);
        self.updates.retain(|update| {
            if let Request::SetCursorRectangle {
                x,
                y,
                width,
                height,
            } = update
            {
                caret = Some(Rectangle::new((*x, *y).into(), (*width, *height).into()));
                return !enabling;
            }
            true
        });
        caret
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
    fn only_the_enable_batch_consumes_the_caret() {
        let mut field = PendingField::default();
        update_all(&mut field, 5);
        field.update(Request::Enable);
        update_all(&mut field, 6);
        update_all(&mut field, 7);
        let caret = Rectangle::new((7, 0).into(), (1, 16).into());
        assert_eq!(field.prepare_popup(), Some(caret));
        assert!(matches!(
            field.into_updates().as_slice(),
            [
                Request::Enable,
                Request::SetSurroundingText { .. },
                Request::SetTextChangeCause { .. },
                Request::SetContentType { .. }
            ]
        ));

        let mut moved = PendingField::default();
        update_all(&mut moved, 7);
        assert_eq!(moved.prepare_popup(), Some(caret));
        assert!(matches!(
            moved.into_updates()[0],
            Request::SetCursorRectangle { x: 7, .. }
        ));
    }

    #[test]
    fn missing_caret_resets_only_on_enable() {
        let mut field = PendingField::default();
        assert_eq!(field.prepare_popup(), None);
        update_all(&mut field, 1);
        field.update(Request::Enable);
        assert_eq!(field.prepare_popup(), Some(Rectangle::default()));
        field.update(Request::Disable);
        update_all(&mut field, 2);
        assert_eq!(field.prepare_popup(), None);
    }

    #[test]
    fn caret_lifetime_ends_with_the_field_or_input_session() {
        use super::super::{ImeGate, ObjectId};

        let mut gate = ImeGate::default();
        let id = ObjectId::null();
        let caret = Rectangle::new((10, 20).into(), (2, 18).into());
        gate.popup_caret = Some((id.clone(), caret));
        gate.reset_click();
        assert_eq!(gate.popup_caret, Some((id.clone(), caret)));
        gate.field_changed(&id);
        assert!(gate.popup_caret.is_none());

        gate.popup_caret = Some((id.clone(), caret));
        gate.pending_text_input
            .entry(id)
            .or_default()
            .update(Request::Enable);
        gate.quarantine();
        assert!(gate.popup_caret.is_none() && gate.pending_text_input.is_empty());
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
