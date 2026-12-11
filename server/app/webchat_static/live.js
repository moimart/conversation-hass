// PAL's browser, live: the browser container's screen over noVNC. Clicks and
// keys go straight to the page; nothing typed here reaches PAL's agent.
import RFB from './novnc/core/rfb.js';
import keysyms from './novnc/core/input/keysymdef.js';

const $ = (id) => document.getElementById(id);
const status = (t, bad) => { $('status').textContent = t; $('status').classList.toggle('bad', !!bad); };
const KEY = { Enter: 0xff0d, Backspace: 0xff08, Tab: 0xff09 };

let rfb = null, retry = 0;
function connect() {
  const url = (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host +
              location.pathname.replace(/\/?$/, '/') + 'ws';
  rfb = new RFB($('screen'), url, { wsProtocols: ['binary'] });
  rfb.scaleViewport = true;
  rfb.resizeSession = false;
  rfb.focusOnClick = true;
  rfb.addEventListener('connect', () => { retry = 0; status('Live'); });
  rfb.addEventListener('disconnect', (e) => {
    status(e.detail && e.detail.clean ? 'Disconnected' : 'Reconnecting…', true);
    rfb = null;
    retry = Math.min(retry + 1, 6);
    setTimeout(connect, 600 * retry);
  });
}

function key(sym) { if (rfb) rfb.sendKey(sym); }
function typeText(text) {
  for (const ch of text) {
    const sym = keysyms.lookup(ch.codePointAt(0));
    if (sym) key(sym);
  }
}

const typer = $('typer');
typer.addEventListener('input', () => { typeText(typer.value); typer.value = ''; });
typer.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' || e.key === 'Backspace' || e.key === 'Tab') {
    e.preventDefault(); key(KEY[e.key]);
  }
});
$('k-enter').addEventListener('click', () => key(KEY.Enter));
$('k-back').addEventListener('click', () => key(KEY.Backspace));
$('k-tab').addEventListener('click', () => key(KEY.Tab));
connect();
