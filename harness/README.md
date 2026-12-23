# Luma scroll diagnostics

**English** · [简体中文](README.zh-CN.md)

Run `./luma` from the repository root. Offline analysis uses only the Python 3 standard library. Each measurement or analysis creates a private directory under `.local/harness/` with an HTML report (`index.html`) and machine-readable results (`report.json`). Reports include the source path, SHA-256 digest, execution status, and performance findings. Keep raw logs local because they may contain session information.

## Analyze existing results

```sh
./luma report .local/verification/preview-recovery-3lotzqrc \
  .local/verification/scroll-pair-b6r1zo2f \
  .local/verification/scroll-pair-wet9hx87 \
  .local/verification/scroll-pair-fbid_vkj
```

Pass one or more run directories or `result.json` files. This example uses historical data local to the development host and should exit with code 1. On a fresh checkout, use the unit tests below to try the diagnostic logic with small fixtures.

| Historical sample | Expected finding |
| --- | --- |
| [3lotzqrc](../docs/verification/2026-12-23-preview-link.md#独立于滚轮定时器的画布采样) | Recovery checks passed, but independent sampling caught a 278 ms stall at 1.5 Mbps. |
| [b6r1zo2f](../docs/verification/2026-12-23-lossless-strips.md) | Luma had a lower P95 interval than TigerVNC (242 vs. 771 ms) but still stalled for 334 ms. |
| wet9hx87 | The raw file lacks the process exit code, so the final assertions cannot be confirmed. |
| fbid_vkj | TigerVNC produced only five visible changes, too few for comparison. |

## Collect measurements

Prepare the remote components using the [quick start](../README.md#quick-start) and run `scripts/build.sh --release`. Both scenarios require Playwright and system Chromium. The pair scenario also needs system Google Chrome and TigerVNC. The first two commands print the underlying commands. The last two launch isolated tests.

```sh
./luma bench grid --dry-run
./luma bench pair --dry-run
./luma bench grid
./luma bench pair
```

- **grid** runs the [recovery test](../scripts/verify-preview-recovery.py) at 30, 1.5, and 4 Mbps on one connection. RGB sampling detects the first change. Independent animation callbacks measure subsequent gaps. Without independent samples the run cannot be marked clear.
- **pair** runs the [Chrome comparison](../scripts/measure-preview-scroll.py) in HD at 4 Mbps. It scrolls through cards with text and images and back using line-based wheel input. The report compares the first change, P95 interval, and longest interval. Both endpoints must meet checks for input count, scale, distance, and visible changes. Offline analysis also accepts historical one-way feed runs.
- The harness records the command, verifier digest, process exit code, and Git state before and after the run. A dirty checkout or a change of commit limits the evidence. Git metadata alone cannot identify the running binary. The benchmark lock coordinates only launches through this CLI. Other workloads can affect measurements.
- Keep the entire report directory. The pair script writes its raw JSON before its final assertions, so reading that file alone loses the final execution status.

## Interpret a report

| Exit code | Meaning |
| --- | --- |
| 0 | No issues observed in this run |
| 1 | Execution failed or the harness detected a problem |
| 2 | Insufficient evidence or invalid arguments |

When analyzing multiple results, a detected problem takes precedence. Each result records `execution` separately from `diagnosis`, which can be `clear`, `flagged`, or `inconclusive`.

The harness flags gaps above 150 ms between consecutive changes, following the recovery script's stall counter. The first change is measured separately. A single slowdown warrants investigation. Establishing a statistical regression requires repeated measurements. Canvas samples cannot establish physical display latency, long-term stability, or release readiness.

## Test the harness

```sh
python3 -B -m unittest discover -s tests -p test_scroll_harness.py
```

Offline tests cover sampling differences, threshold boundaries, relative slowdowns, incomparable runs, malformed data, and late assertion failures. The launcher test uses a temporary subprocess without starting a desktop.

## First isolated runs

The validation checkout used a copy of the release compositor and the stock VTE runtime. The first attempt used a symlink to VTE, which failed path validation. Copying the runtime resolved it. The capture adapter was built from the checked-out C source with `python3 -B scripts/build-headless-capture.py`.

Both probe processes exited with code 0. Their reports record local validation commits. The product baselines below use the original history. Each report directory on the development host contains a copy of `result.json` matching the digest in `report.json`. The source field retains the temporary path used during collection.

- **grid** on `d982668a`, in `.local/harness/bench-psl63b29/`. The longest intervals at 30, 1.5, and 4 Mbps were 90, 130, and 126 ms. The harness exited with code 0.
- **pair** on `9b4a909e`, in `.local/harness/bench-pvp09pjk/`. Excluding the first change, Luma and TigerVNC recorded P95 intervals of 137 and 483 ms and maximum intervals of 176 and 483 ms. Luma returned to the original pixels with zero RGB difference. The harness correctly exited with code 1 because the 176 ms gap exceeded the warning threshold. The stall remains open.
