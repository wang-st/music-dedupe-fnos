// 执行页面的实际脚本，只替换浏览器 DOM、网络和定时器边界。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync(process.argv[2], 'utf8');
const elements = new Map([...html.matchAll(/\bid="([^"]+)"/g)].map(([, id]) => [id, {
  id, value: '', textContent: '', innerHTML: '', disabled: false,
  hidden: ['tab-tracks', 'tab-trash', 'tab-settings'].includes(id),
  style: {}, classList: {toggle() {}}, paused: true, src: '',
  addEventListener() {}, showModal() {}, close() {}, hasAttribute() {return false;},
}]));
elements.get('sort').value = 'path';
elements.get('gsort').value = 'newest';
elements.get('th').value = '56';
let roots = ['/music/A'];
let running = false;
let revision = 'old';
const requests = [];
const rows = {
  old: {id: 1, title: '旧目录歌曲', path: '/music/A/old.mp3', size: 123, duration: 12},
  new: {id: 2, title: '新目录歌曲', path: '/music/B/new.mp3', size: 456, duration: 12},
};
const context = vm.createContext({
  document: {
    querySelector: selector => elements.get(selector.slice(1)) || null,
    querySelectorAll: () => [], addEventListener() {},
  },
  location: {pathname: '/', search: '', hash: ''}, history: {},
  localStorage: {getItem() {return null;}, setItem() {}},
  URLSearchParams, console,
  setInterval() {return 1;}, clearInterval() {}, setTimeout, clearTimeout,
  fetch: async (path, options) => {
    const url = new URL(path, 'http://localhost');
    requests.push(url);
    let result;
    if (url.pathname === '/api/scan') {
      roots = JSON.parse(options.body).roots;
      running = true;
      result = {started: true};
    } else if (url.pathname === '/api/config') {
      result = {roots, folderPicker: 'local'};
    } else if (url.pathname === '/api/settings') {
      result = {schema: [], values: {threshold: 0.22}};
    } else if (url.pathname === '/api/folders') {
      result = {folders: [], selected: [], parent: '', path: ''};
    } else if (url.pathname === '/api/status') {
      result = {running, phase: running ? 'analyzing' : 'done', total: 1, done: 1, stats: {tracks: 1}};
    } else if (url.pathname === '/api/groups') {
      result = {groups: [], totalGroups: 0, totalDupes: 0, totalWasted: 0};
    } else if (url.pathname === '/api/delete/status') {
      result = {running: false};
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
  await vm.runInContext('poll()', context);
  await flush();
  assert.match(elements.get('tracks').innerHTML, /新目录歌曲/, '扫描结束必须刷新当前歌曲页');
  assert.equal(elements.get('tsum').textContent, '1 首');
  assert.equal(elements.get('pager').innerHTML, '');
})().catch(error => {console.error(error); process.exitCode = 1;});
