/**
 * TradingView Advanced Charts 的 JavaScript 行情数据接口。
 * @packageDocumentation
 * @module Datafeed
 */
// 由 dts-bundle-generator v9.5.1 生成。

export declare const enum SearchInitiationPoint {
	SymbolSearch = "symbolSearch",
	Watchlist = "watchlist",
	Compare = "compare",
	IndicatorInputs = "indicatorInputs"
}
/**
 * 声明具有独立身份的名义类型。即使基础类型相同，不同标记的值也不能直接互换。
 *
 * @example
 * type Index = Nominal<number, 'Index'>;
 * // let i: Index = 42; // 类型不同，无法编译
 * let i: Index = 42 as Index; // 显式转换后可编译
 * @example
 * type TagName = Nominal<string, 'TagName'>;
 */
export declare type Nominal<T, Name extends string> = T & { /* eslint-disable-next-line jsdoc/require-jsdoc */
	[Symbol.species]: Name;
};
/**
 * Bar数据点
 */
export interface Bar {
	/**
	 * Bar时间。
	 * 毫秒数，自Unix纪元开始至今，以UTC时区为基准。
	 * 日线、周线和月线的 `time` 使用交易日的 UTC 00:00，夜盘开始日期可能与该交易日不同。
	 * 库根据 `session` 从 {@link LibrarySymbolInfo} 调整时间。
	 */
	time: number;
	/** 开盘价 */
	open: number;
	/** 高价 */
	high: number;
	/** 低价 */
	low: number;
	/** 收盘价 */
	close: number;
	/** 交易量 */
	volume?: number;
}
export interface CurrencyItem {
	/** 唯一 ID */
	id: string;
	/** 货币代码。@example `USD` */
	code: string;
	/** URL 到货币的图片。SVG 使用图标更佳，但请确保提供的图片能良好地适应货币选择控件（对于位图图片，预期尺寸为 24x24px）。 */
	logoUrl?: string;
	/** //  currency 说明：货币 */
	description?: string;
}
/**
 * 深度行情（买卖盘数据）
 */
export interface DOMData {
	/**
	 * “市场深度数据是否为实时数据（即是否包含完整的深度数据）。”
	 * - 如果 `true` 为 `true`，则数据包含完整的深度数据。
	 * - 如果 `false` 为 `false`，则数据仅包含更新的级别。
	 */
	snapshot: boolean;
	/** Ask order levels (必须按 `price` 递增顺序排序) */
	asks: DOMLevel[];
	/** 买入订单层级（必须按 `price` 递增顺序排序） */
	bids: DOMLevel[];
}
/**
 * 深度行情层级
 */
export interface DOMLevel {
	/** DOM级价格 */
	price: number;
	/** DOM层级成交量 */
	volume: number;
}
/**
 * 数据馈送配置数据。
 * 将结果数组的属性作为参数传递给{@link OnReadyCallback}的[`onReady`](https://www.tradingview.com/charting-library-docs/latest/connecting_data/datafeed-api/required-methods#onready)方法。
 */
export interface DatafeedConfiguration {
	/**
	 * 交易所描述符列表。
	 * 一个空数组会导致Symbol Search列表中没有交易所过滤器。
	 * 使用 `value=''` 如果您希望包含所有交易所。
	 */
	exchanges?: Exchange[];
	/**
	 * 支持的[resolutions](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/configure-datafeed-resolutions)列表。
	 * 数组中的每个项都应是一个字符串，其格式遵循特定的[格式](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Resolution#resolution-format)。
	 * 如果将此属性设置为 `undefined` 或空数组，
	 * _Resolution_ 下拉菜单将显示当前符号可用的分辨率列表（{@link LibrarySymbolInfo.supported_resolutions}）。
	 *
	 * @example
	 * `["1", "15", "240", "D", "6M"]` will give you "1 分钟, 15 分钟, 4 小时, 1 天, 6 月" 在 _Resolution_ 下拉菜单中。
	 */
	supported_resolutions?: ResolutionString[];
	/**
	 * 支持的单位组。每个组可以包含多个单位对象。
	 *
	 * @example
	 * ```javascript
	 * {
	 *     weight: [
	 *         { id: 'kg', name: 'kg', description: 'Kilograms' },
	 *         { id: 'lb', name: 'lb', description: 'Pounds'},
	 *     ]
	 * }
	 * ```
	 */
	units?: Record<string, Unit[]>;
	/**
	 * 支持的货币种类用于货币转换。
	 *
	 * 当货币代码以字符串形式提供时，库会自动将其转换为`{ id: value, code: value }`对象。
	 *
	 * @example `["USD", "EUR", "GBP"]`
	 * @example `[{ id: "USD", code: "USD", description: "$" }, { id: "EUR", code: "EUR", description: "€" }]`
	 */
	currency_codes?: (string | CurrencyItem)[];
	/** 行情源支持在 K 线上显示标记时设为 `true`，否则设为 `false` 或不提供此项。 */
	supports_marks?: boolean;
	/** 行情源提供服务器 Unix 时间时设为 `true`；图表用它校准价格轴上的倒计时。 */
	supports_time?: boolean;
	/** 行情源支持时间轴标记时设为 `true`，否则设为 `false` 或不提供此项。 */
	supports_timescale_marks?: boolean;
	/**
	 * 标的搜索过滤器的描述列表。
	 * 用户选择的 `value` 作为 `symbolType` 参数传给 {@link IDatafeedChartApi.searchSymbols}。
	 */
	symbols_types?: DatafeedSymbolType[];
	/**
	 * 设置此选项以在[Symbol Search](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Symbol-Search)中对符号进行分组。
	 * 表示一个对象，其中键是符号类型 {@link SymbolType}，值是正则表达式（每个正则表达式应将仪器名称划分为 2 部分：根和到期日）。
	 *
	 * 示例：
	 * ```
	 * {
	 *   "futures": `/^(.+)([12]!|[FGHJKMNQUVXZ]\d{1,2})$/`,
	 *   "stock": `/^(.+)([12]!|[FGHJKMNQUVXZ]\d{1,2})$/`,
	 * }
	 * ```
	 * 它将应用于期货和股票类型的仪器。
	 * 参见[Symbol grouping](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Symbol-Search#symbol-grouping)以获取更多信息。
	 */
	symbols_grouping?: Record<string, string>;
}
/**
 * 此对象包含符号报价值，其中[报价](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/trading-concepts/quotes)代表一组描述当前价格的数据。
 * 库使用行情数据支持多种交易功能，包括[订单票据](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/order-ticket)、[图例](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Legend)和小部件，如[关注列表](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/Watch-List)、[详情](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#details)、[新闻](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/news)和[行情深度](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#depth-of-market)。
 *
 * 虽然此对象中的所有属性均标记为可选，但填充大部分属性对于支持交易功能是必要的。
 * 提供不符合预期数据类型的值可能导致问题，例如 UI [加载延迟](https://www.tradingview.com/charting-library-docs/latest/connecting_data/Datafeed-Issues#delays-in-trading-platform-ui-elements) 或 [缺失数据](https://www.tradingview.com/charting-library-docs/latest/connecting_data/Datafeed-Issues#quotes-are-not-displayed-or-refreshed)。
 * 见属性描述以获取更多信息。
 */
