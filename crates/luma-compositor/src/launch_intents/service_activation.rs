//! A short-lived Exec client may forward its launch token to its GTK service.
//! This verifies an explicit activation, never a process or lifetime binding.
use super::{bus_application, decimal, fields, BusApplication, Luma, Value, Window};
use serde_json::json;

pub(super) struct ServiceRequest {
    window: u64,
    application: BusApplication,
}

impl ServiceRequest {
    pub(super) fn snapshot(&self, id: u64) -> Value {
        json!({"launch_id":id.to_string(),"window":self.window.to_string(),"application":self.application})
    }
}

impl Luma {
    pub(super) fn reserve_service_activation(&mut self, id: u64, window: &Window) -> bool {
        let launch = &self.launch_intents.launches[&id];
        let instance = &self.launch_intents.instances[&launch.instance];
        let wid = self.window_ids[window];
        if launch.execution != "spawn_once"
            || launch.exec_action_owner.is_some()
            || launch.activation_window.is_some()
            || launch
                .activation_window_floor
                .is_none_or(|floor| wid < floor)
            || launch.bus_invocation_pending
            || instance.bus_application.is_some()
            || instance.process.is_none()
            || instance.retired
            || self.window_store.parent(window).is_some()
        {
            return false;
        }
        let Some(application) = Self::gtk_application(window)
            .filter(|app| launch.target.desktop.strip_suffix(".desktop") == Some(app.id.as_str()))
        else {
            return false;
        };
        // Consume the token before the CLI exits. Neither the app ID nor
        // the service name can confer focus without the worker's bus proof.
        let launch = self.launch_intents.launches.get_mut(&id).unwrap();
        launch.activation_window = Some(window.clone());
        launch.service_request = Some(Box::new(ServiceRequest {
            window: wid,
            application,
        }));
        true
    }

    pub(super) fn confirm_service_activation(
        &mut self,
        worker: u64,
        v: &Value,
    ) -> Result<Value, &'static str> {
        fields(
            v,
            &[
                "worker_generation",
                "launch_id",
                "window",
                "owner_binding",
                "bus_app_id",
                "bus_owner",
            ],
        )?;
        let id = decimal(&v["launch_id"])?;
        if !self.launch_token_current(id) {
            return Err("launch_activation_expired");
        }
        let launch = &self.launch_intents.launches[&id];
        let request = launch
            .service_request
            .as_ref()
            .ok_or("service_activation_unavailable")?;
        let window = launch
            .activation_window
            .as_ref()
            .ok_or("window_unavailable")?
            .clone();
        if request.window != decimal(&v["window"])?
            || self.window_ids.get(&window) != Some(&request.window)
            || self.native_owner_binding(&window, worker) != Some(decimal(&v["owner_binding"])?)
            || bus_application(v)?.as_ref() != Some(&request.application)
            || Self::gtk_application(&window).as_ref() != Some(&request.application)
            || self.launch_window_instance(&window).is_some()
            || self.window_store.parent(&window).is_some()
            || launch.workspace != self.workspaces.active
            || !self.on_current_workspace(&window)
            || !self.popup_return_target_valid(&window)
        {
            return Err("service_activation_mismatch");
        }
        let authority = self
            .claim_forwarded_activation(id)
            .ok_or("launch_activation_expired")?;
        let state = self.activate_with_authority(&window, Some(authority.clone()));
        self.finish_shell_action(&authority, state);
        Ok(json!({"launch_id":id.to_string()}))
    }
}
