use std::{
    collections::VecDeque,
    os::fd::OwnedFd,
    rc::Rc,
    time::{Duration, Instant},
};

use rustix::{
    event::{poll, PollFd, PollFlags},
    fs::{fcntl_getfl, fcntl_setfl, fstat, FileType, OFlags},
    io::{read, write, Errno},
    pipe::{pipe_with, splice, PipeFlags, SpliceFlags},
};
use smithay::{
    reexports::{
        calloop::{
            timer::{TimeoutAction, Timer},
            Interest, LoopHandle,
        },
        wayland_server::{
            backend::{ClientId, ObjectId},
            Resource,
        },
    },
    wayland::selection::{
        current_core_clipboard_source, data_device::request_data_device_client_selection,
        update_focused_core_clipboard, SelectionSource,
    },
};

use crate::{
    clipboard_history::{ClipboardCapture, ClipboardWake, TEXT_TYPES},
    focus::KeyboardFocus,
    protected_paste::{chromium_clipboard_window, sensitive_plain_clipboard},
    Luma,
};

const MAX_READS: usize = 8;
const SPLICE_BATCH: usize = 64 * 1024;
const ALTERNATE_START_WAIT: Duration = Duration::from_secs(1);
const WITHDRAWAL_WAIT: Duration = Duration::from_secs(1);
const SHARED_READER_STALL: Duration = Duration::from_secs(1);
const MENU_REPLAY_WAIT: Duration = Duration::from_secs(1);
const MENU_RETRY_WAIT: Duration = Duration::from_millis(250);
// Streaming starts at the small-paste limit. Keep a separate, bounded replay
// window for later receives of the same gesture, without delaying the stream.
const STREAM_REPLAY_LIMIT: usize = 4 * 1024 * 1024;

struct ClipboardRead {
    transfer: ReadTransfer,
    offer: ObjectId,
    recipient: ClientId,
    generation: u64,
    focus_epoch: u64,
    alternate_mime: Option<String>,
    alternate_after: Instant,
    withdraw_empty_offer: bool,
    phase: ReadPhase,
}

enum ReadPhase {
    Copying { is_alternate: bool },
    WaitingForWithdrawal(Instant),
}

enum ReadTransfer {
    Direct {
        pipe: OwnedFd,
        input_wake: Option<ClipboardWake>,
        destination: OwnedFd,
        _destination_wake: Option<ClipboardWake>,
        wrote_data: bool,
    },
    Menu {
        stream: CapturedStream,
        mime: String,
        replay_until: Option<Instant>,
    },
}

enum ReadProgress {
    Active,
    Pending,
    Empty,
    Finished,
}

impl ReadTransfer {
    fn pipe(&self) -> &OwnedFd {
        match self {
            Self::Direct { pipe, .. } => pipe,
            Self::Menu { stream, .. } => &stream.pipe,
        }
    }

    fn wrote_data(&self) -> bool {
        match self {
            Self::Direct { wrote_data, .. } => *wrote_data,
            Self::Menu { stream, .. } => stream.wrote_data,
        }
    }

    fn replace_pipe(&mut self, pipe: OwnedFd, source_wake: Option<ClipboardWake>) {
        match self {
            Self::Direct {
                pipe: old,
                input_wake,
                ..
            } => {
                *input_wake = source_wake;
                *old = pipe;
            }
            Self::Menu { stream, .. } => {
                stream.source_wake = source_wake;
                stream.pipe = pipe;
                stream.eof = false;
            }
        }
    }

    fn stop_watching_source(&mut self) {
        match self {
            Self::Direct { input_wake, .. } => *input_wake = None,
            Self::Menu { stream, .. } => stream.source_wake = None,
        }
    }

    fn drop_closed_receivers(&mut self) -> bool {
        match self {
            Self::Direct { destination, .. } => !receiver_closed(destination),
            Self::Menu { stream, .. } => {
                stream.drop_closed_receivers();
                !stream.destinations.is_empty()
            }
        }
    }

