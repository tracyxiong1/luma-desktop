//! Save only workspace topology. Wayland objects and focus are session-local.
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    fs::{self, File, OpenOptions},
    io::{self, Read, Write},
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
    sync::{Arc, Condvar, Mutex},
    thread::{self, JoinHandle},
};

use crate::workspaces::MAX_WORKSPACES;

const VERSION: u32 = 1;
const MAX_BYTES: usize = 4096;

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Layout {
    version: u32,
    pub(crate) ids: Vec<u64>,
    pub(crate) active: u64,
    pub(crate) next: u64,
}

impl Layout {
    pub(crate) fn new(ids: &[u64], active: u64, next: u64) -> Self {
        Self {
            version: VERSION,
            ids: ids.to_vec(),
            active,
            next,
        }
    }

    pub(crate) fn load(path: &Path) -> io::Result<Option<Self>> {
        use rustix::fs::{open, Mode, OFlags};
        let file = match open(
            path,
            OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC,
            Mode::empty(),
        ) {
            Ok(fd) => File::from(fd),
            Err(error) if error == rustix::io::Errno::NOENT => return Ok(None),
            Err(error) => return Err(error.into()),
        };
        if !file.metadata()?.is_file() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "workspace layout must be a regular file",
            ));
        }
        let mut bytes = Vec::new();
        file.take((MAX_BYTES + 1) as u64).read_to_end(&mut bytes)?;
        if bytes.len() > MAX_BYTES {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "workspace layout exceeds its size limit",
            ));
        }
        let layout: Self = serde_json::from_slice(&bytes)?;
        if layout.version != VERSION
            || layout.ids.is_empty()
            || layout.ids.len() > MAX_WORKSPACES
            || layout.ids[0] == 0
            || !layout.ids.windows(2).all(|pair| pair[0] < pair[1])
            || layout.next <= *layout.ids.last().unwrap()
            || !layout.ids.contains(&layout.active)
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "invalid workspace layout version or topology",
            ));
        }
        Ok(Some(layout))
    }

    fn save(&self, path: &Path) -> io::Result<()> {
        let directory = path.parent().unwrap();
        let temporary = directory.join(".workspaces.json.tmp");
        // The profile lease permits only one active writer. A process exit
        // during the previous write can leave this reserved name behind.
        match fs::remove_file(&temporary) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&temporary)?;
        let result = (|| {
            serde_json::to_writer(&mut file, self)?;
            file.write_all(b"\n")?;
            file.sync_all()?;
            fs::rename(&temporary, path)?;
            File::open(directory)?.sync_all()
        })();
        if result.is_err() {
            let _ = fs::remove_file(&temporary);
        }
        result
    }
}

#[derive(Default)]
struct Writes {
    pending: Option<(u64, Layout)>,
    requested: Option<u64>,
    completed: Option<u64>,
    saved: Option<u64>,
    stopping: bool,
}

pub(crate) struct Writer {
    queue: Arc<(Mutex<Writes>, Condvar)>,
    thread: Option<JoinHandle<()>>,
}

impl Writer {
    pub(crate) fn start(path: PathBuf) -> io::Result<Self> {
        let queue = Arc::new((Mutex::new(Writes::default()), Condvar::new()));
        let local = Arc::clone(&queue);
        let thread = thread::Builder::new()
            .name("workspace-storage".into())
            .spawn(move || Self::run(local, path))?;
        Ok(Self {
            queue,
            thread: Some(thread),
        })
    }

    fn run(queue: Arc<(Mutex<Writes>, Condvar)>, path: PathBuf) {
        let (writes, wake) = &*queue;
        loop {
            let next = {
                let mut state = wake
                    .wait_while(writes.lock().unwrap(), |state| {
                        state.pending.is_none() && !state.stopping
                    })
                    .unwrap();
                state.pending.take()
            };
            let Some((revision, layout)) = next else {
                return;
            };
            let result = layout.save(&path);
            if let Err(error) = &result {
                tracing::warn!(%error, "Could not save workspace layout");
            }
            let mut state = writes.lock().unwrap();
            state.completed = Some(revision);
            if result.is_ok() {
                state.saved = Some(revision);
            }
        }
    }

    pub(crate) fn submit(&self, revision: u64, layout: Layout) {
        let (writes, wake) = &*self.queue;
        let mut state = writes.lock().unwrap();
        // Only the newest queued layout is needed. File I/O never holds this
        // lock and the queue cannot grow with repeated workspace switches.
        state.pending = Some((revision, layout));
        state.requested = Some(revision);
        wake.notify_one();
    }

    pub(crate) fn model(&self) -> Value {
        let (writes, _) = &*self.queue;
        let state = writes.lock().unwrap();
        let status = match state.requested {
            None => "ready",
            revision if revision == state.saved => "saved",
            revision if revision == state.completed => "write_failed",
            _ => "saving",
        };
        json!({
            "status": status,
            "requested_revision": state.requested.map(|value| value.to_string()),
            "saved_revision": state.saved.map(|value| value.to_string()),
        })
    }
}

impl Drop for Writer {
    fn drop(&mut self) {
        let (writes, wake) = &*self.queue;
        writes.lock().unwrap().stopping = true;
        wake.notify_one();
        // Finish the freshest pending state on normal compositor shutdown.
        let _ = self.thread.take().unwrap().join();
    }
}
