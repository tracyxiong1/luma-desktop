import { execFileSync } from 'node:child_process';
import { setTimeout as delay } from 'node:timers/promises';

// The parent verifier owns this private Firefox process and its Xvfb.
const [address, windowId] = process.argv.slice(2);
if (!/^ws:\/\/127\.0\.0\.1:\d+$/.test(address) || !/^\d+$/.test(windowId))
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

  execFileSync('xdotool', ['windowactivate', '--sync', windowId], {timeout: 4000});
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
} finally {
  clearTimeout(deadline);
  socket.close();
}
