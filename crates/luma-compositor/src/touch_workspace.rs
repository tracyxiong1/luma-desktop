//! Track direct touchscreen contacts starting on the exposed desktop.
use smithay::{
    backend::input::TouchSlot,
    output::Output,
    utils::{Logical, Point},
};

use crate::{pointer_gestures::workspace_swipe_direction, Luma};

const FINGERS: usize = 3;

struct Contact {
    slot: TouchSlot,
    start: Point<f64, Logical>,
    current: Point<f64, Logical>,
}

impl Contact {
    fn new(slot: TouchSlot, point: Point<f64, Logical>) -> Self {
        Self {
            slot,
            start: point,
            current: point,
        }
    }
}

pub(crate) struct TouchWorkspaceSwipe {
    output: Output,
    workspace_revision: u64,
    focus_epoch: u64,
    contacts: Vec<Contact>,
}

impl TouchWorkspaceSwipe {
    fn direction(&self) -> Option<bool> {
        let mut directions = self
            .contacts
            .iter()
            .map(|contact| workspace_swipe_direction(contact.current - contact.start));
        let previous = directions.next()??;
        directions
            .all(|direction| direction == Some(previous))
            .then_some(previous)
    }
}

impl Luma {
    fn touch_workspace_ready(&self) -> bool {
        !self.remote_input.enabled()
            && !self.session_locked()
            && self.popup_grab.as_ref().is_none_or(|grab| grab.has_ended())
            && self
                .seat
                .get_pointer()
                .is_some_and(|pointer| !pointer.is_grabbed())
    }

    pub(crate) fn begin_touch_workspace(
        &mut self,
        slot: TouchSlot,
        point: Point<f64, Logical>,
    ) -> bool {
        if self.workspaces.ids().len() < 2 || !self.touch_workspace_ready() {
            return false;
        }
        let Some(output) = self.desktop_swipe_output_at(point).cloned() else {
            return false;
        };
        let mut contacts = Vec::with_capacity(FINGERS);
        contacts.push(Contact::new(slot, point));
        self.touch_sequence.workspace_swipe = Some(TouchWorkspaceSwipe {
            output,
            workspace_revision: self.workspaces.revision,
            focus_epoch: self.ime_gate.focus_epoch(),
            contacts,
        });
        true
    }

    pub(crate) fn extend_touch_workspace(&mut self, slot: TouchSlot, point: Point<f64, Logical>) {
        let Some(swipe) = &self.touch_sequence.workspace_swipe else {
            return;
        };
        if swipe.contacts.len() == FINGERS
            || self.desktop_swipe_output_at(point) != Some(&swipe.output)
        {
            self.cancel_touch_workspace();
            return;
        }
        self.touch_sequence
            .workspace_swipe
            .as_mut()
            .unwrap()
            .contacts
            .push(Contact::new(slot, point));
    }

    pub(crate) fn update_touch_workspace(
        &mut self,
        slot: TouchSlot,
        point: Option<Point<f64, Logical>>,
    ) {
        let Some(swipe) = &self.touch_sequence.workspace_swipe else {
            return;
        };
        let Some(point) = point.filter(|&point| self.output_at(point) == Some(&swipe.output))
        else {
            self.cancel_touch_workspace();
            return;
        };
        if let Some(contact) = self
            .touch_sequence
            .workspace_swipe
            .as_mut()
            .unwrap()
            .contacts
            .iter_mut()
            .find(|contact| contact.slot == slot)
        {
            contact.current = point;
        }
    }

    pub(crate) fn release_touch_workspace(&mut self, last: bool) {
        let Some(swipe) = &self.touch_sequence.workspace_swipe else {
            return;
        };
        // Three fingers must have been down together. After the first release,
        // a fourth arrival cancels in extend_touch_workspace.
        if swipe.contacts.len() != FINGERS {
            self.cancel_touch_workspace();
            return;
        }
        if !last {
            return;
        }
        let swipe = self.touch_sequence.workspace_swipe.take().unwrap();
        if self.touch_workspace_ready()
            && swipe.workspace_revision == self.workspaces.revision
            && swipe.focus_epoch == self.ime_gate.focus_epoch()
            && swipe
                .contacts
                .iter()
                .all(|contact| self.desktop_swipe_output_at(contact.start) == Some(&swipe.output))
        {
            if let Some(previous) = swipe.direction() {
                self.select_adjacent_workspace(previous);
            }
        }
    }

    pub(crate) fn cancel_touch_workspace(&mut self) {
        self.touch_sequence.workspace_swipe = None;
    }
}
