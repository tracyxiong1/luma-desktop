"""Bound the offset between a headed viewer clock and the local monotonic clock."""
import time


CLOCK_GUARD_NS = 1_000_000
CLOCK_MAX_WIDTH_NS = 6_000_000
CLOCK_ANCHOR_BATCH = 12
CLOCK_ANCHOR_BATCHES = 4


def clock_anchors(page):
    anchors = []
    for _ in range(CLOCK_ANCHOR_BATCHES):
        for _ in range(CLOCK_ANCHOR_BATCH):
            before = time.monotonic_ns()
            browser = round(page.evaluate('performance.now()') * 1_000_000)
            after = time.monotonic_ns()
            anchors.append(dict(before_ns=before, browser_ns=browser, after_ns=after))
        lower, upper = clock_bounds(anchors)
        if upper - lower < CLOCK_MAX_WIDTH_NS:
            return anchors
    raise AssertionError(f'Clock calibration remained {upper - lower} ns wide after {len(anchors)} anchors')


def clock_bounds(anchors):
    # Bracket each browser timestamp by the local automation round trip. Pad for
    # browser clock coarsening rather than assuming its exact timer resolution.
    lower = max(anchor['before_ns'] - anchor['browser_ns'] - CLOCK_GUARD_NS for anchor in anchors)
    upper = min(anchor['after_ns'] - anchor['browser_ns'] + CLOCK_GUARD_NS for anchor in anchors)
    assert lower < upper, f'Clock anchors do not intersect: lower={lower}, upper={upper}'
    return lower, upper
