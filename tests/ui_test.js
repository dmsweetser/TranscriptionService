// Round-2 UI behavior tests (FEEDBACK.md items 1-3) for
// templates/user_interface.html. Runs the page's real <script> under a
// minimal fake DOM in node and drives it with SSE-shaped messages.
const fs = require('fs');
const path = require('path');
const html = fs.readFileSync(
  path.join(__dirname, '..', 'templates', 'user_interface.html'),
  'utf8'
);
const m = html.match(/<script>([\s\S]*?)<\/script>/);
if (!m) { console.error('no script block found'); process.exit(1); }

class FakeEl {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.className = '';
    this.dataset = {};
    this._innerHTML = '';
    this._textContent = undefined;
    this.scrollTop = 0;
    this.clientHeight = 300;
    this.classList = {
      _s: new Set(),
      add(c) { this._s.add(c); },
      remove(c) { this._s.delete(c); },
      contains(c) { return this._s.has(c); },
    };
  }
  get firstChild() { return this.children[0] || null; }
  appendChild(c) { this.children.push(c); return c; }
  removeChild(c) {
    const i = this.children.indexOf(c);
    if (i >= 0) this.children.splice(i, 1);
    return c;
  }
  set innerHTML(v) {
    this._innerHTML = v;
    this.children = v === '' ? [] : [{ placeholder: true }];
  }
  get innerHTML() {
    if (this._textContent !== undefined) {
      return this._textContent
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    }
    return this._innerHTML;
  }
  set textContent(v) { this._textContent = v; }
  get textContent() { return this._textContent || ''; }
  get scrollHeight() { return this.children.length * 100; }
  addEventListener() {}
}

const area = new FakeEl('div');
area.innerHTML = '<div class="placeholder">Waiting for transcription...</div>';
const statusDot = new FakeEl('div');
const statusText = new FakeEl('span');
const pageTitle = new FakeEl('h1');
const langTabs = new FakeEl('div');
let tabClickHandler = null;
langTabs.addEventListener = (ev, fn) => { if (ev === 'click') tabClickHandler = fn; };
const activeTab = new FakeEl('button');
langTabs.querySelector = () => activeTab;

global.document = {
  getElementById: (id) => ({
    transcriptionArea: area, statusDot, statusText, langTabs, pageTitle,
  })[id],
  createElement: (tag) => new FakeEl(tag),
};
let source = null;
global.EventSource = class {
  constructor(url) { this.url = url; source = this; }
  close() {}
};

eval(m[1]);

let passed = 0, failed = 0;
function check(name, cond) {
  if (cond) { passed++; console.log('  PASS ' + name); }
  else { failed++; console.log('  FAIL ' + name); }
}
const sentences = () =>
  area.children.filter((c) => c.className && c.className.startsWith('sentence'));
const send = (obj) => source.onmessage({ data: JSON.stringify(obj) });
function clickTab(lang) {
  const btn = new FakeEl('button');
  btn.classList.add('lang-tab');
  btn.dataset.lang = lang;
  tabClickHandler({ target: btn });
}

console.log('== item 3: one language at a time (English view) ==');
send({ type: 'transcription', text: 'Hello world' });
check('transcription renders in English view', sentences().length === 1);
send({ type: 'translation', lang: 'English', text: 'Hello world' });
check('English passthrough does NOT duplicate the bubble',
  sentences().length === 1);
send({ type: 'translation', lang: 'French', text: 'Bonjour' });
check('French translation hidden while in English view',
  sentences().length === 1);

console.log('== item 1: auto-scroll follows only at the bottom ==');
for (let i = 0; i < 5; i++) send({ type: 'transcription', text: 'Line ' + i });
check('view followed to bottom while at bottom',
  area.scrollTop === area.scrollHeight);
area.scrollTop = 0; // user scrolls up to read history
send({ type: 'transcription', text: 'While you were reading' });
check('no yank-down while scrolled up', area.scrollTop === 0);
area.scrollTop = area.scrollHeight - area.clientHeight; // back to bottom
send({ type: 'transcription', text: 'Follow again' });
check('following resumes at bottom', area.scrollTop === area.scrollHeight);

console.log('== item 2 + 3: language switch clears and filters ==');
clickTab('French');
check('switch clears the display', sentences().length === 0);
send({ type: 'transcription', text: 'English line' });
check('English transcript hidden in French view', sentences().length === 0);
send({ type: 'translation', lang: 'Spanish', text: 'Hola' });
check('Spanish hidden in French view', sentences().length === 0);
send({ type: 'translation', lang: 'French', text: 'Bonjour le monde' });
check('French translation renders', sentences().length === 1);
send({ type: 'translation', lang: 'French', text: 'Bonjour le monde' });
check('duplicate French translation deduped', sentences().length === 1);
clickTab('English');
check('switch back clears again', sentences().length === 0);
send({ type: 'transcription', text: 'Back again' });
check('English renders after switch back', sentences().length === 1);

console.log(`\n${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