    fn advance(
        &mut self,
        handle: &LoopHandle<'static, Luma>,
        now: Instant,
        current: bool,
    ) -> ReadProgress {
        match self {
            Self::Direct {
                pipe,
                destination,
                wrote_data,
                ..
            } => match splice(
                &*pipe,
                None,
                &*destination,
                None,
                SPLICE_BATCH,
                SpliceFlags::NONBLOCK,
            ) {
                Ok(0) if *wrote_data => ReadProgress::Finished,
                Ok(0) => ReadProgress::Empty,
                Ok(_) => {
                    *wrote_data = true;
                    ReadProgress::Active
                }
                Err(Errno::AGAIN) => ReadProgress::Pending,
                Err(Errno::INTR) => ReadProgress::Active,
                Err(_) => ReadProgress::Finished,
            },
            Self::Menu {
                stream,
                replay_until,
                ..
            } => {
                let keep_replay = current && replay_until.is_none_or(|until| now < until);
                if !stream.advance(now, keep_replay, true) {
                    return ReadProgress::Finished;
                }
                // Keep the same sender briefly when the app replaces its pipe
                // mid-paste, even if no bytes have arrived yet.
                let detached = stream.destinations.is_empty();
                if stream.retains_prefix
                    && replay_until.is_none()
                    && (detached || stream.eof && !stream.chunk.is_empty())
                {
                    let wait = if stream.eof {
                        MENU_REPLAY_WAIT
                    } else {
                        MENU_RETRY_WAIT
                    };
                    let deadline = now + wait;
                    *replay_until = Some(deadline);
                    let _ = handle.insert_source(Timer::from_deadline(deadline), |_, _, _| {
                        TimeoutAction::Drop
                    });
                }
                if detached {
                    ReadProgress::Active
                } else if stream.eof && stream.chunk.is_empty() {
                    ReadProgress::Empty
                } else if stream.chunk.is_empty() {
                    ReadProgress::Pending
                } else {
                    ReadProgress::Active
                }
            }
        }
    }
}

struct StreamRecipient {
    fd: OwnedFd,
    _wake: Option<ClipboardWake>,
    offset: usize,
    last_progress: Instant,
}

impl StreamRecipient {
    fn new(handle: &LoopHandle<'static, Luma>, fd: OwnedFd) -> Result<Self, OwnedFd> {
        if !clipboard_pipe(&fd)
            || fcntl_getfl(&fd)
                .and_then(|flags| fcntl_setfl(&fd, flags | OFlags::NONBLOCK))
                .is_err()
        {
            return Err(fd);
        }
        Ok(Self {
            _wake: ClipboardWake::watch(handle, &fd, Interest::WRITE),
            fd,
            offset: 0,
            last_progress: Instant::now(),
        })
    }
}

struct CapturedStream {
    pipe: OwnedFd,
    source_wake: Option<ClipboardWake>,
    chunk: VecDeque<u8>,
    retains_prefix: bool,
    eof: bool,
    wrote_data: bool,
    destinations: Vec<StreamRecipient>,
}

impl CapturedStream {
    fn new(
        handle: &LoopHandle<'static, Luma>,
        pipe: OwnedFd,
        prefix: Vec<u8>,
        destination: StreamRecipient,
    ) -> Self {
        Self {
            source_wake: ClipboardWake::watch(handle, &pipe, Interest::READ),
            pipe,
            chunk: prefix.into(),
            retains_prefix: true,
            eof: false,
            wrote_data: false,
            destinations: vec![destination],
        }
    }

    fn add_recipient(
        &mut self,
        handle: &LoopHandle<'static, Luma>,
        fd: OwnedFd,
    ) -> Option<OwnedFd> {
        match StreamRecipient::new(handle, fd) {
            Ok(destination) => {
                if !self.eof && self.source_wake.is_none() {
                    self.source_wake = ClipboardWake::watch(handle, &self.pipe, Interest::READ);
                }
                self.destinations.push(destination);
                None
            }
            Err(fd) => Some(fd),
        }
    }

    fn drop_closed_receivers(&mut self) {
        self.destinations
            .retain(|target| !receiver_closed(&target.fd));
    }

