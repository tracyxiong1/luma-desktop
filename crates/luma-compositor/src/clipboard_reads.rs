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
        calloop::{Interest, LoopHandle},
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
    ime_gate::chromium_window,
    protected_paste::sensitive_plain_clipboard,
    Luma,
};

const MAX_READS: usize = 8;
const SPLICE_BATCH: usize = 64 * 1024;
const ALTERNATE_START_WAIT: Duration = Duration::from_secs(1);
const WITHDRAWAL_WAIT: Duration = Duration::from_secs(1);
const SHARED_READER_STALL: Duration = Duration::from_secs(1);
// Streaming starts at the small-paste limit. Keep a separate, bounded replay
// window for later receives of the same gesture, without delaying the stream.
const STREAM_REPLAY_LIMIT: usize = 4 * 1024 * 1024;

struct ClipboardRead {
    destination: OwnedFd,
    _destination_wake: Option<ClipboardWake>,
    input_wake: Option<ClipboardWake>,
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
    Copying {
        pipe: OwnedFd,
        wrote_data: bool,
        is_alternate: bool,
    },
    WaitingForWithdrawal(Instant),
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
    identity: Rc<()>,
    recipient: ClientId,
    pipe: OwnedFd,
    source_wake: Option<ClipboardWake>,
    chunk: VecDeque<u8>,
    retains_prefix: bool,
    eof: bool,
    destinations: Vec<StreamRecipient>,
}

