//! A software frame can take longer than an entire XWM round trip. Let
//! already readable sources dispatch first, without waiting for another poll.
use smithay::{
    backend::winit::WinitEvent,
    reexports::calloop::{Idle, LoopHandle},
};
use std::{cell::RefCell, rc::Rc};

pub(super) fn after_ready_sources<S: 'static>(
    handle: impl FnMut(WinitEvent, &mut S) + 'static,
    defer: fn(&S) -> Option<&LoopHandle<'static, S>>,
) -> impl FnMut(WinitEvent, &mut S) {
    let handle = Rc::new(RefCell::new(handle));
    let mut pending: Option<Idle<'static>> = None;
    move |event, state| {
        if matches!(event, WinitEvent::Redraw | WinitEvent::CloseRequested) {
            // A new synchronous redraw also supersedes a queued one.
            if let Some(previous) = pending.take() {
                previous.cancel();
            }
            if matches!(event, WinitEvent::Redraw) {
                if let Some(event_loop) = defer(state) {
                    let handle = handle.clone();
                    pending = Some(event_loop.insert_idle(move |state| {
                        // The scene may have locked or changed size since the request.
                        handle.borrow_mut()(WinitEvent::Redraw, state);
                    }));
                    return;
                }
            }
        }
        handle.borrow_mut()(event, state);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use smithay::reexports::calloop::{ping::make_ping, EventLoop};
    use std::time::Duration;
    use WinitEvent::{CloseRequested, Focus, Redraw};

    struct Scene {
        events: LoopHandle<'static, Scene>,
        defer: bool,
        locked: bool,
        log: Vec<&'static str>,
    }

    fn scene() -> (EventLoop<'static, Scene>, Scene) {
        let event_loop = EventLoop::try_new().unwrap();
        let scene = Scene {
            events: event_loop.handle(),
            defer: true,
            locked: false,
            log: Vec::new(),
        };
        (event_loop, scene)
    }

    fn dispatch() -> impl FnMut(WinitEvent, &mut Scene) {
        after_ready_sources(
            |event, scene: &mut Scene| {
                scene.log.push(match event {
                    Redraw if scene.locked => "locked",
                    Redraw => "draw",
                    Focus(_) => "focus",
                    CloseRequested => "close",
                    _ => unreachable!(),
                })
            },
            |scene| (scene.defer && !scene.locked).then_some(&scene.events),
        )
    }

    #[test]
    fn draws_once_after_ready_sources_in_the_same_dispatch() {
        let (mut events, mut scene) = scene();
        let mut send = dispatch();
        let (ping, source) = make_ping().unwrap();
        scene
            .events
            .insert_source(source, |_, _, scene| scene.log.push("reply"))
            .unwrap();
        send(Redraw, &mut scene);
        send(Focus(false), &mut scene);
        send(Redraw, &mut scene);
        assert_eq!(scene.log, ["focus"]);
        ping.ping();
        events.dispatch(Duration::ZERO, &mut scene).unwrap();
        assert_eq!(scene.log, ["focus", "reply", "draw"]);
        send(Redraw, &mut scene);
        events.dispatch(Duration::ZERO, &mut scene).unwrap();
        assert_eq!(scene.log, ["focus", "reply", "draw", "draw"]);
    }

    #[test]
    fn immediate_redraw_and_close_each_replace_a_queued_frame() {
        for (event, outcome) in [(Redraw, "draw"), (CloseRequested, "close")] {
            let (mut events, mut scene) = scene();
            let mut send = dispatch();
            send(Redraw, &mut scene);
            scene.defer = false;
            send(event, &mut scene);
            assert_eq!(scene.log, [outcome]);
            events.dispatch(Duration::ZERO, &mut scene).unwrap();
            assert_eq!(scene.log, [outcome]);
        }
    }

    #[test]
    fn a_lock_before_idle_is_seen_by_the_queued_frame() {
        let (mut events, mut scene) = scene();
        let mut send = dispatch();
        send(Redraw, &mut scene);
        scene.locked = true;
        events.dispatch(Duration::ZERO, &mut scene).unwrap();
        assert_eq!(scene.log, ["locked"]);
        send(Redraw, &mut scene);
        assert_eq!(scene.log, ["locked", "locked"]);
    }
}
