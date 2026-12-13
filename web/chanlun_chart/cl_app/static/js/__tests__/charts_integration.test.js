'use strict';
// charts.js 接线层集成测试：用 vm + 最小 window/document stub 把**真实 charts.js** 加载进
// Node，用 mock widget/datafeed 驱动真实的 _doReset / _getViewLatestSec，验证断网恢复治本
// 的副作用编排(防抖/退避/resetCache+resetData/前缀回退)。覆盖纯函数单测够不到的接线层
// (reviewer L-2 缺口)。不依赖 jsdom/浏览器；TradingView 像素渲染不在覆盖范围(那是 TV 职责)。
const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

// ── 把真实 charts.js 加载进 vm 沙箱，取出 ChartManager 类 ──────────────
function loadChartManager() {
  const sseGap = require('../sse_gap.js');
  let _nowMs = 1000 * 1000; // 可控时钟(秒*1000)

  const RealDate = Date;
  function MockDate(...a) { return a.length ? new RealDate(...a) : new RealDate(_nowMs); }
  MockDate.now = () => _nowMs;
  MockDate.UTC = RealDate.UTC.bind(RealDate);
  MockDate.prototype = RealDate.prototype;

  const sb = {
    console, Math, JSON, Intl, Array, Object, String, Number, Boolean, RegExp,
    parseInt, parseFloat, isFinite, isNaN, Set, Map, WeakMap, WeakSet, Symbol, Promise, Error,
    URL, URLSearchParams,
    Date: MockDate,
    setInterval: () => 0, clearInterval: () => {}, setTimeout: () => 0, clearTimeout: () => {},
    performance: { now: () => 0 },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    CustomEvent: function () {},
    EventSource: function (url) {
      this.url = url; this._listeners = {}; this.readyState = 1;
      this.addEventListener = (type, cb) => { this._listeners[type] = cb; };
      this.close = () => {};
      sb.__lastES = this; // 暴露最近创建的 ES 供测试驱动 'chanlun' 帧
    },
    Utils: { get_market: () => 'a', get_local_data: () => '5' },
    getTVRegistry: () => ({ chartManagers: new Map(), datafeeds: new Map(), widgets: new Map(), activeManagerId: null }),
    Datafeeds: { UDFCompatibleDatafeed: function () {} },
    TradingView: { widget: function () {} },
    requestAnimationFrame: () => 0, cancelAnimationFrame: () => {},
    navigator: { onLine: true },
    location: { search: '', reload: () => {} },
  };
  sb.window = sb; sb.self = sb; sb.globalThis = sb;
  sb.window.SseGap = sseGap;
  sb.document = {
    currentScript: {src: 'https://chart.test/app/static/js/charts.js?asset=test'},
    addEventListener() {}, removeEventListener() {},
    createElement: () => ({ style: {}, classList: { add() {}, remove() {} }, appendChild() {}, addEventListener() {} }),
    getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
    body: { appendChild() {} },
  };
  sb._setNowSec = (sec) => { _nowMs = sec * 1000; };

  vm.createContext(sb);
  let src = fs.readFileSync(path.join(__dirname, '..', 'charts.js'), 'utf8');
  src += '\n;var __CM_EXPORT = (typeof ChartManager !== "undefined") ? ChartManager : null;';
  src += '\n;var __CU_EXPORT = (typeof ChartUtils !== "undefined") ? ChartUtils : null;';
  src += '\n;var __CDF_EXPORT = (typeof CHART_DISABLED_FEATURES !== "undefined") ? CHART_DISABLED_FEATURES : null;';
  src += '\n;var __ICI_EXPORT = (typeof getInitialChartInterval !== "undefined") ? getInitialChartInterval : null;';
  src += '\n;var __SLLC_EXPORT = (typeof shouldLoadLastChart !== "undefined") ? shouldLoadLastChart : null;';
  src += '\n;var __RDS_EXPORT = (typeof requestedDefaultStudies !== "undefined") ? requestedDefaultStudies : null;';
  src += '\n;var __CWVO_EXPORT = (typeof chartWidgetViewportOptions !== "undefined") ? chartWidgetViewportOptions : null;';
  vm.runInContext(src, sb, { filename: 'charts.js' });
  return {
    ChartManager: sb.__CM_EXPORT,
    ChartUtils: sb.__CU_EXPORT,
    disabledFeatures: sb.__CDF_EXPORT,
    initialChartInterval: sb.__ICI_EXPORT,
    shouldLoadLastChart: sb.__SLLC_EXPORT,
    requestedDefaultStudies: sb.__RDS_EXPORT,
    chartWidgetViewportOptions: sb.__CWVO_EXPORT,
    sb,
  };
}

test('all chart markets display Beijing time independently of the browser timezone', () => {
  const {sb, disabledFeatures} = loadChartManager();
  sb.Intl = {DateTimeFormat: () => { throw Error('browser timezone must not select display time'); }};
  for (const market of ['a','hk','us','fx','futures','ny_futures','currency','currency_spot']) {
    assert.equal(sb.getMarketTimezone(market), 'Asia/Shanghai');
  }
  assert.ok(disabledFeatures.includes('timezone_menu'));
});

test('native and enveloped saved layouts use Beijing time without shifting bars or exchange sessions', () => {
  const {sb} = loadChartManager();
  const source = {type:'MainSeries', state:{symbol:'us:AAPL.US', interval:'5',
    symbolInfo:{timezone:'America/New_York',session:'0930-1600'},
    bars:[{time:1794427200,close:10}]}};
  const native = {charts:[{timezone:'America/New_York',
    chartProperties:{timezone:'Etc/UTC'},panes:[{sources:[source]}]}]};
  for (const wrapped of [false,true]) {
    const content = JSON.stringify(wrapped ? {content:JSON.stringify(native)} : native);
    let result = JSON.parse(sb.prepareSavedChartLayout(content).content);
    if (wrapped) result = JSON.parse(result.content);
    assert.equal(result.charts[0].timezone,'Asia/Shanghai');
    assert.equal(result.charts[0].chartProperties.timezone,'Asia/Shanghai');
    assert.deepEqual(result.charts[0].panes[0].sources[0],source);
  }
});

test('ready and restored chart timezone corrections do not create undo actions', () => {
  const {sb} = loadChartManager();
  let zone='America/New_York';const changes=[];
  const chart={getTimezoneApi:()=>({getTimezone:()=>({id:zone}),
    setTimezone:(value,options)=>{zone=value;changes.push({value,disableUndo:options.disableUndo});}})};
  sb.applyChartDisplayTimezone(chart);
  sb.applyChartDisplayTimezone(chart);
  assert.deepEqual(changes,[{value:'Asia/Shanghai',disableUndo:true}]);
  zone='Etc/UTC';sb.applyChartDisplayTimezone(chart);
  assert.equal(zone,'Asia/Shanghai');
  assert.equal(changes.length,2);
});

// 裸实例(绕过依赖重的构造函数/init)，手动注入治本相关字段。
test('base paths clip a crossing leg on trading-bar positions without changing its source', () => {
  const {ChartManager} = loadChartManager();
  const cm = Object.create(ChartManager.prototype);
  cm._baseStructureRenderList = rows => rows;
  cm.getUniqueRenderList = rows => rows;
  const bars = [100, 200, 10000, 10100].map(time => ({time: time * 1000}));
  const source = [{locked:true, state:'completed', points:[{time:100, price:10}, {time:10100, price:40}]}];
  const original = JSON.stringify(source);
  const [visible] = cm._baseStructurePathRenderList(source, '5', 10000, bars);
  assert.deepEqual(visible.points, [{time:10000, price:30}, {time:10100, price:40}]);
  assert.equal(JSON.stringify(source), original);
  assert.deepEqual(cm._baseStructurePathRenderList(source, '5', 100, bars)[0].points, source[0].points);
});

test('a clipped completed leg cannot hide its unfinished continuation', () => {
  const {ChartManager} = loadChartManager();
  const cm = Object.create(ChartManager.prototype);
  cm._baseStructureRenderList = rows => rows;
  cm.getUniqueRenderList = rows => rows;
  const bars = [100, 200, 10000, 10100].map(time => ({time: time * 1000}));
  const source = [
    {locked:true, state:'completed', points:[{time:100, price:10}, {time:10000, price:30}]},
    {locked:false, state:'forming', points:[{time:10000, price:30}, {time:10100, price:20}]},
  ];
  const paths = cm._baseStructurePathRenderList(source, '5', 10000, bars);
  assert.equal(paths.length, 1);
  assert.equal(paths[0].isUnfinished, true);
  assert.deepEqual(paths[0].points, source[1].points);
});

test('base clipping requires both original anchors in the candle time axis', () => {
  const {ChartManager} = loadChartManager();
  const cm = Object.create(ChartManager.prototype);
  cm._baseStructureRenderList = rows => rows;
  cm.getUniqueRenderList = rows => rows;
  const source = [{locked:true, state:'completed', points:[{time:100, price:10}, {time:10100, price:40}]}];
  const bars = [200, 10000, 10100].map(time => ({time: time * 1000}));
  const [path] = cm._baseStructurePathRenderList(source, '5', 10000, bars);
  assert.deepEqual(path.points, source[0].points);
});

function makeManager(ChartManager, mockWidget, barsResultMap) {
  const cm = Object.create(ChartManager.prototype);
  cm._resetState = {};
  cm._needResetOnNextData = false;
  cm._disconnectedSinceMs = null;
  cm.widget = mockWidget;
  cm.udf_datafeed = { _historyProvider: { bars_result: barsResultMap || new Map() } };
  return cm;
}

test('quick drawing tools fit one column and activate the selected tool and color', () => {
  const { ChartManager, sb } = loadChartManager();
  function element() {
    return {style:{},children:[],attributes:{},listeners:{},
      appendChild(child){this.children.push(child);},
      setAttribute(key,value){this.attributes[key]=value;},
      getAttribute(key){return this.attributes[key];},
      addEventListener(name,fn){this.listeners[name]=fn;},
      querySelectorAll(){return this.children.flatMap(c=>c.className==='cl-drawbtn'?[c]:c.querySelectorAll());}};
  }
  const group=element(), calls=[], cm=Object.create(ChartManager.prototype);
  cm.id=2;
  cm._levelBarItems=()=>({items:[{period:'5',label:'5m',color:'#2563eb'},{period:'30',label:'30m',color:'#dc2626'}]});
  cm.chart={resolution:()=> '5',applyOverrides:value=>calls.push(value)};
  cm.widget={selectLineTool:tool=>calls.push(tool)};
  sb.document.getElementById=id=>id==='cl_drawpal_2'?group:null;
  cm._buildDrawPaletteInto(group,{createElement:element},'5');
  const buttons=group.querySelectorAll();
  assert.deepEqual(buttons.map(b=>b.textContent),['画线','画框']);
  const selector=group.children.find(child=>child.className==='cl-draw-period');
  assert.equal(selector.getAttribute('aria-label'),'手绘周期');
  assert.deepEqual(selector.children.map(option=>option.textContent),['5m','30m']);
  assert.match(group.children[2].style.cssText,/flex-direction:column/);
  assert.ok(buttons.every(b=>b.style.cssText.includes('white-space:nowrap')));
  selector.value='30';
  selector.listeners.change({stopPropagation(){}});
  buttons[1].listeners.click({stopPropagation(){}});
  assert.equal(calls[2],'rectangle');
  assert.equal(calls[0]['linetoolrectangle.color'],'#dc2626');
  assert.equal(buttons[1].getAttribute('data-period'),'30');
  assert.equal(buttons[1].getAttribute('aria-pressed'),'true');
  assert.equal(buttons[0].getAttribute('aria-pressed'),'false');
  buttons[0].listeners.click({stopPropagation(){}});
  assert.equal(calls[4],'trend_line');
  assert.equal(buttons[1].getAttribute('aria-pressed'),'false');
  assert.equal(buttons[0].getAttribute('aria-pressed'),'true');
});

test('drawing toolbar lookup is confined to its own chart in a multichart layout', () => {
  const { ChartManager, sb } = loadChartManager();
  const cm=Object.create(ChartManager.prototype);cm.id=2;
  const ownFrame={contentDocument:{}}, otherFrame={contentDocument:{}};
  sb.document.querySelectorAll=()=>{throw new Error('must not inspect sibling charts');};
  sb.document.getElementById=id=>id==='tv_chart_container_2'?{querySelectorAll:()=>[ownFrame]}:
    id==='tv_chart_container_1'?{querySelectorAll:()=>[otherFrame]}:null;
  assert.deepEqual(cm._drawPaletteFrames(),[ownFrame]);
  cm.id=3;
  assert.equal(cm._drawPaletteFrames().length,0);
});

function makeDrawingPersistenceManager(ChartManager) {
  const cm = Object.create(ChartManager.prototype);
  cm._drawingSaveInFlight = false;
  cm._drawingSavePending = null;
  cm._persistedDrawingFingerprints = new Map();
  cm._drawingLoadsInFlight = new Map();
  return cm;
}

function spyWidget() {
  const calls = { resetCache: 0, resetData: 0 };
  const widget = {
    resetCache: () => { calls.resetCache++; },
    activeChart: () => ({ resetData: () => { calls.resetData++; } }),
  };
  return { widget, calls };
}

test('returning to an aborted symbol resets only its failed chart cache once, without forced recomputation', () => {
  const { ChartManager, sb } = loadChartManager();
  const calls = [], timers = [];
  sb.setTimeout = callback => { timers.push(callback); return timers.length; };
  const { widget } = spyWidget();
  widget.resetCache = () => calls.push('cache');
  const cm = makeManager(ChartManager, widget);
  cm.chart = {resetData: () => calls.push('data')};
  cm.getCurrentChartIdentity = () => ({symbol:'us:AAPL.US',interval:'1'});
  const failed = new Set(['us:AAPL.US|1']);
  const hp = cm.udf_datafeed._historyProvider;
  hp.hasInitialHistoryFailure = (symbol,res) => failed.has(`${symbol}|${res}`);
  hp.consumeInitialHistoryFailure = (symbol,res) => failed.delete(`${symbol}|${res}`);
  assert.equal(cm._retryFailedInitialHistory(), true);
  assert.deepEqual(calls, [], 'do not reset inside TradingView symbol-change delivery');
  timers.shift()();
  assert.deepEqual(calls, ['cache','data']);
  assert.equal(cm._retryFailedInitialHistory(), false);
  assert.equal(hp._forceRefreshOnce, undefined);
  assert.equal(hp._refreshIfStaleOnce, undefined);
});

test('switching away before a queued failed-history retry preserves its marker and leaves the new chart alone', () => {
  const { ChartManager, sb } = loadChartManager();
  const timers = [];
  sb.setTimeout = callback => { timers.push(callback); return timers.length; };
  const {widget, calls} = spyWidget();
  const cm = makeManager(ChartManager, widget);
  let symbol='us:AAPL.US', consumed=0;
  cm.getCurrentChartIdentity = () => ({symbol,interval:'1'});
  cm.chart = widget.activeChart();
  cm.udf_datafeed._historyProvider.hasInitialHistoryFailure = () => true;
  cm.udf_datafeed._historyProvider.consumeInitialHistoryFailure = () => { consumed++; return true; };
  cm._retryFailedInitialHistory();
  symbol='us:TSLA.US';
  cm._resetDataReadyContext();
  timers[0]();
  assert.equal(consumed,0);
  assert.deepEqual(calls,{resetCache:0,resetData:0});
});

test('widget startup uses only schema-valid theme and time-scale options', () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'charts.js'), 'utf8');
  assert.match(source, /theme:\s*normalizeChartTheme\(Utils\.get_local_data\("theme"\)\)/);
  assert.match(source, /time_scale:\s*\{\s*min_bar_spacing:/);
  assert.doesNotMatch(source, /max_bar_spacing/);
});

test('standalone cross-market symbol changes retain the full-page navigation fallback', () => {
  const { ChartManager, sb } = loadChartManager();
  const writes = [];
  const targets = [];
  sb.Utils.get_market = () => 'a';
  sb.Utils.set_local_data = (key, value) => writes.push([key, value]);
  sb.location.assign = (target) => targets.push(target);


  const manager = Object.create(ChartManager.prototype);
  manager.handleSymbolChange({ ticker: 'US:MSFT.US' });

  assert.deepEqual(writes, [['market', 'us'], ['us_code', 'MSFT.US']]);
  assert.deepEqual(targets, ['/?market=us&code=MSFT.US']);
});

test('cross-market navigation retains the selected code when account preferences defer navigation', () => {
  const { ChartManager, sb } = loadChartManager();
  const stored = { market: 'a', currency_spot_code: 'ETH/USDT' }, targets = [];
  sb.Utils.get_market = () => stored.market;
  sb.Utils.set_local_data = (key, value) => { stored[key] = value; };
  sb.window.AccountPreferences = {navigateAfterSave: (target, replace) => targets.push({target, replace})};
  const manager = Object.create(ChartManager.prototype);
  manager.handleSymbolChange({ticker: 'CURRENCY_SPOT:BTC/USDT'});
  assert.equal(stored.currency_spot_code, 'BTC/USDT');
  assert.equal(stored.market, 'currency_spot');
  assert.deepEqual(targets, [{target:'/?market=currency_spot&code=BTC%2FUSDT', replace:false}]);
});

test('initializing a later chart keeps an already selected live manager active',()=>{
  const {ChartManager,sb}=loadChartManager();
  const first={instanceId:'chosen-first'};
  const registry={chartManagers:new Map([['chosen-first',first]]),datafeeds:new Map(),widgets:new Map(),activeManagerId:'chosen-first'};
  sb.getTVRegistry=()=>registry;
  sb.Utils.get_code=()=> 'SH.600000';sb.addEventListener=()=>{};
  sb.TradingView.widget=function(){return {};};
  sb.fetch=async()=>({ok:true,json:async()=>({status:'ok',data:{entries:[],complete:true}})});
  const second=makeDrawingPersistenceManager(ChartManager);
  second.id='2';second.instanceId='later-second';second.setupEventListeners=()=>{};
  second.init();
  assert.equal(registry.chartManagers.get('later-second'),second);
  assert.equal(registry.activeManagerId,'chosen-first');
});

function makeReconcileManager(ChartManager) {
  const cm = Object.create(ChartManager.prototype);
  const calls = { create: 0, remove: 0, setProperties: [] };
  let nextId = 1;
  cm.obj_charts = { S: { test_shapes: [] } };
  cm._reconcileGuard = {};
  cm._reconcileOwnedIds = new Set();
  cm._reconcileRetry = { count: 0, timer: null };
  cm.chart = {
    removeEntity() { calls.remove++; },
    getShapeById() {
      return { setProperties(props) { calls.setProperties.push(props); } };
    },
  };
  const create = () => {
    calls.create++;
    return nextId++;
  };
  return { cm, calls, create };
}

function zone(index, delta = 0, linestyle = '0') {
  const time = 1700000000 + index * 1000;
  return {
    linestyle,
    points: [
      { time, price: 10 + index },
      { time: time + 900, price: 11 + index + delta },
      { time: time + 1800, price: 9 + index },
      { time: time + 2700, price: 10 + index },
    ],
  };
}

