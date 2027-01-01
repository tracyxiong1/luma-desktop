"""Trusted browser-to-browser input probe for the paired desktop fixture."""

# A six-bit sequence occupies a small part of the existing sticky header.
# No marker is drawn until the first key. The guest has no test control channel.
# Seen only by reading the same canvas a normal user sees, over the shaped link.
GUEST = b"""<script>
(() => {
  let sequence = 0;
  const bar = document.querySelector('header'), marker = document.createElement('span');
  marker.style.cssText = 'position:absolute;top:4px;left:280px;display:flex;pointer-events:none';
  const bits = Array.from({length:6}, () => {
    const cell = document.createElement('span');
    cell.style.cssText = 'height:20px;width:20px';
    marker.appendChild(cell);
    return cell;
  });
  function mark(e) {
    const key = e.type === 'keydown';
    if (!e.isTrusted || sequence >= 48) return;
    if (key ? (e.code !== 'KeyZ' || e.repeat) : (e.button !== 0 || e.target !== bar)) return;
    if (!sequence && !key) return;
    // An extra event or a reordered event permanently invalidates the trial.
    if (key !== (sequence % 2 === 0)) {
      sequence = 64;
      marker.remove();
      return;
    }
    if (!sequence) bar.appendChild(marker);
    ++sequence;
    bits.forEach((cell, i) => { cell.style.background = sequence & (1 << i) ? '#fff' : '#000'; });
  }
  addEventListener('keydown', mark, true);
  addEventListener('pointerdown', mark, true);
})();
</script>"""

VIEWER = """(canvas, [left, top]) => {
    const scale = canvas.width / 1120, ctx = canvas.getContext('2d');
    let sequence = 0, started, pending, invalid = false;
    const samples = [];
    function listen(e) {
        const key = e.type === 'keydown';
        if (pending || !e.isTrusted || e.target !== canvas ||
            key !== (sequence % 2 === 0) ||
            (key ? (e.code !== 'KeyZ' || e.repeat) : (e.pointerType !== 'mouse' || e.button !== 0))) {
            invalid = true;
            return;
        }
        started = performance.now();
        pending = key ? 'key' : 'pointer';
        ++sequence;
        requestAnimationFrame(read);
    }
    function read() {
        const data = ctx.getImageData((left+290)*scale, (top+14)*scale, 101*scale, 1).data;
        for (let i=0; i<6; ++i) {
            const at = i * 20 * scale * 4;
            for (let c=0; c<3; ++c) {
                if ((sequence & (1 << i)) ? data[at+c] < 185 : data[at+c] > 70) {
                    if (performance.now() - started < 3000) requestAnimationFrame(read);
                    return;
                }
            }
        }
        samples.push({kind:pending, sequence, ms:performance.now()-started});
        pending = null;
    }
    window.peerInput = samples;
    for (const type of ['keydown', 'pointerdown']) window.addEventListener(type, listen, true);
    window.endPeerInput = () => {
        for (const type of ['keydown', 'pointerdown']) window.removeEventListener(type, listen, true);
        if (invalid || pending) throw Error('Unexpected viewer input');
        return samples;
    };
}"""


