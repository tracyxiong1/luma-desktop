//! No filesystem I/O here. The worker's durable UUID uniqueness complements
//! monotonic, never-reissued plan/instance identities and bounded live records.
use super::*;

#[cfg(test)]
fn sequence_id(worker: u64, sequence: u64) -> String {
    format!("{worker:016x}{sequence:016x}")
}

fn sequence(value: &str, worker: u64) -> Result<u64, &'static str> {
    if value.len() != 32
        || !value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        || value[..16] != format!("{worker:016x}")
    {
        return Err("invalid_plan_sequence");
    }
    u64::from_str_radix(&value[16..], 16)
        .ok()
        .filter(|n| *n > 0)
        .ok_or("invalid_plan_sequence")
}
pub(super) struct Retirement {
    pub reply: Value,
    pub action: Option<(InputOrigin, String)>,
}
impl LaunchIntents {
    pub(super) fn retire_instance(
        &mut self,
        worker: u64,
        v: &Value,
    ) -> Result<Value, &'static str> {
        fields(
            v,
            &[
                "worker_generation",
                "instance_generation",
                "pid",
                "start_ticks",
            ],
        )?;
        let id = decimal(&v["instance_generation"])?;
        let pid = v["pid"]
            .as_i64()
            .and_then(|n| i32::try_from(n).ok())
            .filter(|n| *n > 0)
            .ok_or("invalid_process")?;
        let start = decimal(&v["start_ticks"])?;
        let Some(i) = self.instances.get_mut(&id) else {
            if id >= self.next_instance {
                return Err("instance_unavailable");
            }
            // Missing allocated IDs have already lost all numeric PID mappings.
            // Never acknowledge an old ID against another live registered PID.
            if self
                .instances
                .values()
                .any(|i| !i.retired && i.process.as_ref().is_some_and(|p| p.pid == pid))
            {
                return Err("launch_process_mismatch");
            }
            return Ok(json!({"retired_generation":id.to_string(),"already_retired":true}));
        };
        if i.worker != worker
            || i.process
                .as_ref()
                .is_none_or(|p| p.pid != pid || p.start != start)
        {
            return Err("launch_process_mismatch");
        }
        let already = i.retired;
        let exited_cleanly = i.exit_code == Some(0);
        i.retired = true;
        i.status = "exited".into();
        self.revoke_instance_foreground(id, exited_cleanly);
        self.gc_instances();
        Ok(json!({"retired_generation":id.to_string(),"already_retired":already}))
    }
    pub(super) fn claim_plan(&mut self, worker: u64, v: &Value) -> Result<Value, &'static str> {
        fields(v, &["worker_generation", "plan_id"])?;
        let plan = hex(&v["plan_id"], 32)?;
        let seq = sequence(&plan, worker)?;
        let p = self.plans.get(&plan).ok_or_else(|| {
            if self
                .worker
                .as_ref()
                .is_some_and(|w| w.generation == worker && seq <= w.plan_high_water)
            {
                "launch_plan_retired"
            } else {
                "launch_plan_unavailable"
            }
        })?;
        if p.target.worker != worker {
            return Err("worker_generation_mismatch");
        }
        let id = p.accepted.ok_or("launch_not_accepted")?;
        let l = self.launches.get_mut(&id).ok_or("launch_unavailable")?;
        let i = self
            .instances
            .get_mut(&l.instance)
            .filter(|i| !i.retired)
            .ok_or("instance_retired")?;
        let already = l.claim.is_some();
        let execution = if already {
            l.execution
        } else if i.process.is_some() {
            "existing"
        } else if i.claim.is_none() || i.claim == Some(id) {
            i.claim = Some(id);
            "spawn_once"
        } else {
            "reuse"
        };
        l.claim = Some(id);
        l.execution = execution;
        Ok(
            json!({"launch_id":id.to_string(),"claim_id":id.to_string(),"instance":i.name,
            "instance_generation":l.instance.to_string(),"execution_mode":execution,"already_claimed":already,"foreground_state":l.foreground}),
        )
    }
    pub(super) fn gc_instances(&mut self) {
        let referenced: HashSet<_> = self
            .plans
            .values()
            .map(|p| p.instance_generation)
            .chain(self.launches.values().map(|l| l.instance))
            .collect();
        self.instances.retain(|id, i| {
            referenced.contains(id)
                || i.process.is_some() && !i.retired
                || i.claim.is_some()
                    && !i.retired
                    && !matches!(i.status.as_str(), "exec_failed" | "exited")
        });
    }
    pub(super) fn prepare_plan(
        &mut self,
        worker: u64,
        v: &Value,
        birth_floor: u64,
    ) -> Result<Value, &'static str> {
        fields(
            v,
            &[
                "worker_generation",
                "plan_id",
                "plan_sequence",
                "shell_generation",
                "action_id",
                "instance",
                "desktop_id",
                "entry_fingerprint",
                "bus_entry_fingerprint",
                "exec_action_owner",
                "x11_startup_name",
                "mode",
                "trusted_existing_instance_generation",
                "content_source",
            ],
        )?;
        let target = LaunchTarget::parse(
            &json!({"plan_id":v["plan_id"],"worker_generation":v["worker_generation"],"instance":v["instance"],"desktop_id":v["desktop_id"]}),
        )?;
        let seq = decimal(&v["plan_sequence"])?;
        if target.worker != worker || sequence(&target.plan, worker)? != seq {
            return Err("invalid_plan_sequence");
        }
        let shell_generation = decimal(&v["shell_generation"])?;
        let action = hex(&v["action_id"], 32)?;
        let fingerprint = hex(&v["entry_fingerprint"], 64)?;
        let bus_entry_fingerprint = v
            .get("bus_entry_fingerprint")
            .map(|value| hex(value, 64))
            .transpose()?;
        let x11_startup_name = v
            .get("x11_startup_name")
            .map(|value| {
                let name = text(value, 256)?;
                if name.chars().any(char::is_control) {
                    return Err("invalid_launch_identity");
                }
                Ok(name)
            })
            .transpose()?;
        let instance_fingerprint = bus_entry_fingerprint.as_ref().unwrap_or(&fingerprint);
        let mode = text(&v["mode"], 16)?;
        let exec_action_owner = v.get("exec_action_owner").map(decimal).transpose()?;
        let content_source = v
            .get("content_source")
            .map(crate::content_input::ContentInput::parse)
            .transpose()?;
        if !["new", "starting", "existing"].contains(&mode.as_str()) {
            return Err("invalid_launch_mode");
        }
        if content_source.is_some() && mode != "new" && bus_entry_fingerprint.is_none()
            || bus_entry_fingerprint.is_some() && mode == "starting"
        {
            return Err("invalid_launch_mode");
        }
        let trusted = if mode == "existing" {
            Some(decimal(&v["trusted_existing_instance_generation"])?)
        } else {
            if v.get("trusted_existing_instance_generation").is_some() {
                return Err("invalid_launch_request");
            }
            None
        };
        if let Some(p) = self.plans.get(&target.plan) {
            if p.target != target
                || p.sequence != seq
                || p.shell_generation != shell_generation
                || p.action != action
                || p.fingerprint != fingerprint
                || p.bus_entry_fingerprint != bus_entry_fingerprint
                || p.exec_action_owner != exec_action_owner
                || p.x11_startup_name != x11_startup_name
                || p.mode != mode
                || p.content_source != content_source
                || trusted.is_some_and(|id| id != p.instance_generation)
            {
                return Err("launch_plan_conflict");
            }
            return Ok(
                json!({"prepared":true,"plan_id":p.target.plan,"plan_sequence":seq.to_string(),"instance_generation":p.instance_generation.to_string()}),
            );
        }
        let w = self
            .worker
            .as_ref()
            .filter(|w| w.generation == worker)
            .ok_or("worker_generation_mismatch")?;
        if exec_action_owner.is_some_and(|owner| {
            mode != "new"
                || bus_entry_fingerprint.is_some()
                || (content_source.is_some() && target.desktop != "org.luma.Chromium.desktop")
                || !self.live_exec_action_owner(owner, worker, &target.desktop)
        }) {
            return Err("exec_action_owner_unavailable");
        }
        if seq <= w.plan_high_water {
            return Err("launch_plan_retired");
        }
        // The same UUID cannot acquire two concurrently live plans either.
        // Retired UUIDs are rejected by the worker's committed unique index.
        if self.plans.values().any(|p| {
            p.target.worker == worker
                && p.shell_generation == shell_generation
                && p.action == action
        }) {
            return Err("action_id_conflict");
        }
        self.gc_instances();
        if self.plans.len() >= MAX_PLANS {
            return Err("launch_capacity");
        }
        let existing = self
            .instances
            .iter()
            .find(|(_, i)| i.worker == worker && i.name == target.instance)
            .map(|(id, _)| *id);
        let mut new_slot = None;
        let instance_generation = if let Some(id) = existing {
            let i = &self.instances[&id];
            if i.retired
                || i.desktop != target.desktop
                || !i.fingerprint.is_empty() && &i.fingerprint != instance_fingerprint
                || bus_entry_fingerprint.is_some()
                    && (mode != "existing" || i.bus_application.is_none() || i.process.is_none())
            {
                return Err("launch_instance_conflict");
            }
            if trusted.is_some_and(|generation| generation != id) {
                return Err("launch_instance_conflict");
            }
            id
        } else {
            if mode != "new" || self.instances.len() >= MAX_INSTANCES {
                return Err("launch_instance_unavailable");
            }
            let slot = sequence(&target.instance, worker)?;
            let w = self.worker.as_ref().unwrap();
            if slot <= w.slot_high_water {
                return Err("launch_instance_retired");
            }
            self.next_instance.checked_add(1).ok_or("launch_capacity")?;
            new_slot = Some(slot);
            self.next_instance
        };
        // All fallible validation precedes allocation and watermark advancement.
        if let Some(slot) = new_slot {
            self.next_instance += 1;
            self.instances.insert(
                instance_generation,
                Instance {
                    workspace: None,
                    name: target.instance.clone(),
                    desktop: target.desktop.clone(),
                    fingerprint: instance_fingerprint.clone(),
                    worker,
                    process: None,
                    bus_application: None,
                    children: Vec::new(),
                    birth_floor,
                    profile_window_slots: false,
                    document_window_profile: None,
                    restore_layout: false,
                    claim: None,
                    retired: false,
                    status: "prepared".into(),
                    exit_code: None,
                },
            );
            self.worker.as_mut().unwrap().slot_high_water = slot;
        }
        self.plans.insert(
            target.plan.clone(),
            Plan {
                content_source,
                target: target.clone(),
                fingerprint,
                bus_entry_fingerprint,
                exec_action_owner,
                x11_startup_name,
                mode,
                instance_generation,
                prepared: Instant::now(),
                accepted: None,
                sequence: seq,
                shell_generation,
                action,
            },
        );
        self.worker.as_mut().unwrap().plan_high_water = seq;
        Ok(
            json!({"prepared":true,"plan_id":target.plan,"plan_sequence":seq.to_string(),"instance_generation":instance_generation.to_string()}),
        )
    }
    pub(super) fn finish_plan(
        &mut self,
        worker: u64,
        v: &Value,
        can_retire: impl FnOnce(u64, InputOrigin, &str) -> bool,
    ) -> Result<Retirement, &'static str> {
        fields(
            v,
            &[
                "worker_generation",
                "plan_id",
                "plan_sequence",
                "execution_state",
                "launch_id",
            ],
        )?;
        let id = hex(&v["plan_id"], 32)?;
        let seq = decimal(&v["plan_sequence"])?;
        if sequence(&id, worker)? != seq {
            return Err("invalid_plan_sequence");
        }
        let state = text(&v["execution_state"], 32)?;
        if !["unaccepted", "executed", "exited", "exec_failed", "reused"].contains(&state.as_str())
        {
            return Err("invalid_launch_status");
        }
        let mut reply = json!({"plan_id":id,"plan_sequence":seq.to_string(),"retired":false,"already_retired":false,"state":"prepared"});
        let Some(p) = self.plans.get(&id) else {
            let w = self
                .worker
                .as_ref()
                .filter(|w| w.generation == worker)
                .ok_or("worker_generation_mismatch")?;
            if seq > w.plan_high_water {
                return Err("launch_plan_unavailable");
            }
            reply["retired"] = json!(true);
            reply["already_retired"] = json!(true);
            reply["state"] = json!("retired");
            return Ok(Retirement {
                reply,
                action: None,
            });
        };
        if p.sequence != seq || p.target.worker != worker {
            return Err("launch_plan_conflict");
        }
        let mut action = None;
        if let Some(lid) = p.accepted {
            let l = self.launches.get(&lid).ok_or("launch_unavailable")?;
            reply["launch_id"] = json!(lid.to_string());
            if let Some(value) = v.get("launch_id") {
                if decimal(value)? != lid {
                    return Err("launch_owner_mismatch");
                }
            }
            if l.claim.is_none() {
                reply["state"] = json!("accepted_unclaimed");
                return Ok(Retirement {
                    reply,
                    action: None,
                });
            }
            let i = self
                .instances
                .get(&l.instance)
                .ok_or("instance_unavailable")?;
            let execution_done = matches!(l.execution, "existing" | "reuse")
                || matches!(
                    i.status.as_str(),
                    "executed" | "running" | "adopted" | "exec_failed" | "exited"
                );
            if !execution_done {
                reply["state"] = json!("execution_pending");
                return Ok(Retirement {
                    reply,
                    action: None,
                });
            }
            if state == "unaccepted" {
                reply["state"] = json!("settled");
                return Ok(Retirement {
                    reply,
                    action: None,
                });
            }
            if state == "reused" && l.execution == "spawn_once" {
                return Err("invalid_launch_status");
            }
            if state == "exec_failed" && i.status != "exec_failed"
                || state == "exited" && !i.retired && i.status != "exited"
            {
                return Err("invalid_launch_status");
            }
            if matches!(l.foreground, "pending" | "claimed")
                || !can_retire(lid, l.origin, &l.action)
            {
                reply["state"] = json!("foreground_pending");
                return Ok(Retirement {
                    reply,
                    action: None,
                });
            }
            action = Some((l.origin, l.action.clone()));
        } else {
            if v.get("launch_id").is_some() {
                return Err("launch_owner_mismatch");
            }
            if state != "unaccepted" {
                return Err("launch_not_accepted");
            }
            if p.prepared.elapsed() < HOST_TTL {
                return Ok(Retirement {
                    reply,
                    action: None,
                });
            }
        }
        if let Some(lid) = p.accepted {
            self.launches.remove(&lid);
        }
        self.plans.remove(&id);
        self.gc_instances();
        reply["retired"] = json!(true);
        reply["state"] = json!("retired");
        Ok(Retirement { reply, action })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        remote_input::InputSource,
        shell_actions::{ActionState, ActivationAuthority},
        shell_identity::ShellRegistration,
    };
    fn ledger() -> LaunchIntents {
        LaunchIntents {
            worker: Some(Worker {
                peer: 7,
                pid: 42,
                generation: 1,
                incarnation: "unit".into(),
                plan_high_water: 0,
                slot_high_water: 0,
                adopted_names: HashSet::new(),
                portal_high_water: 0,
            }),
            ..Default::default()
        }
    }
    fn origin() -> InputOrigin {
        InputOrigin {
            source: InputSource::Native,
            shell: ShellRegistration {
                peer_id: 9,
                pid: 10,
                generation: 1,
            },
        }
    }
    fn packet(seq: u64, slot: u64) -> Value {
        json!({"command":"worker_prepare_plan","worker_generation":"1","plan_id":sequence_id(1,seq),"plan_sequence":seq.to_string(),
            "shell_generation":"1","action_id":format!("{seq:032x}"),"instance":sequence_id(1,slot),"desktop_id":"fixture.desktop","entry_fingerprint":"b".repeat(64),"mode":"new"})
    }
    fn accept(l: &mut LaunchIntents, v: &Value) -> (u64, ActivationAuthority) {
        let target = l.plans[&v["plan_id"].as_str().unwrap().to_owned()]
            .target
            .clone();
        l.check_plan_actor(&target, v["action_id"].as_str().unwrap(), origin())
            .unwrap();
        l.check_target(&target).unwrap();
        let action = v["action_id"].as_str().unwrap().to_owned();
        let now = Instant::now();
        let id = l.accept(target, action.clone(), origin(), now, 0, 1);
        (
            id,
            ActivationAuthority {
                origin: origin(),
                action_id: action,
                order: 0,
                started: now,
                choice: l.choice,
                launch_id: Some(id),
            },
        )
    }
    fn claim(v: &Value) -> Value {
        json!({"worker_generation":"1","plan_id":v["plan_id"]})
    }
    fn finish(v: &Value, id: Option<u64>, state: &str) -> Value {
        let mut x = json!({"worker_generation":"1","plan_id":v["plan_id"],"plan_sequence":v["plan_sequence"],"execution_state":state});
        if let Some(id) = id {
            x["launch_id"] = json!(id.to_string());
        }
        x
    }
    #[test]
    fn document_plan_source_cannot_be_removed_or_relabelled() {
        let mut l = ledger();
        let mut p = packet(1, 1);
        p["content_source"] =
            json!({"window":"1","instance_generation":"2","pid":123,"press":"3","release":"4"});
        l.prepare_plan(1, &p, 1).unwrap();
        let mut changed = p.clone();
        changed["content_source"]["window"] = json!("2");
        assert_eq!(
            l.prepare_plan(1, &changed, 1).unwrap_err(),
            "launch_plan_conflict"
        );
        changed = p.clone();
        changed.as_object_mut().unwrap().remove("content_source");
        assert_eq!(
            l.prepare_plan(1, &changed, 1).unwrap_err(),
            "launch_plan_conflict"
        );
        let mut newer = packet(2, 2);
        newer["content_source"] = p["content_source"].clone();
        newer["mode"] = json!("starting");
        assert_eq!(
            l.prepare_plan(1, &newer, 1).unwrap_err(),
            "invalid_launch_mode"
        );
        assert_eq!(l.worker.as_ref().unwrap().plan_high_water, 1);
    }
    #[test]
    fn document_plan_reuses_only_the_matching_registered_bus_instance() {
        let mut l = ledger();
        let mut first = packet(1, 1);
        first["desktop_id"] = json!("org.luma.Fixture.desktop");
        first["entry_fingerprint"] = json!("a".repeat(64));
        first["bus_entry_fingerprint"] = json!("b".repeat(64));
        l.prepare_plan(1, &first, 1).unwrap();
        assert_eq!(l.instances[&1].fingerprint, "b".repeat(64));
        let (id, _) = accept(&mut l, &first);
        assert_eq!(
            l.claim_plan(1, &claim(&first)).unwrap()["execution_mode"],
            "spawn_once"
        );

        let mut second = packet(2, 1);
        second["desktop_id"] = first["desktop_id"].clone();
        second["mode"] = json!("existing");
        second["trusted_existing_instance_generation"] = json!("1");
        second["entry_fingerprint"] = json!("c".repeat(64));
        second["bus_entry_fingerprint"] = first["bus_entry_fingerprint"].clone();
        second["content_source"] =
            json!({"window":"11","instance_generation":"7","pid":123,"press":"3","release":"4"});
        let instance = l.instances.get_mut(&1).unwrap();
        instance.process = Some(Process {
            pid: 321,
            start: 456,
            handle: 1,
        });
        assert_eq!(
            l.prepare_plan(1, &second, 1).unwrap_err(),
            "launch_instance_conflict"
        );

        l.instances.get_mut(&1).unwrap().bus_application =
            crate::gtk_shell::BusApplication::new("org.luma.Fixture".into(), ":1.23".into());
        let mut wrong = second.clone();
        wrong["bus_entry_fingerprint"] = json!("d".repeat(64));
        assert_eq!(
            l.prepare_plan(1, &wrong, 1).unwrap_err(),
            "launch_instance_conflict"
        );
        assert_eq!(
            l.prepare_plan(1, &second, 1).unwrap()["instance_generation"],
            "1"
        );
        assert_eq!(
            l.prepare_plan(1, &wrong, 1).unwrap_err(),
            "launch_plan_conflict"
        );
        let (second_id, _) = accept(&mut l, &second);
        assert_ne!(id, second_id);
        assert_eq!(
            l.claim_plan(1, &claim(&second)).unwrap()["execution_mode"],
            "existing"
        );
        assert_eq!(
            l.launches[&second_id]
                .content_source
                .as_ref()
                .unwrap()
                .public(),
            second["content_source"]
        );
        assert!(!l.consume_foreground(1, Some(origin())));
        assert_eq!(l.launches[&second_id].foreground, "pending");
        assert_eq!(
            l.complete_bus_invocation(1, second_id, id, true)
                .unwrap_err(),
            "launch_claim_mismatch"
        );
        assert_eq!(
            l.complete_bus_invocation(1, second_id, second_id, true)
                .unwrap(),
            1
        );
        assert!(l.consume_foreground(1, Some(origin())));
        assert!(!l.consume_foreground(1, Some(origin())));
    }
    #[test]
    fn a_thousand_shows_reclaim_history_without_losing_spawn_owner() {
        let mut l = ledger();
        let first = packet(1, 1);
        l.prepare_plan(1, &first, 1).unwrap();
        let (id, a) = accept(&mut l, &first);
        assert_eq!(
            l.claim_plan(1, &claim(&first)).unwrap()["execution_mode"],
            "spawn_once"
        );
        let i = l.instances.get_mut(&1).unwrap();
        i.process = Some(Process {
            pid: 123,
            start: 456,
            handle: 1,
        });
        i.status = "running".into();
        l.finish_foreground(&a, ActionState::Applied);
        assert!(l
            .finish_plan(1, &finish(&first, Some(id), "executed"), |_, _, _| true)
            .unwrap()
            .reply["retired"]
            .as_bool()
            .unwrap());
        assert!(!l.activation_valid(&a));
        for seq in 2..=1001 {
            let mut p = packet(seq, 1);
            p["mode"] = json!("existing");
            p["trusted_existing_instance_generation"] = json!("1");
            l.prepare_plan(1, &p, 1).unwrap();
            let (id, a) = accept(&mut l, &p);
            assert_eq!(
                l.claim_plan(1, &claim(&p)).unwrap()["execution_mode"],
                "existing"
            );
            l.finish_foreground(&a, ActionState::Applied);
            assert_eq!(
                l.finish_plan(1, &finish(&p, Some(id), "reused"), |_, _, _| true)
                    .unwrap()
                    .reply["retired"],
                true
            );
            assert!(l.plans.is_empty() && l.launches.is_empty());
            assert_eq!(l.instances[&1].workspace, Some(1));
            assert_eq!(l.instances.len(), 1);
            assert_eq!(l.instances[&1].claim, Some(1));
            assert!(!l.activation_valid(&a));
            assert!(l.claim_plan(1, &claim(&p)).is_err());
            assert_eq!(l.prepare_plan(1, &p, 1).unwrap_err(), "launch_plan_retired");
        }
    }
    #[test]
    fn oldest_unclaimed_plan_does_not_pin_later_completed_history() {
        let mut l = ledger();
        let first = packet(1, 1);
        l.prepare_plan(1, &first, 1).unwrap();
        let (old, _) = accept(&mut l, &first);
        for seq in 2..=1001 {
            let p = packet(seq, 2);
            l.prepare_plan(1, &p, 1).unwrap();
            let (id, a) = accept(&mut l, &p);
            l.claim_plan(1, &claim(&p)).unwrap();
            let instance = l.launches[&id].instance;
            let i = l.instances.get_mut(&instance).unwrap();
            i.process = Some(Process {
                pid: 222,
                start: 333,
                handle: 2,
            });
            i.status = "running".into();
            l.finish_foreground(&a, ActionState::Applied);
            l.finish_plan(1, &finish(&p, Some(id), "executed"), |_, _, _| true)
                .unwrap();
            assert_eq!(l.plans.len(), 1);
            assert_eq!(l.launches.len(), 1);
            assert_eq!(l.instances.len(), 2);
        }
        assert_eq!(
            l.finish_plan(1, &finish(&first, None, "unaccepted"), |_, _, _| true)
                .unwrap()
                .reply["state"],
            "accepted_unclaimed"
        );
        assert_eq!(l.plans[&sequence_id(1, 1)].accepted, Some(old));
    }
    #[test]
    fn five_hundred_exited_and_expired_instances_release_capacity() {
        let mut l = ledger();
        for seq in 1..=500 {
            let p = packet(seq, seq);
            l.prepare_plan(1, &p, 1).unwrap();
            let (id, a) = accept(&mut l, &p);
            l.claim_plan(1, &claim(&p)).unwrap();
            let instance = l.launches[&id].instance;
            let i = l.instances.get_mut(&instance).unwrap();
            i.process = Some(Process {
                pid: 123,
                start: seq,
                handle: seq,
            });
            i.status = "exited".into();
            l.finish_foreground(&a, ActionState::Cancelled);
            l.finish_plan(1, &finish(&p, Some(id), "exited"), |_, _, _| true)
                .unwrap();
            assert_eq!(l.instances.len(), 1, "status exited is not a retire ACK");
            let retired = json!({"worker_generation":"1","instance_generation":instance.to_string(),"pid":123,"start_ticks":seq.to_string()});
            l.retire_instance(1, &retired).unwrap();
            assert_eq!(
                l.retire_instance(1, &retired).unwrap()["already_retired"],
                true
            );
            assert!(l.instances.is_empty());
            assert_eq!(l.instance_for_pid(123, 1000), None);
        }
        for seq in 501..=1000 {
            let p = packet(seq, seq);
            l.prepare_plan(1, &p, 1).unwrap();
            l.plans.get_mut(&sequence_id(1, seq)).unwrap().prepared = Instant::now() - HOST_TTL;
            assert_eq!(
                l.finish_plan(1, &finish(&p, None, "unaccepted"), |_, _, _| true)
                    .unwrap()
                    .reply["retired"],
                true
            );
            assert!(l.instances.is_empty());
        }
        let mut reused = packet(1001, 1);
        assert_eq!(
            l.prepare_plan(1, &reused, 1).unwrap_err(),
            "launch_instance_retired"
        );
        reused["instance"] = json!(sequence_id(1, 1001));
        assert!(l.prepare_plan(1, &reused, 1).is_ok());
    }
    #[test]
    fn unknown_execution_and_claimed_foreground_are_not_reclaimed() {
        let mut l = ledger();
        let p = packet(1, 1);
        l.prepare_plan(1, &p, 1).unwrap();
        let (id, a) = accept(&mut l, &p);
        assert_eq!(
            l.finish_plan(1, &finish(&p, Some(id), "executed"), |_, _, _| true)
                .unwrap()
                .reply["state"],
            "accepted_unclaimed"
        );
        l.claim_plan(1, &claim(&p)).unwrap();
        assert_eq!(
            l.finish_plan(1, &finish(&p, Some(id), "executed"), |_, _, _| true)
                .unwrap()
                .reply["state"],
            "execution_pending"
        );
        l.instances.get_mut(&1).unwrap().status = "exec_failed".into();
        l.launches.get_mut(&id).unwrap().foreground = "claimed";
        assert_eq!(
            l.finish_plan(1, &finish(&p, Some(id), "exec_failed"), |_, _, _| true)
                .unwrap()
                .reply["state"],
            "foreground_pending"
        );
        l.finish_foreground(&a, ActionState::Cancelled);
        assert_eq!(
            l.finish_plan(1, &finish(&p, Some(id), "exec_failed"), |_, _, _| false)
                .unwrap()
                .reply["state"],
            "foreground_pending"
        );
        assert_eq!(
            l.finish_plan(1, &finish(&p, Some(id), "exec_failed"), |_, _, _| true)
                .unwrap()
                .reply["retired"],
            true
        );
        assert!(!l.activation_valid(&a));
    }
    #[test]
    fn repeated_claim_does_not_turn_unknown_spawn_into_completed_reuse() {
        let mut l = ledger();
        let p = packet(1, 1);
        l.prepare_plan(1, &p, 1).unwrap();
        let (id, a) = accept(&mut l, &p);
        let first = l.claim_plan(1, &claim(&p)).unwrap();
        assert_eq!(first["execution_mode"], "spawn_once");
        l.instances.get_mut(&1).unwrap().process = Some(Process {
            pid: 123,
            start: 456,
            handle: 1,
        });
        l.finish_foreground(&a, ActionState::Cancelled);
        let again = l.claim_plan(1, &claim(&p)).unwrap();
        assert_eq!(again["already_claimed"], true);
        assert_eq!(again["execution_mode"], "spawn_once");
        assert_eq!(
            l.finish_plan(1, &finish(&p, Some(id), "executed"), |_, _, _| true)
                .unwrap()
                .reply["state"],
            "execution_pending"
        );
    }
    #[test]
    fn immutable_actor_sequence_and_validation_failures_do_not_advance_watermarks() {
        let mut l = ledger();
        let mut p = packet(1, 1);
        p["entry_fingerprint"] = json!("bad");
        assert!(l.prepare_plan(1, &p, 1).is_err());
        assert_eq!(l.worker.as_ref().unwrap().plan_high_water, 0);
        assert!(l.instances.is_empty());
        p = packet(1, 1);
        l.prepare_plan(1, &p, 1).unwrap();
        let target = l.plans[&sequence_id(1, 1)].target.clone();
        assert!(l
            .check_plan_actor(&target, "a".repeat(32).as_str(), origin())
            .is_err());
        let mut other = origin();
        other.shell.generation = 2;
        assert!(l
            .check_plan_actor(&target, p["action_id"].as_str().unwrap(), other)
            .is_err());
        let mut changed = p.clone();
        changed["shell_generation"] = json!("2");
        assert_eq!(
            l.prepare_plan(1, &changed, 1).unwrap_err(),
            "launch_plan_conflict"
        );
        let newer = packet(u64::MAX, 2);
        l.prepare_plan(1, &newer, 1).unwrap();
        assert!(
            l.prepare_plan(1, &p, 1).is_ok(),
            "old live exception remains valid below high water"
        );
        assert_eq!(
            l.prepare_plan(1, &packet(2, 3), 1).unwrap_err(),
            "launch_plan_retired"
        );
    }
}
