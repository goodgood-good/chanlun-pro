(function (root, factory) {
  const api = factory(root);
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) root.ChartAnalysis = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function (root) {
  'use strict';
  const layers = ['fx', 'bi', 'xd', 'center_all'];
  let managerId = null;
  let initialized = false;
  let pointRenderKey = null;
  let reviewContext = {};
  let targetOptionsKey = null;
  function formatPrice(value) {
    if (root.PointExitInfo?.price) return root.PointExitInfo.price(value);
    const n = Number(value);
    return value == null || !Number.isFinite(n) ? '—' : String(n);
  }
  function formatResolution(value) {
    const key = String(value || '');
    return /^\d+$/.test(key) ? key + 'm' : key;
  }
  function nativeFiveRoleEvidence(center, preview) {
    const roles = center?.establishment_segments;
    const ids = center?.core_unit_ids;
    const core = center?.core;
    const expected = [center?.entry_unit_id, ...(Array.isArray(ids) ? ids : []), center?.establishment_leave_unit_id];
    if (center?.source_kind !== 'segment' || center.formation_rule === 'three_core'
        || center.render_kind !== (preview ? 'center_preview' : 'formal_center')
        || !Array.isArray(ids) || ids.length !== 3 || expected.length !== 5
        || expected.some(id => typeof id !== 'string' || !id) || new Set(expected).size !== 5
        || center.minimum_lifecycle_role_count !== 5 || center.establishment_component_count !== 5
        || center.core_component_count !== 3 || !(center.lifecycle_role_count >= 5)
        || !Number.isInteger(center.available_at)
        || !Array.isArray(center.initial_unit_ids) || center.initial_unit_ids.length !== 3
        || !center.initial_unit_ids.every((id, i) => id === ids[i])
        || center.initial_exit_unit_id !== expected[4]
        || !Array.isArray(center.establishment_segment_ids)
        || center.establishment_segment_ids.length !== 5
        || !center.establishment_segment_ids.every((id, i) => id === expected[i])
        || !Array.isArray(roles) || roles.length !== 5
        || !Number.isInteger(core?.zd_tick) || !Number.isInteger(core?.zg_tick)) return false;
    let unlocked = false;
    if (roles.some((unit, i) => {
      if (!unit || unit.unit_id !== expected[i] || !['up', 'down'].includes(unit.direction)
          || ![unit.low_tick, unit.high_tick, unit.start_tick, unit.end_tick, unit.start_time, unit.end_time].every(Number.isInteger)
          || unit.low_tick > Math.min(unit.start_tick, unit.end_tick)
          || unit.high_tick < Math.max(unit.start_tick, unit.end_tick) || unit.start_time >= unit.end_time
          || (unit.direction === 'up' ? unit.start_tick >= unit.end_tick : unit.start_tick <= unit.end_tick)) return true;
      if (unit.locked !== true) { unlocked = true; if (!preview) return true; }
      else if (unlocked || !Number.isInteger(unit.confirmed_at) || unit.confirmed_at > center.available_at) return true;
      return i > 0 && (unit.direction === roles[i - 1].direction
        || unit.start_time !== roles[i - 1].end_time || unit.start_tick !== roles[i - 1].end_tick);
    })) return false;
    // 五笔承认与显示的中三核是不同的区间。
    const legacyClosedContact = core.zd_tick === core.zg_tick
      && center.runtime_overlap_policy === 'physical_closed_interval_contact'
      && center.overlap_component_count === 0 && roles.every(unit => unit.locked === true
        && unit.low_tick <= core.zd_tick && unit.high_tick >= core.zd_tick);
    return (center.overlap_component_count >= 5 || legacyClosedContact)
      && core.zd_tick === Math.max(...roles.slice(1, 4).map(unit => Math.min(unit.start_tick, unit.end_tick)))
      && core.zg_tick === Math.min(...roles.slice(1, 4).map(unit => Math.max(unit.start_tick, unit.end_tick)))
      && Math.max(...roles.map(unit => unit.low_tick)) <= Math.min(...roles.map(unit => unit.high_tick))
      && (roles[4].direction === 'up' ? roles[4].end_tick > core.zg_tick : roles[4].end_tick < core.zd_tick);
  }
  function summarizeChartData(data) {
    const snapshot = data?.strict_structure;
    const valid = data?.strict_structure_mode === 'replace'
      && ['native_centers', 'centers_and_signals'].includes(snapshot?.analysis_scope)
      && snapshot.levels?.length >= 1;
    const admitted = (center, preview) => {
      center = root.ChartStructureReconcile?.normalizeFrozenItem?.(center) ?? center;
      if (snapshot.source_engine === 'shared-pen-segments-v1' && center?.render_kind === 'segment_center') {
        return center.native?.formation_rule === 'five_role'
          && nativeFiveRoleEvidence(center.signal_certificate, false);
      }
      return snapshot.analysis_scope !== 'native_centers'
        && center?.source_kind !== 'segment' || nativeFiveRoleEvidence(center, preview);
    };
    const centers = valid ? (snapshot.levels[0].centers || []).filter(center => admitted(center, false)) : [];
    const previews = valid ? (snapshot.levels[0].center_previews || []).filter(center => admitted(center, true)) : [];
    return {bars: data?.bars?.length || 0, strokes: data?.bis?.length || 0,
      segments: data?.xds?.length || 0, centers, previews, ready: valid,
      ...(valid && snapshot.segment_construction ? {segmentConstruction: snapshot.segment_construction} : {}),
      ...(valid && snapshot.center_processing ? {centerProcessing: snapshot.center_processing} : {}),
      loading: data?.strict_structure_error?.code === 'strict_structure_pending'};
  }
  function segmentStatusText(summary) {
    if (!summary.ready || !summary.segmentConstruction) return '';
    const state = summary.segmentConstruction;
    if (state.status === 'unresolved') {
      return `已确认 ${state.confirmed_segments} 条线段；末尾 ${state.tail.pen_count} 笔的线段分界待判定，灰色区间不作为选股确认段。`;
    }
    if (state.preview_segments) return `已确认 ${state.confirmed_segments} 条线段；${state.preview_segments} 条虚线为形成中预览，端点尚未确认。`;
    if (state.awaiting_confirmation_segments) return `已确认 ${state.confirmed_segments} 条线段；${state.awaiting_confirmation_segments} 条线段仍在等待证据笔确认。`;
    return state.status === 'awaiting_pens' ? `已确认 ${state.confirmed_segments} 条线段；末尾等待新段形成。` : `已确认 ${state.confirmed_segments} 条线段。`;
  }
  function managerKey(manager) {
    return String(manager.instanceId || manager.id);
  }
  function availableManagers() {
    return Object.values(root.__cm || {}).filter(manager => manager && !manager._disposed);
  }
  function currentManager() {
    const managers = availableManagers();
    // A数据准备就绪事件标识其生产者，而非用户侧边栏目标。保持该目标直至被显式更改或销毁。
    const manager = managers.find(item => managerKey(item) === managerId) || managers[0] || null;
    managerId = manager ? managerKey(manager) : null;
    const registry = root.getTVRegistry?.();
    if (registry) registry.activeManagerId = managerId;
    return manager;
  }
  function selectedIdentity() {
    const manager = currentManager();
    if (!manager) return null;
    let identity;
    try { identity = manager.getCurrentChartIdentity?.() || manager.widget?.symbolInterval?.(); } catch (_) { return null; }
    const symbol = String(identity?.symbol || '');
    const separator = symbol.indexOf(':');
    if (separator < 1 || separator === symbol.length - 1) return null;
    const market = symbol.slice(0, separator).toLowerCase();
    if (!['a','hk','us','fx','futures','ny_futures','currency','currency_spot'].includes(market)) return null;
    return Object.freeze({managerId: managerKey(manager), market,
      code: symbol.slice(separator + 1), interval: String(identity.interval || '')});
  }
  function syncChartTarget(manager) {
    const select = root.document?.getElementById('ca-chart-target');
    if (!select) return;
    const options = availableManagers().map(item => {
      let identity;
      try { identity = item.getCurrentChartIdentity?.() || item.widget?.symbolInterval?.(); } catch (_) {}
      return {value: managerKey(item), label: `图 ${item.id} · ${identity
        ? identity.symbol + ' · ' + formatResolution(identity.interval) : '等待行情'}`};
    });
    const key = JSON.stringify(options);
    if (key !== targetOptionsKey) {
      targetOptionsKey = key;
      select.replaceChildren(...options.map(item => {
        const option = root.document.createElement('option');
        option.value = item.value; option.textContent = item.label;
        return option;
      }));
    }
    select.value = manager ? managerKey(manager) : '';
    select.disabled = options.length < 2;
  }

  function layerIsVisible(manager, layer) {
    return !!manager && layers.includes(layer) && manager.cl_show_config?.[layer] !== false;
  }
  function setLayerVisibility(manager, layer, visible) {
    if (!manager || !layers.includes(layer)) return false;
    manager.cl_show_config = {...manager.cl_show_config, [layer]: !!visible};
    if (typeof root.saveClShowConfig === 'function') {
      root.saveClShowConfig(manager.id, manager._curResolution, manager.cl_show_config);
    }
    manager.debouncedDrawChanlun?.();
    return true;
  }
  function text(id, value) {
    const element = root.document?.getElementById(id);
    if (element) element.textContent = value;
  }
  function refresh(detail = {}) {
    const manager = currentManager();
    syncChartTarget(manager);
    let data = null;
    let identity = null;
    try {
      identity = manager?.getCurrentChartIdentity?.() || manager?.widget?.symbolInterval?.();
      data = manager?.getChartData?.()?.barsResult || null;
    } catch (_) { /* 图表可能仍在解析符号。 */ }
    const summary = summarizeChartData(data);
    refreshPointExits(data, manager);
    const forming = summary.previews.filter(item => !item.owner_center_id);
    const count = summary.centers.length + forming.length;
    text('ca-current-symbol', identity ? identity.symbol + ' · ' + formatResolution(identity.interval) : '等待行情');
    text('ca-selection-symbol', identity?.symbol || '市场 · 代码');
    text('ca-centers-detail-label', '查看中枢区间（' + count + '）');
    text('ca-bar-count', summary.bars || '—');
    text('ca-bi-count', summary.ready ? summary.strokes : '—');
    text('ca-xd-count', summary.ready ? summary.segments : '—');
    text('ca-segment-status', segmentStatusText(summary));
    text('ca-center-count', summary.ready ? count : '—');
    text('ca-native-status', summary.ready
      ? summary.centerProcessing?.complete === false ? '后续中枢连接尚待确认，相关中枢暂不参与信号判断'
      : count ? `本周期中枢 ${summary.centers.length} 个，形成中 ${forming.length} 个；虚线表示未确认部分`
        : '当前已加载区间尚无满足完整条件的中枢'
      : summary.loading ? 'K 线已加载，正在计算笔、线段与中枢…'
      : data ? '结构暂未就绪，请查看图表加载状态' : '正在加载行情…');
    const tbody = root.document?.getElementById('ca-native-centers');
    if (tbody) {
      tbody.replaceChildren();
      [...summary.centers, ...forming].forEach((center, index) => {
        const row = root.document.createElement('tr');
        const pending = center.render_kind === 'center_preview';
        const projection = summary.previews.find(item => item.owner_center_id === center.center_id);
        const status = center.alternative_five_segment_center
          ? '五段重叠已成枢 / 唯一归属待判'
          : center.direct_five_segment_center
          ? center.state === 'completed' ? '五段成枢 / 离返完成'
            : center.state === 'awaiting_return' ? '五段成枢 / 待返回'
              : '五段成枢 / 延伸中'
          : summary.userView && !pending
          && !summary.qualifiedPhysicalIds.has(center.center_id)
          ? '结构已出现 / 独立离返待确认'
          : pending ? (center.preview_status === 'awaiting_leave' ? '线段待确认'
          : center.preview_status === 'awaiting_completion_confirmation' ? '回试待确认' : '形成中 / 待线段确认')
          : center.third_class_confirmed ? '已结束' : center.state === 'divergence_closed' ? '背驰分界'
          : center.state === 'superseded' ? '后继中枢已成立'
          : projection?.preview_status === 'awaiting_completion_confirmation' ? '回试待确认' : '延伸 / 观察';
        const values = [pending ? 'P' + (index - summary.centers.length + 1) : 'Z' + (index + 1),
          formatPrice(center.core?.zd_price) + ' ～ ' + formatPrice(center.core?.zg_price), status];
        values.forEach(value => {const cell = root.document.createElement('td'); cell.textContent = value; row.appendChild(cell);});
        tbody.appendChild(row);
      });
    }
    root.document?.querySelectorAll('[data-chart-layer]').forEach(button => {
      button.disabled = !manager;
      button.setAttribute('aria-pressed', String(layerIsVisible(manager, button.dataset.chartLayer)));
    });
    return summary;
  }
  function init() {
    if (initialized || !root.document) return;
    initialized = true;
    root.document.getElementById('ca-chart-target')?.addEventListener('change', event => {
      const selected = availableManagers().find(item => managerKey(item) === event.target.value);
      if (selected) managerId = managerKey(selected);
      refresh();
    });
    root.document.querySelectorAll('[data-chart-layer]').forEach(button => button.addEventListener('click', () => {
      const manager = currentManager({}); const layer = button.dataset.chartLayer;
      setLayerVisibility(manager, layer, !layerIsVisible(manager, layer)); refresh();
    }));
    root.document.getElementById('ca-refresh-analysis')?.addEventListener('click', () => refresh());
    root.document.getElementById('ca-point-details')?.addEventListener('toggle', event => {
      if (!event.target.open) clearReviewMarker();
      refresh();
    });
    root.document.getElementById('ca-review-point')?.addEventListener('change', event => {
      clearReviewMarker();
      reviewContext.selection = event.target.value;
      refresh();
    });
    for (const action of ['locate','break','restore']) {
      root.document.getElementById('ca-review-' + action)?.addEventListener('click', () => focusReview(action));
    }
    root.addEventListener('chanlun-bars-ready', event => refresh(event.detail || {}));
    root.addEventListener('chanlun-chart-context-changed', () => refresh());
    root.setInterval(() => {if (!root.document.hidden) refresh();}, 5000);
    refresh();
  }
  function clearReviewMarker() {
    reviewContext.manager?.clearPointReviewMarker?.();
    reviewContext.guide = null;
    text('ca-review-feedback', '');
    text('ca-review-mobile', '');
  }

  function reviewRange(data, point, plan, action) {
    // times 是数据源的毫秒坐标，chart_times 是图表实际使用的秒坐标。
    const times = data?.times, chartTimes = data?.chart_times;
    if (!times?.length || times.length !== chartTimes?.length || !point) return null;
    const start = action === 'break' ? plan?.review?.first_break_bar_at : point.anchor_at;
    const end = action === 'break' ? start : plan?.review?.known_bar_at;
    if (!Number.isInteger(start) || !Number.isInteger(end)) return null;
    const left = times.indexOf(start * 1000), right = times.indexOf(end * 1000);
    if (left < 0 || right < left) return null;
    const margin = Math.max(14, Math.ceil((right - left) / 6));
    const from = chartTimes[Math.max(0, left - margin)];
    const to = chartTimes[Math.min(times.length - 1, right + margin)];
    const time = chartTimes[right];
    return Number.isFinite(from) && Number.isFinite(to) && from < to && Number.isInteger(time)
      ? {range:{from,to}, time} : null;
  }

  async function focusReview(action) {
    const ctx = reviewContext, manager = currentManager();
    if (ctx.busy || !ctx.point || !manager?.chart?.setVisibleRange || manager !== ctx.manager) return;
    try {
      const current = manager.getChartData();
      if (current?.barsResult?.strict_structure !== ctx.snapshot) {
        refresh();
        text('ca-review-feedback', '图表已更新，请确认当前点位后重试。');
        return;
      }
      const restoring = action === 'restore';
      const target = restoring ? null : reviewRange(current.barsResult, ctx.point, ctx.plan, action);
      const range = restoring ? ctx.previous : target?.range;
      if (!range) {
        text('ca-review-feedback', '当前行情未覆盖所选时刻，请向左加载历史后重试。');
        return;
      }
      ctx.busy = true;
      const previous = ctx.previous || current.visibleRange;
      clearReviewMarker();
      const guide = {action, time:target?.time, pointId:ctx.point.point_id};
      ctx.guide = guide;
      await manager.chart.setVisibleRange(range);
      if (ctx !== reviewContext) return;
      ctx.previous = restoring ? null : previous;
      root.document.getElementById('ca-review-restore').disabled = !ctx.previous;
      if (ctx.guide !== guide) return;
      const broken = action === 'break';
      const known = broken ? ctx.plan?.review?.first_break_at : ctx.point.available_at;
      const clock = Number.isInteger(known) ? new Date(known * 1000).toLocaleTimeString('zh-CN', {
        timeZone:'Asia/Shanghai', hour12:false, hour:'2-digit', minute:'2-digit',
      }) : '';
      const compact = root.WorkspaceDevice?.isPhone === true;
      const drawn = !restoring && await manager.showPointReviewMarker?.(target.time, broken, clock, compact);
      if (ctx !== reviewContext || ctx.guide !== guide) return;
      if (restoring) ctx.guide = null;
      if (compact && drawn) {
        const badge = root.document.getElementById('ca-review-mobile');
        if (badge) {
          badge.dataset.event = action;
          badge.textContent = (broken ? '首次越界' : '首次可知') + (clock ? ' · ' + clock + ' 收盘' : '');
        }
      }
      const message = restoring ? '已还原视窗' : drawn
        ? (broken ? '橙色虚线标记首次越界的 K 线。' : '蓝色虚线标记首次可知的 K 线。')
        : '已定位区间，标记暂未显示。';
      text('ca-review-feedback', message);
      if (root.document.body?.classList.contains('chart-menu-overlay')) root.ChartMenuResize?.collapse();
      return message;
    } catch (_) {
      if (ctx === reviewContext) text('ca-review-feedback', '图表暂时无法定位，请稍后重试。');
    } finally {
      ctx.busy = false;
    }
  }

  async function locateEvidencePoint(source, id, frequency) {
    const evidence = root.__CHANLUN_SCREENING_EVIDENCE;
    if (!source || !id || evidence?.source !== source || evidence.point !== id || evidence.frequency !== frequency) return;
    const details = root.document.getElementById('ca-point-details');
    if (!details || reviewContext.busy) return;
    // 工作台切换行时旧 iframe 可能仍在加载。只定位本次冻结快照中的原点。
    details.open = true;
    refresh();
    if (reviewContext.snapshot?.source_frequency !== frequency) return;
    const focus = reviewContext.snapshot.screening_focus_point_id;
    if (focus && focus !== id) return '图表已切换，请核对当前点位。';
    if (reviewContext.point?.point_id !== id) {
      reviewContext.selection = id;
      refresh();
    }
    if (reviewContext.point?.point_id !== id) return '本图没有所选点位的完整证据。';
    if (!Number.isInteger(reviewContext.plan?.review?.known_bar_at)) return '缺少首次可知的收盘记录，无法定位。';
    return focusReview('locate');
  }

  function refreshPointExits(data, manager) {
    const snapshot = data?.strict_structure_mode === 'replace' ? data.strict_structure : null;
    const scope = JSON.stringify([manager && managerKey(manager), snapshot?.source_market, snapshot?.symbol,
      snapshot?.source_frequency, snapshot?.price_basis_revision, snapshot?.screening_focus_point_id]);
    if (scope !== reviewContext.scope || manager !== reviewContext.manager) {
      clearReviewMarker();
      const evidence = root.__CHANLUN_SCREENING_EVIDENCE;
      const requested = evidence?.source && evidence.frequency === snapshot?.source_frequency
        ? snapshot?.screening_focus_point_id || evidence.point : null;
      reviewContext = {scope,manager,requested,selection:requested};
      pointRenderKey = null;
      text('ca-review-feedback', '');
    }
    const points = (snapshot?.levels || []).flatMap(level => level.points || []);
    const incomplete = snapshot?.signal_policy_complete === false;
    text('ca-points-detail-label', snapshot
      ? '买卖点复核（' + points.length + '）' + (incomplete ? ' · 证据待核' : '')
      : '买卖点复核 · 等待结构');
    const container = root.document?.getElementById('ca-point-exits');
    const info = root.PointExitInfo;
    if (!container || !root.document?.getElementById('ca-point-details')?.open || !info) return;
    const picker = root.document.getElementById('ca-review-picker');
    const actions = root.document.getElementById('ca-review-actions');
    const select = root.document.getElementById('ca-review-point');
    points.sort((a,b) => b.available_at - a.available_at || b.anchor_at - a.anchor_at);
    const ctx = reviewContext;
    const requested = points.find(p => p.point_id === ctx.requested);
    const point = points.find(p => p.point_id === ctx.selection) || requested || points[0];
    if (!point || point.point_id !== ctx.selection) ctx.selection = requested?.point_id;
    const plan = snapshot?.point_exit_plans?.[point?.point_id];
    if (ctx.guide && (ctx.guide.pointId !== point?.point_id || (ctx.guide.action !== 'restore'
        && reviewRange(data, point, plan, ctx.guide.action)?.time !== ctx.guide.time))) clearReviewMarker();
    Object.assign(ctx, {snapshot, point, plan});
    const key = JSON.stringify([snapshot?.snapshot_revision, snapshot?.point_exit_version,
      point?.point_id, plan, points.length, incomplete, !!snapshot]);
    if (key === pointRenderKey) return;
    pointRenderKey = key;
    picker.hidden = points.length < 2;
    actions.hidden = !plan?.review || !point;
    if (!point) {
      container.textContent = !snapshot ? '等待图表结构就绪。' : incomplete
        ? '当前证据不完整，暂时不能判断是否存在买卖点。' : '已加载区间内没有可复核的买卖点。';
      return;
    }
    const label = p => info.names[p.point_type] || p.point_type;
    if (!picker.hidden) {
      const optionsKey = JSON.stringify(points.map(p => [p.point_id, p.available_at, p.variant]));
      if (ctx.optionsKey !== optionsKey) {
        select.replaceChildren(...points.map(p => {
          const option = root.document.createElement('option');
          option.value = p.point_id;
          option.textContent = label(p) + (p.variant === 'weak_divergence' ? '（弱）' : '') + ' · ' + info.time(p.available_at)
            + (p === requested ? ' · 本次点位' : '');
          return option;
        }));
        ctx.optionsKey = optionsKey;
      }
      select.value = point.point_id;
    }
    root.document.getElementById('ca-review-restore').disabled = !ctx.previous;
    root.document.getElementById('ca-review-break').hidden = !Number.isInteger(plan?.review?.first_break_bar_at);
    const review = info.review(point, plan), exits = info.describe(plan);
    const article = root.document.createElement('article');
    article.className = 'ca-point-exit';
    const add = (parent, tag, value, className) => {
      const element = root.document.createElement(tag);
      if (value != null) element.textContent = value;
      if (className) element.className = className;
      parent.appendChild(element);
      return element;
    };
    const head = add(article, 'header');
    add(head,'strong', formatResolution(snapshot.source_frequency) + ' · ' + label(point)
      + (point.variant === 'weak_divergence' ? '（弱背驰）' : ''));
    add(head, 'span', review.status, 'ca-review-badge ca-review-' + review.tone);
    if (ctx.requested && !requested) add(article, 'p', '当前周期未包含所选点位，以下仅为本图内的其他点位。');
    for (const line of info.evidence(point, points)) add(article, 'p', line, 'ca-review-proof');
    if (point.variant === 'weak_divergence') add(article, 'p', '弱二类只有在选股设置中开启对应选项后才参与筛选。');
    const facts = add(article, 'dl');
    for (const [key,value] of review.facts) {
      add(facts,'dt',key); add(facts,'dd',value);
    }
    add(facts,'dt','失效边界'); add(facts,'dd',exits.stop);
    add(facts,'dt','退出参考'); add(facts,'dd',exits.profit);
    const detail = add(article, 'details');
    if (container.querySelector('details')?.open) detail.open = true;
    add(detail,'summary','触发条件与依据');
    for (const value of exits.lines) add(detail,'p',value);
    add(detail, 'p', '时间按北京时间显示。首次可知收盘价是该根行情的收盘记录。后续越界和反向点仅用于复盘，当前入选资格以选股核验为准。');
    container.replaceChildren(article);
  }
  if (root.document) {
    if (root.document.readyState === 'loading') root.document.addEventListener('DOMContentLoaded', init, {once: true});
    else init();
  }
  return {formatPrice, formatResolution, summarizeChartData, segmentStatusText, layerIsVisible, setLayerVisibility, selectedIdentity, reviewRange, locateEvidencePoint, refresh, init};
});
