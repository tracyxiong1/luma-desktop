const { app, BrowserWindow } = require('electron');
const fs = require('node:fs');
const path = require('node:path');

const title = process.env.LUMA_ELECTRON_PROBE_TITLE;
const destination = process.env.LUMA_ELECTRON_PROBE_STATE;
app.setName(title);
app.setDesktopName(title + '.desktop');
app.setPath('userData', path.join(path.dirname(destination), title + '-profile'));

const document = `<!doctype html>
<html lang="en">
<meta charset="utf-8">
<title>Electron IME Probe</title>
<style>
  body { font: 18px system-ui, sans-serif; margin: 32px; }
  textarea { display: block; width: 90%; margin-top: 10px; font: inherit; }
</style>
<label for="editor">Electron editor</label>
<textarea id="editor" rows="4"></textarea>
<script>
  const editor = document.querySelector('textarea');
  const events = [];
  for (const type of [
    'keydown', 'keyup', 'compositionstart', 'compositionupdate', 'compositionend', 'beforeinput', 'input',
    'select', 'selectionchange',
  ]) {
    editor.addEventListener(type, event => {
      events.push({
        type, key: event.key ?? null, data: event.data ?? null, trusted: event.isTrusted,
        inputType: event.inputType ?? null, length: editor.value.length,
        timeStamp: event.timeStamp,
        selectionStart: editor.selectionStart, selectionEnd: editor.selectionEnd,
      });
      if (events.length > 64) events.shift();
    });
  }
  window.editorSnapshot = () => {
    const {x, y, width, height} = editor.getBoundingClientRect();
    return {text: editor.value, events, focused: document.activeElement === editor,
            selectionStart: editor.selectionStart, selectionEnd: editor.selectionEnd,
            box: {x, y, width, height}, scale: devicePixelRatio};
  };
</script>`;

app.whenReady().then(async () => {
  const window = new BrowserWindow({
    title, width: 560, height: 330, autoHideMenuBar: true,
    frame: process.env.LUMA_ELECTRON_PROBE_FRAMELESS !== '1',
  });
  window.on('page-title-updated', event => event.preventDefault());
  await window.loadURL('data:text/html;charset=UTF-8,' + encodeURIComponent(document));
  let previous = '';

  const snapshot = async () => {
    if (window.isDestroyed()) return;
    try {
      const editor = await window.webContents.executeJavaScript('window.editorSnapshot()');
      const frame = window.getBounds();
      const content = window.getContentBounds();
      const value = JSON.stringify({...editor, frame, content, pid: process.pid, versions: process.versions});
      if (value !== previous) {
        fs.writeFileSync(destination + '.tmp', value);
        fs.renameSync(destination + '.tmp', destination);
        previous = value;
      }
    } catch (error) {
      if (!window.isDestroyed()) {
        console.error(error);
        app.exit(1);
      }
      return;
    }
    setTimeout(snapshot, 50);
  };
  await snapshot();
}).catch(error => {
  console.error(error);
  app.exit(1);
});

app.on('window-all-closed', () => app.quit());