function makeDataReadyManager(ChartManager) {
  const cm = Object.create(ChartManager.prototype);
  let ready = false;
  let readyCallback = null;
  let symbol = 'A:SH.600000';
  let resolution = '5';
  const calls = { draw: 0, debounced: 0, widen: 0 };
  cm.instanceId = 'chart-manager-1';
  cm._dataContextGeneration = 0;
  cm._tvDataReadyGeneration = -1;
  cm._tvDataReadyIdentity = null;
  cm._pendingChanlunDrawGeneration = null;
  cm._pendingChanlunDrawIdentity = null;
  cm._dataReadyProbeGeneration = null;
  cm._dataReadyProbeIdentity = null;
  cm._initialLoadDone = false;
  cm._strictStructureStatus = { state: 'ready', code: null };
  cm._strictStructureSnapshot = { render_revision: 'fixture' };
  cm._strictStructureContextToken = 'a:sh.600000|5|fixture';
  cm._strictReconcileComplete = () => true;
  cm.chart = {
    symbol: () => symbol,
    resolution: () => resolution,
    dataReady(callback) {
      if (callback) readyCallback = callback;
      return ready;
    },
  };
  cm.getCurrentChartIdentity = () => ({ symbol, interval: resolution });
  cm.draw_chanlun = () => { calls.draw++; };
  cm.debouncedDrawChanlun = () => { calls.debounced++; };
  cm._maybeWidenDefaultView = () => { calls.widen++; };
  return {
    cm,
    calls,
    setReady(value) { ready = value; },
    setIdentity(nextSymbol, nextResolution) {
      symbol = nextSymbol;
      resolution = nextResolution;
    },
    fireReady() { if (readyCallback) readyCallback(); },
  };
}

function barsReadyEvent() {
  return {
    detail: {
      managerId: 'chart-manager-1',
      symbol: 'a:sh.600000',
      resolution: '5',
    },
  };
}

test('分型只使用已加载真实K线坐标，日线收盘时刻会规整到对应日K', () => {
  const { ChartManager } = loadChartManager();
  const cm = Object.create(ChartManager.prototype);
  const rawClose = Date.UTC(2026, 6, 22, 7) / 1000;
  const chartTime = Date.UTC(2026, 6, 22) / 1000;
  const missingRawClose = Date.UTC(2026, 6, 23, 7) / 1000;
  const source = [
    {
      text: 'ding',
      points: [
        { time: rawClose, price: 12 },
        { time: rawClose, price: 12 },
      ],
    },
    {
      text: 'di',
      points: [
        { time: missingRawClose, price: 9 },
        { time: missingRawClose, price: 9 },
      ],
    },
  ];

  const rendered = cm._fractalRenderList(
    source,
    [{ time: chartTime * 1000 }],
    { from: chartTime - 1, to: chartTime + 1 },
    '1D',
  );

  assert.equal(rendered.length, 1, '对应K线尚未加载的分型不得交给TV吸附');
  assert.deepEqual(rendered[0].points.map((point) => point.time), [chartTime, chartTime]);
  assert.deepEqual(source[0].points.map((point) => point.time), [rawClose, rawClose], '不得修改后端原始证据');
});

test('A股日内结构统一从收盘身份映射到开盘坐标且不修改原证据', () => {
  const { ChartManager } = loadChartManager();
  const cm = Object.create(ChartManager.prototype);
  cm.widget = {
    symbolInterval: () => ({ symbol: 'a:SZ.001270', interval: '5' }),
  };
  const closeTime = Date.UTC(2026, 6, 30, 3, 30) / 1000;
  const source = [{
    points: [
      { time: closeTime - 300, price: 11 },
      { time: closeTime, price: 10 },
    ],
  }];

  assert.equal(cm._centerChartTimeCoordinate(closeTime, '5'), closeTime - 300);
  const rendered = cm._baseStructureRenderList(source, '5');
  assert.deepEqual(
    rendered[0].points.map((point) => point.time),
    [closeTime - 600, closeTime - 300],
  );
  assert.deepEqual(
    source[0].points.map((point) => point.time),
    [closeTime - 300, closeTime],
  );

  cm.widget = {
    symbolInterval: () => ({ symbol: 'currency_spot:BTC/USDT', interval: '5' }),
  };
  assert.equal(cm._centerChartTimeCoordinate(closeTime, '5'), closeTime);
});

test('explicit US bar labels align base paths, fractals and SSE replay without changing source anchors', () => {
  const { ChartManager } = loadChartManager();
  const close = Date.UTC(2026, 6, 30, 20) / 1000;
  const cm = Object.create(ChartManager.prototype);
  cm.widget = { symbolInterval: () => ({ symbol: 'us:AAPL.US', interval: '30' }) };
  const stored = { bar_time_label: 'end' };
  cm.udf_datafeed = { _historyProvider: { bars_result: new Map([['us:aapl.us30', stored]]) } };
  const source = [{ points: [{ time: close - 1800, price: 332.86 }, { time: close, price: 334.449 }] }];
  const rendered = cm._baseStructureRenderList(source, '30');
  assert.equal(rendered[0].points[1].time, close - 1800);
  assert.equal(rendered[0].points[1].source_time, close);
  assert.equal(source[0].points[1].time, close);
  const fractals = cm._fractalRenderList([{ text: 'ding', points: [{ time: close, price: 334.449 }] }],
    [{ time: (close - 1800) * 1000 }], { from: close - 3600, to: close }, '30');
  assert.equal(fractals[0].points[0].time, close - 1800);
  assert.equal(cm._authoritativeSseReplayStart({ full_snapshot: true, t: [close - 1800, close],
    bar_time_label: 'end' }, close - 1800, '30'), null,
  'one matching bar is not a two-bar replay after chart-coordinate conversion');
  stored.bar_time_label = 'start';
  assert.equal(cm._centerChartTimeCoordinate(close - 1800, '30'), close - 1800);
  delete stored.bar_time_label;
  assert.throws(() => cm._centerChartTimeCoordinate(close, '30'), /history_bar_time_label_missing/);
  cm.widget = { symbolInterval: () => ({ symbol: 'currency_spot:BTC/USDT', interval: '30' }) };
  assert.equal(cm._centerChartTimeCoordinate(close, '30'), close,
    'old symbol metadata cannot leak into the next symbol');
});

test('unresolved segment interval is a labelled range on the segment layer, not another XD', async () => {
  const { ChartManager } = loadChartManager();
  const api = require('../chart_structure_reconcile.js');
  const cm = Object.create(ChartManager.prototype);
  cm._strictApi = () => api;
  cm.cl_show_config = {xd:true,center_all:false};
  const item = {render_kind:'segment_unresolved_range',region_id:'tail-1',render_id:'tail-1@283',
    structural_level:0,price_basis_revision:'raw-test',available_at:500,state:'unresolved',tradable:false,
    pen_count:283,confirmed_pen_count:281,reason:'initial-extreme-too-short',
    points:[{time:100,price:160},{time:500,price:80.61}]};
  const snapshot={price_basis_revision:'raw-test',source_closed_at:500,
    levels:[{structural_level:0,origin:'native_segments',centers:[]}],unresolved_segment_ranges:[item]};
  const context={chartInstanceId:'one',symbol:'SH.600183',interval:'5m',price_basis_revision:'raw-test',sourceTimeIsClose:false};
  const groups=cm._strictRenderGroups(snapshot,context);
  assert.equal(groups.size,1);
  let drawn;
  cm.chart={createMultipointShape(points,options){drawn={points,options};return 'interval-1';}};
  await cm._createStrictShape([...groups.values()][0][0],'5',[]);
  assert.equal(drawn.options.shape,'rectangle');
  assert.match(drawn.options.text,/线段待判定/);
  assert.equal(drawn.options.overrides.transparency,96);
  cm.cl_show_config.xd=false;
  assert.equal(cm._strictRenderGroups(snapshot,context).size,0);
  cm.cl_show_config.xd=true;
  assert.equal(cm._strictRenderGroups({...snapshot,unresolved_segment_ranges:[]},context).size,0);
});

test('dense base structures are rendered as bounded open paths instead of one line-tool per segment', () => {
  const { ChartManager, ChartUtils } = loadChartManager();
  const cm = Object.create(ChartManager.prototype);
  cm.widget = {
    symbolInterval: () => ({ symbol: 'currency_spot:BTC/USDT', interval: '5' }),
  };
  const source = [];
  for (let index = 0; index < 130; index += 1) {
    source.push({
      state: 'completed',
      locked: true,
      linestyle: 0,
      points: [
        { time: 1_700_000_000 + index * 300, price: 10 + (index % 2) },
        { time: 1_700_000_000 + (index + 1) * 300, price: 10 + ((index + 1) % 2) },
      ],
    });
  }
  source.push({
    state: 'forming',
    locked: false,
    linestyle: 1,
    points: [
      { time: 1_700_000_000 + 130 * 300, price: 10 },
      { time: 1_700_000_000 + 131 * 300, price: 11 },
    ],
  });

  const batches = cm._baseStructurePathRenderList(source, '5', 0);
  assert.deepEqual(batches.map((item) => item.segmentCount), [64, 64, 2, 1]);
  assert.deepEqual(batches.map((item) => item.points.length), [65, 65, 3, 2]);
  assert.equal(batches.at(-1).linestyle, 2, 'forming tail remains visually dashed');

  let created = null;
  ChartUtils.createPathShape({
    createMultipointShape(points, options) {
      created = { points, options };
      return 'path-1';
    },
  }, batches[0], { color: '#123456', linewidth: 2 });
  assert.equal(created.options.shape, 'path');
  assert.equal(created.options.overrides['linetoolpath.lineColor'], '#123456');
  assert.equal(created.options.overrides['linetoolpath.lineWidth'], 2);
  assert.equal(created.options.overrides['linetoolpath.leftEnd'], 0);
  assert.equal(created.options.overrides['linetoolpath.rightEnd'], 0);
  assert.equal('filled' in created.options.overrides, false, '开放路径不得携带多边形闭合状态');
});

test('稳定重绘已覆盖几何校验时取消旧验证定时器但保留新创建验证', () => {
  const { ChartManager } = loadChartManager();
  const cm = Object.create(ChartManager.prototype);
  cm._verifyRebuildTimer = 99;
  cm._verifyRebuildVersion = 4;
  cm._verifyRebuildScheduledAt = -300;
  cm._strictPendingCreates = new Map();
  cm._strictReconcileComplete = () => true;
  cm._defaultViewFallbackTimer = null;
  cm._defaultViewAttemptTimer = null;
  cm._defaultViewRetryTimer = null;
  cm._defaultViewApplySettleTimer = null;
  cm._defaultViewApplyPending = false;

  assert.equal(cm._cancelCoveredVerifyRebuild(4, -300), true);
  assert.equal(cm._verifyRebuildTimer, null);

  cm._verifyRebuildTimer = 100;
  cm._verifyRebuildVersion = 5;
  cm._verifyRebuildScheduledAt = -300;
  assert.equal(
    cm._cancelCoveredVerifyRebuild(4, -300),
    false,
    'redraw-created strict geometry increments the version and still needs deferred verification',
  );
  assert.equal(cm._verifyRebuildTimer, 100);
});

test('drawChartElements 为分型接入真实K线规整与创建后锚点校验', () => {
  const { ChartManager } = loadChartManager();
  const cm = Object.create(ChartManager.prototype);
  const rawClose = Date.UTC(2026, 6, 22, 7) / 1000;
  const chartTime = Date.UTC(2026, 6, 22) / 1000;
  const calls = [];
  cm.obj_charts = {};
  cm.chart = {};
  cm.cl_show_config = { fx: true };
  cm.reconcile = (...args) => calls.push(args);
  cm._drawStrictStructure = () => {};
  cm.updateDrawPalette = () => {};
  cm._sweepOrphanTimer = null;
  cm._disposed = false;

  cm.drawChartElements({
    symbolKey: 'a:SH.600000_1D',
    from: chartTime - 1,
    visibleRange: { from: chartTime - 1, to: chartTime + 1 },
    barsResult: {
      bars: [{ time: chartTime * 1000 }],
      fxs: [{
        text: 'ding',
        points: [
          { time: rawClose, price: 12 },
          { time: rawClose, price: 12 },
        ],
      }],
      bis: [], xds: [],
    },
  }, '1D');

  const fractalCall = calls.find((args) => args[0] === 'fxs');
  assert.ok(fractalCall, '必须进入分型 reconcile');
  assert.deepEqual(fractalCall[1][0].points.map((point) => point.time), [chartTime, chartTime]);
  assert.equal(typeof fractalCall[7], 'function', '必须校验TV创建后的实际锚点');
});

test('reconcile: 列表尾部边界变化且数量/from 不变时仍替换 shape', () => {
  const { ChartManager } = loadChartManager();
  const { cm, calls, create } = makeReconcileManager(ChartManager);
  const initial = Array.from({ length: 8 }, (_, index) => zone(index));
  cm.reconcile('test_shapes', initial, 1600000000, 'S', create, false, true);
  assert.equal(calls.create, 8);

  const corrected = Array.from(
    { length: 8 },
    (_, index) => zone(index, index === 7 ? 0.5 : 0),
  );
  cm.reconcile('test_shapes', corrected, 1600000000, 'S', create, false, true);

  assert.equal(calls.remove, 1, '旧的最后一个中枢必须删除');
  assert.equal(calls.create, 9, '修正后的最后一个中枢必须重建');
});

test('reconcile: 完全相同的图形状态重复进入时保持零操作', () => {
  const { ChartManager } = loadChartManager();
  const { cm, calls, create } = makeReconcileManager(ChartManager);
  const zones = Array.from({ length: 8 }, (_, index) => zone(index));
  cm.reconcile('test_shapes', zones, 1600000000, 'S', create, false, true);
  const before = { ...calls };
  cm.reconcile('test_shapes', zones, 1600000000, 'S', create, false, true);
  assert.equal(calls.create, before.create);
  assert.equal(calls.remove, before.remove);
});

test('reconcile: 旧异步创建晚到时不得把旧范围重新写回当前容器', async () => {
  const { ChartManager } = loadChartManager();
  const { cm, calls } = makeReconcileManager(ChartManager);
  let resolveOld;
  const oldPromise = new Promise((resolve) => { resolveOld = resolve; });
  const oldZone = zone(0);
  const currentZone = zone(1);

  cm.reconcile('test_shapes', [oldZone], 1_600_000_000, 'S', () => oldPromise, false, true);
  cm.reconcile('test_shapes', [currentZone], 1_600_000_000, 'S', () => 200, false, true);
  resolveOld(100);
  await Promise.resolve();
  await Promise.resolve();

  assert.deepEqual(cm.obj_charts.S.test_shapes.map((entry) => entry.id), [200]);
  assert.equal(calls.remove, 1, '晚到的旧实体应立即删除');
});

test('reconcile: TradingView 后续把分型吸附到错误K线时自动删除并重建', () => {
  const { ChartManager } = loadChartManager();
  const cm = Object.create(ChartManager.prototype);
  const calls = { create: [], remove: [] };
  const created = new Map();
  let nextId = 1;
  let driftFirst = false;
  cm.obj_charts = { S: { fxs: [] } };
  cm._reconcileGuard = {};
  cm._reconcileEpochs = new Map();
  cm._reconcileOwnedIds = new Set();
  cm._pendingRemovalIds = new Set();
  cm._reconcileRetry = { count: 0, timer: null };
  cm._disposed = false;
  cm._verifyingUntil = null;
  let stableRechecks = 0;
  cm._scheduleVerifyRebuild = () => { stableRechecks++; };
  cm.chart = {
    removeEntity(id) { calls.remove.push(id); created.delete(id); },
    getShapeById(id) {
      const item = created.get(id);
      if (!item) return null;
      return {
        getPoints() {
          const points = item.points.map((point) => ({ ...point }));
          if (id === 1 && driftFirst) points[0].time += 300;
          return points;
        },
      };
    },
  };
  const fractal = {
    text: 'ding',
    points: [
      { time: 1_700_000_000, price: 12 },
      { time: 1_700_000_000, price: 12 },
    ],
  };
  const create = (item) => {
    const id = nextId++;
    created.set(id, item);
    calls.create.push(id);
    return id;
  };
  const verify = (item, id) => cm._fractalCreatedAnchorMatches(item, id);

  cm.reconcile('fxs', [fractal], 1_600_000_000, 'S', create, false, false, verify);
  driftFirst = true;
  cm.reconcile('fxs', [fractal], 1_600_000_000, 'S', create, false, false, verify);

  assert.deepEqual(calls.create, [1, 2]);
  assert.deepEqual(calls.remove, [1]);
  assert.deepEqual(cm.obj_charts.S.fxs.map((entry) => entry.id), [2]);
  assert.equal(stableRechecks, 2, '每次接受分型后都要在稳定画布上再复核一次');
});

test('reconcile: 截断范围后的未完成状态变化必须刷新样式', () => {
  const { ChartManager } = loadChartManager();
  const { cm, calls, create } = makeReconcileManager(ChartManager);
  const pending = Array.from({ length: 8 }, (_, index) => zone(index, 0, '1'));
  cm.reconcile('test_shapes', pending, 1600000000, 'S', create, false, true);
  const corrected = Array.from(
    { length: 8 },
    (_, index) => zone(index, 0, index === 7 ? '0' : '1'),
  );
  cm.reconcile('test_shapes', corrected, 1600000000, 'S', create, false, true);
  assert.equal(calls.setProperties.at(-1)?.linestyle, 0);
});

test('首次 bars-ready 早于 TradingView dataReady 时不得创建缠论 shape', () => {
  const { ChartManager } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  fx.cm.handleBarsReadyEvent(barsReadyEvent());
  assert.equal(fx.calls.draw, 0);
  assert.equal(fx.calls.debounced, 0);
  assert.equal(fx.cm._initialLoadDone, false);
});

test('draw_chanlun 旁路调用在 dataReady 前只登记待绘制，不读取图表数据', async () => {
  const { ChartManager, sb } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  sb.setTimeout = (callback) => { callback(); return 0; };
  fx.cm._intervalGeneration = 0;
  fx.cm._intervalSwitchSeq = 0;
  fx.cm.getChartData = () => {
    throw new Error('未就绪时不应读取图表数据');
  };
  fx.cm.draw_chanlun = ChartManager.prototype.draw_chanlun.bind(fx.cm);

  await fx.cm.draw_chanlun();

  assert.equal(fx.cm._pendingChanlunDrawGeneration, 0);
  assert.equal(fx.cm._initialLoadDone, false);
});

test('当前代际 dataReady 后只消费一次首次待绘制请求', () => {
  const { ChartManager } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  fx.cm.handleBarsReadyEvent(barsReadyEvent());
  fx.setReady(true);
  fx.fireReady();
  fx.fireReady();
  assert.equal(fx.calls.draw, 1);
  assert.equal(fx.calls.debounced, 0);
  assert.equal(fx.cm._initialLoadDone, true);
});

test('chart data-ready waits until automatic drawings are stably complete', () => {
  const { ChartManager, sb } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  let now = 0;
  let nextTimerId = 1;
  const timers = new Map();
  const notifications = [];
  sb.performance.now = () => now;
  sb.setTimeout = (callback, delay = 0) => {
    const id = nextTimerId++;
    timers.set(id, { callback, due: now + Number(delay || 0) });
    return id;
  };
  sb.clearTimeout = (id) => timers.delete(id);

  sb.ChartTransition = {
    markReady(identity) { notifications.push(identity); },
  };
  fx.cm._activeDrawingMutations = new Set();
  fx.cm._automaticShapeCreateCount = 1;
  fx.cm._strictPendingCreates = new Map();
  fx.cm._reconcileRetry = { count: 0, timer: null };
  fx.cm._verifyRebuildTimer = null;
  fx.cm._sweepOrphanTimer = null;
  fx.setReady(true);

  fx.cm.handleDataReady(0, 'a:sh.600000|5');
  assert.equal(notifications.length, 0);

  function runUntil(target) {
    while (true) {
      const next = [...timers.entries()]
        .sort((left, right) => left[1].due - right[1].due)[0];
      if (!next || next[1].due > target) break;
      timers.delete(next[0]);
      now = next[1].due;
      next[1].callback();
    }
    now = target;
  }

  runUntil(700);
  assert.equal(notifications.length, 0, 'pending shapes must keep the chart loading state');
  fx.cm._automaticShapeCreateCount = 0;
  runUntil(950);
  assert.equal(notifications.length, 1);
  assert.deepEqual(notifications[0], { symbol: 'A:SH.600000', interval: '5', managerId: fx.cm.instanceId });
});

