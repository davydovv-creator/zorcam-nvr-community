const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');

const source = fs.readFileSync(__dirname + '/../app/gallery/static/main.js', 'utf8');
const start = source.indexOf('  if (BASE) {', source.indexOf('var denied = false'));
const end = source.indexOf('  // the network changed', start);

function runPing(statuses) {
  let tick;
  let stopped = 0;
  let cleared = 0;
  const content = {textContent: '', className: ''};
  const page = {
    BASE: '/s/test',
    T: {'share.too_many': 'Viewer limit', 'live.embed_unavailable': 'Link unavailable'},
    document: {hidden: false, querySelector: () => content},
    setInterval(fn) { tick = fn; return 7; },
    clearInterval(id) { assert.equal(id, 7); cleared++; },
    stopLive() { stopped++; },
    fetch(path, options) {
      assert.equal(path, '/s/test/ping');
      assert.equal(options.cache, 'no-store');
      const status = statuses.shift();
      return status ? Promise.resolve({status}) : Promise.reject(Error('offline'));
    }
  };
  vm.runInNewContext(source.slice(start, end), page);
  return {
    async ping() {
      tick();
      await new Promise(resolve => setImmediate(resolve));
    },
    view: () => ({stopped, cleared, message: content.textContent, denied: page.denied})
  };
}

test('an active link closes on confirmed revocation', async () => {
  for (const status of [401, 403, 404, 429]) {
    const link = runPing([status]);
    await link.ping();
    assert.deepEqual(link.view(), {
      stopped: 1, cleared: 1, message: status === 429 ? 'Viewer limit' : 'Link unavailable', denied: true
    });
  }
});

test('temporary errors keep the player and revocation check active', async () => {
  const link = runPing([503, null, 204, 404]);
  for (let i = 0; i < 3; i++) {
    await link.ping();
    assert.deepEqual(link.view(), {stopped: 0, cleared: 0, message: '', denied: undefined});
  }
  await link.ping();
  assert.equal(link.view().stopped, 1);
});

test('each peer renews and stops only its own playback lease', async () => {
  const timers = new Map(), requests = [], rejected = [];
  const page = {
    setInterval(fn, ms) { assert.equal(ms, 5000); timers.set(fn, ms); return fn; },
    clearInterval(fn) { timers.delete(fn); },
    fetch(url, opts) {
      const ticket = opts.headers['X-Zorcam-Playback'];
      assert.equal(url, '/live/webrtc?cam=front');
      assert.equal(opts.method, 'POST');
      requests.push([ticket, opts.headers['X-Zorcam-Action']]);
      return Promise.resolve({status: ticket === 'one' ? 403 : 204});
    }
  };
  vm.runInNewContext(source.slice(source.indexOf('  function watchPlayback'), source.indexOf('  // one Live player')), page);
  const close = ['one', 'two'].map(ticket => page.watchPlayback('/live/webrtc?cam=front', ticket, () => rejected.push(ticket)));
  timers.forEach((value, tick) => tick());
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(rejected, ['one']);
  assert.equal(timers.size, 1);
  close.forEach(stop => stop());
  assert.equal(timers.size, 0);
  assert.deepEqual(requests, [['one','renew'], ['two','renew'], ['two','stop']]);
});
