use std::{
    os::fd::OwnedFd,
    time::{Duration, Instant},
};

use rustix::{
    event::{poll, PollFd, PollFlags},
    fs::{fcntl_getfl, fcntl_setfl, fstat, FileType, OFlags},
    io::{write, Errno},
    pipe::{pipe_with, splice, PipeFlags, SpliceFlags},
};
use smithay::{
    reexports::{
        calloop::Interest,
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
const WITHDRAWAL_WAIT: Duration = Duration::from_secs(1);

struct ClipboardRead {
    destination: OwnedFd,
    _destination_wake: Option<ClipboardWake>,
    input_wake: Option<ClipboardWake>,
    offer: ObjectId,
    recipient: ClientId,
    generation: u64,
    focus_epoch: u64,
    alternate_mime: Option<String>,
    withdraw_empty_offer: bool,
    phase: ReadPhase,
}

impl ClipboardRead {
    fn receiver_closed(&self) -> bool {
        let mut fds = [PollFd::new(&self.destination, PollFlags::empty())];
        // A pipe reports that its reader is gone even while the source is
        // idle and a splice from the empty upstream pipe would give EAGAIN.
        poll(&mut fds, Some(&Default::default())).is_ok_and(|_| {
            fds[0]
                .revents()
                .intersects(PollFlags::ERR | PollFlags::HUP | PollFlags::NVAL)
        })
    }
}

enum ReadPhase {
    Copying {
        pipe: OwnedFd,
        prefix: Option<(Vec<u8>, usize)>,
        wrote_data: bool,
    },
    WaitingForWithdrawal(Instant),
}

#[derive(Default)]
pub(crate) struct ClipboardReads {
    active: Vec<ClipboardRead>,
    withdrawn: Option<(ClientId, u64)>,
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
            || self.clipboard_reads.active.len() >= MAX_READS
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
            withdraw_empty_offer,
            phase: ReadPhase::Copying {
                pipe,
                prefix: None,
                wrote_data: false,
            },
        });
        Some(writer)
    }

    pub(crate) fn resume_captured_clipboard_read(
        &mut self,
        capture: ClipboardCapture,
        recipient: &ClientId,
        offer: &ObjectId,
        destination: OwnedFd,
    ) -> Option<OwnedFd> {
        if self.clipboard_reads.active.len() >= MAX_READS
            || !clipboard_pipe(&destination)
            || fcntl_getfl(&destination)
                .and_then(|flags| fcntl_setfl(&destination, flags | OFlags::NONBLOCK))
                .is_err()
        {
            return Some(destination);
        }
        let (pipe, prefix) = capture.into_stream();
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
            alternate_mime: None,
            withdraw_empty_offer: false,
            phase: ReadPhase::Copying {
                pipe,
                prefix: Some((prefix, 0)),
                wrote_data: false,
            },
        });
        None
    }

    pub(crate) fn refresh_clipboard_reads(&mut self) {
        let handle = self.display_handle.backend_handle();
        let now = Instant::now();
        let reads = &mut self.clipboard_reads;
        reads.active.retain_mut(|read| {
            if read.receiver_closed() || handle.get_client_data(read.recipient.clone()).is_err() {
                return false;
            }
            let offer_alive = || handle.object_info(read.offer.clone()).is_ok();
            match &mut read.phase {
                ReadPhase::WaitingForWithdrawal(deadline) => now < *deadline && offer_alive(),
                ReadPhase::Copying {
                    pipe,
                    prefix,
                    wrote_data,
                } => {
                    if let Some((bytes, offset)) = prefix {
                        return match write(&read.destination, &bytes[*offset..]) {
                            Ok(0) => false,
                            Ok(written) => {
                                *wrote_data = true;
                                *offset += written;
                                if *offset == bytes.len() {
                                    *prefix = None;
                                }
                                true
                            }
                            Err(Errno::AGAIN | Errno::INTR) => true,
                            Err(_) => false,
                        };
                    }
                    match splice(
                        &*pipe,
                        None,
                        &read.destination,
                        None,
                        SPLICE_BATCH,
                        SpliceFlags::NONBLOCK,
                    ) {
                        Ok(0) => (),
                        Ok(_) => {
                            *wrote_data = true;
                            return true;
                        }
                        Err(Errno::AGAIN | Errno::INTR) => return true,
                        Err(_) => return false,
                    }
                    if *wrote_data || !offer_alive() {
                        return false;
                    }
                    let current = read.generation == self.clipboard_generation
                        && read.focus_epoch == self.ime_gate.focus_epoch();
                    if current {
                        // Try the other plain text representation from the same source
                        // after the requested one reaches EOF without writing any data.
                        let alternate = read.alternate_mime.take().and_then(|mime| {
                            let (reader, writer) = pipe_with(PipeFlags::CLOEXEC).ok()?;
                            request_data_device_client_selection(&self.seat, mime, writer).ok()?;
                            Some(reader)
                        });
                        if let Some(alternate) = alternate {
                            read.input_wake =
                                ClipboardWake::watch(&self.loop_handle, &alternate, Interest::READ);
                            *pipe = alternate;
                            return true;
                        }
                    }
                    if !read.withdraw_empty_offer {
                        return false;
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
