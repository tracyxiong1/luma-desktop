//! Bounded background writes for compositor state owned by a session profile.
use serde::{de::DeserializeOwned, Serialize};
use serde_json::{json, Value};
use std::{
    fs::{self, File, OpenOptions},
    io::{self, Read, Write},
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
    sync::{Arc, Condvar, Mutex},
    thread::{self, JoinHandle},
};

pub(crate) fn load<T: DeserializeOwned>(path: &Path, max_bytes: usize) -> io::Result<Option<T>> {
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
            "profile state must be a regular file",
        ));
    }
    let mut bytes = Vec::new();
    file.take((max_bytes + 1) as u64).read_to_end(&mut bytes)?;
    if bytes.len() > max_bytes {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "profile state exceeds its size limit",
        ));
    }
    Ok(Some(serde_json::from_slice(&bytes)?))
}

pub(crate) fn save<T: Serialize>(value: &T, path: &Path) -> io::Result<()> {
    let directory = path.parent().unwrap();
    let mut name = std::ffi::OsString::from(".");
    name.push(path.file_name().unwrap());
    name.push(".tmp");
    let temporary = directory.join(name);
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
        serde_json::to_writer(&mut file, value)?;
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

struct Writes<T> {
    pending: Option<(u64, T)>,
    requested: Option<u64>,
    completed: Option<u64>,
    saved: Option<u64>,
    stopping: bool,
}

impl<T> Default for Writes<T> {
    fn default() -> Self {
        Self {
            pending: None,
            requested: None,
            completed: None,
            saved: None,
            stopping: false,
        }
    }
}

pub(crate) struct Writer<T> {
    queue: Arc<(Mutex<Writes<T>>, Condvar)>,
    thread: Option<JoinHandle<()>>,
}

pub(crate) struct SaveBarrier<T> {
    queue: Arc<(Mutex<Writes<T>>, Condvar)>,
    revision: u64,
}

impl<T> Clone for SaveBarrier<T> {
    fn clone(&self) -> Self {
        Self {
            queue: Arc::clone(&self.queue),
            revision: self.revision,
        }
    }
}

impl<T> SaveBarrier<T> {
    pub(crate) fn wait(&self) -> io::Result<()> {
        let (writes, wake) = &*self.queue;
        let state = wake
            .wait_while(writes.lock().unwrap(), |state| {
                state
                    .completed
                    .is_none_or(|revision| revision < self.revision)
            })
            .unwrap();
        if state
            .saved
            .is_some_and(|revision| revision >= self.revision)
        {
            Ok(())
        } else {
            Err(io::Error::other(
                "required profile revision could not be saved",
            ))
        }
    }
}

impl<T: Send + 'static> Writer<T> {
    pub(crate) fn start(path: PathBuf) -> io::Result<Self>
    where
        T: Serialize,
    {
        Self::start_with(path, save::<T>)
    }

    pub(crate) fn start_with(
        path: PathBuf,
        persist: impl FnMut(&T, &Path) -> io::Result<()> + Send + 'static,
    ) -> io::Result<Self> {
        let queue = Arc::new((Mutex::new(Writes::default()), Condvar::new()));
        let local = Arc::clone(&queue);
        let thread = thread::Builder::new()
            .name("profile-storage".into())
            .spawn(move || Self::run(local, path, persist))?;
        Ok(Self {
            queue,
            thread: Some(thread),
        })
    }

    fn run(
        queue: Arc<(Mutex<Writes<T>>, Condvar)>,
        path: PathBuf,
        mut persist: impl FnMut(&T, &Path) -> io::Result<()>,
    ) {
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
            let result = persist(&layout, &path);
            if let Err(error) = &result {
                tracing::warn!(%error, path = %path.display(), "Could not save profile state");
            }
            let mut state = writes.lock().unwrap();
            state.completed = Some(revision);
            if result.is_ok() {
                state.saved = Some(revision);
            }
            wake.notify_all();
        }
    }

    pub(crate) fn submit(&self, revision: u64, layout: T) {
        let (writes, wake) = &*self.queue;
        let mut state = writes.lock().unwrap();
        // Only the newest queued layout is needed. File I/O never holds this
        // lock and the queue cannot grow with repeated workspace switches.
        state.pending = Some((revision, layout));
        state.requested = Some(revision);
        wake.notify_all();
    }

    pub(crate) fn barrier(&self, revision: u64) -> SaveBarrier<T> {
        SaveBarrier {
            queue: Arc::clone(&self.queue),
            revision,
        }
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

impl<T> Drop for Writer<T> {
    fn drop(&mut self) {
        let (writes, wake) = &*self.queue;
        writes.lock().unwrap().stopping = true;
        wake.notify_all();
        // Finish the freshest pending state on normal compositor shutdown.
        let _ = self.thread.take().unwrap().join();
    }
}