test('chart stable-ready has no fixed latency once every tracked phase is idle', () => {
  const { ChartManager, sb } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  let now = 0;
  let nextTimerId = 1;
  const timers = new Map();
  const notifications = [];
  sb.performance.now = () => now;
  sb.setTimeout = (callback, delay = 0) => {
    const id = nextTimerId++;
    timers.set(id, { callback, due: now + Number(delay || 0) });
    return id;
  };
  sb.clearTimeout = (id) => timers.delete(id);

  sb.ChartTransition = {
    markReady(identity) { notifications.push(identity); },
  };
  fx.cm._activeDrawingMutations = new Set();
  fx.cm._strictPendingCreates = new Map();
  fx.cm._reconcileRetry = { count: 0, timer: null };
  fx.setReady(true);

  fx.cm.handleDataReady(0, 'a:sh.600000|5');
  while (timers.size > 0 && now < 200) {
    const next = [...timers.entries()].sort((left, right) => left[1].due - right[1].due)[0];
    timers.delete(next[0]);
    now = next[1].due;
    next[1].callback();
  }

  assert.equal(now, 100);
  assert.equal(notifications.length, 1, 'idle chart should report after only the quiet window');
});

test('standalone stable-ready keeps the transition veil until strict drawing work is idle', () => {
  const { ChartManager, sb } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  let now = 0;
  let nextTimerId = 1;
  const timers = new Map();
  const notifications = [];
  sb.performance.now = () => now;
  sb.setTimeout = (callback, delay = 0) => {
    const id = nextTimerId++;
    timers.set(id, { callback, due: now + Number(delay || 0) });
    return id;
  };
  sb.clearTimeout = (id) => timers.delete(id);

  sb.ChartTransition = {
    markReady(identity) { notifications.push(identity); },
  };
  fx.cm._activeDrawingMutations = new Set();
  fx.cm._strictPendingCreates = new Map();
  fx.cm._reconcileRetry = { count: 0, timer: null };
  fx.setReady(true);
  fx.cm.handleDataReady(0, 'a:sh.600000|5');

  while (timers.size > 0 && now < 200) {
    const next = [...timers.entries()].sort((left, right) => left[1].due - right[1].due)[0];
    timers.delete(next[0]);
    now = next[1].due;
    next[1].callback();
  }

  assert.equal(notifications.length, 1);
  assert.deepEqual(notifications[0], {
    symbol: 'A:SH.600000',
    interval: '5',
    managerId: 'chart-manager-1',
  });
});

for (const state of ['loading', 'error']) {
  test(`standalone candles are visible when structure is ${state}`, () => {
    const { ChartManager, sb } = loadChartManager();
    const fx = makeDataReadyManager(ChartManager);
    let now = 0;
    let nextTimerId = 1;
    const timers = new Map();
    const notifications = [];
    sb.performance.now = () => now;
    sb.setTimeout = (callback, delay = 0) => {
      const id = nextTimerId++;
      timers.set(id, { callback, due: now + Number(delay || 0) });
      return id;
    };
    sb.clearTimeout = (id) => timers.delete(id);

    sb.ChartTransition = { markReady(identity) { notifications.push(identity); } };
    fx.cm._activeDrawingMutations = new Set();
    fx.cm._strictPendingCreates = new Map();
    fx.cm._reconcileRetry = { count: 0, timer: null };
    fx.cm._strictStructureStatus = { state, code: 'strict_structure_pending' };
    fx.cm._strictStructureSnapshot = null;
    fx.cm._strictStructureContextToken = null;
    fx.setReady(true);
    fx.cm.handleDataReady(0, 'a:sh.600000|5');
    while (timers.size > 0 && now < 200) {
      const next = [...timers.entries()].sort((a, b) => a[1].due - b[1].due)[0];
      timers.delete(next[0]);
      now = next[1].due;
      next[1].callback();
    }
    assert.equal(notifications.length, 1);
    assert.equal(fx.cm._strictStructureSnapshot, null, 'visibility must not fabricate structure');
  });
}

test('standalone ready candles are visible while background history can continue', () => {
  const { ChartManager, sb } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  let now = 0, nextId = 1;
  const timers = new Map(), notifications = [];
  sb.performance.now = () => now;
  sb.setTimeout = (callback, delay = 0) => {
    const id = nextId++; timers.set(id, {callback, due: now + delay}); return id;
  };
  sb.clearTimeout = id => timers.delete(id);

  sb.ChartTransition = {markReady: identity => notifications.push(identity)};
  fx.cm.udf_datafeed = {_historyProvider: {
    hasPendingHistoryWork: () => true,
  }};
  fx.cm._activeDrawingMutations = new Set();
  fx.cm._strictPendingCreates = new Map();
  fx.cm._reconcileRetry = {count: 0, timer: null};
  fx.setReady(true);
  fx.cm.handleDataReady(0, 'a:sh.600000|5');
  const runUntil = target => {
    while (timers.size) {
      const next = [...timers].sort((a,b)=>a[1].due-b[1].due)[0];
      if (next[1].due > target) break;
      timers.delete(next[0]); now=next[1].due; next[1].callback();
    }
    now=target;
  };
  runUntil(200);
  assert.equal(notifications.length, 1);
  assert.equal(fx.cm._drawingWorkPending(), true, 'the diagnostic check can still include background history');
});

test('chart stable-ready never reveals bars before strict structure is ready', () => {
  const { ChartManager, sb } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  let now = 0;
  let nextTimerId = 1;
  const timers = new Map();
  const notifications = [];
  sb.performance.now = () => now;
  sb.setTimeout = (callback, delay = 0) => {
    const id = nextTimerId++;
    timers.set(id, { callback, due: now + Number(delay || 0) });
    return id;
  };
  sb.clearTimeout = (id) => timers.delete(id);

  sb.ChartTransition = {
    markReady(identity) { notifications.push(identity); },
  };
  fx.cm._activeDrawingMutations = new Set();
  fx.cm._strictPendingCreates = new Map();
  fx.cm._reconcileRetry = { count: 0, timer: null };
  fx.cm._strictStructureStatus = { state: 'waiting', code: null };
  fx.cm._strictStructureSnapshot = null;
  fx.cm._strictStructureContextToken = null;
  fx.setReady(true);
  fx.cm.handleDataReady(0, 'a:sh.600000|5');

  const runUntil = (target) => {
    while (true) {
      const next = [...timers.entries()].sort((left, right) => left[1].due - right[1].due)[0];
      if (!next || next[1].due > target) break;
      timers.delete(next[0]);
      now = next[1].due;
      next[1].callback();
    }
    now = target;
  };
  runUntil(500);
  assert.equal(notifications.length, 0, 'K-lines alone must not remove the chart veil');

  fx.cm._strictStructureStatus = { state: 'ready', code: null };
  fx.cm._strictStructureSnapshot = { render_revision: 'strict-ready' };
  fx.cm._strictStructureContextToken = 'a:sh.600000|5|strict-ready';
  runUntil(700);
  assert.equal(notifications.length, 1);
});

test('chart stable-ready includes drawing restore viewport and debounced redraw work', () => {
  const { ChartManager, sb } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  let now = 0;
  let nextTimerId = 1;
  let debouncePending = true;
  const timers = new Map();
  const notifications = [];
  sb.performance.now = () => now;
  sb.setTimeout = (callback, delay = 0) => {
    const id = nextTimerId++;
    timers.set(id, { callback, due: now + Number(delay || 0) });
    return id;
  };
  sb.clearTimeout = (id) => timers.delete(id);

  sb.ChartTransition = {
    markReady(identity) { notifications.push(identity); },
  };
  fx.cm._activeDrawingMutations = new Set();
  fx.cm._strictPendingCreates = new Map();
  fx.cm._reconcileRetry = { count: 0, timer: null };
  fx.cm._is_switching_interval = true;
  fx.cm._defaultViewApplyPending = true;
  fx.cm.debouncedDrawChanlun.pending = () => debouncePending;
  fx.setReady(true);
  fx.cm.handleDataReady(0, 'a:sh.600000|5');

  const runUntil = (target) => {
    while (true) {
      const next = [...timers.entries()].sort((left, right) => left[1].due - right[1].due)[0];
      if (!next || next[1].due > target) break;
      timers.delete(next[0]);
      now = next[1].due;
      next[1].callback();
    }
    now = target;
  };
  runUntil(400);
  assert.equal(notifications.length, 0);

  fx.cm._is_switching_interval = false;
  fx.cm._defaultViewApplyPending = false;
  debouncePending = false;
  runUntil(600);
  assert.equal(notifications.length, 1);
});

test('initial Chanlun draw waits for the final viewport and then runs exactly once', () => {
  const { ChartManager } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  fx.setReady(true);
  fx.cm._defaultViewAttemptTimer = 71;

  fx.cm.handleBarsReadyEvent(barsReadyEvent());

  assert.equal(fx.calls.draw, 0, 'the old viewport must never receive an initial full draw');
  assert.equal(fx.cm._pendingChanlunDrawGeneration, 0);
  assert.equal(fx.cm._initialLoadDone, false);

  fx.cm._defaultViewAttemptTimer = null;
  assert.equal(fx.cm._resumePendingInitialDraw(), true);
  assert.equal(fx.calls.draw, 1);
  assert.equal(fx.calls.debounced, 0);
  assert.equal(fx.cm._pendingChanlunDrawGeneration, null);
});

test('context reset cancels an old chart stable-ready report', () => {
  const { ChartManager, sb } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  const queued = new Map();
  let timerId = 0;
  let notified = 0;

  sb.ChartTransition = { markReady() { notified += 1; } };
  sb.setTimeout = (callback) => {
    timerId += 1;
    queued.set(timerId, callback);
    return timerId;
  };
  sb.clearTimeout = (id) => queued.delete(id);
  fx.cm._activeDrawingMutations = new Set();
  fx.cm._strictPendingCreates = new Map();
  fx.setReady(true);

  fx.cm.handleDataReady(0, 'a:sh.600000|5');
  fx.cm._resetDataReadyContext();
  for (const callback of queued.values()) callback();

  assert.equal(notified, 0);
});

test('周期切换后旧 dataReady 回调不得绘制到新代际', () => {
  const { ChartManager } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  fx.cm.handleBarsReadyEvent(barsReadyEvent());
  const oldGeneration = fx.cm._dataContextGeneration;
  fx.cm._resetDataReadyContext();
  fx.setReady(true);
  fx.cm.handleDataReady(oldGeneration);
  assert.equal(fx.calls.draw, 0);
  assert.equal(fx.calls.debounced, 0);
});

test('同代际旧标的 dataReady 回调不得通过身份校验', () => {
  const { ChartManager } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  fx.cm.handleBarsReadyEvent(barsReadyEvent());
  const generation = fx.cm._dataContextGeneration;
  fx.setIdentity('A:SH.600001', '5');
  fx.setReady(true);
  fx.cm.handleDataReady(generation, 'a:sh.600000|5');
  assert.equal(fx.calls.draw, 0);
  assert.equal(fx.calls.debounced, 0);
});

test('当前代际已就绪时后续 bars-ready 继续合并为防抖重绘', () => {
  const { ChartManager } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  fx.setReady(true);
  fx.cm.handleBarsReadyEvent(barsReadyEvent());
  assert.equal(fx.calls.draw, 1, '首次就绪绘制直接执行');
  fx.cm.handleBarsReadyEvent(barsReadyEvent());
  assert.equal(fx.calls.draw, 1);
  assert.equal(fx.calls.debounced, 1, '后续更新使用现有防抖入口');
});

test('完全相同的 bars-ready 快照不会延长嵌入图表稳定等待', () => {
  const { ChartManager } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  const snapshot = {
    render_revision: 'render-1',
    snapshot_revision: 'snapshot-1',
    structure_revision: 'structure-1',
    source_closed_at: 1_700_000_300,
  };
  const chartData = {
    from: 1_700_000_000,
    visibleRange: { from: 1_700_000_000, to: 1_700_000_600 },
    barsResult: {
      bars: [{ time: 1_700_000_000_000 }, { time: 1_700_000_300_000 }],
      fxs: [],
      bis: [],
      xds: [],
      strict_structure_mode: 'replace',
      strict_structure: snapshot,
    },
  };
  let cancelled = 0;
  fx.cm.cl_show_config = {};
  fx.cm._strictStructureSnapshot = snapshot;
  fx.cm.getChartData = () => chartData;
  fx.cm.debouncedDrawChanlun.cancel = () => { cancelled += 1; };
  fx.cm._tvDataReadyGeneration = 0;
  fx.cm._tvDataReadyIdentity = 'a:sh.600000|5';
  fx.cm._lastCompletedRenderSignature = fx.cm._chartRenderInputSignature(chartData, '5');
  fx.cm._initialLoadDone = true;
  fx.setReady(true);

  fx.cm.handleBarsReadyEvent(barsReadyEvent());

  assert.equal(fx.calls.debounced, 0);
  assert.equal(cancelled, 1, '重复尾帧应取消同内容的防抖任务');

  chartData.barsResult.xds = [{
    points: [
      { time: 1_700_000_300, price: 1 },
      { time: 1_700_000_600, price: 2 },
    ],
  }];
  fx.cm.handleBarsReadyEvent(barsReadyEvent());
  assert.equal(fx.calls.debounced, 1, '结构输入变化后仍必须重绘');
});

test('history and SSE object-key order cannot schedule a duplicate render, while revisions and geometry still can', () => {
  const { ChartManager } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  const snapshot = { render_revision: 'r1', snapshot_revision: 's1', structure_revision: 'c1', source_closed_at: 1_700_000_600 };
  const data = {
    from: 1_700_000_000,
    visibleRange: { from: 1_700_000_000, to: 1_700_000_600 },
    barsResult: {
      bars: [{ time: 1_700_000_000_000 }, { time: 1_700_000_300_000 }, { time: 1_700_000_600_000 }],
      fxs: [{ text: 'ding', points: [{ price: 12, time: 1_700_000_300 }] }],
      bis: [{ state: 'formed', linestyle: '0', points: [{ price: 10, time: 1_700_000_300 }, { price: 12, time: 1_700_000_600 }] }],
      xds: [{ state: 'formed', linestyle: '0', points: [{ price: 10, time: 1_700_000_300 }, { price: 13, time: 1_700_000_600 }] }],
      strict_structure_mode: 'replace', strict_structure: snapshot,
    },
  };
  fx.cm.cl_show_config = { fx: true, bi: true, xd: true };
  fx.cm.getChartData = () => data;
  fx.cm._tvDataReadyGeneration = 0;
  fx.cm._tvDataReadyIdentity = 'a:sh.600000|5';
  fx.cm._initialLoadDone = true;
  fx.setReady(true);
  fx.cm._lastCompletedRenderSignature = fx.cm._chartRenderInputSignature(data, '5');
  const reorder = value => Array.isArray(value) ? value.map(reorder)
    : value && typeof value === 'object'
      ? Object.fromEntries(Object.entries(value).reverse().map(([key, item]) => [key, reorder(item)]))
      : value;
  data.barsResult = reorder(data.barsResult);
  fx.cm.handleBarsReadyEvent(barsReadyEvent());
  assert.equal(fx.calls.debounced, 0, 'identical coordinates received through SSE must not add 300ms of idle waiting');

  for (const change of [
    () => { data.barsResult.xds[0].points[0].price += 0.01; },
    () => { data.barsResult.xds[0].state = 'locked'; },
    () => { data.barsResult.strict_structure.snapshot_revision = 's2'; },
    () => { data.visibleRange.to += 300; },
    () => { fx.cm.cl_show_config.fx = false; },
  ]) {
    const previous = fx.calls.debounced;
    change();
    fx.cm.handleBarsReadyEvent(barsReadyEvent());
    assert.equal(fx.calls.debounced, previous + 1, 'real historical, structure, viewport or display changes must redraw');
    fx.cm._lastCompletedRenderSignature = fx.cm._chartRenderInputSignature(data, '5');
  }
});

test('复核标记只保留当前一次定位，迟到结果和还原视窗不污染手动画线', async () => {
  const {ChartManager} = loadChartManager();
  const cm = Object.create(ChartManager.prototype);
  const pending = [], live = new Set(['manual']);
  cm._userDrawingIds = new Set(['manual']);
  cm.chart = {
    createShape(point, options) {
      return new Promise(resolve => pending.push({point, options, finish(id) {
        live.add(id);
        cm._userDrawingIds.add(id);
        resolve(id);
      }}));
    },
    removeEntity(id) {live.delete(id);},
    getAllShapes() {return [...live].map(id => ({id}));},
  };
  const first = cm.showPointReviewMarker(100, false, '10:35');
  const second = cm.showPointReviewMarker(200, true, '11:10');
  assert.equal(pending[0].options.text, '首次可知 · 10:35 收盘');
  assert.equal(pending[1].options.text, '首次越界 · 11:10 收盘');
  for (const {options} of pending) {
    assert.equal(options.disableSave, true);
    assert.equal(options.disableSelection, true);
    assert.equal(options.disableUndo, true);
    assert.equal(options.showInObjectsTree, false);
    assert.equal(options.overrides.showTime, false);
  }
  pending[1].finish('review2');
  assert.equal(await second, true);
  pending[0].finish('review1');
  assert.equal(await first, false);
  assert.deepEqual([...live], ['manual','review2']);
  assert.ok(cm._automaticShapeIdsInUse().has('review2'));
  assert.deepEqual([...cm._userDrawingIds], ['manual']);
  cm.clearPointReviewMarker();
  assert.deepEqual([...live], ['manual']);
  assert.equal(cm._automaticShapeCreateCount, 0);
  const late = cm.showPointReviewMarker(300, false);
  cm.clearPointReviewMarker();
  pending[2].finish('late');
  assert.equal(await late, false);
  assert.deepEqual([...live], ['manual']);
});

test('orphan cleanup waits only while creation or an unreferenced automatic shape can remain', () => {
  const { ChartManager, sb } = loadChartManager();
  const cm = Object.create(ChartManager.prototype);
  const timers = new Map();
  let serial = 0;
  sb.setTimeout = callback => { const id = ++serial; timers.set(id, callback); return id; };
  sb.clearTimeout = id => timers.delete(id);
  cm._reconcileOwnedIds = new Set(['stroke', 'center']);
  cm.obj_charts = { stock: { bis: [{ id: 'stroke' }] } };
  cm._strictContainers = new Map([['centers', [{ id: 'center' }]]]);
  cm._strictPendingCreates = new Map();
  cm._pendingRemovalIds = new Set();
  cm._automaticShapeCreateCount = 0;
  cm._scheduleOrphanSweep();
  assert.equal(timers.size, 0, 'all automatic entities are accounted for; no cleanup timer is needed');

  cm._automaticShapeCreateCount = 1;
  cm._scheduleOrphanSweep();
  assert.equal(timers.size, 1, 'an unfinished shape may still become an orphan');
  cm._automaticShapeCreateCount = 0;
  cm._scheduleOrphanSweep();
  assert.equal(timers.size, 0, 'a later verified draw covers the older deferred sweep');

  cm._reconcileOwnedIds.add('orphan');
  const removed = [];
  cm.chart = { getAllShapes: () => ['stroke', 'center', 'orphan', 'manual'].map(id => ({ id })) };
  cm.safeRemove = id => removed.push(id);
  cm._scheduleOrphanSweep();
  assert.equal(timers.size, 1);
  [...timers.values()][0]();
  assert.deepEqual(removed, ['orphan'], 'preserve referenced structures and user drawings');
});

