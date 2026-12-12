'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const colors=require('../chart_colors.js');
const palette=values=>({colors:Object.fromEntries(values.map((color,i)=>[i,{color,width:2,style:1}]))});
test('candle bodies, borders, wicks and native volume share red-up green-down defaults',()=>{
  for(const style of ['candleStyle','hollowCandleStyle','haStyle','volCandlesStyle']){
    for(const field of ['upColor','borderUpColor','wickUpColor'])assert.equal(colors.seriesOverrides[`mainSeriesProperties.${style}.${field}`],colors.palette.up);
    for(const field of ['downColor','borderDownColor','wickDownColor'])assert.equal(colors.seriesOverrides[`mainSeriesProperties.${style}.${field}`],colors.palette.down);
  }
  assert.equal(colors.studyOverrides['volume.volume.color.0'],colors.palette.down);
  assert.equal(colors.studyOverrides['volume.volume.color.1'],colors.palette.up);
});
test('MACD HTF and standard MACD use the same histogram and line colors', () => {
  const sandbox = {};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../tv_indicators/chart_idx_macd_backend.js'), 'utf8'), sandbox);
  const defaults = colors.customDefaults(sandbox.TvIdxMACDBackend.idx({})).metainfo.defaults;
  for (let i = 0; i < 4; i++) {
    assert.equal(defaults.palettes.paletteHist.colors[i].color, colors.studyOverrides['macd.histogram.color.' + i]);
  }
  assert.equal(defaults.styles.plot_dif.color, colors.studyOverrides['macd.macd.color']);
  assert.equal(defaults.styles.plot_dea.color, colors.studyOverrides['macd.signal.color']);
  assert.equal(defaults.styles.plot_hist.color, colors.palette.up);
});
test('restored legacy native MACD and Volume palettes migrate without changing inputs or line widths',()=>{
  const macd={type:'Study',metaInfo:{id:'Moving Average Convergence/Divergence@tv-basicstudies-1'},state:{
    inputs:{in_0:18,in_1:36,in_2:9},palettes:{palette_0:palette(['#26a69a','#b2dfdb','#ffcdd2','#ff5252'])},styles:{plot_1:{color:'#2196F3',linewidth:3}}}};
  const volume={type:'study_Volume',metaInfo:{id:'Volume@tv-basicstudies-1'},state:{
    palettes:{volumePalette:palette(['#ef5350','#26a69a'])},styles:{vol_ma:{color:'#2196f3'}}}};
  colors.normalizeSavedSource(macd);colors.normalizeSavedSource(volume);
  assert.deepEqual(Object.values(macd.state.palettes.palette_0.colors).map(v=>v.color),colors.histogram);
  assert.deepEqual(macd.state.inputs,{in_0:18,in_1:36,in_2:9});assert.equal(macd.state.styles.plot_1.linewidth,3);
  assert.equal(volume.state.palettes.volumePalette.colors[0].color,colors.palette.down);
  assert.equal(volume.state.palettes.volumePalette.colors[1].color,colors.palette.up);
});
test('custom saved palettes and unrelated studies survive migration unchanged',()=>{
  const study={type:'Study',metaInfo:{id:'Moving Average Convergence/Divergence@tv-basicstudies-1'},state:{
    palettes:{palette_0:palette(['#123456','#b2dfdb','#ffcdd2','#ff5252'])},styles:{plot_1:{color:'#abcdef'}}}};
  const original=JSON.stringify(study);colors.normalizeSavedSource(study);assert.equal(JSON.stringify(study),original);
  const candle={type:'MainSeries',state:{candleStyle:{upColor:'#112233',downColor:'#445566',wickUpColor:'#778899',wickDownColor:'#aabbcc'}}};
  const originalCandle=JSON.stringify(candle);colors.normalizeSavedSource(candle);assert.equal(JSON.stringify(candle),originalCandle);
});
test('study templates update recognized defaults while keeping sources and malformed content intact',()=>{
  const template={version:3,panes:[{sources:[{id:'saved-macd',type:'Study',
    metaInfo:{id:'Moving Average Convergence/Divergence@tv-basicstudies-1',defaults:{palettes:{palette_0:palette(['#26a69a','#b2dfdb','#ffcdd2','#ff5252'])}}},
    state:{palettes:{palette_0:palette(['#26a69a','#b2dfdb','#ffcdd2','#ff5252'])},inputs:{in_0:17}}}]}]};
  const saved=JSON.parse(colors.normalizeStudyTemplate(JSON.stringify(template))).panes[0].sources[0];
  assert.equal(saved.id,'saved-macd');assert.equal(saved.state.inputs.in_0,17);
  assert.equal(saved.state.palettes.palette_0.colors[0].color,colors.palette.up);
  assert.equal(saved.metaInfo.defaults.palettes.palette_0.colors[0].color,colors.palette.up);
  assert.equal(colors.normalizeStudyTemplate('invalid'),'invalid');
});

