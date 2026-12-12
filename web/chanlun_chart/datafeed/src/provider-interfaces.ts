import type { Bar, HistoryMetadata, LibrarySymbolInfo, PeriodParams, QuoteData, ResolutionString, SubscribeBarsCallback, SymbolResolveExtension } from '../datafeed-api';
import type { RequestParams, UdfErrorResponse, UdfOkResponse, UdfResponse } from './helpers';

export interface IDataPulseProvider {
	subscribeBars(symbolInfo: LibrarySymbolInfo, resolution: ResolutionString, newDataCallback: SubscribeBarsCallback, listenerGuid: string): void;
	unsubscribeBars(listenerGuid: string): void;
	feedBar(symbolResKey: string, bar: Bar): void;
}

export interface GetBarsResult {
	bars: Bar[];
	meta: HistoryMetadata;
}

export interface IHistoryProvider {
	getBars(symbolInfo: LibrarySymbolInfo, resolution: ResolutionString, periodParams: PeriodParams, isRequestCurrent?: () => boolean): Promise<GetBarsResult>;
}

export interface IResolveProvider {
	resolveSymbol(symbolName: string, extension?: SymbolResolveExtension | undefined): Promise<LibrarySymbolInfo>;
}

export interface UdfQuotesResponse extends UdfOkResponse {
	d: QuoteData[];
}

export interface IQuotesProvider {
	getQuotes(symbols: string[]): Promise<QuoteData[]>;
}

export interface IRequester {
	sendRequest<T extends UdfResponse>(datafeedUrl: string, urlPath: string, params?: RequestParams, timeoutMs?: number, requestKey?: string): Promise<T | UdfErrorResponse>;
	sendRequest<T>(datafeedUrl: string, urlPath: string, params?: RequestParams, timeoutMs?: number, requestKey?: string): Promise<T>;
}
