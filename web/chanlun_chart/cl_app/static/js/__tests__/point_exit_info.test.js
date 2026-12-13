'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const info = require('../point_exit_info.js');

test('报价保留相邻档位，小额报价不会显示成零',()=>{
  assert.equal(info.price(103.5),'103.50');
  assert.equal(info.price(1.001),'1.001');
  assert.equal(info.price(0.000000001),'0.000000001');
  assert.equal(info.price('0.000000000000000001'),'0.000000000000000001');
  assert.notEqual(info.price(1e-24),'0.00');
  for (const invalid of [null,'',false,Infinity,NaN]) assert.equal(info.price(invalid),'—');
});

test('复核按已收盘价格记载越界和反向点，分别显示拐点与首次可知收盘',()=>{
  const point={status:'confirmed',anchor_at:100,anchor_price:11.2,available_at:200};
  const plan={as_of:500,review:{checked_through:500,known_close:12.1,confirmation_delay_bars:4,
    first_break_at:400,first_break_price:10.9,successor_completed_at:300},
    take_profit:{status:'exit_confirmed',anchor_at:350,available_at:450,point_type:'3sell'}};
  const detail=info.review(point,plan);
  assert.equal(detail.status,'结构已越界');
  assert.deepEqual(detail.facts.map(row=>row[0]),['价格拐点','首次可知','确认间隔','后继段完成','首次越界','反向点可知','核验截止']);
  assert.match(detail.facts[1][1],/收盘 12.10/);
  assert.match(detail.facts[4][1],/10.90/);
  plan.review.first_break_at=200;
  assert.equal(info.review(point,plan).status,'首次可知时已越界');
  plan.review.checked_through=250;
  assert.ok(!info.review(point,plan).facts.some(([name])=>['反向点可知','后继段完成'].includes(name)));
  assert.equal(info.review(point,null).status,'缺少后续行情核验');
  assert.equal(info.review({...point,status:'formed'},plan).status,'尚未确认');
});

test('买卖点成立依据只展示有来源的面积、父点与回试边界',()=>{
  const first={formal_point_issued:true,point_id:'p',center_id:'c',evidence_scope:'native_center_signal',
    status:'confirmed',available_at:20,point_type:'1buy',side:'buy',anchor_price:9.23,
    divergence:{kind:'native_two_center_divergence',histogram_area_decayed:true,
      macd_area_a:10,macd_area_c:2,macd_area_ratio:.2,strength_frequency:'30m'}};
  assert.match(info.evidence(first).join(' '),/下移.*30m MACD.*20.0%/);
  const second={...first,point_type:'2buy',parent_point_id:'p',point_id:'s',divergence:null};
  assert.match(info.evidence(second,[first]).join(' '),/一买.*9.23.*守住/);
  assert.deepEqual(info.evidence(second,[]),[]);
  const third={...first,point_type:'3sell',side:'sell',anchor_price:9.98,anchor_tick:998,
    center_zd_tick:1000,center_zd_price:10,center_zg_price:13,divergence:null};
  assert.match(info.evidence(third)[0],/首次回试最高 9.98.*低于下沿 2 档/);
  assert.deepEqual(info.evidence({...third,anchor_tick:1000}),[]);
  assert.deepEqual(info.evidence({...third,formal_point_issued:false}),[]);
});

test('native references state the stop direction and wait for a confirmed opposite period signal', () => {
  for (const [side,trigger,expected] of [['buy','lt','跌破 10.125'],['sell','gt','升破 10.125']]) {
    const result=info.describe({evidence_scope:'native_center_signal',point_status:'confirmed',side,
      stop_loss:{price:10.125,trigger,basis:'turn_extreme'},take_profit:{price:null,status:'waiting',basis:'opposite_point'}});
    assert.equal(result.stop,expected);
    assert.equal(result.profit,'等待本周期已确认反向点');
    assert.match(result.lines.join(' '),/本周期已确认的反向买卖点/);
  }
});

test('missing targets are waiting, not a zero price or promised percentage', () => {
  const result = info.describe({point_status:'confirmed', side:'buy',
    stop_loss:{price:10.125,trigger:'lte',basis:'center_edge'},take_profit:{price:null}});
  assert.equal(result.stop,'≤ 10.125');
  assert.equal(result.profit,'待同级反向点');
  assert.match(result.lines.join(' '), /当前没有可确定的固定目标价/);
  assert.equal(info.price(null),'—');
});

test('future confirmed point prices disclose recognition time and possible losing exits', () => {
  const result = info.describe({point_status:'confirmed', side:'sell',
    stop_loss:{price:13.5,trigger:'gte'},take_profit:{price:14.5,basis:'opposite_point',point_type:'2buy',available_at:1800000000}});
  assert.equal(result.stop,'≥ 13.50');
  assert.match(result.lines.join(' '), /确认于/);
  assert.match(result.lines.join(' '), /退出可能亏损/);
  assert.match(result.lines.join(' '), /不表示已建立空头仓位/);
});

test('未确认一类点的观察价标明预案，旧记录附带的资料不会进入说明', () => {
  const extra = {sources: ['obsolete']};
  const result = info.describe({point_status:'approaching',side:'buy',
    stop_loss:{price:0.901,trigger:'lt',...extra},
    take_profit:{price:1.003,basis:'terminal_dd',...extra}}, {obsolete:{title:'旧附件'}});
  assert.equal(result.profit,'1.003（DD观察）（预案）');
  assert.match(result.lines.join(' '), /尚未确认/);
  assert.deepEqual(Object.keys(result).sort(), ['lines','profit','stop']);
  assert.doesNotMatch(result.lines.join(' '), /旧附件|obsolete/);
});
