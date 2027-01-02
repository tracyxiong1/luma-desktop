# Luma Desktop benchmarks

**English** · [简体中文](README.zh-CN.md)

Run `./luma` from the repository root. Each probe uses a temporary desktop and synthetic data. There is no online service or endurance-test prerequisite.

## 1. Running a measurement

Follow the [quick start](../README.md#quick-start) to prepare the remote dependencies. Build the release compositor and the matching headless exporter. The launcher sources `scripts/env.sh` automatically.

```sh
python3 -B scripts/build-headless-capture.py --check-scroll-copy
scripts/build.sh --release
./luma bench all --dry-run
./luma bench ci
```

| Use case | Command |
| --- | --- |
| Record a baseline | `./luma bench resources --repeat 3` |
| Compare a change | `./luma bench resources --repeat 3 --baseline "$BASE"` |
| Review two archived runs | `./luma compare "$BASE" "$NEW"` |
| Require clean, comparable runs and reject regressions | `./luma gate "$BASE" "$NEW"` |
| Run CI budgets and compare with a reference | `./luma bench ci --baseline "$BASE"` |
| Check 46 budgets with all local desktop dependencies and no VNC peers | `./luma bench ci-full` |
| Compare with TigerVNC and x11vnc | `./luma bench peers` |
| Add KasmVNC and its own viewer | `./luma bench peers --kasm` |
| Compare WayVNC on Sway separately | `./luma bench wayvnc` |
| Compare idle CPU, PSS and downlink on two native Wayland desktops | `./luma bench wayvnc --peer-resources` |
| Request lower JPEG quality from noVNC peers | `./luma bench peers --kasm --novnc-quality 0` |
| Include Xfce on both VNC peers | `./luma bench peers --xfce` |
| Compare connected idle CPU, PSS and downlink | `./luma bench peers --kasm --peer-resources` |
| Include native Chrome scroll animations | `./luma bench peers --native-scroll` |
| Run all 11 comparison groups (128 pairs) | `./luma peer-matrix` |
| Count leads across peer runs of one build | `./luma rank X11_RUN WAYLAND_RUN` |
| Check precise scrolling while the page repaints | `./luma bench precision` |
| Exercise every probe once | `./luma bench all` |

Set `BASE` and `NEW` to the directories printed on the first line of each run, or their `report.json` files. The launcher writes a private directory under `.local/harness/`, updates the standalone HTML and JSON after every probe and keeps partial results on interruption. The advisory lock covers only launches from this checkout. Run on a quiet machine. Each of the 1–100 repetitions runs the entire selection in order. A failure remains a failure after subsequent successful runs.

After the last probe, download `metrics.csv` from the local HTML for aggregates, sample counts, baseline deltas and relative regressions. Runs with budgets or peer targets also include `targets.csv`. The `passed` column describes a single target and `code` records the overall verdict. A run can pass an absolute limit and still fail on a relative regression or missing evidence. Rows marked `resource` show the gap to the lowest peer footprint and have no verdict. Both tables use UTF-8 with a BOM and stay local.

- CI requires a prepared Linux release build, Playwright, Chromium, Xvfb, xauth and X11 tools. Set `LUMA_TEST_CHROMIUM` to select the viewer binary. The test display is independent of the host desktop.
- The full suite also needs Google Chrome, GTK, XWayland and the input method runtime. Paired runs use the Debian packages `tigervnc-standalone-server`, `tigervnc-tools`, `x11vnc`, `x11-utils`, `websockify` and `novnc`. All displays, browser profiles and loopback endpoints belong to the fixture.
- The `agent`, `ci-full` and `all` suites exercise Chinese input. For Debian Backports Fcitx, use [bootstrap-fcitx-backports.sh](../scripts/bootstrap-fcitx-backports.sh). Restore the entire `.local/fcitx-backports` directory in CI. The package check rejects a symlink in place of this directory.
- `./luma report "$RUN"` reads one or more raw probe directories or `result.json` files offline with just the Python 3 standard library. The paired probe writes its raw result before final assertions. Only the launcher knows its exit status. Keep the complete harness directory for comparisons and release checks.
- When a probe exits with an error, the console and the local HTML report show its exit code and the location of its private `probe.log`. Check that log for the original assertion if the probe stopped before writing `result.json`. The public CI summary excludes these logs and their paths. If a verifier assertion fails, the report includes its script name and line number when available. The assertion details stay in the local log.

Each new probe records the host’s one-minute load average at the start and finish. Open the HTML execution details or inspect `host_load_1m` in JSON to spot contention from concurrent work. These machine-wide readings have no effect on scores. They are omitted if unavailable or if a previous exit is recovered without rerunning the probe.

### Getting feedback sooner

1. Run `./luma bench ci` on each change. For local debugging, rerun the affected scenario, such as `./luma bench precision` for precise scrolling. A focused test covers only its own scenario.
2. With complete reports from the same scenario, use `./luma compare "$BASE" "$NEW"` or `./luma gate "$BASE" "$NEW"`. Both recompute results offline without starting a desktop. The relative gate requires two clean, comparable builds.
3. Assign the extended suite, X11 comparisons and WayVNC comparisons to separate CI runners. Prepare builds, dependencies and output directories on each runner. Run both versions of each comparison on the same machine with identical CPU affinity and options. Preserve the entire alternating sequence of each paired run.

When you need the extended gate, run `./luma bench ci-full` directly. After the first four probes, the `first-round preview` on stderr shows how many of the 15 fixed budgets were met, which limits were missed and why any measurements are missing. This saves a separate `ci` run. Resuming after those four probes prints the preview again before the next probe starts. It covers only the first round and excludes baseline comparisons. Until all rounds finish, `--summary` keeps code 2 and an empty list of checks. Use the final exit code and report for admission.

During `ci` and `ci-full`, a completed probe can already exceed a maximum, even if later repetitions are faster. The first four probes in `ci-full` use the preview above. For all other probes the terminal reports the first maximum overrun for each budget before the next probe starts. These additional notices require complete samples and exclude percentiles and baseline changes. Resuming an unfinished run can repeat a notice. The final exit code and summary are unchanged.

Each checkout allows one active `bench`. X11 peers reserve a display number before the server starts. Checkouts owned by the same user share these reservations. To test parallel load on a single host, use separate builds and disjoint `taskset -c` ranges. Memory, storage and shared pages still interact, especially for PSS. Report those runs separately and measure reference resource usage one group at a time. Resume interrupted work as described below.

### Resuming an interrupted batch

The first line identifies the local run directory. If the benchmark is interrupted, set `RUN` to that directory and append `--resume "$RUN"` to the original command. The second command below only applies after an interruption.

```sh
./luma bench peers --kasm --repeat 8
./luma bench peers --kasm --repeat 8 --resume "$RUN"
```

Resume checks the checkout, build, scripts, environment, full probe schedule and baseline contents. Keep the original files under `.local/harness` and `.local/verification`. A live probe holds the benchmark lock. Finished probes retain their recorded exits and results, including failures. An attempt without an exit record keeps its log and restarts from the beginning of that probe, including both endpoints of a pair. Reports show interrupted attempts. Completed batches are closed. Offline reports support re-evaluation. Resuming requires local checkpoints and raw measurements.

With `--summary`, an accepted run first marks the public summary inconclusive (code 2) so an interrupted CI job cannot reuse a previous success. The benchmark marks `report.json` complete only after writing the local CSV files, HTML and any requested CI summary. If an export fails after the final probe, resume with the same arguments to regenerate it without collecting recorded probes again.

## 2. CI and regression policy

The [desktop workflow](../.github/workflows/ci.yml) runs `./luma bench ci --summary "$RUNNER_TEMP/luma-ci/benchmarks/metrics.json"`. This step follows the Release build and smoke tests, ahead of installing Firefox. A budget failure fails the job while still allowing the full suite to collect its functional results. Only the fixed numeric checks and their labels go into the artifact. Keep raw result files, logs, browser profiles and HTML local.

| Check | Per round | Initial release budget |
| --- | --- | --- |
| Trusted key or mouse press to canvas | 100 each, 2× HD, 50 Mbps, 20 ms RTT | P95 ≤ 85 ms each |
| Grid first change | 30, 1.5 and 4 Mbps on one connection, 90 ms RTT | Maximum ≤ 350 ms for each link |
| Grid motion | At least 20 active gaps per link | P95 ≤ 100 ms, maximum ≤ 150 ms |
| First confirmed input | One fresh Notes session | ≤ 15 s |
| Notes workflow, crash-free session, input accuracy | One workflow, one session, seven input checkpoints | All must pass |

For the 20 ms input profile, the reader verifies relay settings and bidirectional traffic. It checks consecutive trusted events against their start and observation timestamps. Overlapping inputs and latencies below 19 ms invalidate the batch. The 1 ms allowance accounts for browser clock rounding.

The extended `./luma bench ci-full` runs nine probes including the 15 checks above. Use `--summary` with a path outside the checkout or in an ignored directory. Use another complete `ci-full` run as the optional baseline. Each additional budget must hold in every round.

| Additional check | Conditions | Initial budget |
| --- | --- | --- |
| Pixel settling time | Grid and Settings, 2 Mbps, 90 ms RTT | ≤ 2.5 s and identical to lossless reference |
| Idle resources | Never connected, connected, disconnected, reconnected, 15 s each | ≤ 12% of one CPU core, 768 MiB PSS, 0.5 frames/s and 256 B/s downlink in each phase |
| Initial connection and reconnection | Local click confirmation | ≤ 2.5 s each |
| Interrupted connection | 4 Mbps, 90 ms RTT | All attempts recover, menu responds within 8 s of interruption |
| Application and delegated workflows | One fresh session each | First input ≤ 15 s, both workflows pass and both sessions exit cleanly |
| Scripted collaboration | Two Notes tasks | Both pass, approval to CLI control ≤ 5 s, reclaim click to confirmation ≤ 100 ms |

The grid probe uses 48 temporary application entries with bundled icons. It isolates the test session from the host catalog and requires at least 300 pixels of travel before scrolling. Rerun both builds when migrating to this fixture.

For each grid rate, the probe waits for the previous scroll to finish on the same connection. It requires an empty queue and a stable canvas for 250 ms. Animation callbacks track the first visible column change after input. A sub-RTT change fails the round, allowing 1 ms for timestamp resolution. Omit `--settle-grid` when running the underlying recovery script to stress uninterrupted bandwidth changes.

Grid motion intervals cover adjacent visible changes between the first and last input. The gate also fails if the grid stops changing for more than 150 ms before release, even when no subsequent frame arrives. Settling after release is measured separately.

The probe now derives `animation.p95_ms`, `median_ms` and `max_gap_ms` from `active_gaps_ms`. When inspecting older results use `active_gaps_ms` directly. Their raw summaries could include one repaint after release.

When a grid gap exceeds 150 ms, the report includes the start of the longest gap and the longest pauses in browser animation callbacks and input dispatch within that gap. Inspect `animation.longest_gap` in the raw data to diagnose sampling delays. All stalls still count against the budget.

On estimated links below 2.2 Mbps the HD viewer can keep a level 4 preview within the existing 2.4 s transition deadline. This requires support from the exporter and a fresh Dock response while the window is still pending. It keeps a large lossless redraw from queuing ahead of the first actions. Use `./luma bench sharpness` to check the final Settings and grid pixels.

A slow large frame can temporarily limit speculative requests. While a fine wheel gesture continues, the viewer may request another frame after a large copy that transferred at most 12 KiB with a fragment duration under 45 ms. These requests are at least 56 ms apart and require a visible page, a completed frame and a pull-based connection.

Rebuild before each run. Match hardware and execution settings, scenario, repetitions, viewer version, probes and fixtures. The report includes Git state, commands, runtime and probe fingerprints, the observed compositor digest and source result hashes. Git metadata alone cannot prove that the build is fresh.

The recovery probe uses `--idle-recovery`. It waits for a health echo and a binary reply after a 1 × 1 framebuffer request. Both requests must be at most 250 ms old when the relay blocks the existing connection’s downlink. New connections can pass. This aligns the interruption with the same idle probe cycle across builds. The probe records all four ages in `fault_phase` and fails if the cycle does not align within 45 seconds. That wait counts toward total probe runtime. The 8 s recovery budget still runs from the interruption to a visible menu response.

The viewer checks gateway health and graphics delivery separately. With short text probes it sends `h:` and 22 Base64 characters for a 16-byte random value. The gateway echoes the same text by default. With image cache v3, receipts and interactive mode, both ends can opt into a binary reply on each connection. It carries a one-byte tag and the original 16 bytes. The viewer still requires an exact match. The probe interval is 1 second and the timeout is 3 seconds.

The downlink measurement includes the echo, the gateway’s independent Ping and other traffic. Including the WebSocket header, a short echo takes 26 bytes as text or 19 bytes in binary. The recovery probe counts the echo only as a health reply. It still requires a separate graphics response. After updating these readers, rerun both builds with the same measurement scripts.

The application catalog wakes on file changes or incoming requests, with the existing 250 ms refresh deadline. Active children and pending asynchronous work keep their short polling interval.

Without a controller idle policy, the gateway can sleep until the next heartbeat after one successful heartbeat and a drain of all queues and receipts. Sessions with an idle policy retain the shorter wait. Socket activity, ownership transitions, recording and shutdown can wake it earlier. Fragments, in-flight input, active recording and an unavailable notification descriptor keep the shorter wait. After a resize the exporter returns whole memory pages beyond the new image. It releases all frame pages after the last viewer disconnects. The next viewer still needs a validated full frame.

The startup, connection and recovery probes check viewer readiness on animation frames and verify canvas visibility before sending input. The startup timer starts just before a new desktop session launches, with the viewer browser and a blank page ready. It stops when Core confirms that `Meta+F6` moved keyboard focus to the Dock. This excludes local browser startup and the return trip of the updated image. The keyboard and pointer probes separately measure input to canvas. After any probe change, rerun both builds with the updated scripts to separate changes in measurement overhead from product improvements.

To investigate a slow first grid update, inspect `grid-onset.json` in the verification directory. Its `frames.samples` cover only the beginning of the gesture. The `backdrop_filters` counters track refreshes, reuse and direct drawing. The grid shader samples vertically inside the panel. Changes confined to the outer top or bottom padding preserve the cached grid backdrop. Side padding, shape changes and ordinary popups still invalidate the cache.

On a new connection the compositor can present a new layout before the viewer receives the framebuffer size. When this happens, the viewer requests one pixel so the exporter can deliver the new size. Input still waits for a fresh full frame at the correct size and a second configuration check after decoding.

The version comparison shows absolute and relative changes. Rates use percentage points and a zero baseline has no relative change. Peer timings are shown for context. A slowdown in another product cannot fail the Luma regression check. The leaderboard still compares Luma with the best peer measured in the current run.

If the suites, probe counts or metric coverage differ, `compare` still shows the deltas for matching rows and lists the gaps. Omitting a slow scenario from the candidate cannot result in success. Incomplete evidence returns 2 unless a known failure takes precedence with 1.

Keep the same number of Luma-first and peer-first trials in both runs. `compare` can quantify a change from a slow baseline if all samples and correctness checks are valid. A missing event, an incorrect final image or a failed probe makes the affected comparison inconclusive. A baseline with a scroll timing issue reported by the probe still blocks `gate`.

A workspace Release build compiles the Shell, Settings and Notes with Qt's [QML disk cache](https://doc.qt.io/qt-6/qmldiskcache.html) using an offscreen engine. Each fresh desktop validates the inputs and copies the bytecode to its own private cache. The timer includes seeding, Shell startup, viewer connection and the first confirmed input. A stale or missing archive falls back to loading the sources. The Shell, Settings, the Notes input probe and the default Notes launcher use this session-specific directory. Opening a document with a file argument and starting other applications keep their existing cache paths. The session records `shell_qml_seeded`. Installed releases continue to use their bundled bytecode. To test the source path, set `QML_DISABLE_DISK_CACHE=1` for both runs.

The archive depends on the absolute checkout path and source timestamps. In a copied or moved checkout, run `source scripts/env.sh && python -IB scripts/workspace_qml.py` from the new root to regenerate it. Each probe records `shell_qml_seeded` in `report.json` and the HTML details when available. An absent flag means the state was unrecorded. A mix of seeded and unseeded sessions within a run prevents a strict gate or peer ranking from passing. Separate builds can each use their normal startup path.

Keep CPU affinity, libc and operator settings identical. The headless compositor and capture process default to a 1 MiB [glibc mmap threshold](https://sourceware.org/glibc/manual/latest/html_node/Memory-Allocation-Tunables.html) to release large buffers after scrolling or resizing. Explicit `MALLOC_MMAP_THRESHOLD_` and `glibc.malloc.mmap_threshold` overrides take precedence. Reports store a combined fingerprint of selected allocator, renderer and input redraw settings.

The headless software compositor defaults to 12 [llvmpipe rendering threads](https://docs.mesa3d.org/envvars.html#envvar-LP_NUM_THREADS) when the process has at least 16 logical CPUs available. Explicit `LP_NUM_THREADS` settings take precedence. Smaller machines and other drivers keep their original settings.

Interactive headless sessions set the [Qt Wayland frame callback timeout](https://codebrowser.dev/qt6/qtbase/src/plugins/platforms/wayland/qwaylandwindow.cpp.html#60) to 500 ms for the Shell alone. On machines with few cores, switching to HD can exceed [Qt’s default 100 ms](https://codebrowser.dev/qt6/qtbase/src/plugins/platforms/wayland/qwaylandwindow_p.h.html#327) and repeatedly trigger full-window repaints. An explicit `QT_WAYLAND_FRAME_CALLBACK_TIMEOUT` takes precedence. The gate still enforces 100 ms P95 and a maximum of 150 ms between canvas changes.

For software rendering, the headless compositor reads back regions of at least 1 MiB in strips of 32 rows. It writes the strips into one frame file in display order and seals the file after the last row. Smaller regions and GPU transfers keep a single readback per region.

For a focused application's response to a key or button press, the software compositor can compare large shared-memory updates before releasing the previous buffer. It narrows damage only for an exact mapping with differences confined to a small range of rows. The scan covers at most 8 MiB per buffer in blocks of up to 32 KiB. It skips scrolling and any response within 6 ms of a redraw deadline. Before each block read it checks the 6 ms scan budget. If time has run out, it keeps the entire original damage region. Use end-to-end input to canvas latency to account for the scan itself.

The [relative checks](criteria.py) reject a latency or resource increase above `max(10% of baseline, absolute noise floor)`. Floors include 5 ms for keyboard and pointer, 0.5 percentage points of one core for aggregate CPU and 16 MiB for PSS. Success rates may not decrease and stall rates may not increase. On identical runners, use both a reference and the absolute budgets. Shared hosted runners use the initial absolute budgets.

Exit code 0 means the checks passed, 1 means a probe failed or a problem was detected, and 2 means insufficient evidence or bad arguments. Failure takes precedence. A dirty build is inconclusive for release. Exploratory comparisons still show matched deltas. `compare` reports differences while `gate` enforces them.

Use the command exit code or the top-level `code` in the CI summary. Its `checks` list contains absolute budgets only. Relative regressions can fail a run even when all absolute checks pass. Save the full `report.json` to use as a baseline. Standalone comparisons enforce the same minimum sample counts and window lengths as CI.

## 3. Paired targets

The default `peers` run performs four paired trials against each product. Each side goes first twice. Use at least four balanced rounds per product to score a run. Both VNC products use system noVNC and websockify. x11vnc uses a private Xvfb with separate input and output threads. Each peer and Luma run the same Chrome build, card page and 2× viewport at 4 Mbps and 90 ms RTT.

Each guest Chrome has its own home, XDG state, temporary directory and profile. Both get the same locale and system resource directories. The Wayland guest uses the Luma session bus. The X11 guest uses the private Xfce bus when present and has no session bus otherwise. Neither inherits desktop services or proxy settings from the developer's login. Rerun both sides after changes to this isolation policy.

The default isolates the two VNC servers without starting a full X11 desktop. Add `--xfce` to run the peers with xfwm4 (compositing off), xfdesktop, xfsettingsd and xfce4-panel on a private session bus. This needs Debian packages `xfwm4`, `xfdesktop4`, `xfce4-settings`, `xfce4-panel`, `dbus-daemon` and `x11-utils`. The isolated session skips login autostarts. Each combination is scored independently.

Paired runs use `--trace-frames --memory-trace` for Luma. The exporter writes frame diagnostics to an anonymous Linux memory file so synchronous disk writes do not stall delivery. After the session stops, the probe archives the trace under `live/remote-exporter-1.log` in the raw trial directory. This also runs on assertion failures. Killing the whole probe can prevent archival. The temporary log storage is outside the service processes' PSS. Remeasure both builds if the logging mode changes.

### Optional KasmVNC comparison

On Debian 12 compatible x86_64 Linux, run the following once to prepare [KasmVNC 1.5.2](https://github.com/kasmtech/KasmVNC/releases/tag/v1.5.2), then run the three-way suite. The helper uses `curl`, checks the pinned SHA-256 and unpacks the official package under `.local/kasmvnc` using `dpkg-deb`. It leaves existing installations in place and starts no system services.

```sh
scripts/bootstrap-kasmvnc.sh
./luma bench peers --kasm
```

Each KasmVNC trial uses a private display, a disposable local account, the bundled viewer, 2× resolution, [quality preset](https://docs.kasmvnc.com/docs/clientside) 1 and bandwidth preference. Combine with `--xfce` or `--native-scroll` as needed. Run `./luma bench kasm` for a single diagnostic pair, or `./luma bench all --kasm` for full coverage. The standard CI suite needs no KasmVNC installation.

### Optional 25 Hz input for X11 comparisons

```sh
./luma bench peers --scroll-clock paced
./luma bench peers --kasm --scroll-clock paced
```

The default still dispatches on animation frames. The fixed-travel option schedules 120 wheel events with `scheduler.postTask` on both viewers. Rendering stays on animation frames. Missing scheduler support invalidates the trial. The two-product suite uses three lines per event. Adding KasmVNC switches every viewer to 50 pixels per event.

Each viewer records 119 intervals over a nominal 4,760 ms (up to 5% drift). An input cannot precede its 40 ms time slot. Same-direction intervals must be at least 32 ms, and all five direction changes require at least 40 ms. Dispatch lateness must stay within 40 ms at P95 and 150 ms at maximum. Reports retain all 120 dispatch timestamps for replay. Both pages must receive six alternating legs of 2,400 CSS pixels and return to the starting offset. The existing 4 s image deadline and performance targets still apply. Compare baselines using the same clock, products and settings. This option excludes `--native-scroll`. The relative `timer` remains exclusive to the 480-event WayVNC suite.

### Independent WayVNC comparison

Both desktops use native Wayland. The preparation step requires Debian 12 amd64 package indexes, `apt-get`, `dpkg-deb`, Chrome, noVNC, websockify and D-Bus. It verifies the pinned packages and extracted binaries in `.local/wayvnc`. Set `LUMA_WAYVNC_ROOT` for a prepared cache elsewhere. Benchmark runs check the local files offline. Run `python3 -B scripts/peer_wayvnc.py --check` offline to verify the local files and identify missing host libraries. Use an unprivileged user and a short runtime path such as `TMPDIR=/tmp`.

```sh
python3 -B scripts/peer_wayvnc.py
./luma bench wayvnc
./luma bench wayvnc --novnc-quality 0
./luma bench wayvnc --scroll-clock timer --repeat 8
./luma bench wayvnc --scroll-clock timer --novnc-quality 0 --repeat 8
./luma bench wayvnc --scroll-clock paced --repeat 8
./luma bench wayvnc --scroll-clock paced --novnc-quality 0 --repeat 8
./luma bench wayvnc --scroll-clock paced --peer-resources
./luma bench wayvnc --scroll-clock paced --peer-resources --guest-background
```

Sway 1.7 runs on a 2240 × 1408 headless Pixman output at 2× scale and 60 Hz with a private session bus. WayVNC 0.5 uses its [default 30 FPS limit](https://manpages.debian.org/bookworm/wayvnc/wayvnc.1.en.html). It serves a private Unix socket through an authenticated loopback bridge. This scenario is optional and separate from `peers`, `all` and the CI suites.

On the test host, a 50 px wheel event produced 180 CSS pixels of travel on Sway. Set [`scroll_factor`](https://manpages.debian.org/bookworm/sway/sway-input.5.en.html) to 2/3 for 120 CSS pixels per step. A 120-input default-quality pilot yielded only five visible changes, below the six-change floor. For the dedicated comparison each side repeats the same continuous path four times at 40 ms intervals. All 480 inputs must produce 24 alternating legs of ±2,400 CSS pixels. The visible-change threshold, four-second pixel deadline and drain limit still apply. Score the seven targets independently. Keep traffic and timing distributions separate from the 120-input X11 trials.

By default `requestAnimationFrame` (`--scroll-clock raf`) both dispatches wheel events and samples the canvas. After a delayed frame, each viewer still dispatches the full sequence and samples for at least 640 ms after the last actual input. Both viewers time out 10 seconds past the nominal duration. Late frames can bunch the next inputs. Chrome can coalesce opposing deltas around a reversal. A wrong guest DOM wheel sum on any leg invalidates the comparison even when the page returns to its initial position. Check the endpoint, leg number and observed sum in the report.

Only `wayvnc` also supports `--scroll-clock timer`. Each endpoint schedules the next input 40 ms after the last actual dispatch, skips catch-up bursts and still samples on animation frames. Timers share the page's JS thread. The report shows minimum, P95 and maximum gaps across 479 intervals, first-to-last input time and the observation window after release. Each gap must be at least 40 ms, total input time at most 105% of 19,160 ms and sampling must continue for at least 640 ms after release. Each late timer pushes back all subsequent inputs, making this a useful check for accumulated drift.

Use `--scroll-clock paced` for a fixed schedule. Both viewers must support [Scheduler.postTask](https://developer.mozilla.org/en-US/docs/Web/API/Scheduler/postTask). Input tasks run at `user-blocking` priority while animation frames still sample the canvas. The first event defines time zero. Subsequent event i is due at i × 40 ms and cannot be sent early. Consecutive steps in one direction can recover up to 8 ms per step with at least 32 ms between them. All 23 reversals require at least 40 ms.

Keep scores and baselines separate for all three clocks. Both timer modes require 19,160 to 20,118 ms from first to last dispatch and at least 640 ms of observation after release. The paced profile also caps dispatch lateness at 40 ms P95 and 150 ms maximum relative to each due time. Check guest DOM travel and visible response separately from viewer dispatch.

`--novnc-quality` requests a JPEG quality from 0 to 9. The [noVNC 1.3.0 default](https://raw.githubusercontent.com/novnc/noVNC/v1.3.0/core/rfb.js) is 6. To request lower quality use 0. The server determines the encoding and quality mapping, as illustrated by [NeatVNC 0.5.4](https://raw.githubusercontent.com/any1/neatvnc/v0.5.4/src/tight.c). The report keeps the requested level and checks the final pixels. KasmVNC retains its bundled viewer and settings. Score each requested quality separately.

### Idle resources after the same workload

To limit unrelated work during a short measurement, the harness passes `--disable-background-networking` and `--disable-component-update` to both guest Chrome instances. The page uses only loopback resources. Run `./luma bench peers --kasm --peer-resources --guest-background` separately to check sensitivity to Chrome's default background behavior. This setting can affect both CPU and memory. Keep it consistent across builds and score each configuration separately.

For X11, `--peer-resources` enables `--xfce`. For `wayvnc`, it keeps Sway and the same 480 inputs per endpoint. Keep these groups separate. After the same scroll, key and pointer sequence, each endpoint stays connected and settles for four seconds. Samples at 0, 5, 10 and 15 seconds measure CPU as a percentage of one core over the interval, final PSS and downstream bytes per second. Linux must allow reading `/proc/<pid>/smaps_rollup` for the launched processes. Missing samples, service exits or a reconnect invalidate the comparison.

For resource trials, start each guest Chrome immediately before its own turn. Close it and verify worker exit before measuring the other endpoint. Both desktops stay up. The report records Chrome age at the first idle sample on each side so that launch-order effects are visible.

The report counts desktop services and guest Chrome together and shows each separately. Luma includes its session manager and children. X11 peers include the private Xfce desktop, display server, VNC server and websockify where needed. The Wayland peer includes its private D-Bus session, Sway, WayVNC and websockify. Both sides exclude the viewer, page fixture and test network relay.

A positive gap means the largest Luma group mean exceeds the lowest peer mean. The terminal and HTML report count idle resource goals met. The goal for each metric is an unrounded gap of zero or less. To check it offline, read `gap` where `kind=resource` in `targets.csv`. Desktops run different background services, so the peer command reports these goals separately. Its exit code covers interaction targets and measurement integrity. Keep the options identical when comparing two builds.

### Inputs and recovery

For fixed-travel runs, open the page travel section in the local HTML report. It compares the wheel deltas delivered to each page with the changes in its sampled scroll positions, in CSS pixels. The table shows the total absolute distance of each series and checks every signed leg. Equal totals can hide different turns. The browser can merge position samples around a reversal, so a difference alone does not prove input loss. Rankings still use the delivered wheel deltas.

To inspect an earlier pair, run `./luma report "$PAIR"` with its raw directory. Keep `result.json`, `*-wheel.json` and `*-positions.json` together for both endpoints. The reader checks the counts, span, final offset and recorded range within each wheel time window. Missing or inconsistent samples appear as unavailable. The local `report.json` stores the signed legs and file hashes in `page_travel`. Replaying this diagnostic cannot certify the original process exit.

Window reservations vary by desktop. Use the same 848 × 436 CSS pixel scroll area, check the visible width after the scrollbar, height and total document height, and verify the header is unobstructed. A pre-existing paint that looks like a response before the 90 ms round trip invalidates the trial (1 ms timestamp tolerance).

By default each endpoint receives 120 three-line wheel events with six alternating 2,400 CSS pixel legs, 16 isolated 60 px wheel steps, 24 trusted key presses and 24 trusted pointer presses. The inner page paints a six-bit sequence. The outer viewer samples the matching number on the canvas. Before each event both endpoints wait the same sequence of 0–16 ms offsets to cover a 60 Hz refresh cycle. This avoids synchronizing all inputs with the frame callback. The measured interval starts at the trusted viewer event. The controlled comparison disables guest smooth scrolling on both sides to make travel reproducible. Use `--native-scroll` separately to measure Chrome's interpolation. Standalone `pair` and `x11vnc` keep native scrolling.

Both viewers sample the same card area before moving through the Dock. A change in the sampled red channel restarts the 250 ms quiet period. The probe fails if setup reaches one second or if two samples are at least 250 ms apart. A failed probe never retries a gesture. The first window ends on the first sample at or after 250 ms. The raw `pane_stability` field records changed frames in the first window, total changed frames and time spent beyond the first window. The fixed-travel HTML report shows these values separately from the timed inputs. Older records lack this diagnostic. Use the same probe revision on both builds when comparing versions.

The matched three-line wheel test records `line_setup` when this check finishes and validates each mode against the exporter’s `line_modes`. A setup change to level 3 requires a matching slow transfer and recovery before Dock entry. The original viewer lacks this pressure response. The probe still checks every mode and rejects unexplained downgrades. If the preview ended, the gesture must negotiate level 6 again. Travel, stalls and final pixels are checked separately. Earlier reports retain their verdicts.

The report separates the first key press and first pointer press in each round from the next 23 events per device. The first key press adds the marker to the page, which can require a larger repaint. The scored P95 includes all 24 inputs per device per round.

In the controlled profile, Luma also repeats the round trip at 40, 32, 24, 20 and 16 ms input spacing. These extra traces in `reversals.json` help distinguish a correct return position from two opposite steps that cancel each other. Check each leg as well as the final offset. They are separate from the paired score.

When the user reverses a run of discrete wheel notches on the same axis and at the same position, Luma leaves up to 40 ms after the previous seat reply to keep opposite steps from merging. Single steps, same-direction events and continuous touchpad input do not incur this delay. The original input deadline still applies.

With KasmVNC enabled, every viewer receives the same 50 px wheel steps, each expected to produce 120 CSS pixels in Chrome. Measure the first event on the fixed header and report its delivery separately. Luma must deliver it. Then send all 120 events over the cards. Verify all six signed distances even if Chrome coalesces events. Score each input configuration independently.

Count a visible change when the mean red channel across an 80 CSS pixel strip inside a thumbnail changes by over 32 levels in any physical row. This fixture-specific check reduces false positives from compression noise. Check pixel equality four seconds after release. The relay pauses reads at 256 KiB for every endpoint. Count subsequent traffic for up to 30 seconds until the queue is empty and at most 256 bytes arrive in a 250 ms window. The reported drain time includes that observation window and the probe’s local trace processing after the pixel deadline. Use it to diagnose the probe. It does not isolate network delay or time to sharpness. The 50 px profile checks pixels again after the drain and retains both results.

Matched card trials also check the time from the last visible change to dispatch of the final wheel event. Any Luma trial above 150 ms fails. Peer values are descriptive. This partial interval has no second paint and stays separate from inter-paint P95, maximum and stall rate. A visible change on the final input tick leaves a zero interval. Recovery after release is measured separately.

See `while_scrolling.release_clock` for dispatch and sampling timestamps. For earlier reports, subtract the first response and all inter-paint intervals from active input duration. The original first response was rounded to 0.1 ms. If that uncertainty straddles the 150 ms limit, the result is inconclusive.

### Leadership targets

The score compares Luma's worst group against the best measured peer for each metric. Both endpoints must receive the full travel and return to the start. Luma must restore identical pixels. A failed assertion, missing samples or mismatched travel prevents a passing decision.

| Metric | Relative target | Absolute ceiling |
| --- | --- | --- |
| Guest key and pointer P95 | Match or beat the fastest peer | 165 ms each |
| Median first scroll response | At least 10% faster | 200 ms |
| Active gap P95 | At least 10% lower | 80 ms |
| Largest active gap | Match or beat the best peer | 150 ms |
| Isolated wheel P95 | At least 10% faster | 270 ms |
| Mean downstream traffic during motion and recovery | Match or beat the lowest volume | Peer result |

A win applies only to the tested software, machine, page and link. The benchmark cannot establish market-wide leadership, physical display latency or production reliability.

Use `./luma bench peers --kasm --repeat 8` to assess how sensitive the result is to the measured trials. With at least eight complete, balanced trials per peer, the report resamples whole pairs with replacement 2,000 times within each peer and measurement order. Each draw recomputes the seven goals. The margin is the upper limit minus the measured value. A central 95% interval that crosses zero flags a ranking sensitive to the sample. These estimates describe this dataset only. All gate decisions use the original observations.

### Repeat all 11 comparison groups

Use a clean release build on a dedicated machine with all four peers, Xfce and Sway installed. Preview the commands first. The full run takes several hours.

```sh
./luma peer-matrix --dry-run
./luma peer-matrix
```

The command runs 128 pairs in order across input clocks, wheel units, WayVNC quality settings and guest background policies. The first line gives the output directory. Each numbered group has its own HTML, CSV and JSON reports. All groups record the start time of the matrix. The final `matrix.json` contains group exit codes, counts and rankings. Keep these local benchmark files private.

Use `./luma peer-matrix --resume DIR` after an interruption. It checks the build, environment and completed probes against the original plan. Failed measurements stay in the run. A failed group returns 1 for the matrix. Missing evidence without a failure returns 2. All groups passing returns 0. If the groups cannot be ranked together, `matrix.json` retains the individual exit codes and the reason. Idle resource comparisons remain separate. Use `./luma bench ci` for the regular CI gate.

### Count leads across scenarios

Use one machine and one build for your `./luma bench peers` or `./luma bench wayvnc` runs. Substitute their directories or complete `report.json` files below. This works offline and in CI. The public CI budget summary `metrics.json` has no paired measurements.

```sh
./luma rank runs/x11 runs/sway/report.json
./luma rank runs/x11 runs/sway --json > ranks.json
```

Each report counts once. The command recomputes the seven metrics above from observations and counts idle resources only where measured. A lead means Luma's worst value was strictly below the best peer value in that run. Equal values count as ties. Meeting a target also requires the factors and ceilings above. Idle targets allow a tie with the lowest peer value. The `worst` entry shows the smallest margin (best peer minus Luma). A negative margin means Luma trailed. Run numbers start at 1 in argument order. Even 0.1 ms counts as a difference. These counts do not establish statistical significance.

Slow measurements still count. Runs with missing samples, functional failures or a dirty checkout appear in `excluded`. The command prints the remaining results and exits 2. Reused measurements, or differences in build, environment fingerprint, verifier or shared package versions across valid runs, cause an error and exit 2. When all reports count, the command exits 0 even if Luma trails. Keep using `bench` or `gate` for release checks.

### Checking precise scroll under load

After building Release, run `./luma bench precision`. It uses Luma, Chrome, Playwright and the local proxy. The `all` suite includes this probe. The fixed CI budgets and peer rankings remain independent.

Four rounds cover eight input phases spaced 150 ms apart per load. The report shows a pass rate and five timings per load, with eight one-way measurements and four round-trip restorations. It supports `--baseline`, `compare`, `gate` and `--resume`. A failed gesture suppresses timing aggregates for that run to avoid survivor bias. The restoration measurement is an upper bound. It includes the fixed 1,840 ms delay after release and a check that the page has settled.

All gestures share one session. The probe leaves the page at its actual position between gestures. A single offset error can invalidate the start position of later segments. Use the pass rate to assess a continuous sequence. To distinguish independent failures from a carried offset, inspect the first failure’s Wayland travel, DOM deltas, page displacement and starting position.

Run the script below for a shorter diagnostic. With `--rounds 8`, each start phase runs in both directions. The second gesture in a pair can overlap recovery from the previous gesture. Inspect the odd-numbered gestures separately to distinguish this effect.

```sh
source scripts/env.sh
python -B scripts/verify-precision-scroll.py --rounds 2
```

Each round includes six alternating gestures on a 2× card list at 4 Mbps and 90 ms RTT. Each gesture contains 64 pixel events of ±24 CSS px at a target interval of 40 ms. The page paints 0, 2 or 6 gradients per frame. Each load runs in both directions. The first line of output gives the local directory containing `result.json`, `warmup.json` and the raw `gesture-NN.json` files.

- All three response times start at the first viewer input. `first_wheel_ms` measures guest event delivery and `first_guest_ms` measures the first scroll reported by the page. `first_mark_ms` measures the first of two consecutive viewer samples showing that the starting mark has moved away. Two static black marks sit in the list gutter at different scroll positions. The check fails if motion appears only after the last input or the final mark is missing.
- `viewer32` records changes to the thumbnail. A repaint already in flight can change its contrast before a scroll arrives. `viewer72` is a secondary observation. Both maximum gaps include the wait before the first change and the tail through the last input. No primary change yields a null first change, a gap covering the gesture and a failed check.
- The script verifies the Wayland axis source and distance, DOM deltas, final position, and a 650 × 304 CSS px region after each pair. Recovery requires two pixel matches at least 120 ms apart with no queued or newly sent downstream bytes within six seconds of release. A failed check causes a nonzero exit. The diagnostic has no weight in the seven peer targets.

## 4. Measurement definitions

| Probe | Measurement |
| --- | --- |
| `latency` | Runs `keyboard` and `pointer` separately. Measures a trusted browser input to its numbered paint on the viewer canvas. |
| `scroll` | Runs `grid` and the TigerVNC `pair`. Measures first response separately from consecutive visible changes between first and last wheel. Gaps above 150 ms count as stalls per minute of active input. |
| `sharpness` | Last input to stable pixels in the grid and Settings at 2 Mbps and 90 ms RTT. Requires agreement with a forced lossless reference. The lossless mode switch is a separate event. |
| `resources` | One headless desktop before first connection, connected, disconnected and reconnected, 15 seconds per phase. Measures CPU as a percentage of one core, final PSS, idle redraws and downlink. Viewer processes are excluded from desktop totals. |
| `recovery` | Simulated link failure to detection, reconnection and visible menu response. Only confirmed interactive recovery counts as success. |
| `reliability` | Session start to confirmed Dock input, Notes edits, clipboard and retained state plus new input on reconnect. |
| `apps` | Chrome selection and punctuation, file round trip, selected file and task switching. |
| `agent` | Approved local CLI handoff, two verified Notes edits, trusted reclaim click to observed Core revocation, rejected old input and confirmed owner edit. Reclaim time is an upper bound. |

The sharpness probe switches from list to grid before checking hover feedback during a scroll. It polls every 40 ms for up to 30 intervals. Six successive samples must show the same hover pixel, no additional received bytes, no pending paint and no temporary compression. This keeps late tiles from the previous view out of the gesture. A timeout fails the probe.

Sampling at 2 Mbps and 90 ms RTT covers the grid and Settings content area. The last visible change in the sampled area and the viewer’s switch to lossless mode can occur at different times. The Settings probe also compares the surrounding sidebar and window with a forced lossless refresh. When bandwidth is constrained, Luma starts a large pane’s repaint at the first band intersecting the scroll area and retains unsent pixels until requested.

When an icon in the first or last grid row changes under the pointer, the exporter checks the columns on either side row by row. It copies matching pixels only, leaving at least one scroll displacement between the copies to preserve both sources. Run `--check-scroll-copy` to cover both directions, boundary displacements, wide icons and unaligned updates.

When the panel clock updates during a scroll, the exporter checks the rectangle count and request bounds. It keeps distant updates separate if they fit the encoder limit and the request cannot split them further. It retains the bounding rectangle when those checks fail.

[Launch](cli.py), [validation](evaluate.py), [aggregation](metrics.py) and [reporting](report.py) are separate. Timing statistics pool raw observations by workload and use nearest-rank percentiles. Comparisons use the median below 20 samples. The HTML hides P99 below 100. Pool success counts and denominators including failed attempts. Partial timings from failed probes never form a performance baseline.

```sh
python3 -B -m unittest discover -s tests -p 'test_benchmark*.py'
python3 -B -m unittest discover -s tests -p 'test_scroll_harness.py'
```
