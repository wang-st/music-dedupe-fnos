// 执行页面的实际脚本，只替换浏览器 DOM、网络和定时器边界。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync(process.argv[2], 'utf8');
const finishesDuringStartup = process.argv[3] === 'finishes-during-startup';
const permanentDelete = process.argv[3] === 'permanent-delete';
const elements = new Map([...html.matchAll(/\bid="([^"]+)"/g)].map(([, id]) => [id, {
  id, value: '', textContent: '', innerHTML: '', disabled: false,
  hidden: ['tab-tracks', 'tab-failed', 'tab-logs', 'tab-settings', 'doPerm'].includes(id),
  style: {}, classList: {toggle() {}}, paused: true, src: '',
  addEventListener() {}, showModal() {}, close() {}, hasAttribute() {return false;},
}]));
elements.get('sort').value = 'path';
elements.get('gsort').value = 'newest';
elements.get('th').value = '56';
const donationKey = 'md_donation_decodes:';
const storage = new Map([['md_donation_seen:', '1']]);
let donationOpens = 0;
let dialogOpen = false;
const documentEvents = new Map();
const scanDialogEvents = new Map();
elements.get('scanDialog').addEventListener = (type, handler) => scanDialogEvents.set(type, handler);
elements.get('aboutDialog').showModal = () => {dialogOpen = true; donationOpens++;};
elements.get('aboutDialog').close = () => {dialogOpen = false;};
let roots = ['/music/A'];
let running = finishesDuringStartup;
let phase = 'done';
let scanResult = {decoded_total: finishesDuringStartup ? 1000 : 999};
let totalGroups = 1;
let revision = 'old';
let settingsRescan = false;
let scanError = '';
let confirmed = true;
const confirmations = [];
const deletions = [];
const alerts = [];
const requests = [];
let scheduledPoll;
const rows = {
  old: {id: 1, title: '旧目录歌曲', path: '/music/A/old.mp3', size: 123, duration: 12},
  new: {id: 2, title: '新目录歌曲', path: '/music/B/new.mp3', size: 456, duration: 12},
};
const context = vm.createContext({
  document: {
    querySelector: selector => selector === 'dialog[open]'
      ? (dialogOpen ? elements.get('aboutDialog') : null)
      : elements.get(selector.slice(1)) || null,
    querySelectorAll: () => [], addEventListener: (type, handler) => documentEvents.set(type, handler),
    visibilityState: 'visible',
  },
  location: {pathname: '/', search: '', hash: ''}, history: {},
  localStorage: {getItem: k => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v)},
  URLSearchParams, console,
  confirm: message => {confirmations.push(message); return confirmed;},
  alert: message => alerts.push(message),
  setInterval(callback) {scheduledPoll = callback; return 1;},
  clearInterval() {scheduledPoll = null;}, setTimeout, clearTimeout,
  fetch: async (path, options) => {
    const url = new URL(path, 'http://localhost');
    requests.push(url);
    let result;
    if (url.pathname === '/api/scan') {
      if (scanError) {
        result = {started: false, error: scanError};
      } else {
        roots = JSON.parse(options.body).roots || roots;
        running = true;
        result = {started: true};
      }
    } else if (url.pathname === '/api/config') {
      result = {roots, folderPicker: 'local'};
    } else if (url.pathname === '/api/settings') {
      result = {schema: [], values: {threshold: 0.22}, needRescan: settingsRescan};
    } else if (url.pathname === '/api/folders') {
      result = {folders: [], selected: [], parent: '', path: ''};
    } else if (url.pathname === '/api/status') {
      result = {running, phase: running ? 'analyzing' : phase, last_result: scanResult,
        total: 1, done: 1, stats: {tracks: 1}};
    } else if (url.pathname === '/api/groups') {
      result = {groups: [], totalGroups, totalDupes: totalGroups, totalWasted: 0};
      if (finishesDuringStartup) running = false;
    } else if (url.pathname === '/api/delete') {
      deletions.push(JSON.parse(options.body));
      result = {started: true};
    } else if (url.pathname === '/api/delete/status') {
      result = {running: false, total: 0, bytes: 0};
    } else if (url.pathname === '/api/tracks') {
      result = {items: [rows[revision]], total: revision === 'old' ? 300 : 1, size: 100};
    } else {
      throw new Error('Unexpected request: ' + path);
    }
    return {status: 200, json: async () => result};
  },
});
const flush = async () => {await new Promise(setImmediate);};
(async () => {
  vm.runInContext(html.match(/<script>([\s\S]*)<\/script>/)[1], context);
  await flush();
  if (permanentDelete) {
    assert.doesNotMatch(html, /data-tab="trash"|旧回收站|\/api\/trash/);

    confirmed = false;
    const remove = () => vm.runInContext("submitTrackDeletion([1], '首歌')", context);
    assert.equal(await remove(), false);
    assert.match(confirmations.at(-1), /永久删除.*无法恢复/);
    assert.deepEqual(deletions, []);
    confirmed = true;
    assert.equal(await remove(), true);
    assert.deepEqual(deletions, [{ids: [1], mode: 'permanent'}]);
    await flush();
    return;
  }
  if (finishesDuringStartup) {
    assert.equal(donationOpens, 0);
    assert.equal(typeof scheduledPoll, 'function', '首次发现扫描运行时就开始轮询');
    await scheduledPoll();
    assert.equal(donationOpens, 1, '扫描在页面加载结果时完成仍应弹出赞赏');
    return;
  }
  assert.equal(donationOpens, 0, '打开页面时不能为已经结束的扫描弹出赞赏');
  assert.equal(storage.has(donationKey), false);
  elements.get('tab-tracks').hidden = false;
  elements.get('tab-groups').hidden = true;
  await vm.runInContext("page = 3; sel.set(1, {size:123}); loadTracks()", context);
  assert.match(elements.get('tracks').innerHTML, /旧目录歌曲/);
  await vm.runInContext("pendingRoots = ['/music/B']; handleFolderAction(document.querySelector('#startSelected'))", context);
  await flush();
  assert.doesNotMatch(elements.get('tracks').innerHTML, /旧目录歌曲/, '换范围后必须移除旧目录行和选择框');
  assert.equal(vm.runInContext('page', context), 1, '全部歌曲必须回到第一页');
  assert.equal(vm.runInContext('sel.size', context), 0);
  assert.equal(elements.get('pager').innerHTML, '', '旧分页必须清空');

  revision = 'new';
  await vm.runInContext('lastGroupRefresh = Date.now() - 5000; poll()', context);
  await flush();
  assert.match(elements.get('tracks').innerHTML, /新目录歌曲/, '扫描过程中也应刷新当前歌曲页');
  assert.equal(requests.filter(url => url.pathname === '/api/tracks').at(-1).searchParams.get('page'), '1');

  elements.get('tracks').innerHTML = '';
  running = false;
  totalGroups = 0;
  await vm.runInContext('poll()', context);
  await flush();
  assert.match(elements.get('tracks').innerHTML, /新目录歌曲/, '扫描结束必须刷新当前歌曲页');
  assert.equal(elements.get('tsum').textContent, '1 首');
  assert.equal(elements.get('pager').innerHTML, '');
  assert.equal(donationOpens, 0, '累计解码 999 首还不提示赞赏');

  scanResult = {matched: 1};
  await vm.runInContext('watch(); poll()', context);
  assert.equal(donationOpens, 0, '重新配对结束后不弹出赞赏');
  scanResult = {decoded_total: 1000};
  phase = 'cancelled';
  await vm.runInContext('watch(); poll()', context);
  assert.equal(donationOpens, 0, '取消扫描不弹出赞赏');
  phase = 'done';
  context.document.visibilityState = 'hidden';
  await vm.runInContext('watch(); poll()', context);
  assert.equal(donationOpens, 0, '页面在后台时不弹出赞赏');
  context.document.visibilityState = 'visible';
  documentEvents.get('visibilitychange')?.();
  assert.equal(donationOpens, 1, '解码满 1000 首，即使没有重复组也会在回到前台后补弹');
  documentEvents.get('visibilitychange')?.();
  assert.equal(donationOpens, 1, '可见状态变化不会重复弹窗');
  assert.equal(elements.get('dismissDonation').hidden, false);
  assert.equal(storage.get(donationKey), '1000');
  elements.get('aboutDialog').close();
  scanResult = {decoded_total: 5999};
  await vm.runInContext('watch(); poll()', context);
  assert.equal(donationOpens, 1, '第二次提醒要等累计解码满 6000 首');
  vm.runInContext('showAbout()', context);
  assert.equal(donationOpens, 2);
  assert.equal(storage.get(donationKey), '1000', '手动打开关于不重算解码门槛');
  elements.get('aboutDialog').close();

  scanResult = {decoded_total: 6000};
  dialogOpen = true;
  await vm.runInContext('watch(); poll()', context);
  assert.equal(donationOpens, 2, '已有对话框时暂缓赞赏');
  dialogOpen = false;
  scanDialogEvents.get('close')?.();
  assert.equal(donationOpens, 3, '累计解码满 6000 首后，关闭其他对话框会补弹');
  assert.equal(storage.get(donationKey), '6000');
  elements.get('aboutDialog').close();
  await vm.runInContext('watch(); poll()', context);
  assert.equal(donationOpens, 3, '同一个解码门槛不重复弹出');

  scanResult = {decoded_total: 16005};
  settingsRescan = true;
  scanError = '目录已失去授权';
  await vm.runInContext('saveSettings()', context);
  await flush();
  assert.deepEqual(alerts, ['目录已失去授权']);
  assert.equal(donationOpens, 3, '重扫未启动时不能用上次结果弹出赞赏');

  await vm.runInContext('delTimer = 1; watch(); poll()', context);
  assert.equal(donationOpens, 3, '清理进行中暂缓赞赏');
  await vm.runInContext('pollDelete()', context);
  assert.equal(donationOpens, 4, '清理结束会补弹本次扫描的赞赏');
  assert.equal(storage.get(donationKey), '16000', '一次跨过多个门槛也只弹一次');
})().catch(error => {console.error(error); process.exitCode = 1;});
