use super::*;

#[test]
fn unchanged_window_text_keeps_its_storage_and_tracks_truncated_ids() {
    let mut row = json!({});
    let id = "应".repeat(512);
    let title = "😀".repeat(512);
    assert!(update_window_text(&mut row, &id, &title));
    assert_eq!(row["app_id_truncated"], false);
    let original = row["title"].as_str().unwrap().as_ptr();
    assert!(!update_window_text(&mut row, &id, &format!("{title}a")));
    assert_eq!(row["title"].as_str().unwrap().as_ptr(), original);
    assert!(update_window_text(&mut row, &format!("{id}x"), &title));
    assert_eq!(row["app_id_truncated"], true);
    assert_eq!(row["app_id"], id);
    assert_eq!(row["title"], title);
    assert!(!update_window_text(&mut row, &format!("{id}y"), &title));
    assert!(update_window_text(&mut row, &id, &title));
    assert_eq!(row["app_id_truncated"], false);
    assert!(update_window_text(&mut row, "", ""));
    assert_eq!(row["app_id"], "");
    assert_eq!(row["title"], "");
}

#[test]
fn window_text_bounds_apply_to_scalars_even_at_the_utf8_byte_limit() {
    let mut row = json!({});
    for ch in ['a', 'ü', '界', '😀'] {
        let short = ch.to_string().repeat(511);
        assert!(update_window_text(&mut row, &short, &short));
        let prefix = ch.to_string().repeat(512);
        let longer = format!("{prefix}x");
        assert!(update_window_text(&mut row, &longer, &longer));
        assert_eq!(row["app_id"], prefix);
        assert_eq!(row["title"], prefix);
        assert_eq!(row["app_id_truncated"], true);
        assert!(update_window_text(&mut row, &prefix, &prefix));
        assert_eq!(row["app_id_truncated"], false);
        assert!(!update_window_text(&mut row, &prefix, &longer));
    }
}

#[test]
fn window_records_preserve_missing_buffers_and_replace_stale_shapes() {
    let mut row = json!({});
    let buffer = |width: Option<i32>, height: Option<i32>, scale: i32| {
        [
            ("width", json!(width)),
            ("height", json!(height)),
            ("scale", json!(scale)),
        ]
    };
    assert!(update_field(&mut row, "buffer", Value::Null));
    let mut previous = row.clone();
    for next in [
        buffer(None, None, 1),
        buffer(Some(360), Some(240), 1),
        buffer(Some(360), Some(240), 2),
        buffer(Some(360), Some(240), 2),
        buffer(None, None, 2),
    ] {
        let expected = json!({"width":next[0].1, "height":next[1].1, "scale":next[2].1});
        assert_eq!(
            update_record(&mut row, "buffer", next),
            update_field(&mut previous, "buffer", expected)
        );
        assert_eq!(row, previous);
    }
    assert!(update_field(&mut row, "buffer", Value::Null));
    assert_eq!(row["buffer"], Value::Null);
    row["geometry_offset"] = json!({"x": -4, "y": 3, "stale": true});
    let offset = [("x", json!(-4)), ("y", json!(3))];
    assert!(update_record(&mut row, "geometry_offset", offset.clone()));
    assert!(!update_record(&mut row, "geometry_offset", offset));
    assert_eq!(row["geometry_offset"], json!({"x": -4, "y": 3}));
}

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

fn drain(peer: &mut Peer, reader: &mut UnixStream) -> Vec<u8> {
    reader.set_nonblocking(true).unwrap();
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
            return received;
        }
    }
    panic!("control queue did not drain")
}

