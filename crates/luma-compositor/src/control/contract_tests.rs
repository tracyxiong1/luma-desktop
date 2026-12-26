use super::*;
use crate::remote_seat_events::RemoteEvent;

fn samples() -> Value {
    serde_json::from_str(include_str!("../../../../tests/fixtures/control-v1.json")).unwrap()
}

fn peer() -> (Peer, UnixStream) {
    let (stream, reader) = UnixStream::pair().unwrap();
    stream.set_nonblocking(true).unwrap();
    reader
        .set_read_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    (Peer::new(1, 1, stream), reader)
}

#[test]
fn hello_negotiates_streams_without_requiring_them() {
    let sample = samples();
    let mut request = sample["hello"].clone();
    let token = sample["hello"]["token"].as_str().unwrap();
    assert!(
        protocol::Hello::authenticate(&request, token)
            .unwrap()
            .snapshot_streams
    );
    let mut reply = protocol::reply(&request, "core-1", 4);
    reply["status"] = json!("accepted");
    assert_eq!(reply, sample["hello_reply"]);
    request.as_object_mut().unwrap().remove("snapshot_streams");
    assert!(
        !protocol::Hello::authenticate(&request, token)
            .unwrap()
            .snapshot_streams
    );
    assert!(protocol::Hello::authenticate(&request, "invalid").is_none());
    request["version"] = json!(2);
    assert!(protocol::Hello::authenticate(&request, token).is_none());
    assert_eq!(json!(RETIRED_MUTATIONS), sample["retired"]);
}

#[test]
fn streamed_snapshot_counts_the_delimiter_and_keeps_the_same_envelope() {
    let mut sample = samples();
    sample["snapshot"]["state"]["windows"] = json!([{"title":"x".repeat(MAX_QUEUE)}]);
    let wire = SnapshotWire::encode("core-1", 4, &sample["snapshot"]["state"]).unwrap();
    assert_eq!(
        serde_json::from_slice::<Value>(&wire.header).unwrap(),
        sample["stream_header"]
    );
    assert_eq!(wire.body.len(), sample["stream_header"]["bytes"]);
    assert_eq!(wire.body.last(), Some(&b'\n'));
    assert_eq!(
        serde_json::from_slice::<Value>(&wire.body).unwrap(),
        sample["snapshot"]
    );
}

#[test]
fn subscription_skips_oversized_updates_and_recovers_in_order() {
    let sample = samples();
    for streams in [false, true] {
        let (mut peer, mut reader) = peer();
        peer.snapshot_streams = streams;
        let state = &sample["snapshot"]["state"];
        let first = SnapshotWire::encode("core-1", 4, state).unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&first.body).unwrap(),
            sample["snapshot"]
        );
        let mut reply = protocol::reply(&sample["subscribe"], "core-1", 4);
        peer.answer_snapshot(true, 4, Some(&first), &mut reply);
        assert_eq!(reply, sample["subscribe_reply"]);
        peer.queue(&reply);
        peer.publish_snapshot(5, || panic!("queued snapshots must drain first"));
        peer.flush();
        let limit = if streams { MAX_SNAPSHOT } else { MAX_QUEUE };
        let large = SnapshotWire::encode("core-1", 6, &json!({"title":"x".repeat(limit)}));
        assert_eq!(large.is_none(), streams);
        peer.publish_snapshot(6, || large.as_ref());
        peer.publish_snapshot(6, || panic!("do not retry an oversized revision"));
        assert!(peer.output.is_empty() && peer.snapshot_write.is_none());
        let mut rejected = protocol::reply(&json!({"id":3,"command":"snapshot"}), "core-1", 6);
        peer.answer_snapshot(false, 6, large.as_ref(), &mut rejected);
        assert_eq!(rejected["status"], "rejected");
        assert_eq!(rejected["reason"], "snapshot_too_large");
        peer.queue(&rejected);
        peer.publish_snapshot(7, || panic!("preserve the queued rejection"));
        peer.flush();
        let latest = SnapshotWire::encode("core-1", 8, state).unwrap();
        peer.publish_snapshot(8, || Some(&latest));
        peer.flush();
        assert!(!peer.closed);
        let expected = [
            &first.body[..],
            format!("{reply}\n").as_bytes(),
            format!("{rejected}\n").as_bytes(),
            &latest.body[..],
        ]
        .concat();
        let mut bytes = vec![0; expected.len()];
        reader.read_exact(&mut bytes).unwrap();
        assert_eq!(bytes, expected);
    }
}

fn sample_status() -> protocol::RuntimeStatus {
    protocol::RuntimeStatus {
        remote_input: protocol::RemoteStatus { enabled: true },
        session_lock: "locker_unavailable",
        sleep_lock: "awake",
        locker_retry_available: true,
    }
}