test('绘制输入指纹把 replace 与同一份 unchanged 严格快照视为等价', () => {
  const { ChartManager } = loadChartManager();
  const cm = Object.create(ChartManager.prototype);
  const snapshot = {
    render_revision: 'render-1',
    snapshot_revision: 'snapshot-1',
    structure_revision: 'structure-1',
    source_closed_at: 1_700_000_300,
  };
  cm.cl_show_config = { bi: true, xd: true };
  cm._strictStructureSnapshot = snapshot;
  cm.getCurrentChartIdentity = () => ({ symbol: 'A:SH.600000', interval: '5', managerId: undefined });
  const chartData = {
    from: 1_700_000_000,
    visibleRange: { from: 1_700_000_000, to: 1_700_000_600 },
    barsResult: {
      bars: [{ time: 1_700_000_000_000 }, { time: 1_700_000_300_000 }],
      fxs: [{ text: 'ding', points: [{ time: 1_700_000_300, price: 12 }] }],
      bis: [],
      xds: [],
      strict_structure_mode: 'replace',
      strict_structure: snapshot,
    },
  };
  const replaceSignature = cm._chartRenderInputSignature(chartData, '5');
  chartData.barsResult.strict_structure_mode = 'unchanged';
  delete chartData.barsResult.strict_structure;

  assert.equal(cm._chartRenderInputSignature(chartData, '5'), replaceSignature);
  chartData.barsResult.bars.unshift({ time: 1_600_000_000_000 });
  chartData.barsResult.fxs.unshift({
    text: 'di',
    points: [{ time: 1_600_000_000, price: 8 }],
  });
  chartData.barsResult.bis.unshift({
    points: [
      { time: 1_600_000_000, price: 8 },
      { time: 1_600_000_300, price: 9 },
    ],
  });
  assert.equal(
    cm._chartRenderInputSignature(chartData, '5'),
    replaceSignature,
    '仅扩展到可视区外的历史不得触发无效重绘',
  );
  chartData.visibleRange.to += 300;
  assert.notEqual(
    cm._chartRenderInputSignature(chartData, '5'),
    replaceSignature,
    '真实视窗变化不能被去重',
  );
});

test('一次完整绘制会取消已被当前输入覆盖的防抖重绘', async () => {
  const { ChartManager, sb } = loadChartManager();
  sb.setTimeout = (callback) => { callback(); return 1; };
  const cm = Object.create(ChartManager.prototype);
  const chartData = {
    from: 1_700_000_000,
    visibleRange: { from: 1_700_000_000, to: 1_700_000_600 },
    barsResult: {
      bars: [{ time: 1_700_000_000_000 }, { time: 1_700_000_300_000 }],
      fxs: [], bis: [], xds: [], strict_structure_mode: 'unavailable',
    },
  };
  let cancelled = 0;
  cm._disposed = false;
  cm._intervalGeneration = 0;
  cm._intervalSwitchSeq = 0;
  cm._dataContextGeneration = 0;
  cm._tvDataReadyGeneration = 0;
  cm._tvDataReadyIdentity = 'a:sh.600000|5';
  cm._lastCompletedRenderSignature = null;
  cm.cl_show_config = {};
  cm.chart = { dataReady: () => true, getVisibleRange: () => chartData.visibleRange };
  cm.widget = { symbolInterval: () => ({ symbol: 'A:SH.600000', interval: '5' }) };
  cm.getCurrentChartIdentity = () => ({ symbol: 'A:SH.600000', interval: '5', managerId: undefined });
  cm.getChartData = () => chartData;
  cm.drawChartElements = () => {};
  cm.markDrawingMutationStart = () => {};
  cm.markDrawingMutationEnd = () => {};
  cm.debouncedDrawChanlun = () => {};
  cm.debouncedDrawChanlun.pending = () => true;
  cm.debouncedDrawChanlun.cancel = () => { cancelled += 1; };

  await cm.draw_chanlun();

  assert.equal(cancelled, 1);
  assert.equal(cm._latestAppliedBarTime, 1_700_000_300_000);
  assert.equal(
    cm._lastCompletedRenderSignature,
    cm._chartRenderInputSignature(chartData, '5'),
  );
});

for (const damage of ['missing', 'displaced by restored layout']) {
test(`same-input redraw repairs an unfinished segment ${damage} and retains completed and manual shapes`, async () => {
  const { ChartManager, sb } = loadChartManager();
  sb.setTimeout = callback => { callback(); return 1; };
  const { cm } = makeReconcileManager(ChartManager);
  const shapes = new Map([['manual', {}]]), created = [];
  const symbol = 'a:SZ.301004', symbolKey = symbol + '_5';
  const data = {symbolKey, from: 1789702800, visibleRange: {from: 1789702800, to: 1790751600},
    barsResult: {bars: [], bis: [], fxs: [], xds: [
      {kind: 'xd', state: 'locked', locked: true, linestyle: '0',
        points: [{time: 1789525800, price: 31.49}, {time: 1790044800, price: 34.18}]},
      {kind: 'xd', state: 'forming', locked: false, linestyle: '1',
        points: [{time: 1790044800, price: 34.18}, {time: 1790213700, price: 32.73}]},
    ]}};
  cm.chart = {
    dataReady: () => true, getVisibleRange: () => data.visibleRange,
    getAllShapes: () => [...shapes.keys()].map(id => ({id})),
    createMultipointShape(points, options) {
      const id = 'auto-' + (created.length + 1);
      created.push({id, points, options});
      shapes.set(id, {points: points.map(point => ({...point})), options}); return id;
    },
    removeEntity: id => shapes.delete(id),
    getShapeById: id => shapes.has(id) ? {getPoints: () => shapes.get(id).points} : null,
  };
  cm.widget = {symbolInterval: () => ({symbol, interval: '5'})};
  cm.getCurrentChartIdentity = () => ({symbol, interval: '5'});
  cm.getChartData = () => data;
  cm._dataContextGeneration = cm._tvDataReadyGeneration = 0;
  cm._tvDataReadyIdentity = cm._currentDataIdentityKey();
  cm.cl_show_config = {fx: false, bi: false, xd: true};
  cm._drawStrictStructure = cm.updateDrawPalette = cm._scheduleVerifyRebuild = () => {};
  cm.markDrawingMutationStart = cm.markDrawingMutationEnd = cm._scheduleOrphanSweep = () => {};
  await cm.draw_chanlun({skipIfUnchanged: true});
  const [completed, tail] = created;
  assert.equal(created.length, 2);
  assert.equal(tail.options.overrides.lineStyle, 2);
  if (damage === 'missing') shapes.delete(tail.id);
  else {
    // 生产环境保存的布局保留了实体ID，但将九月的尾部移动到上一年的十月，同时恢复了其时间尺度。
    const actual = shapes.get(tail.id).points;
    actual[0].time = 1759986300;
    actual[1].time = 1760322600;
  }
  await cm.draw_chanlun({skipIfUnchanged: true});
  assert.equal(created.length, 3, 'unchanged input must not retain a missing or displaced native entity');
  assert.ok(shapes.has(completed.id) && shapes.has('manual'));
  assert.deepEqual(created[2].points, tail.points);
  assert.equal(created[2].options.overrides.lineStyle, 2);
  await cm.draw_chanlun({skipIfUnchanged: true});
  assert.equal(created.length, 3, 'a healthy unchanged canvas is still reused');
});
}

function disposableManager(){
  const {ChartManager,sb}=loadChartManager();
  const cm=Object.create(ChartManager.prototype);cm.id='slot';cm.instanceId='old';cm._disposed=false;
  for(const method of ['_releaseDrawingPickerFocus','_cancelInitialHistoryRetry','_cancelChartStableReady',
    '_cancelDefaultViewWork','_resetReconcileRetry','_clearAllStrictScopes','_closeSseStream'])cm[method]=()=>{};
  const registry={chartManagers:new Map([['old',cm]]),datafeeds:new Map([['old',{}]]),widgets:new Map([['old',{}]]),activeManagerId:'old'};
  sb.ChanlunTVRegistry=registry;return {cm,sb,registry};
}

test('chart disposal releases its datafeed and removes only its own debug reference',()=>{
  const {cm,sb,registry}=disposableManager();let disposed=0;
  cm.udf_datafeed={dispose(){disposed++;}};sb.__cm={slot:cm};
  cm.dispose();cm.dispose();assert.equal(disposed,1);assert.equal(sb.__cm.slot,undefined);
  assert.equal(registry.chartManagers.size,0);assert.equal(registry.datafeeds.size,0);
});

test('an old chart cannot remove the replacement chart debug reference',()=>{
  const {cm,sb}=disposableManager(),replacement={};let disposed=0;
  cm.udf_datafeed={dispose(){disposed++;}};sb.__cm={slot:replacement};
  cm.dispose();assert.equal(disposed,1);assert.equal(sb.__cm.slot,replacement);
});

test('permanent page departure disposes resources while back-forward cache preserves recovery',()=>{
  const {cm}=disposableManager();let disposed=0,closed=0;
  cm.dispose=()=>disposed++;cm._closeSseStream=()=>closed++;
  assert.equal(typeof cm._handlePageHide,'function');
  cm._handlePageHide({persisted:true});assert.equal(disposed,0);assert.equal(closed,1);
  cm._handlePageHide({persisted:false});assert.equal(disposed,1);
});

test('drawing saves send the acknowledged local baseline and keep remotely merged drawings in cache',async()=>{
  const {ChartManager,sb}=loadChartManager(),cm=makeDrawingPersistenceManager(ChartManager);
  cm.id='1';cm.instanceId='drawing-revision-test';cm.setupEventListeners=()=>{};
  cm.shouldSuppressDrawingSave=()=>false;cm._drawingsCache=new Map();
  sb.Utils.get_code=()=> 'SH.600000';sb.addEventListener=()=>{};
  sb.TradingView.widget=function(){return {};};
  const requests=[];let release;
  const empty={schema:'chanlun-user-drawings',sources:{},groups:{}};
  const line={type:'LineToolTrendLine',state:{interval:'5'}};
  sb.fetch=async(_url,options={})=>{
    if(options.method!=='POST')return {ok:true,json:async()=>({status:'ok',data:{entries:[],complete:true}})};
    const body=JSON.parse(options.body);requests.push(body);
    const result={ok:true,json:async()=>({status:'ok',data:{...body.state,sources:{...body.state.sources,remote:line}},merged:true})};
    if(requests.length===1)return new Promise(resolve=>{release=()=>resolve(result);});
    return result;
  };
  cm.init();cm.chart={symbol:()=> 'a:SH.600000',resolution:()=> '5'};
  const key=cm.getDrawingPersistenceKey('default','default','a:SH.600000','hierarchy');
  cm.rememberPersistedDrawingState(key,empty);
  const one={...empty,sources:{local:line}},two={...one,sources:{...one.sources,newer:line}};
  const first=cm.save_load_adapter.saveLineToolsAndGroups('default','default',{}, {capturedState:one});
  await Promise.resolve();
  const second=cm.save_load_adapter.saveLineToolsAndGroups('default','default',{}, {capturedState:two});
  release();await Promise.all([first,second]);
  assert.deepEqual(requests[0].base_state,empty);
  assert.deepEqual(requests[1].base_state,one);
  const cached=cm._drawingsCache.get(cm.getDrawingsCacheKey('a:SH.600000','5'));
  assert.ok(cached.sources.has('remote'));
  assert.deepEqual(JSON.parse(cm._persistedDrawingFingerprints.get(key)),two);
});

function mergedDrawingScenario() {
  const equal=require('node:util').isDeepStrictEqual;
  const {ChartManager,sb}=loadChartManager(),cm=makeDrawingPersistenceManager(ChartManager);
  cm.id='1';cm.instanceId='drawing-cache-baseline';cm.setupEventListeners=()=>{};
  cm.shouldSuppressDrawingSave=()=>false;cm._drawingsCache=new Map();
  sb.Utils.get_code=()=> 'SH.600000';sb.addEventListener=()=>{};
  sb.TradingView.widget=function(){return {};};
  const empty={schema:'chanlun-user-drawings',sources:{},groups:{}};
  const line={type:'LineToolTrendLine',_cl_origin_resolution:'5',state:{interval:'5',price:10}};
  const local={...empty,sources:{local:line}},requests=[];
  let server={...empty,sources:{remote:line}},visible,delay;
  sb.fetch=async(_url,options={})=>{
    if(options.method!=='POST')return {ok:true,json:async()=>({status:'ok',data:{entries:[],complete:true}})};
    const body=JSON.parse(options.body);requests.push(body);
    const next=JSON.parse(JSON.stringify(server));
    for(const id of new Set([...Object.keys(body.base_state.sources),...Object.keys(body.state.sources)])){
      const before=body.base_state.sources[id],wanted=body.state.sources[id],actual=server.sources[id];
      if(equal(before,wanted))continue;
      assert.ok(equal(actual,before)||equal(actual,wanted),'unexpected same-drawing conflict');
      if(wanted===undefined)delete next.sources[id];else next.sources[id]=wanted;
    }
    server=next;
    const response={ok:true,json:async()=>({status:'ok',data:next,merged:true})};
    return delay?new Promise(resolve=>{delay(()=>resolve(response));}):response;
  };
  cm.init();cm.chart={symbol:()=> 'a:SH.600000',resolution:()=> '5',removeAllShapes(){},
    async applyLineToolsState(state){visible=state;}};
  const key=cm.getDrawingPersistenceKey('default','default','a:SH.600000','hierarchy');
  cm.rememberPersistedDrawingState(key,empty);
  cm.isTokenCurrent=()=>true;cm.beginContextSwitch=()=>({});cm.finishContextSwitch=()=>{};
  cm.markDrawingMutationStart=()=>{};cm.markDrawingMutationEnd=()=>{};
  cm._clearAllStrictScopes=()=>{};cm._resetReconcileRetry=()=>{};
  return {cm,key,local,line,requests,server:()=>server,visible:()=>visible,delay:fn=>{delay=fn;},
    save:state=>cm.save_load_adapter.saveLineToolsAndGroups('default','default',{}, {capturedState:state}),
    restore:()=>cm.reloadDrawingsForCurrentContext('symbol-change',{redrawAutomatic:false})};
}

for(const action of ['delete','edit'])test('cached remote drawing supports '+action+' after returning to the symbol',async()=>{
  const fx=mergedDrawingScenario();await fx.save(fx.local);
  assert.equal(JSON.parse(fx.cm._persistedDrawingFingerprints.get(fx.key)).sources.remote,undefined);
  await fx.restore();assert.ok(fx.visible().sources.has('remote'));
  const state=action==='delete'?fx.local:{...fx.local,sources:{...fx.local.sources,
    remote:{...fx.line,state:{interval:'5',price:15}}}};
  await fx.save(state);
  assert.equal(fx.requests.length,2,'deletion must not be skipped as an unchanged save');
  assert.deepEqual(fx.requests[1].base_state.sources.remote,fx.line);
  if(action==='delete')assert.equal(fx.server().sources.remote,undefined);
  else assert.equal(fx.server().sources.remote.state.price,15);
  await fx.restore();await fx.save(state);
  assert.equal(fx.requests.length,2,'restoring an acknowledged state does not create redundant writes');
});

test('cached restore waits for an in-flight save before adopting its merged baseline',async()=>{
  const fx=mergedDrawingScenario();let release;
  fx.delay(resolve=>{release=resolve;});
  const saving=fx.save(fx.local);await Promise.resolve();
  const restoring=fx.restore();await Promise.resolve();
  assert.equal(fx.visible(),undefined);
  fx.delay(null);release();await Promise.all([saving,restoring]);
  assert.ok(fx.visible().sources.has('local')&&fx.visible().sources.has('remote'));
  await fx.save(fx.local);
  assert.equal(fx.server().sources.remote,undefined);
});

test('an obsolete cached restore never advances the current drawing baseline',async()=>{
  const fx=mergedDrawingScenario();await fx.save(fx.local);
  let release,current=true;
  fx.cm.isTokenCurrent=()=>current;
  fx.cm.chart.applyLineToolsState=()=>new Promise(resolve=>{release=resolve;});
  const restoring=fx.restore();await Promise.resolve();
  current=false;release();await restoring;
  assert.equal(JSON.parse(fx.cm._persistedDrawingFingerprints.get(fx.key)).sources.remote,undefined);
});

test('bars-ready requests recovery when the unchanged segment exists only in the entity cache', () => {
  const { ChartManager } = loadChartManager();
  const fx = makeDataReadyManager(ChartManager);
  fx.setReady(true);
  fx.cm._tvDataReadyGeneration = 0;
  fx.cm._tvDataReadyIdentity = 'a:sh.600000|5';
  fx.cm._initialLoadDone = true;
  const data = {symbolKey: 'A:SH.600000_5', from: 1700000000,
    visibleRange: {from: 1700000000, to: 1700001000}, barsResult: {xds: [
      {kind: 'xd', state: 'forming', linestyle: '1', points: [
        {time: 1700000300, price: 12}, {time: 1700000900, price: 10},
      ]},
    ]}};
  fx.cm.cl_show_config = {xd: true};
  fx.cm.getChartData = () => data;
  const paths = fx.cm._baseStructurePathRenderList(data.barsResult.xds, '5', data.from);
  fx.cm.obj_charts = {[data.symbolKey]: {xds: [{id: 'missing-tail', key: fx.cm.makeKey(paths[0])}]}};
  fx.cm.chart.getAllShapes = () => [];
  fx.cm._lastCompletedRenderSignature = fx.cm._chartRenderInputSignature(data, '5');
  fx.cm.handleBarsReadyEvent(barsReadyEvent());
  assert.equal(fx.calls.debounced, 1);
  fx.cm.chart.getAllShapes = () => [{id: 'missing-tail'}];
  fx.cm.handleBarsReadyEvent(barsReadyEvent());
  assert.equal(fx.calls.debounced, 1, 'the recovered canvas may skip identical updates');
});

test('a segment crossing the viewport left edge participates in the render signature', () => {
  const { ChartManager } = loadChartManager();
  const cm = Object.create(ChartManager.prototype);
  cm.getCurrentChartIdentity = () => ({symbol: 'a:SZ.301004', interval: '5'});
  const data = {from: 1790130000, visibleRange: {from: 1790130000, to: 1790751600},
    barsResult: {xds: [{kind: 'xd', state: 'forming', linestyle: '1',
      points: [{time: 1790044800, price: 34.18}, {time: 1790213700, price: 32.73}]}]}};
  const initial = cm._chartRenderInputSignature(data, '5');
  data.barsResult.xds[0].points[1].price = 32.72;
  assert.notEqual(cm._chartRenderInputSignature(data, '5'), initial);
  const changed = cm._chartRenderInputSignature(data, '5');
  data.barsResult.xds[0].state = 'locked';
  data.barsResult.xds[0].locked = true;
  assert.notEqual(cm._chartRenderInputSignature(data, '5'), changed);
});

test('vm 能加载真实 charts.js 并取出 ChartManager', () => {
  const { ChartManager } = loadChartManager();
  assert.ok(ChartManager, 'ChartManager 应被加载');
  assert.equal(typeof ChartManager.prototype._doReset, 'function');
  assert.equal(typeof ChartManager.prototype._getViewLatestSec, 'function');
});

test('中枢矩形的局部样式覆盖不得丢失级别颜色和线宽', () => {
  const { ChartUtils } = loadChartManager();
  const calls = [];
  const chart = {
    createMultipointShape(points, options) {
      calls.push({ points, options });
      return 'center-shape';
    },
  };
  const points = [
    { time: 1_700_000_000, price: 12 },
    { time: 1_700_000_300, price: 10 },
  ];

  const id = ChartUtils.createZhongshuShape(
    chart,
    { points, linestyle: 2 },
    {
      color: '#FF0000',
      linewidth: 3,
      overrides: { transparency: 100, linestyle: 0 },
    },
  );

  assert.equal(id, 'center-shape');
  assert.equal(calls.length, 1);
  assert.equal(calls[0].options.overrides.color, '#FF0000');
  assert.equal(calls[0].options.overrides.linecolor, '#FF0000');
  assert.equal(calls[0].options.overrides.backgroundColor, '#FF0000');
  assert.equal(calls[0].options.overrides.linewidth, 3);
  assert.equal(calls[0].options.overrides.transparency, 100);
  assert.equal(calls[0].options.overrides.linestyle, 0);
});

