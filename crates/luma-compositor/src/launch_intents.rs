//! Trusted launch execution and one-use foreground grants. Metadata is not authority.
//! All process inspection and XRes I/O is performed by the pinned session worker.
use std::{
    collections::{HashMap, HashSet},
    time::Instant,
};

mod capacity;
mod service_activation;
mod startup_focus;
mod x11_startup;

use serde_json::{json, Value};
use smithay::{
    desktop::Window, reexports::wayland_server::Resource, utils::IsAlive,
    wayland::seat::WaylandFocus, xwayland::xwm::WmWindowType,
};

use crate::{
    gtk_shell::BusApplication, shell_actions::ActivationAuthority, shell_gestures::HOST_TTL,
    shell_input::InputOrigin, Luma,
};

const MAX_PLANS: usize = 256;
const MAX_INSTANCES: usize = 128;
const MAX_LAUNCHES: usize = 256;

pub(crate) fn decimal(v: &Value) -> Result<u64, &'static str> {
    let s = v.as_str().ok_or("invalid_launch_identity")?;
    if s.is_empty() || s.len() > 20 || s.starts_with('0') || !s.bytes().all(|b| b.is_ascii_digit())
    {
        return Err("invalid_launch_identity");
    }
    s.parse().map_err(|_| "invalid_launch_identity")
}
fn text(v: &Value, max: usize) -> Result<String, &'static str> {
    v.as_str()
        .filter(|s| !s.is_empty() && s.len() <= max && !s.contains('\0'))
        .map(str::to_owned)
        .ok_or("invalid_launch_identity")
}
fn bus_application(v: &Value) -> Result<Option<BusApplication>, &'static str> {
    match (v.get("bus_app_id"), v.get("bus_owner")) {
        (None, None) => Ok(None),
        (Some(id), Some(owner)) => BusApplication::new(text(id, 248)?, text(owner, 255)?)
            .map(Some)
            .ok_or("invalid_launch_identity"),
        _ => Err("invalid_launch_identity"),
    }
}
fn hex(v: &Value, n: usize) -> Result<String, &'static str> {
    let s = text(v, n)?;
    if s.len() != n
        || !s
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err("invalid_launch_identity");
    }
    Ok(s)
}
fn fields(v: &Value, names: &[&str]) -> Result<(), &'static str> {
    if v.as_object()
        .ok_or("invalid_launch_request")?
        .keys()
        .any(|k| !["command", "id", "epoch"].contains(&k.as_str()) && !names.contains(&k.as_str()))
    {
        return Err("invalid_launch_request");
    }
    Ok(())
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct LaunchTarget {
    pub plan: String,
    pub worker: u64,
    pub instance: String,
    pub desktop: String,
}
impl LaunchTarget {
    pub(crate) fn parse(v: &Value) -> Result<Self, &'static str> {
        if v.as_object()
            .ok_or("invalid_launch_request")?
            .keys()
            .any(|k| {
                ![
                    "type",
                    "plan_id",
                    "worker_generation",
                    "instance",
                    "desktop_id",
                ]
                .contains(&k.as_str())
            })
        {
            return Err("invalid_launch_request");
        }
        Ok(Self {
            plan: hex(&v["plan_id"], 32)?,
            worker: decimal(&v["worker_generation"])?,
            instance: text(&v["instance"], 128)?,
            desktop: text(&v["desktop_id"], 512)?,
        })
    }
}
struct Worker {
    peer: u64,
    pid: i32,
    generation: u64,
    incarnation: String,
    plan_high_water: u64,
    slot_high_water: u64,
    portal_high_water: u64,
    adopted_names: HashSet<String>,
}
struct Plan {
    target: LaunchTarget,
    fingerprint: String,
    bus_entry_fingerprint: Option<String>,
    exec_action_owner: Option<u64>,
    x11_startup_name: Option<String>,
    mode: String,
    instance_generation: u64,
    prepared: Instant,
    accepted: Option<u64>,
    sequence: u64,
    shell_generation: u64,
    action: String,
    content_source: Option<crate::content_input::ContentInput>,
}
#[derive(Clone, PartialEq, Eq)]
struct Process {
    pid: i32,
    start: u64,
    handle: u64,
}
#[derive(PartialEq, Eq)]
struct DocumentWindowProfile {
    fingerprint: String,
    app_ids: Vec<String>,
}

impl DocumentWindowProfile {
    fn parse(value: &Value) -> Result<Self, &'static str> {
        if value.as_object().is_none_or(|object| object.len() != 2) {
            return Err("invalid_document_placement");
        }
        let fingerprint = hex(&value["fingerprint"], 64)?;
        let app_ids = value["app_ids"]
            .as_array()
            .filter(|ids| (1..=8).contains(&ids.len()))
            .ok_or("invalid_document_placement")?
            .iter()
            .map(|id| text(id, 512))
            .collect::<Result<_, _>>()?;
        Ok(Self {
            fingerprint,
            app_ids,
        })
    }
}

struct Instance {
    workspace: Option<u64>,
    name: String,
    desktop: String,
    fingerprint: String,
    worker: u64,
    process: Option<Process>,
    bus_application: Option<BusApplication>,
    profile_window_slots: bool,
    document_window_profile: Option<DocumentWindowProfile>,
    restore_layout: bool,
    children: Vec<Process>,
    birth_floor: u64,
    claim: Option<u64>,
    retired: bool,
    status: String,
    exit_code: Option<i32>,
}

impl Instance {
    fn accepts_direct_focus(&self) -> bool {
        !self.retired && !matches!(self.status.as_str(), "exec_failed" | "exited")
    }
}

struct Launch {
    workspace: u64,
    target: LaunchTarget,
    instance: u64,
    action: String,
    origin: InputOrigin,
    choice: u64,
    order: u64,
    started: Instant,
    foreground: &'static str,
    claim: Option<u64>,
    execution: &'static str,
    content_source: Option<crate::content_input::ContentInput>,
    bus_invocation_pending: bool,
    activation_window: Option<Window>,
    service_request: Option<Box<service_activation::ServiceRequest>>,
    exec_action_owner: Option<u64>,
    activation_window_floor: Option<u64>,
}
struct WindowChallenge {
    id: u64,
    worker: u64,
    xwayland: u64,
    issued: Instant,
}

// Unlike an ordinary portal open, "Show in Files" is a foreground choice
// from the current viewer. It belongs only to the one worker-registered
// Files instance created for that upload, never to a pre-existing window.
struct InboxReveal {
    authority: ActivationAuthority,
    lock_generation: u64,
    workspace: u64,
    instance: Option<u64>,
    claimed: bool,
}