    fn advance(&mut self, now: Instant, keep_replay: bool, hold_empty: bool) -> bool {
        self.retains_prefix &= keep_replay;
        self.drop_closed_receivers();
        if self.destinations.is_empty() {
            // A later receive can still use this one-shot pipe while the
            // gesture owns its identity. Wait without draining it.
            self.source_wake = None;
            return self.retains_prefix;
        }
        let mut replay_blocks_reader = false;
        if !self.eof
            && self
                .destinations
                .iter()
                .any(|target| target.offset == self.chunk.len())
        {
            // Readers at the end can proceed while others consume buffered
            // data. Keep every unread byte within the existing replay budget.
            let capacity =
                (STREAM_REPLAY_LIMIT - self.chunk.len() + self.consumed_prefix()).min(SPLICE_BATCH);
            if capacity != 0 {
                let mut block = [0; SPLICE_BATCH];
                match read(&self.pipe, &mut block[..capacity]) {
                    Ok(0) => {
                        self.eof = true;
                        self.source_wake = None;
                    }
                    Ok(size) => self.buffer_next(&block[..size], now),
                    Err(Errno::AGAIN | Errno::INTR) => (),
                    Err(_) => return false,
                }
            } else if let Some(events) = pipe_events(&self.pipe, PollFlags::IN) {
                // A closed writer with no unread bytes can end the stream even
                // while a paused receiver holds the entire replay buffer.
                if events.contains(PollFlags::IN) {
                    replay_blocks_reader = self.destinations.iter().any(|target| {
                        target.offset == self.chunk.len()
                            && pipe_events(&target.fd, PollFlags::OUT)
                                .is_some_and(|events| events.contains(PollFlags::OUT))
                    });
                } else if events.contains(PollFlags::HUP) {
                    self.eof = true;
                    self.source_wake = None;
                }
            }
        }
        if hold_empty && self.eof && self.chunk.is_empty() {
            return true;
        }
        let (head, tail) = self.chunk.as_slices();
        self.destinations.retain_mut(|target| {
            if target.offset == self.chunk.len() {
                return !self.eof;
            }
            let pending = if target.offset < head.len() {
                &head[target.offset..]
            } else {
                &tail[target.offset - head.len()..]
            };
            match write(&target.fd, &pending[..pending.len().min(SPLICE_BATCH)]) {
                Ok(0) => false,
                Ok(bytes) => {
                    target.offset += bytes;
                    target.last_progress = now;
                    self.wrote_data = true;
                    !self.eof || target.offset < self.chunk.len()
                }
                Err(Errno::AGAIN) => {
                    !replay_blocks_reader
                        || target.offset != 0
                        || now.duration_since(target.last_progress) < SHARED_READER_STALL
                }
                Err(Errno::INTR) => true,
                Err(_) => false,
            }
        });
        if self.destinations.is_empty() {
            self.source_wake = None;
        }
        !self.destinations.is_empty() || self.retains_prefix
    }

    fn consumed_prefix(&self) -> usize {
        self.destinations
            .iter()
            .map(|target| target.offset)
            .min()
            .unwrap_or_default()
    }

    fn buffer_next(&mut self, bytes: &[u8], now: Instant) {
        for target in &mut self.destinations {
            if target.offset == self.chunk.len() {
                // Time spent waiting for the producer does not count against a reader.
                target.last_progress = now;
            }
        }
        self.retains_prefix &= self.chunk.len() + bytes.len() <= STREAM_REPLAY_LIMIT;
        if !self.retains_prefix {
            let consumed = self.consumed_prefix();
            self.chunk.drain(..consumed);
            for target in &mut self.destinations {
                target.offset -= consumed;
            }
            if self.chunk.is_empty() && self.chunk.capacity() > SPLICE_BATCH {
                self.chunk = VecDeque::with_capacity(SPLICE_BATCH);
            }
        }
        self.chunk.extend(bytes);
    }
}

struct ProtectedStream {
    identity: Rc<()>,
    recipient: ClientId,
    stream: CapturedStream,
}

