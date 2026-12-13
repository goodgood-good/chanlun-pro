(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) root.PointExitInfo = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';
  const names = {'1buy':'一买','2buy':'二买','3buy':'三买','1sell':'一卖','2sell':'二卖','3sell':'三卖'};
  const clock = new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai', hour12: false, year:'numeric', month:'2-digit', day:'2-digit',
    hour:'2-digit', minute:'2-digit', second:'2-digit'
  });
  // 各市场报价精度不同，不能把相邻两档都显示成两位小数。
  const priceFormat = new Intl.NumberFormat('zh-CN', {
    minimumFractionDigits: 2, maximumFractionDigits: 20, useGrouping: false,
  });
  function price(value) {
    if (typeof value !== 'number' && !(typeof value === 'string' && value.trim())) return '—';
    const n = Number(value);
    if (!Number.isFinite(n)) return '—';
    return n !== 0 && Math.abs(n) < 1e-20 ? String(n) : priceFormat.format(n);
  }
  function time(value) {
    const date = Number.isFinite(value) ? new Date(value * 1000) : null;
    return date && Number.isFinite(date.getTime()) ? clock.format(date) : '—';
  }
  function evidence(point, points = []) {
    if (point?.status !== 'confirmed' || point.evidence_scope !== 'native_center_signal'
        || point.formal_point_issued !== true) return [];
    const lines = [], type = point.point_type, buy = point.side === 'buy';
    const compare = point.divergence || {};
    if (type === '3buy' || type === '3sell') {
      const edge = buy ? point.center_zg_tick : point.center_zd_tick;
      const gap = buy ? point.anchor_tick - edge : edge - point.anchor_tick;
      if (Number.isSafeInteger(edge) && Number.isSafeInteger(gap) && gap > 0
          && [point.center_zd_price,point.center_zg_price,point.anchor_price].every(Number.isFinite)) {
        lines.push(`中枢 ${price(point.center_zd_price)} ～ ${price(point.center_zg_price)}。${buy?'向上':'向下'}离开后，首次回试${buy?'最低':'最高'} ${price(point.anchor_price)}，${buy?'高于上沿':'低于下沿'} ${gap} 档。`);
      }
    } else if (type === '1buy' || type === '1sell') {
      if (compare.kind === 'native_two_center_divergence' && compare.histogram_area_decayed === true) {
        lines.push(`相邻同级中枢${buy?'下移':'上移'}，离开段创出新${buy?'低':'高'}，同向 MACD 柱面积缩小。`);
      }
    } else if (type === '2buy' || type === '2sell') {
      const parent = points.find(p => p.point_id === point.parent_point_id && p.status === 'confirmed'
        && p.point_type === (buy ? '1buy' : '1sell') && p.center_id === point.center_id
        && p.price_basis_revision === point.price_basis_revision && p.available_at <= point.available_at);
      if (parent && Number.isFinite(parent.anchor_price)) {
        const test = point.variant === 'weak_divergence' ? '突破前一极值，按弱背驰核验' : '守住前一极值';
        lines.push(`对应${names[parent.point_type]}拐点 ${price(parent.anchor_price)}，首次回试${test}。`);
      }
    }
    const {macd_area_a:a,macd_area_c:c,macd_area_ratio:ratio,strength_frequency:frequency} = compare;
    if ([a,c,ratio].every(Number.isFinite) && a > c && c > 0 && typeof frequency === 'string'
        && Math.abs(ratio - c/a) <= 1e-12 * (c/a)) {
      const fmt = n => Number(n.toPrecision(5)).toString();
      lines.push(`${frequency} MACD 柱面积从 ${fmt(a)} 降至 ${fmt(c)}，后段为前段的 ${(ratio*100).toFixed(1)}%。`);
    }
    return lines;
  }
  function review(point, plan) {
    const known = point.available_at;
    const confirmed = point.status === 'confirmed' && Number.isInteger(known);
    const history = plan?.review;
    const facts = [['价格拐点', time(point.anchor_at) + ' · ' + price(point.anchor_price)]];
    if (!confirmed) return {status:'尚未确认',tone:'muted',facts};
    if (Number.isInteger(point.confirmed_at) && point.confirmed_at !== known) {
      facts.push(['结构确认', time(point.confirmed_at)]);
    }
    const delay = history?.confirmation_delay_bars;
    facts.push(['首次可知', time(known) + (Number.isFinite(history?.known_close) ? ' · 收盘 ' + price(history.known_close) : '')]);
    if (Number.isInteger(delay)) facts.push(['确认间隔', delay + ' 根 K 线']);
    const checked = history?.checked_through;
    const ended = history?.successor_completed_at;
    const broken = history?.first_break_at;
    const reverse = plan?.take_profit;
    const events = [];
    const verified = Number.isInteger(checked) && checked >= known && (!Number.isInteger(plan.as_of) || checked <= plan.as_of);
    const crossed = verified && Number.isInteger(broken) && broken > point.anchor_at && broken <= checked;
    const completed = verified && Number.isInteger(ended) && ended <= checked;
    if (completed) events.push([ended,'后继段完成','']);
    if (crossed) events.push([broken,'首次越界',' · ' + price(history.first_break_price)]);
    const reversal = reverse?.status === 'exit_confirmed' && Number.isInteger(reverse.available_at)
      && reverse.anchor_at > known && reverse.available_at <= (checked ?? plan.as_of);
    if (reversal) events.push([reverse.available_at, '反向点可知', ' · ' + (names[reverse.point_type] || '反向点')]);
    for (const [at,label,note] of events.sort((a,b) => a[0] - b[0])) facts.push([label, time(at) + note]);
    if (verified) facts.push(['核验截止', time(checked)]);
    if (crossed) return {status:broken <= known ? '首次可知时已越界' : '结构已越界', tone:'alert', facts};
    if (reversal) return {status:'反向点已确认',tone:'closed',facts};
    if (completed) return {status:ended <= known ? '首次可知时窗口已结束' : '后继段已完成',tone:'closed',facts};
    return {status:verified ? '截至收盘未越界' : '缺少后续行情核验',tone:verified ? 'checked' : 'muted',facts};
  }
  function describe(plan) {
    if (!plan) return {stop: '依据不足', profit: '待结构证据', lines: ['尚无可核对的止盈止损价格依据。']};
    const sl = plan.stop_loss || {}, tp = plan.take_profit || {};
    const native = plan.evidence_scope === 'native_center_signal';
    const scope = native ? '本周期' : '同级';
    const provisional = plan.point_status !== 'confirmed';
    const suffix = provisional ? '（预案）' : '';
    const edge = plan.side === 'buy' ? '中枢上沿 ZG' : '中枢下沿 ZD';
    const slBasis = {center_edge: edge, parent_extreme: '二类点所依赖的前一转折极值', turn_extreme: '该点的转折极值'}[sl.basis] || '结构边界';
    const trigger = (native ? {lt:'跌破', gt:'升破', lte:'跌至或低于', gte:'升至或高于'} : {lt:'<', gt:'>', lte:'≤', gte:'≥'})[sl.trigger] || '';
    const stop = sl.price == null ? '依据不足' : `${trigger} ${price(sl.price)}${suffix}`;
    let profit = native ? '等待本周期已确认反向点' : '待同级反向点';
    const lines = [`止损参考：${stop}；${slBasis}。该价格由结构失效条件推导。`];
    if (tp.price != null) {
      if (tp.basis === 'opposite_point') {
        profit = `${price(tp.price)}（反向点）`;
        lines.push(`止盈 / 退出参考：${price(tp.price)}；后续${scope}${names[tp.point_type] || '反向点'}，确认于 ${time(tp.available_at)}。这是后续确认的历史拐点价，不是入场时已知的目标价或确认时成交价；退出可能亏损。`);
      } else {
        profit = `${price(tp.price)}（${tp.basis === 'terminal_dd' ? 'DD' : 'GG'}观察）${suffix}`;
        lines.push(`止盈观察：${profit}；取趋势末中枢的外围极值，不是中枢核心边界，也不是固定兑现价格。仍需观察反向买卖点。`);
      }
    } else {
      lines.push(`止盈参考：等待${scope}${native ? '已确认的' : ''}反向买卖点，当前没有可确定的固定目标价。`);
    }
    if (tp.basis === 'opposite_point' && plan.profit_observation?.price != null) {
      lines.push(`原一类点的末中枢回抽观察价：${price(plan.profit_observation.price)}。`);
    }
    if (provisional) lines.push('该买卖点尚未确认；以上价格为条件预案，随未完成结构更新。');
    if (plan.side === 'sell') lines.push('卖点后的价格用于反向风险和回补观察，不表示已建立空头仓位。');
    return {stop, profit, lines};
  }
  function title(plan) {
    return describe(plan).lines.join('\n');
  }
  return {price, time, describe, review, evidence, title, names};
});