#[test]
fn streamed_snapshot_keeps_complete_state_between_ordered_replies() {
    let (mut peer, mut reader) = local_peer();
    rustix::net::sockopt::set_socket_send_buffer_size(&peer.stream, 4096).unwrap();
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
    assert!(peer.flush(), "the prefix left a stream pending");
    assert!(peer.flush(), "the first part of the stream fit");
    // A full send buffer must fall back to normal maintenance. Neither a
    // queued stream nor a reply behind it should cause a busy loop.
    assert!((0..16).any(|_| !peer.flush()));
    let pending = peer.snapshot_write.as_ref().unwrap();
    assert!(pending.sent > 0 && pending.sent < wire.body.len());
    let sent = pending.sent;
    assert!(!peer.flush());
    assert_eq!(peer.snapshot_write.as_ref().unwrap().sent, sent);
    assert!(!peer.wants_snapshot(6));
    assert_eq!(peer.queue_snapshot(Some(&wire)), Err("snapshot_pending"));

    let received = drain(&mut peer, &mut reader);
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

#[test]
fn legacy_subscriber_recovers_while_a_streaming_peer_is_backpressured() {
    let (mut legacy, mut lines) = local_peer();
    legacy.snapshot_streams = false;
    let (mut streaming, mut frames) = local_peer();

    // Include both the envelope and the final newline in the one-line limit.
    let encode = |revision, length| {
        SnapshotWire::encode("epoch", revision, &json!({"title":"x".repeat(length)})).unwrap()
    };
    let ordinary = encode(2, 0);
    let padding = MAX_QUEUE - ordinary.body.len();
    let oversized = encode(3, padding + 1);
    let recovered = encode(4, padding);
    let latest = encode(5, 1);
    assert_eq!(oversized.body.len(), MAX_QUEUE + 1);
    assert_eq!(recovered.body.len(), MAX_QUEUE);
    assert!(!oversized.header.is_empty() && recovered.header.is_empty());

    for (peer, reader) in [(&mut legacy, &mut lines), (&mut streaming, &mut frames)] {
        rustix::net::sockopt::set_socket_send_buffer_size(&peer.stream, 4096).unwrap();
        peer.publish_snapshot(2, || Some(&ordinary));
        assert_eq!(drain(peer, reader), ordinary.body);
        peer.publish_snapshot(3, || Some(&oversized));
        peer.flush();
    }
    assert!(streaming.snapshot_write.as_ref().unwrap().sent > 0);

    let reject = |peer: &mut Peer, expected: &str| {
        let request = json!({"command":"snapshot","id":7,"epoch":"epoch"});
        let mut reply = protocol::reply(&request, "epoch", 3);
        peer.answer_snapshot(&request, 3, Some(&oversized), &mut reply);
        assert_eq!(reply["reason"], expected);
        assert_eq!(reply["status"], "rejected");
        peer.queue(&reply);
        format!("{reply}\n").into_bytes()
    };
    let too_large = reject(&mut legacy, "snapshot_too_large");
    let pending = reject(&mut streaming, "snapshot_pending");
    assert_eq!(drain(&mut legacy, &mut lines), too_large);

    // A blocked stream must not delay delivery on the legacy connection.
    legacy.publish_snapshot(4, || Some(&recovered));
    streaming.publish_snapshot(4, || panic!("finish the in-flight frame first"));
    legacy.flush();
    assert!((1..MAX_QUEUE).contains(&legacy.output.len()));
    legacy.publish_snapshot(5, || panic!("finish the in-flight line first"));
    assert_eq!(drain(&mut legacy, &mut lines), recovered.body);
    assert_eq!(
        drain(&mut streaming, &mut frames),
        [&oversized.header[..], &oversized.body, &pending].concat()
    );

    for (peer, reader) in [(&mut legacy, &mut lines), (&mut streaming, &mut frames)] {
        peer.publish_snapshot(5, || Some(&latest));
        assert_eq!(drain(peer, reader), latest.body);
        assert!(!peer.closed && !peer.wants_snapshot(5));
    }
}

#[test]
fn streamed_snapshot_shares_its_last_write_budget_with_queued_replies() {
    let state = json!({"title":"x".repeat(82_000)});
    let wire = SnapshotWire::encode("epoch", 5, &state).unwrap();
    for padding in [0, MAX_QUEUE - 256] {
        let (mut peer, mut reader) = local_peer();
        rustix::net::sockopt::set_socket_send_buffer_size(&peer.stream, MAX_QUEUE * 2).unwrap();
        reader.set_nonblocking(true).unwrap();
        peer.queue_snapshot(Some(&wire)).unwrap();
        let reply = json!({"event":"reply","id":7,"data":"y".repeat(padding)});
        peer.queue(&reply);
        let expected = [
            &wire.header[..],
            &wire.body,
            format!("{reply}\n").as_bytes(),
        ]
        .concat();

        // A short reply fits in the second write. A long reply straddles
        // that boundary and must resume at exactly the first unsent byte.
        let chunks = expected.chunks(MAX_QUEUE);
        let count = chunks.len();
        for (index, chunk) in chunks.enumerate() {
            assert_eq!(peer.flush(), index + 1 < count);
            let mut received = vec![0; chunk.len()];
            reader.read_exact(&mut received).unwrap();
            assert_eq!(received, chunk);
            assert_eq!(
                reader.read(&mut [0]).unwrap_err().kind(),
                io::ErrorKind::WouldBlock
            );
        }
        assert!(peer.wants_snapshot(6));
        assert!(!peer.flush());
    }
}

#[test]
fn only_successful_observations_can_skip_a_second_model_refresh() {
    let ok = json!({"status":"accepted"});
    let mut after = AfterIo::Idle;
    for command in [
        "snapshot",
        "usage_foreground",
        "remote_input_status",
        "remote_keyboard_layout_status",
    ] {
        after.observe(command, &ok);
        assert_eq!(after, AfterIo::Publish);
    }
    after.observe(
        "snapshot",
        &json!({"status":"rejected","reason":"stale_epoch"}),
    );
    assert_eq!(after, AfterIo::Refresh);
    for command in [
        "hello",
        "subscribe",
        "register_shell",
        "remote_keyboard_layout_commit",
        "remote_input_begin_retire",
        "remote_seat_input",
        "unknown",
    ] {
        let mut mixed = AfterIo::Publish;
        mixed.observe(command, &ok);
        assert_eq!(mixed, AfterIo::Refresh);
        mixed.observe("snapshot", &ok);
        assert_eq!(mixed, AfterIo::Refresh);
    }
}

#[test]
fn pending_reads_do_not_extend_the_authentication_deadline() {
    let (mut peer, mut client) = local_peer();
    peer.authenticated = false;
    peer.connected -= Duration::from_secs(3);
    client.write_all(b"{\"command\":\"snapshot\"}\n").unwrap();
    let _ = peer.read();
    assert!(peer.closed);
}

#[test]
fn read_only_turn_offers_latest_snapshot_only_after_previous_output_drains() {
    let (mut peer, mut client) = local_peer();
    rustix::net::sockopt::set_socket_send_buffer_size(&peer.stream, 4096).unwrap();
    let first = SnapshotWire::encode("e", 2, &json!({"title":"x".repeat(MAX_QUEUE)})).unwrap();
    peer.publish_snapshot(2, || Some(&first));
    peer.flush();
    assert!(peer.snapshot_write.as_ref().unwrap().sent > 0);
    let mut after = AfterIo::Idle;
    let reply = json!({"status":"accepted"});
    after.observe("usage_foreground", &reply);
    assert_eq!(after, AfterIo::Publish);
    peer.queue(&reply);
    peer.publish_snapshot(3, || panic!("the old snapshot is still pending"));
    assert_eq!(
        drain(&mut peer, &mut client),
        [
            &first.header[..],
            &first.body,
            format!("{reply}\n").as_bytes()
        ]
        .concat()
    );
    let latest = SnapshotWire::encode("e", 4, &json!({})).unwrap();
    peer.publish_snapshot(4, || Some(&latest));
    peer.publish_snapshot(4, || panic!("do not send the same revision twice"));
    assert_eq!(drain(&mut peer, &mut client), latest.body);
}

#[test]
fn root_changes_update_later_fields_and_withdraw_optional_panels() {
    let mut model = Value::Null;
    for (connected, panel, expect) in [
        (true, Some(json!({"active": true})), true),
        (true, Some(json!({"active": true})), false),
        (false, None, true),
        (false, None, false),
        (false, Some(json!({"active": false})), true),
        (false, None, true),
    ] {
        let mut changed = false;
        update_model_fields!(model, changed, {
            "shell_connected": connected,
            "input_method_connected": !connected,
        });
        for key in ["overview", "grouped_work", "screen_keyboard"] {
            changed |= update_optional_field(&mut model, key, panel.clone());
            assert_eq!(model.get(key), panel.as_ref());
        }
        assert_eq!(model["shell_connected"], connected);
        assert_eq!(model["input_method_connected"], !connected);
        assert_eq!(changed, expect);
    }
}