test('走势线透明度覆盖不得丢失级别颜色、线宽和完成状态', () => {
  const { ChartUtils } = loadChartManager();
  const calls = [];
  const chart = {
    createMultipointShape(points, options) {
      calls.push({ points, options });
      return 'trend-shape';
    },
  };
  const points = [
    { time: 1_700_000_000, price: 10 },
    { time: 1_700_000_300, price: 12 },
  ];

  const id = ChartUtils.createLineShape(
    chart,
    { points, linestyle: 2 },
    { color: '#0F766E', linewidth: 2, overrides: { transparency: 30 } },
  );

  assert.equal(id, 'trend-shape');
  assert.equal(calls.length, 1);
  assert.equal(calls[0].options.overrides.linecolor, '#0F766E');
  assert.equal(calls[0].options.overrides.linewidth, 2);
  assert.equal(calls[0].options.overrides.linestyle, 2);
  assert.equal(calls[0].options.overrides.transparency, 30);
});

test('CSP 模式禁用 blob iframe 并使用同源 TradingView 启动页', () => {
  const { disabledFeatures } = loadChartManager();
  assert.ok(Array.isArray(disabledFeatures));
  assert.ok(disabledFeatures.includes('use_blob_for_iframe_loading'));
});

test('lowest-center 1m keeps the complete default range across responsive resizes', () => {
  const { chartWidgetViewportOptions, sb } = loadChartManager();
  assert.equal(typeof chartWidgetViewportOptions, 'function');

  sb.document.body = {dataset: {chartFocus: 'lowest-center'}};
  const focusedOneMinute = chartWidgetViewportOptions('1');
  assert.equal(focusedOneMinute.minBarSpacing, 0.01);
  assert.ok(
    focusedOneMinute.enabledFeatures.includes('lock_visible_time_range_on_resize'),
  );

  const focusedFiveMinute = chartWidgetViewportOptions('5');
  assert.equal(focusedFiveMinute.minBarSpacing, 0.05);
  assert.ok(
    !focusedFiveMinute.enabledFeatures.includes('lock_visible_time_range_on_resize'),
  );

  sb.document.body = {dataset: {}};
  const standaloneOneMinute = chartWidgetViewportOptions('1');
  assert.equal(standaloneOneMinute.minBarSpacing, 0.05);
  assert.equal(chartWidgetViewportOptions('5', 'us').minBarSpacing, 0.01);
  assert.ok(
    !standaloneOneMinute.enabledFeatures.includes('lock_visible_time_range_on_resize'),
  );
});

test('URL 启动周期覆盖共享 localStorage，避免多 iframe 周期互相污染', () => {
  const { initialChartInterval, shouldLoadLastChart, sb } = loadChartManager();
  assert.equal(typeof initialChartInterval, 'function');
  assert.equal(typeof shouldLoadLastChart, 'function');
  assert.equal(shouldLoadLastChart(), true);
  sb.__chanlunUrlBootstrap = { intervals: ['30'] };
  assert.equal(initialChartInterval('1'), '30');
  assert.equal(initialChartInterval('2'), '5');
  assert.equal(shouldLoadLastChart(), false);
});

test('行情页把 URL 周期保留为当前 iframe 的内存启动配置', () => {
  const template = fs.readFileSync(
    path.join(__dirname, '..', '..', '..', 'templates', 'index.html'),
    'utf8',
  );
  assert.match(template, /window\.__chanlunUrlBootstrap\s*=/);
  assert.match(template, /intervals:\s*selectedIntervals\.slice\(\)/);
});

test('single frequency links bootstrap the requested interval before any saved chart loads', () => {
  const template = fs.readFileSync(path.join(__dirname, '..', '..', '..', 'templates', 'index.html'), 'utf8');
  const bootstrap = template.match(/\(function applyUrlSymbolParams\(\) \{[\s\S]*?\n    \}\)\(\);/)[0];
  function launch(search) {
    const settings = { a_interval_1: '30' };
    const sandbox = { URLSearchParams, initial_market:'a', location:{search},
      Utils:{set_local_data(key,value){settings[key]=value;}} };
    sandbox.window=sandbox;
    vm.runInNewContext(bootstrap, sandbox);
    return {bootstrap:sandbox.__chanlunUrlBootstrap,settings};
  }
  for (const [frequency,interval] of [['1m','1'],['5m','5'],['30m','30']]) {
    const result=launch(`?market=a&code=SH.600088&frequency=${frequency}&layout=single`);
    assert.equal(result.bootstrap.layout,'single');
    assert.deepEqual(Array.from(result.bootstrap.intervals),[interval]);
    assert.equal(result.settings.a_interval_1,interval);
  }
  assert.equal(launch('?frequency=1m').bootstrap.layout,'single');
  assert.deepEqual(Array.from(launch('?layout=single&frequency=1m&intervals=5').bootstrap.intervals),['5']);
  for (const search of ['?frequency=bad','?layout=three&frequency=1m','?frequency=__proto__']) {
    const result=launch(search);
    assert.equal(result.bootstrap,undefined);
    assert.equal(result.settings.a_interval_1,'30');
  }
});

test('US layout save returns the persisted id and rejects a false success response', async () => {
  const { ChartManager, sb } = loadChartManager();
  const cm = Object.create(ChartManager.prototype);
  cm.id = '1';
  cm.instanceId = 'chart-manager-1';
  cm.setupEventListeners = () => {};
  sb.Utils.get_market = () => 'us';
  sb.Utils.get_code = () => 'AAPL.US';
  sb.location.search = '?market=us';
  sb.__chanlunUrlBootstrap = null;
  sb.addEventListener = () => {};
  let widgetOptions;
  sb.TradingView.widget = function (options) { widgetOptions = options; return {}; };
  let chartResponse = {status:'ok', id:77};
  sb.fetch = async (url, options = {}) => {
    if (String(url).startsWith('/tv/1.1/drawings?')) {
      return {ok:true, json:async()=>({status:'ok',data:{entries:[],complete:true}})};
    }
    assert.match(String(url), /^\/tv\/1\.1\/charts\?/);
    assert.equal(options.method, 'POST');
    assert.equal(new URLSearchParams(options.body).get('content'), '{"studies":["MACD"]}');
    return {ok:true, json:async()=>chartResponse};
  };
  cm.init();
  assert.equal(widgetOptions.client_id, 'chanlun_pro_us_1');
  assert.equal(widgetOptions.load_last_chart, false);
  assert.equal(widgetOptions.saved_data_meta_info, undefined);
  const layout = {id:1,name:'US layout',symbol:'us:AAPL.US',resolution:'30',
    content:'{"studies":["MACD"]}'};
  assert.equal(await cm.save_load_adapter.saveChart(layout),77);
  chartResponse = {status:'ok'};
  sb.console = {...console, error:()=>{}};
  await assert.rejects(cm.save_load_adapter.saveChart(layout),/returned no id/);
});

function savedLayoutManager(settings = {}, options = {}) {
  const {ChartManager, sb} = loadChartManager();
  const cm=Object.create(ChartManager.prototype), loaded=[];
  cm.id='1';cm.instanceId='saved-layout-1';cm.setupEventListeners=()=>{};
  sb.Utils.get_market=()=> 'a';sb.Utils.get_code=()=> 'SZ.301004';
  sb.Utils.get_local_data=key=>settings[key];sb.Utils.set_local_data=(key,value)=>{settings[key]=value;};
  sb.location.search=options.search||'';sb.__chanlunUrlBootstrap=options.urlBootstrap||null;
  sb.addEventListener=()=>{};
  const records=options.records||[{id:2,name:'Newer saved',symbol:'SH.600000',resolution:'30',timestamp:20},
    {id:1,name:'Selected older',symbol:'SH.600000',resolution:'30',timestamp:10}];
  const content=JSON.stringify({charts:[{panes:[{sources:[{type:'MainSeries',
    state:{symbol:'a:SH.600000',interval:'30'}}]}]}]});
  let adapter;
  const chart={};const widget={activeChart:()=>chart,symbolInterval:()=>({symbol:'a:SZ.301004',interval:'5'}),
    loadChartFromServer:async record=>{const value=await adapter.getChartContent(record.id);loaded.push({record,content:JSON.parse(JSON.parse(value).content)});}};
  sb.TradingView.widget=function(value){adapter=value.save_load_adapter;widget.options=value;return widget;};
  sb.fetch=options.fetch|| (async(url,request={})=>({ok:true,json:async()=>{
    if(String(url).startsWith('/tv/1.1/drawings?')) return {status:'ok',data:{entries:[],complete:true}};
    if(request.method==='POST')return {status:'ok',id:3};
    if(request.method==='DELETE')return {status:'ok'};
    return {status:'ok',data:new URL(url,'http://local').searchParams.has('chart')?{content}:records};
  }}));
  cm.init();cm.chart=chart;
  return {cm,sb,loaded,settings};
}

test('refresh restores the selected named layout rather than the most recently saved one',async()=>{
  const settings={a_saved_chart_1:'1'};
  const first=savedLayoutManager(settings);
  assert.equal(await first.cm.restoreLastChartLayout(),true);
  assert.equal(first.loaded[0].record.id,1);
  assert.equal(first.loaded[0].record.name,'Selected older');
  assert.equal(first.loaded[0].record.interval,'30');
  const main=first.loaded[0].content.charts[0].panes[0].sources[0].state;
  assert.equal(main.symbol,'a:SZ.301004');assert.equal(main.interval,'5');
  const refreshed=savedLayoutManager(settings);
  await refreshed.cm.restoreLastChartLayout();
  assert.equal(refreshed.loaded[0].record.id,1);
});

test('select save and delete keep the named-layout preference in sync',async()=>{
  const f=savedLayoutManager({});
  await f.cm.save_load_adapter.getChartContent(1);
  assert.equal(f.settings.a_saved_chart_1,'1');
  await f.cm.save_load_adapter.saveChart({name:'Save as',symbol:'a:SZ.301004',resolution:'5',content:'{}'});
  assert.equal(f.settings.a_saved_chart_1,'3');
  await f.cm.save_load_adapter.removeChart(3);
  assert.equal(f.settings.a_saved_chart_1,null);
});

test('deleted layout selection falls back to an owned saved layout and refresh keeps that identity',async()=>{
  const f=savedLayoutManager({a_saved_chart_1:'999'});
  await f.cm.restoreLastChartLayout();
  assert.equal(f.loaded[0].record.id,2);assert.equal(f.settings.a_saved_chart_1,'2');
});

test('URL workspace refresh restores an explicitly chosen named layout while evidence stays isolated',async()=>{
  const normal=savedLayoutManager({a_saved_chart_1:'1'}, {search:'?layout=single&intervals=5',urlBootstrap:{intervals:['5']}});
  await normal.cm.restoreLastChartLayout();assert.equal(normal.loaded.length,1);
  const evidence=savedLayoutManager({a_saved_chart_1:'1'}, {search:'?screening_source=saved'});
  assert.equal(await evidence.cm.restoreLastChartLayout(),false);assert.equal(evidence.loaded.length,0);
});

test('a transient layout-list failure preserves the selected identity for the next refresh',async()=>{
  const f=savedLayoutManager({a_saved_chart_1:'1'});
  f.cm.save_load_adapter.getAllCharts=async()=>{throw Error('offline');};
  assert.equal(await f.cm.restoreLastChartLayout(),false);
  assert.equal(f.settings.a_saved_chart_1,'1');
});

test('a user layout choice takes precedence over a slower startup restoration',async()=>{
  const f=savedLayoutManager({a_saved_chart_1:'1'});
  let finishList;
  f.cm.save_load_adapter.getAllCharts=()=>new Promise(resolve=>{finishList=resolve;});
  const pending=f.cm.restoreLastChartLayout();
  await f.cm.save_load_adapter.getChartContent(2);
  finishList([{id:1,name:'Stale startup',symbol:'SH.600000',resolution:'30'}]);
  assert.equal(await pending,false);
  assert.equal(f.settings.a_saved_chart_1,'2');assert.equal(f.loaded.length,0);
});

test('an empty owned layout list clears a deleted selection without fabricating an active layout',async()=>{
  const f=savedLayoutManager({a_saved_chart_1:'999'}, {records:[]});
  assert.equal(await f.cm.restoreLastChartLayout(),false);
  assert.equal(f.settings.a_saved_chart_1,null);assert.equal(f.loaded.length,0);
});

test('saved layouts retain their exact Volume studies while blank charts get one default',async()=>{
  const {ChartManager}=loadChartManager();
  const cm=Object.create(ChartManager.prototype),studies=[],created=[];
  cm.chart={getAllStudies:()=>studies,createStudy:async(name,overlay,locked)=>{
    created.push([name,overlay,locked]);studies.push({id:'volume',name});}};
  cm.ensureRequestedDefaultStudies=async()=>[];
  await cm.ensureInitialChartStudies(true);
  assert.deepEqual(created,[],'a saved layout may intentionally omit Volume');
  await cm.ensureInitialChartStudies(false);
  await cm.ensureInitialChartStudies(false);
  assert.deepEqual(created,[['Volume',true,false]]);
  studies.length=0;cm._startupLayoutSelectionChanged=true;
  await cm.ensureInitialChartStudies(false);
  assert.equal(created.length,1,'a concurrent manual layout load keeps control of its studies');
  cm._startupLayoutSelectionChanged=false;cm.chart.symbolExt=()=>({has_no_volume:true});
  await cm.ensureInitialChartStudies(false);
  assert.equal(created.length,1,'instruments without volume have no default Volume');
});

test('MACD_HTF 默认启用且通知 URL 可同时请求标准 MACD', () => {
  const { requestedDefaultStudies } = loadChartManager();
  assert.equal(typeof requestedDefaultStudies, 'function');
  assert.deepEqual(Array.from(requestedDefaultStudies('')), ['MACD_HTF']);
  assert.deepEqual(Array.from(requestedDefaultStudies('?default_study=unknown')), ['MACD_HTF']);
  assert.deepEqual(Array.from(requestedDefaultStudies('?default_study=kdj&default_study=KDJ')), ['MACD_HTF','KDJ']);
  assert.deepEqual(
    Array.from(requestedDefaultStudies('?default_study=MACD&default_study=MACD_HTF')),
    ['MACD_HTF', 'MACD'],
  );
  assert.deepEqual(
    Array.from(requestedDefaultStudies(
      '?default_study=MACD_HTF&default_study=unknown&default_study=MACD_HTF',
    )),
    ['MACD_HTF'],
  );
});

test('saved viewport survives the default widening logic and workspace retargeting preserves studies',()=>{
  const {ChartManager,sb}=loadChartManager();
  const native={charts:[{timeScale:{m_barSpacing:14,m_rightOffset:7},panes:[{
    sources:[{type:'MainSeries',state:{symbol:'a:SH.600000',interval:'30'}},
      {type:'Study',state:{inputs:{id:'MACD_HTF',length:26}}}],
    rightAxisesState:[{m_priceRange:{minValue:10,maxValue:20},m_isAutoScale:false}],
  }]}]};
  const content=JSON.stringify({symbol:'SH.600000',resolution:'30',name:'My layout',content:JSON.stringify(native)});
  const restored=sb.prepareSavedChartLayout(content);
  assert.equal(restored.hasViewport,true);
  assert.deepEqual(JSON.parse(JSON.parse(restored.content).content),native);
  const same=sb.prepareSavedChartLayout(content,{symbol:'a:SH.600000',interval:'30'});
  assert.deepEqual(JSON.parse(JSON.parse(same.content).content),native);
  const changed=sb.prepareSavedChartLayout(content,{symbol:'a:SZ.000001',interval:'5'});
  const model=JSON.parse(JSON.parse(changed.content).content);
  assert.equal(model.charts[0].panes[0].sources[0].state.symbol,'a:SZ.000001');
  assert.equal(model.charts[0].panes[0].sources[0].state.interval,'5');
  assert.deepEqual(model.charts[0].panes[0].sources[1],native.charts[0].panes[0].sources[1]);
  assert.deepEqual(model.charts[0].timeScale,native.charts[0].timeScale);
  assert.equal(model.charts[0].panes[0].rightAxisesState[0].m_isAutoScale,true);
  assert.equal(model.charts[0].panes[0].rightAxisesState[0].m_priceRange,null);
  assert.equal(sb.prepareSavedChartLayout('bad',{symbol:'a:SZ.000001',interval:'5'}).content,null);
  const captured=sb.captureChartLayoutViewport(content,{getTimeScale:()=>({barSpacing:()=>23,rightOffset:()=>-41})});
  const capturedScale=JSON.parse(JSON.parse(captured).content).charts[0].timeScale;
  assert.equal(capturedScale.m_barSpacing,23);
  assert.equal(capturedScale.m_rightOffset,-41);
  assert.equal(capturedScale.usePercentageRightOffset,false);
  const cm=Object.create(ChartManager.prototype);cm._hasSavedViewport=true;
  cm.widget={symbolInterval:()=>{throw Error('saved viewport must not enter default widening');}};
  cm._maybeWidenDefaultView();
  sb.__chanlunUrlBootstrap={intervals:['5']};sb.location.search='?workspace_layout=1';
  assert.equal(sb.shouldLoadLastChart(),true);
  sb.location.search='?workspace_layout=1&screening_source=proof';
  assert.equal(sb.shouldLoadLastChart(),false);
});

function priceViewportFixture(){
  const native={charts:[{timeScale:{m_barSpacing:8,m_rightOffset:0},panes:[
    {sources:[{type:'MainSeries',state:{symbol:'us:AMD.US',interval:'5'}}]},
    {sources:[{type:'Study',id:'macd-1',state:{inputs:{id:'MACD_HTF'}}}]}
  ]}]};
  const ranges=[{from:620,to:680},{from:-3,to:4}],applied=[];
  const scales=ranges.map((range,index)=>({isAutoScale:()=>false,getVisiblePriceRange:()=>range,
    getMode:()=>0,hasMainSeries:()=>index===0,getStudies:()=>index?['macd-1']:[],
    setAutoScale:value=>assert.equal(value,false),setVisiblePriceRange:value=>applied.push({index,...value})}));
  const chart={symbol:()=> 'us:AMD.US',resolution:()=> '5',dataReady:()=>true,
    getTimeScale:()=>({barSpacing:()=>14,rightOffset:()=>12}),
    getPanes:()=>scales.map(scale=>({getLeftPriceScales:()=>[],getRightPriceScales:()=>[scale]}))};
  return {content:JSON.stringify({content:JSON.stringify(native)}),chart,scales,applied};
}

test('manual price bounds are captured separately and removed before native layout loading',()=>{
  const {sb}=loadChartManager(),f=priceViewportFixture();
  const saved=sb.captureChartLayoutViewport(f.content,f.chart);
  const metadata=JSON.parse(saved).__chanlun_price_viewport;
  assert.equal(metadata.symbol,'us:AMD.US');assert.equal(metadata.scales.length,2);
  assert.equal(metadata.scales[0].from,620);assert.equal(metadata.scales[1].to,4);
  const loaded=sb.prepareSavedChartLayout(saved,{symbol:'us:AMD.US',interval:'5'});
  assert.equal(loaded.priceViewport.scales.length,2);
  assert.equal(JSON.parse(loaded.content).__chanlun_price_viewport,undefined);
  assert.equal(sb.prepareSavedChartLayout(saved,{symbol:'us:INTC.US',interval:'5'}).priceViewport,null);
  assert.equal(sb.prepareSavedChartLayout(saved,{symbol:'us:AMD.US',interval:'30'}).priceViewport,null);
});

