//! Isolated lifetime probe using the exact Smithay rlib of the running core.
use smithay::{
    reexports::x11rb::{
        connection::Connection,
        protocol::{
            xproto::{ConnectionExt, CreateWindowAux, WindowClass},
            Event,
        },
        rust_connection::RustConnection,
        COPY_DEPTH_FROM_PARENT, COPY_FROM_PARENT,
    },
    utils::x11rb::X11Source,
};
use std::{
    fs,
    io::{self, BufRead, Write},
    path::PathBuf,
    sync::{Arc, Mutex},
};

struct State {
    path: PathBuf,
    phase: &'static str,
    prepared: usize,
    reply_errors: usize,
}

impl State {
    fn save(&self) {
        let temporary = self.path.with_extension("tmp");
        fs::write(
            &temporary,
            format!(
                "{{\"phase\":\"{}\",\"prepared\":{},\"reply_errors\":{}}}\n",
                self.phase, self.prepared, self.reply_errors
            ),
        )
        .unwrap();
        fs::rename(temporary, &self.path).unwrap();
    }
}

fn prepare_event(
    event: Event,
    connection: &RustConnection,
    state: &Mutex<State>,
    reply: bool,
) -> Event {
    {
        let mut value = state.lock().unwrap();
        value.prepared += 1;
        value.save();
    }
    if reply {
        let failed = match connection.get_input_focus() {
            Ok(cookie) => cookie.reply().is_err(),
            Err(_) => true,
        };
        if failed {
            let mut value = state.lock().unwrap();
            value.reply_errors += 1;
            value.save();
        }
    }
    event
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let arguments: Vec<_> = std::env::args().skip(1).collect();
    if arguments.len() != 2
        || !["legacy", "shutdown"].contains(&arguments[0].as_str())
        || !["event", "reply", "channel-full"].contains(&arguments[1].as_str())
    {
        return Err("Expected legacy|shutdown event|reply|channel-full".into());
    }
    let policy = &arguments[0];
    let reader_state = &arguments[1];
    let state = Arc::new(Mutex::new(State {
        path: std::env::var("LUMA_SOURCE_DROP_STATE_LOG")?.into(),
        phase: "ready",
        prepared: 0,
        reply_errors: 0,
    }));
    let (connection, screen) = smithay::reexports::x11rb::connect(None)?;
    let root = connection.setup().roots[screen].root;
    let window = connection.generate_id()?;
    connection
        .create_window(
            COPY_DEPTH_FROM_PARENT,
            window,
            root,
            0,
            0,
            1,
            1,
            0,
            WindowClass::INPUT_OUTPUT,
            COPY_FROM_PARENT,
            &CreateWindowAux::new(),
        )?
        .check()?;
    let atom = connection
        .intern_atom(false, b"_LUMA_SOURCE_DROP_WAKE")?
        .reply()?
        .atom;
    let source = if reader_state == "event" {
        X11Source::new(Arc::new(connection), window, atom)
    } else {
        let worker_state = Arc::clone(&state);
        let reply = reader_state == "reply";
        X11Source::with_preprocessor(
            Arc::new(connection),
            window,
            atom,
            move |event, connection| prepare_event(event, connection, &worker_state, reply),
        )
    };
    let source = if policy == "shutdown" {
        source.with_connection_shutdown()
    } else {
        source
    };
    state.lock().unwrap().save();
    println!("{{\"seq\":1,\"phase\":\"ready\",\"window\":{window},\"trigger_atom\":{atom},\"policy\":\"{policy}\",\"reader_state\":\"{reader_state}\"}}");
    io::stdout().flush()?;
    let command = io::stdin()
        .lock()
        .lines()
        .next()
        .ok_or("Expected drop command")??;
    if command != "drop" {
        return Err("Expected drop command".into());
    }
    println!("{{\"seq\":2,\"phase\":\"dropping\"}}");
    io::stdout().flush()?;
    {
        let mut value = state.lock().unwrap();
        value.phase = "dropping";
        value.save();
    }
    drop(source);
    {
        let mut value = state.lock().unwrap();
        value.phase = "dropped";
        value.save();
    }
    println!("{{\"seq\":3,\"phase\":\"dropped\"}}");
    io::stdout().flush()?;
    Ok(())
}