pub struct LaunchIntents {
    startup_focus: Option<startup_focus::StartupFocus>,
    inbox_reveal: Option<InboxReveal>,
    expected_pid: Option<i32>,
    capability: Option<String>,
    worker: Option<Worker>,
    next_worker: u64,
    next_instance: u64,
    next_launch: u64,
    pub(crate) choice: u64,
    plans: HashMap<String, Plan>,
    instances: HashMap<u64, Instance>,
    launches: HashMap<u64, Launch>,
    x11_startups: HashMap<u64, x11_startup::Sequence>,
    windows: HashMap<Window, u64>,
    challenges: HashMap<Window, WindowChallenge>,
    next_challenge: u64,
}
impl Default for LaunchIntents {
    fn default() -> Self {
        Self {
            startup_focus: None,
            inbox_reveal: None,
            expected_pid: std::env::var("LUMA_APPLICATION_WORKER_PID")
                .ok()
                .and_then(|s| s.parse().ok()),
            capability: std::env::var("LUMA_APPLICATION_WORKER_CAPABILITY")
                .ok()
                .filter(|s| s.len() >= 32),
            worker: None,
            next_worker: 1,
            next_instance: 1,
            next_launch: 1,
            choice: 0,
            plans: HashMap::new(),
            instances: HashMap::new(),
            launches: HashMap::new(),
            x11_startups: HashMap::new(),
            windows: HashMap::new(),
            challenges: HashMap::new(),
            next_challenge: 1,
        }
    }
}
impl LaunchIntents {
    pub(crate) fn revoke_foreground(&mut self) {
        self.startup_focus = None;
        self.inbox_reveal = None;
        for launch in self.launches.values_mut() {
            if matches!(launch.foreground, "pending" | "claimed") {
                launch.foreground = "revoked";
            }
        }
    }
    pub(crate) fn note_choice(&mut self) {
        self.revoke_foreground();
        self.choice = self.choice.saturating_add(1);
    }
    pub(crate) fn peer_closed(&mut self, peer: u64) {
        if self.worker.as_ref().is_some_and(|w| w.peer == peer) {
            self.worker = None;
            self.revoke_foreground();
            self.plans.retain(|_, p| p.accepted.is_some());
        }
    }
    fn worker(&self, peer: u64, pid: i32, v: &Value) -> Result<u64, &'static str> {
        let w = self
            .worker
            .as_ref()
            .filter(|w| w.peer == peer && w.pid == pid)
            .ok_or("worker_peer_mismatch")?;
        if decimal(&v["worker_generation"])? != w.generation {
            return Err("worker_generation_mismatch");
        }
        Ok(w.generation)
    }
    pub(crate) fn check_target(&self, target: &LaunchTarget) -> Result<(), &'static str> {
        let w = self.worker.as_ref().ok_or("worker_unavailable")?;
        let p = self
            .plans
            .get(&target.plan)
            .filter(|p| p.target == *target)
            .ok_or("launch_plan_mismatch")?;
        if w.generation != target.worker || p.prepared.elapsed() >= HOST_TTL && p.accepted.is_none()
        {
            return Err("launch_plan_expired");
        }
        if p.accepted.is_some() {
            return Err("launch_plan_accepted");
        }
        if self
            .instances
            .get(&p.instance_generation)
            .is_none_or(|i| i.retired)
        {
            return Err("instance_retired");
        }
        if self.launches.len() >= MAX_LAUNCHES
            || self.choice == u64::MAX
            || self.next_launch == u64::MAX
        {
            return Err("launch_capacity");
        }
        Ok(())
    }
    pub(crate) fn check_action_identity(
        &self,
        action: &str,
        origin: InputOrigin,
    ) -> Result<(), &'static str> {
        if self
            .launches
            .values()
            .any(|l| l.origin.shell == origin.shell && l.action == action)
        {
            Err("action_id_conflict")
        } else {
            Ok(())
        }
    }
    // Called after all validation and input consumption. This cannot fail.
    pub(crate) fn accept(
        &mut self,
        target: LaunchTarget,
        action: String,
        origin: InputOrigin,
        started: Instant,
        order: u64,
        workspace: u64,
    ) -> u64 {
        self.note_choice();
        let id = self.next_launch;
        self.next_launch += 1;
        let plan = self.plans.get_mut(&target.plan).expect("validated plan");
        plan.accepted = Some(id);
        self.instances
            .get_mut(&plan.instance_generation)
            .expect("validated instance")
            .workspace = Some(workspace);
        self.launches.insert(
            id,
            Launch {
                content_source: plan.content_source.clone(),
                bus_invocation_pending: plan.bus_entry_fingerprint.is_some(),
                activation_window: None,
                exec_action_owner: plan.exec_action_owner,
                activation_window_floor: None,
                service_request: None,
                workspace,
                target,
                instance: plan.instance_generation,
                action,
                origin,
                choice: self.choice,
                order,
                started,
                foreground: "pending",
                claim: None,
                execution: "unclaimed",
            },
        );
        id
    }
    pub(crate) fn action_reply(&self, action: &str, origin: InputOrigin, reply: &mut Value) {
        if let Some((id, l)) = self
            .launches
            .iter()
            .find(|(_, l)| l.action == action && l.origin == origin)
        {
            reply["launch_id"] = json!(id.to_string());
            reply["plan_id"] = json!(l.target.plan);
            reply["worker_generation"] = json!(l.target.worker.to_string());
            reply["instance"] = json!(l.target.instance);
            reply["desktop_id"] = json!(l.target.desktop);
            reply["foreground_state"] = json!(l.foreground);
            if let Some(source) = &l.content_source {
                reply["content_source"] = source.public();
            }
        }
    }
    fn owner_is_managed(&self, worker: u64, pid: i32, start: u64) -> bool {
        self.instances.values().any(|instance| {
            instance.worker == worker
                && instance.bus_application.is_none()
                && instance
                    .process
                    .iter()
                    .chain(instance.children.iter())
                    .any(|process| process.pid == pid && process.start == start)
        })
    }
    fn owner_instance(&self, worker: u64, pid: i32, start: u64) -> Option<(u64, Option<u64>)> {
        let mut matches = self.instances.iter().filter(|(_, instance)| {
            instance.worker == worker
                && !instance.retired
                && instance.bus_application.is_none()
                && instance
                    .process
                    .iter()
                    .chain(instance.children.iter())
                    .any(|process| process.pid == pid && process.start == start)
        });
        let (id, instance) = matches.next()?;
        // Ambiguous ownership still needs the original explicit worker bind.
        matches
            .next()
            .is_none()
            .then_some((*id, instance.workspace))
    }
    fn owner_matches_instance(&self, id: u64, worker: u64, pid: i32, start: u64) -> bool {
        self.instances.get(&id).is_some_and(|instance| {
            instance.worker == worker
                && !instance.retired
                && instance
                    .process
                    .iter()
                    .chain(instance.children.iter())
                    .any(|process| process.pid == pid && process.start == start)
        })
    }
    pub(crate) fn instance_for_pid(&self, pid: i32, birth: u64) -> Option<u64> {
        self.instances
            .iter()
            .find(|(_, i)| {
                !i.retired
                    && i.bus_application.is_none()
                    && birth >= i.birth_floor
                    && i.process.as_ref().is_some_and(|p| p.pid == pid)
            })
            .map(|(id, _)| *id)
    }
    fn valid_foreground(l: &Launch, origin: Option<InputOrigin>, choice: u64) -> bool {
        !l.bus_invocation_pending && Self::token_foreground(l, origin, choice)
    }
    fn live_exec_action_owner(&self, id: u64, worker: u64, desktop: &str) -> bool {
        self.instances.get(&id).is_some_and(|instance| {
            instance.worker == worker
                && instance.desktop == desktop
                && instance.bus_application.is_none()
                && instance.process.is_some()
                && instance.accepts_direct_focus()
        })
    }

    fn finish_instance_foreground(&mut self, id: u64) {
        let instance = &self.instances[&id];
        for launch in self.launches.values_mut().filter(|launch| {
            launch.instance == id && matches!(launch.foreground, "pending" | "claimed")
        }) {
            // Clean exit can arrive before the service's Wayland request.
            // Retain only the original token, never first-map focus.
            if instance.exit_code != Some(0)
                || (launch.exec_action_owner.is_none() && !launch.can_finish_service(instance))
            {
                launch.foreground = "revoked";
            }
        }
    }
    fn token_foreground(l: &Launch, origin: Option<InputOrigin>, choice: u64) -> bool {
        l.foreground == "pending"
            && origin == Some(l.origin)
            && l.choice == choice
            && l.started.elapsed() < HOST_TTL
    }
    fn consume_foreground(&mut self, instance: u64, origin: Option<InputOrigin>) -> bool {
        if !self
            .instances
            .get(&instance)
            .is_some_and(Instance::accepts_direct_focus)
        {
            return false;
        }
        let choice = self.choice;
        let mut granted = false;
        for l in self.launches.values_mut().filter(|l| {
            l.instance == instance && l.foreground == "pending" && !l.bus_invocation_pending
        }) {
            if Self::valid_foreground(l, origin, choice) {
                l.foreground = "claimed";
                granted = true;
            } else {
                l.foreground = "revoked";
            }
        }
        granted
    }
    pub(crate) fn activation_valid(
        &self,
        authority: &crate::shell_actions::ActivationAuthority,
    ) -> bool {
        let Some(id) = authority.launch_id else {
            return true;
        };
        self.launches.get(&id).is_some_and(|l| {
            l.origin == authority.origin
                && l.action == authority.action_id
                && l.choice == authority.choice
                && !l.bus_invocation_pending
                && matches!(l.foreground, "pending" | "claimed")
        })
    }
    fn complete_bus_invocation(
        &mut self,
        worker: u64,
        launch: u64,
        claim: u64,
        succeeded: bool,
    ) -> Result<u64, &'static str> {
        let l = self
            .launches
            .get_mut(&launch)
            .filter(|l| l.target.worker == worker && l.claim == Some(claim))
            .ok_or("launch_claim_mismatch")?;
        if !self
            .plans
            .get(&l.target.plan)
            .is_some_and(|p| p.bus_entry_fingerprint.is_some())
            || succeeded
                && !self.instances.get(&l.instance).is_some_and(|i| {
                    !i.retired && i.process.is_some() && i.bus_application.is_some()
                })
        {
            return Err("invalid_launch_request");
        }
        if !succeeded {
            if !l.bus_invocation_pending {
                return Err("bus_invocation_finished");
            }
            if l.foreground == "pending" {
                l.foreground = "revoked";
            }
        }
        l.bus_invocation_pending = false;
        Ok(l.instance)
    }
    pub(crate) fn finish_foreground(
        &mut self,
        authority: &crate::shell_actions::ActivationAuthority,
        state: crate::shell_actions::ActionState,
    ) {
        use crate::shell_actions::ActionState;
        let Some(id) = authority.launch_id else {
            return;
        };
        if let Some(l) = self
            .launches
            .get_mut(&id)
            .filter(|l| l.origin == authority.origin && l.action == authority.action_id)
        {
            l.foreground = match state {
                ActionState::Applied => "consumed",
                // A submitted window configure is not a foreground claim.
                ActionState::Deferred | ActionState::Submitted => l.foreground,
                ActionState::Failed => "failed",
                ActionState::Cancelled => "revoked",
            };
        }
    }
    pub(crate) fn check_plan_actor(
        &self,
        target: &LaunchTarget,
        action: &str,
        origin: InputOrigin,
    ) -> Result<(), &'static str> {
        let p = self.plans.get(&target.plan).ok_or("launch_plan_retired")?;
        if p.target != *target
            || p.action != action
            || p.shell_generation != origin.shell.generation
        {
            return Err("launch_plan_actor_mismatch");
        }
        self.check_action_identity(action, origin)
    }
    pub(crate) fn revoked_actions(&self) -> Vec<(InputOrigin, String)> {
        self.launches
            .values()
            .filter(|l| l.foreground == "revoked")
            .map(|l| (l.origin, l.action.clone()))
            .collect()
    }
    pub(crate) fn prune_windows(&mut self) {
        self.windows.retain(|w, _| w.alive());
        self.challenges
            .retain(|w, c| w.alive() && c.issued.elapsed() < std::time::Duration::from_secs(2));
    }
    pub(crate) fn snapshot(&self) -> Value {
        let mut ids: Vec<_> = self.launches.keys().copied().collect();
        ids.sort_unstable();
        let recent:Vec<_>=ids.into_iter().rev().take(8).map(|id| {
            let l=&self.launches[&id];
            json!({"launch_id":id.to_string(),"plan_id":l.target.plan,"action_id":l.action,
                "instance_generation":l.instance.to_string(),"worker_generation":l.target.worker.to_string(),
                "foreground_state":l.foreground,"workspace":l.workspace.to_string(),"focus_choice_generation":l.choice.to_string(),
                "source":l.origin.source,"shell_generation":l.origin.shell.generation.to_string(),
                "execution_state":self.instances.get(&l.instance).map(|i|i.status.as_str()),
                "content_source":l.content_source.as_ref().map(|source|source.public())})
        }).collect();
        // Outstanding ownership checks must not depend on the truncated
        // recent-history diagnostic. Only the latest foreground choice is live.
        let mut pending = 0;
        let mut service = None;
        for (id, launch) in &self.launches {
            if matches!(launch.foreground, "pending" | "claimed") {
                pending += 1;
                if let Some(request) = &launch.service_request {
                    if launch.foreground == "pending" && launch.started.elapsed() < HOST_TTL {
                        service = Some(request.snapshot(*id));
                    }
                }
            }
        }
        let mut snapshot = json!({"worker_generation":self.worker.as_ref().map(|w| w.generation.to_string()),
            "issued_plan_high_water":self.worker.as_ref().map(|w|w.plan_high_water.to_string()),
            "issued_slot_high_water":self.worker.as_ref().map(|w|w.slot_high_water.to_string()),
            "total_accepted":(self.next_launch-1).to_string(),
            "focus_choice_generation":self.choice.to_string(), "prepared":self.plans.len(),
            "instances":self.instances.len(), "accepted":self.launches.len(),
            "pending_foreground":pending,
            "trusted_windows":self.windows.len(), "recent":recent, "limits":{"plans":MAX_PLANS,"instances":MAX_INSTANCES,"launches":MAX_LAUNCHES}});
        if let Some(request) = service {
            snapshot["service_activation"] = request;
        }
        snapshot
    }
}