test('price viewport waits for data and restores each manual axis only once',()=>{
  const {ChartManager,sb}=loadChartManager(),f=priceViewportFixture();
  const cm=Object.create(ChartManager.prototype);
  cm.chart=f.chart;cm.widget={symbolInterval:()=>({symbol:'us:AMD.US',interval:'5'})};
  cm._pendingSavedPriceViewport=sb.prepareSavedChartLayout(sb.captureChartLayoutViewport(f.content,f.chart)).priceViewport;
  let ready=false;cm._chartDataReadyNow=()=>ready;
  assert.equal(cm._restoreSavedPriceViewport(),false);assert.equal(f.applied.length,0);
  ready=true;assert.equal(cm._restoreSavedPriceViewport(),true);
  assert.deepEqual(f.applied,[{index:0,from:620,to:680},{index:1,from:-3,to:4}]);
  assert.equal(cm._restoreSavedPriceViewport(),false);assert.equal(f.applied.length,2);
});

test('an old layout cannot impose prices after a symbol switch',()=>{
  const {ChartManager,sb}=loadChartManager(),f=priceViewportFixture();
  const cm=Object.create(ChartManager.prototype);
  cm.chart=f.chart;cm.widget={symbolInterval:()=>({symbol:'us:INTC.US',interval:'5'})};
  cm._pendingSavedPriceViewport=sb.prepareSavedChartLayout(sb.captureChartLayoutViewport(f.content,f.chart)).priceViewport;
  cm._chartDataReadyNow=()=>true;
  assert.equal(cm._restoreSavedPriceViewport(),false);assert.equal(f.applied.length,0);
});

test('a different study cannot inherit a saved indicator price range',()=>{
  const {ChartManager,sb}=loadChartManager(),f=priceViewportFixture();
  const cm=Object.create(ChartManager.prototype);cm.chart=f.chart;
  cm.widget={symbolInterval:()=>({symbol:'us:AMD.US',interval:'5'})};
  cm._pendingSavedPriceViewport=sb.prepareSavedChartLayout(sb.captureChartLayoutViewport(f.content,f.chart)).priceViewport;
  f.scales[1].getStudies=()=>['different-study'];cm._chartDataReadyNow=()=>true;
  assert.equal(cm._restoreSavedPriceViewport(),true);assert.deepEqual(f.applied,[{index:0,from:620,to:680}]);
});

test('saving automatic scales discards earlier manual bounds',()=>{
  const {sb}=loadChartManager(),f=priceViewportFixture();
  const manual=sb.captureChartLayoutViewport(f.content,f.chart);
  f.scales.forEach(scale=>{scale.isAutoScale=()=>true;});
  const automatic=sb.captureChartLayoutViewport(manual,f.chart);
  assert.equal(JSON.parse(automatic).__chanlun_price_viewport,undefined);
});

test('malformed app price metadata does not invalidate the native study layout',()=>{
  const {sb}=loadChartManager(),f=priceViewportFixture();
  const saved=JSON.parse(sb.captureChartLayoutViewport(f.content,f.chart));
  saved.__chanlun_price_viewport.scales[0].to=null;
  const loaded=sb.prepareSavedChartLayout(JSON.stringify(saved));
  assert.equal(loaded.priceViewport,null);assert.ok(loaded.content.includes('MACD_HTF'));
});

test('legacy normal price axes recover only from explicit saved margins and owners',()=>{
  const {sb}=loadChartManager();
  const axis={sources:['_seriesId'],state:{m_priceRange:{m_minValue:624.8,m_maxValue:674},
    m_isAutoScale:false,m_isLog:false,m_isPercentage:false,m_isIndexedTo100:false,m_isInverted:false,
    m_topMargin:0.1,m_bottomMargin:0.08}};
  const model={charts:[{timeScale:{m_barSpacing:17},panes:[{sources:[{id:'_seriesId',type:'MainSeries',
    state:{symbol:'us:AMD.US',interval:'5'}}],rightAxisesState:[axis]}]}]};
  const parsed=sb.prepareSavedChartLayout(JSON.stringify(model));
  const price=parsed.priceViewport.scales[0];
  assert.ok(Math.abs(price.from-620)<1e-9);assert.ok(Math.abs(price.to-680)<1e-9);
  assert.equal(price.main,true);
  assert.equal(sb.prepareSavedChartLayout(JSON.stringify(model),{symbol:'us:INTC.US',interval:'5'}).priceViewport,null);
  delete axis.state.m_topMargin;
  assert.equal(sb.prepareSavedChartLayout(JSON.stringify(model)).priceViewport,null);
});

test('legacy nonlinear axes without explicit public ranges are not guessed',()=>{
  const {sb}=loadChartManager();
  const model={charts:[{panes:[{sources:[{id:'m',type:'MainSeries',state:{symbol:'us:AMD.US',interval:'5'}}],
    rightAxisesState:[{sources:['m'],state:{m_priceRange:{m_minValue:2,m_maxValue:3},m_isAutoScale:false,
      m_isLog:true,m_isPercentage:false,m_isIndexedTo100:false,m_isInverted:false,m_topMargin:0.1,m_bottomMargin:0.1}}]}]}]};
  assert.equal(sb.prepareSavedChartLayout(JSON.stringify(model)).priceViewport,null);
});

test('saved price bounds settle again when an indexed reference changes after loading',()=>{
  const {ChartManager,sb}=loadChartManager(),f=priceViewportFixture();
  const cm=Object.create(ChartManager.prototype);cm.chart=f.chart;
  cm.widget={symbolInterval:()=>({symbol:'us:AMD.US',interval:'5'})};
  cm._pendingSavedPriceViewport=sb.prepareSavedChartLayout(sb.captureChartLayoutViewport(f.content,f.chart)).priceViewport;
  cm._chartDataReadyNow=()=>true;
  let count=0,current={from:630,to:690};
  f.scales[0].getVisiblePriceRange=()=>current;
  f.scales[0].setVisiblePriceRange=range=>{count++;current=count===1?{from:range.from+1,to:range.to+1}:range;};
  assert.equal(cm._restoreSavedPriceViewport(),true);
  assert.equal(cm._restoreSavedPriceViewport(),true);
  assert.equal(cm._restoreSavedPriceViewport(),false);
  assert.equal(count,2);assert.equal(cm._pendingSavedPriceViewport,null);
});

test('an uncooperative price scale cannot keep restoration running indefinitely',()=>{
  const {ChartManager,sb}=loadChartManager(),f=priceViewportFixture();
  const cm=Object.create(ChartManager.prototype);cm.chart=f.chart;
  cm.widget={symbolInterval:()=>({symbol:'us:AMD.US',interval:'5'})};
  cm._pendingSavedPriceViewport=sb.prepareSavedChartLayout(sb.captureChartLayoutViewport(f.content,f.chart)).priceViewport;
  cm._chartDataReadyNow=()=>true;
  f.scales[0].getVisiblePriceRange=()=>({from:1,to:2});
  for(let i=0;i<3;i++)assert.equal(cm._restoreSavedPriceViewport(),true);
  assert.equal(cm._restoreSavedPriceViewport(),false);
  assert.equal(cm._pendingSavedPriceViewport,null);
});

test('screening URL keeps its layout in memory without overwriting account defaults',()=>{
  const template=fs.readFileSync(path.join(__dirname,'../../../templates/index.html'),'utf8');
  const bootstrap=template.match(/\(function applyUrlSymbolParams\(\) \{[\s\S]*?\n    \}\)\(\);/)[0];
  const settings={chart_layout_type:'four',a_interval_1:'30',a_interval_2:'1D'};
  const sb={URLSearchParams,initial_market:'a',location:{search:'?market=a&code=SH.600088&layout=horizontal-2&intervals=5,1&workspace_layout=1'},
    Utils:{set_local_data(key,value){settings[key]=value;}}};sb.window=sb;
  vm.runInNewContext(bootstrap,sb);
  assert.equal(sb.__chanlunUrlBootstrap.layout,'horizontal-2');
  assert.deepEqual(Array.from(sb.__chanlunUrlBootstrap.intervals),['5','1']);
  assert.equal(settings.chart_layout_type,'four');
  assert.equal(settings.a_interval_1,'30');
  assert.equal(settings.a_interval_2,'1D');
});

test('real save/load adapter writes current zoom and restores workspace studies on the requested symbol',async()=>{
  const {ChartManager,sb}=loadChartManager();
  sb.ChartColors=require('../chart_colors.js');
  const cm=Object.create(ChartManager.prototype);
  cm.id='1';cm.instanceId='chart-manager-1';cm.setupEventListeners=()=>{};
  sb.Utils.get_market=()=> 'a';sb.Utils.get_code=()=> 'SZ.000001';
  sb.location.search='?workspace_layout=1';sb.__chanlunUrlBootstrap={intervals:['5']};
  let access;
  sb.addEventListener=()=>{};sb.TradingView.widget=function(options){access=options.studies_access;return {};};
  let saved;
  sb.fetch=async(url,options={})=>{
    if(String(url).startsWith('/tv/1.1/drawings?'))return {ok:true,json:async()=>({status:'ok',data:{entries:[],complete:true}})};
    if(options.method==='POST'){
      saved=new URLSearchParams(options.body).get('content');
      return {ok:true,json:async()=>({status:'ok',id:12})};
    }
    return {ok:true,json:async()=>({status:'ok',data:{content:saved}})};
  };
  cm.init();cm.chart={getTimeScale:()=>({barSpacing:()=>17,rightOffset:()=>-60})};
  assert.equal(access,undefined,'指标菜单沿用图表库完整目录');
  const content=JSON.stringify({charts:[{timeScale:{m_barSpacing:6,m_rightOffset:10},panes:[{sources:[
    {type:'MainSeries',state:{symbol:'a:SH.600000',interval:'30'}},{type:'Study',state:{inputs:{id:'MACD_HTF'}}}
  ]}]}]});
  assert.equal(await cm.save_load_adapter.saveChart({name:'saved',symbol:'SH.600000',resolution:'30',content}),12);
  assert.equal(JSON.parse(saved).charts[0].timeScale.m_rightOffset,-60);
  assert.equal(JSON.parse(saved).charts[0].timeScale.m_barSpacing,17);
  const legacy=JSON.parse(saved);
  legacy.charts[0].panes.push({mainSourceId:'old',sources:[{id:'old',type:'Study',metaInfo:{id:'CustomIndicatorsKDJ@tv-basicstudies-1'}}]});
  saved=JSON.stringify(legacy);
  const restored=JSON.parse(JSON.parse(await cm.save_load_adapter.getChartContent(12)).content);
  assert.equal(restored.charts[0].panes.length,2);
  assert.equal(restored.charts[0].panes[1].sources[0].metaInfo.id,'CustomIndicatorsKDJ@tv-basicstudies-1');
  assert.equal(JSON.parse(saved).charts[0].panes.length,2);
  assert.equal(restored.charts[0].panes[0].sources[0].state.symbol,'a:SZ.000001');
  assert.equal(restored.charts[0].panes[0].sources[0].state.interval,'5');
  assert.equal(restored.charts[0].panes[0].sources[1].state.inputs.id,'MACD_HTF');
  for(const content of [legacy,JSON.stringify(legacy)]){
    saved=JSON.stringify({name:'自选布局',content});
    const record=JSON.parse(await cm.save_load_adapter.getChartContent(12));
    assert.equal(record.name,'自选布局');
    assert.equal(JSON.parse(record.content).charts[0].panes[1].sources[0].metaInfo.id,'CustomIndicatorsKDJ@tv-basicstudies-1');
  }
  assert.equal(cm._hasSavedViewport,true);
  assert.equal(cm._loadingSavedLayout,false);
});

test('phone chart layout clients are independent while drawing clients remain shared', async () => {
  const {ChartManager,sb}=loadChartManager();
  const cm=Object.create(ChartManager.prototype);
  cm.id='1';cm.instanceId='chart-manager-1';cm.setupEventListeners=()=>{};
  sb.Utils.get_market=()=> 'a';sb.Utils.get_code=()=> 'SZ.000001';
  sb.WorkspaceDevice={layoutClient:client=>client+'_phone'};
  sb.addEventListener=()=>{};
  let widgetOptions;sb.TradingView.widget=function(options){widgetOptions=options;return {};};
  const requests=[];
  sb.fetch=async(url,options={})=>{
    requests.push({url:String(url),options});
    return {ok:true,json:async()=>({status:'ok',id:12,data:{entries:[],complete:true}})};
  };
  cm.init();
  await cm.save_load_adapter.saveChart({name:'Phone',symbol:'SZ.000001',resolution:'5',content:'{"charts":[]}'});
  assert.equal(widgetOptions.client_id,'chanlun_pro_a_1_phone');
  const native=requests.find(r=>r.options.method==='POST');
  assert.equal(new URL(native.url,'http://local').searchParams.get('client'),'chanlun_pro_a_1_phone');
  const manifest=requests.find(r=>r.url.startsWith('/tv/1.1/drawings?'));
  assert.equal(new URL(manifest.url,'http://local').searchParams.get('client'),'chanlun_pro_a_1');
});

test('MA 图例样式随图表版本加载，每个周期名都对应自身的数值', () => {
  const {cm, sb} = savedLayoutManager();
  const {library_path, custom_css_url} = cm.widget.options;
  const url = new URL(custom_css_url, new URL(library_path, 'https://chart.test/app/'));
  assert.equal(url.pathname + url.search, '/app/static/css/chart_legend.css?asset=test');
  const rules = fs.readFileSync(path.join(__dirname, '../../css/chart_legend.css'), 'utf8').split('}');
  sb.ChartColors = require('../chart_colors.js');
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../tv_indicators/chart_idx_ma.js'), 'utf8'), sb);
  const {plots, styles} = sb.TvIdxMA.idx({}).metainfo;
  for (const {id} of plots) {
    const title = styles[id].title;
    const rule = rules.find(r => r.includes(`[data-test-id-value-title="${title}"]`) && r.includes('::before'));
    assert.ok(rule?.includes(`content: "${title}\\00a0"`), title);
  }
});

test('existing and newly added MACD indicators correct their old histogram colors once',()=>{
  const {ChartManager,sb}=loadChartManager(),writes=[];
  sb.ChartColors=require('../chart_colors.js');
  const values={palettes:{palette_0:{colors:Object.fromEntries(['#22AB94','#ACE5DC','#FCCBCD','#FF5252'].map((color,i)=>[i,{color}]))}}};
  const chart={getAllStudies:()=>[{id:'macd',name:'MACD'},{id:'rsi',name:'RSI'}],getStudyById:id=>{
    assert.equal(id,'macd');return {getStyleValues:()=>values,applyOverrides:overrides=>{
      writes.push(overrides);Object.values(overrides).forEach((color,i)=>{values.palettes.palette_0.colors[i].color=color;});
    }};
  }};
  const cm=Object.create(ChartManager.prototype);cm.widget={activeChart:()=>chart};
  cm.applyStudyColors('rsi');assert.equal(writes.length,0);
  cm.applyStudyColors('macd');cm.applyStudyColors();assert.equal(writes.length,1);
  assert.deepEqual(Object.values(writes[0]),sb.ChartColors.histogram);
});

test('浏览器恢复的 MA 旧默认色按周期更新，保留用户改色', () => {
  const {ChartManager, sb} = loadChartManager();
  sb.ChartColors = require('../chart_colors.js');
  const styles = {plot_ma5:{color:'rgb(255, 165, 0)'}, plot_ma10:{color:'#123456'}};
  const writes = [];
  const cm = Object.create(ChartManager.prototype);
  cm.chart = {getAllStudies:()=>[{id:'ma',name:'MA均线'}], getStudyById:()=>({
    getStyleValues:()=>({styles}),
    applyOverrides(changes) { writes.push(changes); styles.plot_ma5.color = changes['MA5.color']; },
  })};
  cm.applyStudyColors('ma');
  cm.applyStudyColors();
  assert.deepEqual(writes, [{'MA5.color':sb.ChartColors.maColors[5]}]);
});

test('phone density applies only display overrides and desktop layouts keep their own density',()=>{
  const {ChartManager,sb}=loadChartManager(),changes=[];
  const cm=Object.create(ChartManager.prototype);
  cm.widget={activeChart:()=>({applyOverrides:options=>changes.push(options)})};
  sb.WorkspaceDevice={isPhone:true};cm.applyDeviceDensity();
  assert.deepEqual(Object.keys(changes[0]).sort(),['paneProperties.legendProperties.showStudyArguments','scalesProperties.fontSize']);
  assert.equal(changes[0]['scalesProperties.fontSize'],10);
  assert.equal(changes[0]['paneProperties.legendProperties.showStudyArguments'],false);
  sb.WorkspaceDevice.isPhone=false;cm.applyDeviceDensity();assert.equal(changes.length,1);
});

test('lowest-center page preserves studies restored from a saved chart layout', async () => {
  const { ChartManager, sb } = loadChartManager();
  const cm = makeManager(ChartManager, null);
  sb.document.body = {dataset: {chartFocus: 'lowest-center'}};
  const studies = [{id: 'saved-macd', name: 'MACD_HTF'},
    {id: 'saved-rsi', name: 'Relative Strength Index'}];
  let removals = 0;
  let additions = 0;
  cm.chart = {
    getAllStudies: () => studies,
    removeEntity: async () => { removals++; },
    createStudy: async () => { additions++; },
  };

  assert.deepEqual(Array.from(await cm.ensureRequestedDefaultStudies()), []);
  assert.deepEqual(studies.map(study => study.name), ['MACD_HTF', 'Relative Strength Index']);
  assert.equal(removals, 0);
  assert.equal(additions, 0);
});

test('ensureRequestedDefaultStudies 复用已有 MACD_HTF，不重复创建', async () => {
  const { ChartManager, sb } = loadChartManager();
  const cm = makeManager(ChartManager, null);
  let createCalls = 0;
  sb.location.search = '?default_study=MACD_HTF';
  cm.chart = {
    getAllStudies: () => [{ id: 'existing-macd', name: 'MACD_HTF' }],
    createStudy: async () => { createCalls++; return 'unexpected'; },
  };

  const ids = await cm.ensureRequestedDefaultStudies();

  assert.deepEqual(Array.from(ids), ['existing-macd']);
  assert.equal(createCalls, 0);
  assert.equal(cm.macdStudyId, 'existing-macd');
});

test('ensureRequestedDefaultStudies 缺失时只创建一次并共享初始化 Promise', async () => {
  const { ChartManager, sb } = loadChartManager();
  const cm = makeManager(ChartManager, null);
  const calls = [];
  sb.location.search = '?default_study=MACD_HTF';
  cm.chart = {
    getAllStudies: () => [],
    createStudy: async (...args) => { calls.push(args); return 'created-macd'; },
  };

  const first = cm.ensureRequestedDefaultStudies();
  const second = cm.ensureRequestedDefaultStudies();
  assert.equal(first, second, '同一实例只运行一轮默认指标初始化');
  assert.deepEqual(Array.from(await first), ['created-macd']);
  assert.deepEqual(calls, [['MACD_HTF', false, false]]);
  assert.equal(cm.macdStudyId, 'created-macd');
});

test('ensureRequestedDefaultStudies 创建失败后允许下一次 data-ready 重试', async () => {
  const { ChartManager, sb } = loadChartManager();
  const cm = makeManager(ChartManager, null);
  let calls = 0;
  let warnings = 0;
  sb.location.search = '?default_study=MACD_HTF';
  sb.console = { ...console, warn: () => { warnings++; } };
  cm.chart = {
    getAllStudies: () => [],
    createStudy: async () => {
      calls++;
      if (calls === 1) throw new Error('study unavailable');
      return 'retry-created-macd';
    },
  };

  assert.deepEqual(Array.from(await cm.ensureRequestedDefaultStudies()), []);
  assert.deepEqual(Array.from(await cm.ensureRequestedDefaultStudies()), ['retry-created-macd']);
  assert.equal(calls, 2);
  assert.equal(warnings, 1);
});