#[test]
fn runtime_and_legacy_status_work_without_collecting_diagnostics() {
    let sample = samples();
    let status = sample_status();
    for enabled in [true, false] {
        let mut reply = protocol::reply(&sample["status"], "core-1", 4);
        status.write(&mut reply, "runtime_status", enabled, |_| {
            panic!("unexpected diagnostics")
        });
        assert_eq!(reply, sample["status_reply"]);
        let mut metrics = protocol::reply(&sample["status"], "core-1", 4);
        status.write(&mut metrics, "metrics", enabled, |reply| {
            assert!(enabled);
            reply["rendered_frames"] = json!(42);
        });
        assert_eq!(metrics["remote_input"]["enabled"], true);
        assert_eq!(metrics["locker_retry_available"], true);
        assert_eq!(metrics["rendered_frames"].is_number(), enabled);
        assert_eq!(metrics["diagnostics_enabled"] == false, !enabled);
    }
}

// Derive the required fields and scalar types from the actual serialized
// envelopes. Clients may ignore new fields. Request IDs are opaque in v1.
fn response_schema(message: &Value) -> Value {
    let mut properties = serde_json::Map::new();
    for (key, value) in message.as_object().unwrap() {
        let schema = match key.as_str() {
            "id" => json!({}),
            "event" | "version" | "status" => json!({"const":value}),
            "bytes" => json!({"type":"integer","minimum":MAX_QUEUE+1,"maximum":MAX_SNAPSHOT}),
            "revision" => json!({"type":"integer","minimum":0,"maximum":u64::MAX}),
            "state" => json!({"type":"object"}),
            _ if value.is_boolean() => json!({"type":"boolean"}),
            _ if value.is_string() => json!({"type":"string"}),
            _ if value.is_object() => response_schema(value),
            _ => panic!("specify the wire type of {key}"),
        };
        properties.insert(key.clone(), schema);
    }
    json!({"type":"object","required":properties.keys().collect::<Vec<_>>(),"properties":properties})
}

#[test]
fn exported_response_schema_matches_the_wire() {
    let state = json!({});
    let snapshot = protocol::Snapshot::new("core-1", 4, &state);
    let mut reply = protocol::reply(&samples()["status"], "core-1", 4);
    sample_status().write(&mut reply, "runtime_status", false, |_| unreachable!());
    let schema = json!({
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "Luma v1 snapshots, stream headers and accepted runtime status replies",
        "$defs": {
            "snapshot": response_schema(&json!(snapshot)),
            "snapshot_stream": response_schema(&json!(snapshot.header(MAX_QUEUE+1))),
            "runtime_status": response_schema(&reply),
        },
        "oneOf": [
            {"$ref":"#/$defs/snapshot"},
            {"$ref":"#/$defs/snapshot_stream"},
            {"$ref":"#/$defs/runtime_status"},
        ],
    });
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures/control-v1.schema.json");
    let expected = serde_json::to_string_pretty(&schema).unwrap() + "\n";
    if std::env::var("LUMA_WRITE_CONTROL_SCHEMA").as_deref() == Ok("1") {
        std::fs::write(&path, &expected).unwrap();
    }
    assert_eq!(std::fs::read_to_string(path).unwrap(), expected);
}

#[test]
fn seat_batches_accept_gateway_events_and_reject_an_invalid_suffix() {
    let events = samples()["seat_input"]["events"].clone();
    let batch = RemoteEvent::parse_batch(&events).unwrap();
    assert!(matches!(
        batch.as_slice(),
        [
            RemoteEvent::Keysym {
                keysym: 97,
                pressed: true
            },
            RemoteEvent::Pointer {
                x: 420,
                y: 60,
                mask: 1
            },
            RemoteEvent::Scroll {
                x: 420,
                y: 60,
                dx: -32,
                dy: 160
            },
            RemoteEvent::Keysym {
                keysym: 97,
                pressed: false
            }
        ]
    ));
    let key = json!({"kind":"key", "keycode":38, "pressed":true});
    assert_eq!(
        RemoteEvent::parse_batch(&json!(vec![&key; 64]))
            .unwrap()
            .len(),
        64
    );
    for bad in [json!([]), json!(vec![&key; 65])] {
        assert_eq!(
            RemoteEvent::parse_batch(&bad).err(),
            Some("invalid_remote_seat_batch")
        );
    }
    for (bad, reason) in [
        (
            json!({"kind":"key", "keycode":201, "pressed":true}),
            "invalid_remote_seat_keycode",
        ),
        (
            json!({"kind":"pointer", "x":1, "y":2, "mask":0, "extra":true}),
            "invalid_remote_seat_event",
        ),
        (
            json!({"kind":"scroll", "x":1, "y":2, "dx":801, "dy":0}),
            "invalid_remote_seat_event",
        ),
    ] {
        assert_eq!(
            RemoteEvent::parse_batch(&json!([key, bad])).err(),
            Some(reason)
        );
    }
}