def measure_input(page, canvas, point, sidebar):
    left, top = point[0] - sidebar - 120, point[1] - 180
    rect = canvas.bounding_box()
    click = rect['x'] + left + 540, rect['y'] + top + 14
    page.mouse.move(*click)
    page.wait_for_timeout(350)
    canvas.focus()
    canvas.evaluate(VIEWER, [left, top])
    # wait_for_function polls on animation frames. Immediately issuing every
    # event there would pin both products to one phase of the viewer's refresh.
    # Sweep a 60 Hz period in the same order for each device and endpoint.
    delays = [(i // 2 * 7) % 17 for i in range(48)]
    for i in range(48):
        page.wait_for_timeout(delays[i])
        if i % 2:
            page.mouse.click(*click)
        else:
            page.keyboard.press('z')
        page.wait_for_function('n => window.peerInput.length === n', arg=i + 1, timeout=4000)
    samples = page.evaluate('window.endPeerInput()')
    assert len(samples) == 48
    for sample, delay in zip(samples, delays):
        sample['dispatch_delay_ms'] = delay
    return samples


def first_wheel(canvas, point, path):
    """Record a cold wheel on the fixed header before measuring a warm scroll."""
    page = canvas.page
    box = canvas.bounding_box()
    x, y = point[0], point[1] - 166
    page.mouse.move(box['x'] + x, box['y'] + y)
    page.wait_for_timeout(250)
    canvas.evaluate("""(c, [x, y]) => {
        const rect = c.getBoundingClientRect();
        c.dispatchEvent(new WheelEvent('wheel', {bubbles:true, clientX:rect.left + x,
                        clientY:rect.top + y, deltaY:50}));
    }""", [x, y])
    page.wait_for_timeout(2000)
    return path.exists() and path.read_bytes() == b'0,120\n'


# Wait for a quiet card pane on both endpoints. A late pre-gesture paint
# restarts the observation window, never the time limit or any inputs.
CARD_PANE_SETUP = """async (c, [x, y, recordSetup]) => {
    const g = c.getContext('2d'), scale = c.width / 1120;
    const read = () => g.getImageData((x-110)*scale, (y-110)*scale, 240*scale, 68*scale).data;
    const quiet = 250, deadline = performance.now() + 1000;
    let baseline = read(), since = performance.now(), last = since;
    const initialUntil = since + quiet;
    let initialEnd, initialChanges = 0, changes = 0;
    const stats = now => ({initial_changes: initialChanges, changes,
                           extra_ms: Math.max(0, now - (initialEnd ?? initialUntil))});
    const fail = () => {
        const now = performance.now(), reason = now >= deadline ? 'timeout' : 'frame stalled';
        return Error('Card pane not stable before input (' + reason + ') ' + JSON.stringify(stats(now)));
    };
    do {
        // A suspended viewer cannot establish stability with one late frame.
        await new Promise((resolve, reject) => {
            const handle = requestAnimationFrame(() => { clearTimeout(timer); resolve(); });
            const timer = setTimeout(() => {
                cancelAnimationFrame(handle);
                reject(fail());
            }, Math.ceil(Math.min(last + quiet, deadline) - performance.now()));
        });
        const pixels = read();
        const now = performance.now();
        if (now >= deadline || now - last >= quiet) throw fail();
        for (let i = 0; i < pixels.length; i += 4) {
            if (baseline[i] === pixels[i]) continue;
            // A late refinement restarts the full quiet interval, never the deadline.
            baseline = pixels;
            since = now;
            ++changes;
            if (initialEnd === undefined) ++initialChanges;
            break;
        }
        if (now >= initialUntil) initialEnd ??= now;
        last = now;
    } while (last - since < quiet);
    if (performance.now() >= deadline) throw fail();
    const result = {pane_stability: stats(last)};
    // Close setup here, before Dock entry, without another viewer round trip.
    if (recordSetup) {
        const setup = window.lineProbe;
        window.lineProbe = null;
        result.line_setup = {...setup, count: window.wireQualities?.length ?? 0,
                             preview: window.sampleFrame().previewQuality};
    }
    return result;
}"""


# The 80 px inner band avoids the thumbnails' rounded corners. A JPEG
# refinement or a cursor update can flip a hash without moving the page.
# Require a row of the thumbnail to change visibly across the band.
CARD_MOTION = """() => {
    window.trackCardMotion = scale => {
        let previous;
        return pixels => {
            const rows = new Float32Array(68 * scale);
            const width = 80 * scale;
            let peak = 0;
            for (let y = 0; y < rows.length; ++y) {
                let i = 4 * scale * (240 * y + 30);
                let sum = 0;
                for (const limit = i + width * 4; i < limit; i += 4) sum += pixels[i];
                rows[y] = sum / width;
                if (previous) peak = Math.max(peak, Math.abs(rows[y] - previous[y]));
            }
            if (!previous || peak > 32) previous = rows;
            return peak;
        };
    };
}"""