for(const old of [
  ['#22AB94','#ACE5DC','#FCCBCD','#FF5252'],
  ['rgba(34, 171, 148, 1)','rgb(172, 229, 220)','rgba(252, 203, 205, 1.0)','#FF5252'],
])test('the palette found in saved production MACD layouts converts above-zero green to red: '+old[0],()=>{
  const source={type:'Study',metaInfo:{id:'Moving Average Convergence/Divergence@tv-basicstudies-1'},
    state:{palettes:{palette_0:palette(old)},inputs:{in_0:17},styles:{plot_1:{color:'#abcdef'}}}};
  const overrides=colors.macdHistogramOverrides('MACD',source.state);
  assert.deepEqual(Object.values(overrides),colors.histogram);
  colors.normalizeSavedSource(source);
  assert.deepEqual(Object.values(source.state.palettes.palette_0.colors).map(row=>row.color),colors.histogram);
  assert.equal(source.state.inputs.in_0,17);assert.equal(source.state.styles.plot_1.color,'#abcdef');
  assert.equal(colors.macdHistogramOverrides('MACD',source.state),null);
});
test('the runtime correction leaves custom, transparent and unrelated palettes alone',()=>{
  const values={palettes:{palette_0:palette(['#123456','#ACE5DC','#FCCBCD','#FF5252'])}};
  assert.equal(colors.macdHistogramOverrides('MACD',values),null);
  values.palettes.palette_0.colors[0].color='rgba(34,171,148,0.5)';
  assert.equal(colors.macdHistogramOverrides('MACD',values),null);
  values.palettes.palette_0.colors[0].color='#22AB94';
  assert.equal(colors.macdHistogramOverrides('RSI',values),null);
});

test('MA 新建与旧模板使用同一组配色，迁移不改变自定义颜色、线宽和显隐', () => {
  const sandbox = {ChartColors:colors};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../tv_indicators/chart_idx_ma.js'), 'utf8'), sandbox);
  const {id, defaults} = sandbox.TvIdxMA.idx({}).metainfo;
  const legacy = {5:'#ffa500', 10:'#00bfff', 20:'#ff00ff', 60:'#00ff00', 120:'#00ffff', 250:'#ff0000'};
  const styles = Object.fromEntries(Object.entries(legacy).map(([p, color]) => ['plot_ma'+p, {color}]));
  const source = {type:'Study', metaInfo:{id, defaults:{styles}}, state:{styles:{
    plot_ma5:{color:'#123456'}, plot_ma10:{color:'rgba(0,191,255,0.5)'},
    plot_ma60:{color:'#00ff00', linewidth:3, display:0},
  }}};
  const saved = colors.normalizeStudyTemplate(JSON.stringify({panes:[{sources:[source]}]}));
  const restored = JSON.parse(saved).panes[0].sources[0];
  for (const [p, old] of Object.entries(legacy)) {
    const color = defaults.styles['plot_ma'+p].color;
    assert.notEqual(color.toLowerCase(), old);
    assert.equal(restored.metaInfo.defaults.styles['plot_ma'+p].color, color);
  }
  assert.deepEqual(restored.state.styles, {...source.state.styles,
    plot_ma60:{color:colors.maColors[60], linewidth:3, display:0}});
  assert.equal(colors.normalizeStudyTemplate(saved), saved);
});

