# Luma scroll diagnostics

**English** · [简体中文](README.zh-CN.md)

Run `./luma` from the repository root. Offline analysis uses only the Python 3 standard library. Each measurement or analysis creates a private directory under `.local/harness/` with an HTML report (`index.html`) and machine-readable results (`report.json`). Reports include the source path, SHA-256 digest, execution status, and performance findings. Keep raw logs local because they may contain session information.

## Analyze existing results

Set `RUN` to the directory produced by a measurement or to its `result.json` file. Pass several paths to analyze multiple results. On a fresh checkout, start with the [offline tests](#test-the-harness).

```sh
./luma report "$RUN"
```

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
