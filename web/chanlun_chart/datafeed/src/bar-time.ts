function calendarResolution(resolution: string): "d" | "w" | "m" | "q" | "y" | null {
	const value = String(resolution || "");
	if (/^(?:D|1D|2D)$/i.test(value)) {
		return "d";
	}
	if (/^(?:W|1W)$/i.test(value)) {
		return "w";
	}
	if (value === "M" || value === "1M") {
		return "m";
	}
	if (value === "3M") {
		return "q";
	}
	if (value === "12M") {
		return "y";
	}
	return null;
}

function intradayResolutionSeconds(resolution: string): number | null {
	const value = String(resolution || "").trim();
	let matched = /^([1-9][0-9]*)$/.exec(value);
	if (matched) {
		return Number(matched[1]) * 60;
	}
	matched = /^([1-9][0-9]*)([mMsS])$/.exec(value);
	if (!matched) {
		return null;
	}
	const amount = Number(matched[1]);
	return matched[2].toLowerCase() === "s" ? amount : amount * 60;
}

function marketFromSymbol(symbol: string): string {
	const matched = /^([^:]+):/.exec(String(symbol || "").trim());
	return matched ? matched[1].toLowerCase() : "";
}

export type BarTimeLabel = "start" | "end";

export function resolveBarTimeLabel(
	value: unknown, resolution: string, symbol: string = ""
): BarTimeLabel {
	if (value === "start" || value === "end") return value;
	if (value !== undefined) throw new Error("history_bar_time_label_invalid");
	const market = marketFromSymbol(symbol);
	const duration = calendarResolution(resolution) === null
		? intradayResolutionSeconds(resolution) : null;
	// US 分钟级行情可以是 CQ 开盘标签或 USmart 收盘标签。
	// 缺失的溯源不得默示性地选择任一坐标约定。
	if (market === "us" && duration !== null && [60, 300, 1800].includes(duration)) {
		throw new Error("history_bar_time_label_missing");
	}
	return market === "a" ? "end" : "start";
}

/**
 * 将原始收盘时间转换为 TradingView 所需的坐标。
 *
 * 原始时间戳仍可单独获取，用于严格快照身份识别和MACD对齐。只有传递给图表的Bar使用此坐标。
 */
export function chartBarTimeSeconds(
	sourceTime: number,
	resolution: string,
	symbol: string = "",
	barTimeLabel?: unknown
): number {
	if (!Number.isInteger(sourceTime)) {
		throw new Error("history bar time must be epoch seconds");
	}
	const calendar = calendarResolution(resolution);
	if (calendar === null) {
		// QMT A-share bars 以收盘时间戳识别，而 TradingView 需要日内K线的开盘坐标。
		// 保持原始收盘时间戳在 bars_result.times 中以确保严格的身份证据，并仅对发送到图表的Bar进行归一化。
		// 其他提供商（例如Binance）已返回开盘时间戳，不得进行调整。
		const duration = intradayResolutionSeconds(resolution);
		return resolveBarTimeLabel(barTimeLabel, resolution, symbol) === "end" && duration !== null
			? sourceTime - duration
			: sourceTime;
	}

	const source = new Date(sourceTime * 1000);
	let year = source.getUTCFullYear();
	let month = source.getUTCMonth();
	let day = source.getUTCDate();
	if (calendar === "w") {
		const daysSinceMonday = (source.getUTCDay() + 6) % 7;
		day -= daysSinceMonday;
	} else if (calendar === "m") {
		day = 1;
	} else if (calendar === "q") {
		month = Math.floor(month / 3) * 3;
		day = 1;
	} else if (calendar === "y") {
		month = 0;
		day = 1;
	}
	return Date.UTC(year, month, day) / 1000;
}