#[derive(Default)]
pub(crate) struct ClipboardReads {
    active: Vec<ClipboardRead>,
    streams: Vec<ProtectedStream>,
    withdrawn: Option<(ClientId, u64)>,
}

impl ClipboardReads {
    fn is_full(&self) -> bool {
        let streamed: usize = self
            .streams
            .iter()
            .map(|entry| entry.stream.destinations.len().max(1))
            .sum();
        let active: usize = self
            .active
            .iter()
            .map(|read| match &read.transfer {
                ReadTransfer::Menu { stream, .. } => stream.destinations.len().max(1),
                ReadTransfer::Direct { .. } => 1,
            })
            .sum();
        active + streamed >= MAX_READS
    }

    pub(crate) fn end_menu_replay(&mut self) {
        self.active.retain_mut(|read| {
            if let ReadTransfer::Menu { stream, .. } = &mut read.transfer {
                stream.retains_prefix = false;
                return !stream.destinations.is_empty();
            }
            true
        });
    }
}

impl Luma {
    /// Relay an actual clipboard receive. Chromium menu requests from the
    /// same interaction can reuse the bounded in-flight text stream.
    pub(crate) fn relay_clipboard_read(
        &mut self,
        source: &SelectionSource,
        recipient: &ClientId,
        offer: &ObjectId,
        mime: &str,
        destination: OwnedFd,
        allow_alternate: bool,
    ) -> Option<OwnedFd> {
        if self.session_locked()
            || self.clipboard_reads.is_full()
            || !TEXT_TYPES
                .iter()
                .any(|kind| mime.eq_ignore_ascii_case(kind))
            || !current_core_clipboard_source(&self.seat)
                .is_some_and(|current| current.id() == source.id())
        {
            return Some(destination);
        }
        let Some(focus @ KeyboardFocus::Wayland(_)) = self
            .seat
            .get_keyboard()
            .and_then(|keyboard| keyboard.current_focus())
        else {
            return Some(destination);
        };
        if focus
            .surface()
            .client()
            .is_none_or(|client| &client.id() != recipient)
        {
            return Some(destination);
        }
        let mimes = source.mime_types();
        if !sensitive_plain_clipboard(&mimes) {
            return Some(destination);
        }
        let alternate_mime = if allow_alternate {
            mimes.into_iter().find(|kind| {
                !kind.eq_ignore_ascii_case(mime)
                    && TEXT_TYPES
                        .iter()
                        .any(|text| kind.eq_ignore_ascii_case(text))
            })
        } else {
            None
        };
        let withdraw_empty_offer = chromium_clipboard_window(&focus);
        if (!withdraw_empty_offer && alternate_mime.is_none()) || !clipboard_pipe(&destination) {
            return Some(destination);
        }
        let now = Instant::now();
        let focus_epoch = self.ime_gate.focus_epoch();
        let share = allow_alternate && withdraw_empty_offer;
        if share {
            let matching_stream = self.clipboard_reads.active.iter_mut().find_map(|read| {
                if &read.offer != offer
                    || &read.recipient != recipient
                    || read.generation != self.clipboard_generation
                    || read.focus_epoch != focus_epoch
                    || !matches!(read.phase, ReadPhase::Copying { .. })
                {
                    return None;
                }
                match &mut read.transfer {
                    ReadTransfer::Menu {
                        stream,
                        mime: requested,
                        replay_until,
                    } if stream.retains_prefix
                        && requested == mime
                        && replay_until.is_none_or(|until| now < until) =>
                    {
                        Some((stream, replay_until))
                    }
                    _ => None,
                }
            });
            if let Some((stream, replay_until)) = matching_stream {
                let resuming = stream.destinations.is_empty() && !stream.eof;
                let destination = stream.add_recipient(&self.loop_handle, destination);
                if resuming && destination.is_none() {
                    *replay_until = None;
                }
                return destination;
            }
        }
        let Ok((pipe, writer)) = relay_pipe(share) else {
            return Some(destination);
        };
        let transfer = if share {
            match StreamRecipient::new(&self.loop_handle, destination) {
                Ok(destination) => ReadTransfer::Menu {
                    stream: CapturedStream::new(&self.loop_handle, pipe, Vec::new(), destination),
                    mime: mime.to_owned(),
                    replay_until: None,
                },
                Err(fd) => return Some(fd),
            }
        } else {
            ReadTransfer::Direct {
                input_wake: ClipboardWake::watch(&self.loop_handle, &pipe, Interest::READ),
                _destination_wake: ClipboardWake::watch(
                    &self.loop_handle,
                    &destination,
                    Interest::WRITE,
                ),
                destination,
                pipe,
                wrote_data: false,
            }
        };
        self.clipboard_reads.active.push(ClipboardRead {
            transfer,
            offer: offer.clone(),
            recipient: recipient.clone(),
            generation: self.clipboard_generation,
            focus_epoch,
            alternate_mime,
            alternate_after: now + ALTERNATE_START_WAIT,
            withdraw_empty_offer,
            phase: ReadPhase::Copying {
                is_alternate: false,
            },
        });
        Some(writer)
    }

