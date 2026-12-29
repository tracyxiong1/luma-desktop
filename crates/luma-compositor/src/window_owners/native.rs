//! Native window admission is scoped to the original Wayland connection.
use super::{decimal, fields, Luma, MAX_OWNERS};
use serde_json::{json, Value};
use smithay::utils::IsAlive;

#[derive(Clone, PartialEq, Eq)]
pub(super) struct NativeOwner {
    pub id: u64,
    pub worker: u64,
    pub client: u64,
    pub pid: i32,
    pub start: u64,
    pub process: u64,
}

impl Luma {
    pub(crate) fn native_owner_binding(
        &self,
        window: &smithay::desktop::Window,
        worker: u64,
    ) -> Option<u64> {
        self.window_owners
            .native_bindings
            .get(window)
            .filter(|owner| owner.worker == worker)
            .map(|owner| owner.id)
    }

    pub(crate) fn native_window_owner_command(
        &mut self,
        peer: u64,
        pid: i32,
        v: &Value,
    ) -> Result<Value, &'static str> {
        let worker = self.authorize_launch_worker(peer, pid, v)?;
        let id = decimal(&v["window"])?;
        let window = self
            .window_ids
            .iter()
            .find(|(_, n)| **n == id)
            .map(|(w, _)| w.clone());
        if v["command"] == "worker_retire_native_window_owner" {
            fields(v, &["window", "client_generation", "owner_binding"])?;
            let binding = decimal(&v["owner_binding"])?;
            let client = decimal(&v["client_generation"])?;
            let Some(window) = window else {
                return Ok(json!({"retired":false}));
            };
            let Some(old) = self.window_owners.native_bindings.get(&window) else {
                return Ok(json!({"retired":false}));
            };
            if old.id != binding || old.client != client || old.worker != worker {
                return Err("native_owner_mismatch");
            }
            self.window_owners.native_bindings.remove(&window);
            self.enforce_workspace_admission();
            return Ok(json!({"retired":true}));
        }
        fields(
            v,
            &[
                "window",
                "client_generation",
                "pid",
                "start_ticks",
                "process_handle_generation",
            ],
        )?;
        let window = window
            .filter(|w| w.alive() && w.x11_surface().is_none() && !self.is_shell(w))
            .ok_or("window_unavailable")?;
        let client = decimal(&v["client_generation"])?;
        let process_pid = v["pid"]
            .as_i64()
            .and_then(|p| i32::try_from(p).ok())
            .filter(|p| *p > 0)
            .ok_or("invalid_owner_identity")?;
        if self.window_pid(&window) != Some(process_pid)
            || self.launch_window_client_generation(&window) != Some(client)
        {
            return Err("native_owner_mismatch");
        }
        let mut owner = NativeOwner {
            id: 0,
            worker,
            client,
            pid: process_pid,
            start: decimal(&v["start_ticks"])?,
            process: decimal(&v["process_handle_generation"])?,
        };
        if let Some(old) = self.window_owners.native_bindings.get(&window) {
            owner.id = old.id;
            return if old == &owner {
                Ok(json!({"owner_binding":old.id.to_string()}))
            } else {
                Err("native_owner_conflict")
            };
        }
        if self.window_owners.native_bindings.len() >= MAX_OWNERS {
            return Err("native_owner_capacity");
        }
        owner.id = self.window_owners.next_binding;
        self.window_owners.next_binding =
            owner.id.checked_add(1).ok_or("window_owner_exhausted")?;
        let binding = owner.id;
        self.window_owners.worker_peer = Some(peer);
        self.window_owners
            .native_bindings
            .insert(window.clone(), owner);
        self.refresh_window_parent(&window);
        self.resolve_launch_owner_workspace(
            &window,
            worker,
            process_pid,
            decimal(&v["start_ticks"])?,
        );
        self.enforce_workspace_admission();
        // A transient can map before its window owner is verified. Once it
        // becomes eligible to block its parent, reconcile the active chain.
        self.enforce_modal_focus();
        self.resume_mapped_window_focus(&window);
        Ok(json!({"owner_binding":binding.to_string()}))
    }
}
