//! Remote software output still has a heartbeat for housekeeping and
//! polling peers. When the scene is quiet, leave the loop asleep for longer.
//! Wayland commits and interactive control peers have their own wakeups.
use super::FRAME_INTERVAL;
use smithay::reexports::calloop::{
    self,
    timer::{TimeoutAction, Timer},
    Dispatcher, EventLoop,
};
use std::{cell::Cell, rc::Rc, time::Duration};

const QUIET_INTERVAL: Duration = Duration::from_millis(100);

pub(super) fn install<T: 'static>(
    events: &mut EventLoop<'static, T>,
    mut tick: impl FnMut(&mut T) + 'static,
    quiet: impl Fn(&T) -> bool + 'static,
) -> calloop::Result<impl Fn(&T)> {
    let quiet = Rc::new(quiet);
    let parked = Rc::new(Cell::new(false));
    let timer = Dispatcher::new(Timer::from_duration(FRAME_INTERVAL), {
        let quiet = quiet.clone();
        let parked = parked.clone();
        move |_, _, state: &mut T| {
            tick(state);
            parked.set(quiet(state));
            TimeoutAction::ToDuration(if parked.get() {
                QUIET_INTERVAL
            } else {
                FRAME_INTERVAL
            })
        }
    });
    let handle = events.handle();
    let token = handle.register_dispatcher(timer.clone())?;
    Ok(move |state: &T| {
        // Called after all ready sources and the control pump. Only the first
        // wake needs to rearm the timer. Subsequent dispatches must not keep
        // pushing the next frame into the future.
        if parked.get() && !quiet(state) {
            timer.as_source_mut().set_duration(Duration::ZERO);
            if let Err(error) = handle.update(&token) {
                tracing::error!(%error, "Could not resume frame timer");
            } else {
                parked.set(false);
            }
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[derive(Default)]
    struct Scene {
        idle: bool,
        ticks: usize,
        checks: Cell<usize>,
    }

    impl Scene {
        fn quiet(&self) -> bool {
            self.checks.set(self.checks.get() + 1);
            self.idle
        }
    }

    #[test]
    fn damage_wakes_a_quiet_scene_before_the_next_heartbeat() {
        let mut events = EventLoop::try_new().unwrap();
        let mut scene = Scene {
            idle: true,
            ..Scene::default()
        };
        let resume = install(&mut events, |s: &mut Scene| s.ticks += 1, Scene::quiet).unwrap();
        // Let the first frame enter the quiet interval.
        events.dispatch(Duration::from_secs(1), &mut scene).unwrap();
        assert_eq!(scene.ticks, 1);
        resume(&scene);
        assert_eq!(scene.checks.get(), 2);
        // An input/Wayland source made progress in a different dispatch.
        scene.idle = false;
        resume(&scene);
        resume(&scene);
        events.dispatch(Duration::ZERO, &mut scene).unwrap();
        assert_eq!(scene.ticks, 2);
        // Once active, dispatches must leave the recurring timer alone.
        assert_eq!(scene.checks.get(), 4);
        resume(&scene);
        assert_eq!(scene.checks.get(), 4);
    }

    #[test]
    fn a_maintenance_tick_that_creates_work_keeps_frame_cadence() {
        let mut events = EventLoop::try_new().unwrap();
        let mut scene = Scene {
            idle: true,
            ..Scene::default()
        };
        let resume = install(
            &mut events,
            |s: &mut Scene| {
                s.ticks += 1;
                s.idle = false;
            },
            Scene::quiet,
        )
        .unwrap();
        events.dispatch(Duration::from_secs(1), &mut scene).unwrap();
        resume(&scene);
        assert_eq!(scene.checks.get(), 1);
        assert_eq!(scene.ticks, 1);
    }
}
