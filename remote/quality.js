import { t } from './i18n.js';

// Measure the existing transport, including compressed image-cache bytes.
// An idle desktop does not continuously produce new frames.
export function sampleQuality(client, previous, now) {
  const {health} = client;
  const bytes = client.imageReuse?.wireBytes ?? health.receivedBytes;
  const frames = health.decodedUpdates;
  const seconds = previous?.health === health ? (now - previous.now) / 1000 : 0;
  return { health, now, bytes, frames, rtt: health.roundTripMs,
    fps: seconds > 0 ? (frames - previous.frames) / seconds : null,
    mbps: seconds > 0 ? (bytes - previous.bytes) * 8 / seconds / 1e6 : null };
}

// Place measured probes at their actual times. Missing history stays blank.
export function latencyChart(samples, now) {
  const recent = samples.filter(sample => now - sample.time <= 30000);
  const peak = Math.max(20, ...recent.map(sample => sample.value));
  const seconds = Math.max(5, Math.ceil((now - (recent[0]?.time ?? now)) / 5000) * 5);
  const points = recent.map(({time, value}) => [
    260 - 256 * (now - time) / (seconds * 1000), 46 - 38 * value / peak,
  ]);
  const line = points.length >= 2 ? 'M' + points.join('L') : '';
  const end = points.at(-1);
  const area = line ? line + 'V54H' + points[0][0] + 'Z' : '';
  return {line, area, end, seconds};
}

export function connectionPanel(currentClient) {
  const element = id => document.getElementById(id);
  const panel = element('quality-panel');
  const button = element('quality-open');
  const more = element('more-tools');
  let timer, previous;
  const anchor = () => more.contains(button) ? element('more-options') : button;
  function position() {
    if (!panel.matches(':popover-open')) return;
    const rect = anchor().getBoundingClientRect();
    const left = rect.left + (rect.width - panel.offsetWidth) / 2;
    panel.style.setProperty('--panel-top', Math.round(rect.bottom + 10) + 'px');
    panel.style.setProperty('--panel-left', Math.max(10, Math.min(Math.round(left),
      document.documentElement.clientWidth - panel.offsetWidth - 10)) + 'px');
  }
  function refresh() {
    const client = currentClient();
    if (!client?.health || client.health.stopped || document.hidden) {
      previous = null;
      return;
    }
    previous = sampleQuality(client, previous, performance.now());
    const {health, now, rtt, fps, mbps} = previous;
    const status = element('quality-status');
    const level = rtt == null ? 'waiting' : rtt < 80 ? 'good' : rtt < 150 ? 'fair' : 'slow';
    status.textContent = {waiting: t('正在测量'), good: t('延迟较低'), fair: t('延迟适中'), slow: t('延迟较高')}[level];
    status.dataset.level = level;
    element('quality-rtt').textContent = rtt == null ? '—' : Math.round(rtt);
    element('quality-fps').textContent = fps == null ? '—' : t('{rate} 帧/秒', {rate: fps.toFixed(1)});
    element('quality-rate').textContent = mbps == null ? '—' :
      mbps < .1 ? (mbps * 1000).toFixed(1) + ' kbps' : mbps.toFixed(2) + ' Mbps';
    element('quality-size').textContent = client._canvas.width + ' × ' + client._canvas.height;
    const {line, area, end, seconds} = latencyChart(health.roundTrips, now);
    element('quality-trend').setAttribute('d', line);
    element('quality-area').setAttribute('d', area);
    element('quality-history').textContent = t('{seconds} 秒前', {seconds});
    const dot = element('quality-now');
    dot.style.visibility = end ? 'visible' : 'hidden';
    if (end) {
      dot.setAttribute('cx', end[0]);
      dot.setAttribute('cy', end[1]);
    }
  }
  panel.addEventListener('toggle', () => {
    clearInterval(timer);
    previous = null;
    window.removeEventListener('resize', position);
    if (panel.matches(':popover-open')) {
      more.hidePopover?.();
      position();
      window.addEventListener('resize', position);
      refresh();
      timer = setInterval(refresh, 1000);
      panel.querySelector('button').focus({preventScroll: true});
    }
  });
  panel.addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      event.preventDefault();
      panel.hidePopover();
      anchor().focus({preventScroll: true});
    }
  });
  panel.querySelector('button').addEventListener('click', () => anchor().focus({preventScroll: true}));
  return connected => {
    button.hidden = !connected || !panel.showPopover;
    if (button.hidden) panel.hidePopover?.();
  };
}