export interface DatafeedQuoteValues {
	/**
	 * 价格变动。通常计算为当前价格与前一交易日收盘价的差值（常规交易时段）。
	 * 在UI、`ch`和{@link chp}中，表示*数据窗口*中的最后一天变化参数。
	 * 您也可以在[图例](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Legend#last-day-change-values)中显示这些值。
	 * 若 `ch` 和 `chp` 未提供，则显示 `0.00 (0.00%)`。
	 *
	 * 请注意，`ch`和`chp`是移动应用程序**必需的**参数。否则，[`NaN`值](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Legend#nan-values-in-legend)将会出现在图例中。
	 */
	ch?: number;
	/**
	 * 价格变动百分比。在UI、`chp`和{@link ch}中，表示为*数据窗口*中的最后一天变动参数。
	 * 您也可以在[Legend](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Legend#last-day-change-values)中显示这些值。
	 * 若 `ch` 和 `chp` 未提供，则显示 `0.00 (0.00%)`。
	 *
	 * 请注意，`ch`和`chp`是移动应用程序**必需的**参数。否则，[`NaN`值](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Legend#nan-values-in-legend)将会出现在图例中。
	 */
	chp?: number;
	/** 符号的简称。简称用于[新闻](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/news)、[关注列表](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/Watch-List)和[详情](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#details)小部件的标题中。你可以禁用[`prefer_quote_short_name`](https://www.tradingview.com/charting-library-docs/latest/customization/Featuresets#prefer_quote_short_name)以使用{@link LibrarySymbolInfo.ticker}的值。 */
	short_name?: string;
	/** 交易所名称。交易所名称在[Details](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#details)小部件中显示。 */
	exchange?: string;
	/** 标的简称显示在[详情](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#details)组件和[自选列表](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/Watch-List)的提示框中。 */
	description?: string;
	/**
	 * 某证券最近一次交易的成交价格，无论那是买入还是卖出。
	 * 用于[订单票据](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/order-ticket)、[行情深度](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#depth-of-market)、[买/卖按钮](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#buysell-buttons-and-lines)、[详情](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#details)和[关注列表](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/Watch-List)小部件。
	 */
	lp?: number;
	/** Ask price – 买方愿意接受的最低价格。该值在[Order Ticket](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/order-ticket)和[Buy/Sell buttons](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#buysell-buttons-and-lines)中显示。 */
	ask?: number;
	/** 买入价 – 买家愿意购买证券的最高价格。该值在[订单票据](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/order-ticket)和[买入/卖出按钮](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#buysell-buttons-and-lines)中显示。 */
	bid?: number;
	/** Spread – 问价与报价之间的差价。该值显示在[买入/卖出按钮](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#buysell-buttons-and-lines)之间。 */
	spread?: number;
	/** 今日开盘价 */
	open_price?: number;
	/** 今日最高价。值在[Details](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#details)小部件中显示。 */
	high_price?: number;
	/** 今日最低价。该值在[Details](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#details)小部件中显示。 */
	low_price?: number;
	/**
	 * “标的”在上一個正常“交易时段”的收盘价。
	 *
	 * 必需用于移动应用。否则，`NaN` 值将在 [Legend](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Legend) 中显示。
	 */
	prev_close_price?: number;
	/** 今日交易量。该值在[Watchlist](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/Watch-List)小部件中显示。 */
	volume?: number;
	/** 原名 */
	original_name?: string;
	/** Pre-/post-market price. 该值用于在图表上显示[pre-/post-market价格线](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/Extended-Sessions#enable-the-price-line)，并在[Details](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#details)小部件中显示扩展交易时段的信息。 */
	rtc?: number;
	/** Pre-/post-market 价格更新时间。此值用于在[详细信息](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#details)小部件中显示[扩展交易时段](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/Extended-Sessions)的信息。 */
	rtc_time?: number;
	/** Pre-/post-market 价格变动。此值用于在[详情](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#details)小部件中显示[扩展交易时段](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/Extended-Sessions)的信息。 */
	rch?: number;
	/** Pre-/post-market 价格变动百分比。此值用于显示[扩展交易时段](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/Extended-Sessions)的[详情](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/#details)小部件信息。 */
	rchp?: number;
	[valueName: string]: string | number | string[] | number[] | undefined;
}
export interface DatafeedSymbolType {
	/** 符号类型名称 */
	name: string;
	/** `symbolType`参数传递给`searchSymbols`的值 */
	value: string;
}
/** 交易所描述 */
export interface Exchange {
	/** `exchange`参数传递给`searchSymbols`的值 */
	value: string;
	/** 交易所名称 */
	name: string;
	/** 交换的描述 */
	desc: string;
}
/**
 * `onHistoryCallback` 的参数用于 getBars。
 */
