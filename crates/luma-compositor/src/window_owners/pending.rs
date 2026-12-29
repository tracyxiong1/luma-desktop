//! Post-proof owner admission keeps the exact original object until its XWM
//! frontier has been applied. Pending transport success grants no permission.
use super::*;
use smithay::{
    reexports::calloop::timer::{TimeoutAction, Timer},
    xwayland::xwm::{LifecycleFenceCancel, LifecycleFenceFailure, XwmId},
};

const MAX_PENDING: usize = 16;
const MAX_RESULTS: usize = 32;
const RESULT_TTL: Duration = Duration::from_secs(5);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum OwnerStage {
    Waiting,
    Ready,
    Bound,
    Failed(&'static str),
}

impl OwnerStage {
    pub(super) fn active(self) -> bool {
        matches!(self, Self::Waiting | Self::Ready)
    }

    fn complete(&mut self, result: Result<(), &'static str>) {
        // A cancelled, expired or already settled original proof never revives.
        if *self == Self::Waiting {
            *self = match result {
                Ok(()) => Self::Ready,
                Err(reason) => Self::Failed(reason),
            };
        }
    }
}

pub(super) struct PendingOwner {
    pub(super) window: Window,
    window_id: u64,
    peer: u64,
    worker: u64,
    xwm: XwmId,
    fence: u64,
    owner: ClientOwner,
    deadline: Instant,
    cancel: Option<LifecycleFenceCancel>,
    pub(super) stage: OwnerStage,
    binding: Option<u64>,
    terminal_at: Option<Instant>,
}

impl PendingOwner {
    pub(super) fn fail(&mut self, reason: &'static str, now: Instant) {
        self.cancel.take();
        self.stage = OwnerStage::Failed(reason);
        self.terminal_at.get_or_insert(now);
    }
}

impl WindowOwners {
    pub(super) fn prune_owner_proofs(&mut self, now: Instant) {
        for p in self.pending.values_mut() {
            if !p.window.alive() {
                p.fail("window_retired", now);
            } else if p.stage.active() && now >= p.deadline {
                p.fail("window_owner_proof_expired", now);
            }
        }
        self.pending.retain(|_, p| {
            p.terminal_at
                .is_none_or(|at| now.saturating_duration_since(at) < RESULT_TTL)
        });
        let mut results: Vec<_> = self
            .pending
            .iter()
            .filter_map(|(id, p)| p.terminal_at.map(|at| (*id, at)))
            .collect();
        results.sort_by_key(|(id, at)| (*at, *id));
        for (id, _) in results
            .iter()
            .take(results.len().saturating_sub(MAX_RESULTS))
        {
            self.pending.remove(id);
        }
    }
}

impl Luma {
    fn owner_proof_context(&self, id: u64, deadline: bool) -> Result<(), &'static str> {
        let p = self
            .window_owners
            .pending
            .get(&id)
            .ok_or("window_owner_pending_unavailable")?;
        if deadline && Instant::now() >= p.deadline {
            return Err("window_owner_proof_expired");
        }
        if self.window_owners.worker_peer != Some(p.peer)
            || p.owner.worker != p.worker
            || p.owner.xwayland != self.xwayland_generation
            || self.xwm.as_ref().map(|x| x.id()) != Some(p.xwm)
            || !self
                .xwm
                .as_ref()
                .is_some_and(|x| x.lifecycle_tracking_trusted())
        {
            return Err("window_owner_source_retired");
        }
        if !p.window.alive()
            || self.window_ids.get(&p.window) != Some(&p.window_id)
            || p.window.x11_surface().is_none()
        {
            return Err("window_retired");
        }
        Ok(())
    }

    pub(super) fn begin_window_owner_proof(
        &mut self,
        peer: u64,
        worker: u64,
        window: Window,
        owner: ClientOwner,
        challenge: Challenge,
    ) -> Result<Value, &'static str> {
        if self
            .window_owners
            .pending
            .values()
            .filter(|p| p.stage.active())
            .count()
            >= MAX_PENDING
        {
            return Err("window_owner_pending_capacity");
        }
        if self
            .window_owners
            .pending
            .values()
            .any(|p| p.window == window && p.stage.active())
        {
            return Err("window_owner_pending_conflict");
        }
        if let Some(old) = self.window_owners.bindings.get(&window) {
            if old.owner != owner {
                return Err("window_owner_conflict");
            }
        } else if self.window_owners.bindings.len() >= MAX_OWNERS {
            return Err("window_owner_capacity");
        }
        let deadline = challenge
            .created
            .checked_add(CHALLENGE_TTL)
            .ok_or("window_owner_exhausted")?;
        let id = self.window_owners.next_pending;
        self.window_owners.next_pending = id.checked_add(1).ok_or("window_owner_exhausted")?;
        let window_id = *self.window_ids.get(&window).ok_or("window_unavailable")?;
        // Public proof IDs are independent of other users of the XWM queue.
        let fence = self.next_xwm_fence().ok_or("window_owner_exhausted")?;
        let xwm = self.xwm.as_mut().ok_or("window_owner_source_retired")?;
        let xwm_id = xwm.id();
        let cancel = xwm
            .try_lifecycle_fence(fence, deadline)
            .map_err(|_| "window_owner_fence_unavailable")?;
        self.window_owners.pending.insert(
            id,
            PendingOwner {
                window,
                window_id,
                peer,
                worker,
                xwm: xwm_id,
                fence,
                owner,
                deadline,
                cancel: Some(cancel),
                stage: OwnerStage::Waiting,
                binding: None,
                terminal_at: None,
            },
        );
        self.schedule_owner_proof_maintenance();
        if !self.window_owners.pending[&id].stage.active() {
            return Err("window_owner_timer_unavailable");
        }
        tracing::debug!(
            pending_id = id,
            window = window_id,
            "owner proof awaiting XWM frontier"
        );
        Ok(json!({"binding_state":"pending","pending_id":id.to_string()}))
    }

    pub(crate) fn complete_window_owner_fence(
        &mut self,
        xwm: XwmId,
        fence: u64,
        outcome: Result<(), LifecycleFenceFailure>,
    ) {
        let Some((&id, p)) = self
            .window_owners
            .pending
            .iter()
            .find(|(_, p)| p.fence == fence)
        else {
            return;
        };
        if p.xwm != xwm || p.stage != OwnerStage::Waiting {
            return;
        }
        let checked = outcome
            .map_err(|_| "window_owner_fence_failed")
            .and_then(|()| self.owner_proof_context(id, true));
        let p = self.window_owners.pending.get_mut(&id).unwrap();
        p.cancel.take();
        p.stage.complete(checked);
        if let OwnerStage::Failed(_) = p.stage {
            p.terminal_at.get_or_insert(Instant::now());
        }
        tracing::debug!(pending_id = id, stage = ?p.stage, "owner proof XWM frontier dispatched");
        self.schedule_owner_proof_maintenance();
    }

    pub(super) fn pending_window_owner_command(
        &mut self,
        peer: u64,
        worker: u64,
        v: &Value,
    ) -> Result<Value, &'static str> {
        self.window_owners.prune();
        let id = decimal(&v["pending_id"])?;
        let p = self
            .window_owners
            .pending
            .get(&id)
            .ok_or("window_owner_pending_unavailable")?;
        if p.peer != peer || p.worker != worker {
            return Err("window_owner_pending_mismatch");
        }
        let window = p.window.clone();
        let binding = p.binding;
        if v["command"] == "worker_cancel_window_owner_pending" {
            self.window_owners
                .pending
                .get_mut(&id)
                .unwrap()
                .fail("cancelled", Instant::now());
            // Never retire a replacement binding installed on this Window.
            if binding.is_some_and(|binding| {
                self.window_owners
                    .bindings
                    .get(&window)
                    .is_some_and(|b| b.id == binding)
            }) {
                self.window_owners.bindings.remove(&window);
                self.refresh_owner_relations();
            }
            self.schedule_owner_proof_maintenance();
            return Ok(json!({"pending_id":id.to_string(),"cancelled":true}));
        }
        let stage = self.window_owners.pending[&id].stage;
        if stage == OwnerStage::Ready {
            let checked = self.owner_proof_context(id, true);
            if let Err(reason) = checked {
                self.window_owners
                    .pending
                    .get_mut(&id)
                    .unwrap()
                    .fail(reason, Instant::now());
            } else {
                let owner = self.window_owners.pending[&id].owner.clone();
                let bound = if let Some(old) = self.window_owners.bindings.get(&window) {
                    if old.owner == owner {
                        Ok(old.id)
                    } else {
                        Err("window_owner_conflict")
                    }
                } else if self.window_owners.bindings.len() >= MAX_OWNERS {
                    Err("window_owner_capacity")
                } else if let Some(next) = self.window_owners.next_binding.checked_add(1) {
                    let binding = self.window_owners.next_binding;
                    self.window_owners.next_binding = next;
                    self.window_owners
                        .bindings
                        .insert(window.clone(), OwnerBinding { id: binding, owner });
                    Ok(binding)
                } else {
                    Err("window_owner_exhausted")
                };
                let p = self.window_owners.pending.get_mut(&id).unwrap();
                match bound {
                    Ok(binding) => {
                        p.binding = Some(binding);
                        p.stage = OwnerStage::Bound;
                        p.terminal_at.get_or_insert(Instant::now());
                        self.refresh_owner_relations();
                        self.resume_mapped_window_focus(&window);
                    }
                    Err(reason) => p.fail(reason, Instant::now()),
                }
            }
        }
        let p = &self.window_owners.pending[&id];
        if p.stage == OwnerStage::Bound {
            let valid = self.owner_proof_context(id, false).and_then(|()| {
                self.window_owners
                    .bindings
                    .get(&p.window)
                    .filter(|b| Some(b.id) == p.binding && b.owner == p.owner)
                    .map(|_| ())
                    .ok_or("window_owner_binding_retired")
            });
            if let Err(reason) = valid {
                self.window_owners
                    .pending
                    .get_mut(&id)
                    .unwrap()
                    .fail(reason, Instant::now());
            }
        }
        let p = &self.window_owners.pending[&id];
        let reply = match p.stage {
            OwnerStage::Waiting | OwnerStage::Ready => json!({"binding_state":"pending"}),
            OwnerStage::Bound => {
                json!({"binding_state":"bound","owner_binding":p.binding.unwrap().to_string()})
            }
            OwnerStage::Failed(reason) => json!({"binding_state":"failed","reason":reason}),
        };
        let mut reply = reply;
        reply["pending_id"] = json!(id.to_string());
        self.schedule_owner_proof_maintenance();
        Ok(reply)
    }

    pub(crate) fn invalidate_window_owner_source(&mut self) {
        for p in self.window_owners.pending.values_mut() {
            p.fail("window_owner_source_retired", Instant::now());
        }
        let had_bindings = !self.window_owners.bindings.is_empty();
        self.window_owners.bindings.clear();
        self.window_owners.challenges.clear();
        if had_bindings {
            self.refresh_owner_relations();
        }
        self.schedule_owner_proof_maintenance();
    }

    pub(crate) fn maintain_window_owner_tracking(&mut self) {
        if self
            .xwm
            .as_ref()
            .is_some_and(|x| !x.lifecycle_tracking_trusted())
            && (!self.window_owners.bindings.is_empty()
                || !self.window_owners.challenges.is_empty()
                || self
                    .window_owners
                    .pending
                    .values()
                    .any(|p| p.stage.active()))
        {
            self.invalidate_window_owner_source();
        }
    }

    pub(super) fn schedule_owner_proof_maintenance(&mut self) {
        let next = self
            .window_owners
            .pending
            .values()
            .map(|p| {
                p.terminal_at
                    .map(|at| at + RESULT_TTL)
                    .unwrap_or(p.deadline)
            })
            .min();
        if self.window_owners.maintenance.as_ref().map(|(_, at)| *at) == next {
            return;
        }
        if let Some((token, _)) = self.window_owners.maintenance.take() {
            self.loop_handle.remove(token);
        }
        let Some(deadline) = next else {
            return;
        };
        match self
            .loop_handle
            .insert_source(Timer::from_deadline(deadline), |_, _, state| {
                state.window_owners.maintenance = None;
                state.window_owners.prune();
                state.schedule_owner_proof_maintenance();
                TimeoutAction::Drop
            }) {
            Ok(token) => self.window_owners.maintenance = Some((token, deadline)),
            Err(error) => {
                for p in self
                    .window_owners
                    .pending
                    .values_mut()
                    .filter(|p| p.stage.active())
                {
                    p.fail("window_owner_timer_unavailable", Instant::now());
                }
                tracing::warn!(%error, "owner proof expiry timer unavailable; pending proofs revoked");
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cancellation_and_timeout_are_sticky_against_late_frontiers() {
        for reason in ["cancelled", "window_retired", "window_owner_proof_expired"] {
            let mut stage = OwnerStage::Waiting;
            stage.complete(Err(reason));
            stage.complete(Ok(()));
            assert_eq!(stage, OwnerStage::Failed(reason));
            assert!(!stage.active());
        }
    }

    #[test]
    fn only_original_waiting_proof_can_become_ready_once() {
        let mut stage = OwnerStage::Waiting;
        stage.complete(Ok(()));
        assert_eq!(stage, OwnerStage::Ready);
        assert!(stage.active());
        stage.complete(Err("late_source_error"));
        assert_eq!(stage, OwnerStage::Ready);
        stage = OwnerStage::Bound;
        stage.complete(Ok(()));
        assert_eq!(stage, OwnerStage::Bound);
        assert!(!stage.active());
    }
}