impl Luma {
    fn trusted_root_instance(&self, window: &Window) -> Option<&Instance> {
        let instance = self.launch_window_instance(window)?;
        let instance = self.launch_intents.instances.get(&instance)?;
        let worker = self.launch_intents.worker.as_ref()?;
        (!instance.retired
            && instance.worker == worker.generation
            && self.window_pid(window) == Some(instance.process.as_ref()?.pid))
        .then_some(instance)
    }

    pub(crate) fn trusted_root_desktop(&self, window: &Window) -> Option<&str> {
        Some(self.trusted_root_instance(window)?.desktop.as_str())
    }

    pub(crate) fn document_window_key(&self, window: &Window, app_id: &str) -> Option<[u8; 64]> {
        let profile = self
            .trusted_root_instance(window)?
            .document_window_profile
            .as_ref()?;
        if !profile.app_ids.iter().any(|id| id == app_id) {
            return None;
        }
        profile.fingerprint.as_bytes().try_into().ok()
    }

    fn x11_document_instance(&self, window: &Window) -> Option<&Instance> {
        let surface = window.x11_surface()?;
        if surface.is_override_redirect()
            || surface.is_transient_for().is_some()
            || !matches!(surface.window_type(), None | Some(WmWindowType::Normal))
        {
            return None;
        }
        let (worker, pid, start) = self.verified_x11_owner_process(window)?;
        let instance = self.workspace_owner_instance(window)?;
        let instance = self.launch_intents.instances.get(&instance)?;
        let process = instance.process.as_ref()?;
        (!instance.retired && (worker, pid, start) == (instance.worker, process.pid, process.start))
            .then_some(instance)
    }

    pub(crate) fn x11_document_window_key(&self, window: &Window) -> Option<[u8; 64]> {
        let profile = self
            .x11_document_instance(window)?
            .document_window_profile
            .as_ref()?;
        let class = window.x11_surface()?.class();
        if !profile
            .app_ids
            .iter()
            .any(|id| id.eq_ignore_ascii_case(&class))
        {
            return None;
        }
        profile.fingerprint.as_bytes().try_into().ok()
    }

    pub(crate) fn content_input_window(
        &self,
        surface: &smithay::reexports::wayland_server::protocol::wl_surface::WlSurface,
    ) -> Option<(u64, u64, i32)> {
        let window = self.window_ids.keys().find(|window| {
            window
                .toplevel()
                .is_some_and(|top| top.wl_surface() == surface)
        })?;
        let instance = self.launch_window_instance(window)?;
        let record = self.launch_intents.instances.get(&instance)?;
        let pid = self.window_pid(window)?;
        if !record.retired
            && record.desktop == "org.luma.Files.desktop"
            && record.process.as_ref().is_some_and(|p| p.pid == pid)
            && self
                .launch_intents
                .worker
                .as_ref()
                .is_some_and(|worker| worker.generation == record.worker)
            && self.mapped_windows.contains(window)
            && self.window_has_buffer(window)
        {
            Some((*self.window_ids.get(window)?, instance, pid))
        } else {
            None
        }
    }