test('两张图的 MACD_HTF pending guard 按实例隔离', async () => {
  const { ChartManager } = loadChartManager();
  const first = makeManager(ChartManager, null);
  const second = makeManager(ChartManager, null);
  let finishFirst;
  const calls = [];
  first.chart = {
    getAllStudies: () => [],
    createStudy: () => new Promise((resolve) => {
      calls.push('first');
      finishFirst = resolve;
    }),
  };
  second.chart = {
    getAllStudies: () => [],
    createStudy: async () => { calls.push('second'); return 'second-macd'; },
  };

  const pendingFirst = first.ensureRequestedDefaultStudies();
  assert.deepEqual(Array.from(await second.ensureRequestedDefaultStudies()), ['second-macd']);
  assert.deepEqual(calls, ['first', 'second']);
  finishFirst('first-macd');
  assert.deepEqual(Array.from(await pendingFirst), ['first-macd']);
});

test('chart-ready 接线会触发默认指标初始化但不阻塞后续流程', () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'charts.js'), 'utf8');
  assert.match(
    source,
    /this\.chart\s*=\s*this\.widget\.activeChart\(\);[\s\S]*this\.restoreInitialChartState\(\)\.catch\(/,
  );
});

test('_getViewLatestSec: 直接命中键 → 末根秒数(ms 归一)', () => {
  const { ChartManager } = loadChartManager();
  const map = new Map();
  map.set('a:sh.0000015', { bars: [{ time: 1000000 }, { time: 1300000 }] });
  const cm = makeManager(ChartManager, null, map);
  assert.equal(cm._getViewLatestSec('a:sh.0000015', '5'), 1300);
});

test('_getViewLatestSec: M-1 前缀回退(写键无 market 前缀, 读键带前缀)', () => {
  const { ChartManager } = loadChartManager();
  const map = new Map();
  // 轮询用 ticker 写键(此处模拟成无前缀), SSE 读键带 "a:" 前缀 → 须剥前缀回退命中
  map.set('sh.0000015', { bars: [{ time: 2000000 }, { time: 2300000 }] });
  const cm = makeManager(ChartManager, null, map);
  assert.equal(cm._getViewLatestSec('a:sh.0000015', '5'), 2300);
});

test('_getViewLatestSec: 无命中 → null(安全退化)', () => {
  const { ChartManager } = loadChartManager();
  const cm = makeManager(ChartManager, null, new Map());
  assert.equal(cm._getViewLatestSec('a:none5', '5'), null);
});

test('_maybeWidenDefaultView: 旧视窗完全落在已加载历史外时回到最新行情', () => {
  const { ChartManager, sb } = loadChartManager();
  const latest = 1_784_691_000;
  const earliest = latest - 86_400;
  const bars = [
    { time: earliest * 1000 },
    { time: latest * 1000 },
  ];
  const map = new Map([['a:sh.5131005', { bars }]]);
  const cm = makeManager(ChartManager, null, map);
  const applied = [];
  cm._viewSetFor = null;
  cm.widget = {
    symbolInterval: () => ({ symbol: 'a:SH.513100', interval: '5' }),
  };
  cm.chart = {
    getVisibleRange: () => ({
      from: earliest - 31 * 86_400,
      to: earliest - 30 * 86_400,
    }),
    setVisibleRange: (range) => { applied.push(range); },
  };
  sb.setTimeout = (callback) => { callback(); return 0; };

  cm._maybeWidenDefaultView();

  assert.equal(applied.length, 1);
  assert.deepEqual(applied[0], { from: earliest, to: latest });
});

test('_maybeWidenDefaultView: 5 分钟正式走势、30 分钟与日线使用扩展跨度', () => {
  const { ChartManager, sb } = loadChartManager();
  const latest = 1_784_691_000;
  const day = 86_400;
  sb.setTimeout = (callback) => { callback(); return 0; };

  for (const { symbol = 'a:SH.513100', interval, spanDays, visibleDays = 10, offsetDays = 0 } of [
    { interval: '5', spanDays: 90 },
    { interval: '30', spanDays: 90 },
    { interval: '1D', spanDays: 800 },
    { symbol: 'US:QQQ.US', interval: '30', spanDays: 730, visibleDays: 600, offsetDays: 5 },
    { symbol: 'us:QQQ.US', interval: '1D', spanDays: 2190, visibleDays: 1800 },
    { symbol: 'us:QQQ.US', interval: 'D', spanDays: 2190 },
  ]) {
    const resultKey = symbol.toLowerCase() + interval.toLowerCase();
    const bars = [
      { time: (latest - 2_000 * day) * 1000 },
      { time: latest * 1000 },
    ];
    const cm = makeManager(
      ChartManager,
      null,
      new Map([[resultKey, { bars }]]),
    );
    const applied = [];
    cm._viewSetFor = null;
    cm.widget = {
      symbolInterval: () => ({ symbol, interval }),
    };
    cm.chart = {
      getVisibleRange: () => ({
        from: latest - (visibleDays + offsetDays) * day,
        to: latest - offsetDays * day,
      }),
      setVisibleRange: (range) => { applied.push(range); },
    };

    cm._maybeWidenDefaultView();
    cm._maybeWidenDefaultView();

    assert.deepEqual(applied, [{ from: latest - spanDays * day, to: latest }]);
  }
});

test('_maybeWidenDefaultView: 选股嵌入图的 1m 展示全部已加载数据且独立图仍保持两日', () => {
  const { ChartManager, sb } = loadChartManager();
  const latest = 1_784_691_000;
  const day = 86_400;
  const symbol = 'a:SH.513100';
  const bars = [
    { time: (latest - 30 * day) * 1000 },
    { time: latest * 1000 },
  ];
  sb.setTimeout = (callback) => { callback(); return 0; };

  for (const { focused, expectedRange } of [
    {
      focused: true,
      expectedRange: { from: latest - 30 * day, to: latest },
    },
    {
      focused: false,
      expectedRange: { from: latest - 2 * day, to: latest },
    },
  ]) {
    sb.document.body = {dataset: focused ? {chartFocus: 'lowest-center'} : {}};
    const cm = makeManager(
      ChartManager,
      null,
      new Map([[`${symbol.toLowerCase()}1`, { bars }]]),
    );
    const applied = [];
    cm._viewSetFor = null;
    cm.widget = {
      symbolInterval: () => ({ symbol, interval: '1' }),
    };
    cm.chart = {
      getVisibleRange: () => ({ from: latest - day, to: latest }),
      setVisibleRange: (range) => { applied.push(range); },
    };

    cm._maybeWidenDefaultView();

    assert.deepEqual(applied, [expectedRange]);
  }
});



test('_maybeWidenDefaultView: TradingView 切标的瞬态拒绝会被消费并重试', async () => {
  const { ChartManager, sb } = loadChartManager();
  const latest = 1_784_691_000;
  const earliest = latest - 120 * 86_400;
  const symbol = 'a:SH.600203';
  const callbacks = [];
  const applied = [];
  let attempts = 0;
  sb.setTimeout = (callback) => {
    callbacks.push(callback);
    return callbacks.length;
  };
  const cm = makeManager(
    ChartManager,
    null,
    new Map([[`${symbol.toLowerCase()}5`, {
      bars: [{ time: earliest * 1000 }, { time: latest * 1000 }],
    }]]),
  );
  cm._dataContextGeneration = 7;
  cm._viewSetFor = null;
  cm._viewSetGeneration = null;
  cm.widget = {
    symbolInterval: () => ({ symbol, interval: '5' }),
  };
  cm.chart = {
    getVisibleRange: () => ({ from: latest - 86_400, to: latest }),
    setVisibleRange: (range) => {
      attempts += 1;
      applied.push(range);
      return attempts === 1
        ? Promise.reject(new Error('Value is null'))
        : Promise.resolve();
    },
  };

  cm._maybeWidenDefaultView();
  callbacks.shift()();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(callbacks.length, 1, '拒绝后应安排一次有界重试');
  callbacks.shift()();
  assert.equal(callbacks.length, 1, '重试先重新核对最新图表上下文');
  callbacks.shift()();
  await new Promise((resolve) => setImmediate(resolve));

  assert.equal(attempts, 2);
  assert.deepEqual(applied[0], applied[1]);
  assert.equal(cm._viewSetFor, `${symbol}|5`);
  assert.equal(cm._viewSetGeneration, 7);
});







test('_doReset: 首次 → 调 resetCache+resetData, 记账 backoff=0', () => {
  const { ChartManager, sb } = loadChartManager();
  const { widget, calls } = spyWidget();
  const cm = makeManager(ChartManager, widget);
  sb._setNowSec(10000);
  const did = cm._doReset('k', 'reconnect', 5000);
  assert.equal(did, true);
  assert.equal(calls.resetCache, 1, 'resetCache 先调(契约)');
  assert.equal(calls.resetData, 1);
  assert.equal(cm._resetState['k'].backoffLevel, 0);
  assert.equal(cm._resetState['k'].lastResetSec, 10000);
});

test('_doReset: 防抖窗口内第二次 → 拒绝, 不再调 resetData(G4)', () => {
  const { ChartManager, sb } = loadChartManager();
  const { widget, calls } = spyWidget();
  const cm = makeManager(ChartManager, widget);
  sb._setNowSec(10000);
  cm._doReset('k', 'gap-detect', 5000);          // 首次 reset
  sb._setNowSec(10010);                          // +10s, < 30s 防抖
  const did = cm._doReset('k', 'gap-detect', 5000);
  assert.equal(did, false);
  assert.equal(calls.resetData, 1, '防抖期内不重复 reset');
});

test('_doReset: 防抖过 + 画布没前进(无效) → 退避 +1(M-2)', () => {
  const { ChartManager, sb } = loadChartManager();
  const { widget, calls } = spyWidget();
  const cm = makeManager(ChartManager, widget);
  sb._setNowSec(10000);
  cm._doReset('k', 'watchdog', 5000);            // 首次, backoff=0, view=5000
  sb._setNowSec(10031);                          // +31s > 30s 放行
  cm._doReset('k', 'watchdog', 5000);            // view 仍 5000(没前进) → 上次无效
  assert.equal(calls.resetData, 2);
  assert.equal(cm._resetState['k'].backoffLevel, 1, '无效 reset → 退避 +1');
});

test('_doReset: 退避放大间隔 → 被拒不消耗退避(M-2 关键)', () => {
  const { ChartManager, sb } = loadChartManager();
  const { widget, calls } = spyWidget();
  const cm = makeManager(ChartManager, widget);
  sb._setNowSec(10000);
  cm._doReset('k', 'watchdog', 5000);   // reset#1 退避机制=0
  sb._setNowSec(10031);
  cm._doReset('k', 'watchdog', 5000);   // reset#2 无效→backoff=1, 间隔变 60s
  assert.equal(cm._resetState['k'].backoffLevel, 1);
  sb._setNowSec(10061);                 // 距 reset#2 仅 30s < 60s → 被拒
  const did = cm._doReset('k', 'watchdog', 5000);
  assert.equal(did, false);
  assert.equal(calls.resetData, 2, '退避间隔内被拒');
  assert.equal(cm._resetState['k'].backoffLevel, 1, '被拒不抬退避(仍 1)');
});

test('_doReset: 画布前进(上次生效) → 退避归零', () => {
  const { ChartManager, sb } = loadChartManager();
  const { widget } = spyWidget();
  const cm = makeManager(ChartManager, widget);
  sb._setNowSec(10000);
  cm._doReset('k', 'watchdog', 5000);   // 退避间隔为零。
  sb._setNowSec(10031);
  cm._doReset('k', 'watchdog', 5000);   // 无效 → backoff=1
  sb._setNowSec(10100);                 // > 60s 放行
  cm._doReset('k', 'watchdog', 6000);   // view 6000>5000 前进 → 上次生效
  assert.equal(cm._resetState['k'].backoffLevel, 0, '画布前进 → 退避归零');
});

test('_doReset: widget 缺少现行 resetCache 契约时拒绝 reset', () => {
  const { ChartManager, sb } = loadChartManager();
  let resetDataCalls = 0;
  const widget = { activeChart: () => ({ resetData: () => { resetDataCalls++; } }) };
  const cm = makeManager(ChartManager, widget);
  sb._setNowSec(10000);
  const did = cm._doReset('k', 'reconnect', 5000);
  assert.equal(did, false);
  assert.equal(resetDataCalls, 0, '契约不完整时不得执行 resetData');
});

test('_doReset: 无 activeChart → 不 reset 且不污染记账', () => {
  const { ChartManager, sb } = loadChartManager();
  const widget = { resetCache: () => {}, activeChart: () => null };
  const cm = makeManager(ChartManager, widget);
  sb._setNowSec(10000);
  const did = cm._doReset('k', 'reconnect', 5000);
  assert.equal(did, false);
  assert.equal(cm._resetState['k'], undefined, '未 reset 不应写记账');
});

// ── onmessage 编排：真实 _openSseStream 注册的 'chanlun' 回调驱动 ──────────
// resKey = 'a:SH.000001'(→'a:sh.000001') + '5' = 'a:sh.0000015'
const RES_KEY = 'a:sh.0000015';

function openStream(cm, sb) {
  cm._sse = null; cm._sseGotData = false; cm._sseHealthTimer = null; cm._sseFallbackInterval = null;
  cm.widget.symbolInterval = () => ({ symbol: 'a:SH.000001', interval: '5' });
  const applyCalls = [], feedCalls = [];
  cm.udf_datafeed._historyProvider.applyChanlunUpdate = (data) => { applyCalls.push(data); };
  cm.udf_datafeed.feedRealtimeBar = (...args) => { feedCalls.push(args); };
  cm._openSseStream();
  const es = sb.__lastES;
  const fire = (obj) => es._listeners['chanlun']({ data: JSON.stringify(obj) });
  return { es, fire, applyCalls, feedCalls };
}

test('standalone and inaccessible-parent charts retain the original transport and legacy close endpoint', () => {
  for (const parent of [null, { get location() { throw new Error('cross-origin parent'); } }]) {
    const { ChartManager, sb } = loadChartManager();
    sb.location.origin = 'http://localhost:9900';
    sb.parent = parent;
    const cm = makeManager(ChartManager, {
      symbolInterval: () => ({ symbol: 'a:SZ.301004', interval: '30' }),
    });
    cm._sseChannelId = 'standalone-test';
    cm._openSseStream();
    assert.ok(sb.__lastES.url.startsWith('/tv/stream?'));
    const id = cm._sseConnectionId;
    const closes = [];
    cm._notifySseStreamClosed = value => closes.push(value);
    cm._closeSseStream();
    assert.deepEqual(closes, [id]);
  }
});

test('a post-startup outage re-arms one fallback and only valid data can end it', () => {
  const {ChartManager,sb}=loadChartManager();
  const {widget}=spyWidget();
  const cm=makeManager(ChartManager,widget,new Map([[RES_KEY,{bars:[{time:1000000}]}]]));
  const timers=[],intervals=[];
  sb.setTimeout=(cb,ms)=>{timers.push({cb,ms});return timers.length;};
  sb.setInterval=(cb,ms)=>{intervals.push({cb,ms});return intervals.length;};
  let pulses=0;
  cm.udf_datafeed._dataPulseProvider={_updateData(){pulses++;}};
  const {es,fire,applyCalls}=openStream(cm,sb);
  const data={s:'ok',t:[700,1000],c:[10,11]};
  fire(data);
  timers[0].cb();
  assert.equal(intervals.length,0);
  es.onerror();es.onerror();
  assert.equal(timers.length,2);
  assert.equal(timers[1].ms,12000);
  timers[1].cb();
  assert.equal(intervals[0].ms,6000);
  fire({s:'error'});fire({s:'ok',t:[],c:[]});fire({s:'ok',t:[1000],c:[]});
  assert.equal(applyCalls.length,1);
  sb.navigator.onLine=false;intervals[0].cb();assert.equal(pulses,0);
  sb.navigator.onLine=true;intervals[0].cb();assert.equal(pulses,1);
  fire(data);intervals[0].cb();
  assert.equal(pulses,1,'a cleared but queued timer cannot issue another request');
  assert.equal(applyCalls.length,2);
  es.onerror();cm._disposed=true;timers.at(-1).cb();cm._openSseStream();
  assert.equal(intervals.length,1);
  assert.equal(cm._sse,null);
});

test('an EventSource constructor failure falls back without a dangling stream',()=>{
  const {ChartManager,sb}=loadChartManager();
  const cm=makeManager(ChartManager,{symbolInterval:()=>({symbol:'a:SH.000001',interval:'5'})},new Map());
  sb.EventSource=function(){throw Error('offline');};
  sb.console={...console,warn(){}};
  let timer;
  sb.setInterval=cb=>{timer=cb;return 15;};
  let pulses=0;
  cm.udf_datafeed._dataPulseProvider={_updateData(){pulses++;}};
  cm._openSseStream();timer();
  assert.equal(pulses,1);
  cm._closeSseStream();timer();
  assert.equal(pulses,1);
});

test('hidden page releases its SSE and fallback timers without clearing valid chart evidence', () => {
  const { ChartManager, sb } = loadChartManager();
  const { widget, calls } = spyWidget();
  const map = new Map([[RES_KEY, { bars: [{ time: 1000000 }] }]]);
  const cm = makeManager(ChartManager, widget, map);
  const snapshot = { render_revision: 'already-validated' };
  cm._strictStructureSnapshot = snapshot;
  const { es, fire, applyCalls } = openStream(cm, sb);
  let closes = 0;
  es.close = () => { closes += 1; };
  const cleared = [];
  sb.clearTimeout = id => cleared.push(['timeout', id]);
  sb.clearInterval = id => cleared.push(['interval', id]);
  cm._sseHealthTimer = 91;
  cm._sseFallbackInterval = 92;

  sb.document.visibilityState = 'hidden';
  cm._handlePageVisibilityChange();
  assert.equal(closes, 1);
  assert.equal(cm._sse, null);
  assert.deepEqual(cleared, [['timeout', 91], ['interval', 92]]);
  assert.equal(cm._strictStructureSnapshot, snapshot);
  assert.equal(cm.udf_datafeed._historyProvider.bars_result, map);
  assert.equal(calls.resetData, 0);
  assert.equal(cm._needResetOnNextData, false);
  // 已关闭流中的已排队回调不得虚构网络中断或在可见性/上下文变化后传递旧数据。
  es.onerror();
  fire({ s: 'ok', t: [700, 1000], c: [1, 1] });
  assert.equal(cm._disconnectedSinceMs, null);
  assert.equal(applyCalls.length, 0);
});

test('hidden startup cannot reopen SSE or fast fallback', () => {
  const { ChartManager, sb } = loadChartManager();
  sb.document.visibilityState = 'hidden';

  const cm = makeManager(ChartManager, {
    symbolInterval: () => ({ symbol: 'a:SH.000001', interval: '5' }),
  }, new Map());
  let intervals = 0;
  sb.setInterval = () => { intervals += 1; return 99; };
  cm.udf_datafeed._dataPulseProvider = { _updateData() {} };

  cm._openSseStream(); // 包括隐藏时的页面显示/在线进入路径。
  cm._startSseFallback();
  assert.equal(sb.__lastES, undefined);
  assert.equal(intervals, 0);
  sb.document.visibilityState = 'visible';
  cm._handlePageVisibilityChange();
  assert.ok(sb.__lastES);
  const firstStream = sb.__lastES;
  firstStream.readyState = 0;
  cm._handlePageVisibilityChange();
  assert.equal(sb.__lastES, firstStream, 'a connecting stream must not be restarted');
});