export interface HistoryMetadata {
	/**
	 * 可选值，表示库中服务器上已无更多数据。
	 */
	noData?: boolean;
	/**
	 * 下一个可用的K线出现在历史中的时间。该时间值应以Unix时间戳的形式表示，单位为毫秒。
	 *
	 * 你可以将 `nextTime` 的值传递给库，如果库请求的时间范围内没有数据。
	 * 因此，你在请求范围之前通知库有关可用数据，并确保下一个数据请求是正确的范围。
	 * 更多信息，请参见[如何 nextTime 工作](https://www.tradingview.com/charting-library-docs/latest/connecting_data/UDF#how-nexttime-works)部分。
	 */
	nextTime?: number | null;
}
export interface IDatafeedChartApi {
	/**
	 * 该库调用此函数，用于获取可见K线区间的标记信息。
	 * 库假设您每次调用`getMarks`时仅调用`onDataCallback`一次。
	 *
	 * 允许每个K线标注几个点（目前最大为10）。每个标注的时间必须与一个K线时间一致。例如，
	 * 若K线时间是`2023-01-01`、`2023-01-08`和`2023-01-15`，则标注不能有时间`2023-01-05`。
	 *
	 * **备注：** 该函数仅在您确认后端支持标记（{@link DatafeedConfiguration.supports_marks}）时被调用。
	 *
	 * @param symbolInfo A SymbolInfo object
	 * @param from Unix 时间戳（最左侧可见K线）
	 * @param to Unix时间戳（最右侧可见K线）
	 * @param onDataCallback 回调函数，包含一个标记数组
	 * @param resolution “目标”的解决方式
	 */
	getMarks?(symbolInfo: LibrarySymbolInfo, from: number, to: number, onDataCallback: GetMarksCallback<Mark>, resolution: ResolutionString): void;
	/**
	 * 图书馆使用这个函数来为可见的K线范围绘制时间刻度标记。
	 * 库假设您每次调用`getTimescaleMarks`时仅调用`onDataCallback`一次。
	 *
	 * **备注：** 该函数仅在您确认后端支持标记（{@link DatafeedConfiguration.supports_timescale_marks}）时被调用。
	 *
	 * @param symbolInfo A SymbolInfo object
	 * @param from Unix 时间戳（最左侧可见K线）
	 * @param to Unix时间戳（最右侧可见K线）
	 * @param onDataCallback 回调函数，包含一个标记数组
	 * @param resolution “目标”的解决方式
	 */
	getTimescaleMarks?(symbolInfo: LibrarySymbolInfo, from: number, to: number, onDataCallback: GetMarksCallback<TimescaleMark>, resolution: ResolutionString): void;
	/**
	 * 此函数在图表需要知道服务器时间时调用，且当 `supports_time` 配置标志为 `true` 时。
	 * 库期望一次调用回调。
	 * 时间不包含毫秒部分。示例：`1445324591`。
	 *
	 * `getServerTime` 用于在价格轴上显示倒计时。
	 * 注意，倒计时仅可在[intraday](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/configure-datafeed-resolutions#resolution-in-minutes-intraday)分辨率中显示。
	 */
	getServerTime?(callback: ServerTimeCallback): void;
	/**
	 * 提供与用户搜索查询匹配的符号列表。
	 *
	 * @param userInput 用户在符号搜索字段中输入的文本
	 * @param exchange 交易所名称。空值表示未指定过滤条件。
	 * @param symbolType 符号类型。空值表示未指定过滤条件。
	 * @param onResult 回调函数，返回结果数组（{@link SearchSymbolResultItem}）或未找到符号时返回空数组
	 * @param searchSource 搜索的起点（{@link SearchInitiationPoint}）。
	 */
	searchSymbols(userInput: string, exchange: string, symbolType: string, onResult: SearchSymbolsCallback, searchSource?: SearchInitiationPoint): void;
	/**
	 * 库在需要通过符号名称获取 SymbolInfo 时会调用此函数。
	 *
	 * @param symbolName 符号名称或 `ticker`。
	 * @param onResolve 回调函数返回一个 SymbolInfo ({@link LibrarySymbolInfo})
	 * @param onError 回调函数，其唯一参数是文本错误信息
	 * @param extension 一个可选对象，包含额外参数
	 */
	resolveSymbol(symbolName: string, onResolve: ResolveCallback, onError: DatafeedErrorCallback, extension?: SymbolResolveExtension): void;
	/**
	 * 当图表需要一个由日期范围定义的历史数据片段时，就会调用这个函数。
	 *
	 * @param symbolInfo A SymbolInfo object
	 * @param resolution “目标”的解决方式
	 * @param periodParams 一个用于传递获取K线特定要求的对象
	 * @param onResult 回调函数用于历史数据
	 * @param onError 回调函数，其唯一参数是文本错误信息。如果使用特殊字符，请考虑 `encodeURIComponent`。
	 */
	getBars(symbolInfo: LibrarySymbolInfo, resolution: ResolutionString, periodParams: PeriodParams, onResult: HistoryCallback, onError: DatafeedErrorCallback): void;
	/**
	 * 当图书馆需要实时获取某个“目标”的相关信息时，就会调用这个函数。
	 * 库假设您会每次想要更新最新K线或添加新K线时，都调用`onTick`参数提供的回调。
	 *
	 * @param symbolInfo A SymbolInfo object
	 * @param resolution “目标”的解决方式
	 * @param onTick 回调函数，返回一个 Bar 对象
	 * @param listenerGuid
	 * @param onResetCacheNeededCallback 函数在K线数据发生变化时执行。
	 */
	subscribeBars(symbolInfo: LibrarySymbolInfo, resolution: ResolutionString, onTick: SubscribeBarsCallback, listenerGuid: string, onResetCacheNeededCallback: () => void): void;
	/**
	 * 当图书馆不再希望接收更新信息时，它会调用这个函数。
	 *
	 * @param listenerGuid id 用于取消订阅
	 */
	unsubscribeBars(listenerGuid: string): void;
	/**
	 * 库在需要接收实时符号数据时调用此函数，用于[深度行情](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/depth-of-market)（DOM）小部件。
	 * 请注意您应将 {@link BrokerConfigFlags.supportLevel2Data} 配置标志设置为 `true`。
	 *
	 * @param symbol A SymbolInfo object
	 * @param callback 一个返回对象以更新 DOM 数据的函数
	 * @returns 一个用于取消订阅数据的唯一标识符
	 */
	subscribeDepth?(symbol: string, callback: DOMCallback): string;
	/**
	 * 库调用此函数以停止接收[深度行情](https://www.tradingview.com/charting-library-docs/latest/trading_terminal/depth-of-market)监听器的实时更新。
	 * 请注意您应将 {@link BrokerConfigFlags.supportLevel2Data} 配置标志设置为 `true`。
	 *
	 * @param subscriberUID 由 `subscribeDepth` 返回的字符串
	 */
	unsubscribeDepth?(subscriberUID: string): void;
	/**
	 * 图书馆调用此函数来获取用于计算体积轮廓可见范围指标的分辨率。
	 *
	 * 通常你可能希望实现此方法以更准确地计算指标。
	 * 实现确实取决于你能传输到库中的数据量以及你的数据源中数据的深度。
	 * **备注：** 若未提供此函数，库将使用 currentResolution。
	 *
	 * @param currentResolution “目标”的解决方式
	 * @param from Unix 时间戳（最左侧可见K线）
	 * @param to Unix时间戳（最右侧可见K线）
	 * @param symbolInfo A “目标”对象
	 * @returns 一项决议
	 */
	getVolumeProfileResolutionForPeriod?(currentResolution: ResolutionString, from: number, to: number, symbolInfo: LibrarySymbolInfo): ResolutionString;
}
/** 行情数据源 API */
export interface IDatafeedQuotesApi {
	/**
	 * 当库需要获取引用数据时，会调用这个函数。
	 * 库假设 `onDataCallback` 在所有请求数据接收完成后被调用一次。
	 * @param  {string[]} symbols - “目标”的名称。
	 * @param  {QuotesCallback} onDataCallback - 回调用于返回所需数据。
	 * @param  {QuotesErrorCallback} onErrorCallback - 回调用于响应错误。
	 */
	getQuotes(symbols: string[], onDataCallback: QuotesCallback, onErrorCallback: QuotesErrorCallback): void;
	/**
	 * Trading Platform 调用此函数时，希望接收某个符号的实时行情。
	 * 库假设您每次想要更新行情时都会调用 `onRealtimeCallback`。
	 * @param  {string[]} symbols - 这些需要定期更新的“目标”列表，每分钟更新一次。这些“目标”已经包含在“自选列表”中，但目前还无法看到它们的具体信息。
	 * @param  {string[]} fastSymbols - 列表中应频繁更新的符号（至少每 10 秒更新一次）
	 * @param  {QuotesCallback} onRealtimeCallback - 回调用于发送实时行情数据更新。
	 * @param  {string} listenerGUID - 唯一监听器标识符
	 */
	subscribeQuotes(symbols: string[], fastSymbols: string[], onRealtimeCallback: QuotesCallback, listenerGUID: string): void;
	/**
	 * Trading Platform 调用此函数时表示不再希望接收此监听器的更新。
	 * `listenerGUID` 将是库传递给 `subscribeQuotes` 之前的同一对象。
	 * @param  {string} listenerGUID - 唯一监听器标识符
	 */
	unsubscribeQuotes(listenerGUID: string): void;
}
export interface IExternalDatafeed {
	/**
	 * 此调用旨在为填充了配置数据的对象提供访问接口。
	 * 库假设您会调用回调函数并将您的行情源 {@link DatafeedConfiguration}作为参数传递。
	 *
	 * @param  {OnReadyCallback} callback - 回调用于返回你的行情源配置（{@link DatafeedConfiguration}）给库。
	 */
	onReady(callback: OnReadyCallback): void;
}
export interface LibrarySubsessionInfo {
	/**
	 * 子会话的描述。
	 *
	 * @example "Regular Trading Hours"
	 */
	description: string;
	/**
	 * 子会话 ID。
	 */
	id: LibrarySessionId;
	/**
	 * 会话字符串。见 {@link LibrarySymbolInfo.session}。
	 */
	session: string;
	/**
	 * 会话修正字符串。见 {@link LibrarySymbolInfo.corrections}。
	 */
	"session-correction"?: string;
	/**
	 * 会话用于显示。见 {@link LibrarySymbolInfo.session_display}。
	 */
	"session-display"?: string;
}
export interface LibrarySymbolInfo {
	/**
	 * 它是在交易所内的符号名称，例如 `AAPL` 或 `9988`（香港）。
	 * 注意不应包含交易所名称。
	 * 此符号名称对用户可见，可重复。
	 *
	 * 默认情况下，`name` 用于解析数据源中的 [数据源 API](https://www.tradingview.com/charting-library-docs/latest/connecting_data/datafeed-api/)。
	 * 若使用 {@link LibrarySymbolInfo.ticker}，库将使用 ticker 进行 Datafeed API 请求。
	 */
	name: string;
	/**
	 * 基础符号数组
	 * 示例：对于 `AAPL*MSFT` 它是 `['NASDAQ:AAPL', 'NASDAQ:MSFT']`
	 */
	base_name?: string[];
	/**
	 * 它是您[符号](https://www.tradingview.com/charting-library-docs/latest/connecting_data/Symbology)中特定符号的唯一标识符。
	 * 如果您指定了此属性，那么其值将应用于所有对该“目标”的数据请求中。
	 * `ticker` 将被视为 {@link LibrarySymbolInfo.name}，除非明确指定否则相同。
	 *
	 * ticker 值仅在遵守 TradingView 的 NYSE:IBM 格式时使用冒号。其他用法可能导致显示异常。
	 */
	ticker?: string;
	/**
	 * 关于“目标”的描述。
	 * 将在图表图例中显示为此符号。
	 */
	description: string;
	/**
	 * Symbol 长描述
	 *
	 * 可选的更长的符号描述。
	 */
	long_description?: string;
	/**
	 * instruments 类型的仪器类型。
	 * 可能的值：{@link SymbolType}
	 */
	type: string;
	/**
	 * 图表符号的交易时间。时间应使用在{@link LibrarySymbolInfo.timezone}属性中指定的**交易所**时区。更多详情请参阅[交易时段](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/Trading-Sessions)文章。
	 * @example "1700-0200"
	 */
	session: string;
	/**
	 * 在 UI 中显示的会话值。若未指定，则使用 `session`。
	 */
	session_display?: string;
	/**
	 * 一个包含符号非交易假期列表的字符串。
	 * 节假日日期应采用`YYYYMMDD`格式。
	 * 这些日期不会在图表上显示。
	 *
	 * 你可以通过 {@link LibrarySymbolInfo.corrections} 指定节假日的修正。
	 * @example "20181105,20181107,20181112"
	 */
	session_holidays?: string;
	/**
	 * 符号的修正列表。这些修正是指交易会话与{@link LibrarySymbolInfo.session}中设置的默认会 session 不同的日期。
	 * `corrections` 的值是一个字符串，格式为 `SESSION:YYYYMMDD`。
	 * 更多信息，请参见[corrections](https://www.tradingview.com/charting-library-docs/latest/connecting_data/Symbology#corrections)。
	 *
	 * 下面的字符串指定了两天的修正：
	 *
	 * 2018 年 11 月 13 日的交易日分为两个时段。第一段从四天前的 11 月 9 日 19:00 至当日 23:50，
	 * 第二段从 11 月 13 日 10:00 至 18:45。
	 * - 11月14日，2018年。会话开始于10:00，结束于14:00。
	 *
	 * @example "1900F4-2350F4,1000-1845:20181113;1000-1400:20181114"
	 */
	corrections?: string;
	/**
	 * 交易交易所（当前（代理）交易所）。
	 * 此符号在图表图例中的显示名称。
	 *
	 * @example "NYSE"
	 */
	exchange: string;
	/**
	 * // 交易所简称（实际上市交易所）。
	 * 此符号在图表图例中的显示名称。
	 *
	 * @example "NYSE"
	 */
	listed_exchange: string;
	/**
	 * 交易所的时区。时区值应为OlsonDB格式。
	 * 参见[时区](https://www.tradingview.com/charting-library-docs/latest/ui_elements/timezones)以获取支持的时区完整列表。
	 */
	timezone: Timezone;
	/**
	 * 价格轴上标签的显示格式：
	 *
	 * `price` - 根据 `minmov`, `pricescale`, `minmove2`, `fractional` 和 `variableMinTick` 的值格式化十进制或分数数字。更多信息请参见 [Price format](https://www.tradingview.com/charting-library-docs/latest/connecting_data/Symbology#price-format)。
	 * `volume` - 将十进制数字格式化为千、百万、十亿或万亿。
	 */
	format: SeriesFormat;
	/**
	 * 一个价格具有多少位小数或分数。
	 *
	 * `pricescale`的值取决于[价格格式](https://www.tradingview.com/charting-library-docs/latest/connecting_data/Symbology#price-format)。
	 * 若需以小数格式显示价格，`pricescale`应为`10^n`，其中`n`为小数位数。
	 * **示例：** `1`, `10`, `10000000`.
	 *
	 * 若需以分数格式显示价格，`pricescale` 应为 `2^n`。
	 * 这个值表示分数的数量。
	 * **示例：** `8`, `16`, `256`.
	 */
	pricescale: number;
	/**
	 * 一个tick由多少个单位组成。
	 * 例如，U.S. 股票的报价以小数表示，Tick 以小数计算，可以上涨 +/- `.01`。
	 * 因此，tick 增量为 1 和 `minmov = 1`。但 e-mini S&P 期货合约虽然以小数报价，但其 tick 增量为 `.25`，
	 * 因此 tick 增量为 25 和 `minmov = 25`。
	 * 参见[价格格式](https://www.tradingview.com/charting-library-docs/latest/connecting_data/Symbology#price-format)以获取更多信息。
	 */
	minmov: number;
	/**
	 * 对于常见价格可以跳过此步骤。
	 *
	 * Fractional prices 以 2 种不同形式显示：1) `xx'yy`（例如，`133'21`）2) `xx'yy'zz`（例如，
	 * `133'21'5`）。
	 *
	 * - `xx` 是整数部分。
	 * - `minmov/pricescale` 是一个分数。
	 * - `minmove2` 用于形式 2。
	 * - `fractional` 是 `true`。
	 * - `variableMinTick` 是跳过的。
	 *
	 * 示例
	 *
	 * 若 `minmov = 1`、`pricescale = 128` 和 `minmove2 = 4`：
	 *
	 * - `119'16'0` 表示 `119 + 16/32`
	 * - `119'16'2` 表示 `119 + 16.25/32`
	 * - `119'16'5` 表示 `119 + 16.5/32`
	 * - `119'16'7` 表示 `119 + 16.75/32`
	 *
	 * 更多示例：
	 *
	 * - `ZBM2014 (T-Bond)`与`1/32`：`minmov = 1`、`pricescale = 32`、`minmove2 = 0`
	 * - `ZCM2014 (Corn)`与`2/8`：`minmov = 2`、`pricescale = 8`、`minmove2 = 0`
	 * - `ZFM2014 (5 year t-note)`与`1/4 of 1/32`：`minmov = 1`、`pricescale = 128`、`minmove2 = 4`
	 */
	fractional?: boolean;
	/**
	 * 此属性用于以[分数的分数](https://www.tradingview.com/charting-library-docs/latest/connecting_data/Symbology#fraction-of-a-fraction-format)格式显示价格。
	 * 例如，ZBM2023 的tick大小是1/4 的32分之一。要显示此证券，
	 * 设置`minmov = 1`、`pricescale = 128`、`minmove2 = 4`。
	 *
	 * 对于常见价格，`minmove2` 可以跳过或设置为 `0`。
	 */
	minmove2?: number;
	/**
	 * 动态最小价格波动。用于当仪器的最小价格波动根据价格区间变化时。
	 *
	 * 例如，'0.01 10 0.02 25 0.05'，其中价格小于 10 时，tick size 为 0.01；价格小于 25 时，
	 * tick size 为 0.02；价格大于或等于 25 时，tick size 为 0.05。
	 */
	variable_tick_size?: string;
	/**
	 * // 标志位，用于指示数据源是否包含该符号的分钟级（日内）数据。
	 * 如果 `true`，库在选择日内分辨率时请求此数据。如果 `false`，图表上显示 _No data here_。
	 *
	 * 此属性为启用分钟级行情所必需。有关如何配置行情分辨率的更多信息，请参见[配置行情源的分辨率](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/configure-datafeed-resolutions#resolution-in-minutes-intraday)文章。
	 * @default false
	 */
	has_intraday?: boolean;
	/**
	 * 一个包含[resolutions](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/configure-datafeed-resolutions)的数组，这些resolutions应被启用在_Resolution_下拉菜单中用于此符号。
	 * 数组中的每个项都应是一个字符串，其格式遵循特定的[格式](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Resolution#resolution-format)。
	 *
	 * 如果更改了“目标”设置，而新的“目标”不支持所选的分辨率，那么图表上将会显示错误信息。
	 *
	 * **分辨率可用性逻辑（伪代码）：**
	 * ```
	 * resolutionAvailable  =
	 *     resolution.isIntraday
	 *         ? symbol.has_intraday && symbol.supported_resolutions(resolution)
	 *         : symbol.supported_resolutions(resolution);
	 * ```
	 *
	 * 若 `supported_resolutions` 为 `[]`（空数组），则 _Resolution_ 下拉菜单中所有分辨率均被禁用。
	 *
	 * 如果 `supported_resolutions` 为 `undefined`，
	 * 则图表支持的所有分辨率（{@link DatafeedConfiguration.supported_resolutions}）及自定义分辨率均被启用。
	 *
	 * 注意可用的时间周期列表取决于支持的分辨率。
	 * 那些需要无法被解决的期限，将会被隐藏起来。
	 * 参见[时间周期工具栏](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Time-Scale#time-frame-toolbar)以获取更多信息。
	 */
	supported_resolutions?: ResolutionString[];
	/**
	 * 一个数组，包含数据提供方支持的分钟级周期（如1分钟、5分钟等）。数组中的项应按升序排列，例如：`["1", "2"]`。
	 *
	 * 此属性为启用分钟级行情所必需。有关如何配置行情分辨率的更多信息，请参见[配置行情源的分辨率](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/configure-datafeed-resolutions#resolution-in-minutes-intraday)文章。
	 * 注意，`intraday_multipliers`中的每个分辨率应在{@link IDatafeedChartApi.getBars}的实现中得到处理。
	 * 请参考[示例](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/configure-datafeed-resolutions#example)。
	 *
	 * 库还使用 `intraday_multipliers` 中列出的分辨率来显示数据源未明确支持的更高分辨率。
	 * 若 `intraday_multipliers` 未指定，库无法构建额外的分辨率。
	 *
	 * 注意，该库**不能**使用日内数据构建日线、周线或月线分辨率。
	 * @default [] — 表示行情源可按任意请求周期提供数据。
	 */
	intraday_multipliers?: string[];
	/**
	 * // ⟩0⟨ 指示行情源是否包含此符号的秒级数据。
	 * 如果 `true`，库在选择秒级分辨率时请求此数据。如果 `false`，图表上显示 _No data here_。
	 *
	 * 你应该将 `has_seconds` 设置为 `true` 以启用秒级分辨率。有关如何配置行情源的分辨率，请参阅 [行情源中配置分辨率](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/configure-datafeed-resolutions#resolution-in-seconds) 文章。
	 * @default false
	 */
	has_seconds?: boolean;
	/**
	 * // ⟩0⟨ 标志位，用于指示数据源是否包含此符号的tick数据。
	 * 如果 `true`，库在选择ticks分辨率时请求此数据。如果 `false`，图表上显示 _No data here_。
	 *
	 * 你应该将 `has_ticks` 设置为 `true` 以启用 ticks 分辨率。有关如何配置行情源的分辨率，请参阅 [行情源中配置分辨率](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/configure-datafeed-resolutions#resolution-in-ticks) 文章。
	 * @default false
	 */
	has_ticks?: boolean;
	/**
	 * 一个数组，包含行情源支持的秒级分辨率。数组中的项应按升序排列，且不应包含字母，例如：`["1", "2"]`。
	 * 此属性为启用秒级分辨率所必需。有关更多信息，请参见[配置行情源的分辨率](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/configure-datafeed-resolutions#resolution-in-seconds)文章。
	 *
	 * 库还使用 `seconds_multipliers` 中列出的分辨率来显示数据源未明确支持的更高分辨率。
	 * 若 `seconds_multipliers` 未指定，库无法构建额外的分辨率。
	 * 考虑示例。你需要启用一秒和五秒分辨率，但你的数据源仅包含一秒数据。在这种情况下，你应该将`seconds_multipliers`设置为`["1"]`。
	 * 该图书馆将利用每秒一秒的数据来构建五秒分辨率的图像。
	 */
	seconds_multipliers?: string[];
	/**
	 * 该布尔值表示该“目标”的K线是否可以由单个交易单位构建而成。该功能仅可在交易平台上使用。
	 *
	 * * {@link LibrarySymbolInfo.has_seconds} 必须也为 `true`
	 * * {@link LibrarySymbolInfo.has_ticks} 必须也为 `true`
	 * * {@link LibrarySymbolInfo.seconds_multipliers} 必须是空数组或仅包含行情源自身提供的乘数。
	 *
	 * 库仅在数据源未提供秒级分辨率或指定分辨率大于所需分辨率时，才从tick数据构建分辨率。例如，数据源提供`3S`分辨率，在此情况下，
	 * 库仅能从tick数据构建`1S`或`2S`分辨率。如`15S`此类分辨率将使用秒级K线构建。
	 * @default false
	 */
	build_seconds_from_ticks?: boolean;
	/**
	 * // 标志位，用于指示数据源是否包含该符号的日线数据。
	 * 如果 `true`，库在选择日线分辨率时请求此数据。如果 `false`，图表上显示 _No data here_。
	 *
	 * `has_daily` 设置为 `true` 为默认值。然而，您还应指定 {@link daily_multipliers} 以启用每日分辨率。有关如何在行情源中配置分辨率的更多信息，请参阅 [行情源中配置分辨率](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/configure-datafeed-resolutions#resolution-in-days) 文章。
	 * @default true
	 */
	has_daily?: boolean;
	/**
	 * 一个数组，包含数据源支持的每日分辨率。数组中的项应按升序排列，且不应包含字母，例如：`["1", "2"]`。
	 * 此属性为启用每日分辨率所必需。有关更多信息，请参见[在行情源中配置分辨率](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/configure-datafeed-resolutions#resolution-in-days)文章。
	 *
	 * 库还使用 `daily_multipliers` 中列出的分辨率来显示数据源未明确支持的更高分辨率。若 `daily_multipliers` 未指定，
	 * 库无法构建额外的分辨率。
	 * @default ["1"]
	 */
	daily_multipliers?: string[];
	/**
	 * 一个标志，用于指示您的行情源是否包含该符号的周线或月线数据。如果 `true`，当对应分辨率被选中时，库会请求此数据。
	 * 为启用周线或月线分辨率，您还应指定 {@link weekly_multipliers} 或 {@link monthly_multipliers} 属性。
	 * 参见[行情源中配置分辨率](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/configure-datafeed-resolutions#resolution-in-weeks--months)文章以获取更多信息。
	 *
	 * 若 `has_weekly_and_monthly` 设置为 `false`，库将尝试使用日线K线构建分辨率。请注意，构建K线需要向数据源发送大量请求。
	 * 如果库无法构建K线，_No data here_ 会在图表上显示。
	 * @default false
	 */
	has_weekly_and_monthly?: boolean;
	/**
	 * 一个数组，包含数据源支持的周线分辨率。数组中的项应按升序排列，且不应包含字母，例如：`["1", "3"]`。
	 * 此属性用于启用周线分辨率。有关更多信息，请参见[配置行情源的分辨率](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/configure-datafeed-resolutions#resolution-in-weeks--months)文章。
	 *
	 * 库还使用 `weekly_multipliers` 中列出的分辨率来显示数据源未明确支持的更高分辨率。
	 * 若未指定 `weekly_multipliers`，库无法构建额外的分辨率。
	 * @default ['1']
	 */
	weekly_multipliers?: string[];
	/**
	 * 一个数组，包含数据源支持的月线周期。数组中的元素应按升序排列，且不应包含字母，例如：`["1", "3", "6", "12"]`。
	 * 此属性用于启用月线分辨率。有关更多信息，请参见[配置行情源的分辨率](https://www.tradingview.com/charting-library-docs/latest/connecting_data/time-and-sessions/configure-datafeed-resolutions#resolution-in-weeks--months)文章。
	 *
	 * 该库还使用 `monthly_multipliers` 中列出的分辨率来显示数据源未明确支持的更高分辨率。
	 * 若未指定 `monthly_multipliers`，库无法构建额外的分辨率。
	 * @default ['1']
	 */
	monthly_multipliers?: string[];
	/**
	 * 这个布尔值用于指示，当该数据源在某一时间段内没有发送任何数据时，库是否应该在该会话中生成空的K线图表。
	 *
	 * I.e., 如果您的会话时间是`0900-1600`，且数据在`11:00`和`12:00`之间有缺失，
	 * 并且`has_empty_bars`为`true`，则库将用该时间填补缺口。
	 *
	 * Flag `has_empty_bars` = `true` 无法在 featureset `disable_resolution_rebuild` 启用时使用。
	 * @default false
	 */
	has_empty_bars?: boolean;
	/**
	 * 表示“目标”所支持的值。可能的值有：
	 *
	 * - `ohlcv` — 该符号支持开盘、最高、最低、收盘价格，并包含成交量。
	 * - `ohlc` — 该符号支持开盘、最高、最低、收盘价格，但不包含成交量。
	 * - `c` — 该符号仅支持收盘价。这使得图表在显示符号数据时仅使用基于线的样式。
	 * @default 'ohlcv'
	 */
	visible_plots_set?: VisiblePlotsSet;
	/**
	 * 整数，表示特定符号的典型成交量小数位数。
	 * 0 表示成交量始终为整数。
	 * 1 表示逗号后可能有 1 个数字字符。
	 * @default '0'
	 */
	volume_precision?: number;
	/**
	 * 具有此“目标”的一系列对象的状态代码。
	 * 对于 `delayed_streaming` 和 `endofday` 类型的数据，状态显示为图标，并在[_Legend_](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Legend#display-delayed-data-information) 中的“*Data is delayed*”部分，位于市场状态图标旁边。
	 * 请注意您还应启用[`display_data_mode`](https://www.tradingview.com/charting-library-docs/latest/customization/Featuresets#display_data_mode)功能集。
	 *
	 * 当声明 `delayed_streaming` 时，还必须指定其 {@link LibrarySymbolInfo.delay} 的单位为秒。
	 */
	data_status?: "streaming" | "endofday" | "delayed_streaming";
	/**
	 * 延迟类型，与数据相关或实时数据的实际延迟。
	 * - `0` 实时数据
	 * - `-1` 表示结束当天的工作
	 * - 或延迟秒数（用于延迟实时）
	 */
	delay?: number;
	/**
	 * 布尔值，表示该符号是否为过期的期货合约。
	 * @default false
	 */
	expired?: boolean;
	/**
	 * Unix时间戳表示过期日期。当`expired` = `true`时必须设置此值。
	 * 从那个时间点开始，图书馆将会开始向这个“目标”请求相关数据。
	 */
	expiration_date?: number;
	/** // 股票所在板块，用于在证券信息中显示。 */
	sector?: string;
	/** 行业用于在安全信息中显示的股票。 */
	industry?: string;
	/**
	 * 货币，该金融工具交易的货币或在启用货币转换时的其他货币。
	 * 它在安全信息对话框和价格轴上显示。
	 */
	currency_code?: string;
	/** 货币单位。 */
	original_currency_code?: string;
	/**
	 * 该仪器所交易的单位的唯一标识符，或者当启用单位转换功能时，也可以使用其他标识符。
	 * 它显示在价格轴上。
	 */
	unit_id?: string;
	/**
	 * 一个交易品种在其中交易的单位的唯一标识符。
	 */
	original_unit_id?: string;
	/**
	 * 允许的单位转换组名称。
	 */
	unit_conversion_types?: string[];
	/**
	 * 一个位于{@link subsessions}子会话中的ID。该值必须与当前图表上显示的子会话值一致。
	 * 更多信息，请参见[扩展交易时段](https://www.tradingview.com/charting-library-docs/latest/connecting_data/Symbology#extended-sessions)部分。
	 */
	subsession_id?: string;
	/**
	 * 一个包含有关扩展会话内特定子会话信息的对象数组。
	 * 更多信息，请参见[扩展交易时段](https://www.tradingview.com/charting-library-docs/latest/connecting_data/Symbology#extended-sessions)部分。
	 */
	subsessions?: LibrarySubsessionInfo[];
	/**
	 * 可选的符号价格源ID。应与{@link price_sources}数组中的价格源之一匹配。
	 *
	 * 注意您应将[`symbol_info_price_source`](https://www.tradingview.com/charting-library-docs/latest/customization/Featuresets#symbol_info_price_source) featureset设置为`true`以在主系列图例中显示符号价格来源。
	 */
	price_source_id?: string;
	/**
	 * 为“目标”提供了支持性的价格来源。
	 * 价格来源出现在系列图例中，表示所代表的符号K线值的来源。
	 * 示例价格来源："Spot Price", "Ask", "Bid", 等。
	 * 价格源信息在查看非OHLC系列类型时具有价值。
	 *
	 * 注意您应将[`symbol_info_price_source`](https://www.tradingview.com/charting-library-docs/latest/customization/Featuresets#symbol_info_price_source) featureset设置为`true`以在主系列图例中显示符号价格来源。
	 * @example [{ id: '1', name: 'Spot Price' }, { id: '321', name: 'Bid' }]
	 */
	price_sources?: SymbolInfoPriceSource[];
	/**
	 * URL 用于显示符号的图标/图片。要使 `show_symbol_logos` 功能集在 UI 中可见，需启用该功能集。
	 *
	 * - 如果返回单个 url，则仅使用该 url 显示符号标志。
	 * - 如果提供两个URL，则图片将显示为两个部分重叠的圆圈，第一个URL的图片会显示在上方。这通常用于FOREX，其中您希望显示两个国家旗帜作为符号标志。
	 *
	 * 图片/应理想上为正方形尺寸。你可以使用浏览器原生支持的任何图片类型。
	 *
	 * 示例
	 * - `https://yourserver.com/apple.svg`
	 * - `/images/myImage.png`
	 * - `data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3...`
	 * - `data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAASABIAAD/4...`
	 */
	logo_urls?: [
		string
	] | [
		string,
		string
	];
	/**
	 * URL 用于显示交易所的logo图片。要使`show_exchange_logos` 功能集在UI 中可见，需启用该功能集。
	 *
	 * 图像应理想上为正方形尺寸。你可以使用浏览器原生支持的任何图像类型。简单 SVG 图像推荐。
	 *
	 * 示例
	 * - `https://yourserver.com/exchangeLogo.svg`
	 * - `/images/myImage.png`
	 * - `data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3...`
	 * - `data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAASABIAAD/4...`
	 */
	exchange_logo?: string;
	/**
	 * 额外需包含在符号信息中的元数据。
	 * 这些参数不会影响现有属性如'ticker'或'name'，也不会被库处理。然而，
	 * 它们可以通过{@link IChartWidgetApi.symbolExt}方法访问，从而影响现有属性如'ticker'或'name'。
	 */
	library_custom_fields?: Record<string, unknown>;
}
export interface Mark {
	/** ID 标记ID。 */
	id: string | number;
	/**
	 * 时间节点。
	 * Unix时间戳（秒）。
	 */
	time: number;
	/** 标记的颜色 */
	color: MarkConstColors | MarkCustomColor;
	/** 商标的文本内容 */
	text: string;
	/** 标记的标签 */
	label: string;
	/** 标记的文本颜色 */
	labelFontColor: string;
	/** 最小标记尺寸 */
	minSize: number;
	/** 边框宽度 */
	borderWidth?: number;
	/** 悬停时K线标记的边框宽度 */
	hoveredBorderWidth?: number;
	/**
	 * 可选 URL 用于在时间刻度标记中显示图片。
	 *
	 * 图片的理想尺寸应为正方形。你可以使用浏览器原生支持的任何图片类型。
	 *
	 * 示例
	 * - `https://yourserver.com/adobe.svg`
	 * - `/images/myImage.png`
	 * - `data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3...`
	 * - `data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAASABIAAD/4...`
	 */
	imageUrl?: string;
	/**
	 * 继续在时间尺度标记上显示文本标签，即使图像已加载。
	 *
	 * 默认为`false`若undefined。
	 */
	showLabelWhenImageLoaded?: boolean;
}
export interface MarkCustomColor {
	/** 边框颜色 */
	border: string;
	/** 背景颜色 */
	background: string;
}
/**
 * 传递给getBars的参数
 */