    pub(crate) fn resume_captured_clipboard_read(
        &mut self,
        capture: ClipboardCapture,
        identity: Rc<()>,
        recipient: &ClientId,
        destination: OwnedFd,
    ) -> Option<OwnedFd> {
        if self.clipboard_reads.is_full() {
            return Some(destination);
        }
        let destination = match StreamRecipient::new(&self.loop_handle, destination) {
            Ok(destination) => destination,
            Err(fd) => return Some(fd),
        };
        let (pipe, prefix) = capture.into_stream();
        self.clipboard_reads.streams.push(ProtectedStream {
            identity,
            recipient: recipient.clone(),
            stream: CapturedStream::new(&self.loop_handle, pipe, prefix, destination),
        });
        None
    }

    pub(crate) fn join_captured_clipboard_read(
        &mut self,
        identity: &Rc<()>,
        destination: OwnedFd,
    ) -> Option<OwnedFd> {
        if self.clipboard_reads.is_full() {
            return Some(destination);
        }
        let Some(stream) = self
            .clipboard_reads
            .streams
            .iter_mut()
            .find(|entry| entry.stream.retains_prefix && Rc::ptr_eq(&entry.identity, identity))
        else {
            return Some(destination);
        };
        stream.stream.add_recipient(&self.loop_handle, destination)
    }