test('两版偏暗的 MA 默认色在旧布局和浏览器中恢复正常亮度，MA120 青色、MA250 红色', () => {
  const expected = {5:'#FF8D1E', 10:'#0CAEE6', 20:'#E970DC', 60:'#22C57E', 120:'#13FFFF', 250:'#FF6060'};
  assert.deepEqual(colors.maColors, expected);
  for (const [ma120, ma250] of [['#ce6060', 'rgb(34, 141, 150)'], ['#228D96', '#CE6060']]) {
    const styles = {
      plot_ma5:{color:'#BD701F'}, plot_ma10:{color:'#2986B7'},
      plot_ma20:{color:'#B563AB'}, plot_ma60:{color:'#2F9064'},
      plot_ma120:{color:ma120, display:0}, plot_ma250:{color:ma250, linewidth:2},
    };
    const source = {type:'Study', metaInfo:{id:'CustomIndicatorsMA@tv-basicstudies-1'}, state:{styles}};
    assert.deepEqual(colors.maColorOverrides(source.state),
      Object.fromEntries(Object.entries(expected).map(([p, color]) => ['MA'+p+'.color', color])));
    colors.normalizeSavedSource(source);
    for (const [p, color] of Object.entries(expected)) assert.equal(styles['plot_ma'+p].color, color);
    assert.equal(styles.plot_ma120.display, 0);
    assert.equal(styles.plot_ma250.linewidth, 2);
    assert.equal(colors.maColorOverrides(source.state), null);
  }
});

test('旧布局及模板保留自定义指标、附属画线与价格轴', () => {
  const study = (id, name) => ({id, type:'Study', metaInfo:{id:name + '@tv-basicstudies-1'}});
  const drawing = {id:'line', type:'LineToolTrendLine', state:{points:[{time:120,price:7}]}};
  const original = {
    panes:[
      {mainSourceId:'main', sources:[{id:'main', type:'MainSeries'}, study('ma','CustomIndicatorsMA'),
        {type:'Study',metaInfo:{id:'RSI@tv-basicstudies-1'}}, drawing, {type:'LineToolText'}],
        rightAxisesState:[{sources:['main','ma','line']}], overlayPriceScales:{ma:{},line:{}}},
      {mainSourceId:'kdj', sources:[
        {id:'osc-line',type:'LineToolHorzLine',ownerSource:'kdj',state:{price:47}},
        study('kdj','CustomIndicatorsKDJ'),
      ]},
      {mainSourceId:'macd', sources:[study('macd','Moving Average Convergence/Divergence'), study('rsi','RSI')]},
    ],
  };
  const restored=JSON.parse(colors.normalizeStudyTemplate(JSON.stringify(original)));
  assert.deepEqual(restored,original);
});

test('指标注册等待脚本到位，多图合并请求，KDJ 首次失败后可恢复',async()=>{
  const scripts=path.join(__dirname,'..'),attempts=new Map();
  const sandbox={URL,location:{href:'https://chart.test/app/'},console};
  sandbox.window=sandbox;
  vm.createContext(sandbox);
  const run=file=>vm.runInContext(fs.readFileSync(file,'utf8'),sandbox);
  sandbox.document={
    currentScript:{src:'https://chart.test/app/static/js/chart_colors.js?asset=test'},
    createElement:()=>({remove(){}}),
    head:{appendChild(script){
      const url=new URL(script.src),name=url.pathname.split('/').pop();
      assert.ok(url.pathname.startsWith('/app/static/js/tv_indicators/'));
      assert.equal(url.searchParams.get('asset'),'test');
      attempts.set(name,(attempts.get(name)||0)+1);
      queueMicrotask(()=>{
        if(name==='chart_idx_kdj.js'&&!url.searchParams.has('retry')){script.onerror();return;}
        run(path.join(scripts,'tv_indicators',name));script.onload();
      });
    }}
  };
  run(path.join(scripts,'chart_colors.js'));
  const backend=await sandbox.ChartColors.loadCustomStudies({},true);
  assert.deepEqual(Array.from(backend,s=>s.name),['MACD_HTF']);
  assert.equal(attempts.size,1);
  const [one,two]=await Promise.all([sandbox.ChartColors.loadCustomStudies({}),sandbox.ChartColors.loadCustomStudies({})]);
  const expected=['MACD_HTF',...['AMA','ATR','CDBB','WLDKC','HMA','HDLY','HEIMA','Tower','HLFTX',
    'KDJ','LTQS','MA','MACDBL','VegasMA','VOL'].map(name=>'CustomIndicators'+name)].map(id=>id+'@tv-basicstudies-1').sort();
  for(const result of [one,two]){
    assert.deepEqual(Array.from(result,s=>s.metainfo.id).sort(),expected);
    assert.equal(result.find(s=>s.metainfo.description==='KDJ').metainfo.shortDescription,'KDJ 随机指标');
  }
  assert.equal(attempts.get('chart_idx_kdj.js'),2);
  assert.equal(attempts.size,16);
  assert.ok([...attempts].every(([name,n])=>n===(name==='chart_idx_kdj.js'?2:1)));
});