export interface PeriodParams {
	/**
	 * Unix时间戳（最左侧请求的K线）
	 */
	from: number;
	/**
	 * Unix时间戳（最右边请求的K线 - 不包含）
	 */
	to: number;
	/**
	 * 从数据源加载的K线数量，应优先于`from`考虑，如果数据源支持该功能。
	 */
	countBack: number;
	/**
	 * 用于标识是否是 getBars 的首次调用
	 */
	firstDataRequest: boolean;
}
export interface QuoteDataResponse {
	/** 状态码用于标识符号状态。预期值：`ok` | `error` */
	s: "ok" | "error";
	/** Symbol名称。此值必须**完全相同**于请求中的值。 */
	n: string;
	/** 引用值 */
	v: unknown;
}
/** 引用数据错误响应 */
export interface QuoteErrorData extends QuoteDataResponse {
	/** @inheritDoc */
	s: "error";
	/** @inheritDoc */
	v: object;
}
/** 引用数据已确认，响应正常。 */
export interface QuoteOkData extends QuoteDataResponse {
	/** @inheritDoc */
	s: "ok";
	/** @inheritDoc */
	v: DatafeedQuoteValues;
}
/**
 * [“目标”搜索](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Symbol-Search)的结果项。
 * 将搜索结果数组作为参数传递给{@link SearchSymbolsCallback}的[`searchSymbols`](https://www.tradingview.com/charting-library-docs/latest/connecting_data/datafeed-api/required-methods#searchsymbols)方法。
 *
 * @example
 * ```
 * {
 *         description: 'Apple Inc.',
 *         exchange: 'NasdaqNM',
 *         symbol: 'AAPL',
 *         ticker: 'AAPL',
 *         type: 'stock',
 * }
 * ```
 */