    pub(crate) fn refresh_clipboard_reads(&mut self) {
        let handle = self.display_handle.backend_handle();
        let now = Instant::now();
        let reads = &mut self.clipboard_reads;
        reads.streams.retain_mut(|entry| {
            handle.get_client_data(entry.recipient.clone()).is_ok()
                && entry
                    .stream
                    .advance(now, Rc::strong_count(&entry.identity) > 1, false)
        });
        reads.active.retain_mut(|read| {
            let has_receiver = read.transfer.drop_closed_receivers();
            let can_retry = matches!(&read.transfer, ReadTransfer::Menu { stream, .. }
                if stream.retains_prefix && matches!(read.phase, ReadPhase::Copying { .. }));
            if (!has_receiver && !can_retry)
                || handle.get_client_data(read.recipient.clone()).is_err()
            {
                return false;
            }
            let offer_alive = || handle.object_info(read.offer.clone()).is_ok();
            match &mut read.phase {
                ReadPhase::WaitingForWithdrawal(deadline) => now < *deadline && offer_alive(),
                ReadPhase::Copying { is_alternate } => {
                    let current = read.generation == self.clipboard_generation
                        && read.focus_epoch == self.ime_gate.focus_epoch();
                    // The compositor chose the alternate for the original
                    // selection and focus. Once delivery starts, finish it.
                    if *is_alternate && !read.transfer.wrote_data() && !current {
                        return false;
                    }
                    let offer_alive = offer_alive();
                    let eof =
                        match read
                            .transfer
                            .advance(&self.loop_handle, now, current && offer_alive)
                        {
                            ReadProgress::Empty => true,
                            ReadProgress::Pending
                                if !read.transfer.wrote_data()
                                    && read.alternate_mime.is_some()
                                    && now >= read.alternate_after
                                    && source_waiting(read.transfer.pipe()) =>
                            {
                                false
                            }
                            ReadProgress::Pending | ReadProgress::Active => return true,
                            ReadProgress::Finished => return false,
                        };
                    if !offer_alive {
                        return !eof;
                    }
                    if current {
                        // Try the same source's alternate representation after
                        // an empty EOF or an initial wait with no bytes ready.
                        let alternate = read.alternate_mime.take().and_then(|mime| {
                            let (reader, writer) =
                                relay_pipe(matches!(read.transfer, ReadTransfer::Menu { .. }))
                                    .ok()?;
                            request_data_device_client_selection(&self.seat, mime, writer).ok()?;
                            Some(reader)
                        });
                        if let Some(alternate) = alternate {
                            let wake =
                                ClipboardWake::watch(&self.loop_handle, &alternate, Interest::READ);
                            read.transfer.replace_pipe(alternate, wake);
                            *is_alternate = true;
                            return true;
                        }
                    }
                    if !eof || !read.withdraw_empty_offer {
                        return !eof;
                    }
                    // Finish Chromium's zero-byte read after the recipient
                    // receives the withdrawal and destroys the old offer.
                    if current
                        && reads
                            .withdrawn
                            .as_ref()
                            .is_none_or(|(recipient, generation)| {
                                recipient != &read.recipient || *generation != read.generation
                            })
                        && update_focused_core_clipboard(
                            &self.display_handle,
                            &self.seat,
                            &read.recipient,
                            false,
                        )
                    {
                        reads.withdrawn = Some((read.recipient.clone(), read.generation));
                    }
                    read.transfer.stop_watching_source();
                    read.phase = ReadPhase::WaitingForWithdrawal(now + WITHDRAWAL_WAIT);
                    true
                }
            }
        });
        if let Some((recipient, generation)) = reads.withdrawn.take() {
            if generation == self.clipboard_generation {
                if reads.active.iter().any(|read| {
                    read.recipient == recipient
                        && read.generation == generation
                        && matches!(read.phase, ReadPhase::WaitingForWithdrawal(_))
                }) {
                    reads.withdrawn = Some((recipient, generation));
                } else {
                    update_focused_core_clipboard(
                        &self.display_handle,
                        &self.seat,
                        &recipient,
                        true,
                    );
                }
            }
        }
    }
}

fn relay_pipe(nonblocking_read: bool) -> rustix::io::Result<(OwnedFd, OwnedFd)> {
    let (reader, writer) = pipe_with(PipeFlags::CLOEXEC)?;
    if nonblocking_read {
        fcntl_setfl(&reader, OFlags::NONBLOCK)?;
    }
    Ok((reader, writer))
}

fn clipboard_pipe(fd: &OwnedFd) -> bool {
    fstat(fd).is_ok_and(|stat| FileType::from_raw_mode(stat.st_mode) == FileType::Fifo)
}

fn source_waiting(fd: &OwnedFd) -> bool {
    // A writable destination is not required to establish that the source
    // already has bytes. Preserve it when splice is blocked on the reader.
    pipe_events(fd, PollFlags::IN).is_some_and(|events| events.is_empty())
}

fn receiver_closed(fd: &OwnedFd) -> bool {
    // A pipe reports that its reader is gone even if the source is idle.
    pipe_events(fd, PollFlags::empty())
        .is_some_and(|events| events.intersects(PollFlags::ERR | PollFlags::HUP | PollFlags::NVAL))
}

