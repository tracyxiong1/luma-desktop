//! Real button routing through the Luma seat on the private wl_shm display.
use super::*;
use crate::{grabs::resize_grab::ResizeEdge, xdg_decoration::frame_rect};
use smithay::{
    backend::input::ButtonState,
    input::pointer::MotionEvent,
    utils::{Logical, Point, SERIAL_COUNTER},
};

fn point(s: &mut Luma, location: Point<f64, Logical>) {
    let pointer = s.seat.get_pointer().unwrap();
    s.cursor.inside = true;
    let under = s.surface_under(location);
    s.ssd_motion(under.is_none().then_some(location));
    pointer.motion(
        s,
        under,
        &MotionEvent {
            location,
            serial: SERIAL_COUNTER.next_serial(),
            time: 10,
        },
    );
    pointer.frame(s);
}

fn button(s: &mut Luma, state: ButtonState) {
    s.route_pointer_button(0x110, state, 20, None);
}

fn closes(p: &mut Peer, s: &mut Luma) -> usize {
    p.events(s)
        .iter()
        .filter(|(id, op, _)| (*id, *op) == (TOP, 1))
        .count()
}

#[test]
fn close_is_bound_to_the_original_press_without_crossing_client_grabs() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let (mut p, window) = mapped_fixture(&mut s);
    let bar = frame_rect(&s, &window).unwrap();
    let close = (bar.loc + Point::from((22, 19))).to_f64();
    let body = (bar.loc + Point::from((22, 90))).to_f64();
    point(&mut s, close);
    assert_eq!(s.ssd_feedback(&window), (true, None));
    button(&mut s, ButtonState::Pressed);
    assert_eq!(s.ssd_feedback(&window), (true, Some(0)));
    point(&mut s, body);
    button(&mut s, ButtonState::Released);
    assert_eq!(closes(&mut p, &mut s), 0);

    button(&mut s, ButtonState::Pressed);
    point(&mut s, close);
    button(&mut s, ButtonState::Released);
    assert_eq!(closes(&mut p, &mut s), 0);

    button(&mut s, ButtonState::Pressed);
    button(&mut s, ButtonState::Released);
    assert_eq!(closes(&mut p, &mut s), 1);

    button(&mut s, ButtonState::Pressed);
    // Drop the decoration and keep the toplevel mapped. The old release
    // must not close it or be delivered to its client.
    p.request(DEC, 0, &[]);
    p.request(ROOT, 6, &[]);
    assert_eq!(closes(&mut p, &mut s), 0);
    assert!(frame_rect(&s, &window).is_none());
    button(&mut s, ButtonState::Released);
    assert_eq!(closes(&mut p, &mut s), 0);
    assert!(s.pressed_pointer_buttons.is_empty());
}

#[test]
fn all_eight_resize_edges_respect_the_client_input_region() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let (_p, window) = mapped_fixture(&mut s);
    let bar = frame_rect(&s, &window).unwrap();
    let h = bar.size.h + window.geometry().size.h;
    let w = bar.size.w;
    for (x, y, edge) in [
        (-1, 100, ResizeEdge::LEFT),
        (w, 100, ResizeEdge::RIGHT),
        (100, -1, ResizeEdge::TOP),
        (100, h, ResizeEdge::BOTTOM),
        (-1, -1, ResizeEdge::TOP_LEFT),
        (w, -1, ResizeEdge::TOP_RIGHT),
        (-1, h, ResizeEdge::BOTTOM_LEFT),
        (w, h, ResizeEdge::BOTTOM_RIGHT),
    ] {
        let pos = (bar.loc + Point::from((x, y))).to_f64();
        let (owner, actual) = s.frame_resize_border_at(pos).unwrap();
        assert_eq!(owner, &window);
        assert_eq!(actual, edge);
    }
    let first_content_pixel = (bar.loc + Point::from((0, bar.size.h))).to_f64();
    assert!(s.frame_resize_border_at(first_content_pixel).is_none());
    assert!(s.surface_under(first_content_pixel).is_some());
}

#[test]
fn touch_does_not_revive_after_decoration_destroy() {
    let mut event_loop = EventLoop::try_new().unwrap();
    let mut s = Luma::new(&mut event_loop, Display::new().unwrap(), Default::default()).unwrap();
    let (mut p, window) = mapped_fixture(&mut s);
    let bar = frame_rect(&s, &window).unwrap();
    let close = (bar.loc + Point::from((22, 19))).to_f64();
    let slot = Some(0).into();
    s.touch_down(slot, Some(close), 10);
    assert!(s.touch_sequence.caption.is_some());
    s.touch_up(slot, 30);
    assert_eq!(closes(&mut p, &mut s), 1);
    s.touch_down(slot, Some(close), 50);
    assert!(s.touch_sequence.caption.is_some());
    p.request(DEC, 0, &[]);
    p.request(ROOT, 6, &[]);
    assert_eq!(closes(&mut p, &mut s), 0);
    assert!(s.touch_sequence.caption.is_none());
    s.touch_up(slot, 70);
    assert_eq!(closes(&mut p, &mut s), 0);
}