for (const scenario of [
  { name: 'unchanged close', t: [700, 1000], full: true, resets: 0, replay: undefined },
  { name: 'small authoritative gap', t: [1000, 1300, 1600], full: true, resets: 0, replay: 1000 },
  { name: 'gap without a complete replay', t: [1000, 1300, 1600], full: false, resets: 1 },
]) {
  test(`visible page reconnects and handles the actual first frame: ${scenario.name}`, () => {
    const { ChartManager, sb } = loadChartManager();
    const { widget, calls } = spyWidget();
    const cm = makeManager(ChartManager, widget, new Map([[RES_KEY, { bars: [{ time: 1000000 }] }]]));
    const { es, applyCalls, feedCalls } = openStream(cm, sb);
    sb.document.visibilityState = 'hidden';
    cm._handlePageVisibilityChange();
    sb._setNowSec(10000); // 一个长期隐藏的时段本身并不能证明是断开的。
    sb.document.visibilityState = 'visible';
    cm._handlePageVisibilityChange();
    const resumed = sb.__lastES;
    assert.notEqual(resumed, es);
    assert.equal(calls.resetData, 0, 'visibility alone must not clear the chart');
    assert.equal(cm._needResetOnNextData, false);
    const t = scenario.t;
    resumed._listeners.chanlun({ data: JSON.stringify({
      s: 'ok', bar_time_label: 'start', full_snapshot: scenario.full, t,
      o: t.map(() => 1), h: t.map(() => 1), l: t.map(() => 1),
      c: t.map(() => 1), v: t.map(() => 1),
    }) });
    assert.equal(calls.resetData, scenario.resets);
    assert.equal(applyCalls.length, scenario.resets ? 0 : 1);
    if (!scenario.resets) assert.equal(feedCalls[0][3], scenario.replay);
  });
}

test('SSE-disabled visible pages retain polling refresh and hidden pages do not reset', () => {
  const { ChartManager, sb } = loadChartManager();
  sb.__CHANLUN_SSE_ENABLED = false;
  const { widget, calls } = spyWidget();
  const cm = makeManager(ChartManager, widget, new Map());
  sb.document.visibilityState = 'hidden';
  cm._handlePageVisibilityChange();
  assert.equal(calls.resetData, 0);
  sb.document.visibilityState = 'visible';
  cm._handlePageVisibilityChange();
  assert.equal(calls.resetData, 1);
  assert.equal(sb.__lastES, undefined);
});

test('queued fallback tick stops on hidden visibility without issuing another history pulse', () => {
  const { ChartManager, sb } = loadChartManager();
  const cm = makeManager(ChartManager, {}, new Map());
  let callback;
  let pulses = 0;
  let clears = 0;
  sb.setInterval = cb => { callback = cb; return 91; };
  sb.clearInterval = () => { clears += 1; };
  cm.udf_datafeed._dataPulseProvider = { _updateData() { pulses += 1; } };
  sb.document.visibilityState = 'visible';
  cm._startSseFallback();
  sb.document.visibilityState = 'hidden';
  callback();
  assert.equal(pulses, 0);
  assert.equal(clears, 1);
  assert.equal(cm._sseFallbackInterval, null);
});

test('disposed pages cannot resume SSE on visibility', () => {
  const { ChartManager, sb } = loadChartManager();
  sb.document.visibilityState = 'visible';

  const cm = makeManager(ChartManager, {
    symbolInterval: () => ({ symbol: 'a:SH.000001', interval: '5' }),
  }, new Map());
  cm._disposed = true;
  cm._handlePageVisibilityChange();
  assert.equal(sb.__lastES, undefined);
});

test('onmessage: 正常帧(无断网/无 gap) → 走 apply+feed, 不 reset', () => {
  const { ChartManager, sb } = loadChartManager();
  const { widget, calls } = spyWidget();
  const map = new Map(); map.set(RES_KEY, { bars: [{ time: 1000000 }] }); // 画布末根=1000s
  const cm = makeManager(ChartManager, widget, map);
  sb._setNowSec(10000);
  const { fire, applyCalls, feedCalls } = openStream(cm, sb);
  fire({ s: 'ok', t: [700, 1000], c: [1, 1] }); // 领先 0/1 根
  assert.equal(calls.resetData, 0, '无 gap 不 reset');
  assert.equal(applyCalls.length, 1, '走 applyChanlunUpdate');
  assert.equal(feedCalls.length, 1, '走 feedRealtimeBar');
});

test('onmessage: reconnect-flag 置位 → 首帧无条件 reset 并 return(不走 apply)', () => {
  const { ChartManager, sb } = loadChartManager();
  const { widget, calls } = spyWidget();
  const map = new Map(); map.set(RES_KEY, { bars: [{ time: 1000000 }] });
  const cm = makeManager(ChartManager, widget, map);
  sb._setNowSec(10000);
  const { fire, applyCalls } = openStream(cm, sb);
  cm._needResetOnNextData = true;
  fire({ s: 'ok', t: [1000, 1300, 1600], c: [1, 1, 1] });
  assert.equal(calls.resetData, 1, 'reconnect → reset');
  assert.equal(cm._needResetOnNextData, false, 'flag 被消费');
  assert.equal(applyCalls.length, 0, 'reconnect 帧 return, 不走增量');
});

test('onmessage: 断流 ≥30s → 置 flag → reset(M-3 真断档)', () => {
  const { ChartManager, sb } = loadChartManager();
  const { widget, calls } = spyWidget();
  const map = new Map(); map.set(RES_KEY, { bars: [{ time: 1000000 }] });
  const cm = makeManager(ChartManager, widget, map);
  sb._setNowSec(10000);
  const { fire } = openStream(cm, sb);
  cm._disconnectedSinceMs = 10000 * 1000 - 35000; // 断开 35s
  fire({ s: 'ok', t: [1000, 1300], c: [1, 1] });
  assert.equal(calls.resetData, 1, '断流≥30s 视为真断档 → reset');
  assert.equal(cm._disconnectedSinceMs, null, '断流时刻已消费清空');
});

test('onmessage: 瞬断 <30s → 不置 flag → 不 reset(M-3 防弱网闪)', () => {
  const { ChartManager, sb } = loadChartManager();
  const { widget, calls } = spyWidget();
  const map = new Map(); map.set(RES_KEY, { bars: [{ time: 1000000 }] });
  const cm = makeManager(ChartManager, widget, map);
  sb._setNowSec(10000);
  const { fire, applyCalls } = openStream(cm, sb);
  cm._disconnectedSinceMs = 10000 * 1000 - 5000; // 断开仅 5s
  fire({ s: 'ok', t: [700, 1000], c: [1, 1] });   // 无 gap
  assert.equal(calls.resetData, 0, '瞬断不 reset');
  assert.equal(applyCalls.length, 1, '正常走增量');
  assert.equal(cm._disconnectedSinceMs, null, '断流时刻仍被清空');
});

test('onmessage: 断档帧(SSE 领先多根) → gap-detect reset', () => {
  const { ChartManager, sb } = loadChartManager();
  const { widget, calls } = spyWidget();
  const map = new Map(); map.set(RES_KEY, { bars: [{ time: 1000000 }] }); // 画布停在 1000s
  const cm = makeManager(ChartManager, widget, map);
  sb._setNowSec(10000);
  const { fire, applyCalls } = openStream(cm, sb);
  const t = []; for (let i = 0; i <= 10; i++) t.push(1000 + i * 300); // 1000→4000, 缺 9 根
  fire({ s: 'ok', t, c: t.map(() => 1) });
  assert.equal(calls.resetData, 1, 'gap 断档 → reset');
  assert.equal(applyCalls.length, 0, 'gap 帧 return');
});

test('onmessage: authoritative SSE snapshot replays a small gap without reset', () => {
  const { ChartManager, sb } = loadChartManager();
  const { widget, calls } = spyWidget();
  const map = new Map(); map.set(RES_KEY, { bars: [{ time: 1000000 }] });
  const cm = makeManager(ChartManager, widget, map);
  sb._setNowSec(10000);
  const { fire, applyCalls, feedCalls } = openStream(cm, sb);
  const t = []; for (let i = 0; i <= 6; i++) t.push(1000 + i * 300);

  fire({
    s: 'ok', full_snapshot: true, t,
    o: t.map(() => 1), h: t.map(() => 1), l: t.map(() => 1),
    c: t.map(() => 1), v: t.map(() => 1),
  });

  assert.equal(calls.resetData, 0);
  assert.equal(applyCalls.length, 1);
  assert.equal(feedCalls.length, 1);
  assert.equal(feedCalls[0][3], 1000);
});

// 自动修复共享刚完成的服务端快照，手工强制刷新独立保留。
test('_doReset: requests one stale-aware repair and keeps resetData synchronous', () => {
  const { ChartManager } = loadChartManager();
  const { widget, calls } = spyWidget();
  const cm = makeManager(ChartManager, widget);
  cm.udf_datafeed = { _historyProvider: { bars_result: new Map() } };
  const did = cm._doReset('k', 'reconnect', 5000);
  assert.equal(did, 1);
  assert.equal(calls.resetData, 1, 'resetData 仍同步调用(时序不变,不破坏现有 _doReset 测试)');
  assert.equal(cm.udf_datafeed._historyProvider._refreshIfStaleOnce, true);
  assert.equal(cm.udf_datafeed._historyProvider._forceRefreshOnce, undefined);
});

test('_doReset: 无 udf_datafeed 时置标志不抛错(容错)', () => {
  const { ChartManager } = loadChartManager();
  const { widget, calls } = spyWidget();
  const cm = makeManager(ChartManager, widget);
  cm.udf_datafeed = null;   // 极早期 reset,datafeed 未挂
  const did = cm._doReset('k', 'reconnect', 5000);
  assert.equal(did, 1, '仍正常 reset');
  assert.equal(calls.resetData, 1);
});


// 恢复图表后，以实际显示周期选择对应设置。
test('_alignResolutionOnReady: resolution() 与 _curResolution 不符 → 校正到真实周期', () => {
  const { ChartManager } = loadChartManager();
  const cm = makeManager(ChartManager, null);
  cm.id = '1';
  cm._curResolution = '1';               // 构造猜测值
  cm.cl_show_config = { fx: true, bi: true };
  cm.chart = { resolution: () => 'D' };   // TV 实际显示日线
  let appliedRes = null;
  cm._applyResolutionConfig = (r) => { appliedRes = r; cm._curResolution = r; };
  cm._alignResolutionOnReady();
  assert.equal(appliedRes, 'D', '应按真实周期 D 校正');
  assert.equal(cm._curResolution, 'D');
});

test('_alignResolutionOnReady: resolution() 与 _curResolution 相同 → 不重入', () => {
  const { ChartManager } = loadChartManager();
  const cm = makeManager(ChartManager, null);
  cm._curResolution = '5';
  cm.chart = { resolution: () => '5' };
  let called = 0;
  cm._applyResolutionConfig = () => { called++; };
  cm._alignResolutionOnReady();
  assert.equal(called, 0, '同周期不应重入(避免无谓覆盖)');
});

test('_alignResolutionOnReady: resolution() 抛错 → 吞掉不影响首绘(防御)', () => {
  const { ChartManager } = loadChartManager();
  const cm = makeManager(ChartManager, null);
  cm._curResolution = '1';
  cm.chart = { resolution: () => { throw new Error('boom'); } };
  let called = 0;
  cm._applyResolutionConfig = () => { called++; };
  assert.doesNotThrow(() => cm._alignResolutionOnReady());
  assert.equal(called, 0);
});
test('drawing saves are serialized and pending calls collapse to the latest state', async () => {
  const { ChartManager } = loadChartManager();
  const cm = makeManager(ChartManager, null);
  const started = [];
  let finishFirst;
  let finishLatest;

  const first = cm.enqueueLatestDrawingSave(() => new Promise((resolve) => {
    started.push('first');
    finishFirst = resolve;
  }));
  const superseded = cm.enqueueLatestDrawingSave(() => {
    started.push('superseded');
    return Promise.resolve();
  });
  const latest = cm.enqueueLatestDrawingSave(() => new Promise((resolve) => {
    started.push('latest');
    finishLatest = resolve;
  }));

  assert.deepEqual(started, ['first']);
  finishFirst();
  await first;
  assert.deepEqual(started, ['first', 'latest']);
  finishLatest();
  await Promise.all([superseded, latest]);
});

test('drawing save failures reject the adapter promise', async () => {
  const { ChartManager } = loadChartManager();
  const cm = makeManager(ChartManager, null);

  await assert.rejects(
    cm.enqueueLatestDrawingSave(() => Promise.reject(new Error('write failed'))),
    /write failed/,
  );
});

test('concurrent drawing loads share one request but a later reload can refetch', async () => {
  const { ChartManager } = loadChartManager();
  const cm = makeDrawingPersistenceManager(ChartManager);
  const key = '["undefined","1","a:SH.513100","all"]';
  let requests = 0;
  let finishFirst;
  const first = cm.loadDrawingStateOnce(key, () => new Promise((resolve) => {
    requests++;
    finishFirst = resolve;
  }));
  const concurrent = cm.loadDrawingStateOnce(key, async () => {
    requests++;
    return { stale: true };
  });

  assert.equal(first, concurrent, '同一存储键的并发读取应共享同一个 Promise');
  assert.equal(requests, 0, '任务通过微任务启动，便于同一轮调用先完成合并');
  await Promise.resolve();
  assert.equal(requests, 1);
  finishFirst({ status: 'ok' });
  assert.deepEqual(await concurrent, { status: 'ok' });

  await cm.loadDrawingStateOnce(key, async () => {
    requests++;
    return { status: 'new' };
  });
  assert.equal(requests, 2, '完成后的明确重载不能被永久缓存挡住');
});

test('drawing persistence fingerprints ignore object key order and isolate storage records', () => {
  const { ChartManager } = loadChartManager();
  const cm = makeDrawingPersistenceManager(ChartManager);
  const first = {
    schema: 'chanlun-user-drawings',
    sources: {
      lineB: { state: { linewidth: 4, linecolor: '#0F766E' }, points: [{ time_t: 2, price: 3 }] },
      lineA: { points: [{ price: 1, time_t: 1 }], state: { linecolor: '#0F766E', linewidth: 4 } },
    },
    groups: {},
  };
  const reordered = {
    groups: {},
    sources: {
      lineA: { state: { linewidth: 4, linecolor: '#0F766E' }, points: [{ time_t: 1, price: 1 }] },
      lineB: { points: [{ price: 3, time_t: 2 }], state: { linecolor: '#0F766E', linewidth: 4 } },
    },
    schema: 'chanlun-user-drawings',
  };

  assert.equal(
    cm.drawingStateFingerprint(first),
    cm.drawingStateFingerprint(reordered),
    '服务端排序后的 JSON 与浏览器原始键序应视为同一画线状态',
  );
  assert.notEqual(
    cm.getDrawingPersistenceKey('default', 'default', 'A:SH.513100', 'all'),
    cm.getDrawingPersistenceKey('undefined', '1', 'a:SH.513100', 'all'),
    '不同 TradingView 布局记录不能共享持久化指纹',
  );
});

test('unchanged drawing state skips writes while changed state persists once', async () => {
  const { ChartManager } = loadChartManager();
  const cm = makeDrawingPersistenceManager(ChartManager);
  const key = cm.getDrawingPersistenceKey('default', 'default', 'A:SH.513100', 'all');
  const baseline = {
    schema: 'chanlun-user-drawings',
    sources: { line1: { points: [{ time_t: 1, price: 1 }], state: { linewidth: 4 } } },
    groups: {},
  };
  const sameWithDifferentKeyOrder = {
    groups: {},
    sources: { line1: { state: { linewidth: 4 }, points: [{ price: 1, time_t: 1 }] } },
    schema: 'chanlun-user-drawings',
  };
  const changed = {
    schema: 'chanlun-user-drawings',
    sources: { line1: { points: [{ time_t: 1, price: 2 }], state: { linewidth: 4 } } },
    groups: {},
  };
  let writes = 0;
  cm.rememberPersistedDrawingState(key, baseline);

  await cm.enqueueDrawingStateSave(key, sameWithDifferentKeyOrder, async () => { writes++; });
  assert.equal(writes, 0, '初始化 auto-save 不应把刚读取的相同状态再写一次');

  await cm.enqueueDrawingStateSave(key, changed, async () => { writes++; });
  await cm.enqueueDrawingStateSave(key, changed, async () => { writes++; });
  assert.equal(writes, 1, '真实变化应写入一次，成功后的重复 auto-save 应跳过');
});

test('failed drawing write keeps the previous fingerprint so the same change can retry', async () => {
  const { ChartManager } = loadChartManager();
  const cm = makeDrawingPersistenceManager(ChartManager);
  const key = cm.getDrawingPersistenceKey('default', 'default', 'A:SH.513100', 'all');
  const baseline = { schema: 'chanlun-user-drawings', sources: {}, groups: {} };
  const changed = {
    schema: 'chanlun-user-drawings',
    sources: { line1: { points: [{ time_t: 1, price: 2 }] } },
    groups: {},
  };
  let attempts = 0;
  cm.rememberPersistedDrawingState(key, baseline);

  await assert.rejects(
    cm.enqueueDrawingStateSave(key, changed, async () => {
      attempts++;
      throw new Error('write failed');
    }),
    /write failed/,
  );
  await cm.enqueueDrawingStateSave(key, changed, async () => { attempts++; });

  assert.equal(attempts, 2, '失败写入不能伪装成已持久化并阻断重试');
});

test('queued revert is compared after the in-flight write and is not dropped', async () => {
  const { ChartManager } = loadChartManager();
  const cm = makeDrawingPersistenceManager(ChartManager);
  const key = cm.getDrawingPersistenceKey('default', 'default', 'A:SH.513100', 'all');
  const baseline = { schema: 'chanlun-user-drawings', sources: {}, groups: {} };
  const changed = {
    schema: 'chanlun-user-drawings',
    sources: { line1: { points: [{ time_t: 1, price: 2 }] } },
    groups: {},
  };
  const writes = [];
  let finishChanged;
  cm.rememberPersistedDrawingState(key, baseline);

  const first = cm.enqueueDrawingStateSave(key, changed, () => new Promise((resolve) => {
    writes.push('changed');
    finishChanged = resolve;
  }));
  const reverted = cm.enqueueDrawingStateSave(key, baseline, async () => { writes.push('reverted'); });

  assert.deepEqual(writes, ['changed']);
  finishChanged();
  await Promise.all([first, reverted]);
  assert.deepEqual(writes, ['changed', 'reverted']);
});

test('automatic save without a loaded baseline cannot overwrite unknown server state', async () => {
  const { ChartManager } = loadChartManager();
  const cm = makeDrawingPersistenceManager(ChartManager);
  const key = cm.getDrawingPersistenceKey('default', 'default', 'A:SH.513100', 'all');
  const state = { schema: 'chanlun-user-drawings', sources: {}, groups: {} };
  let writes = 0;

  await cm.enqueueDrawingStateSave(
    key,
    state,
    async () => { writes++; },
    { requireKnownBaseline: true },
  );

  assert.equal(writes, 0, '读取失败或尚未完成时，初始化 auto-save 不得删除服务端旧画线');
});

test('先恢复指标布局再载入指标画线，期间换图会丢弃旧请求',async()=>{
  const {ChartManager}=loadChartManager(),cm=Object.create(ChartManager.prototype),calls=[];
  let ready;
  cm.widget={};
  cm.restoreLastChartLayout=()=>new Promise(resolve=>{ready=resolve;});
  cm.ensureInitialChartStudies=restored=>calls.push(restored);
  cm.reloadDrawingsForCurrentContext=reason=>calls.push(reason);
  const first=cm.restoreInitialChartState();
  assert.deepEqual(calls,[]);
  ready(true);await first;
  assert.deepEqual(calls,[true,'initial-load']);
  calls.length=0;
  const old=cm.restoreInitialChartState();
  cm.widget={};ready(true);await old;
  assert.deepEqual(calls,[]);
});