    pub(crate) fn validate_content_input(
        &self,
        source: &crate::content_input::ContentInput,
        surface: &smithay::reexports::wayland_server::protocol::wl_surface::WlSurface,
    ) -> Result<(), &'static str> {
        if self.content_input_window(surface) != Some((source.window, source.instance, source.pid))
        {
            return Err("content_source_unavailable");
        }
        let window = self
            .window_ids
            .keys()
            .find(|window| self.window_ids.get(*window) == Some(&source.window))
            .ok_or("content_source_unavailable")?;
        if !self.window_is_presented(window) {
            return Err("content_source_unavailable");
        }
        Ok(())
    }

    pub(crate) fn check_content_plan_source(
        &self,
        target: &LaunchTarget,
        source: Option<&crate::content_input::ContentInput>,
    ) -> Result<(), &'static str> {
        let plan = self
            .launch_intents
            .plans
            .get(&target.plan)
            .filter(|plan| plan.target == *target)
            .ok_or("launch_plan_mismatch")?;
        if plan.content_source.as_ref() != source {
            return Err("content_plan_source_mismatch");
        }
        Ok(())
    }
    pub(crate) fn refresh_launch_foreground(&mut self) {
        let origin = self.capture_shell_input_origin();
        let choice = self.launch_intents.choice;
        for l in self.launch_intents.launches.values_mut() {
            if matches!(l.foreground, "pending" | "claimed")
                && (origin != Some(l.origin)
                    || l.choice != choice
                    || l.started.elapsed() >= HOST_TTL)
            {
                l.foreground = "revoked";
            }
        }
    }
    pub(crate) fn launch_window_client_generation(&self, w: &Window) -> Option<u64> {
        if w.x11_surface().is_some() {
            return None;
        }
        w.wl_surface()?
            .client()?
            .get_data::<crate::state::ClientState>()
            .map(|s| s.generation)
    }
    pub(crate) fn launch_window_instance(&self, w: &Window) -> Option<u64> {
        if let Some(i) = self.launch_intents.windows.get(w) {
            return Some(*i);
        }
        if w.x11_surface().is_some() {
            return None;
        }
        let client = w.wl_surface()?.client()?;
        let data = client.get_data::<crate::state::ClientState>()?;
        let i = data
            .launch_instance
            .load(std::sync::atomic::Ordering::Relaxed);
        (i != 0).then_some(i)
    }

    pub(crate) fn launch_owns_connection(&self, instance: u64) -> bool {
        self.launch_intents
            .instances
            .get(&instance)
            .is_some_and(|slot| slot.bus_application.is_none())
    }

    pub(crate) fn profiled_slot_window(&self, window: &Window) -> bool {
        self.launch_window_instance(window)
            .and_then(|id| self.launch_intents.instances.get(&id))
            .is_some_and(|instance| instance.profile_window_slots)
    }

    pub(crate) fn restores_window_layout(&self, window: &Window) -> bool {
        if window.x11_surface().is_some() {
            return self
                .x11_document_instance(window)
                .is_some_and(|instance| instance.restore_layout);
        }
        self.launch_window_instance(window)
            .and_then(|id| self.launch_intents.instances.get(&id))
            .is_some_and(|instance| instance.restore_layout)
    }
    /// Called before any root/transient automatic first-map activation. Unknown
    /// post-startup windows map in the background until the worker proves identity.
    /// This only withholds presentation; it never binds an instance or grants
    /// foreground authority. Caller supplies an actual verified X11 owner.
    pub(crate) fn native_placement_instance(&self, window: &Window) -> Option<u64> {
        if window.x11_surface().is_some() {
            return None;
        }
        let client = window.wl_surface()?.client()?;
        let data = client.get_data::<crate::state::ClientState>()?;
        let id = data
            .placement_instance
            .load(std::sync::atomic::Ordering::Relaxed);
        (id != 0).then_some(id)
    }
    pub(crate) fn remember_native_placement(&self, window: &Window, instance: u64) -> bool {
        if window.x11_surface().is_some() {
            return true;
        }
        let Some(client) = window.wl_surface().and_then(|s| s.client()) else {
            return false;
        };
        let Some(data) = client.get_data::<crate::state::ClientState>() else {
            return false;
        };
        data.remember_placement(instance)
    }

    pub(crate) fn native_connection_instance_admitted(&self, window: &Window) -> bool {
        self.launch_window_instance(window)
            .and_then(|id| self.launch_intents.instances.get(&id))
            .is_some_and(|instance| !instance.retired && instance.process.is_some())
    }
    pub(crate) fn launch_owner_admitted(
        &self,
        window: &Window,
        worker: u64,
        pid: i32,
        start: u64,
    ) -> bool {
        if let Some(original) = self.workspace_owner_instance(window) {
            // An absent/retired record is revocation, not an unmanaged process.
            // Keep the original namespace through bounded ledger collection.
            return self
                .launch_intents
                .owner_matches_instance(original, worker, pid, start);
        }
        !self.launch_intents.owner_is_managed(worker, pid, start)
    }
    pub(crate) fn resolve_launch_owner_workspace(
        &mut self,
        window: &Window,
        worker: u64,
        pid: i32,
        start: u64,
    ) {
        if let Some((instance, home)) = self.launch_intents.owner_instance(worker, pid, start) {
            self.resolve_owner_workspace(window, instance, home);
        }
    }
    pub(crate) fn validate_owner_instance(
        &self,
        instance: u64,
        worker: u64,
        pid: i32,
        start: u64,
    ) -> Result<(), &'static str> {
        if self
            .launch_intents
            .owner_matches_instance(instance, worker, pid, start)
        {
            Ok(())
        } else {
            Err("instance_unavailable")
        }
    }
    pub(crate) fn launch_workspace(&self, w: &Window) -> Option<u64> {
        let instance = self.launch_window_instance(w)?;
        self.launch_intents
            .instances
            .get(&instance)
            .and_then(|instance| instance.workspace)
            .filter(|id| self.workspaces.contains(*id))
    }
    pub(crate) fn retarget_launch_workspace(&mut self, old: u64, new: u64) {
        for instance in self.launch_intents.instances.values_mut() {
            if instance.workspace == Some(old) {
                instance.workspace = Some(new);
            }
        }
        for launch in self.launch_intents.launches.values_mut() {
            if launch.workspace == old {
                launch.workspace = new;
            }
        }
    }
    pub(crate) fn begin_inbox_reveal(&mut self) -> Option<String> {
        let origin = self.capture_shell_input_origin()?;
        if !matches!(
            origin.source,
            crate::remote_input::InputSource::Remote { .. }
        ) || self.launch_intents.worker.is_none()
            || self.session_locked()
            || self.launch_intents.choice == u64::MAX
        {
            return None;
        }
        self.note_focus_choice_without_receipt();
        let choice = self.launch_intents.choice;
        self.launch_intents.inbox_reveal = Some(InboxReveal {
            authority: ActivationAuthority {
                origin,
                action_id: format!("inbox-{choice}"),
                order: self.focus_choice_order(),
                started: Instant::now(),
                choice,
                launch_id: None,
            },
            lock_generation: self.session_lock.generation,
            workspace: self.workspaces.active,
            instance: None,
            claimed: false,
        });
        Some(choice.to_string())
    }

    fn current_inbox_reveal(&self) -> Option<&InboxReveal> {
        self.launch_intents.inbox_reveal.as_ref().filter(|reveal| {
            !self.session_locked()
                && self.session_lock.generation == reveal.lock_generation
                && self.workspaces.active == reveal.workspace
                && reveal.authority.started.elapsed().as_secs() < 5
                && self.activation_authority_valid(&reveal.authority)
        })
    }

    pub(crate) fn inbox_reveal_focused(&mut self, choice: &Value, cancel: bool) -> Option<bool> {
        let reveal = self.current_inbox_reveal()?;
        if decimal(choice).ok()? != reveal.authority.choice {
            return None;
        }
        if cancel {
            self.launch_intents.inbox_reveal = None;
            return None;
        }
        Some(
            reveal.claimed
                && self
                    .active_window
                    .as_ref()
                    .is_some_and(|window| self.launch_window_instance(window) == reveal.instance),
        )
    }

    fn claim_inbox_reveal(
        &mut self,
        instance: u64,
        window: &Window,
    ) -> Option<ActivationAuthority> {
        let reveal = self.current_inbox_reveal()?;
        if reveal.instance != Some(instance)
            || reveal.claimed
            || window.toplevel()?.parent().is_some()
            || !Self::native_app_id_matches(window, "org.luma.Files")
        {
            return None;
        }
        let authority = reveal.authority.clone();
        self.launch_intents.inbox_reveal.as_mut()?.claimed = true;
        Some(authority)
    }

    pub(crate) fn launch_first_map(
        &mut self,
        w: &Window,
    ) -> (bool, Option<crate::shell_actions::ActivationAuthority>) {
        if let Some(i) = self.launch_window_instance(w) {
            self.launch_intents.windows.insert(w.clone(), i);
            if let Some(authority) = self
                .claim_files_window(w)
                .or_else(|| self.claim_inbox_reveal(i, w))
                .or_else(|| self.claim_exec_action_activation(w))
            {
                return (true, Some(authority));
            }
            let origin = self.capture_shell_input_origin();
            if self
                .preferred_launch_window(i)
                .is_some_and(|target| target != *w)
                || self.select_x11_startup_window(i, w.clone()).as_ref() != Some(w)
            {
                return (false, None);
            }
            let authority = self.launch_foreground_authority(i, origin);
            return (self.launch_intents.consume_foreground(i, origin), authority);
        }
        (
            self.launch_intents.choice == 0 && self.shell_input.last_order() == 0,
            None,
        )
    }
    pub(crate) fn launch_same_client(&self, a: &Window, b: &Window) -> bool {
        if let (Some(i), Some(j)) = (
            self.launch_window_instance(a),
            self.launch_window_instance(b),
        ) {
            if i == j
                && self
                    .launch_intents
                    .instances
                    .get(&i)
                    .is_some_and(|instance| !instance.retired)
            {
                return true;
            }
        }
        a.x11_surface().is_none()
            && b.x11_surface().is_none()
            && a.wl_surface()
                .and_then(|s| s.client())
                .zip(b.wl_surface().and_then(|s| s.client()))
                .is_some_and(|(a, b)| a.id() == b.id())
    }
    fn launch_foreground_authority(
        &self,
        instance: u64,
        origin: Option<InputOrigin>,
    ) -> Option<crate::shell_actions::ActivationAuthority> {
        if !self
            .launch_intents
            .instances
            .get(&instance)?
            .accepts_direct_focus()
        {
            return None;
        }
        self.launch_intents
            .launches
            .iter()
            .find(|(_, l)| {
                l.instance == instance
                    && LaunchIntents::valid_foreground(l, origin, self.launch_intents.choice)
            })
            .map(|(id, l)| crate::shell_actions::ActivationAuthority {
                launch_id: Some(*id),
                origin: l.origin,
                action_id: l.action.clone(),
                order: l.order,
                started: l.started,
                choice: l.choice,
            })
    }
    fn promote_launch_instance(&mut self, instance: u64) {
        let target = self.preferred_launch_window(instance).or_else(|| {
            self.launch_intents
                .windows
                .iter()
                .filter(|(w, i)| {
                    **i == instance
                        && self.mapped_windows.contains(*w)
                        && x11_startup::accepts_startup_focus(w)
                })
                .max_by_key(|(w, _)| self.window_ids.get(*w).copied().unwrap_or(0))
                .map(|(w, _)| w.clone())
        });
        let origin = self.capture_shell_input_origin();
        if let Some(w) = target.filter(|w| {
            self.mapped_windows.contains(w) && self.launch_window_instance(w) == Some(instance)
        }) {
            let Some(w) = self.select_x11_startup_window(instance, w) else {
                return;
            };
            let authority = self.launch_foreground_authority(instance, origin);
            if self.launch_intents.consume_foreground(instance, origin) {
                let state = self.activate_with_authority(&w, authority.clone());
                if let Some(authority) = authority {
                    self.finish_shell_action(&authority, state);
                }
            }
        }
    }
    fn native_app_id_matches(window: &Window, name: &str) -> bool {
        window.toplevel().is_some_and(|top| {
            smithay::wayland::compositor::with_states(top.wl_surface(), |states| {
                states
                    .data_map
                    .get::<smithay::wayland::shell::xdg::XdgToplevelSurfaceData>()
                    .is_some_and(|attrs| attrs.lock().unwrap().app_id.as_deref() == Some(name))
            })
        })
    }
    fn gtk_application(window: &Window) -> Option<BusApplication> {
        crate::gtk_shell::bus_properties(window.toplevel()?.wl_surface()).application
    }
    fn bus_window_matches(window: &Window, app: &BusApplication) -> bool {
        // A process can own multiple bus names and display unrelated windows.
        // GTK's fallback must match the exact service AND its registered owner.
        Self::native_app_id_matches(window, &app.id)
            || Self::gtk_application(window).as_ref() == Some(app)
    }
    fn launch_token_current(&self, id: u64) -> bool {
        self.launch_intents.launches.get(&id).is_some_and(|l| {
            self.launch_intents
                .worker
                .as_ref()
                .is_some_and(|w| w.generation == l.target.worker)
                && l.claim.is_some()
                && l.order == self.focus_choice_order()
                && LaunchIntents::token_foreground(
                    l,
                    self.capture_shell_input_origin(),
                    self.launch_intents.choice,
                )
                && self
                    .launch_intents
                    .instances
                    .get(&l.instance)
                    .is_some_and(|i| {
                        i.accepts_direct_focus()
                            || i.exit_code == Some(0)
                                && (self.exec_action_owner_is_live(l) || l.can_finish_service(i))
                    })
        })
    }

    fn exec_action_owner_is_live(&self, launch: &Launch) -> bool {
        launch.exec_action_owner.is_some_and(|owner| {
            self.launch_intents.live_exec_action_owner(
                owner,
                launch.target.worker,
                &launch.target.desktop,
            )
        })
    }

    fn matches_exec_action_owner(&self, launch: &Launch, window: &Window) -> bool {
        window.toplevel().is_some()
            && self.exec_action_owner_is_live(launch)
            && self.launch_window_instance(window) == launch.exec_action_owner
            && self
                .launch_intents
                .instances
                .get(&launch.instance)
                .is_some_and(|instance| instance.process.is_some())
    }

    fn claim_exec_action_activation(
        &mut self,
        window: &Window,
    ) -> Option<crate::shell_actions::ActivationAuthority> {
        let id = self
            .launch_intents
            .launches
            .iter()
            .find_map(|(&id, launch)| {
                (launch.activation_window.as_ref() == Some(window)
                    && self.launch_token_current(id)
                    && self.matches_exec_action_owner(launch, window))
                .then_some(id)
            })?;
        self.claim_forwarded_activation(id)
    }

    fn claim_forwarded_activation(&mut self, id: u64) -> Option<ActivationAuthority> {
        let launch = self.launch_intents.launches.get_mut(&id)?;
        launch.foreground = "claimed";
        Some(crate::shell_actions::ActivationAuthority {
            launch_id: Some(id),
            origin: launch.origin,
            action_id: launch.action.clone(),
            order: launch.order,
            started: launch.started,
            choice: launch.choice,
        })
    }
    fn issue_launch_token(&mut self, id: u64) -> Option<String> {
        use crate::xdg_activation::LaunchToken;
        let stale: Vec<_> = self
            .xdg_activation_state
            .tokens()
            .filter_map(|(token, data)| {
                data.user_data
                    .get::<LaunchToken>()
                    .filter(|tag| !self.launch_token_current(tag.0))
                    .map(|_| token.clone())
            })
            .collect();
        for token in stale {
            self.xdg_activation_state.remove_token(&token);
        }
        if !self.launch_token_current(id) {
            return None;
        }
        let launch = self.launch_intents.launches.get_mut(&id).unwrap();
        if launch.exec_action_owner.is_some() || launch.execution == "spawn_once" {
            launch.activation_window_floor = Some(self.next_window_id);
        }
        let (token, data) = self.xdg_activation_state.create_external_token(None);
        data.user_data
            .insert_if_missing_threadsafe(|| LaunchToken(id));
        Some(token.as_str().to_owned())
    }
    pub(crate) fn place_exec_action_window(
        &mut self,
        window: &Window,
        authority: &crate::shell_actions::ActivationAuthority,
    ) {
        let Some(launch) = authority
            .launch_id
            .and_then(|id| self.launch_intents.launches.get(&id))
        else {
            return;
        };
        // Only the new independent root named by the received token follows
        // the action. A pre-existing window or a transient keeps its desktop.
        let destination = launch.workspace;
        if launch.activation_window.as_ref() == Some(window)
            && launch
                .activation_window_floor
                .zip(self.window_ids.get(window))
                .is_some_and(|(floor, window_id)| *window_id >= floor)
            && self.window_group_root(window) == *window
            && self.matches_exec_action_owner(launch, window)
            && self.window_workspace(window) != Some(destination)
        {
            self.relocate_window_group(window, destination);
        }
    }
    pub(crate) fn request_launch_activation(
        &mut self,
        id: u64,
        surface: &smithay::reexports::wayland_server::protocol::wl_surface::WlSurface,
    ) -> bool {
        if !self.launch_token_current(id) {
            return false;
        }
        let launch = &self.launch_intents.launches[&id];
        let instance = launch.instance;
        let Some(window) = self
            .window_ids
            .keys()
            .find(|w| {
                w.toplevel().is_some_and(|top| top.wl_surface() == surface) && !self.is_shell(w)
            })
            .cloned()
        else {
            return false;
        };
        let forwarded = self.matches_exec_action_owner(launch, &window);
        if let Some(bound) = self.launch_window_instance(&window) {
            if !forwarded
                && (bound != instance
                    || !self.launch_intents.instances[&instance].accepts_direct_focus())
            {
                return false;
            }
        } else if self.reserve_service_activation(id, &window) {
            return true;
        } else {
            let launch = &self.launch_intents.launches[&id];
            // A bus client can request activation before its method returns
            // and before the worker binds its Wayland window. Retain only a
            // candidate. It cannot win focus without that exact later bind.
            let slot = &self.launch_intents.instances[&instance];
            let Some(name) = self
                .launch_intents
                .plans
                .get(&launch.target.plan)
                .filter(|p| p.bus_entry_fingerprint.is_some())
                .and_then(|_| launch.target.desktop.strip_suffix(".desktop"))
            else {
                return false;
            };
            if slot
                .process
                .as_ref()
                .is_some_and(|p| self.window_pid(&window) != Some(p.pid))
                || !(Self::native_app_id_matches(&window, name)
                    || Self::gtk_application(&window).is_some_and(|hint| hint.id == name))
            {
                return false;
            }
        }
        self.launch_intents
            .launches
            .get_mut(&id)
            .unwrap()
            .activation_window = Some(window.clone());
        if !forwarded {
            self.promote_launch_instance(instance);
        } else if self.mapped_windows.contains(&window) {
            if let Some(authority) = self.claim_exec_action_activation(&window) {
                let state = self.activate_with_authority(&window, Some(authority.clone()));
                self.finish_shell_action(&authority, state);
            }
        }
        true
    }
    fn preferred_launch_window(&self, instance: u64) -> Option<Window> {
        let slot = self.launch_intents.instances.get(&instance)?;
        self.launch_intents
            .launches
            .iter()
            .find_map(|(id, launch)| {
                launch
                    .activation_window
                    .as_ref()
                    .filter(|w| {
                        launch.instance == instance
                            && !launch.bus_invocation_pending
                            && self.launch_token_current(*id)
                            && self.window_ids.contains_key(*w)
                            && match self.launch_window_instance(w) {
                                Some(bound) => {
                                    bound == instance || self.matches_exec_action_owner(launch, w)
                                }
                                None => slot
                                    .bus_application
                                    .as_ref()
                                    .zip(slot.process.as_ref())
                                    .is_some_and(|(name, p)| {
                                        self.window_pid(w) == Some(p.pid)
                                            && Self::bus_window_matches(w, name)
                                    }),
                            }
                    })
                    .cloned()
            })
    }
    pub(crate) fn remove_launch_activation_target(&mut self, window: &Window) {
        let mut fallback = None;
        for launch in self.launch_intents.launches.values_mut() {
            if launch.activation_window.as_ref() == Some(window) {
                launch.activation_window = None;
                if launch.service_request.take().is_some() {
                    if launch.foreground == "pending" {
                        launch.foreground = "revoked";
                    }
                    continue;
                }
                if launch.foreground == "pending" {
                    fallback = Some(launch.instance);
                }
            }
        }
        if let Some(instance) = fallback {
            self.promote_launch_instance(instance);
        }
    }
    pub(crate) fn promote_launch_plan(&mut self, target: &LaunchTarget) {
        if let Some(i) = self
            .launch_intents
            .plans
            .get(&target.plan)
            .map(|p| p.instance_generation)
        {
            self.promote_launch_instance(i);
        }
    }
    pub(crate) fn authorize_launch_worker(
        &self,
        peer: u64,
        pid: i32,
        v: &Value,
    ) -> Result<u64, &'static str> {
        self.launch_intents.worker(peer, pid, v)
    }
    pub(crate) fn worker_command(
        &mut self,
        peer: u64,
        pid: i32,
        v: &Value,
    ) -> Result<Value, &'static str> {
        let command = v["command"].as_str().unwrap_or("");
        if command == "worker_register" {
            fields(
                v,
                &["core_epoch", "bootstrap_capability", "service_incarnation"],
            )?;
            if self.launch_intents.expected_pid != Some(pid)
                || self.launch_intents.capability.as_deref() != v["bootstrap_capability"].as_str()
                || self.launch_intents.capability.is_none()
            {
                return Err("worker_bootstrap_mismatch");
            }
            let incarnation = text(&v["service_incarnation"], 128)?;
            if let Some(w) = &self.launch_intents.worker {
                if w.peer != peer || w.pid != pid || w.incarnation != incarnation {
                    return Err("worker_already_registered");
                }
                return Ok(json!({"worker_generation":w.generation.to_string()}));
            }
            let generation = self.launch_intents.next_worker;
            self.launch_intents.next_worker = generation
                .checked_add(1)
                .ok_or("worker_generation_exhausted")?;
            self.launch_intents.worker = Some(Worker {
                peer,
                pid,
                generation,
                incarnation,
                plan_high_water: 0,
                slot_high_water: 0,
                adopted_names: HashSet::new(),
                portal_high_water: 0,
            });
            return Ok(json!({"worker_generation":generation.to_string()}));
        }
        let worker = self.launch_intents.worker(peer, pid, v)?;
        match command {
            "worker_confirm_service_activation" => self.confirm_service_activation(worker, v),
            "worker_prepare_plan" => {
                let content_binding = if let Some(value) = v.get("content_source") {
                    let source = crate::content_input::ContentInput::parse(value)?;
                    let origin = self
                        .capture_shell_input_origin()
                        .ok_or("remote_input_not_active")?;
                    if decimal(&v["shell_generation"])? != origin.shell.generation {
                        return Err("shell_generation_mismatch");
                    }
                    let permit = self.shell_input.inspect_content_pair(
                        source.press,
                        source.release,
                        origin,
                        &self.seat,
                    )?;
                    self.validate_content_input(&source, &permit.surface)?;
                    let plan = hex(&v["plan_id"], 32)?;
                    self.shell_input
                        .check_content_plan_binding(&permit, worker, &plan, false)?;
                    Some((permit, plan))
                } else {
                    None
                };
                let reply =
                    self.launch_intents
                        .prepare_plan(worker, v, self.next_client_generation)?;
                if let Some((permit, plan)) = content_binding {
                    self.shell_input.bind_content_plan(permit, worker, plan);
                }
                Ok(reply)
            }
            "worker_finish_plan" => {
                self.refresh_shell_actions();
                let pending = self
                    .pending_activation
                    .as_ref()
                    .and_then(|p| p.authority.as_ref())
                    .and_then(|a| a.launch_id);
                let actions = &self.shell_actions;
                let result = self
                    .launch_intents
                    .finish_plan(worker, v, |id, origin, action| {
                        pending != Some(id) && actions.launch_result_terminal(origin, action)
                    })?;
                if let Some((origin, action)) = result.action {
                    self.shell_actions.retire_launch_result(origin, &action);
                }
                Ok(result.reply)
            }
            "worker_claim_launch" => {
                let mut reply = self.launch_intents.claim_plan(worker, v)?;
                if reply["already_claimed"] == false {
                    let id = decimal(&reply["launch_id"])?;
                    if let Some(token) = self.issue_launch_token(id) {
                        reply["activation_token"] = json!(token);
                    }
                    if let Some(startup_id) = self.begin_x11_startup(id) {
                        reply["x11_startup_id"] = json!(startup_id);
                    }
                }
                Ok(reply)
            }
            "worker_complete_bus_invocation" => {
                fields(
                    v,
                    &["worker_generation", "launch_id", "claim_id", "succeeded"],
                )?;
                let succeeded = match v.get("succeeded") {
                    Some(value) => value.as_bool().ok_or("invalid_launch_request")?,
                    None => true,
                };
                let id = decimal(&v["launch_id"])?;
                let instance = self.launch_intents.complete_bus_invocation(
                    worker,
                    id,
                    decimal(&v["claim_id"])?,
                    succeeded,
                )?;
                if succeeded {
                    self.promote_launch_instance(instance);
                } else {
                    self.end_x11_startup(id);
                }
                Ok(json!({"completed":true}))
            }
            "worker_portal_lock_generation" => {
                fields(v, &["worker_generation", "lock_generation"])?;
                if self.session_locked()
                    || v.get("lock_generation").is_some()
                        && decimal(&v["lock_generation"])? != self.session_lock.generation
                {
                    return Err("session_locked");
                }
                Ok(json!({"lock_generation":self.session_lock.generation.to_string()}))
            }
            "worker_register_portal_instance" => {
                fields(
                    v,
                    &[
                        "worker_generation",
                        "portal_sequence",
                        "desktop_id",
                        "pid",
                        "start_ticks",
                        "process_handle_generation",
                        "bus_app_id",
                        "bus_owner",
                        "lock_generation",
                        "reveal_choice",
                    ],
                )?;
                let sequence = decimal(&v["portal_sequence"])?;
                let desktop = text(&v["desktop_id"], 512)?;
                let bus_app_id = bus_application(v)?;
                if let Some(app_id) = bus_app_id.as_ref() {
                    if desktop.strip_suffix(".desktop") != Some(app_id.id.as_str()) {
                        return Err("invalid_launch_request");
                    }
                    if decimal(&v["lock_generation"])? != self.session_lock.generation {
                        return Err("session_locked");
                    }
                } else if v.get("lock_generation").is_some() {
                    return Err("invalid_launch_request");
                }
                let process = Process {
                    pid: v["pid"]
                        .as_i64()
                        .and_then(|pid| i32::try_from(pid).ok())
                        .filter(|pid| *pid > 0)
                        .ok_or("invalid_process")?,
                    start: decimal(&v["start_ticks"])?,
                    handle: decimal(&v["process_handle_generation"])?,
                };
                if self.session_locked() {
                    return Err("session_locked");
                }
                let reveal = v.get("reveal_choice").map(decimal).transpose()?;
                if let Some(choice) = reveal {
                    if desktop != "org.luma.Files.desktop"
                        || bus_app_id.is_some()
                        || !self.current_inbox_reveal().is_some_and(|pending| {
                            pending.authority.choice == choice && pending.instance.is_none()
                        })
                    {
                        return Err("file_reveal_expired");
                    }
                }
                let owner = self.launch_intents.worker.as_mut().unwrap();
                if sequence <= owner.portal_high_water {
                    return Err("launch_instance_retired");
                }
                if self.launch_intents.instances.len() >= MAX_INSTANCES {
                    return Err("launch_capacity");
                }
                let id = self.launch_intents.next_instance;
                self.launch_intents.next_instance = id.checked_add(1).ok_or("launch_capacity")?;
                owner.portal_high_water = sequence;
                if reveal.is_some() {
                    self.launch_intents.inbox_reveal.as_mut().unwrap().instance = Some(id);
                }
                self.launch_intents.instances.insert(
                    id,
                    Instance {
                        workspace: Some(self.workspaces.active),
                        name: format!("portal-{worker}-{sequence}"),
                        desktop,
                        fingerprint: String::new(),
                        worker,
                        process: Some(process),
                        bus_application: bus_app_id,
                        profile_window_slots: false,
                        document_window_profile: None,
                        restore_layout: false,
                        children: Vec::new(),
                        birth_floor: self.next_client_generation,
                        claim: None,
                        retired: false,
                        status: "registered".into(),
                        exit_code: None,
                    },
                );
                Ok(json!({"registered":true,"instance_generation":id.to_string()}))
            }
            "worker_register_instance" | "worker_adopt_instance" => {
                let adopt = command == "worker_adopt_instance";
                fields(
                    v,
                    &[
                        "worker_generation",
                        "launch_id",
                        "claim_id",
                        "instance",
                        "desktop_id",
                        "pid",
                        "start_ticks",
                        "process_handle_generation",
                        "bus_app_id",
                        "bus_owner",
                        "profile_window_slots",
                        "restore_layout",
                        "document_placement",
                    ],
                )?;
                let profile_window_slots = match v.get("profile_window_slots") {
                    None => false,
                    Some(value) => value.as_bool().ok_or("invalid_launch_request")?,
                };
                let bus_app_id = bus_application(v)?;
                let restore_layout = match v.get("restore_layout") {
                    None => false,
                    Some(value) => value.as_bool().ok_or("invalid_launch_request")?,
                };
                let document_window_profile = v
                    .get("document_placement")
                    .map(DocumentWindowProfile::parse)
                    .transpose()?;
                if profile_window_slots && document_window_profile.is_some() {
                    return Err("invalid_document_placement");
                }
                if restore_layout && !adopt {
                    return Err("invalid_launch_request");
                }
                let process = Process {
                    pid: v["pid"]
                        .as_i64()
                        .and_then(|p| i32::try_from(p).ok())
                        .filter(|p| *p > 0)
                        .ok_or("invalid_process")?,
                    start: decimal(&v["start_ticks"])?,
                    handle: decimal(&v["process_handle_generation"])?,
                };
                let name = text(&v["instance"], 128)?;
                if adopt
                    && name.len() == 32
                    && name
                        .bytes()
                        .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
                {
                    return Err("invalid_adopted_instance");
                }
                let id = if adopt {
                    if let Some((id, _)) = self
                        .launch_intents
                        .instances
                        .iter()
                        .find(|(_, i)| i.name == name && i.worker == worker)
                    {
                        *id
                    } else {
                        if name.len() == 32
                            && name
                                .bytes()
                                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
                        {
                            return Err("invalid_adopted_instance");
                        }
                        let w = self.launch_intents.worker.as_ref().unwrap();
                        if w.adopted_names.contains(&name) {
                            return Err("launch_instance_retired");
                        }
                        if w.adopted_names.len() >= MAX_INSTANCES
                            || self.launch_intents.instances.len() >= MAX_INSTANCES
                        {
                            return Err("launch_capacity");
                        }
                        let id = self.launch_intents.next_instance;
                        let desktop = text(&v["desktop_id"], 512)?;
                        self.launch_intents.next_instance =
                            id.checked_add(1).ok_or("launch_capacity")?;
                        self.launch_intents
                            .worker
                            .as_mut()
                            .unwrap()
                            .adopted_names
                            .insert(name.clone());
                        self.launch_intents.instances.insert(
                            id,
                            Instance {
                                workspace: None,
                                name: name.clone(),
                                desktop,
                                fingerprint: String::new(),
                                worker,
                                process: None,
                                bus_application: None,
                                profile_window_slots: false,
                                document_window_profile: None,
                                restore_layout: false,
                                children: Vec::new(),
                                birth_floor: 0,
                                claim: None,
                                retired: false,
                                status: "adopted".into(),
                                exit_code: None,
                            },
                        );
                        id
                    }
                } else {
                    let launch = decimal(&v["launch_id"])?;
                    let claim = decimal(&v["claim_id"])?;
                    let l = self
                        .launch_intents
                        .launches
                        .get(&launch)
                        .filter(|l| {
                            l.target.worker == worker
                                && l.target.instance == name
                                && l.claim == Some(claim)
                        })
                        .ok_or("launch_claim_mismatch")?;
                    if self.launch_intents.instances[&l.instance].claim != Some(claim) {
                        return Err("launch_claim_mismatch");
                    }
                    if self
                        .launch_intents
                        .plans
                        .get(&l.target.plan)
                        .is_some_and(|p| p.bus_entry_fingerprint.is_some())
                        && bus_app_id.is_none()
                    {
                        return Err("invalid_launch_request");
                    }
                    l.instance
                };
                let i = self
                    .launch_intents
                    .instances
                    .get_mut(&id)
                    .ok_or("instance_unavailable")?;
                if i.retired || i.process.as_ref().is_some_and(|p| p != &process) {
                    return Err("launch_instance_conflict");
                }
                if bus_app_id.as_ref().is_some_and(|app_id| {
                    adopt
                        || profile_window_slots
                        || document_window_profile.is_some()
                        || i.desktop.strip_suffix(".desktop") != Some(app_id.id.as_str())
                }) {
                    return Err("invalid_launch_request");
                }
                if (!adopt
                    && document_window_profile
                        .as_ref()
                        .is_some_and(|profile| profile.fingerprint != i.fingerprint))
                    || (profile_window_slots
                        && !matches!(
                            i.desktop.as_str(),
                            "org.luma.Files.desktop" | "org.luma.Notes.desktop"
                        ))
                    || (i.process.is_some()
                        && (i.profile_window_slots != profile_window_slots
                            || i.bus_application != bus_app_id
                            || i.document_window_profile != document_window_profile
                            || i.restore_layout != restore_layout))
                {
                    return Err("launch_instance_conflict");
                }
                if i.process.is_none() {
                    i.process = Some(process);
                    i.bus_application = bus_app_id;
                    i.profile_window_slots = profile_window_slots;
                    i.document_window_profile = document_window_profile;
                    i.restore_layout = restore_layout;
                    if !adopt {
                        i.birth_floor = self.next_client_generation;
                    }
                }
                Ok(
                    json!({"registered":true,"instance_generation":id.to_string(),"client_birth_floor":i.birth_floor.to_string()}),
                )
            }
            "worker_register_process" | "worker_retire_process" => {
                fields(
                    v,
                    &[
                        "worker_generation",
                        "instance_generation",
                        "pid",
                        "start_ticks",
                        "process_handle_generation",
                    ],
                )?;
                let id = decimal(&v["instance_generation"])?;
                let i = self
                    .launch_intents
                    .instances
                    .get_mut(&id)
                    .filter(|i| i.worker == worker && !i.retired)
                    .ok_or("instance_unavailable")?;
                let p = Process {
                    pid: v["pid"]
                        .as_i64()
                        .and_then(|p| i32::try_from(p).ok())
                        .filter(|p| *p > 0)
                        .ok_or("invalid_process")?,
                    start: decimal(&v["start_ticks"])?,
                    handle: decimal(&v["process_handle_generation"])?,
                };
                if command == "worker_retire_process" {
                    i.children.retain(|old| old != &p);
                    return Ok(json!({"retired":true}));
                }
                if i.bus_application.is_some() {
                    return Err("launch_process_mismatch");
                }
                if let Some(old) = i
                    .process
                    .iter()
                    .chain(i.children.iter())
                    .find(|old| old.pid == p.pid)
                {
                    if old != &p {
                        return Err("launch_process_conflict");
                    }
                } else {
                    if i.children.len() >= 128 {
                        return Err("launch_capacity");
                    }
                    i.children.push(p.clone());
                }
                self.resolve_registered_process_workspaces(worker, p.pid, p.start);
                Ok(json!({"registered":true}))
            }
            "worker_window_challenge" => {
                fields(
                    v,
                    &[
                        "worker_generation",
                        "window",
                        "window_generation",
                        "x11_id",
                        "xwayland_generation",
                    ],
                )?;
                let id = decimal(&v["window"])?;
                let w = self
                    .window_ids
                    .iter()
                    .find(|(_, n)| **n == id)
                    .map(|(w, _)| w.clone())
                    .ok_or("window_unavailable")?;
                let x = w.x11_surface().ok_or("launch_window_mismatch")?;
                if decimal(&v["window_generation"])? != id
                    || decimal(&v["xwayland_generation"])? != self.xwayland_generation
                    || v["x11_id"].as_u64() != Some(x.window_id() as u64)
                {
                    return Err("launch_window_mismatch");
                }
                self.launch_intents.prune_windows();
                if self.launch_intents.challenges.len() >= 128 {
                    return Err("launch_capacity");
                }
                let challenge = self.launch_intents.next_challenge;
                self.launch_intents.next_challenge =
                    challenge.checked_add(1).ok_or("launch_capacity")?;
                self.launch_intents.challenges.insert(
                    w,
                    WindowChallenge {
                        id: challenge,
                        worker,
                        xwayland: self.xwayland_generation,
                        issued: Instant::now(),
                    },
                );
                Ok(json!({"challenge":challenge.to_string()}))
            }
            "worker_bind_window" => {
                fields(
                    v,
                    &[
                        "worker_generation",
                        "instance_generation",
                        "window",
                        "pid",
                        "start_ticks",
                        "client_generation",
                        "x11_id",
                        "xwayland_generation",
                        "challenge",
                        "window_generation",
                        "owner_binding",
                    ],
                )?;
                let id = decimal(&v["instance_generation"])?;
                let i = self
                    .launch_intents
                    .instances
                    .get(&id)
                    .filter(|i| i.worker == worker && !i.retired)
                    .ok_or("instance_unavailable")?;
                let pid = v["pid"]
                    .as_i64()
                    .and_then(|p| i32::try_from(p).ok())
                    .ok_or("invalid_process")?;
                let start = decimal(&v["start_ticks"])?;
                if !i
                    .process
                    .iter()
                    .chain(i.children.iter())
                    .any(|p| p.pid == pid && p.start == start)
                {
                    return Err("launch_process_mismatch");
                }
                let window = decimal(&v["window"])?;
                let w = self
                    .window_ids
                    .iter()
                    .find(|(_, n)| **n == window)
                    .map(|(w, _)| w.clone())
                    .ok_or("window_unavailable")?;
                if self.is_shell(&w) {
                    return Err("launch_window_mismatch");
                }
                if self
                    .workspace_owner_instance(&w)
                    .is_some_and(|original| original != id)
                {
                    return Err("launch_window_conflict");
                }
                if let Some(x) = w.x11_surface() {
                    // The XRes proof must already tie a D-Bus window to this
                    // instance. X11 window metadata is not a service identity.
                    if i.bus_application.is_some()
                        && (v.get("owner_binding").is_none()
                            || self.workspace_owner_instance(&w) != Some(id))
                    {
                        return Err("launch_window_mismatch");
                    }
                    if v.get("owner_binding").is_some() {
                        self.validate_window_owner_binding(&w, v, worker, pid, start)?;
                    } else {
                        let c = self
                            .launch_intents
                            .challenges
                            .remove(&w)
                            .ok_or("window_challenge_unavailable")?;
                        if decimal(&v["challenge"])? != c.id
                            || c.worker != worker
                            || c.xwayland != self.xwayland_generation
                            || c.issued.elapsed() >= std::time::Duration::from_secs(2)
                            || decimal(&v["window_generation"])? != window
                        {
                            return Err("window_challenge_mismatch");
                        }
                        if v["x11_id"].as_u64() != Some(x.window_id() as u64)
                            || v["xwayland_generation"].as_str()
                                != Some(&self.xwayland_generation.to_string())
                        {
                            return Err("launch_window_mismatch");
                        }
                    }
                } else {
                    // One Wayland connection can present windows for distinct app IDs.
                    if let Some(app_id) = i.bus_application.as_ref() {
                        if !Self::bus_window_matches(&w, app_id) {
                            return Err("launch_window_mismatch");
                        }
                    }
                    let generation = self
                        .launch_window_client_generation(&w)
                        .ok_or("launch_window_mismatch")?;
                    if self.window_pid(&w) != Some(pid)
                        || decimal(&v["client_generation"])? != generation
                        || (i.bus_application.is_none() && generation < i.birth_floor)
                    {
                        return Err("launch_window_mismatch");
                    }
                    let client = w
                        .wl_surface()
                        .and_then(|s| s.client())
                        .ok_or("launch_window_mismatch")?;
                    let data = client
                        .get_data::<crate::state::ClientState>()
                        .ok_or("launch_window_mismatch")?;
                    let old = data
                        .launch_instance
                        .load(std::sync::atomic::Ordering::Relaxed);
                    if old != 0 && old != id {
                        return Err("launch_window_conflict");
                    }
                    if i.bus_application.is_none() {
                        data.launch_instance
                            .store(id, std::sync::atomic::Ordering::Relaxed);
                    }
                }
                if self
                    .launch_intents
                    .windows
                    .get(&w)
                    .is_some_and(|old| *old != id)
                {
                    return Err("launch_window_conflict");
                }
                if !self.remember_workspace_owner(&w, id) {
                    return Err("launch_window_conflict");
                }
                self.launch_intents.windows.insert(w.clone(), id);
                self.bind_launch_workspace(&w);
                self.promote_launch_instance(id);
                self.resume_mapped_window_focus(&w);
                self.enforce_modal_focus();
                Ok(json!({"bound":true,"window":window.to_string()}))
            }
            "retire_instance" => self.launch_intents.retire_instance(worker, v),
            "worker_instance_status" => {
                fields(
                    v,
                    &[
                        "worker_generation",
                        "instance_generation",
                        "status",
                        "bounded_detail",
                        "exit_code",
                    ],
                )?;
                let id = decimal(&v["instance_generation"])?;
                let i = self
                    .launch_intents
                    .instances
                    .get_mut(&id)
                    .filter(|i| i.worker == worker)
                    .ok_or("instance_unavailable")?;
                let status = text(&v["status"], 32)?;
                if !["exec_failed", "executed", "running", "exited"].contains(&status.as_str()) {
                    return Err("invalid_launch_status");
                }
                let exit_code = v
                    .get("exit_code")
                    .map(|value| {
                        value
                            .as_i64()
                            .and_then(|value| i32::try_from(value).ok())
                            .filter(|_| status == "exited")
                            .ok_or("invalid_launch_status")
                    })
                    .transpose()?;
                if i.retired && status != "exited" {
                    return Err("instance_retired");
                }
                if i.status == "exited" && (status != "exited" || i.exit_code != exit_code) {
                    return Err("invalid_launch_status");
                }
                i.exit_code = exit_code;
                i.status = status;
                if matches!(i.status.as_str(), "exec_failed" | "exited") {
                    self.launch_intents.finish_instance_foreground(id);
                }
                Ok(json!({"retired_generation":id.to_string()}))
            }
            _ => Err("unsupported_worker_command"),
        }
    }
    pub(crate) fn cancel_launch_foreground(
        &mut self,
        peer: u64,
        pid: i32,
        v: &Value,
    ) -> Result<(), &'static str> {
        fields(
            v,
            &[
                "shell_generation",
                "launch_id",
                "action_id",
                "popup_context",
            ],
        )?;
        let registration = self
            .shell_identity
            .current()
            .filter(|r| r.peer_id == peer && r.pid == pid)
            .ok_or("shell_peer_mismatch")?;
        if decimal(&v["shell_generation"])? != registration.generation {
            return Err("shell_generation_mismatch");
        }
        let l = self
            .launch_intents
            .launches
            .get_mut(&decimal(&v["launch_id"])?)
            .ok_or("launch_unavailable")?;
        if l.origin.shell != registration || v["action_id"].as_str() != Some(&l.action) {
            return Err("launch_owner_mismatch");
        }
        if matches!(l.foreground, "pending" | "claimed") {
            l.foreground = "revoked";
        }
        Ok(())
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::{remote_input::InputSource, shell_identity::ShellRegistration};

    fn origin(generation: u64) -> InputOrigin {
        InputOrigin {
            source: InputSource::Native,
            shell: ShellRegistration {
                peer_id: 9,
                pid: 42,
                generation,
            },
        }
    }
    pub(crate) fn ledger() -> (LaunchIntents, LaunchTarget) {
        let mut l = LaunchIntents {
            worker: Some(Worker {
                peer: 7,
                pid: 42,
                generation: 1,
                incarnation: "test".into(),
                plan_high_water: 1,
                slot_high_water: 1,
                adopted_names: HashSet::new(),
                portal_high_water: 0,
            }),
            ..Default::default()
        };
        let target = LaunchTarget {
            plan: "a".repeat(32),
            worker: 1,
            instance: "fixture".into(),
            desktop: "org.luma.Fixture.desktop".into(),
        };
        l.instances.insert(
            1,
            Instance {
                workspace: None,
                name: target.instance.clone(),
                desktop: target.desktop.clone(),
                fingerprint: "b".repeat(64),
                worker: 1,
                process: Some(Process {
                    pid: 123,
                    start: 456,
                    handle: 1,
                }),
                bus_application: None,
                profile_window_slots: false,
                document_window_profile: None,
                restore_layout: false,
                children: Vec::new(),
                birth_floor: 10,
                claim: None,
                retired: false,
                status: "running".into(),
                exit_code: None,
            },
        );
        l.plans.insert(
            target.plan.clone(),
            Plan {
                target: target.clone(),
                fingerprint: "b".repeat(64),
                mode: "new".into(),
                bus_entry_fingerprint: None,
                exec_action_owner: None,
                x11_startup_name: None,
                instance_generation: 1,
                prepared: Instant::now(),
                accepted: None,
                sequence: 1,
                shell_generation: 1,
                action: "c".repeat(32),
                content_source: None,
            },
        );
        (l, target)
    }
    #[test]
    fn accepted_execution_survives_foreground_retirement() {
        let (mut l, target) = ledger();
        l.check_target(&target).unwrap();
        l.accept(
            target.clone(),
            "c".repeat(32),
            origin(1),
            Instant::now(),
            0,
            1,
        );
        l.revoke_foreground();
        assert_eq!(l.plans[&target.plan].accepted, Some(1));
        assert_eq!(l.launches[&1].foreground, "revoked");
        assert!(!l.consume_foreground(1, Some(origin(1))));
        assert!(!l.consume_foreground(1, Some(origin(2))));
        assert_eq!(l.instances[&1].process.as_ref().unwrap().pid, 123);
    }
    #[test]
    fn foreground_is_consumed_once_even_for_two_windows() {
        let (mut l, target) = ledger();
        l.accept(target, "c".repeat(32), origin(1), Instant::now(), 0, 1);
        assert!(l.consume_foreground(1, Some(origin(1))));
        assert!(!l.consume_foreground(1, Some(origin(1))));
    }
    #[test]
    fn claimed_restore_remains_revocable_until_activation_applies() {
        let (mut l, target) = ledger();
        let action = "c".repeat(32);
        l.accept(target, action.clone(), origin(1), Instant::now(), 0, 1);
        let a = crate::shell_actions::ActivationAuthority {
            origin: origin(1),
            action_id: action,
            order: 0,
            started: Instant::now(),
            choice: l.choice,
            launch_id: Some(1),
        };
        assert!(l.consume_foreground(1, Some(origin(1))));
        assert!(l.activation_valid(&a));
        l.peer_closed(7);
        assert!(!l.activation_valid(&a));
        assert_eq!(l.revoked_actions(), vec![(origin(1), a.action_id.clone())]);
    }
    #[test]
    fn execution_ledger_keeps_action_identity_after_result_cache_expiry() {
        let (mut l, target) = ledger();
        let action = "c".repeat(32);
        l.accept(
            target,
            action.clone(),
            origin(1),
            Instant::now() - HOST_TTL,
            0,
            1,
        );
        l.revoke_foreground();
        assert_eq!(
            l.check_action_identity(&action, origin(1)),
            Err("action_id_conflict")
        );
        assert_eq!(l.check_action_identity(&action, origin(2)), Ok(()));
    }
    #[test]
    fn later_choice_fences_launch_without_a_new_host_event() {
        let (mut l, target) = ledger();
        l.accept(target, "c".repeat(32), origin(1), Instant::now(), 0, 1);
        let before = l.choice;
        l.note_choice();
        assert_eq!(l.choice, before + 1);
        assert!(!l.consume_foreground(1, Some(origin(1))));
    }
    #[test]
    fn old_origin_or_timeout_cannot_be_rebased() {
        let (mut l, target) = ledger();
        l.accept(target, "c".repeat(32), origin(1), Instant::now(), 0, 1);
        assert!(!l.consume_foreground(1, Some(origin(2))));
        assert!(!l.consume_foreground(1, Some(origin(1))));
        let (mut l, target) = ledger();
        l.accept(
            target,
            "c".repeat(32),
            origin(1),
            Instant::now() - HOST_TTL,
            0,
            1,
        );
        assert!(!l.consume_foreground(1, Some(origin(1))));
    }
    #[test]
    fn worker_eof_preserves_execution_and_sticky_process_classification() {
        let (mut l, target) = ledger();
        l.accept(
            target.clone(),
            "c".repeat(32),
            origin(1),
            Instant::now(),
            0,
            1,
        );
        l.peer_closed(8);
        assert!(l.worker.is_some());
        l.peer_closed(7);
        assert!(l.worker.is_none());
        assert_eq!(l.plans[&target.plan].accepted, Some(1));
        assert_eq!(l.instance_for_pid(123, 11), Some(1));
        assert!(!l.consume_foreground(1, Some(origin(1))));
        assert_eq!(l.check_target(&target), Err("worker_unavailable"));
    }
    #[test]
    fn presentation_classification_uses_verified_worker_and_process_birth() {
        let (mut ledger, _) = ledger();
        let instance = ledger.instances.get(&1).unwrap();
        let process = instance.process.as_ref().unwrap().clone();
        assert!(ledger.owner_is_managed(instance.worker, process.pid, process.start));
        assert!(!ledger.owner_is_managed(instance.worker + 1, process.pid, process.start));
        assert!(!ledger.owner_is_managed(instance.worker, process.pid, process.start + 1));
        ledger
            .instances
            .get_mut(&1)
            .unwrap()
            .children
            .push(Process {
                pid: 124,
                start: 457,
                handle: 2,
            });
        assert!(ledger.owner_is_managed(1, 124, 457));
        assert_eq!(ledger.owner_instance(1, 124, 457), Some((1, None)));
        let (mut duplicate, _) = self::ledger();
        ledger
            .instances
            .insert(2, duplicate.instances.remove(&1).unwrap());
        assert_eq!(ledger.owner_instance(1, process.pid, process.start), None);
        ledger.instances.remove(&2);
        ledger.instances.get_mut(&1).unwrap().retired = true;
        assert_eq!(ledger.owner_instance(1, 124, 457), None);
        // Retirement cannot reclassify this same proven process as unmanaged.
        assert!(ledger.owner_is_managed(1, 124, 457));
    }

    #[test]
    fn collected_instance_is_still_revoked_when_its_original_id_is_retained() {
        let (mut ledger, _) = ledger();
        assert!(ledger.owner_matches_instance(1, 1, 123, 456));
        assert!(!ledger.owner_matches_instance(1, 2, 123, 456));
        assert!(!ledger.owner_matches_instance(1, 1, 123, 457));
        ledger.plans.clear();
        ledger.retire_instance(1, &json!({"worker_generation":"1","instance_generation":"1","pid":123,"start_ticks":"456"})).unwrap();
        assert!(ledger.instances.is_empty());
        assert!(!ledger.owner_matches_instance(1, 1, 123, 456));
        assert!(!ledger.owner_is_managed(1, 123, 456));
    }

    #[test]
    fn bus_owner_does_not_claim_every_window_or_connection_of_its_pid() {
        let (mut ledger, _) = ledger();
        ledger.instances.get_mut(&1).unwrap().bus_application =
            BusApplication::new("org.luma.BusProbe".into(), ":1.22".into());
        assert_eq!(ledger.instance_for_pid(123, 10), None);
        assert_eq!(ledger.owner_instance(1, 123, 456), None);
        assert!(!ledger.owner_is_managed(1, 123, 456));
        assert!(ledger.owner_matches_instance(1, 1, 123, 456));
    }

    #[test]
    fn birth_floor_and_retirement_prevent_new_connection_pid_matching() {
        let (mut l, _) = ledger();
        assert_eq!(l.instance_for_pid(123, 9), None);
        assert_eq!(l.instance_for_pid(123, 10), Some(1));
        l.instances.get_mut(&1).unwrap().children.push(Process {
            pid: 124,
            start: 457,
            handle: 2,
        });
        // Descendants require an exact connection proof, never numeric PID matching.
        assert_eq!(l.instance_for_pid(124, 11), None);
        l.instances.get_mut(&1).unwrap().retired = true;
        assert_eq!(l.instance_for_pid(123, 11), None);
    }
    #[test]
    fn clean_helper_exit_retains_only_an_issued_service_token() {
        for (exit, desktop, issued, keep) in [
            (Some(0), "org.luma.Fixture.desktop", true, true),
            (Some(0), "org.luma.Fixture.desktop", false, false),
            (Some(0), "helper.desktop", true, false),
            (Some(1), "org.luma.Fixture.desktop", true, false),
            (None, "org.luma.Fixture.desktop", true, false),
        ] {
            let (mut l, mut target) = ledger();
            target.desktop = desktop.into();
            l.instances.get_mut(&1).unwrap().desktop = desktop.into();
            l.plans.get_mut(&target.plan).unwrap().target = target.clone();
            let started = Instant::now();
            let id = l.accept(target, "c".repeat(32), origin(1), started, 0, 1);
            let launch = l.launches.get_mut(&id).unwrap();
            launch.execution = "spawn_once";
            launch.claim = Some(id);
            launch.activation_window_floor = issued.then_some(3);
            let instance = l.instances.get_mut(&1).unwrap();
            instance.status = "exited".into();
            instance.exit_code = exit;
            l.finish_instance_foreground(1);
            assert!(!l.consume_foreground(1, Some(origin(1))));
            l.retire_instance(
                1,
                &json!({"worker_generation":"1","instance_generation":"1","pid":123,"start_ticks":"456"}),
            )
            .unwrap();
            assert!(!l.consume_foreground(1, Some(origin(1))));
            let launch = &l.launches[&id];
            assert_eq!(launch.started, started);
            assert_eq!(
                LaunchIntents::token_foreground(launch, Some(origin(1)), l.choice),
                keep
            );
            assert!(!LaunchIntents::token_foreground(
                launch,
                Some(origin(2)),
                l.choice
            ));
            assert!(l.snapshot().get("service_activation").is_none());
            l.launches.get_mut(&id).unwrap().started = Instant::now() - HOST_TTL;
            assert!(!LaunchIntents::token_foreground(
                &l.launches[&id],
                Some(origin(1)),
                l.choice
            ));
            l.note_choice();
            assert_eq!(l.launches[&id].foreground, "revoked");
        }
    }

    #[test]
    fn only_clean_exit_preserves_a_pending_exec_action_for_its_registered_owner() {
        for (exit_code, expected) in [
            (Some(0), "pending"),
            (Some(1), "revoked"),
            (None, "revoked"),
        ] {
            let (mut l, target) = ledger();
            let (mut original, _) = ledger();
            l.instances
                .insert(2, original.instances.remove(&1).unwrap());
            l.plans.get_mut(&target.plan).unwrap().exec_action_owner = Some(2);
            let launch = l.accept(target, "c".repeat(32), origin(1), Instant::now(), 0, 1);
            l.instances.get_mut(&1).unwrap().exit_code = exit_code;
            l.retire_instance(
                1,
                &json!({"worker_generation": "1", "instance_generation": "1", "pid": 123,
                        "start_ticks": "456"}),
            )
            .unwrap();
            assert_eq!(l.launches[&launch].foreground, expected);
            l.note_choice();
            assert_eq!(l.launches[&launch].foreground, "revoked");
        }
    }

    #[test]
    fn worker_connection_and_generation_are_both_required() {
        let (l, _) = ledger();
        let v = json!({"worker_generation":"1"});
        assert_eq!(l.worker(7, 42, &v), Ok(1));
        assert_eq!(l.worker(8, 42, &v), Err("worker_peer_mismatch"));
        assert_eq!(l.worker(7, 43, &v), Err("worker_peer_mismatch"));
        assert_eq!(
            l.worker(7, 42, &json!({"worker_generation":"2"})),
            Err("worker_generation_mismatch")
        );
    }
    #[test]
    fn plan_target_capacity_and_acceptance_are_checked_before_input_spend() {
        let (mut l, target) = ledger();
        let mut other = target.clone();
        other.desktop = "other.desktop".into();
        assert_eq!(l.check_target(&other), Err("launch_plan_mismatch"));
        l.choice = u64::MAX;
        assert_eq!(l.check_target(&target), Err("launch_capacity"));
        l.choice = 0;
        l.accept(
            target.clone(),
            "c".repeat(32),
            origin(1),
            Instant::now(),
            0,
            1,
        );
        assert_eq!(l.check_target(&target), Err("launch_plan_accepted"));
    }
    #[test]
    fn wire_identities_reject_lossy_numbers_and_hidden_payloads() {
        let mut v = json!({"type":"open_application","plan_id":"a".repeat(32),"worker_generation":"18446744073709551615","instance":"fixture","desktop_id":"fixture.desktop"});
        assert!(LaunchTarget::parse(&v).is_ok());
        v["worker_generation"] = json!(9007199254740993_u64);
        assert!(LaunchTarget::parse(&v).is_err());
        v["worker_generation"] = json!("01");
        assert!(LaunchTarget::parse(&v).is_err());
        v["worker_generation"] = json!("1");
        v["id"] = json!(1);
        assert!(LaunchTarget::parse(&v).is_err());
    }
}
