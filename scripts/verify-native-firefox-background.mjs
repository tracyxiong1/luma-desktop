import { execFileSync } from 'node:child_process';
import { setTimeout as delay } from 'node:timers/promises';

// The parent verifier owns this private Firefox process and its Xvfb.
const [address, windowId, mode] = process.argv.slice(2);
if (!/^ws:\/\/127\.0\.0\.1:\d+$/.test(address) || !/^\d+$/.test(windowId) ||
    (mode !== undefined && mode !== 'microphone'))
  throw new Error('Expected a private Firefox loopback endpoint and X11 window');

const socket = new WebSocket(address + '/session');
const pending = new Map();
let sequence = 0;
const deadline = setTimeout(() => {
  console.error('Firefox BiDi verifier timed out');
  process.exit(1);
}, 26000);

socket.addEventListener('message', ({data}) => {
  const reply = JSON.parse(data);
  const command = pending.get(reply.id);
  if (!command) return;
  pending.delete(reply.id);
  if (reply.type === 'error') command.reject(new Error(reply.error + ' ' + reply.message));
  else command.resolve(reply.result);
});

function command(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++sequence;
    pending.set(id, {resolve, reject});
    socket.send(JSON.stringify({id, method, params}));
  });
}

function keys(...keys) {
  execFileSync('xdotool', ['key', ...keys], {timeout: 4000});
}

try {
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, {once: true});
    socket.addEventListener('error', reject, {once: true});
  });
  await command('session.new', {capabilities: {}});
  const {contexts} = await command('browsingContext.getTree');
  if (contexts.length !== 1)
    throw new Error('The standalone Firefox fixture should start with one viewer tab');
  const target = {context: contexts[0].context};

  async function evaluate(expression) {
    const reply = await command('script.evaluate', {expression, target, awaitPromise: false});
    if (reply.type !== 'success') throw new Error('Firefox could not inspect the viewer');
    return reply.result.value;
  }

  async function stateAfter(hidden, continuous, label) {
    const until = Date.now() + 4500;
    let state;
    do {
      state = JSON.parse(await evaluate(`JSON.stringify({
        hidden: document.hidden,
        connected: document.body?.dataset.state === 'connected',
        continuous: document.querySelector('#continuous-updates')?.checked,
        pending: document.querySelector('#continuous-updates')?.disabled
      })`));
      if (state.hidden === hidden && state.continuous === continuous &&
          state.connected && state.pending === false) return state;
      await delay(50);
    } while (Date.now() < until);
    throw new Error(label + ' did not settle. Actual state ' + JSON.stringify(state));
  }

  execFileSync('xdotool', [mode === 'microphone' ? 'windowfocus' : 'windowactivate', '--sync', windowId],
               {timeout: 4000});
  if (mode === 'microphone') {
    const readyUntil = Date.now() + 5000;
    const permission = () => evaluate(`!document.hidden &&
      document.body?.dataset.state === 'connected' &&
      document.querySelector('#microphone')?.disabled === false`);
    while (!await permission()) {
      if (Date.now() >= readyUntil) throw new Error('The native viewer microphone is unavailable after connecting');
      await delay(65);
    }
    function writerActive() {
      const inputs = JSON.parse(execFileSync('/usr/bin/pactl', ['--format=json', 'list', 'sink-inputs'],
                                            {encoding: 'utf8', timeout: 2500}));
      return inputs.some(input => input.properties['application.name'] === 'Luma Remote Microphone');
    }
    async function microphoneState(hidden, pressed, label) {
      const until = Date.now() + 5000;
      let state;
      do {
        state = JSON.parse(await evaluate(`JSON.stringify({
          hidden: document.hidden,
          connected: document.body?.dataset.state === 'connected',
          pressed: document.querySelector('#microphone')?.getAttribute('aria-pressed') === 'true',
          status: document.querySelector('#microphone-status')?.textContent
        })`));
        if (state.hidden === hidden && state.connected && state.pressed === pressed &&
            writerActive() === pressed) return state;
        await delay(65);
      } while (Date.now() < until);
      throw new Error(label + ' did not settle. Actual state ' + JSON.stringify(state));
    }
    await evaluate(`window.lumaMicVisibility = [];
      document.addEventListener('visibilitychange', event => lumaMicVisibility.push(
        {state: document.visibilityState, trusted: event.isTrusted}));`);
    await evaluate("document.querySelector('#microphone').focus()");
    keys('space');
    const active = await microphoneState(false, true, 'Initial foreground capture');
    keys('ctrl+t');
    const hidden = await microphoneState(true, false, 'Capture after switching tabs');
    keys('ctrl+Page_Up');
    const returned = await microphoneState(false, false, 'Capture after returning to the original tab');
    if (returned.status !== '切到后台后麦克风已关闭，请重新开启。')
      throw new Error('The viewer did not explain why the microphone stopped');
    const visibility = JSON.parse(await evaluate('JSON.stringify(lumaMicVisibility)'));
    if (JSON.stringify(visibility) !== '[{"state":"hidden","trusted":true},{"state":"visible","trusted":true}]')
      throw new Error('Unexpected native visibility events ' + JSON.stringify(visibility));
    await evaluate("document.querySelector('#microphone').focus()");
    keys('space');
    const restarted = await microphoneState(false, true, 'Capture started again explicitly');
    console.log(JSON.stringify({active, hidden, returned, restarted, visibility}));
  } else {
    const foreground = await stateAfter(false, true, 'Initial continuous mode');
    keys('ctrl+t');
    const hidden = await stateAfter(true, false, 'Background pull mode');
    keys('ctrl+Page_Up');
    const resumed = await stateAfter(false, true, 'Foreground continuous mode');
    await evaluate("document.querySelector('#continuous-updates').focus()");
    keys('space');
    const manual = await stateAfter(false, false, 'Manual pull mode');
    keys('ctrl+Page_Down');
    const hiddenManual = await stateAfter(true, false, 'Background manual pull mode');
    keys('ctrl+Page_Up');
    const resumedManual = await stateAfter(false, false, 'Foreground manual pull mode');
    const saved = JSON.parse(await evaluate("sessionStorage.getItem('luma.viewer.encoding')"));
    if (saved?.continuousUpdates !== false) throw new Error('Manual pull was not persisted');
    console.log(JSON.stringify({foreground, hidden, resumed, manual, hiddenManual, resumedManual}));
  }
} finally {
  clearTimeout(deadline);
  socket.close();
}
