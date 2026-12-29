//! Match unmodified replies already sent to the old IME grab. Some clients
//! commit disable/enable together on an unchanged surface while typing. The
//! old grab returns the last physical keys before creating its replacement.
use super::{InputSource, Instant, KeyEvent, KeyState, ObjectId, MAX_KEYS, WAIT_LIMIT};
use std::collections::VecDeque;

#[derive(Default)]
pub(super) struct Echoes {
    context: Option<(ObjectId, InputSource)>,
    sent: VecDeque<((u32, u32, u32), Instant)>,
}

impl Echoes {
    pub(super) fn clear(&mut self) {
        self.context = None;
        self.sent.clear();
    }

    pub(super) fn sent(&mut self, field: &ObjectId, source: InputSource, event: KeyEvent) {
        // Only physical XKB codes can produce an evdev reply from the IME.
        let Some(code) = event.code.raw().checked_sub(8) else {
            return;
        };
        if !self.same_context(Some(field), Some(source)) {
            self.sent.clear();
            self.context = Some((field.clone(), source));
        }
        if self.sent.len() == MAX_KEYS {
            self.sent.pop_front();
        }
        let signature = (
            event.time,
            code,
            u32::from(event.state == KeyState::Pressed),
        );
        self.sent.push_back((signature, Instant::now()));
    }

    fn same_context(&self, field: Option<&ObjectId>, source: Option<InputSource>) -> bool {
        self.context
            .as_ref()
            .is_some_and(|(id, owner)| field == Some(id) && source == Some(*owner))
    }

    pub(super) fn take(
        &mut self,
        field: Option<&ObjectId>,
        source: Option<InputSource>,
        signature: (u32, u32, u32),
    ) -> bool {
        if !self.same_context(field, source) {
            self.clear();
            return false;
        }
        // The IME may consume keys. Once a later key returns, earlier
        // entries can no longer be its next response.
        let Some(index) = self.sent.iter().position(|(key, _)| *key == signature) else {
            return false;
        };
        let fresh = self.sent[index].1.elapsed() < WAIT_LIMIT;
        self.sent.drain(..=index);
        fresh
    }
}
