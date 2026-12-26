use super::*;

#[test]
fn reused_window_fields_report_changes_and_clear_optional_metadata() {
    let mut window = json!({"id": 5, "gtk_menu": {"path": "/menu"}, "buffer": null});
    assert!(!update_field(&mut window, "buffer", Value::Null));
    assert!(!update_optional_field(&mut window, "explicit_srgb", None));
    assert!(update_field(&mut window, "id", json!(6)));
    assert!(update_optional_field(&mut window, "gtk_menu", None));
    assert!(update_optional_field(
        &mut window,
        "explicit_srgb",
        Some(json!(true))
    ));
    assert_eq!(
        window,
        json!({"id": 6, "explicit_srgb": true, "buffer": null})
    );
}

#[test]
fn tile_refusals_refresh_every_direction_and_legacy_aliases() {
    use crate::tiling::Tile;

    let mut window = json!({});
    assert!(update_tile_refusals(&mut window, |_| None));
    assert_eq!(
        window["tile_refusals"].as_object().unwrap().len(),
        Tile::ALL.len()
    );
    assert!(!update_tile_refusals(&mut window, |_| None));
    for current in Tile::ALL {
        assert!(update_tile_refusals(&mut window, |tile| {
            (tile == current).then_some("minimum_size")
        }));
        for tile in Tile::ALL {
            assert_eq!(
                window["tile_refusals"][tile.name()],
                json!((tile == current).then_some("minimum_size"))
            );
        }
        assert_eq!(window["tile_left_refusal"], window["tile_refusals"]["left"]);
        assert_eq!(
            window["tile_right_refusal"],
            window["tile_refusals"]["right"]
        );
    }
    assert!(update_tile_refusals(&mut window, |_| None));
    assert!(!update_tile_refusals(&mut window, |_| None));
}

fn local_peer() -> (Peer, UnixStream) {
    let (stream, reader) = UnixStream::pair().unwrap();
    stream.set_nonblocking(true).unwrap();
    reader
        .set_read_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    (
        Peer {
            id: 1,
            stream,
            input_wake: None,
            pid: 1,
            input: Vec::new(),
            output: Vec::new(),
            snapshot_write: None,
            snapshot_streams: true,
            authenticated: true,
            subscribed_revision: Some(1),
            subscribed_lock: None,
            shell: false,
            input_method: false,
            closed: false,
            connected: Instant::now(),
        },
        reader,
    )
}

#[test]
fn flushes_existing_frames_in_wire_order_before_the_queue_overflows() {
    let (mut peer, mut reader) = local_peer();
    let frames = [json!("x".repeat(40000)), json!("y".repeat(40000))];
    for frame in &frames {
        peer.queue(frame);
    }
    assert!(!peer.closed);
    peer.flush();
    let expected = frames
        .iter()
        .map(|frame| format!("{frame}\n"))
        .collect::<String>();
    let mut received = vec![0; expected.len()];
    reader.read_exact(&mut received).unwrap();
    assert_eq!(received, expected.as_bytes());
}

#[test]
fn enforces_the_frame_limit_including_the_delimiter() {
    let (mut peer, _reader) = local_peer();
    peer.queue(&json!("x".repeat(MAX_QUEUE - 3)));
    assert!(!peer.closed);
    assert_eq!(peer.output.len(), MAX_QUEUE);
    peer.queue(&json!("x".repeat(MAX_QUEUE - 2)));
    assert!(peer.closed);
}

#[test]
fn subscription_waits_for_queued_bytes_before_taking_the_latest_revision() {
    let (mut peer, _reader) = local_peer();
    peer.queue(&json!({"event":"reply"}));
    assert!(!peer.wants_snapshot(2));
    peer.flush();
    assert!(peer.wants_snapshot(3));
    peer.subscribed_revision = Some(3);
    assert!(!peer.wants_snapshot(3));
}

#[test]
fn streamed_snapshot_keeps_complete_state_between_ordered_replies() {
    let (mut peer, mut reader) = local_peer();
    rustix::net::sockopt::set_socket_send_buffer_size(&peer.stream, 4096).unwrap();
    reader.set_nonblocking(true).unwrap();
    let state = json!({"windows":[{"title":"😀".repeat(38000)}]});
    let wire = SnapshotWire::encode("epoch", 5, &state).unwrap();
    let header: Value = serde_json::from_slice(&wire.header).unwrap();
    assert_eq!(header["bytes"], wire.body.len());
    assert_eq!(header["revision"], 5);
    let decoded: Value = serde_json::from_slice(&wire.body).unwrap();
    assert_eq!(decoded["state"], state);

    let before = json!({"event":"reply", "id":7});
    let after = json!({"event":"reply", "id":8});
    peer.queue(&before);
    peer.queue_snapshot(Some(&wire)).unwrap();
    peer.queue(&after);
    for _ in 0..4 {
        peer.flush();
    }
    let pending = peer.snapshot_write.as_ref().unwrap();
    assert!(pending.sent > 0 && pending.sent < wire.body.len());
    assert!(!peer.wants_snapshot(6));
    assert_eq!(peer.queue_snapshot(Some(&wire)), Err("snapshot_pending"));

    let mut received = Vec::new();
    for _ in 0..128 {
        peer.flush();
        let mut bytes = [0; 8192];
        loop {
            match reader.read(&mut bytes) {
                Ok(size) if size > 0 => received.extend_from_slice(&bytes[..size]),
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => break,
                other => panic!("unexpected read result: {other:?}"),
            }
        }
        if peer.snapshot_write.is_none() && peer.output.is_empty() {
            break;
        }
    }
    assert_eq!(
        received,
        [
            format!("{before}\n").as_bytes(),
            &wire.header,
            &wire.body,
            format!("{after}\n").as_bytes()
        ]
        .concat()
    );
    assert!(!peer.closed && peer.wants_snapshot(6));
}

#[test]
fn snapshot_limits_leave_legacy_peers_connected() {
    let (mut peer, _reader) = local_peer();
    peer.snapshot_streams = false;
    let ordinary = SnapshotWire::encode("epoch", 1, &json!({"windows":[]})).unwrap();
    assert!(ordinary.header.is_empty());
    let streamed =
        SnapshotWire::encode("epoch", 2, &json!({"text":"x".repeat(MAX_QUEUE)})).unwrap();
    assert_eq!(
        peer.queue_snapshot(Some(&streamed)),
        Err("snapshot_too_large")
    );
    assert!(SnapshotWire::encode("epoch", 3, &json!({"text":"x".repeat(MAX_SNAPSHOT)})).is_none());
    assert!(peer.queue_snapshot(Some(&ordinary)).is_ok());
    assert_eq!(peer.output, ordinary.body);
    assert!(!peer.closed);
}