export interface SearchSymbolResultItem {
	/** 短符号名称 */
	symbol: string;
	/** 描述 */
	description: string;
	/** 交易所名称 */
	exchange: string;
	/**
	 * 它是您[符号](https://www.tradingview.com/charting-library-docs/latest/connecting_data/Symbology)中特定符号的唯一标识符。
	 *
	 * ticker 值仅在遵守 TradingView 的 NYSE:IBM 格式时使用冒号。其他用法可能导致显示异常。
	 *
	 * 对应 {@link LibrarySymbolInfo.ticker}。
	 */
	ticker?: string;
	/**
	 * “目标”的类型
	 *
	 * 'stock' | 'futures' | 'forex' | 'index'
	 */
	type: string;
	/**
	 * URL 用于显示符号的图标/图片。要使 `show_symbol_logos` 功能集在 UI 中可见，需启用该功能集。
	 *
	 * - 如果返回单个 url，则仅使用该 url 显示符号标志。
	 * - 如果提供两个URL，则图片将显示为两个部分重叠的圆圈，第一个URL的图片会显示在上方。这通常用于FOREX，其中您希望显示两个国家旗帜作为符号标志。
	 *
	 * 图像/应理想上为正方形尺寸。您可以使用浏览器原生支持的任何图像类型。简单SVG图像推荐。
	 *
	 * 示例
	 * - `https://yourserver.com/symbolName.svg`
	 * - `/images/myImage.png`
	 * - `data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3...`
	 * - `data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAASABIAAD/4...`
	 */
	logo_urls?: [
		string
	] | [
		string,
		string
	];
	/**
	 * URL 用于显示交易所的logo图片。要使`show_exchange_logos` 功能集在UI 中可见，需启用该功能集。
	 *
	 * 图像应理想上为正方形尺寸。你可以使用浏览器原生支持的任何图像类型。简单 SVG 图像推荐。
	 *
	 * 示例
	 * - `https://yourserver.com/exchangeLogo.svg`
	 * - `/images/myImage.png`
	 * - `data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3...`
	 * - `data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAASABIAAD/4...`
	 */
	exchange_logo?: string;
}
export interface SymbolInfoPriceSource {
	/** 唯一 ID */
	id: string;
	/** 短名称 */
	name: string;
}
/** 附加关于符号货币或单位的信息 */
export interface SymbolResolveExtension {
	/**
	 * 指示在`currency_codes`配置字段设置时的货币，
	 * 且`currency_code`在原始符号信息（{@link LibrarySymbolInfo}）中提供。
	 * 了解更多关于[货币转换](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Price-Scale#enable-currency-conversion)的信息。
	 */
	currencyCode?: string;
	/**
	 * 指示在`units`配置字段设置且`unit_id`在原始符号信息中提供时的转换单位（{@link LibrarySymbolInfo}）。
	 */
	unitId?: string;
	/**
	 * 交易时段类型，例如 `"regular"` 或 `"extended"`，图表当前应显示的类型。
	 */
	session?: string;
}
export interface TimescaleMark {
	/** ID 时标标记ID */
	id: string | number;
	/**
	 * 时间节点。
	 * Unix时间戳（秒）。
	 */
	time: number;
	/** // 时间轴标记的颜色 */
	color: MarkConstColors | string;
	/**
	 * // 时间轴标记文本标签的颜色。
	 * 若undefined则使用提供的`color`值。
	 */
	labelFontColor?: MarkConstColors | string;
	/** 时间轴标记的标签 */
	label: string;
	/** tooltip 内容 */
	tooltip: string[];
	/** 时间轴标记的形状 */
	shape?: TimeScaleMarkShape;
	/**
	 * 可选 URL 用于在时间刻度标记中显示图片。
	 *
	 * 图片的理想尺寸应为正方形。你可以使用浏览器原生支持的任何图片类型。
	 *
	 * 示例
	 * - `https://s3-symbol-logo.tradingview.com/crypto/XTVCBTC.svg`
	 * - `/images/myImage.png`
	 * - `data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3...`
	 * - `data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAASABIAAD/4...`
	 */
	imageUrl?: string;
	/**
	 * 继续在时间尺度标记上显示文本标签，即使图像已加载。
	 *
	 * 默认为`false`若undefined。
	 */
	showLabelWhenImageLoaded?: boolean;
}
export interface Unit {
	/** 唯一 ID */
	id: string;
	/** 短名称 */
	name: string;
	/** 描述 */
	description: string;
}
export type CustomTimezones = "Africa/Cairo" | "Africa/Casablanca" | "Africa/Johannesburg" | "Africa/Lagos" | "Africa/Nairobi" | "Africa/Tunis" | "America/Anchorage" | "America/Argentina/Buenos_Aires" | "America/Bogota" | "America/Caracas" | "America/Chicago" | "America/El_Salvador" | "America/Juneau" | "America/Lima" | "America/Los_Angeles" | "America/Mexico_City" | "America/New_York" | "America/Phoenix" | "America/Santiago" | "America/Sao_Paulo" | "America/Toronto" | "America/Vancouver" | "Asia/Almaty" | "Asia/Ashkhabad" | "Asia/Bahrain" | "Asia/Bangkok" | "Asia/Chongqing" | "Asia/Colombo" | "Asia/Dhaka" | "Asia/Dubai" | "Asia/Ho_Chi_Minh" | "Asia/Hong_Kong" | "Asia/Jakarta" | "Asia/Jerusalem" | "Asia/Kabul" | "Asia/Karachi" | "Asia/Kathmandu" | "Asia/Kolkata" | "Asia/Kuala_Lumpur" | "Asia/Kuwait" | "Asia/Manila" | "Asia/Muscat" | "Asia/Nicosia" | "Asia/Qatar" | "Asia/Riyadh" | "Asia/Seoul" | "Asia/Shanghai" | "Asia/Singapore" | "Asia/Taipei" | "Asia/Tehran" | "Asia/Tokyo" | "Asia/Yangon" | "Atlantic/Azores" | "Atlantic/Reykjavik" | "Australia/Adelaide" | "Australia/Brisbane" | "Australia/Perth" | "Australia/Sydney" | "Europe/Amsterdam" | "Europe/Athens" | "Europe/Belgrade" | "Europe/Berlin" | "Europe/Bratislava" | "Europe/Brussels" | "Europe/Bucharest" | "Europe/Budapest" | "Europe/Copenhagen" | "Europe/Dublin" | "Europe/Helsinki" | "Europe/Istanbul" | "Europe/Lisbon" | "Europe/London" | "Europe/Luxembourg" | "Europe/Madrid" | "Europe/Malta" | "Europe/Moscow" | "Europe/Oslo" | "Europe/Paris" | "Europe/Prague" | "Europe/Riga" | "Europe/Rome" | "Europe/Stockholm" | "Europe/Tallinn" | "Europe/Vienna" | "Europe/Vilnius" | "Europe/Warsaw" | "Europe/Zurich" | "Pacific/Auckland" | "Pacific/Chatham" | "Pacific/Fakaofo" | "Pacific/Honolulu" | "Pacific/Norfolk" | "US/Mountain";
export type DOMCallback = (data: DOMData) => void;
export type DatafeedErrorCallback = (reason: string) => void;
export type GetMarksCallback<T> = (marks: T[]) => void;
export type HistoryCallback = (bars: Bar[], meta?: HistoryMetadata) => void;
export type LibrarySessionId = "regular" | "extended" | "premarket" | "postmarket";
export type MarkConstColors = "red" | "green" | "blue" | "yellow";
export type OnReadyCallback = (configuration: DatafeedConfiguration) => void;
export type QuoteData = QuoteOkData | QuoteErrorData;
/**
 * 回调用于提供报价数据。
 * @param  {QuoteData[]} data - 引用数据
 */
