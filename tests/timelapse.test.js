// Run the real player with a controlled animation clock and local snapshot names.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');
const source = fs.readFileSync(__dirname + '/../app/gallery/static/timelapse.js', 'utf8');

async function player(seconds, motion = [], delayed = -1, broken = -1) {
  const frames = seconds.map((s, i) => {
    const time = new Date(s * 1000).toISOString().slice(11, 19).replaceAll(':', '');
    return '20260101_' + time + '_000' + (motion.includes(i) ? '_m' : '') + '.jpg';
  });
  let now = 0, tick, current, finish;
  const elements = new Map();
  function element() {
    const handlers = {}, classes = new Set();
    return {
      classList: {
        add: c => classes.add(c), remove: c => classes.delete(c),
        toggle: (c, on) => on ? classes.add(c) : classes.delete(c),
        contains: c => classes.has(c),
      },
      style: {setProperty(k, v) { this[k] = v; }},
      getContext: () => ({drawImage(img) { current = frames.indexOf(img.src); }, clearRect() {}, fillRect() { current = 'gap'; }}),
      getAttribute(k) { return this[k]; }, setAttribute(k, v) { this[k] = v; }, removeAttribute(k) { delete this[k]; },
      addEventListener(k, fn) { handlers[k] = fn; }, click() { handlers.click({}); },
      dispatch(k, ev) { handlers[k](ev); },
      querySelector: get, querySelectorAll: sel => sel === '[data-speed]' ? buttons : [],
      children: [], appendChild(el) { this.children.push(el); }, remove() {},
    };
  }
  function get(sel) {
    if (!elements.has(sel)) elements.set(sel, element());
    return elements.get(sel);
  }
  const buttons = ['auto', '0.25', '0.5', '1', '2', '4'].map(x => Object.assign(element(), {'data-speed': x}));
  const context = {
    document: {...element(), documentElement: {lang:'en'}, createElement: element, createDocumentFragment: element},
    window: element(), T: {}, performance: {now: () => now},
    requestAnimationFrame(fn) { tick = fn; return 1; }, cancelAnimationFrame() { tick = null; },
    Image: class {
      set src(name) {
        this.name = name;
        const ready = () => name === frames[broken] ? this.onerror?.() : this.onload?.();
        if (name === frames[delayed]) finish = ready;
        else queueMicrotask(ready);
      }
      get src() { return this.name; }
    },
    fetch: async () => ({ok:true, text: () => '{}', json: () => ({frames, base:''})}),
  };
  vm.runInNewContext(source, context);
  context.timelapse.setActive(true);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(current, 0);
  assert.equal(buttons[0]['aria-pressed'], 'true');
  get('.tl-play').click();
  return {buttons, get, finish: () => finish(), advance(ms) { now += ms; tick?.(now); return current; }};
}

test('Auto stops on an isolated motion frame inside a fast step, then returns to 300x', async () => {
  const {advance, get} = await player([0,5,10,15,20,25,30,35,40,45,50], [2]);
  assert.equal(advance(34), 2);
  assert.equal(get('.tl-rate').textContent, '×40');
  assert.equal(advance(120), 2);
  assert.equal(advance(6), 3);
  assert.equal(get('.tl-rate').textContent, '×300');
  assert.equal(advance(67), 7);
  assert.equal(advance(67), 10);
});

test('Auto follows the snapshot interval and preserves consecutive motion from the first frame', async () => {
  const {advance} = await player([0,10,20,30,40,50,60], [0,1,2]);
  assert.equal(advance(240), 0);
  assert.equal(advance(10), 1);
  assert.equal(advance(250), 2);
  assert.equal(advance(250), 3);
  assert.equal(advance(67), 5);
});

test('A gap stays visible between motion events and a manual selection disables Auto', async () => {
  const {advance, buttons, get} = await player([0,5,10,110,115,120,125,130,135,140], [2,3,4,5]);
  assert.equal(advance(34), 2);
  assert.equal(advance(125), 'gap');
  assert.equal(get('.tl-rate').textContent, '×300');
  for (let i = 0; i < 3; i++) assert.equal(advance(67), 'gap');
  assert.equal(advance(67), 3);
  assert.equal(get('.tl-rate').textContent, '×40');
  buttons[3].click();
  assert.equal(buttons[0]['aria-pressed'], 'false');
  assert.equal(advance(67), 4);
  buttons[0].click();
  assert.equal(advance(67), 4);
  assert.equal(advance(60), 5);
});

test('Switching to Auto while a manual step buffers cannot lose motion', async () => {
  const {buttons, advance, finish} = await player([0,5,10,15,20,25,30,35,40], [2], 4);
  buttons[5].click();
  assert.equal(advance(67), 0);
  buttons[0].click();
  finish();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(advance(67), 2);
});

test('Loading another day restores Auto and stays paused', async () => {
  const {buttons, get, advance} = await player([0,5,10,15,20,25], [2]);
  buttons[3].click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(advance(67), 1);
  get('.tl-days').dispatch('click', {target: {closest: () => ({getAttribute: () => '2026-01-02'})}});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(advance(1000), 0);
  assert.equal(buttons[0]['aria-pressed'], 'true');
  get('.tl-play').click();
  assert.equal(advance(34), 2);
});

test('A missing snapshot at a gap boundary does not hide the outage', async () => {
  const {advance} = await player([0,5,10,110,115,120], [3], -1, 2);
  assert.equal(advance(67), 'gap');
  for (let i = 0; i < 4; i++) assert.equal(advance(67), 'gap');
  assert.equal(advance(67), 3);
});

test('A single marked snapshot has a visible mark at the start', async () => {
  const {get} = await player([0], [0]);
  const mark = get('.tl-strip').children.find(el => el.className === 'm');
  assert.equal(mark.style.left, '0%');
});
