(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (typeof document !== 'undefined') api.boot();
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';
  const POINTS = {'1buy':'一买','2buy':'二买','3buy':'三买','1sell':'一卖','2sell':'二卖','3sell':'三卖'};
  const STAGES = {confirmed:'已确认',entry_pending:'正式三买已确认 · 入场证待核',triggered:'正式点确认',executable:'历史执行条件成立',approaching:'未确认预警',formed:'形成待确认',observed:'结构观察',monitoring:'关注观察',active:'结构跟踪',invalidated:'已失效',closed:'已结束'};
  const STATES = {idle:'尚未运行选股',starting:'准备选股',running:'正在选股',completed:'本次筛选完成',cancelled:'已取消 · 保留部分结果',interrupted:'任务中断',failed:'任务失败'};
  const RESULTS_LOADING = '正在读取并校验本轮选股结果，完成后会自动显示，无需重新选股。';
  function resultVersionMessage(status) {
    if (status.restart_required || status.runtime_current === false)
      return status.runtime_message || '运行中的选股服务尚未加载新版规则，请重启应用后复核结果。';
    if (status.source_current !== false || !status.run_id) return '';
    if (status.frozen_native_review)
      return '计算规则已更新；下方保留原截止时刻经证据核验的已确认历史结果。未确认预警需按新规则重新选股后显示。';
    return status.source_revision
      ? '该批次与当前规则版本不兼容，需重新选股。'
      : '本次结果的算法版本尚不可核对。';
  }
  function evaluationHealth(status={}, diagnostics={}, frequency=null) {
    const period=frequency&&status.evaluation_summary?.by_frequency?.[frequency];
    const summary=period||status.evaluation_summary,coverage=status.input_coverage||{};
    const count=value=>Number.isInteger(value)&&value>=0?value:0;
    const errors=diagnostics?.errors||[],periods=new Map();
    for(const row of errors){
      if(row.signal_type==='consolidation_divergence')continue;
      const key=[row.market||'a',row.code,row.frequency||''].join(':');
      const reasons=new Set([...(row.reasons||[]),...(row.evaluation_errors||[])]);
      const kind=reasons.has('SOURCE_SIGNAL_POLICY_UNAVAILABLE')?'policy':reasons.has('DATA_SOURCE_PREPARING')?'waiting':
        [...reasons].some(reason=>/^(DATA_|STALE_DATA$|CLOSING_BAR_|HISTORY_|INSUFFICIENT_)/.test(reason))?'data':'evaluation';
      if(!periods.has(key)||kind==='policy')periods.set(key,kind);
    }
    const values=[...periods.values()];
    const known=Number.isInteger(summary?.verified_periods)||Number.isInteger(coverage.verified_periods);
    const processed=count(summary?.processed_periods??coverage.processed_periods);
    const verified=count(summary?.verified_periods??coverage.verified_periods);
    const policy=count(summary?.policy_unavailable_periods??values.filter(kind=>kind==='policy').length);
    const waiting=count(summary?.source_waiting_periods??values.filter(kind=>kind==='waiting').length);
    const partial=count(summary?.partial_periods??new Set((diagnostics?.evaluation_warnings||[])
      .map(row=>[row.market||'a',row.code,row.frequency||''].join(':'))).size);
    const data=count(summary?.data_failed_periods??values.filter(kind=>kind==='data').length);
    const evaluation=summary?Math.max(0,count(summary.evaluation_failed_periods)-policy):Math.max(values.filter(kind=>kind==='evaluation').length,
      count(coverage.failed_periods??(errors.length?values.length:status.error_count))-policy-waiting-data);
    return {processed,verified,policy,waiting,partial,data,evaluation,known,incomplete:policy+waiting+partial+data+evaluation>0,
      coverage:known&&processed>0?`${period?frequency+' ':''}有效核验 ${verified} / ${processed} 个标的周期（${Math.round(verified/processed*100)}%）`:''};
  }
  function evaluationMessage(health) {
    return [health.coverage,health.policy?`${health.policy} 个标的周期的信号策略缺少完整证据，无法判定买卖点`:'',
      health.data?`${health.data} 个标的周期的行情数据核验失败`:'',
      health.evaluation?`${health.evaluation} 个标的周期的计算或证据核验失败`:'',
      health.partial?`${health.partial} 个标的周期仅部分信号证据可用`:'',
      health.waiting?`${health.waiting} 个标的周期的行情仍在准备`:''].filter(Boolean).join('；');
  }
  function emptyResultsMessage(status={}, candidateCount=0, filters={}, diagnostics={}) {
    if (status.restart_required || status.runtime_current === false) return resultVersionMessage(status);
    if (activeRun(status.status) && status.resource_mode === 'waiting' && !candidateCount && filters.origin !== 'history')
      return '选股因系统可用内存不足暂缓，尚未完成全市场扫描。已完成结果保留，资源恢复后自动继续；当前空列表不能说明没有符合条件的信号。';
    if (filters.point_status === 'forming' && status.source_current === false && status.frozen_native_review)
      return '预警规则已更新，原来的未确认结果需要重新计算；这不代表没有预警。重新选股后，新结果会逐步显示。';
    if (filters.point_status === 'forming' && activeRun(status.status))
      return '本轮仍在计算，当前筛选条件下暂未出现未确认预警；已核验的新结果会逐步显示。';
    if(Array.isArray(filters.signal_points)&&!filters.signal_points.length)
      return '尚未选择买卖点类型。请勾选一种类型，或点击“全部”。';
    if (status.results_loading && !status.results_available) return RESULTS_LOADING;
    if (status.results_loading && !candidateCount) return '已核验的部分暂未发现候选，正在继续读取新增结果。';
    if (status.status === 'idle') return '尚未运行选股，请在上方选择范围和周期后开始选股。';
    if (status.source_current === false && !status.frozen_native_review) return resultVersionMessage(status);
    if(filters.origin!=='history'&&filters.signal_period&&status.settings?.frequencies?.length
       &&!status.settings.frequencies.includes(filters.signal_period))
      return '本轮未扫描所选 '+filters.signal_period+' 信号，请核对本轮计算范围。';
    const health=evaluationHealth(status,diagnostics,filters.signal_period);
    if(!candidateCount&&filters.origin!=='history'&&health.incomplete){
      const progress=activeRun(status.status)?'选股正在执行；':'';
      return progress+evaluationMessage(health)+'。'+(health.policy
        ? '当前空结果包含无法判定的周期，不能据此认定市场没有买点。'
        : health.data||health.evaluation?'已核验部分暂未产生可用候选；核验失败的部分不能判为无信号。'
        : health.partial?'已核验部分暂未产生可用候选；证据不足的信号类型仍不能判为无信号。'
        : '行情准备完成并通过核验后才能判断是否有信号。');
    }
    if (activeRun(status.status) && !candidateCount) return '选股正在执行，已完成并通过核验的候选会自动显示。';
    if(!candidateCount&&health.known&&health.processed>0&&health.verified===health.processed)
      return `${health.coverage}；已核验范围内没有符合选股条件的买卖点。`;
    if (!candidateCount)
      return '本轮没有通过核验的买卖点结果，请查看下方数据诊断及选股截止时刻。';
    return '当前过滤条件下没有候选。可重置筛选、切换关注组，或查看上方选股进度及下方数据诊断。';
  }
  const activeRun = status => ['starting','running'].includes(status);
  const EVIDENCE = {formal_center:'正式中枢成立',complete_leave:'离开段完成',complete_first_return:'首次回试完成',core_boundary_held:'回试未返回中枢区间',trend_divergence:'趋势背驰证据',consolidation_divergence:'盘整背驰证据',lower_extreme_retested:'破前极值后的完成回试',first_rebound:'首次反弹',first_retest:'首次回试',lower_level_confirmation:'次级别确认',internal_first_retest:'首次回试位于一类点比较组合内部；二类点可用时刻不早于一类点确认。'};
  Object.assign(EVIDENCE, {
    two_separated_same_grade_centers:'同一趋势中存在同向分离的同级中枢',
    completed_third_class_departure:'末段包含已确认的离开与首次回试',
    new_trend_price_extreme:'末段创出趋势新极值',
    raw_htf_histogram_area_decay:'对应 MACD 同向柱面积衰减',
    adjacent_center_comparison:'比较成员来自相邻中枢及其离开段',
    confirmed_first_class_parent:'一类父点已核验',
    selected_approach_turn_reference:'独立转折的趋势来源已核验',
    first_complete_retest:'第一次完整回试已确认',
    first_retest_consolidation_divergence:'首次回试破极值后的盘整背驰已核验',
    first_retest_held_origin:'首次回试守住原转折极值',
    source_center_turn_proven:'相邻中枢转折及其可知时刻已核验',
    source_single_center_owner:'所属中枢已唯一核验',
    native_center:'本周期最小中枢已形成',
    independent_leave:'独立离开中枢的成员已确认',
    first_complete_return_held_core:'首次完整回试的全部范围位于中枢外',
    user_declared_signal_policy:'按本周期最小中枢口径核验',
    confirmed_first_class_origin:'反转的一类点来源已核验',
    first_reversal_return_held_core:'反向穿越原中枢后的首次完整回试未触及中枢',
    second_third_coincidence:'同一回试同时满足二类和三类条件',
  });
  Object.assign(EVIDENCE,{
    macd_first_contraction:'已收盘 MACD 同向柱首次缩短',
    live_first_return:'首次回试正在形成',core_boundary_currently_held:'当前回试仍在中枢区间外',
    temporary_consolidation_divergence:'暂现盘整背驰，末段尚未完成',temporary_trend_divergence:'暂现趋势背驰，末段尚未完成',
    forming_third_class_departure:'离开段尚在形成',provisional_macd_area_margin:'当前 MACD 面积满足预警余量',first_unfinished_retest_held:'首次回试尚未结束，暂未突破一类点极值',first_unfinished_return_holds_core:'首次返回尚未结束，暂未回到中枢',closed_local_turn:'已收盘K线出现局部转折',conditional_point_preview:'末段尚未确认，当前仅为条件预警',confirmed_first_class_parent:'对应一类点已确认',complete_adjacent_rebound:'相邻反弹段已完成',live_first_pullback:'首次回试正在形成',
    prior_extreme_currently_held:'当前仍守住前一极值',live_width_matched_departure_leg:'正在形成的离开组合与比较组合段数一致',
    live_complete_departure_leg:'完整离开走势的末段仍在形成',complete_entry_departure_legs:'按完整进入段与离开走势比较力度',
    formal_consolidation_prefix:'前序盘整结构已成立',single_center_consolidation:'单中枢盘整结构',formal_trend_prefix:'前序趋势结构已成立',two_separated_centers:'存在两个分离中枢',
    unfinished_segment_participates:'未完成线段参与观察',provisional_center_completion:'中枢结束条件尚待确认',
    strength_source_macd:'以 MACD 比较力度',macd_any_indicator_decay:'MACD 至少一项力度指标减弱',
    macd_histogram_peak_decay:'MACD 柱峰值减弱',macd_histogram_area_decay:'MACD 柱面积减弱',macd_dif_extreme_decay:'DIF 极值减弱',
    comparison_leg_width_1:'进入比较段由 1 段构成',comparison_leg_width_3:'进入比较段由 3 段构成',
    signal_leg_width_1:'离开比较段由 1 段构成',signal_leg_width_3:'离开比较走势由 3 段构成',
    parent_first_class_confirmed:'等待来源一类点确认'
  });
  Object.assign(EVIDENCE, {
    two_separated_same_grade_centers:'两个本周期中枢严格分离',
    completed_third_class_departure:'离开、首次返回及后续离开组合已完成',
    new_trend_price_extreme:'完整比较组合创出同向价格新极值',
    native_macd_histogram_area_decay:'本周期 MACD 同向柱面积缩小',
    raw_htf_histogram_area_decay:'MACD HTF 原始同向柱面积缩小',
    native_center:'本周期中枢已确认', independent_leave:'独立离开段已确认',
    first_complete_return_held_core:'首次完整返回守住中枢边界',
    first_complete_retest_held:'首次完整回试守住一类点极值',
    first_complete_retest_consolidation_divergence:'首次完整回试破前极值，盘整背驰证据成立',
    first_retest_from_price_anchor:'从一类点真实极值检查第一次回试',
    rebound_from_first_extreme:'从一类点实际极值复核了完整反弹或回落及其后的首次回试',
    user_declared_signal_policy:'按本周期已确认线段作为次级成员判定',
    source_center_turn_proven:'中枢转折证据已核验',
    source_single_center_owner:'信号的唯一中枢归属已核验'
  });
  const INTERVALS = {'1m':'1','2m':'2','3m':'3','5m':'5','10m':'10','15m':'15','30m':'30',
    '60m':'60','120m':'120','180m':'180','240m':'240',d:'1D','2d':'2D','3d':'3D',w:'1W',m:'1M'};
  const CHART_COUNTS = {single:1,'horizontal-2':2,'vertical-2':2,'horizontal-7-3':2,three:3,four:4};
  const STRATEGY = '5m_with_1m_confirmation';
  const PERIOD_LINK_HELP = {
    aligned:{label:'联动支持',short:'其他周期提供同向依据',meaning:'较大周期背景或相关小周期信号支持当前买卖方向，且未触发冲突条件。不要求三个周期同时出现买卖点。'},
    turning:{label:'转折候选',short:'较大周期出现转折迹象',meaning:'较大周期尚未明确转为同向，但已出现同向信号或越过参考中枢边界。仍需后续结构确认，不能视为已经反转。'},
    independent:{label:'本周期信号',short:'暂无额外支持或明确冲突',meaning:'其他周期已经核验，但既没有提供额外同向支持，也没有形成明确冲突。当前只依据所选周期的信号。'},
    mixed:{label:'信号分歧',short:'周期之间存在冲突',meaning:'相关周期出现反向信号，或原有支持条件已被当前价格破坏。需要结合下方各周期说明判断冲突来自哪里。'},
    countertrend:{label:'逆向风险',short:'与较大周期方向相反',meaning:'最高参考周期仍与当前买卖方向相反，且尚未满足转折候选条件。例如 5m 出现买点，但 30m 中枢仍向下移动。'},
    insufficient:{label:'联动依据不足',short:'已检查，当前结构不足以判断联动',meaning:'周期数据已读取并核对，但至少一个周期的当前走势尚无充分中枢或有效信号依据。补齐所缺的结构或来源证据后才能重新判断周期关系。这不撤销已通过的主周期与区间确认。'},
    unverified:{label:'联动待核验',short:'周期证据尚未取得或核对未通过',meaning:'至少一个周期还在读取计算、缺少可用数据，或数据时点和价格口径未通过核对。这不等于当前周期没有买卖点。'}
  };
  function higherContextMeaning(context) {
    return PERIOD_LINK_HELP[context?.category]?.meaning||'等待对应周期的证据核验。';
  }
  function periodLinkPlan(period) {
    return period+' 信号按该周期的已收盘 K 线独立确认。';
  }
  function operatingText(row) {
    if(row.operating_role==='independent')return row.frequency+' 独立信号';
    const role={trade:'5m 交易级别',short_term:'1m 短差级别',background:'30m 大级别背景'}[row.operating_role];
    const background=row.background_30m;
    const direction={up:'中枢上移',down:'中枢下移',range:'中枢震荡',unknown:'待核验'};
    const alignment={aligned:'顺势',countertrend:'逆势风险',range:'震荡背景',unverified:'背景待核验'};
    return [role,background?`30m ${direction[background.direction]||'待核验'} · ${alignment[background.alignment]||'背景待核验'}`:''].filter(Boolean).join(' · ');
  }
  function higherContextText(context) {
    if(context?.schema==='native-period-link-v1') {
      const peers=(context.periods||[]).filter(p=>p.role!=='main').slice().reverse();
      const definition=PERIOD_LINK_HELP[context.category];
      return [(definition?.label||context.label||'联动待核验')+(definition?'：'+definition.short:''),...peers.map(p=>p.frequency+' '+p.label)].join(' · ');
    }
    return '联动待核验：等待对应周期的证据';
  }
  function higherContextDetail(context) {
    if(context?.schema==='native-period-link-v1') {
      const roles={main:'操作周期',background:'背景',timing:'细化定位'};
      const periods=(context.periods||[]).slice().reverse().map(p=>
        p.frequency+' '+roles[p.role]+'：'+p.label+(p.anchor_aligned?'（拐点同价同窗，区间证据另核验）':'')+(p.source_closed_at?'，截止 '+date(p.source_closed_at):''));
      return [context.label,higherContextMeaning(context),...periods,...(context.notes||[])].join('；');
    }
    return higherContextText(context);
  }
  const isWaiting = row => !!row.trade_confirmation_pending||['approaching','formed','observed','entry_pending'].includes(row.stage);
  const pointStage = row => row.point?.status || row.stage;
  const LOWER_REASONS = {
    LOWER_NO_CORRESPONDING_STRUCTURE:'区间内没有对应的已确认结构',
    LOWER_PIVOT_WINDOW_MISMATCH:'下级拐点不在目标 5m K 线内',
    LOWER_PIVOT_PRICE_MISMATCH:'上下级拐点价格不一致',
    LOWER_LEGS_OUTSIDE_INTERVAL:'比较腿超出对应区间',
    LOWER_HISTORY_INCOMPLETE:'1m 历史未覆盖对应区间',
    LOWER_CONTEXT_MISMATCH:'周期数据的时点或价格基准不一致',
    MAIN_INTERVAL_UNAVAILABLE:'主周期区间证据暂不完整',
    LOWER_INTERNAL_COMPARISON_UNAVAILABLE:'内部力度比较暂未完成核验',
    LOWER_INTERNAL_STROKE_UNAVAILABLE:'笔级内部价格证据暂未完成核验',
    LOWER_DATA_ERROR:'1m 数据暂不可用',DATA_GAPS:'1m 行情有缺口',STALE_DATA:'1m 行情未更新到截止时刻'
    ,CLOSING_BAR_UNVERIFIED:'末根 1m K 线尚未通过完成核验'
  };
  function lowerConfirmationText(row) {
    const n=row.nested_confirmation||{};
    if(row.trade_confirmation_pending)return '旧规则证据，待按当前规则核验';
    if(n.state==='confirmed')return '已确认'+(n.evidence_type==='internal_stroke_divergence'?' · 笔级内部力度比较':n.evidence_type==='internal_divergence'?' · 内部力度比较':n.evidence_type==='native_point'?' · 买卖点证据':'');
    if(n.check_state==='no_match')return '已检查未匹配：'+(LOWER_REASONS[n.assessment?.reason]||'对应区间条件未齐');
    if(n.check_state==='replay_failed')return '回放核验未通过';
    if(n.check_state==='not_checked')return '尚未检查对应区间';
    if(n.state==='unavailable')return '数据待补齐'+(n.data_errors?.length?'：'+n.data_errors.map(r=>LOWER_REASONS[r]||r).join('、'):'');
    return '等待确认';
  }
  function lowerEvidenceKind(row) {
    const nested=row.nested_confirmation||{};
    return nested.evidence_type||(nested.divergence?'internal_divergence':nested.point?'native_point':null);
  }
  function lowerEvidenceClock(row) {
    const nested=row.nested_confirmation||{},witness=nested.point||nested.divergence;
    return nested.evidence_available_at??witness?.available_at??null;
  }
  function jointClockText(row) {
    if(row.historical_only)return '历史记录，不参与当前联合条件';
    if(row.trade_confirmation_pending||row.stage!=='confirmed'||pointStage(row)!=='confirmed'
        ||row.nested_confirmation?.state!=='confirmed')return '联合条件尚未齐备';
    return Number.isFinite(row.selection_available_at)
      ?`联合条件齐备 ${date(row.selection_available_at)}`:'联合条件齐备时刻待核验';
  }
  function lowerEvidencePurpose(row) {
    const kind=lowerEvidenceKind(row);
    if(!['internal_divergence','internal_stroke_divergence'].includes(kind))return '';
    const nested=row.nested_confirmation,period=nested.frequency||'1m';
    const macd=nested.strength_frequency||nested.divergence?.strength_frequency;
    return `${period} ${kind==='internal_stroke_divergence'?'笔级':'线段'}内部力度比较${macd?`，使用 ${macd} MACD`:'，MACD 周期待核对'}。`+
      (kind==='internal_stroke_divergence'?'这是完成笔的区间内证据，不是独立的 1m 趋势一类点。':'')+
      '用途为目标区间的历史确认依据。';
  }
  function firstCenterVerified(row) {
    if(row.point?.evidence_scope!=='native_center_signal')return row.point?.center_ordinal===1;
    const sequence=row.center_sequence,point=row.point,witness=sequence?.origin_witness;
    return sequence?.schema==='native-first-center-sequence-v2'&&sequence.state==='first'&&sequence.ordinal===1
      &&sequence.center_id===point.center_id&&sequence.known_at===point.available_at
      &&sequence.direction===(point.point_type==='3sell'?'down':'up')
      &&witness?.kind==='opposite_departure_and_separated_centers'
      &&sequence.origin_center_id===point.center_id&&sequence.preceding_center_ids?.length===0;
  }
  function centerSequenceText(row) {
    const point=row.point||{},sequence=row.center_sequence;
    if(point.evidence_scope!=='native_center_signal')return point.center_ordinal?`${point.side==='sell'?'向下':'向上'}序列第 ${point.center_ordinal} 个中枢`:'';
    if(!['3buy','3sell'].includes(point.point_type))return '';
    if(!sequence||sequence.schema!=='native-first-center-sequence-v2'||sequence.state==='unverified'
      ||sequence.center_id!==point.center_id||sequence.known_at!==point.available_at)return '中枢序号未确定';
    const direction=sequence.direction==='down'?'下跌':'上涨';
    if(firstCenterVerified(row))return `${direction}操作段首中枢 · 序列已核验`;
    if(sequence.state!=='later')return '中枢序号未确定';
    return sequence.ordinal?`${direction}操作段第 ${sequence.ordinal} 个中枢`:`前面已有 ${Math.max(1,(sequence.minimum_ordinal||2)-1)} 个同向中枢`;
  }
  const admissionStage = row => row.historical_only?'historical':row.trade_confirmation_pending?'approaching':
    pointStage(row)==='confirmed'?(row.stage||'confirmed'):pointStage(row);
  const mainOnlyBuy = row => row.confirmation_mode==='nonholding_5m_buy';
  const stageLabel = row => row.historical_only?'历史已确认 · 已退出':row.trade_confirmation_pending?'旧规则 · 待区间复核':row.operating_role==='independent'?(STAGES[admissionStage(row)]||admissionStage(row)):row.operating_role==='trade'
    ? (row.stage==='confirmed'?(mainOnlyBuy(row)?'非持仓 · 5m 买点已确认':'联合条件齐备'):row.stage==='approaching'
      ? (pointStage(row)==='confirmed'?'5m 已确认 · 待 1m 确认':'5m 结构待确认'):STAGES[row.stage]||row.stage)
    : row.operating_role==='short_term'?`短差 · ${STAGES[row.stage]||row.stage}`
    : row.stage==='entry_pending'?STAGES.entry_pending:STAGES[pointStage(row)]||pointStage(row);
  const MISSING = {terminal_unit_locked:'等待末段完成并锁定',unfinished_segment_lock:'等待未完成线段锁定',formal_center_confirmation:'等待中枢正式确认',lower_1m_confirmation:'等待对应区间内的 1m 买卖点或内部力度比较证据'};
  const date = value => value ? new Date(typeof value === 'number' ? value * 1000 : value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}) : '—';
  function cutoffSummary(status) {
    const markets = {a:'A 股',us:'美股',hk:'港股',currency:'合约',currency_spot:'现货',fx:'外汇',ny_futures:'纽约期货',futures:'国内期货'};
    if (status.market_cutoffs) {
      return Object.entries(status.market_cutoffs).flatMap(([market,periods]) =>
        Object.entries(periods||{}).map(([frequency,closed]) => {
          const prefix=`${markets[market]||market} ${frequency}`;
          const check=status.market_freshness?.[market]?.[frequency];
          if(!Number.isFinite(closed))return `${prefix}：${check?.state==='pending'||activeRun(status.status)?'等待行情截止记录':'未取得有效截止时间'}`;
          const labels={cutoff_current:'截止时间已核对',stale:'已有更新的 K 线',unknown:`时效未核对${check?.message?'：'+check.message:''}`};
          return `${prefix} 截止 ${date(closed)}${labels[check?.state]?`（${labels[check.state]}）`:''}`;
        }));
    }
    return Object.entries(status.cutoffs||{}).map(([frequency,closed]) => `${frequency} 截止 ${date(closed)}`);
  }
  const price = globalThis.PointExitInfo?.price || (value => value == null ? '—' : String(value));
  const rateText = value => `${Number(value)>0?'+':''}${Number(value).toFixed(2)}%`;
  const knownRate = rate => rate !== null && rate !== undefined && rate !== '' && Number.isFinite(Number(rate));
  function quoteStale(quote) {
    const age=Date.now()-quote?.received_at;
    return !!quote?.stale || Number.isFinite(quote?.received_at)&&(age<0||age>=30000);
  }
  function quoteText(quote) {
    if (!quote) return '行情待更新';
    const rate = knownRate(quote.rate) ? rateText(quote.rate) : '涨跌幅暂缺';
    const value = `${price(quote.price)} · ${rate}`;
    return quoteStale(quote)?`上次报价 ${value}（待更新）`:value;
  }
  function chartPeriods(row, frequency, layout, settings={}) {
    const focus = INTERVALS[frequency] ? frequency : '5m';
    const order = row.nested_confirmation ? ['5m','1m','30m','d'] : ['30m','5m','1m','d'];
    const defaults=[focus, ...order.filter(f => f !== focus)].slice(0,CHART_COUNTS[layout]||1);
    return defaults.map((period,index)=>index===0?focus:
      Object.keys(INTERVALS).find(f=>INTERVALS[f]===settings[`${row.market||'a'}_interval_${index+1}`])||period);
  }
  function chartUrl(row, frequency='5m', layout='single', periods=chartPeriods(row,frequency,layout)) {
    const count = CHART_COUNTS[layout] || 1;
    return '/?' + new URLSearchParams({market:row.market || 'a',code:row.code,layout:count===1?'single':layout,
      frequency:periods[0],intervals:periods.slice(0,count).map(f=>INTERVALS[f]).join(','),chart_sidebar:'collapsed',workspace_layout:'1'});
  }
  function evidenceUrl(row, source, frequency=row.frequency) {
    return '/screening/evidence?' + new URLSearchParams({source,code:row.code,frequency,point:row.point.point_id,...(row.market&&row.market!=='a'?{market:row.market}:{})});
  }
  const POINT_PERIODS = ['5m','30m'];
  const POLICY = 'independent_5m_30m_v1';
  const MARKET_NAMES = {a:'A 股',us:'美股',hk:'港股',futures:'国内期货',ny_futures:'纽约期货',fx:'外汇',currency:'数字货币合约',currency_spot:'数字货币现货'};
  function normalizeSignalFilter(filters) {
    const period=POINT_PERIODS.includes(filters?.signal_period)?filters.signal_period:'5m';
    const points=Array.isArray(filters?.signal_points)?filters.signal_points:Object.keys(POINTS);
    return {signal_period:period,signal_points:Object.keys(POINTS).filter(point=>points.includes(point))};
  }
  function periodPointConditions(filters) {
    const normalized=normalizeSignalFilter(filters);
    return normalized.signal_points.map(point=>({frequency:normalized.signal_period,point}));
  }
  function applySignalPreset(filters, preset) {
    const normalized=normalizeSignalFilter(filters);
    if(['all','buy','sell','none'].includes(preset))normalized.signal_points=Object.keys(POINTS)
      .filter(point=>preset==='all'||(preset==='buy'||preset==='sell')&&point.endsWith(preset));
    return normalized;
  }
  function setSignalPeriod(filters, period) {
    const normalized=normalizeSignalFilter(filters);
    if(POINT_PERIODS.includes(period))normalized.signal_period=period;
    return normalized;
  }
  function currentPeriodRow(row, source) {
    return !row.refresh_state && (!row.result_source || row.result_source===source);
  }
  function filterClock(row,basis='structure') {
    if(row.filter_facts)return row.filter_facts.times?.[basis]??null;
    if(basis==='anchor')return row.point?.anchor_at??null;
    if(basis==='trade')return admissionStage(row)==='confirmed'?(row.selection_available_at??row.point?.available_at??null):null;
    return pointStage(row)==='confirmed'?(row.point?.available_at??null):null;
  }
  function filterAge(row,basis='structure') {
    if(row.filter_facts)return row.filter_facts.ages?.[basis]??null;
    return basis==='structure'?row.confirmation_age_sessions??null:basis==='anchor'?row.anchor_age_sessions??null:null;
  }
  function absoluteDistance(row) {
    if(row.filter_facts)return Number.isFinite(row.filter_facts.absolute_distance_pct)?row.filter_facts.absolute_distance_pct:null;
    if(Number.isFinite(row.latest_price)&&Number.isFinite(row.point?.anchor_price)&&row.point.anchor_price>0)
      return Math.abs(row.latest_price/row.point.anchor_price-1)*100;
    return Number.isFinite(row.gain_pct)?Math.abs(row.gain_pct):null;
  }
  function filterRows(rows, filters, reviewed={}, sectorNames={}, source=null) {
    const query = (filters.query || '').trim().toLowerCase();
    const conditions=periodPointConditions(filters);
    const visible=rows.filter(row => {
      const point = row.point || {};
      const historical=row.origin==='history'&&row.historical_only===true;
      if(historical!== (filters.origin==='history'))return false;
      if(historical&&filters.history_reason&&filters.history_reason!=='all'&&!row.history?.reasons?.includes(filters.history_reason))return false;
      if(row.origin!=='watchlist') {
        if(!conditions.some(condition=>condition.frequency===row.frequency&&condition.point===point.point_type))return false;
        if(['invalidated','closed','left'].includes(row.stage)||['invalidated','closed','left'].includes(pointStage(row)))return false;
        // 保留的记录属于历史背景信息，具有原有的标签属性，并且采用只读处理方式。所有控件都遵循相同的生命周期政策。
        if(row.refresh_state) {
          if(filters.include_previous===false||!['pending','limited'].includes(row.refresh_state))return false;
        } else if(!currentPeriodRow(row,source)||row.evidence_available===false)return false;
      }
      if (filters.market !== 'all' && row.market !== filters.market) return false;
      if (filters.origin === 'screening' && row.origin === 'watchlist') return false;
      if (filters.origin === 'watchlist' && row.origin !== 'watchlist') return false;
      const higher = Object.prototype.hasOwnProperty.call(PERIOD_LINK_HELP,row.higher_context?.category)
        ?row.higher_context.category:'unverified';
      if (filters.higher && filters.higher !== 'all' && higher !== filters.higher) return false;
      if (filters.background && filters.background !== 'all' &&
          (row.background_30m?.alignment||'unverified') !== filters.background) return false;
      if (filters.sector === '__unclassified__') {
        if ((row.sectors || []).some(id=>sectorNames[id])) return false;
      } else if (filters.sector && !(row.sectors || []).includes(filters.sector)) return false;
      if (filters.review === 'reviewed' && !reviewed[row.id]) return false;
      if (filters.review === 'pending' && (reviewed[row.id] || row.origin === 'watchlist')) return false;
      if (filters.stage === 'confirmed' && (row.trade_confirmation_pending||!['confirmed','triggered','executable'].includes(row.stage))) return false;
      if (filters.stage === 'forming' && !isWaiting(row)) return false;
      if (filters.stage === 'tracking' && !['monitoring','active'].includes(row.stage)) return false;
      const risk=row.operational_macd_risk?.risk_filter_state;
      if (filters.risk === 'not_triggered' && risk !== 'basic_zero_axis_risk_not_triggered') return false;
      if (filters.risk === 'avoid' && risk !== 'basic_avoid_on_selected_period') return false;
      if (filters.risk === 'pending' && !['pending_frozen_evidence','pending_indicator_evidence',
          'selected_period_zero_axis_boundary_pending'].includes(risk)) return false;
      if (row.origin !== 'watchlist') {
        const main=admissionStage(row);
        if (filters.point_status === 'confirmed' && main !== 'confirmed') return false;
        if (filters.point_status === 'main_confirmed' && pointStage(row) !== 'confirmed') return false;
        if (filters.point_status === 'waiting_lower' && !(row.frequency==='5m'&&pointStage(row)==='confirmed'&&main!=='confirmed')) return false;
        if (filters.point_status === 'main_forming' && pointStage(row)==='confirmed') return false;
        if (filters.point_status === 'forming' && !['approaching','formed','observed'].includes(main)) return false;
        if (filters.lower_status && filters.lower_status !== 'all' &&
            (row.nested_confirmation?.check_state||row.nested_confirmation?.state) !== filters.lower_status) return false;
        if (filters.center_order === 'verified_first' && ['3buy','3sell'].includes(point.point_type) && !firstCenterVerified(row)) return false;
        const age=filterAge(row,filters.time_basis||'structure');
        if (filters.age !== undefined && filters.age !== 'all' &&
            (!Number.isInteger(age) || age > Number(filters.age))) return false;
        if (filters.gain !== undefined && filters.gain !== 'all' &&
            (absoluteDistance(row)===null || absoluteDistance(row)>Number(filters.gain))) return false;
      }
      const searchable = [row.code,row.name,row.market,...(row.sectors || []).map(id=>sectorNames[id])].join(' ').toLowerCase();
      return !query || searchable.includes(query);
    });
    const newest=(a,b)=>(filterClock(b,filters.time_basis||'structure')||0)-(filterClock(a,filters.time_basis||'structure')||0);
    const rowGroup=row=>row.origin==='watchlist'?2:row.refresh_state?1:0;
    if (filters.sort === 'distance') visible.sort((a,b) =>
      rowGroup(a)-rowGroup(b)||(absoluteDistance(a)??Infinity)-(absoluteDistance(b)??Infinity)||newest(a,b));
    if(filters.sort==='recent')visible.sort((a,b)=>rowGroup(a)-rowGroup(b)||newest(a,b));
    if(filters.sort==='linkage')visible.sort((a,b)=>rowGroup(a)-rowGroup(b)||
      (a.higher_context?.priority??5)-(b.higher_context?.priority??5)||
      newest(a,b));
    return visible;
  }
  function pageRows(rows, page=1, size=50) {
    const pages=Math.max(1,Math.ceil(rows.length/size));
    page=Math.max(1,Math.min(pages,page));
    const start=(page-1)*size,end=Math.min(start+size,rows.length);
    return {rows:rows.slice(start,end),page,pages,start,end,total:rows.length};
  }
  function sectorLevel(sector) {
    const id=String(sector?.id||'');
    return id.startsWith('qmt-gics3:')?'industry':id.startsWith('qmt-gics4:')?'subindustry':'other';
  }
  function sectorSummary(sectors, rows, filters, reviewed={}, source=null) {
    const names=Object.fromEntries(sectors.map(sector=>[sector.id,sector.name]));
    const makeStats=()=>({current:new Set(),buy:new Set(),sell:new Set(),retained:new Set(),watch:new Set(),signals:0,latest:0});
    const totals=makeStats(),unclassified=makeStats(),groups=new Map(sectors.map(sector=>[sector.id,makeStats()])),seen=new Set();
    const timestamp=row=>[row.selection_available_at,row.point?.available_at].find(value=>Number.isFinite(value)&&value>0)||0;
    const matched=filterRows(rows,{...filters,sector:'',sort:'recent'},reviewed,names,source);
    for(const row of matched){
      const kind=row.origin==='watchlist'?'watch':row.refresh_state?'retained':'current';
      if(kind==='current'&&!['confirmed','approaching'].includes(pointStage(row)))continue;
      const identity=row.id||JSON.stringify([row.market,row.code,row.frequency,row.origin,row.refresh_state,
        row.point?.point_id||row.point?.point_type,row.point?.available_at]);
      if(seen.has(identity))continue;
      seen.add(identity);
      const symbol=JSON.stringify([row.market,row.code]);
      const add=stats=>{
        stats[kind].add(symbol);
        if(kind==='current'){
          stats.signals++;stats.latest=Math.max(stats.latest,timestamp(row));
          stats[row.point.point_type.endsWith('buy')?'buy':'sell'].add(symbol);
        }
      };
      add(totals);
      if(!(row.sectors||[]).some(id=>groups.has(id)))add(unclassified);
      for(const id of new Set(row.sectors||[]))if(groups.has(id))add(groups.get(id));
    }
    const values=stats=>({current_symbols:stats.current.size,current_signals:stats.signals,buy_symbols:stats.buy.size,
      sell_symbols:stats.sell.size,retained_symbols:stats.retained.size,watch_symbols:stats.watch.size,latest_at:stats.latest});
    const ranked=sectors.map(sector=>({...sector,level:sectorLevel(sector),...values(groups.get(sector.id))}));
    const tier=sector=>sector.current_symbols?3:sector.retained_symbols?2:sector.watch_symbols?1:0;
    ranked.sort((a,b)=>tier(b)-tier(a)||
      (tier(a)===3?(b.latest_at-a.latest_at||b.current_symbols-a.current_symbols):
        tier(a)===2?b.retained_symbols-a.retained_symbols:tier(a)===1?b.watch_symbols-a.watch_symbols:0)||
      String(a.name||'').localeCompare(String(b.name||''),'zh-CN')||String(a.id).localeCompare(String(b.id)));
    return {sectors:ranked,totals:values(totals),unclassified:values(unclassified)};
  }
  function defaultFilters(origin='screening') {
    return {query:'',market:'all',origin,review:'all',stage:'all',risk:'all',sector:'',
      point_status:'all',lower_status:'all',higher:'all',background:'all',time_basis:'structure',history_reason:'all',center_order:'all',age:'all',gain:'all',sort:'recent',
      ...normalizeSignalFilter(),include_previous:true};
  }
  function viewFilters(origin='screening',period='5m') {
    const filters={...defaultFilters(origin),signal_period:period};
    if(origin==='history')Object.assign(filters,{signal_points:['1buy','1sell'],include_previous:false});
    return filters;
  }
  function filterDiagnostics(rows, filters, reviewed={}, sectorNames={}, source=null) {
    const origin=filters.origin==='history'?'history':'screening',period=filters.signal_period||'5m';
    const defaults={...viewFilters(origin,period),include_previous:false};
    const current=rows.filter(row=>!row.refresh_state&&row.origin!=='watchlist');
    const count=value=>filterRows(current,value,reviewed,sectorNames,source).length;
    const available=count(defaults),matching=count({...filters,include_previous:false});
    const periods=Object.fromEntries(POINT_PERIODS.map(frequency=>[frequency,
      count({...defaults,signal_period:frequency})]));
    const retained=rows.filter(row=>row.refresh_state&&row.origin!=='watchlist');
    const previousPeriods=Object.fromEntries(POINT_PERIODS.map(frequency=>[frequency,
      filterRows(retained,{...defaults,signal_period:frequency,include_previous:true},reviewed,sectorNames,source).length]));
    const fields=[['market','市场'],['signal_points','买卖点类型'],['point_status','确认状态'],
      ['lower_status','1m 确认'],['background','30m 背景'],['higher','周期联动'],['sector','板块'],
      ['query','名称／代码搜索'],['review','人工复核状态'],['center_order','首中枢'],
      ['age','时间范围'],['gain','距拐点幅度'],['stage','信号阶段'],['risk','风险条件'],['history_reason','退出原因']];
    const steps=[];let applied={...defaults,time_basis:filters.time_basis||'structure'},previous=available;
    for(const [key,label] of fields){
      if(filters[key]===undefined||JSON.stringify(filters[key])===JSON.stringify(defaults[key]))continue;
      applied={...applied,[key]:filters[key]};const remaining=count(applied);
      if(remaining<previous)steps.push({key,label,before:previous,after:remaining});
      previous=remaining;
    }
    return {period,available,matching,periods,previousPeriods,steps};
  }
  function normalizeViewState(saved) {
    const result={filters:defaultFilters(),watch_group:''};
    if(!saved||![1,2,3,4,5].includes(saved.version)||!saved.filters||typeof saved.filters!=='object'||Array.isArray(saved.filters))return result;
    const input=saved.filters,filters=result.filters;
    const enums={market:['all',...Object.keys(MARKET_NAMES)],origin:['screening','all','watchlist','history'],review:['all','pending','reviewed'],
      center_order:['all','verified_first'],age:['all','0','1','2','3','4','5'],gain:['all','1','3','5'],sort:['linkage','recent','distance'],
      time_basis:['structure','trade','anchor'],background:['all','aligned','countertrend','range','unverified'],
      history_reason:['all','FIRST_ADVANCED_TO_SECOND','CONFIRMING_SEGMENT_COMPLETED'],
      lower_status:['all','confirmed','no_match','unavailable','replay_failed','not_checked']};
    for(const [key,values] of Object.entries(enums))if(values.includes(input[key])&&!(key==='sort'&&saved.version<4&&input[key]==='recent'))filters[key]=input[key];
    if(saved.version>=4&&['all','aligned','turning','countertrend','mixed','independent','insufficient','unverified'].includes(input.higher))filters.higher=input.higher;
    if(saved.version>=2)Object.assign(filters,normalizeSignalFilter(input));
    else if(input.signal_selection&&typeof input.signal_selection==='object'&&!Array.isArray(input.signal_selection)){
      // 之前的视图可能包含多个时间段；请恢复准确的一个时间段。
      const legacy=input.signal_selection;
      const points=period=>Object.keys(POINTS).filter(point=>Array.isArray(legacy[period])&&legacy[period].includes(point));
      const period=POINT_PERIODS.find(value=>points(value).length);
      Object.assign(filters,{signal_period:period||'5m',signal_points:points(period||'1m')});
    }
    if(typeof input.include_previous==='boolean')filters.include_previous=input.include_previous;
    if(saved.version>=3&&['all','forming','main_confirmed','confirmed','waiting_lower','main_forming'].includes(input.point_status))filters.point_status=input.point_status;
    for(const [key,limit] of [['query',200],['sector',200]])
      if(typeof input[key]==='string')filters[key]=input[key].trim().slice(0,limit);
    if(typeof saved.watch_group==='string')result.watch_group=saved.watch_group.trim().slice(0,100);
    for(const key of ['background','lower_status','higher'])filters[key]='all';
    if(filters.sort==='linkage')filters.sort='recent';
    if(!['all','confirmed'].includes(filters.point_status))filters.point_status='all';
    if(saved.version===5){
      if(!['screening','history'].includes(filters.origin))filters.origin='screening';
      if(filters.point_status==='forming')filters.point_status='all';
      if(filters.origin==='history'){
        filters.signal_points=filters.signal_points.filter(p=>['1buy','1sell'].includes(p));
        Object.assign(filters,{point_status:'all',gain:'all',background:'all',higher:'all',lower_status:'all',center_order:'all',include_previous:false});
        if(filters.time_basis==='trade')filters.time_basis='structure';
        if(filters.sort!=='recent')filters.sort='recent';
      }
      if(saved.views&&typeof saved.views==='object'&&!Array.isArray(saved.views)){
        result.views={};
        for(const key of ['screening:5m','screening:30m','history:5m','history:30m'])if(saved.views[key])
          result.views[key]=normalizeViewState({version:5,filters:saved.views[key]}).filters;
      }
    }
    return result;
  }
  function hasFilterChanges(filters) {
    const defaults=viewFilters(filters.origin==='history'?'history':'screening',filters.signal_period);
    return Object.keys(defaults).some(key=>key==='signal_points'
      ?JSON.stringify(normalizeSignalFilter(filters).signal_points)!==JSON.stringify(defaults.signal_points)
      :filters[key]!==defaults[key]);
  }
  function advancedFilterCount(filters) {
    const defaults=viewFilters(filters.origin==='history'?'history':'screening',filters.signal_period);
    return ['sector','review','center_order','age','gain','sort','higher','background','time_basis','history_reason','lower_status','include_previous']
      .filter(key=>filters[key]!==defaults[key]).length;
  }
  function boot() {
    const $ = id => document.getElementById(id);
    if (!$('dashboard-panel')) return;
    const phone=!!globalThis.WorkspaceDevice?.isPhone;
    const periodButtons=Array.from(document.querySelectorAll('[data-frequency]'));
    const viewUser=document.querySelector('main')?.dataset.user||'';
    const viewKey=viewUser?`screening-view:v5:${encodeURIComponent(viewUser)}`:null;
    let savedView=normalizeViewState(null);
    if(viewKey)try{
      const current=sessionStorage.getItem(viewKey);
      const previous=current==null?(sessionStorage.getItem(`screening-view:v4:${encodeURIComponent(viewUser)}`)??sessionStorage.getItem(`screening-view:v3:${encodeURIComponent(viewUser)}`)):null;
      const older=current==null&&previous==null?sessionStorage.getItem(`screening-view:v2:${encodeURIComponent(viewUser)}`):null;
      const raw=current??previous??older??sessionStorage.getItem(`screening-view:v1:${encodeURIComponent(viewUser)}`);
      if(raw&&raw.length<=10000){
        const prior=JSON.parse(raw);savedView=normalizeViewState(prior);
        if(prior.version<5){
          if(savedView.filters.origin==='history')savedView.filters=viewFilters('history');
          else{
            savedView.filters.origin='screening';savedView.filters.sort='recent';savedView.filters.age='all';
            if(savedView.filters.point_status==='forming')savedView.filters.point_status='all';
          }
        }
      }
    }catch(_){/* 私有的或无法访问的浏览器商店不得进行拦截或过滤操作。 */}
    const state = {data:null,serial:0,version:'',rows:[],selected:null,watch:[],quotes:new Map(),
      reviews:{latest:{},history:[]},reviewsReadySource:null,drafts:new Map(),filters:savedView.filters,views:savedView.views||{},
      frequency:'5m',sectorPage:1,sectorLevel:'industry',sectorMatchesOnly:true,sectorInitialized:false,sectorScope:'',sectorCache:null,
      queuePage:1,previousPage:1,previousPhase:'',chartKey:'',chartVisible:typeof window==='undefined'||typeof IntersectionObserver==='undefined',quoteRequests:new Map(),watchSerial:0,
      details:new Map(),detailPending:new Set(),detailRetries:new Map(),detailSerial:0,
      selectionRestore:{active:true,source:null,id:null},
      watchGroup:'',preferredWatchGroup:savedView.watch_group,watchGroupsReady:false,watchLoaded:false,watchLoading:false,watchError:'',availableGroups:null,scanGroups:[],groupCatalogError:'',
      mutationPending:false,refreshPending:false,exportPending:false,settingsInitialized:false,settingsEdited:false,
      reviewsLoadedSource:null,reviewSerial:0,reviewWriteEpoch:0,savingReview:false,
      stopChartSync:null,chartPeriods:[],fullChartPreviousList:null,queuePageSize:phone?25:50};
    const filterControls=[['market-filter','market'],['review-filter','review'],['point-status-filter','point_status'],
      ['time-basis-filter','time_basis'],['history-reason-filter','history_reason'],['center-order-filter','center_order'],['age-filter','age'],['gain-filter','gain'],['sort-filter','sort']];
    function viewBucket(filters){return (filters.origin==='history'?'history':'screening')+':'+filters.signal_period;}
    function syncFilterControls(){
      if(!Array.from($('age-filter').options).some(option=>option.value===state.filters.age)){
        const option=node('option',state.filters.age==='all'?'本轮覆盖范围内全部':`最近 ${Number(state.filters.age)+1} 个交易日`);
        option.value=state.filters.age;$('age-filter').append(option);
      }
      for(const [id,key] of filterControls)$(id).value=state.filters[key];
      $('signal-search').value=state.filters.query;$('include-previous').checked=state.filters.include_previous;
    }
    function switchResultView(origin,period=state.filters.signal_period){
      if(state.filters.origin===origin&&state.filters.signal_period===period)return;
      state.views[viewBucket(state.filters)]=JSON.parse(JSON.stringify(state.filters));
      const key=origin+':'+period;
      let next=state.views[key]||viewFilters(origin,period);
      // 首次访问时继承；后续切换恢复整个保存的视图。
      if(!state.views[key]&&origin==='screening'&&state.filters.origin==='screening'){
        next={...state.filters,signal_period:period,lower_status:'all'};
      }
      state.filters=normalizeViewState({version:5,filters:next}).filters;
      cancelSelectionRestore();clearSelection();state.queuePage=1;syncFilterControls();renderQueue({userAction:true});
    }
    function persistView() {
      if(!viewKey)return;
      try {
        state.views[viewBucket(state.filters)]=JSON.parse(JSON.stringify(state.filters));
        const view=normalizeViewState({version:5,filters:state.filters,views:state.views,watch_group:state.watchGroup||state.preferredWatchGroup});
        sessionStorage.setItem(viewKey,JSON.stringify({version:5,...view}));
      }catch(_){/* 过滤功能在浏览器存储空间满或被禁用时仍可正常使用。 */}
    }
    try {
      state.workspaceSettings=JSON.parse(globalThis.AccountPreferences?.getItem('tv_chart')||'{}');
      if(CHART_COUNTS[state.workspaceSettings.chart_layout_type])$('chart-layout').value=state.workspaceSettings.chart_layout_type;
    }catch(_){state.workspaceSettings={};}
    if(phone){
      $('chart-layout').value='single';
      if($('chart-layout').parentElement)$('chart-layout').parentElement.hidden=true;
      const dashboard=$('dashboard-panel'),workspace=$('workspace'),tabs=$('mobile-workspace-tabs');
      if(dashboard?.insertBefore&&workspace&&tabs){
        dashboard.insertBefore(tabs,dashboard.firstChild);
        dashboard.insertBefore(workspace,tabs.nextSibling);
        const filters=document.querySelector('.chart-filters');
        if(filters)dashboard.insertBefore(filters,workspace);
        const actions=document.createElement('details'),actionTitle=document.createElement('summary');
        actions.className='mobile-screening-actions';actionTitle.textContent='选股与自选 · ';
        if($('run-status'))actionTitle.append($('run-status'));
        actions.append(actionTitle);
        for(const element of [document.querySelector('.statusbar'),$('screen-settings'),document.querySelector('.auxiliary-panels')]){
          if(element)actions.append(element);
        }
        dashboard.insertBefore(actions,tabs);
        const pager=$('queue-prev').parentElement;
        if(pager)$('signal-list').parentElement.insertBefore(pager,$('signal-list'));
        const toolbar=document.querySelector('.chart-toolbar');
        if(toolbar?.parentElement){
          const options=document.createElement('details'),summary=document.createElement('summary');
          options.className='mobile-chart-options';summary.textContent='图表选项';
          toolbar.parentElement.insertBefore(options,toolbar);options.append(summary,toolbar);
        }
      }
    }
    function mobileView(view){
      if(!phone)return;
      if(view==='list'&&document.body.classList.contains('theater'))theater(false);
      $('workspace').setAttribute('data-mobile-view',view);
      const filters=document.querySelector('.chart-filters');if(filters)filters.hidden=view==='chart';
      for(const name of ['list','chart'])$('mobile-'+name+'-tab')?.setAttribute('aria-selected',String(name===view));
      if(view==='chart'){activateChart();if(state.selected)renderChart();scheduleChartFit();}
      $('mobile-workspace-tabs')?.scrollIntoView?.({block:'start'});
    }
    $('mobile-list-tab')?.addEventListener('click',()=>mobileView('list'));
    $('mobile-chart-tab')?.addEventListener('click',()=>mobileView('chart'));
    $('mobile-back-to-list')?.addEventListener('click',()=>mobileView('list'));
    function node(tag, text, className) { const el=document.createElement(tag); if(text!==undefined)el.textContent=text;if(className)el.className=className;return el; }
    function renderQuote(element,quote) {
      if(!quote){element.textContent='行情待更新';return;}
      const rate=quote.rate,known=knownRate(rate),stale=quoteStale(quote);
      const change=node('span',known?rateText(rate):'涨跌幅暂缺',
        stale?'quote-neutral':known&&Number(rate)>0?'quote-up':known&&Number(rate)<0?'quote-down':'quote-neutral');
      element.replaceChildren(node('span',`${stale?'上次报价 ':''}${price(quote.price)} · `),change);
      if(stale)element.append(node('small','（待更新）','quote-neutral'));
    }
    function message(text) {$('page-message').textContent=text;$('page-message').hidden=!text;$('page-message').classList.toggle('is-loading',text===RESULTS_LOADING);}
    async function api(url, body, form=false) {
      const headers = body === undefined ? {} : {'X-CSRFToken':document.querySelector('meta[name=csrf-token]').content};
      if (body !== undefined && !form) headers['Content-Type']='application/json';
      try {
        const response = await fetch(url,{credentials:'same-origin',cache:'no-store',headers,
          ...(body!==undefined ? {method:'POST',body:form?new URLSearchParams(body):JSON.stringify(body)} : {}),signal:AbortSignal.timeout(20000)});
        if (response.redirected || response.status===401) throw new Error('登录已失效，请在行情页登录后刷新。');
        let value;
        try { value=await response.json(); }
        catch (error) {
          if(response.ok)throw error;
          const failure=new Error(`请求失败（HTTP ${response.status}），请稍后重试。`);
          failure.status=response.status;throw failure;
        }
        if (!response.ok || value.ok===false) {
          const error=new Error(value.error?.message || value.error || value.msg || value.errmsg || '读取失败，请重试。');
          error.retryAfterSeconds=value.error?.retry_after_seconds??value.retry_after_seconds;
          error.status=response.status;
          throw error;
        }
        return value;
      } catch (error) {
        if (error.name === 'TimeoutError') throw new Error(url==='/ticks'?'行情请求超时，稍后自动重试。':body !== undefined
          ? '请求响应超时，操作可能已受理，请刷新状态后再试。'
          : ['/screening/workbench','/screening/status'].includes(url) ? '读取选股数据超时，页面会自动重试。' : '请求超时，请稍后重试。');
        throw error;
      }
    }
    const version = s => [s.run_id,s.status,s.completed,s.cancel_requested,s.source_current,s.frozen_native_review,s.current_source_revision,s.result_reader_revision,s.runtime_current,s.current_reader_revision,s.cutoff_current,s.freshness_state,JSON.stringify(s.market_freshness||{}),s.evidence_version,s.selection_policy_version,s.live_recheck_version,s.resource_mode,s.effective_workers,s.available_memory_mb].join(':');
    function pointLabel(p={}) {
      const label=POINTS[p.point_type]||'人工关注';
      if(p.evidence_scope==='native_center_signal'&&p.variant==='weak_divergence')return `${label} · 弱二类（盘整背驰）`;
      if(p.evidence_scope==='native_center_signal')return `${label} · 本周期中枢信号`;
      if(p.point_type==='1buy'||p.point_type==='1sell')return `${label} · 本级趋势背驰`;
      if(p.point_type==='2buy'||p.point_type==='2sell')return `${label} · ${p.variant==='weak_divergence'?'破前极值后盘整背驰':p.variant==='lower_retest'?'破前极值后完成回试':p.variant==='strict'?'守前极值':'变体待核对'}`;
      return label;
    }
    function operationalRiskText(risk) {
      if(!risk)return null;
      const frequency=risk.declared_minimum_frequency||risk.physical_frequency||'所选周期';
      if(risk.risk_filter_state==='basic_avoid_on_selected_period')
        return `${frequency} MACD 黄白线均在零轴下：基础避险状态；证据获知 ${date(risk.known_at)}。正式买卖点身份独立。`;
      if(risk.risk_filter_state==='basic_zero_axis_risk_not_triggered')
        return `${frequency} MACD 黄白线均在零轴上：本根已收盘K线未触发零轴基础避险；仍须独立核对结构。`;
      if(risk.risk_filter_state==='selected_period_zero_axis_boundary_pending')
        return `${frequency} MACD 黄白线触轴或分居两侧：零轴避险状态待核，不据此改写正式点。`;
      return `${frequency} MACD 零轴风险证据待核；正式买卖点身份不因缺证改写。`;
    }
    const symbolKey=row=>`${row.market}:${row.code}`;
    const watchPrices=new Map(),queuePrices=new Map(),candidateById=new Map(),watchSectors=new Map();
    let sectorNames={__unclassified__:'未分类／目录暂缺'};
    function indexResults(data){
      sectorNames={__unclassified__:'未分类／目录暂缺',...Object.fromEntries((data.sectors||[]).map(s=>[s.id,s.name]))};
      candidateById.clear();watchSectors.clear();
      for(const row of data.candidates||[]){
        if(!candidateById.has(row.id))candidateById.set(row.id,row);
        const key=symbolKey(row);
        if(!watchSectors.has(key))watchSectors.set(key,(row.sectors||[]).filter(id=>sectorNames[id]));
      }
      for(const row of data.historical_candidates||[])if(!candidateById.has(row.id))candidateById.set(row.id,row);
    }
    function selectionKey(){return viewUser&&state.data?.source?`screening-selection:${viewUser}:${state.data.source}`:null;}
    function previousSelection(){const key=selectionKey();if(!key)return null;try{return sessionStorage.getItem(key);}catch(_){return null;}}
    function cancelSelectionRestore(){state.selectionRestore.active=false;}
    function restoreSelectionPage(){
      const restore=state.selectionRestore,source=state.data?.source;
      if(!restore.active||state.selected||!source||source==='idle')return null;
      if(!restore.source){restore.source=source;restore.id=previousSelection();}
      if(restore.source!==source||!restore.id){cancelSelectionRestore();return null;}
      const watch=restore.id.startsWith('watch:');
      if(watch&&state.filters.origin==='history'){cancelSelectionRestore();return null;}
      // 这些过滤器下的成员身份在自身源码完成前是未知的。
      if(!watch&&state.filters.review!=='all'&&state.reviewsReadySource!==source)return null;
      if(watch&&(!state.watchGroupsReady||!state.watchLoaded))return null;
      if(watch){
        const remembered=state.watch.find(row=>'watch:'+symbolKey(row)===restore.id);
        cancelSelectionRestore();if(remembered)selectRow(watchRow(remembered));return null;
      }
      const remembered=state.rows.find(row=>row.id===restore.id);
      if(remembered){
        const retained=!!remembered.refresh_state;
        const index=state.rows.filter(row=>!!row.refresh_state===retained).findIndex(row=>row.id===restore.id);
        state[retained?'previousPage':'queuePage']=Math.floor(index/state.queuePageSize)+1;
        if(retained)$('previous-results').open=true;
        cancelSelectionRestore();return restore.id;
      }
      const status=state.data.status||{};
      if(candidateById.has(restore.id)
        ||!status.results_loading&&!status.previous_results_loading&&!activeRun(status.status))cancelSelectionRestore();
      return null;
    }
    function watchRow(row) {
      const key=symbolKey(row);
      return {...row,id:'watch:'+key,frequency:state.frequency,point:{},stage:'monitoring',origin:'watchlist',
        sectors:watchSectors.get(key)||[]};
    }
    function rowsForView(){
      const {origin}=state.filters;
      if(origin==='history')return state.data?.historical_candidates||[];
      if(origin==='watchlist')return state.watch.map(watchRow);
      const candidates=state.data?.candidates||[];
      return origin==='screening'?candidates:[...candidates,...state.watch.map(watchRow)];
    }
    function reviewFilterPending(){return state.filters.review!=='all'&&(!state.data||state.reviewsReadySource!==state.data.source);}
    function visibleRows() {
      if(reviewFilterPending())return [];
      return filterRows(rowsForView(),state.filters,state.reviews.latest,sectorNames,state.data?.source);
    }
    function renderMarketOptions(){
      const markets=new Set(Object.keys(state.data?.status?.universe_coverage?.markets||{}));
      for(const row of [...(state.data?.candidates||[]),...(state.data?.historical_candidates||[])])markets.add(row.market||'a');
      const saved=state.filters.market;
      const values=['all',...Object.keys(MARKET_NAMES).filter(m=>markets.has(m)||m===saved)];
      $('market-filter').replaceChildren(...values.map(value=>{
        const option=node('option',value==='all'?'全部已扫描市场':MARKET_NAMES[value]+(!markets.has(value)?'（本轮未覆盖）':''));
        option.value=value;return option;
      }));
      $('market-filter').value=saved;
    }
    function renderSummary() {
      if (!state.data) return;
      const {status,candidates,sectors}=state.data;
      const runtimeBlocked=status.restart_required||status.runtime_current===false;
      renderMarketOptions();
      const currentCandidates=candidates.filter(row=>!row.refresh_state);
      const initialLoading=status.results_loading&&!status.results_available&&!candidates.length;
      renderRunControls();
      const health=evaluationHealth(status,state.data.diagnostics);
      const incompleteRun=status.status==='completed'&&(health.incomplete||status.total>0&&status.error_count/status.total>=.2);
      const cannotEvaluate=status.status==='completed'&&!status.results_loading&&health.known
        &&health.processed>0&&health.verified===0&&!currentCandidates.length&&health.incomplete;
      const memoryWaiting=activeRun(status.status)&&status.resource_mode==='waiting';
      const finished=runtimeBlocked?'服务待重启 · 暂停核验':memoryWaiting?'等待系统内存 · 暂缓计算':cannotEvaluate?`选股结束 · ${health.policy?'信号无法判定':health.data?'数据核验失败':health.evaluation?'计算核验失败':'行情准备未完成'}`:STATES[status.status]||status.status;
      $('run-status').textContent=(status.stop_reason==='time_budget'?'午间限时结束 · 保留部分结果':finished)
        +(status.results_loading?' · 正在读取结果…':incompleteRun?' · 结果不完整':'');
      const settings=status.settings||{};
      const nativeSignals=!status.run_id || settings.alert_mode==='native_center_signals'
        || candidates.some(row=>row.point?.evidence_scope==='native_center_signal');
      $('run-detail').textContent=[evaluationMessage(health),status.total ? status.progress_unit==='symbol_period'
        ? `已扫描 ${status.completed||0} / ${status.total} 个标的周期 · 全部周期完成 ${status.completed_symbols||0} / ${status.total_symbols||0} 只`
        : `已处理 ${status.completed||0} / ${status.total} 只` : '',
        status.period_progress?Object.keys(status.period_progress).filter(period=>status.period_progress[period]).map(period=>{
          const progress=status.period_progress[period];return `${period} ${progress.completed||0}/${progress.total}`;
        }).join(' · '):'',
        status.reused_selections?`复用已核验结果 ${status.reused_selections} 项`:'',
        status.phase==='source_preparation'&&status.native_input_preparation?`核验当日闭合行情 ${status.native_input_preparation.completed} / ${status.native_input_preparation.total} 组`:'',
        status.preparation_mode==='pipelined'&&status.native_input_preparation?`边准备边选股：已核验当日行情 ${status.native_input_preparation.completed} / ${status.native_input_preparation.total} 组`:'',
        status.native_input_preparation?.state==='fallback'?'批量准备受限，继续逐标的核验已收盘行情':'',
        status.native_input_preparation?.reused?`复用已核验行情 ${status.native_input_preparation.reused} 组`:'',
        memoryWaiting?'内存保护：暂缓新计算，已完成结果保留'+(Number.isInteger(status.available_memory_mb)&&status.available_memory_mb>=0?`；当前可用 ${status.available_memory_mb} MB，资源恢复后自动继续`:''):activeRun(status.status)&&status.resource_mode==='limited'?'内存保护：计算并发已下调':'',
        status.recovery_error?`自动续算受限：${status.recovery_error}`:'',
        status.previous_result_count?`本轮结果 ${status.current_result_count||0} 条 · 保留上次结果 ${status.previous_result_count} 条，逐步更新`:'',
        status.results_through!==undefined?`已核验 ${status.results_through} ${status.progress_unit==='symbol_period'?'个标的周期':'只'}${status.results_partial?'，候选持续更新':''}`:'',
        activeRun(status.status)&&Number.isInteger(status.effective_workers)&&status.effective_workers>=0
          ?`实际并行 ${status.effective_workers} 进程${settings.workers?`（设定 ${settings.workers} 进程）`:''}`:settings.workers?`设定 ${settings.workers} 进程`:'',
        settings.strategy===STRATEGY?'5m 主信号 · 区间内 1m 结构确认':settings.frequencies?.map(f=>`${f} K线周期`).join(' / '),
        settings.timeframe_policy===POLICY?'按信号周期独立选股':nativeSignals?'按本周期中枢买卖点筛选':'',settings.point_types?.map(p=>POINTS[p]||p).join(' / '),
        settings.minimum_operating_frequency?`MACD基础避险最低周期 ${settings.minimum_operating_frequency}`:'',
        status.resume_count?`续算本轮剩余任务 · 已保留 ${status.resume_from_completed||0} 项`:'',
        settings.watch_groups?.length?`指定分组：${settings.watch_groups.join('、')}`:
          ({all_a_watchlist:'A股全市场＋全部自选分组',all_a:'A股全市场',watchlist:'全部自选分组',codes:'指定A股标的',symbols:'指定标的'}[settings.scope]||''),
        settings.recent_sessions ? `主结构最近 ${settings.recent_sessions} 个交易日确认` : '',
        status.cancel_requested&&activeRun(status.status)?'正在取消选股计算':''].filter(Boolean).join(' · ');
      const confirmed=currentCandidates.filter(row=>admissionStage(row)==='confirmed');
      const waiting=currentCandidates.length-confirmed.length;
      const buyCount=confirmed.filter(row=>row.point.point_type.endsWith('buy')).length;
      const periodCounts=rows=>POINT_PERIODS.map(p=>{
        if(settings.frequencies?.length&&!settings.frequencies.includes(p))return p+' 未扫描';
        return p+' '+rows.filter(row=>row.frequency===p).length+' 条';
      }).join(' · ');
      $('symbol-count').textContent=initialLoading||runtimeBlocked?'—':new Set(confirmed.map(r=>r.market+':'+r.code)).size;
      $('signal-count').textContent=initialLoading||runtimeBlocked?'—':confirmed.length;
      $('stage-counts').textContent=runtimeBlocked?'服务版本待同步':initialLoading?'正在读取候选…':
        (status.frozen_native_review?'原截止时刻已确认 ': '本轮已确认 ')+confirmed.length+' 条'+(waiting?' · 待确认 '+waiting+' 条':'');
      $('signal-breakdown').textContent=runtimeBlocked||initialLoading?'':'买点 '+buyCount+' 条 · 卖点 '+(confirmed.length-buyCount)+' 条 · '+periodCounts(confirmed)+
        (status.previous_result_count?' · 另有 '+status.previous_result_count+' 条上次结果待更新':'');
      $('sector-count').textContent=sectors.filter(s=>s.signal_count>0).length;
      $('review-count').textContent=Object.keys(state.reviews.latest).length;
      $('error-count').textContent=`${status.error_count??'—'} / ${status.error_symbol_count??'—'}`;
      $('point-counts').replaceChildren(...Object.entries(POINTS).map(([p,label])=>{
        const rows=confirmed.filter(row=>row.point.point_type===p);
        return node('span',label+' '+rows.length+' · '+periodCounts(rows));
      }));
      const third=currentCandidates.filter(row=>['3buy','3sell'].includes(row.point?.point_type));
      const both=third.filter(row=>pointStage(row)==='confirmed'&&row.nested_confirmation?.state==='confirmed').length;
      const lowerWaiting=third.filter(row=>pointStage(row)==='confirmed'&&row.nested_confirmation?.state==='waiting').length;
      const entryWaiting=third.filter(row=>row.stage==='entry_pending').length;
      const directConfirmed=third.filter(row=>pointStage(row)==='confirmed'&&row.stage!=='entry_pending').length;
      const forming=third.filter(row=>pointStage(row)!=='confirmed').length;
      $('third-breakdown').textContent=initialLoading?'正在校验三类点证据…':nativeSignals
          ? `三类买卖点提醒 ${third.length} 条；按本周期中枢离返程序规则判定。`:
        (settings.strategy===STRATEGY||third.some(row=>row.nested_confirmation))
          ? `三类点线索 ${third.length} 条：5m 与 1m 均确认 ${both} · 5m 已确认、1m 待齐 ${lowerWaiting} · 5m 尚在形成 ${forming}。当前列表默认只看 5m 已确认，可展开候选筛选切换。`
          : `三类点线索 ${third.length} 条：正式点已确认且筛选条件齐 ${directConfirmed} · 正式三买已确认但入场证待核 ${entryWaiting} · 正式点尚在形成 ${forming}。`;
      const inputCoverage=status.input_coverage,storage=status.storage_capacity;
      $('diagnostics').textContent=[`任务：${state.data.source}`,evaluationMessage(health),`行情截止：${cutoffSummary(status).join(' / ')||'—'}`,
        inputCoverage?`已处理 ${inputCoverage.processed_periods} 个标的周期；核验通过 ${inputCoverage.verified_periods}，异常 ${inputCoverage.failed_periods}`:'',
        inputCoverage?.unverified_contract_symbols?`${inputCoverage.unverified_contract_symbols} 个标的的交易时段或行情时间口径尚未核验`:'',
        storage?.free_gib!==undefined?`数据盘可用 ${storage.free_gib} GiB${storage.state==='critical'?'（空间紧张）':storage.state==='low'?'（余量偏低）':''}`:'',
        `行情截止：${status.cutoff_current===true?'最新收盘时刻':status.cutoff_current===false?'历史或待更新':'待核对'}；历史行情修订未重新核对`,
        `代码版本：${status.restart_required?'运行服务待重启':status.source_current===true?'当前':status.source_current===false?'历史':'待核对'}`,
        `核验异常：${status.error_count??'—'} 条异常记录，${status.error_symbol_count??'—'} 个标的`,status.error||''].filter(Boolean).join('；');
      const coverage=status.universe_coverage,markets={SH:'沪市',SZ:'深市',BJ:'北交所'};
      $('coverage-detail').textContent=coverage?`实际股票池：${Object.entries(coverage.markets||coverage.exchanges).map(([e,n])=>`${markets[e]||e} ${n} 只`).join('，')}`+
        (['all_a','all_a_watchlist'].includes(settings.scope)&&coverage.absent_exchanges.length?`；本次股票池未覆盖：${coverage.absent_exchanges.map(e=>markets[e]||e).join('、')}`:''):'';
      const diagnostics=state.data.diagnostics||{},labels=diagnostics.reason_labels||{};
      const exclusions=status.universe_exclusions||[];
      $('universe-exclusion-summary').textContent=exclusions.length?`按A股股票名称条件排除 ${exclusions.length} 个标的；人工关注与持仓监听独立保留。`+(exclusions.length>100?'此处列出前100个，导出包含完整记录。':''):
        status.total_symbols?'本轮没有因ST／退市名称条件排除的标的。':'';
      $('universe-exclusions').replaceChildren(...exclusions.slice(0,100).map(row=>node('li',`${row.code} ${row.name||''}：${row.reason==='ST_NAME_EXCLUDED'?'符合ST／退市名称排除条件':row.reason}`)));
      $('diagnostic-reasons').textContent=Object.entries(diagnostics.rejection_counts||{}).map(([r,n])=>`${labels[r]||r}：${n}`).join('；');
      $('diagnostic-errors').replaceChildren(...(diagnostics.errors||[]).map(r=>node('li',`${r.code} ${r.frequency||''}：${(r.reasons||[]).map(k=>labels[k]||k).join('；')} ${r.error||''}${r.data_quality?.missing_bars?`；缺口 ${r.data_quality.missing_bars} 根，始于 ${date(r.data_quality.first_missing_at)}`:''}`)),
        ...(diagnostics.evaluation_warnings||[]).map(r=>node('li',`${r.code} ${r.frequency||''}：仅部分信号证据可用；${(r.reasons||[]).map(k=>labels[k]||k).join('；')}`)),
        ...(status.live_unverified_count?[node('li',`${status.live_unverified_count} 条候选尚未通过最新复核，暂不显示，核验通过后自动更新。`)]:[]),
        ...(status.excluded_requested_codes||[]).map(code=>node('li',`${code}：未进入本次股票池，请核对行情源是否支持及 ST / 退市过滤条件。`)));
      for(const [key,id,label] of [['source_rejections','source-rejections','来源规则拒绝（未发布）'],
                                  ['source_pending','source-pending','证据待齐（未发布）']]){
        const records=Array.isArray(diagnostics[key])?diagnostics[key]:[],summary=$(id+'-summary'),list=$(id);
        if(!summary||!list)continue;
        summary.hidden=list.hidden=!records.length;
        summary.textContent=records.length?`${label}：${records.length} 条。`+
          (records.length>20?'此处显示前 20 条。':''):'';
        list.replaceChildren(...records.slice(0,20).map(record=>node('li',
          `${record.code||'标的待记录'} ${record.name||''} · ${record.frequency||'周期待记录'} ${POINTS[record.point_type]||'类型待记录'}；`+
          `拐点 ${date(record.anchor_at)}；候选时刻 ${date(record.available_at)}；`+
          `${labels[record.reason]||record.reason||'原因待记录'}`+
          (record.parent_reason?`；关联原因：${labels[record.parent_reason]||record.parent_reason}`:'')+
          `；点 ${record.point_id||'待记录'}；中枢 ${record.center_id||'待记录'}`)));
      }
    }
    function renderSectors() {
      const catalog=state.data?.sectors||[],query=$('sector-search').value.trim().toLowerCase();
      const scope=JSON.stringify([state.data?.source,{...state.filters,sector:''}]);
      if(scope!==state.sectorScope){state.sectorScope=scope;state.sectorPage=1;}
      const levels=['industry','subindustry','other'],labels={industry:'行业',subindustry:'细分行业',other:'其他目录'};
      const available=levels.filter(level=>catalog.some(sector=>sectorLevel(sector)===level));
      if(!state.sectorInitialized&&catalog.length){
        const selected=catalog.find(sector=>sector.id===state.filters.sector);
        if(selected)state.sectorLevel=sectorLevel(selected);
        state.sectorInitialized=true;
      }
      if(available.length&&!available.includes(state.sectorLevel))state.sectorLevel=available[0];
      for(const option of $('sector-level').options)
        option.hidden=available.length?!available.includes(option.value):option.value==='other';
      $('sector-level').value=state.sectorLevel;
      $('sector-matches-only').checked=state.sectorMatchesOnly;
      const selectedName=sectorNames[state.filters.sector]||'所选板块（目录暂缺）';
      $('sector-active-selection').textContent=state.filters.sector?`已选：${selectedName}`:'当前：全部板块';
      $('selected-sector').textContent=state.filters.sector?selectedName:'全部板块';
      $('sector-all').classList.toggle('active',!state.filters.sector);
      $('sector-all').setAttribute('aria-pressed',String(!state.filters.sector));
      $('sector-unclassified').classList.toggle('active',state.filters.sector==='__unclassified__');
      $('sector-unclassified').setAttribute('aria-pressed',String(state.filters.sector==='__unclassified__'));
      const pending=!state.data||reviewFilterPending()||state.data.status?.results_loading&&!state.data.candidates.length;
      $('sector-list').replaceChildren();
      if(pending){
        $('sector-all').textContent='全部板块';
        $('sector-status').textContent=reviewFilterPending()?'正在读取复核状态，完成后更新板块优先级。':'正在读取板块及已核验结果…';
        $('sector-empty').hidden=true;$('sector-page').textContent='读取中';
        $('sector-prev').disabled=true;$('sector-next').disabled=true;
        return;
      }
      const cached=state.sectorCache;
      if(!cached||cached.data!==state.data||cached.watch!==state.watch||cached.reviews!==state.reviews.latest||
        cached.epoch!==state.reviewWriteEpoch||cached.scope!==scope){
        state.sectorCache={data:state.data,watch:state.watch,reviews:state.reviews.latest,epoch:state.reviewWriteEpoch,scope,
          result:sectorSummary(catalog,rowsForView(),state.filters,state.reviews.latest,state.data.source)};
      }
      const stats=state.sectorCache.result;
      $('sector-unclassified').textContent=`未分类／目录暂缺 · 本轮 ${stats.unclassified.current_symbols} 只`;
      const levelRows=stats.sectors.filter(sector=>sector.level===state.sectorLevel);
      const matches=sector=>sector.current_symbols||sector.retained_symbols||sector.watch_symbols;
      const sectors=levelRows.filter(sector=>(!state.sectorMatchesOnly||matches(sector))&&String(sector.name||'').toLowerCase().includes(query));
      const page=pageRows(sectors,state.sectorPage,6);state.sectorPage=page.page;
      $('sector-all').textContent=`全部板块 · 本轮 ${stats.totals.current_symbols} 只`;
      $('sector-status').textContent=`${signalFilterText()} · ${levelRows.filter(matches).length} / ${levelRows.length} 个${labels[state.sectorLevel]}有匹配结果。`+
        `本轮按最新确认、匹配标的数排序。目录日期 ${date(state.data.sector_catalog_at)}。`+
        (activeRun(state.data.status?.status)||state.data.status?.results_loading?'选股进行中，优先级随已核验结果更新。':'');
      for(const sector of page.rows){
        const b=node('button',undefined,'sector-card'+(state.filters.sector===sector.id?' active':''));
        b.type='button';b.dataset.sectorId=sector.id;b.setAttribute('aria-pressed',String(state.filters.sector===sector.id));
        b.append(node('strong',sector.name),node('small',`本轮 ${sector.current_symbols} 只 · ${sector.current_signals} 条提醒`));
        if(sector.current_symbols)b.append(node('small',`买点 ${sector.buy_symbols} 只 · 卖点 ${sector.sell_symbols} 只`),
          node('small',sector.latest_at?`最新确认 ${date(sector.latest_at)}`:'确认时间待核对'));
        if(sector.retained_symbols)b.append(node('small',`上次待更新 ${sector.retained_symbols} 只`));
        if(sector.watch_symbols)b.append(node('small',`关注图表 ${sector.watch_symbols} 只`));
        if(!matches(sector))b.append(node('small','当前条件下无匹配结果'));
        b.addEventListener('click',()=>{state.filters.sector=sector.id;state.queuePage=1;renderQueue({userAction:true});});
        $('sector-list').append(b);
      }
      $('sector-page').textContent=page.total?`${page.page} / ${page.pages} 页 · ${page.start+1}–${page.end} / ${page.total} 个`:'0 个板块';
      $('sector-prev').disabled=page.page===1;$('sector-next').disabled=page.page===page.pages;
      $('sector-empty').hidden=!!page.total;
      $('sector-empty').textContent=!catalog.length?'暂未取得板块目录，个股筛选与图表仍可使用。':query?'没有名称匹配的板块，请调整板块搜索。':
        '当前条件下没有匹配板块，可调整信号筛选或取消“仅看有匹配结果”。';
    }
    function renderQueue({followSelection=false,userAction=false,previousAction=false}={}) {
      if(userAction){cancelSelectionRestore();persistView();}
      renderSignalSelection();
      renderSectors();
      state.rows=visibleRows();
      const currentRows=state.rows.filter(row=>!row.refresh_state);
      const previousRows=state.rows.filter(row=>row.refresh_state);
      const previousTotal=(state.data?.candidates||[]).filter(row=>row.refresh_state).length;
      const promotePrevious=state.filters.origin!=='history'&&!currentRows.length&&previousTotal>0;
      const phase=`${state.data?.source}:${activeRun(state.data?.status?.status)||!!state.data?.status?.results_loading}`;
      if(state.previousPhase!==phase){
        state.previousPhase=phase;
        $('previous-results').open=activeRun(state.data?.status?.status)||!!state.data?.status?.results_loading;
      }
      // 当新批次的结果没有匹配项时，可以保留上次保存的结果以供查看。
      // 这些卡片保留其原始截止时间和只读行为。
      if(promotePrevious){
        $('previous-results').open=true;
        $('previous-results-top')?.append($('previous-results'));
      }else if($('previous-results-top')?.contains?.($('previous-results'))){
        $('candidate-panel').append($('previous-results'));
      }
      const restored=restoreSelectionPage();
      if(followSelection&&state.selected) {
        const retained=!!state.selected.refresh_state;
        const index=(retained?previousRows:currentRows).findIndex(row=>row.id===state.selected.id);
        if(index>=0)state[retained?'previousPage':'queuePage']=Math.floor(index/state.queuePageSize)+1;
      }
      const page=pageRows(currentRows,state.queuePage,state.queuePageSize);
      const previousPage=pageRows(previousRows,state.previousPage,state.queuePageSize);
      state.queuePage=page.page;
      state.previousPage=previousPage.page;
      $('queue-title').textContent=state.filters.origin==='history'?'历史结构':promotePrevious?'选股结果 · 等待更新':'本轮选股结果';
      $('visible-count').textContent=promotePrevious?`上批匹配 ${previousRows.length} 条`:`${currentRows.length} 条`;
      $('visible-breakdown').textContent=state.filters.origin==='history'?'历史结构仅供复核，不计入当前提醒。':
        promotePrevious?`本轮尚无匹配结果，保留 ${previousTotal} 条上批记录供复核；新结果通过核验后逐步替换。`:
          `本轮 ${currentRows.length} 条 · ${new Set(currentRows.map(row=>row.market+':'+row.code)).size} 个标的`;
      $('previous-results').hidden=state.filters.origin==='history'||!previousTotal;
      $('previous-summary').textContent=`上批结果 · 匹配 ${previousRows.length} / 保留 ${previousTotal} 条 · 只读参考`;
      $('previous-page').textContent=previousPage.total?`${previousPage.page} / ${previousPage.pages} 页 · ${previousPage.start+1}–${previousPage.end} / ${previousPage.total} 条`:'没有匹配的上批记录';
      $('previous-prev').disabled=previousPage.page===1;$('previous-next').disabled=previousPage.page===previousPage.pages;
      renderActiveFilters();
      $('queue-page').textContent=page.total?`${page.page} / ${page.pages} 页 · ${page.start+1}–${page.end} / ${page.total} 条`:'0 条';
      $('queue-prev').disabled=page.page===1;
      $('queue-next').disabled=page.page===page.pages;
      if($('current-pagination'))$('current-pagination').hidden=promotePrevious;
      queuePrices.clear();
      $('signal-list').replaceChildren();
      $('previous-list').replaceChildren();
      const names=sectorNames;
      for (const row of [...page.rows,...previousPage.rows]) {
        const b=node('button',undefined,'signal-card'+(state.selected?.id===row.id?' active':''));b.type='button';b.dataset.id=row.id;
        const title=node('div',undefined,'row');title.append(node('strong',row.name||row.code),node('span',pointLabel(row.point),'badge'));
        const quote=state.quotes.get(symbolKey(row));
        const quoteNode=node('small',quote?quoteText(quote):`截止收盘 ${price(row.latest_price)}`,'queue-quote');
        trackPrice(queuePrices,row,quoteNode);
        b.append(title,node('small',`${row.code} · ${row.frequency} · ${stageLabel(row)}`,'queue-identity'),
          node('small',row.origin==='watchlist'?'人工关注 · 点击查看图表':`拐点 ${date(row.point.anchor_at)}`,'queue-anchor'),
          node('small',row.origin==='watchlist'?'':state.filters.time_basis==='trade'
            ?row.nested_confirmation?jointClockText(row):filterClock(row,'trade')?`交易条件齐备 ${date(filterClock(row,'trade'))}`:'交易条件尚未齐备'
            :`${row.frequency} ${pointStage(row)==='confirmed'?'结构确认':'预警可知'} ${date(row.point.available_at)}`,'queue-confirmation'),
          node('small',(row.sectors||[]).map(id=>names[id]).filter(Boolean).slice(-2).join(' / ')||'板块暂缺','queue-sectors'),
          quoteNode,
          node('small',state.reviews.latest[row.id]?'已保存人工复核':'','badge'));
        if(row.exit_plan){
          const exits=globalThis.PointExitInfo?.describe(row.exit_plan);
          if(exits)b.append(node('small',`止损 ${exits.stop}`,'queue-stop'),node('small',`止盈 ${exits.profit}`,'queue-exit'));
        }
        if(row.operating_role)b.append(node('small',operatingText(row),'queue-context'));
        if(row.point?.evidence_scope==='native_center_signal'&&['3buy','3sell'].includes(row.point.point_type))
          b.append(node('small',centerSequenceText(row),'queue-context'));
        if(row.nested_confirmation){
          b.append(node('small',`${row.nested_confirmation.frequency||'1m'} 区间证据：${lowerConfirmationText(row)}`));
          if(state.filters.time_basis!=='trade')b.append(node('small',jointClockText(row),'queue-joint-confirmation'));
          const purpose=lowerEvidencePurpose(row);
          if(purpose)b.append(node('small',purpose,'queue-lower-evidence'));
        }
        if(row.operational_macd_risk?.risk_filter_state==='basic_avoid_on_selected_period')
          b.append(node('small','已选最低周期 MACD 基础避险','badge'));
        if(row.higher_context)b.append(node('small',higherContextText(row.higher_context),'queue-context'));
        if(row.latest_recheck_closed_at)b.append(node('small',`复核行情截止 ${date(row.latest_recheck_closed_at)}`,'queue-freshness'));
        if(row.refresh_state)b.append(node('small',row.refresh_state==='limited'?'本轮数据受限 · 保留上次结果':'上次结果 · 待本轮更新','queue-refresh badge'),
          node('small',`批次 ${row.result_source||'未知'} · 截止 ${date(row.source_closed_at)}`));
        b.addEventListener('click',()=>{selectRow(row,{manual:true});renderQueue();mobileView('chart');});$(row.refresh_state?'previous-list':'signal-list').append(b);
      }
      $('queue-empty').hidden=!!currentRows.length||!!previousRows.length;
      $('queue-reset-filters').hidden=!!currentRows.length||!hasFilterChanges(state.filters);
      const diagnosticNode=$('queue-filter-diagnostic'),recovery=$('queue-show-available');
      if(diagnosticNode&&recovery){
        const input=state.filters.origin==='history'?state.data?.historical_candidates:state.data?.candidates;
        const diagnostic=filterDiagnostics(input||[],state.filters,state.reviews.latest,names,state.data?.source);
        const reductions=diagnostic.steps.map(step=>`${step.label} ${step.before} → ${step.after}`).join('；');
        diagnosticNode.textContent=state.data
          ?`${state.filters.origin==='history'?'历史结构':'本轮'} ${diagnostic.period} 可用 ${diagnostic.available} 条，当前条件匹配 ${diagnostic.matching} 条。`+(diagnostic.previousPeriods[diagnostic.period]?`另有 ${diagnostic.previousPeriods[diagnostic.period]} 条上批记录可复核。`:'')+(reductions?`筛选过程：${reductions}。`:'')
          :'正在读取候选总数…';
        const currentTarget=diagnostic.available?diagnostic.period:POINT_PERIODS.find(period=>diagnostic.periods[period]>0);
        const target=currentTarget||(diagnostic.previousPeriods[diagnostic.period]?diagnostic.period:POINT_PERIODS.find(period=>diagnostic.previousPeriods[period]>0));
        recovery.hidden=!!currentRows.length||!!previousRows.length||!target||reviewFilterPending();
        recovery.dataset.period=target||'';
        recovery.textContent=target?(currentTarget?`查看 ${target} 全部 ${diagnostic.periods[target]} 条`:`显示 ${target} 上批 ${diagnostic.previousPeriods[target]} 条（待复核）`):'查看可用候选';
      }
      $('export').disabled=state.exportPending||reviewFilterPending();
      $('queue-empty').textContent=reviewFilterPending()?'正在读取复核状态，完成后自动显示筛选结果。':state.filters.origin!=='watchlist'&&!periodPointConditions(state.filters).length
        ?'尚未选择买卖点。勾选任意一格，或点击“全部”查看所有买卖点。'
        :emptyResultsMessage(state.data?.status,(state.data?.candidates||[]).filter(row=>!row.refresh_state
          &&(state.filters.origin==='history'||row.frequency===state.filters.signal_period)).length,state.filters,state.data?.diagnostics);
      const displayed=[...page.rows,...($('previous-results').open?previousPage.rows:[])];
      if (state.selected && (state.selected.origin!=='watchlist' && !displayed.some(r=>r.id===state.selected.id)
          ||state.selected.origin==='watchlist'&&state.watchLoaded&&!state.watch.some(row=>'watch:'+symbolKey(row)===state.selected.id))) {
        clearSelection();
      }
      if (!state.selected && displayed.length && !(state.selectionRestore.active&&state.selectionRestore.id))
        selectRow(displayed.find(r=>r.id===restored)||(previousAction&&previousPage.rows[0])||displayed[0]);
      else if(state.selected)selectRow(state.rows.find(r=>r.id===state.selected.id)||state.selected);
      for(const card of $('signal-list').querySelectorAll('.signal-card'))card.classList.toggle('active',card.dataset.id===state.selected?.id);
      for(const card of $('previous-list').querySelectorAll('.signal-card'))card.classList.toggle('active',card.dataset.id===state.selected?.id);
      for(const button of $('watch-list').querySelectorAll('.watch-stock')){
        const selected=button.dataset.watchId===state.selected?.id;
        button.classList.toggle('active',selected);button.setAttribute('aria-pressed',String(selected));
      }
    }
    function list(id, values) {$(id).replaceChildren(...values.map(v=>node('li',v)));}
    function candidateDetailKey(row) {
      return [state.data?.source,row.refresh_state,row.candidate_evidence_version??state.data?.status.evidence_version,state.data?.status.result_reader_revision,row.selection_check_version,row.id].join(':');
    }
    function retrySelectedDetail(){
      const selected=state.selected;
      if(document.hidden||state.mutationPending||!selected||selected.origin==='watchlist'||selected.refresh_state||selected.detail_loaded!==false)return;
      const current=candidateById.get(selected.id);
      if(!current||candidateDetailKey(current)!==candidateDetailKey(selected))return;
      const key=candidateDetailKey(current),retry=state.detailRetries.get(key);
      if(state.detailPending.has(key)||retry&&(retry.terminal||Date.now()<retry.nextAt))return;
      selectRow(current);
    }
    function showDecisionPrices(row) {
      const p = row.point || {};
      const known = row.known_close ?? row.confirmation_timing?.known_close;
      const hasKnown = Number.isFinite(known) && p.status === 'confirmed';
      $('anchor-price').textContent = price(p.anchor_price);
      $('known-close-field').hidden = !hasKnown;
      $('known-close-price').textContent = hasKnown ? price(known) : '—';
      $('invalidation-field').hidden = hasKnown && Number.isFinite(p.invalidation_price)
        && p.invalidation_price === row.exit_plan?.stop_loss?.price;
      $('invalidation-price').textContent = price(p.invalidation_price);
      $('close-price').textContent = price(row.latest_price);
    }
    function selectPreviousRow(row) {
      const changed=state.selected?.id!==row.id;
      state.selected=row;
      if(changed)state.frequency=row.frequency||'5m';
      $('chart-source').value='live';
      $('selected-detail').hidden=false;$('selected-title').textContent=`${row.name||row.code} · ${row.code}`;
      $('selected-tags').textContent=`${row.frequency} · ${pointLabel(row.point)} · 上次结果`;
      $('decision-title').textContent=row.refresh_state==='limited'?'本轮数据受限 · 保留上次结果':'上次结果 · 待本轮更新';
      $('decision-detail').textContent=`上次结果行情截止 ${date(row.source_closed_at)}。本轮检查完成后自动替换，当前图表可继续查看。`;
      $('candidate-detail-state').textContent='';
      for(const id of ['evidence-established','evidence-missing','evidence-risk','exit-price-detail','confirmation-exit-detail'])list(id,[]);
      showDecisionPrices(row);
      const exits=row.exit_plan&&globalThis.PointExitInfo?.describe(row.exit_plan);
      $('stop-loss-price').textContent=exits?.stop||'—';$('take-profit-price').textContent=exits?.profit||'—';
      $('live-quote').textContent=quoteText(state.quotes.get(`${row.market}:${row.code}`));
      $('raw-evidence').textContent=JSON.stringify(row,null,2);
      renderReview();renderChart();
    }
    function selectRow(row,{manual=false}={}) {
      if(manual){cancelSelectionRestore();state.detailRetries.delete(candidateDetailKey(row));}
      const key=selectionKey();
      if(key)try{sessionStorage.setItem(key,row.id);}catch(_){/* 选择存储是可选的。 */}
      if(row.refresh_state){selectPreviousRow(row);return;}
      const detailKey=candidateDetailKey(row);
      if(row.detail_loaded===false&&row.origin!=='watchlist'){
        const cached=state.details.get(detailKey);
        if(cached)row={...cached,...row,point:cached.point,nested_confirmation:cached.nested_confirmation,detail_loaded:true};
        else{
          const retry=state.detailRetries.get(detailKey);
          const changed=state.selected?.id!==row.id;
          state.selected=row;
          if(changed){state.frequency=row.frequency||'5m';$('chart-source').value=row.historical_only?'evidence':'live';}
          $('selected-detail').hidden=false;$('selected-title').textContent=`${row.name||row.code} · ${row.code}`;
          $('selected-tags').textContent=`${row.frequency} · ${pointLabel(row.point)}`;
          list('evidence-established',[]);list('evidence-missing',[]);list('evidence-risk',[]);
          list('exit-price-detail',[]);list('confirmation-exit-detail',[]);
          $('decision-title').textContent='正在读取候选依据';$('decision-detail').textContent='';
          showDecisionPrices(row);
          const preview=row.exit_plan&&globalThis.PointExitInfo?.describe(row.exit_plan);
          $('stop-loss-price').textContent=preview?.stop||'—';$('take-profit-price').textContent=preview?.profit||'—';
          $('live-quote').textContent=quoteText(state.quotes.get(`${row.market}:${row.code}`));
          $('raw-evidence').textContent='';
          if(changed)renderReview();
          $('review-fields').disabled=true;
          $('candidate-detail-state').textContent=retry?.message||'正在读取所选候选的详细证据…';
          for(const card of $('signal-list').querySelectorAll('.signal-card'))card.classList.toggle('active',card.dataset.id===row.id);
          if(!state.detailPending.has(detailKey)&&(!retry||!retry.terminal&&Date.now()>=retry.nextAt)){
            $('candidate-detail-state').textContent='正在读取所选候选的详细证据…';
            ++state.detailSerial;const source=state.data.source;
            state.detailPending.add(detailKey);
            void api('/screening/candidate?'+new URLSearchParams({source,id:row.id})).then(data=>{
              if(data.source!==source||data.candidate?.id!==row.id){const error=new Error('候选详情与选中项不一致，请刷新结果。');error.noAutoRetry=true;throw error;}
              const current=candidateById.get(row.id);
              if(source!==state.data?.source||!current||detailKey!==candidateDetailKey(current))return;
              const sameEvidence=current.candidate_evidence_version!==undefined
                ?data.candidate.candidate_evidence_version===current.candidate_evidence_version
                :data.evidence_version===state.data.status.evidence_version;
              if(!sameEvidence||data.result_reader_revision!==state.data.status.result_reader_revision||data.candidate.selection_check_version!==current.selection_check_version){
                const error=new Error('候选依据已更新，等待列表刷新后重新读取。');error.noAutoRetry=true;throw error;
              }
              data.candidate={...current,...data.candidate};
              state.detailRetries.delete(detailKey);
              state.details.set(detailKey,data.candidate);
              if(state.details.size>100)state.details.delete(state.details.keys().next().value);
              if(state.selected?.id===row.id)selectRow(data.candidate);
            }).catch(error=>{
              const current=candidateById.get(row.id);
              if(source!==state.data?.source||!current||detailKey!==candidateDetailKey(current))return;
              const failures=(state.detailRetries.get(detailKey)?.failures||0)+1;
              const terminal=!!error.noAutoRetry||[401,403,404,409,410].includes(error.status);
              const delay=[2000,5000,15000,30000][Math.min(failures-1,3)];
              const serverDelay=Number.isFinite(Number(error.retryAfterSeconds))?Math.min(300000,Math.max(0,Number(error.retryAfterSeconds))*1000):0;
              const message=error.message+(terminal?'（请刷新结果或重新选择；不会自动重复请求。）':'（稍后自动重试，也可点击候选重试。）');
              state.detailRetries.set(detailKey,{failures,terminal,nextAt:Date.now()+Math.max(delay,serverDelay),message});
              if(state.detailRetries.size>100)state.detailRetries.delete(state.detailRetries.keys().next().value);
              if(state.selected?.id===row.id&&detailKey===candidateDetailKey(state.selected))$('candidate-detail-state').textContent=message;
            })
              .finally(()=>state.detailPending.delete(detailKey));
          }
          renderChart();
          return;
        }
      }
      $('candidate-detail-state').textContent='';
      $('review-fields').disabled=row.origin==='watchlist';
      const changed=state.selected?.id!==row.id;
      state.selected=row;
      for(const card of $('signal-list').querySelectorAll('.signal-card'))card.classList.toggle('active',card.dataset.id===row.id);
      if(changed){state.frequency=row.frequency||'5m';$('chart-source').value=row.historical_only?'evidence':'live';}
      const p=row.point||{};
      const nested=row.nested_confirmation;
      const missing=row.selection_missing_conditions||p.missing_conditions||[];
      const higherDetail=row.higher_context?higherContextDetail(row.higher_context):'';
      $('selected-detail').hidden=false;$('selected-title').textContent=`${row.name||row.code} · ${row.code}`;
      $('selected-tags').textContent=[row.frequency,pointLabel(p),stageLabel(row)].filter(Boolean).join(' · ');
      if(nested)$('selected-tags').textContent+=` · ${nested.frequency||'1m'} 区间证据：${lowerConfirmationText(row)}`;
      const status=state.data?.status||{};
      const periodFreshness=status.market_freshness?.[row.market]?.[row.frequency];
      const current=status.source_current===true&&(periodFreshness
        ?periodFreshness.state==='cutoff_current':status.cutoff_current===true);
      $('decision-title').textContent=row.historical_only?'已确认的一类结构 · 已退出当前候选':row.origin==='watchlist'?'人工关注 · 查看当前结构':row.stage==='entry_pending'?'正式第三买已确认 · 次次级入场证待核':isWaiting(row)?(pointStage(row)==='confirmed'?'5m 买卖点已确认 · 区间内 1m 证据待齐':`未确认预警 · ${row.frequency} ${POINTS[p.point_type]||'买卖点'}尚未确认`):current?(nested?'5m 主结构与区间内 1m 证据的联合条件齐备':'本次筛选通过 · 待人工判断'):status.frozen_native_review&&admissionStage(row)==='confirmed'?'批次截止时已确认':'本次结果待更新';
      if(row.operational_macd_risk?.risk_filter_state==='basic_avoid_on_selected_period')
        $('decision-title').textContent+=' · MACD基础避险';
      $('decision-detail').textContent=row.origin==='watchlist'?'关注组不代表买卖点确认。':
        `拐点 ${date(p.anchor_at)}。`+(nested
          ?`5m 主结构${pointStage(row)==='confirmed'?'可知':'预警可知'} ${date(p.available_at)}；`+
            `${nested.frequency||'1m'} ${['internal_divergence','internal_stroke_divergence'].includes(lowerEvidenceKind(row))?'内部比较':'买卖点'}证据可知 ${nested.state==='confirmed'?date(lowerEvidenceClock(row)):'尚待确认'}；${jointClockText(row)}。`
          :`${pointStage(row)==='confirmed'?'结构确认':'预警'} ${date(p.available_at)}。`)+
        (!isWaiting(row)&&row.confirmation_delay_sessions!==undefined?`主结构确认间隔 ${row.confirmation_delay_sessions} 个交易日。`:'')+
        (nested?` ${lowerEvidencePurpose(row)}`:'')+
        (isWaiting(row)&&row.stage!=='entry_pending'?` 待满足：${missing.map(c=>MISSING[c]||c).join('；')}。`:'')+
        (row.stage==='entry_pending'?' 这条正式第三买尚未取得当次筛选所需的次次级入场证，不能列为已选入场候选。':'');
      if(row.confirmation_segment?.state==='in_progress')$('decision-detail').textContent+=` 后继${{up:'向上',down:'向下'}[row.confirmation_segment.segment?.direction]||''}线段进行中，尚未完成。`;
      if(row.latest_recheck_closed_at)$('decision-detail').textContent+=` 最近有效性复核：行情截止 ${date(row.latest_recheck_closed_at)}，检查完成 ${date(row.latest_recheck_at)}。`;
      if(higherDetail)$('decision-detail').textContent+=` ${higherDetail}。`;
      if(row.operating_role)$('decision-detail').textContent+=` ${operatingText(row)}。`;
      if(p.evidence_scope==='native_center_signal')$('decision-detail').textContent+=
        ' 信号由本周期的确认线段和中枢生成。';
      showDecisionPrices(row);
      const exits=globalThis.PointExitInfo?.describe(row.exit_plan)
        || {stop:'依据不足',profit:'待结构证据',lines:[]};
      $('stop-loss-price').textContent=exits.stop;$('take-profit-price').textContent=exits.profit;
      list('exit-price-detail',exits.lines);
      const lowerExits=globalThis.PointExitInfo?.describe(row.confirmation_exit_plan);
      list('confirmation-exit-detail',nested?(['internal_divergence','internal_stroke_divergence'].includes(lowerEvidenceKind(row))
        ?[lowerEvidencePurpose(row),'内部比较没有独立买卖点退出计划；本候选的退出观察按 5m 主结构判断。']
        :lowerEvidenceKind(row)==='native_point'
          ?['1m 确认点独立参考：'+(lowerExits?`止损 ${lowerExits.stop}；止盈 / 退出 ${lowerExits.profit}`:'等待 1m 买卖点退出证据。'),
            '1m 买卖点用于目标区间确认；5m 退出观察仍按 5m 级别判断。',...(lowerExits?.lines||[])]
          :['等待对应区间的 1m 证据；5m 退出观察按主结构判断。']):[]);
      $('live-quote').textContent=quoteText(state.quotes.get(`${row.market}:${row.code}`));
      const established=(p.evidence_codes||[]).filter(c=>c!=='unified_strict_signal_engine').map(c=>EVIDENCE[c]||c);
      established.push(...(globalThis.PointExitInfo?.evidence?.(p) || []));
      if(p.center_zd_price!==undefined&&p.center_zd_price!==null)established.unshift(`中枢区间 [${price(p.center_zd_price)}, ${price(p.center_zg_price)}]${centerSequenceText(row)?' · '+centerSequenceText(row):''}`);
      if(row.center_sequence?.origin_center_started_at)established.push(`${row.center_sequence.origin_witness?'已核验序列的首中枢起始':'已观测到的较早中枢起始'}：${date(row.center_sequence.origin_center_started_at)}；之前中枢 ${row.center_sequence.preceding_center_ids.length} 个。`);
      if(row.audit?.cold_rebuild)established.push('独立重算通过');
      if(row.audit?.confirmation_replay)established.push('确认时刻回放通过');
      if(row.audit?.confirmation_boundary)established.push('确认前一根 K 线边界核对通过');
      const backgroundCheck=row.background_diagnostics;
      if(backgroundCheck?.analysis_purpose==='background_geometry_only') {
        const history=backgroundCheck.background_history_evidence||{};
        established.push(`30m 背景采用上市以来完整的 ${history.observed_bars??backgroundCheck.bars} 根已收盘 K 线；仅核验线段与中枢几何，不用短历史生成买卖点或 MACD 背驰。`);
      }
      if(backgroundCheck?.data_errors?.length)established.push('30m 背景未通过：'+backgroundCheck.data_errors.map(code=>state.data?.diagnostics?.reason_labels?.[code]||code).join('；'));
      if(backgroundCheck?.data_quality?.background_history_rejection) {
        const rejection=backgroundCheck.data_quality.background_history_rejection;
        const reasons={listing_or_price_metadata_unverified:'上市日期或价格基准的独立来源未核验',listing_calendar_unverified:'上市日至截止的交易日历未核验',listing_date_unverified:'上市日期不可核验',listing_session_coverage_incomplete:'上市以来的闭合交易会话未覆盖完整'};
        established.push('30m 短历史背景限制：'+(reasons[rejection]||rejection)+(backgroundCheck.data_quality.missing_bars?`，缺少 ${backgroundCheck.data_quality.missing_bars} 根 K 线。`:'。'));
      }
      if(p.price_anchor_unit_id&&p.price_anchor_unit_id!==p.anchor_unit_id)established.push('价格拐点取自完整比较组合的实际极值；确认仍需等待组合完成。');
      if(nested){
        if(nested.interval)established.push(`1m 检查区间：${date(nested.interval.start_after)} 至 ${date(nested.interval.end_at)}。`);
        if(nested.interval?.pivot_start_inclusive)established.push('开盘拐点窗口包含 09:30 的开盘记录。');
        if(nested.assessment?.checked_at)established.push(`1m 核验行情截止：${date(nested.assessment.checked_at)}；${lowerConfirmationText(row)}。`);
        if(nested.point)established.push(`对应 1m ${POINTS[nested.point.point_type]}${nested.point.variant==='weak_divergence'?'（弱二类，盘整背驰已核验）':''}：拐点 ${date(nested.point.anchor_at)}，${nested.state==='confirmed'?'确认':'观测'} ${date(nested.point.available_at)}。`);
        if(nested.divergence)established.push(`1m 内部${nested.divergence.direction==='down'?'下跌':'上涨'}力度比较：拐点 ${date(nested.divergence.anchor_at)}；证据可知 ${date(nested.divergence.available_at)}；${nested.divergence.strength_frequency||nested.strength_frequency||'周期待核对'} MACD 柱面积 C/A ${(100*nested.divergence.macd_area_ratio).toFixed(1)}%。`);
        if(nested.audit?.confirmation_replay)established.push('1m 确认时刻回放通过');
      }
      if(row.historical_only){
        const reasons={FIRST_ADVANCED_TO_SECOND:'已推进到二类点',CONFIRMING_SEGMENT_COMPLETED:'后继反向线段已完成'};
        established.push('退出原因：'+(row.history?.reasons||[]).map(r=>reasons[r]||r).join('；'));
        if(row.history?.simultaneous_confirmation)established.push('一类点与二类点在同一时刻可被确认，因此一类点直接进入历史结构。');
        for(const next of row.history?.successors||[])established.push(`后续 ${POINTS[next.point_type]||next.point_type}：拐点 ${date(next.anchor_at)}，确认 ${date(next.available_at)}。`);
        $('decision-detail').textContent+=' 本条保留原始确认事实用于复核，已经退出当前交易候选。';
      }
      if(Number.isInteger(row.confirmation_delay_bars))established.push(`本周期结构在价格拐点后 ${row.confirmation_delay_bars} 根 K 线确认；拐点时刻与可知时刻分别显示。`);
      if(row.filter_facts?.late_scan){
        const late=row.filter_facts.late_scan;
        established.push(`本轮选股核验完成于 ${date(late.finished_at)}，该点实时提醒窗口已于 ${date(late.deadline)} 结束。`);
      } else if (Number.isFinite(row.filter_facts?.reminder_deadline)) {
        established.push(`按原确认时钟，实时提醒最晚截止于 ${date(row.filter_facts.reminder_deadline)}。实际发送以通知回执为准。`);
      }
      if(row.confirmation_timing){
        const timing=row.confirmation_timing;
        if(Number.isFinite(timing.known_close))established.push(`点位在 ${date(timing.structure_available_at)} 首次可知，当根收盘 ${price(timing.known_close)}。拐点价用于标记历史极值。`);
        const reasons={characteristic_fractal:'无缺口特征分型结束证据',segment_commit:'线段锁定证据',selected_center_body:'当前中枢成员归属',center_turn:'相邻中枢转折与回试证据',structural_dependencies:'结构依赖条件'};
        if(timing.segment_available_at)established.push(`线段结束证据可知：${date(timing.segment_available_at)}；主结构限制环节：${reasons[timing.limiting_evidence]||'待核对'}。`);
        if(timing.window_ended_at_confirmation)established.push('本条证据到齐时，后继走势已经完成，当前交易窗口已结束；历史确认事实仍保留。');
        if(Number.isFinite(timing.lower_additional_seconds))established.push(timing.lower_additional_seconds===0?'1m 证据早于或同步于主结构，没有额外等待。':`1m 证据比主结构晚 ${Math.ceil(timing.lower_additional_seconds/60)} 个自然分钟；不计作主周期结构确认延迟。`);
      }
      for(const [period,repair] of [[row.frequency,row.history_repair],['30m',row.background_30m?.history_repair]]){
        if(repair?.filled_bars)established.push(`${period} 历史 ${repair.filled_bars} 根 K 线由完整本地 1m 数据合成补齐，采用分钟汇总口径，可能与行情源原生大周期数值略有差异。`);
      }
      if(p.point_type?.startsWith('2')&&p.parent_point_id)established.push('本条二类点以已确认的同级一类点为来源，并核验其后的首次完整回试；不接受无一类父点的独立二类。');
      list('evidence-established',established.length?established:['请结合图表观察当前中枢和买卖点。']);
      list('evidence-missing',[
        ...missing.map(c=>MISSING[c]||c),...(row.decision_reasons||[]).map(c=>state.data?.diagnostics?.reason_labels?.[c]||c),
        ...(row.observation_validation==='legacy_not_rechecked'?['本条来自本轮保留的未确认记录，尚未按新检查重新选股；请结合当前图表观察。']:[]),
        '人工核对中枢区间、背驰依据与组合边界；程序复算通过不等于人工规则已经确认。',
        row.operating_role==='independent'?row.frequency+' 买卖点经本周期回放确认。':mainOnlyBuy(row)?'非持仓买点按 5m 主结构和当前选股条件核验。':
        row.operating_role==='trade'?'本条交易点须经对应区间内 1m 确认。30m 提供背景和逆势风险提示。':
        row.operating_role==='short_term'?'本条为 1m 短差信号，5m 交易状态另行确认。':
        p.evidence_scope==='native_center_signal'?`${row.frequency} 独立按本周期中枢信号判定；图中其他周期仅用于对照。`:
          nested?'日线和 30m 用于背景观察；入选依据为 5m 主信号及其对应区间内的 1m 结构确认。':'各物理周期独立核对。']);
      list('evidence-risk',row.origin==='watchlist'?['以图中实际结构确认风险边界。']:[
        `结构失效边界 ${price(p.invalidation_price)}；原拐点 ${price(p.anchor_price)}。`,
        ...(operationalRiskText(row.operational_macd_risk)?[operationalRiskText(row.operational_macd_risk)]:[]),
        '本次任务只评价截止时刻之前的 K 线；新行情出现后需重新确认有效性。',
        ...(p.evidence_scope==='native_center_signal'?['后续同周期反向点更晚确认后，本条当前提醒结束；历史图表标记仍保留。']:[]),
        p.point_type==='3buy'?'三买成立要求首次完整回试的最低点严格高于中枢上沿，触及不成立；确认后的结构止损参考以跌破上沿为触发条件。':p.point_type==='3sell'?'三卖成立要求首次完整回抽的最高点严格低于中枢下沿，触及不成立；确认后的结构止损参考以升破下沿为触发条件。':'继续核对后续反向结构与背驰。']);
      $('raw-evidence').textContent=JSON.stringify(row,null,2);
      if(changed)renderReview();
      renderChart();
    }
    function syncPeriodControls() {
      const primary=$('chart-source').value==='live'&&$('chart-layout').value!=='single';
      periodButtons.forEach(b=>{
        b.hidden=state.selected?.operating_role==='independent'&&!POINT_PERIODS.includes(b.dataset.frequency);
        const active=b.dataset.frequency===state.frequency;
        b.classList.toggle('active',active);b.setAttribute('aria-pressed',String(active));
      });
      $('chart-frequency').textContent=`${primary?'首图周期':'图表周期'}：${{d:'日线',w:'周线',m:'月线'}[state.frequency]||state.frequency}`;
    }
    function stopChartSync() {
      if(state.stopChartSync)state.stopChartSync();
      state.stopChartSync=null;
    }
    function watchChartInterval() {
      stopChartSync();
      if(!state.selected||$('chart-source').value!=='live')return;
      const frame=$('chart-frame'),doc=frame.contentDocument;
      let stopped=false,timer=null,tries=0;
      const subscriptions=[];
      const current=()=>!stopped&&frame.contentDocument===doc&&state.selected&&$('chart-source').value==='live';
      state.stopChartSync=()=>{
        stopped=true;
        if(timer!==null)clearTimeout(timer);
        for(const [subscription,changed] of subscriptions){
          try{subscription.unsubscribe(null,changed);}catch(_){/* 之前的iframe可能已经被释放了。 */}
        }
      };
      function attach() {
        if(!current())return;
        const widgets=Array.from(frame.contentWindow?.chart_widgets||[]);
        // iframe 加载可以先于异步图表初始化。一旦组件存在，onChartReady 即拥有就绪状态；无需重复图表轮询。
        if(widgets.length!==(CHART_COUNTS[$('chart-layout').value]||1)||widgets.some(w=>!w?.onChartReady)){
          if(++tries<240)timer=setTimeout(attach,250);return;
        }
        const charts=widgets.map(()=>null);
        const changed=()=>{
          if(!current()||!charts[0]||widgets.some((w,i)=>frame.contentWindow.chart_widgets[i]!==w))return;
          const periods=charts.map((chart,i)=>{
            if(!chart)return state.chartPeriods[i];
            const actual=String(chart.resolution()).toUpperCase();
            const interval={D:'1D',W:'1W',M:'1M'}[actual]||actual;
            return Object.keys(INTERVALS).find(f=>INTERVALS[f]===interval);
          });
          if(periods.some(f=>!f))return;
          state.chartPeriods=periods;state.frequency=periods[0];
          state.chartKey=[state.selected.market,state.selected.code,state.frequency,$('chart-layout').value].join(':');
          syncPeriodControls();
          $('open-chart').href=chartUrl(state.selected,state.frequency,$('chart-layout').value,periods);
        };
        widgets.forEach((widget,i)=>widget.onChartReady(()=>{
          if(!current()||frame.contentWindow.chart_widgets[i]!==widget)return;
          charts[i]=widget.activeChart();
          const subscription=charts[i].onIntervalChanged();
          subscriptions.push([subscription,changed]);subscription.subscribe(null,changed);changed();
        }));
      }
      attach();
    }
    function renderChart(force=false) {
      const row=state.selected;if(!row)return;
      const evidenceAvailable=!row.refresh_state&&row.origin!=='watchlist'&&row.evidence_chart_available!==false;
      if(!evidenceAvailable)$('chart-source').value='live';
      const frozen=evidenceAvailable&&$('chart-source').value==='evidence';
      $('chart-source').disabled=!evidenceAvailable;
      $('chart-layout').disabled=frozen;
      $('chart-stage').dataset.chartLayout=frozen?'single':$('chart-layout').value;
      const evidencePeriods=row.nested_confirmation?['5m','1m']:[row.frequency];
      if(frozen&&!evidencePeriods.includes(state.frequency))state.frequency=row.frequency;
      $('chart-locate-point').hidden = !(frozen && row.frequency === state.frequency
        && row.point?.status === 'confirmed' && row.point.point_id);
      document.querySelectorAll('[data-frequency]').forEach(b=>{b.disabled=frozen&&!evidencePeriods.includes(b.dataset.frequency);});
      $('chart-context').textContent=frozen?'与缠论结构解盘共用图表；当前显示选股截止时保存的行情与结构，不接入后续行情。':'与缠论结构解盘共用图表及显示设置，按独立周期更新。当前结构可能与选股截止时刻不同。'+(!evidenceAvailable&&row.origin!=='watchlist'?' 本条旧记录未保存完整图表证据，原始候选依据见下方。':'');
      if(frozen){
        state.chartPeriods=[state.frequency];syncPeriodControls();
        const url=evidenceUrl(row,state.data.source,state.frequency),key='evidence:'+state.data.source+':'+row.id+':'+state.frequency;
        $('open-chart').href=url;$('open-chart').textContent='新窗口查看本次证据图';
        if(!state.chartVisible){$('chart-status').textContent='滚动到图表时加载';return;}
        if(force||state.chartKey!==key){stopChartSync();state.chartKey=key;$('chart-frame').src=url;$('chart-status').textContent='正在读取本次保存的证据';}
        return;
      }
      const layout=$('chart-layout').value,key=[row.market,row.code,state.frequency,layout].join(':');
      const periods=state.chartKey===key&&state.chartPeriods.length===(CHART_COUNTS[layout]||1)
        ?state.chartPeriods:chartPeriods(row,state.frequency,layout,state.workspaceSettings);
      state.chartPeriods=periods;syncPeriodControls();
      const url=chartUrl(row,state.frequency,layout,periods);
      $('open-chart').href=url;
      $('open-chart').textContent='完整图表 ↗';
      if(!state.chartVisible){$('chart-status').textContent='滚动到图表时加载';return;}
      if(!force&&state.chartKey===key)return;
      const previous=state.chartKey.split(':'),frame=$('chart-frame');
      // 复用图表已有的符号过渡和绘图隔离机制。
      if(!force&&previous[3]===layout&&previous[0]===row.market){
        try {
          const host=frame.contentWindow, widgets=host.chart_widgets;
          const count=CHART_COUNTS[layout];
          if(widgets?.length===count&&typeof host.change_chart_ticker==='function'){
            const charts=widgets.map(w=>w.activeChart());
            if(charts.every(c=>typeof c.setResolution==='function')){
              host.change_chart_ticker(row.market,row.code);
              state.chartKey=key;
              charts.forEach((c,i)=>c.setResolution(INTERVALS[periods[i]]));
              $('chart-status').textContent='已向图表发送切换请求';return;
            }
          }
        }catch(_){/* 初始加载或图表不完整时会回退到其确切的URL。 */}
      }
      stopChartSync();state.chartKey=key;frame.src=url;$('chart-status').textContent='正在加载图表，结构进度见图内提示';
    }
    function reviewFormValue() {
      return {judgements:Object.fromEntries(Array.from($('review-form').querySelectorAll('select[name]'),e=>[e.name,e.value])),notes:$('review-notes').value};
    }
    function draftKey(){return `${state.data?.source}:${state.selected?.id}`;}
    function renderReview() {
      if(!state.selected)return;
      const id=state.selected.id, stored=state.reviews.latest[id],draft=state.drafts.get(draftKey());
      const values=draft||stored;
      $('review-fields').disabled=!!state.selected.refresh_state||state.selected.origin==='watchlist'||state.selected.detail_loaded===false;
      for(const select of $('review-form').querySelectorAll('select[name]'))select.value=values?.judgements?.[select.name]|| (select.name==='disposition'?'WATCH':'UNCERTAIN');
      $('review-notes').value=values?.notes||'';
      $('review-state').textContent=stored?`最近保存 ${date(stored.saved_at)}`:'待人工复核';
      $('review-message').textContent=state.selected.refresh_state?'本轮结果更新后可保存复核记录。':state.selected.origin==='watchlist'?'关注标的需先产生正式候选，才能保存该候选的复核记录。':draft?'未保存的草稿已保留':'';
      const history=state.reviews.history.filter(r=>r.candidate_id===id);
      $('review-history-count').textContent=history.length;
      $('review-history').replaceChildren(...history.map(r=>{const a=node('article');a.append(node('strong',date(r.saved_at)),node('p',r.notes||'未填写笔记'),node('small',`处置：${{WATCH:'继续观察',REJECT:'拒绝',NEEDS_MORE_DATA:'需要更多数据'}[r.judgements.disposition]}`));return a;}));
    }
    function clearSelection() {
      state.detailSerial++;
      stopChartSync();
      state.selected=null;$('selected-detail').hidden=true;$('selected-title').textContent='当前筛选未选中标的';
      $('selected-tags').textContent='';
      $('chart-frame').src='about:blank';state.chartKey='';state.chartPeriods=[];$('open-chart').href='/';
    }
    function showResults(data) {
      if(data.status?.restart_required||data.status?.runtime_current===false){
        data={...data,candidates:[],historical_candidates:[]};
        state.details.clear();state.detailRetries.clear();
        if(state.selected?.origin!=='watchlist')clearSelection();
      }
      const changed=state.data?.source!==data.source;
      state.data=data;indexResults(data);
      if(changed){
        if(state.selected?.origin!=='watchlist'&&!candidateById.has(state.selected?.id))clearSelection();
        state.details.clear();state.detailRetries.clear();state.queuePage=1;state.reviews={latest:{},history:[]};state.reviewsLoadedSource=null;state.reviewsReadySource=null;state.reviewSerial++;
        if(state.selectionRestore.source&&state.selectionRestore.source!==data.source)cancelSelectionRestore();
      }
      renderSummary();renderQueue({followSelection:true});
      void refreshQuotes();
    }
    function showRunTransition(status) {
      const source=status.run_id||'idle';
      if(source===state.data?.source){showResults({...state.data,status});return;}
      const settings=status.settings||{};
      const candidates=(state.data?.candidates||[]).filter(row=>
        (!settings.frequencies?.length||settings.frequencies.includes(row.frequency))&&
        (!settings.point_types?.length||settings.point_types.includes(row.point?.point_type))&&
        (settings.scope!=='codes'||row.market==='a'&&(settings.codes||[]).includes(row.code))&&
        (settings.scope!=='symbols'||(settings.symbols||[]).some(s=>s.market===row.market&&s.code===row.code))&&
        settings.scope!=='watchlist'&&
        (settings.scope!=='all_a'||row.market==='a')).map(row=>({...row,
          result_source:row.result_source||state.data.source,refresh_state:'pending',detail_loaded:true,evidence_chart_available:false}));
      showResults({...state.data,source,candidates,historical_candidates:[],status:{...status,previous_result_count:candidates.length,current_result_count:0}});
    }
    function renderRunControls() {
      const status=state.data?.status,active=activeRun(status?.status);
      $('start').disabled=!status||active||state.mutationPending||status.restart_required||status.runtime_current===false;
      $('start').textContent=status?.run_id?'重新选股':'开始选股';
      $('cancel').hidden=!active;$('cancel').disabled=!active||status?.cancel_requested||state.mutationPending;
      $('cancel').textContent=status?.cancel_requested?'正在取消…':'取消选股';
      $('screen-fields').disabled=state.mutationPending;$('refresh').disabled=state.mutationPending;
      $('run-progress').hidden=!active;$('run-progress').max=status?.total||1;$('run-progress').value=status?.completed||0;
      if(!state.settingsInitialized&&status){
        state.settingsInitialized=true;
        const s=status.settings;
        if(s&&!state.settingsEdited){
          $('scope').value=s.watch_groups?.length?'watchlist_groups':s.scope==='symbols'?'codes':s.scope;
          state.scanGroups=s.watch_groups||[];
          const markets=[...new Set((s.symbols||[]).map(symbol=>symbol.market))];
          $('code-market').value=markets.length>1?'mixed':markets[0]||'a';
          $('codes').value=s.scope==='symbols'?(s.symbols||[]).map(symbol=>markets.length>1?symbol.market+':'+symbol.code:symbol.code).join(', '):(s.codes||[]).join(', ');
          const periods=s.timeframe_policy===POLICY?s.frequencies:POINT_PERIODS;
          for(const p of POINT_PERIODS)$('scan-'+p).checked=periods.includes(p);
          $('recent').value=s.recent_sessions;$('anchor').value=s.max_anchor_sessions;
          $('workers').value=status.source_current===false?16:(s.workers??16);
          $('max-gain').value=s.max_anchor_gain_pct??10;$('exclude-st').checked=s.exclude_st!==false;
          if($('include-weak-second'))$('include-weak-second').checked=s.include_weak_second===true;
          renderScopeGroups();updateScope();
        }
      }
    }
    function renderScopeGroups(){
      const selected=new Set(state.scanGroups);
      const groups=state.availableGroups||[];
      const names=groups.map(group=>group.name);
      $('screen-watch-groups').replaceChildren(...[...names,...state.scanGroups.filter(name=>!names.includes(name))].map(name=>{
        const option=node('option',name+(!names.includes(name)?'（未找到，请重选）':''));option.value=name;option.selected=selected.has(name);return option;
      }));
      $('scope-groups-status').textContent=state.groupCatalogError?'分组读取失败：'+state.groupCatalogError:state.availableGroups===null?'正在读取分组…':groups.length?'可选择多个分组；与下方开图使用的当前分组独立。':'当前没有可扫描的自选分组。';
    }
    function updateScope() {
      const codes=$('scope').value==='codes',groups=$('scope').value==='watchlist_groups';
      $('codes-label').hidden=!codes;$('code-market-label').hidden=!codes;$('codes').required=codes;
      $('scope-groups-panel').hidden=!groups;$('screen-watch-groups').required=groups;
      const market=$('code-market').value||'a';
      $('codes').placeholder={a:'SH.600088, SZ.301004',us:'AAPL.US, MSFT.US',hk:'00700.HK',currency_spot:'BTC/USDT',currency:'BTC/USDT:USDT',mixed:'a:SH.600088, us:AAPL.US'}[market]||'';
    }
    function screeningSettings() {
      const selectedScope=$('scope').value,market=$('code-market').value||'a';
      const values=$('codes').value.toUpperCase().split(/[\s,，;；]+/).filter(Boolean);
      const scope=selectedScope==='watchlist_groups'?'watchlist':selectedScope==='codes'&&market!=='a'?'symbols':selectedScope;
      const frequencies=POINT_PERIODS.filter(p=>$('scan-'+p).checked);
      if(!frequencies.length)throw new Error('请至少选择一个选股周期');
      const settings={scope,codes:scope==='codes'?values:[],
        strategy:'direct_structural',
        frequencies,timeframe_policy:POLICY,
        structural_levels:[0],
        point_types:Object.keys(POINTS),
        recent_sessions:Number($('recent').value),max_anchor_sessions:Number($('anchor').value),workers:Number($('workers').value),
        max_anchor_gain_pct:Number($('max-gain').value),exclude_st:$('exclude-st').checked,
        include_weak_second:$('include-weak-second')?.checked===true};
      if(selectedScope==='watchlist_groups')settings.watch_groups=Array.from($('screen-watch-groups').selectedOptions||[],option=>option.value);
      if(scope==='symbols')settings.symbols=values.map(code=>{
        if(market!=='mixed')return {market,code};
        const separator=code.indexOf(':');
        if(separator<1)throw new Error('混合市场代码需填写市场前缀，例如 a:SH.600088, us:AAPL.US');
        return {market:code.slice(0,separator).toLowerCase(),code:code.slice(separator+1)};
      });
      return settings;
    }
    async function changeRun(action) {
      const current=state.data?.status;
      if(state.mutationPending||!current)return;
      if(action==='start'?activeRun(current.status):(!activeRun(current.status)||current.cancel_requested))return;
      state.mutationPending=true;++state.serial;renderRunControls();message('');
      let changed=false;
      try {
        const status=await api('/screening/'+action,action==='start'?screeningSettings():{});
        showRunTransition(status);
        state.version='';changed=true;
      }catch(error){message(error.message);}
      finally{state.mutationPending=false;renderRunControls();}
      if(changed)await refresh(true);
    }
    async function loadReviews(source, serial) {
      if(state.savingReview)return;
      const request=++state.reviewSerial,writeEpoch=state.reviewWriteEpoch;
      const reviews=await api('/screening/reviews?'+new URLSearchParams({source}));
      if(serial!==state.serial||request!==state.reviewSerial||source!==state.data?.source||writeEpoch!==state.reviewWriteEpoch)return;
      state.reviews=reviews;state.reviewsLoadedSource=source;state.reviewsReadySource=source;
      renderSummary();renderQueue();renderReview();
    }
    async function refresh(force=false) {
      if(state.mutationPending||state.refreshPending)return;
      state.refreshPending=true;
      const serial=++state.serial;
      let newerProofStatus=null;
      try {
        if(!force) {
          const status=await api('/screening/status');
          if(serial!==state.serial)return;
          if(state.data?.source===(status.run_id||'idle')&&status.storage_capacity){
            const previous=state.data.status.storage_capacity;
            state.data.status.storage_capacity=status.storage_capacity;
            if(previous?.state!==status.storage_capacity.state||previous?.free_gib!==status.storage_capacity.free_gib)renderSummary();
          }
          if(state.data?.source===(status.run_id||'idle')&&[
            'source_current','current_source_revision','result_reader_revision','runtime_current','current_reader_revision','live_recheck_version'
          ].some(key=>status[key]!==state.data.status[key]))newerProofStatus=status;
          if(version(status)===state.version&&!state.data?.status.previous_result_count&&!state.data?.status.previous_results_loading){
            if(state.reviewsLoadedSource!==state.data?.source)await loadReviews(state.data.source,serial);
            if(serial===state.serial)message('');
            return;
          }
          if(state.data&&state.data.source!==(status.run_id||'idle')) {
            showRunTransition(status);
          }
        }
        const data=await api('/screening/workbench?compact=1');
        if(serial!==state.serial)return;
        showResults(data);state.version=data.status.results_loading?'':version(data.status);
        // 新的结果证明已经安装完毕。后续的审核过程中，如果发现任何问题，也不得使这些经过验证的候选者或其图表失效。
        newerProofStatus=null;
        message(data.status.results_loading?(data.status.previous_result_count?'正在读取本轮结果，上次结果将逐步替换。':data.status.results_available?`已展示 ${data.status.results_through} ${data.status.progress_unit==='symbol_period'?'个标的周期':'只标的'}中通过核验的候选，正在读取新增结果。`:RESULTS_LOADING):'');
        if(data.status.results_loading&&!data.status.results_available)return;
        state.reviewsLoadedSource=null;
        await loadReviews(data.source,serial);
      }catch(error){
        if(serial===state.serial){
          if(newerProofStatus){
            // 状态读取已覆盖显示的证明。
            // 读取的结果失败，无法将这些行视为可操作的。请保留reviews/drafts信息，并在下一次轮询时重新尝试处理已验证的列表。
            const previous=(state.data?.candidates||[]).map(row=>({...row,
              result_source:row.result_source||state.data.source,refresh_state:'limited',
              detail_loaded:true,evidence_chart_available:false}));
            showResults({source:newerProofStatus.run_id||'idle',status:{...newerProofStatus,
              previous_result_count:previous.length,current_result_count:0,
              results_loading:true,results_available:false},candidates:previous,sectors:state.data?.sectors||[],point_counts:{}});
            state.version='';
          }
          message(error.message);
        }
      }
      finally{state.refreshPending=false;retrySelectedDetail();}
    }
    function renderWatch() {
      const marketNames=MARKET_NAMES;
      for(const market of new Set(state.watch.map(row=>row.market))){
        if(!Array.from($('market-filter').options).some(o=>o.value===market)){
          const option=node('option',marketNames[market]||market);option.value=market;$('market-filter').append(option);
        }
      }
      const group=state.watchGroup;
      $('watch-count').textContent=!group?(state.watchError?'分组读取失败':'暂无分组'):state.watchLoading?`${group} · 正在读取…`:
        state.watchError?`${group} · 读取失败${state.watchLoaded?`（上次 ${state.watch.length} 个标的）`:''}`:
        `${group} · ${state.watch.length} 个标的`;
      const counts=new Map();
      for(const row of state.watch)counts.set(row.market,(counts.get(row.market)||0)+1);
      const order=Object.keys(marketNames);
      $('watch-market-counts').textContent=state.watchLoaded?[...counts].sort(([a],[b])=>{
        const rank=market=>order.includes(market)?order.indexOf(market):order.length;
        return rank(a)-rank(b)||String(a).localeCompare(String(b));
      }).map(([market,count])=>`${marketNames[market]||market||'未标注市场'} ${count}`).join(' · '):'';
      watchPrices.clear();
      $('watch-list').replaceChildren(...state.watch.map(row=>{
        const button=node('button',undefined,'watch-stock');button.type='button';button.dataset.watchId=`watch:${row.market}:${row.code}`;
        button.setAttribute('aria-pressed',String(state.selected?.id===button.dataset.watchId));
        const title=node('span',row.name||row.code);title.append(node('small',`${marketNames[row.market]||row.market||'未标注市场'} · ${row.code}`));
        const quote=node('span',undefined,'watch-price');trackPrice(watchPrices,row,quote);
        renderQuote(quote,state.quotes.get(symbolKey(row)));
        button.append(title,quote);
        button.addEventListener('click',()=>{cancelSelectionRestore();
          selectRow(watchRow(row));renderQueue({followSelection:true});mobileView('chart');});return button;
      }));
    }
    async function refreshWatch({userAction=false}={}) {
      const serial=++state.watchSerial;
      const group=$('watch-group').value;
      if(state.watchGroup!==group){state.watch=[];state.watchLoaded=false;}
      if(!group)state.watchLoaded=true;
      state.watchGroup=group;state.watchError='';state.watchLoading=!!group;
      if(userAction){state.preferredWatchGroup=group;persistView();}
      $('watch-status').textContent=group?'正在读取当前分组…':'暂无可用自选分组，可在分组管理中添加。';
      $('watch-quote-status').textContent='';renderWatch();if(state.data)renderQueue();
      if(!group)return;
      try{
        const data=await api('/get_zixuan_stocks/a/'+encodeURIComponent(group));
        if(serial!==state.watchSerial)return;
        if(!Array.isArray(data.data))throw new Error('分组返回数据无效，请重试。');
        state.watch=data.data;state.watchLoaded=true;state.watchLoading=false;
        $('watch-status').textContent=state.watch.length?'统计当前分组的全部标的，点击可查看图表。':'当前分组暂无标的，可在自选分组管理中添加。';renderWatch();if(state.data)renderQueue({followSelection:true});void refreshQuotes();
      }catch(error){if(serial===state.watchSerial){state.watchLoading=false;state.watchError=error.message;$('watch-status').textContent=error.message;renderWatch();}}
    }
    async function initWatch() {
      const serial=++state.watchSerial;
      state.watchGroupsReady=false;state.watchLoaded=false;
      state.groupCatalogError='';
      try{
        const groups=await api('/get_zixuan_groups/a');
        if(serial!==state.watchSerial)return;
        state.availableGroups=groups;renderScopeGroups();
        $('watch-group').replaceChildren(...groups.map(g=>{const o=node('option',g.name);o.value=g.name;return o;}));
        $('watch-group').value=groups.some(g=>g.name===state.preferredWatchGroup)?state.preferredWatchGroup:
          groups.some(g=>g.name==='我的关注')?'我的关注':groups[0]?.name||'';
        state.watchGroupsReady=true;
        await refreshWatch();
      }catch(error){
        if(serial!==state.watchSerial)return;
        state.watchGroupsReady=false;state.watchLoaded=false;state.watchLoading=false;state.watchError=error.message;
        state.groupCatalogError=error.message;$('scope-groups-status').textContent='分组读取失败：'+error.message;
        renderWatch();$('watch-status').textContent=error.message;
      }
    }
    async function refreshQuotes() {
      if(!$('auto-quotes').checked||document.hidden)return;
      const expired=new Set();
      for(const [key,quote] of state.quotes){
        if(!quote.stale&&quoteStale(quote)){state.quotes.set(key,{...quote,stale:true});expired.add(key);}
      }
      if(expired.size)renderQuoteDisplays(expired);
      const targets=[...(state.selected?[state.selected]:[]),...pageRows(state.rows,state.queuePage,state.queuePageSize).rows.slice(0,15),...state.watch];
      const groups=new Map();for(const row of targets){if(!groups.has(row.market))groups.set(row.market,new Set());groups.get(row.market).add(row.code);}
      for(const [market,request] of state.quoteRequests){
        if(!groups.has(market)){clearTimeout(request.timer);request.timer=null;request.wanted=null;}
      }
      const jobs=[];
      for(const [market,codes] of groups){
        const signature=JSON.stringify([...codes].sort());
        let request=state.quoteRequests.get(market);
        if(!request){request={inflight:false,nextAt:0,state:'idle',timer:null,batches:[],cooldownUntil:0};state.quoteRequests.set(market,request);}
        request.wanted=signature;
        if(request.inflight)continue;
        if(request.signature!==signature){
          const targets=[...codes];request.batches=[];request.signature=signature;
          for(let offset=0;offset<targets.length;offset+=80)request.batches.push({codes:targets.slice(offset,offset+80),nextAt:0,state:'idle'});
        }
        if(Date.now()<request.cooldownUntil)continue;
        const due=request.batches.filter(batch=>Date.now()>=batch.nextAt);
        if(!due.length)continue;
        clearTimeout(request.timer);request.timer=null;
        request.inflight=true;
        jobs.push((async()=>{
          try{
            for(const batch of due){
              if(request.wanted!==signature||!$('auto-quotes').checked||document.hidden)break;
              try{
                const data=await api('/ticks',{market,codes:JSON.stringify(batch.codes)},true);
                if(data.quote_state==='deferred'){
                  batch.state='waiting';batch.nextAt=Date.now()+quoteWait(data.retry_after_seconds,5);
                  request.cooldownUntil=batch.nextAt;break;
                }
                if(request.wanted!==signature)break;
                const missing=new Set(batch.codes),changed=new Set();
                for(const tick of data.ticks||[]){
                  if(!missing.delete(tick.code))continue;
                  const key=`${market}:${tick.code}`;
                  const old=state.quotes.get(key);
                  if(!old||old.price!==tick.price||old.rate!==tick.rate||quoteStale(old)!==!!tick.stale)changed.add(key);
                  state.quotes.set(key,{...tick,received_at:Date.now()});
                }
                markQuoteReferences(market,missing,changed);
                batch.state=missing.size?'partial':'ready';batch.nextAt=Date.now()+15000;renderQuoteDisplays(changed);
              }catch(error){
                batch.state='error';batch.nextAt=Date.now()+quoteWait(error.retryAfterSeconds,15);
                renderQuoteDisplays(markQuoteReferences(market,batch.codes));
                // 请遵守明确的供应商延迟时间规定，而单个批次的故障不应导致剩余库存无法更新。
                if(error.status===429||Number(error.retryAfterSeconds)>0){request.cooldownUntil=batch.nextAt;break;}
              }
            }
          }finally{
            request.inflight=false;
            request.state=request.batches.some(b=>b.state==='error'||b.state==='partial')?'error':request.batches.some(b=>b.state==='waiting')?'waiting':'ready';
            const next=Math.max(request.cooldownUntil,Math.min(...request.batches.map(b=>b.nextAt)));
            scheduleQuote(request,(next-Date.now())/1000,1);
            renderQuoteStatus();
            if(request.wanted&&request.wanted!==signature&&Date.now()>=request.cooldownUntil)void refreshQuotes();
          }
        })());
      }
      renderQuoteStatus();
      await Promise.allSettled(jobs);
    }
    function markQuoteReferences(market,codes,changed=new Set()){
      for(const code of codes){
        const key=`${market}:${code}`,quote=state.quotes.get(key);
        if(quote&&!quote.stale){state.quotes.set(key,{...quote,stale:true});changed.add(key);}
      }
      return changed;
    }
    function quoteWait(seconds,fallback){
      const wait=Number(seconds);return (Number.isFinite(wait)&&wait>0?Math.max(1,wait):fallback)*1000;
    }
    function scheduleQuote(request,seconds,fallback) {
      const delay=quoteWait(seconds,fallback);
      request.nextAt=Date.now()+delay;
      clearTimeout(request.timer);
      if(request.wanted)request.timer=setTimeout(()=>{request.timer=null;void refreshQuotes();},delay);
    }
    function renderQuoteStatus() {
      if(state.watchLoading||state.watchError||!state.watch.length)return;
      const markets=[...new Set(state.watch.map(row=>row.market))];
      const requests=markets.map(market=>state.quoteRequests.get(market));
      $('watch-quote-status').textContent=requests.some(request=>request?.state==='error')?'部分行情暂不可用':
        requests.some(request=>request?.inflight||request?.state==='waiting')?'行情加载中…':'';
    }
    function trackPrice(index,row,element){
      const key=symbolKey(row);
      if(!index.has(key))index.set(key,[]);
      index.get(key).push(element);
    }
    function renderQuoteDisplays(changed){
      // 同一标的可同时出现在多个周期和上批结果中。只改报价，保留按钮焦点和事件。
      const selected=state.selected&&symbolKey(state.selected);
      for(const key of changed){
        const quote=state.quotes.get(key);
        for(const element of watchPrices.get(key)||[])renderQuote(element,quote);
        for(const element of queuePrices.get(key)||[])element.textContent=quoteText(quote);
        if(selected===key)$('live-quote').textContent=quoteText(quote);
      }
    }
    function resetFilters(origin=state.filters.origin) {
      cancelSelectionRestore();
      state.filters=viewFilters(origin,state.filters.signal_period);state.queuePage=1;
      state.sectorPage=1;state.sectorLevel='industry';state.sectorMatchesOnly=true;
      $('advanced-filters').open=false;$('include-previous').checked=true;
      $('signal-search').value='';$('sector-search').value='';
      syncFilterControls();
      persistView();
    }
    function signalFilterText() {
      const conditions=periodPointConditions(state.filters);
      const points=conditions.map(c=>POINTS[c.point]);
      return `${state.filters.signal_period} · ${!points.length?'未选择买卖点':points.length===6?'全部买卖点':points.join('、')}`;
    }
    function renderActiveFilters() {
      const f=state.filters,parts=f.origin==='watchlist'?['当前关注组图表']:[signalFilterText(),f.origin==='history'?'已退出一类点结构':'',
        !f.include_previous?'仅本轮结果':'',f.origin==='all'?'含当前关注组图表':''];
      if(f.market!=='all')parts.push(`市场：${MARKET_NAMES[f.market]||f.market}`);
      if(f.point_status==='confirmed')parts.push('仅已确认');
      if(f.query.trim())parts.push(`搜索：${f.query.trim()}`);
      if(f.sector)parts.push(`板块：${sectorNames[f.sector]||'所选板块'}`);
      if(f.center_order==='verified_first')parts.push('仅看首中枢的三买、三卖');
      const clockName={structure:'主结构确认',trade:'交易条件齐备',anchor:'价格拐点'}[f.time_basis]||'主结构确认';
      if(f.age!=='all')parts.push(`${clockName}：${f.age==='0'?'本轮交易日':`最近 ${Number(f.age)+1} 个交易日`}`);
      if(f.gain!=='all')parts.push(`绝对价格距离 ≤ ${f.gain}%`);
      if(f.background!=='all')parts.push('30m '+({aligned:'顺势',countertrend:'逆势',range:'震荡',unverified:'待核验'}[f.background]||''));
      if(f.origin==='history'&&f.history_reason!=='all')parts.push(f.history_reason==='FIRST_ADVANCED_TO_SECOND'?'已推进到二类点':'后继反向线段完成');
      if(f.review!=='all')parts.push(f.review==='reviewed'?'已复核':'待复核');
      if(f.higher!=='all')parts.push({aligned:'联动支持',turning:'转折候选',countertrend:'逆向风险',mixed:'信号分歧',independent:'本周期信号',insufficient:'联动依据不足',unverified:'联动待核验'}[f.higher]);
      if(f.sort==='distance')parts.push('按靠近拐点排序');
      if(f.sort==='recent')parts.push(`${clockName}从新到旧`);
      $('active-filter-summary').textContent=parts.filter(Boolean).join(' · ');
    }
    function renderSignalSelection() {
      const conditions=periodPointConditions(state.filters);
      const watchOnly=state.filters.origin==='watchlist';
      const historical=state.filters.origin==='history';
      $('current-results').setAttribute('aria-pressed',String(!historical));
      $('historical-results').setAttribute('aria-pressed',String(historical));
      $('signal-filter-title').textContent=historical?state.filters.signal_period+' 已退出的一类结构':'筛选结果';
      $('result-period-controls').hidden=false;$('point-status-label').hidden=historical;
      $('history-reason-label').hidden=!historical;
      $('signal-selection-help').textContent=historical?'历史结构仅供复核，不进入当前候选；本视图独立保存筛选条件。':'选择信号周期和买卖点类型。';
      for(const id of ['distance-filter-label','center-order-label','previous-results-label'])$(id).hidden=historical;
      $('point-status-filter').disabled=historical;
      for(const option of $('time-basis-filter').options)option.disabled=historical&&option.value==='trade';
      for(const option of $('sort-filter').options)option.disabled=historical&&option.value!=='recent';
      $('center-order-filter').disabled=!state.filters.signal_points.some(p=>p==='3buy'||p==='3sell');
      $('center-order-label').hidden=historical||!state.filters.signal_points.some(p=>p==='3buy'||p==='3sell');
      for(const input of document.querySelectorAll('[data-signal-period]')){
        input.checked=input.dataset.signalPeriod===state.filters.signal_period;
        input.disabled=watchOnly;
      }
      for(const button of document.querySelectorAll('[data-signal-preset]')){
        const preset=applySignalPreset(state.filters,button.dataset.signalPreset);
        if(historical)preset.signal_points=preset.signal_points.filter(p=>['1buy','1sell'].includes(p));
        const active=JSON.stringify(conditions)===JSON.stringify(periodPointConditions(preset));
        button.setAttribute('aria-pressed',String(active));
        button.disabled=watchOnly||(button.dataset.signalPreset==='none'&&!conditions.length);
      }
      for(const input of document.querySelectorAll('[data-signal-point]')) {
        input.checked=state.filters.signal_points.includes(input.dataset.signalPoint);
        input.disabled=watchOnly||historical&&!['1buy','1sell'].includes(input.dataset.signalPoint);
        if(input.parentElement)input.parentElement.hidden=historical&&!['1buy','1sell'].includes(input.dataset.signalPoint);
        input.setAttribute('aria-label',`${state.filters.signal_period} ${POINTS[input.dataset.signalPoint]}`);
      }
      $('reset').disabled=!hasFilterChanges(state.filters);
      $('include-previous').disabled=watchOnly;
      $('include-previous').checked=state.filters.include_previous;
      $('signal-selection-summary').textContent=watchOnly?'当前展示关注组图表，买卖点条件暂不参与筛选。':conditions.length?signalFilterText():'尚未选择买卖点。勾选任意一格，或点击“全部”。';
      $('signal-selection-summary').hidden=!watchOnly&&conditions.length>0;
      const advanced=advancedFilterCount(state.filters);
      $('advanced-filter-summary').textContent=advanced?`更多条件 · ${advanced}`:'更多条件';
      const settings=state.data?.status?.settings;
      const uncovered=POINT_PERIODS.flatMap(frequency=>{
        const requested=conditions.filter(c=>c.frequency===frequency);
        if(!requested.length)return [];
        if(Array.isArray(settings?.frequencies)&&!settings.frequencies.includes(frequency))
          return [frequency+' '+(requested.length===6?'全部类型':requested.map(c=>POINTS[c.point]).join('、'))];
        const missing=requested.filter(c=>Array.isArray(settings?.point_types)&&!settings.point_types.includes(c.point));
        return missing.length?[frequency+' '+missing.map(c=>POINTS[c.point]).join('、')]:[];
      });
      let coverage='';
      if(!watchOnly&&!historical&&uncovered.length)coverage='本轮未覆盖 '+uncovered.join('、')+'，可在计算设置中选择所需周期。';
      else if(!watchOnly&&(activeRun(state.data?.status?.status)||state.data?.status?.results_loading))
        coverage='选股进行中，本轮结果持续更新；上批记录保留在下方独立区域。';
      if(!historical&&state.filters.time_basis==='trade'&&settings?.recent_sessions)
        coverage+=(coverage?' ':'')+`本轮仅覆盖主结构最近 ${settings.recent_sessions} 个交易日确认的候选；交易时间筛选不会扩大计算范围。`;
      const health=evaluationHealth(state.data?.status,state.data?.diagnostics,state.filters.signal_period);
      if(!watchOnly&&!historical&&state.data?.status?.source_current!==false&&health.incomplete)
        coverage=evaluationMessage(health)+'。'+(health.policy?'策略缺失的周期不能判为无信号。':'')+(coverage?' '+coverage:'');
      $('signal-coverage-message').textContent=coverage;
      $('signal-coverage-message').hidden=!coverage;
    }
    function applySignalFilter(filters) {
      const normalized=normalizeSignalFilter(filters);
      if(JSON.stringify(normalized)===JSON.stringify(normalizeSignalFilter(state.filters))) {
        renderSignalSelection();return;
      }
      if(state.filters.origin==='history')normalized.signal_points=normalized.signal_points.filter(p=>['1buy','1sell'].includes(p));
      Object.assign(state.filters,normalized);state.queuePage=1;renderQueue({userAction:true});
    }
    for(const input of document.querySelectorAll('[data-signal-point]'))input.addEventListener('change',()=>{
      const point=input.dataset.signalPoint;
      const selected=new Set(state.filters.signal_points);
      if(input.checked)selected.add(point);else selected.delete(point);
      applySignalFilter({...state.filters,signal_points:Object.keys(POINTS).filter(p=>selected.has(p))});
    });
    for(const input of document.querySelectorAll('[data-signal-period]'))input.addEventListener('change',()=>{
      if(input.checked)switchResultView(state.filters.origin==='history'?'history':'screening',input.dataset.signalPeriod);
    });
    for(const button of document.querySelectorAll('[data-signal-preset]'))button.addEventListener('click',()=>{
      applySignalFilter(applySignalPreset(state.filters,button.dataset.signalPreset));
    });
    $('include-previous').addEventListener('change',()=>{
      state.filters.include_previous=$('include-previous').checked;state.queuePage=1;renderQueue({userAction:true});
    });
    $('scope').addEventListener('change',updateScope);
    $('code-market').addEventListener('change',updateScope);
    $('screen-watch-groups').addEventListener('change',()=>{state.scanGroups=Array.from($('screen-watch-groups').selectedOptions||[],option=>option.value);});
    $('scope-groups-refresh').addEventListener('click',()=>void initWatch());
    $('current-results').addEventListener('click',()=>switchResultView('screening'));
    $('historical-results').addEventListener('click',()=>switchResultView('history'));
    $('screen-form').addEventListener('input',()=>{state.settingsEdited=true;});
    $('screen-form').addEventListener('invalid',()=>{$('screen-settings').open=true;},true);
    $('screen-form').addEventListener('submit',event=>{event.preventDefault();return changeRun('start');});
    $('cancel').addEventListener('click',()=>changeRun('cancel'));
    let chartObserver=null;
    function activateChart(){state.chartVisible=true;if(chartObserver){chartObserver.disconnect();chartObserver=null;}}
    document.querySelectorAll('[data-frequency]').forEach(b=>b.addEventListener('click',()=>{activateChart();state.frequency=b.dataset.frequency;renderChart();}));
    for(const [id,key] of filterControls)
      $(id).addEventListener('change',()=>{
        state.filters[key]=$(id).value;
        state.queuePage=1;renderQueue({userAction:true});
      });
    $('signal-search').addEventListener('input',()=>{state.filters.query=$('signal-search').value;state.queuePage=1;renderQueue({userAction:true});});
    $('sector-search').addEventListener('input',()=>{state.sectorPage=1;renderSectors();});
    $('sector-level').addEventListener('change',()=>{
      if(['industry','subindustry','other'].includes($('sector-level').value))state.sectorLevel=$('sector-level').value;
      state.sectorPage=1;renderSectors();
    });
    $('sector-matches-only').addEventListener('change',()=>{
      state.sectorMatchesOnly=$('sector-matches-only').checked;state.sectorPage=1;renderSectors();
    });
    $('sector-prev').addEventListener('click',()=>{state.sectorPage--;renderSectors();});
    $('sector-next').addEventListener('click',()=>{state.sectorPage++;renderSectors();});
    $('sector-all').addEventListener('click',()=>{state.filters.sector='';state.queuePage=1;renderQueue({userAction:true});});
    $('sector-unclassified').addEventListener('click',()=>{state.filters.sector='__unclassified__';state.queuePage=1;renderQueue({userAction:true});});
    $('queue-prev').addEventListener('click',()=>{state.queuePage--;clearSelection();renderQueue({userAction:true});if(phone)$('mobile-workspace-tabs')?.scrollIntoView?.({block:'start'});});
    $('queue-next').addEventListener('click',()=>{state.queuePage++;clearSelection();renderQueue({userAction:true});if(phone)$('mobile-workspace-tabs')?.scrollIntoView?.({block:'start'});});
    $('previous-prev').addEventListener('click',()=>{state.previousPage--;clearSelection();renderQueue({userAction:true,previousAction:true});});
    $('previous-next').addEventListener('click',()=>{state.previousPage++;clearSelection();renderQueue({userAction:true,previousAction:true});});
    $('previous-results').addEventListener('toggle',()=>renderQueue());
    function resetView(){
      resetFilters();renderQueue();
    }
    $('reset').addEventListener('click',resetView);
    $('queue-reset-filters').addEventListener('click',resetView);
    $('queue-show-available')?.addEventListener('click',()=>{
      const period=$('queue-show-available').dataset.period;
      if(!POINT_PERIODS.includes(period))return;
      state.filters.signal_period=period;
      resetView();
      void refresh(true);
    });
    $('refresh').addEventListener('click',()=>{
      if(state.selected)state.detailRetries.delete(candidateDetailKey(state.selected));
      void refresh(true);void refreshQuotes();
    });
    $('watch-group').addEventListener('change',()=>void refreshWatch({userAction:true}));
    $('watch-refresh').addEventListener('click',()=>void (state.watchGroupsReady?refreshWatch():initWatch()));
    $('auto-quotes').addEventListener('change',()=>void refreshQuotes());
    $('chart-layout').addEventListener('change',()=>{activateChart();renderChart();});$('chart-reload').addEventListener('click',()=>{activateChart();renderChart(true);});
    let chartFitFrame=0;
    function fitChartHeight(){
      if(typeof window==='undefined'||document.body.classList.contains('theater')||$('selected-detail').hidden)return;
      const stage=$('chart-stage');
      const viewport=window.visualViewport?.height||window.innerHeight;
      const nav=document.querySelector('.app-nav')?.getBoundingClientRect().height||0;
      // 给图表本身一个位于导航下方的空间视口。
      // 上方的控件和下方的结构结论可通过滚动页面保持可达。
      const height=Math.max(Math.min(260,viewport*.4),viewport-nav-24);
      stage.style.height='';
      stage.style.setProperty('--chart-auto-height',`${Math.floor(height)}px`);
    }
    function scheduleChartFit(){
      if(typeof window==='undefined')return;
      if(chartFitFrame)window.cancelAnimationFrame(chartFitFrame);
      chartFitFrame=window.requestAnimationFrame(()=>{chartFitFrame=0;fitChartHeight();});
    }
    if(typeof window!=='undefined'){
      window.addEventListener('resize',scheduleChartFit);
      window.visualViewport?.addEventListener('resize',scheduleChartFit);
      if(typeof ResizeObserver!=='undefined'){
        const observer=new ResizeObserver(scheduleChartFit);
        for(const selector of ['.app-nav','#analysis > header','.chart-filters','#chart-periods','.chart-toolbar']){
          const element=document.querySelector(selector);if(element)observer.observe(element);
        }
      }
      scheduleChartFit();
    }
    $('chart-reset-size').addEventListener('click',fitChartHeight);
    $('chart-source').addEventListener('change',()=>{activateChart();renderChart();});
    $('chart-locate-point').addEventListener('click', async () => {
      const row = state.selected;
      if (!row || $('chart-locate-point').hidden || $('chart-source').value !== 'evidence') return;
      if (!state.chartVisible) {activateChart();renderChart();}
      const key = state.chartKey;
      const status = $('chart-status');
      status.textContent = '正在定位所选点位…';
      let message;
      try {
        const api = $('chart-frame').contentWindow?.ChartAnalysis;
        message = await api?.locateEvidencePoint?.(state.data.source, row.point.point_id, state.frequency);
      } catch (_) {
        message = '未能读取本次证据图，请重新加载图表。';
      }
      if (key === state.chartKey && row.id === state.selected?.id && $('chart-source').value === 'evidence') {
        status.textContent = message || '请等本次证据图加载完成后再定位。';
      }
    });
    $('chart-frame').addEventListener('load',()=>{
      if($('chart-frame').src==='about:blank')return;
      if(state.selected)$('chart-status').textContent='图表页面已载入，数据状态见图内提示';
      watchChartInterval();
    });
    if(!state.chartVisible){
      chartObserver=new IntersectionObserver(entries=>{
        if(entries.some(entry=>entry.isIntersecting)){
          activateChart();
          if(state.selected)renderChart();
        }
      },{rootMargin:'120px 0px'});
      chartObserver.observe($('chart-stage'));
    }
    function listHidden(hidden){$('workspace').classList.toggle('list-hidden',hidden);$('toggle-list').textContent=hidden?'展开列表':'收起列表';$('toggle-list').setAttribute('aria-pressed',String(hidden));}
    $('toggle-list').addEventListener('click',()=>listHidden(!$('workspace').classList.contains('list-hidden')));
    function theater(on){
      const active=document.body.classList.contains('theater');
      if(on&&!active){state.fullChartPreviousList=$('workspace').classList.contains('list-hidden');listHidden(true);}
      document.body.classList.toggle('theater',on);
      $('theater').textContent=on?'退出满屏':'图表满屏';$('theater').setAttribute('aria-pressed',String(on));
      if(!on&&active){listHidden(!!state.fullChartPreviousList);state.fullChartPreviousList=null;}
      if(on)$('theater').focus?.();
      scheduleChartFit();
    }
    $('theater').addEventListener('click',()=>theater(!document.body.classList.contains('theater')));
    document.addEventListener('keydown',e=>{if(e.key==='Escape')theater(false);});
    $('review-form').addEventListener('input',()=>{if(state.selected)state.drafts.set(draftKey(),reviewFormValue());});
    $('open-review').addEventListener('click',()=>{$('review-panel').open=true;});
    $('review-form').addEventListener('submit',async event=>{
      event.preventDefault();if(!state.selected||state.selected.origin==='watchlist'||state.selected.refresh_state)return;
      const source=state.data.source,candidate_id=state.selected.id,key=draftKey(),submitted=reviewFormValue();
      const submittedDraft=state.drafts.get(key);
      if(state.savingReview)return;
      state.savingReview=true;state.reviewWriteEpoch++;state.reviewsLoadedSource=null;
      $('save-review').disabled=true;$('review-message').textContent='正在保存…';
      try{
        const item=await api('/screening/reviews',{source,candidate_id,...submitted});
        if(state.drafts.get(key)===submittedDraft)state.drafts.delete(key);
        if(state.data?.source===source){state.reviews.latest[candidate_id]=item;state.reviews.history.unshift(item);state.sectorCache=null;renderSummary();renderQueue();
          if(state.selected?.id===candidate_id){renderReview();$('review-message').textContent=state.drafts.has(key)?'已保存提交的版本；后续修改仍为未保存草稿。':'已保存。刷新页面后记录仍会保留。';}}
      }catch(error){if(state.selected?.id===candidate_id)$('review-message').textContent=error.message;}
      finally{state.savingReview=false;$('save-review').disabled=false;}
    });
    $('export').addEventListener('click',async()=>{
      if(!state.data||state.exportPending||reviewFilterPending())return;
      const source=state.data.source,ids=new Set(state.rows.map(row=>row.id)),filters=JSON.parse(JSON.stringify(state.filters));
      const watch=JSON.parse(JSON.stringify(state.rows.filter(row=>row.origin==='watchlist')));
      const reviews=JSON.parse(JSON.stringify(state.reviews.latest));
      state.exportPending=true;$('export').disabled=true;
      try{
        const full=state.data.compact?await api('/screening/workbench?compact=0'):state.data;
        if(full.source!==source)throw new Error('选股批次已更新，请刷新后导出。');
        const names=Object.fromEntries((full.sectors||[]).map(sector=>[sector.id,sector.name]));
        const rows=filterRows([...full.candidates,...(full.historical_candidates||[]),...watch],filters,reviews,names,source).filter(row=>ids.has(row.id));
        const url=URL.createObjectURL(new Blob([JSON.stringify({source,status:full.status,filters,
          candidates:rows.filter(row=>!row.refresh_state),previous_candidates:rows.filter(row=>row.refresh_state),reviews},null,2)],{type:'application/json'}));
        const a=node('a');a.href=url;a.download=`screening-${source}.json`;a.click();URL.revokeObjectURL(url);
      }catch(error){message(error.message);}finally{state.exportPending=false;$('export').disabled=reviewFilterPending();}
    });
    if(state.filters.market!=='all'&&!Array.from($('market-filter').options).some(option=>option.value===state.filters.market)){
      const option=node('option',MARKET_NAMES[state.filters.market]);option.value=state.filters.market;$('market-filter').append(option);
    }
    syncFilterControls();
    $('signal-search').value=state.filters.query;
    $('include-previous').checked=state.filters.include_previous;
    renderSignalSelection();renderActiveFilters();
    void refresh(true);void initWatch();
    const poll=async()=>{if(!document.hidden)await refresh(false);setTimeout(poll,5000);};setTimeout(poll,5000);
    const quotes=()=>{void refreshQuotes();setTimeout(quotes,15000);};setTimeout(quotes,15000);
    document.addEventListener('visibilitychange',()=>{if(!document.hidden)void refreshQuotes();});
  }
  return {boot,filterRows,filterDiagnostics,filterClock,filterAge,absoluteDistance,periodPointConditions,normalizeSignalFilter,applySignalPreset,setSignalPeriod,normalizeViewState,hasFilterChanges,advancedFilterCount,chartUrl,evidenceUrl,quoteText,cutoffSummary,resultVersionMessage,emptyResultsMessage,pageRows,sectorLevel,sectorSummary,higherContextText,higherContextDetail,higherContextMeaning,periodLinkPlan,lowerConfirmationText};
});