export type QuotesCallback = (data: QuoteData[]) => void;
/**
 * 错误回调用于行情数据请求。
 * @param  {QuoteData[]} reason - 消息描述错误原因
 */
export type QuotesErrorCallback = (reason: string) => void;
/**
 * 分辨率或时间间隔是一个K线的时间周期。高级图表支持tick、日内（秒、分钟、小时）和DWM（日、周、月）分辨率。下表描述了如何指定不同的分辨率类型：
 *
 * Resolution | Format | Example ---------|----------|--------- Ticks | `xT` | `1T` — 一tick，
 * `5T` — 五tick，`100T` — 一百tick Seconds | `xS` | `1S` — 一second Minutes | `x` | `1` — 一minute Hours | `x` | `60` — 一hour Days | `xD` | `1D` — 一day Weeks | `xW` | `1W` — 一week Months | `xM` | `1M` — 一month Years | `xM` | `12M` — 一year
 *
 * 参见[Resolution](https://www.tradingview.com/charting-library-docs/latest/ui_elements/Resolution)以获取更多信息。
 */
export type ResolutionString = Nominal<string, "ResolutionString">;
export type ResolveCallback = (symbolInfo: LibrarySymbolInfo) => void;
export type SearchSymbolsCallback = (items: SearchSymbolResultItem[]) => void;
export type SeriesFormat = "price" | "volume";
export type ServerTimeCallback = (serverTime: number) => void;
export type SubscribeBarsCallback = (bar: Bar) => void;
export type TimeScaleMarkShape = "circle" | "earningUp" | "earningDown" | "earning";
export type Timezone = "Etc/UTC" | CustomTimezones;
export type VisiblePlotsSet = "ohlcv" | "ohlc" | "c" | "hlc";

export as namespace TradingView;

export {};