impl CapturedStream {
    fn advance(&mut self, now: Instant) -> bool {
        if Rc::strong_count(&self.identity) == 1 {
            self.retains_prefix = false;
        }
        self.destinations
            .retain(|target| !receiver_closed(&target.fd));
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

#[derive(Default)]
pub(crate) struct ClipboardReads {
    active: Vec<ClipboardRead>,
    streams: Vec<CapturedStream>,
    withdrawn: Option<(ClientId, u64)>,
}

impl ClipboardReads {
    fn is_full(&self) -> bool {
        let streamed: usize = self
            .streams
            .iter()
            .map(|stream| stream.destinations.len().max(1))
            .sum();
        self.active.len() + streamed >= MAX_READS
    }
}

impl Luma {
    /// Observe the result of an actual clipboard receive without reading ahead
    /// or retaining the source data in compositor memory.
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
        let withdraw_empty_offer = chromium_window(&focus);
        if (!withdraw_empty_offer && alternate_mime.is_none()) || !clipboard_pipe(&destination) {
            return Some(destination);
        }
        let Ok((pipe, writer)) = pipe_with(PipeFlags::CLOEXEC) else {
            return Some(destination);
        };
        self.clipboard_reads.active.push(ClipboardRead {
            _destination_wake: ClipboardWake::watch(
                &self.loop_handle,
                &destination,
                Interest::WRITE,
            ),
            input_wake: ClipboardWake::watch(&self.loop_handle, &pipe, Interest::READ),
            destination,
            offer: offer.clone(),
            recipient: recipient.clone(),
            generation: self.clipboard_generation,
            focus_epoch: self.ime_gate.focus_epoch(),
            alternate_mime,
            alternate_after: Instant::now() + ALTERNATE_START_WAIT,
            withdraw_empty_offer,
            phase: ReadPhase::Copying {
                pipe,
                wrote_data: false,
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
        self.clipboard_reads.streams.push(CapturedStream {
            identity,
            recipient: recipient.clone(),
            source_wake: ClipboardWake::watch(&self.loop_handle, &pipe, Interest::READ),
            pipe,
            chunk: prefix.into(),
            retains_prefix: true,
            eof: false,
            destinations: vec![destination],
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
            .find(|stream| stream.retains_prefix && Rc::ptr_eq(&stream.identity, identity))
        else {
            return Some(destination);
        };
        match StreamRecipient::new(&self.loop_handle, destination) {
            Ok(destination) => {
                if !stream.eof && stream.source_wake.is_none() {
                    stream.source_wake =
                        ClipboardWake::watch(&self.loop_handle, &stream.pipe, Interest::READ);
                }
                stream.destinations.push(destination);
                None
            }
            Err(fd) => Some(fd),
        }
    }

    pub(crate) fn refresh_clipboard_reads(&mut self) {
        let handle = self.display_handle.backend_handle();
        let now = Instant::now();
        let reads = &mut self.clipboard_reads;
        reads.streams.retain_mut(|stream| {
            handle.get_client_data(stream.recipient.clone()).is_ok() && stream.advance(now)
        });
        reads.active.retain_mut(|read| {
            if receiver_closed(&read.destination)
                || handle.get_client_data(read.recipient.clone()).is_err()
            {
                return false;
            }
            let offer_alive = || handle.object_info(read.offer.clone()).is_ok();
            match &mut read.phase {
                ReadPhase::WaitingForWithdrawal(deadline) => now < *deadline && offer_alive(),
                ReadPhase::Copying {
                    pipe,
                    wrote_data,
                    is_alternate,
                } => {
                    let current = read.generation == self.clipboard_generation
                        && read.focus_epoch == self.ime_gate.focus_epoch();
                    // The compositor chose the alternate for the original
                    // selection and focus. Once delivery starts, finish it.
                    if *is_alternate && !*wrote_data && !current {
                        return false;
                    }
                    let eof = match splice(
                        &*pipe,
                        None,
                        &read.destination,
                        None,
                        SPLICE_BATCH,
                        SpliceFlags::NONBLOCK,
                    ) {
                        Ok(0) => true,
                        Ok(_) => {
                            *wrote_data = true;
                            return true;
                        }
                        Err(Errno::AGAIN)
                            if !*wrote_data
                                && read.alternate_mime.is_some()
                                && now >= read.alternate_after
                                && source_waiting(pipe) =>
                        {
                            false
                        }
                        Err(Errno::AGAIN | Errno::INTR) => return true,
                        Err(_) => return false,
                    };
                    if *wrote_data || !offer_alive() {
                        return !eof;
                    }
                    if current {
                        // Try the same source's alternate representation after
                        // an empty EOF or an initial wait with no bytes ready.
                        let alternate = read.alternate_mime.take().and_then(|mime| {
                            let (reader, writer) = pipe_with(PipeFlags::CLOEXEC).ok()?;
                            request_data_device_client_selection(&self.seat, mime, writer).ok()?;
                            Some(reader)
                        });
                        if let Some(alternate) = alternate {
                            read.input_wake =
                                ClipboardWake::watch(&self.loop_handle, &alternate, Interest::READ);
                            *pipe = alternate;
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
                    read.input_wake = None;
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
    use smithay::reexports::wayland_server::Display;
    use std::{os::unix::net::UnixStream, sync::Arc};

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

    fn stream(prefix: Vec<u8>) -> (CapturedStream, OwnedFd, Rc<()>) {
        let display = Display::<Luma>::new().unwrap();
        let (server, _peer) = UnixStream::pair().unwrap();
        let recipient = display
            .handle()
            .insert_client(server, Arc::new(crate::state::ClientState::default()))
            .unwrap()
            .id();
        let (pipe, writer) = pipe_with(PipeFlags::CLOEXEC | PipeFlags::NONBLOCK).unwrap();
        let identity = Rc::new(());
        let stream = CapturedStream {
            identity: identity.clone(),
            recipient,
            pipe,
            source_wake: None,
            chunk: prefix.into(),
            retains_prefix: true,
            eof: false,
            destinations: Vec::new(),
        };
        (stream, writer, identity)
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
        let (mut stream, writer, _gesture) = stream(vec![0; STREAM_REPLAY_LIMIT]);
        assert_eq!(write(&writer, b"tail").unwrap(), 4);
        drop(writer);
        let (mut healthy, receiver) = target(now);
        healthy.offset = STREAM_REPLAY_LIMIT;
        let (stalled, _stalled_receiver) = target(now - SHARED_READER_STALL);
        while write(&stalled.fd, &[0; 4096]).is_ok() {}
        stream.destinations.extend([healthy, stalled]);
        assert!(stream.advance(now));
        assert_eq!(stream.destinations.len(), 1);
        assert!(stream.advance(now));
        let mut output = [0; 4];
        assert_eq!(read(&receiver, &mut output).unwrap(), 4);
        assert_eq!(&output, b"tail");
    }

    #[test]
    fn a_reader_reaches_eof_while_another_pipe_is_still_full() {
        let now = Instant::now();
        let (mut stream, writer, _gesture) = stream(b"prefix".to_vec());
        write(&writer, b"tail").unwrap();
        drop(writer);
        let (fast, fast_reader) = target(now);
        let (paused, paused_reader) = target(now - SHARED_READER_STALL);
        while write(&paused.fd, &[0; 4096]).is_ok() {}
        stream.destinations.extend([fast, paused]);

        for _ in 0..3 {
            assert!(stream.advance(now));
        }
        assert!(stream.eof);
        assert_eq!(stream.destinations.len(), 1);
        assert_eq!(stream.destinations[0].offset, 0);
        let mut output = [0; 10];
        assert_eq!(read(&fast_reader, &mut output).unwrap(), output.len());
        assert_eq!(&output, b"prefixtail");
        assert_eq!(read(&fast_reader, &mut output).unwrap(), 0);

        while read(&paused_reader, &mut [0; 4096]).is_ok() {}
        assert!(stream.advance(now));
        assert_eq!(read(&paused_reader, &mut output).unwrap(), output.len());
        assert_eq!(&output, b"prefixtail");
    }

    #[test]
    fn a_later_reader_can_receive_the_finished_stream_during_the_same_paste() {
        let now = Instant::now();
        let (mut stream, writer, gesture) = stream(b"prefix".to_vec());
        assert_eq!(write(&writer, b"tail").unwrap(), 4);
        drop(writer);
        let (first, _receiver) = target(now);
        stream.destinations.push(first);
        for _ in 0..3 {
            assert!(stream.advance(now));
        }
        assert!(stream.eof && stream.retains_prefix && stream.destinations.is_empty());
        let (later, receiver) = target(now);
        stream.destinations.push(later);
        assert!(stream.advance(now));
        let mut output = [0; 10];
        assert_eq!(read(&receiver, &mut output).unwrap(), 10);
        assert_eq!(&output, b"prefixtail");
        drop(gesture);
        assert!(!stream.advance(now));
    }

    #[test]
    fn an_unfinished_stream_waits_for_a_reader_only_while_the_gesture_is_live() {
        let now = Instant::now();
        let (mut stream, writer, gesture) = stream(b"prefix".to_vec());
        let (first, reader) = target(now);
        stream.destinations.push(first);
        assert!(stream.advance(now));
        drop(reader);
        assert_eq!(write(&writer, b"tail").unwrap(), 4);
        assert!(stream.advance(now));
        assert!(stream.destinations.is_empty());
        assert_eq!(stream.chunk.make_contiguous(), b"prefix");
        drop(gesture);
        assert!(!stream.advance(now));
    }

    #[test]
    fn a_long_stream_releases_its_replay_buffer_and_keeps_forwarding() {
        let now = Instant::now();
        let (mut stream, writer, _gesture) = stream(vec![0; STREAM_REPLAY_LIMIT]);
        assert_eq!(write(&writer, b"tail").unwrap(), 4);
        drop(writer);
        let (mut destination, receiver) = target(now);
        destination.offset = STREAM_REPLAY_LIMIT;
        stream.destinations.push(destination);
        assert!(stream.advance(now));
        assert!(!stream.retains_prefix);
        assert_eq!(stream.chunk.make_contiguous(), b"tail");
        assert!(!stream.advance(now));
        let mut output = [0; 4];
        assert_eq!(read(&receiver, &mut output).unwrap(), 4);
        assert_eq!(&output, b"tail");
    }

    #[test]
    fn crossing_the_replay_limit_preserves_the_slower_readers_unread_bytes() {
        let now = Instant::now();
        let mut prefix = vec![0; STREAM_REPLAY_LIMIT];
        prefix[STREAM_REPLAY_LIMIT - 4..].copy_from_slice(b"head");
        let (mut stream, writer, _gesture) = stream(prefix);
        write(&writer, b"tail").unwrap();
        drop(writer);
        let (mut fast, fast_reader) = target(now);
        let (mut slow, slow_reader) = target(now);
        fast.offset = STREAM_REPLAY_LIMIT;
        slow.offset = STREAM_REPLAY_LIMIT - 4;
        stream.destinations.extend([fast, slow]);

        assert!(stream.advance(now));
        assert!(!stream.retains_prefix);
        assert!(stream.chunk.iter().copied().eq(b"headtail".iter().copied()));
        assert!(!stream.advance(now));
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
