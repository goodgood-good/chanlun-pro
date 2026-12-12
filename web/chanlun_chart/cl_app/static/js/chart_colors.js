(function (root) {
    'use strict';
    const palette = Object.freeze({up:'#ef5350', upSoft:'#ffcdd2', downSoft:'#b2dfdb', down:'#26a69a',
        dif:'#2962FF', dea:'#FF6D00', neutral:'#64748B'});
    const histogram = [palette.up, palette.upSoft, palette.downSoft, palette.down];
    // 使用未压暗的均线配色，MA120 为青色，MA250 为红色。
    const maColors = Object.freeze({
        5:'#FF8D1E', 10:'#0CAEE6', 20:'#E970DC', 60:'#22C57E', 120:'#13FFFF', 250:'#FF6060',
    });
    const legacyMaColors = {
        5:['#FFA500','#BD701F'], 10:['#00BFFF','#2986B7'],
        20:['#FF00FF','#B563AB'], 60:['#00FF00','#2F9064'],
        120:['#00FFFF','#CE6060','#228D96'], 250:['#FF0000','#228D96','#CE6060'],
    };
    const seriesOverrides = {};
    for (const style of ['candleStyle','hollowCandleStyle','haStyle','volCandlesStyle']) {
        for (const part of ['', 'border', 'wick']) {
            const up = part ? part+'UpColor' : 'upColor', down = part ? part+'DownColor' : 'downColor';
            seriesOverrides['mainSeriesProperties.'+style+'.'+up] = palette.up;
            seriesOverrides['mainSeriesProperties.'+style+'.'+down] = palette.down;
        }
    }
    for (const style of ['barStyle','columnStyle']) {
        seriesOverrides['mainSeriesProperties.'+style+'.upColor'] = palette.up;
        seriesOverrides['mainSeriesProperties.'+style+'.downColor'] = palette.down;
    }
    const studyOverrides = {'macd.macd.color':palette.dif, 'macd.signal.color':palette.dea,
        'volume.volume.color.0':palette.down, 'volume.volume.color.1':palette.up,
        'volume.volume ma:plot.color':palette.dif};
    histogram.forEach((color,i) => { studyOverrides['macd.histogram.color.'+i] = color; });
    function customDefaults(study) {
        const defaults=study?.metainfo?.defaults, styles=defaults?.styles;
        if (!styles) return study;
        if (['MACD_HTF','MACD背离版+金死叉'].includes(study.name)) {
            if(styles.plot_hist)styles.plot_hist.color=palette.up;
            const colors=defaults.palettes?.paletteHist?.colors;
            if (colors) histogram.forEach((color,i) => {if(colors[i]) colors[i].color=color;});
            for (const id of ['plot_dif','plot_macd']) if(styles[id])styles[id].color=palette.dif;
            for (const id of ['plot_dea','plot_signal']) if(styles[id])styles[id].color=palette.dea;
            for (const id of ['plot_crossGold','plot_bullShape']) if(styles[id])styles[id].color=palette.up;
            for (const id of ['plot_crossDead','plot_bearShape']) if(styles[id])styles[id].color=palette.down;
        }
        if (study.name==='成交量') {
            if(styles.plot_vol_up)styles.plot_vol_up.color=palette.up;
            if(styles.plot_vol_down)styles.plot_vol_down.color=palette.down;
        }
        return study;
    }
    const indicatorFiles = {
        TvIdxMACDBackend: 'macd_backend',
        TvIdxAMA: 'ama',
        TvIdxATR: 'atr',
        TvIdxCDBB: 'cdbb',
        TvIdxCMCM: 'cmcm',
        TvIdxFCX: 'fcx',
        TvIdxHDLY: 'hdly',
        TvIdxHeima: 'heima',
        TvIdxHLBLW: 'hlblw',
        TvIdxHLFTX: 'hlftx',
        TvIdxKDJ: 'kdj',
        TvIdxLTQS: 'ltqs',
        TvIdxMA: 'ma',
        TvIdxMACDBL: 'macdbl',
        TvIdxVegasMA: 'vegasma',
        TvIdxVOL: 'vol',
    };
    const registryUrl = root.document?.currentScript?.src;
    const pendingStudies = new Map();

    function customStudies(PineJS, names = Object.keys(indicatorFiles)) {
        return names.filter(name => typeof root[name]?.idx === 'function')
            .map(name => customDefaults(root[name].idx(PineJS)));
    }

    function requestStudy(name, retry) {
        // 与当前页面的图表脚本共用静态目录和版本号，兼容反向代理的路径前缀。
        const base = new URL(registryUrl || '/static/js/chart_colors.js', root.location.href);
        const url = new URL('tv_indicators/chart_idx_' + indicatorFiles[name] + '.js', base);
        url.search = base.search;
        if (retry) url.searchParams.set('retry', '1');
        return new Promise((resolve, reject) => {
            const script = root.document.createElement('script');
            script.src = url.href;
            const fail = () => { script.remove(); reject(new Error('指标脚本加载失败 '+name)); };
            script.onload = () => typeof root[name]?.idx === 'function' ? resolve() : fail();
            script.onerror = fail;
            root.document.head.appendChild(script);
        });
    }

    async function loadCustomStudies(PineJS, backendOnly = false) {
        const names = backendOnly ? ['TvIdxMACDBackend'] : Object.keys(indicatorFiles);
        await Promise.all(names.map(name => {
            if (typeof root[name]?.idx === 'function') return;
            if (!pendingStudies.has(name)) {
                const ready = requestStudy(name, false).catch(() => requestStudy(name, true))
                    .catch(error => root.console?.warn('[图表指标]', error))
                    .finally(() => pendingStudies.delete(name));
                pendingStudies.set(name, ready);
            }
            return pendingStudies.get(name);
        }));
        return customStudies(PineJS, names);
    }
    function colorKey(value) {
        const text=String(value).trim().toLowerCase();
        const rgb=text.match(/^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*(1(?:\.0+)?))?\s*\)$/);
        if(rgb&&rgb.slice(1,4).every(channel=>Number(channel)<=255))
            return '#'+rgb.slice(1,4).map(channel=>Number(channel).toString(16).padStart(2,'0')).join('');
        return text;
    }
    const same = (left,right) => colorKey(left)===colorKey(right);
    function legacyMaPeriods(styles) {
        return Object.keys(legacyMaColors).filter(period =>
            legacyMaColors[period].some(color => same(styles?.['plot_ma'+period]?.color, color)));
    }
    function maColorOverrides(values) {
        const periods = legacyMaPeriods(values?.styles);
        return periods.length ? Object.fromEntries(periods.map(p => ['MA'+p+'.color', maColors[p]])) : null;
    }
    const legacyMacdPalettes = [
        ['#26a69a','#b2dfdb','#ffcdd2','#ff5252'],
        ['#26a69a','#b2dfdb','#ffcdd2','#ef5350'],
        ['#22ab94','#ace5dc','#fccbcd','#ff5252'],
        ['#22ab94','#ace5dc','#fccbcd','#f7525f'],
    ];
    const matchesPalette = (colors, sets) => !!colors && sets.some(old=>old.every((color,i)=>same(colors[i]?.color,color)));
    function macdHistogramOverrides(name, values) {
        if(name!=='MACD'||!matchesPalette(values?.palettes?.palette_0?.colors,legacyMacdPalettes))return null;
        return Object.fromEntries(histogram.map((color,i)=>['histogram.color.'+i,color]));
    }
    function legacyPair(style, up, down) {
        if(!style)return;
        if ((same(style[up],'#26a69a') && same(style[down],'#ef5350'))
            || (same(style[up],'#22ab94') && same(style[down],'#f23645'))) {
            style[up]=palette.up;style[down]=palette.down;
        }
    }
    function migratePalette(colors, oldSets, desired) {
        if(!colors)return;
        // 仅迁移被识别的完整默认调色板。任意保存的用户颜色和每个非颜色字段均保留。
        if(matchesPalette(colors,oldSets)) {
            desired.forEach((color,i)=>{colors[i].color=color;});
        }
    }
    function normalizeSavedSource(source) {
        const state=source?.state;if(!state)return;
        if(source.type==='MainSeries') {
            for(const name of ['candleStyle','hollowCandleStyle','haStyle','volCandlesStyle','barStyle','columnStyle']) {
                const style=state[name];
                legacyPair(style,'upColor','downColor');legacyPair(style,'borderUpColor','borderDownColor');
                legacyPair(style,'wickUpColor','wickDownColor');
            }
        }
        if(source.type!=='Study'&&source.type!=='study_Volume')return;
        const id=String(source.metaInfo?.id || state.metaInfo?.id || state.inputs?.id || state.id || '');
        normalizeStudyState(state,id);
        if(source.metaInfo?.defaults)normalizeStudyState(source.metaInfo.defaults,id);
    }
    function normalizeStudyState(state,id) {
        if (id.startsWith('CustomIndicatorsMA@')) {
            for (const period of legacyMaPeriods(state.styles)) {
                state.styles['plot_ma'+period].color = maColors[period];
            }
        }
        if(id.startsWith('Moving Average Convergence/Divergence@')) {
            migratePalette(state.palettes?.palette_0?.colors,
                legacyMacdPalettes,histogram);
            if(same(state.styles?.plot_1?.color,'#2196F3'))state.styles.plot_1.color=palette.dif;
            if(same(state.styles?.plot_0?.color,'#FF5252'))state.styles.plot_0.color=palette.up;
        }
        if(id.startsWith('MACD_HTF@') && state.styles?.plot_hist
            && (state.styles.plot_hist.color===undefined||same(state.styles.plot_hist.color,'#0496ff')))state.styles.plot_hist.color=palette.up;
        if(id.startsWith('Volume@')) {
            migratePalette(state.palettes?.volumePalette?.colors,
                [['#ef5350','#26a69a'],['#f23645','#22ab94']], [palette.down,palette.up]);
            if(same(state.styles?.vol_ma?.color,'#2196F3'))state.styles.vol_ma.color=palette.dif;
        }
        if(id.startsWith('CustomIndicatorsVOL@')) {
            if(same(state.styles?.plot_vol_up?.color,'#FF3232'))state.styles.plot_vol_up.color=palette.up;
            if(same(state.styles?.plot_vol_down?.color,'#00A843'))state.styles.plot_vol_down.color=palette.down;
        }
    }
    function normalizeStudyTemplate(content) {
        try {
            const value=JSON.parse(content);
            if(!Array.isArray(value.panes))return content;
            for(const pane of value.panes)for(const source of pane.sources||[])normalizeSavedSource(source);
            return JSON.stringify(value);
        } catch (_) { return content; }
    }
    const api={palette, maColors, maColorOverrides, histogram:Object.freeze(histogram), seriesOverrides:Object.freeze(seriesOverrides),
        studyOverrides:Object.freeze(studyOverrides), customDefaults, customStudies, loadCustomStudies, normalizeSavedSource, normalizeStudyTemplate, macdHistogramOverrides};
    root.ChartColors=Object.freeze(api);
    if(typeof module!=='undefined'&&module.exports)module.exports=api;
})(typeof window!=='undefined'?window:globalThis);