fn pipe_events(fd: &OwnedFd, interest: PollFlags) -> Option<PollFlags> {
    let mut fds = [PollFd::new(fd, interest)];
    poll(&mut fds, Some(&Default::default())).ok()?;
    Some(fds[0].revents())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn blocked_destination_does_not_make_buffered_source_idle() {
        let flags = PipeFlags::CLOEXEC | PipeFlags::NONBLOCK;
        let (source, writer) = pipe_with(flags).unwrap();
        let (_reader, destination) = pipe_with(flags).unwrap();
        while write(&destination, &[0; 4096]).is_ok() {}

        assert!(source_waiting(&source));
        assert_eq!(write(&writer, b"text").unwrap(), 4);
        assert_eq!(
            splice(&source, None, &destination, None, 4, SpliceFlags::NONBLOCK),
            Err(Errno::AGAIN)
        );
        assert!(!source_waiting(&source));
    }

    fn stream(
        prefix: Vec<u8>,
    ) -> (
        std::sync::RwLockReadGuard<'static, ()>,
        CapturedStream,
        OwnedFd,
    ) {
        let no_spawn = crate::TEST_PROCESS_SPAWN.read().unwrap();
        let (pipe, writer) = pipe_with(PipeFlags::CLOEXEC | PipeFlags::NONBLOCK).unwrap();
        let stream = CapturedStream {
            pipe,
            source_wake: None,
            chunk: prefix.into(),
            retains_prefix: true,
            eof: false,
            wrote_data: false,
            destinations: Vec::new(),
        };
        (no_spawn, stream, writer)
    }

    fn target(now: Instant) -> (StreamRecipient, OwnedFd) {
        let (reader, fd) = pipe_with(PipeFlags::CLOEXEC | PipeFlags::NONBLOCK).unwrap();
        (
            StreamRecipient {
                fd,
                _wake: None,
                offset: 0,
                last_progress: now,
            },
            reader,
        )
    }

    #[test]
    fn a_stalled_reader_does_not_block_the_other_destination() {
        let now = Instant::now();
        let (_no_spawn, mut stream, writer) = stream(vec![0; STREAM_REPLAY_LIMIT]);
        assert_eq!(write(&writer, b"tail").unwrap(), 4);
        drop(writer);
        let (mut healthy, receiver) = target(now);
        healthy.offset = STREAM_REPLAY_LIMIT;
        let (stalled, _stalled_receiver) = target(now - SHARED_READER_STALL);
        while write(&stalled.fd, &[0; 4096]).is_ok() {}
        stream.destinations.extend([healthy, stalled]);
        assert!(stream.advance(now, true, false));
        assert_eq!(stream.destinations.len(), 1);
        assert!(stream.advance(now, true, false));
        let mut output = [0; 4];
        assert_eq!(read(&receiver, &mut output).unwrap(), 4);
        assert_eq!(&output, b"tail");
    }

    #[test]
    fn a_reader_reaches_eof_while_another_pipe_is_still_full() {
        let now = Instant::now();
        let (_no_spawn, mut stream, writer) = stream(b"prefix".to_vec());
        write(&writer, b"tail").unwrap();
        drop(writer);
        let (fast, fast_reader) = target(now);
        let (paused, paused_reader) = target(now - SHARED_READER_STALL);
        while write(&paused.fd, &[0; 4096]).is_ok() {}
        stream.destinations.extend([fast, paused]);

        for _ in 0..3 {
            assert!(stream.advance(now, true, false));
        }
        assert!(stream.eof);
        assert_eq!(stream.destinations.len(), 1);
        assert_eq!(stream.destinations[0].offset, 0);
        let mut output = [0; 10];
        assert_eq!(read(&fast_reader, &mut output).unwrap(), output.len());
        assert_eq!(&output, b"prefixtail");
        assert_eq!(read(&fast_reader, &mut output).unwrap(), 0);

        while read(&paused_reader, &mut [0; 4096]).is_ok() {}
        assert!(stream.advance(now, true, false));
        assert_eq!(read(&paused_reader, &mut output).unwrap(), output.len());
        assert_eq!(&output, b"prefixtail");
    }

    #[test]
    fn a_later_reader_can_receive_the_finished_stream_during_the_same_paste() {
        let now = Instant::now();
        let (_no_spawn, mut stream, writer) = stream(b"prefix".to_vec());
        assert_eq!(write(&writer, b"tail").unwrap(), 4);
        drop(writer);
        let (first, _receiver) = target(now);
        stream.destinations.push(first);
        for _ in 0..3 {
            assert!(stream.advance(now, true, false));
        }
        assert!(stream.eof && stream.retains_prefix && stream.destinations.is_empty());
        let (later, receiver) = target(now);
        stream.destinations.push(later);
        assert!(stream.advance(now, true, false));
        let mut output = [0; 10];
        assert_eq!(read(&receiver, &mut output).unwrap(), 10);
        assert_eq!(&output, b"prefixtail");
        assert!(!stream.advance(now, false, false));
    }

    #[test]
    fn an_empty_menu_stream_keeps_both_pipes_open_for_withdrawal() {
        let now = Instant::now();
        let (_no_spawn, mut stream, writer) = stream(Vec::new());
        let (first, first_reader) = target(now);
        let (second, second_reader) = target(now);
        stream.destinations.extend([first, second]);
        drop(writer);

        assert!(stream.advance(now, true, true));
        assert!(stream.eof && stream.chunk.is_empty());
        for reader in [&first_reader, &second_reader] {
            assert_eq!(read(reader, &mut [0]), Err(Errno::AGAIN));
        }
        drop(stream);
        for reader in [&first_reader, &second_reader] {
            assert_eq!(read(reader, &mut [0]).unwrap(), 0);
        }
    }

    #[test]
    fn an_unfinished_stream_waits_for_a_reader_only_while_the_gesture_is_live() {
        let now = Instant::now();
        let (_no_spawn, mut stream, writer) = stream(b"prefix".to_vec());
        let (first, reader) = target(now);
        stream.destinations.push(first);
        assert!(stream.advance(now, true, false));
        drop(reader);
        assert_eq!(write(&writer, b"tail").unwrap(), 4);
        assert!(stream.advance(now, true, false));
        assert!(stream.destinations.is_empty());
        assert_eq!(stream.chunk.make_contiguous(), b"prefix");
        assert!(!stream.advance(now, false, false));
    }

    #[test]
    fn a_long_stream_releases_its_replay_buffer_and_keeps_forwarding() {
        let now = Instant::now();
        let (_no_spawn, mut stream, writer) = stream(vec![0; STREAM_REPLAY_LIMIT]);
        assert_eq!(write(&writer, b"tail").unwrap(), 4);
        drop(writer);
        let (mut destination, receiver) = target(now);
        destination.offset = STREAM_REPLAY_LIMIT;
        stream.destinations.push(destination);
        assert!(stream.advance(now, true, false));
        assert!(!stream.retains_prefix);
        assert_eq!(stream.chunk.make_contiguous(), b"tail");
        assert!(!stream.advance(now, true, false));
        let mut output = [0; 4];
        assert_eq!(read(&receiver, &mut output).unwrap(), 4);
        assert_eq!(&output, b"tail");
    }

    #[test]
    fn crossing_the_replay_limit_preserves_the_slower_readers_unread_bytes() {
        let now = Instant::now();
        let mut prefix = vec![0; STREAM_REPLAY_LIMIT];
        prefix[STREAM_REPLAY_LIMIT - 4..].copy_from_slice(b"head");
        let (_no_spawn, mut stream, writer) = stream(prefix);
        write(&writer, b"tail").unwrap();
        drop(writer);
        let (mut fast, fast_reader) = target(now);
        let (mut slow, slow_reader) = target(now);
        fast.offset = STREAM_REPLAY_LIMIT;
        slow.offset = STREAM_REPLAY_LIMIT - 4;
        stream.destinations.extend([fast, slow]);

        assert!(stream.advance(now, true, false));
        assert!(!stream.retains_prefix);
        assert!(stream.chunk.iter().copied().eq(b"headtail".iter().copied()));
        assert!(!stream.advance(now, true, false));
        let mut fast_output = [0; 4];
        let mut slow_output = [0; 8];
        assert_eq!(
            read(&fast_reader, &mut fast_output).unwrap(),
            fast_output.len()
        );
        assert_eq!(
            read(&slow_reader, &mut slow_output).unwrap(),
            slow_output.len()
        );
        assert_eq!(&fast_output, b"tail");
        assert_eq!(&slow_output, b"headtail");
    }
}
