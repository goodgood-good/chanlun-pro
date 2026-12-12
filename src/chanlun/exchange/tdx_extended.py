"""通达信扩展行情市场共用证券目录与实时报价处理。"""

from chanlun.exchange.exchange import Exchange, Tick
from chanlun.exchange.quote_change import quote_change_rate, quote_price
from chanlun.persistence.db import db
from chanlun.tools import tdx_best_ip


class TDXExtendedMarket(Exchange):
    def reset_tdx_ip(self):
        server = tdx_best_ip.select_best_ip("future")
        connection = {"ip": server["ip"], "port": int(server["port"])}
        db.cache_set("tdxex_connect_ip", connection)
        self.connect_info = connection
        return connection

    def to_tdx_code(self, code):
        parts = code.split(".")
        return self.market_maps[parts[0]]["market"], parts[1]

    def stock_info(self, code: str):
        for stock in self.all_stocks():
            if stock["code"] == code:
                return {"code": stock["code"], "name": stock["name"]}
        return None

    def _instrument_ticks(self, client, codes):
        ticks = {}
        for code in codes:
            market, symbol = self.to_tdx_code(code)
            if market is None:
                continue
            rows = client.get_instrument_quote(market, symbol)
            if rows:
                quote = rows[0]
                ticks[code] = Tick(
                    code=code,
                    last=quote["price"],
                    buy1=quote["bid1"],
                    sell1=quote["ask1"],
                    low=quote["low"],
                    high=quote["high"],
                    volume=quote["zongliang"],
                    open=quote["open"],
                    reference_price=quote_price(quote.get("pre_close")),
                    rate=quote_change_rate(quote["price"], quote.get("pre_close")),
                )
        return ticks

    def _futures_ticks(self, client, *, require_volume):
        ticks = {}
        for prefix, info in self.market_maps.items():
            start = 0
            while True:
                rows = client.get_instrument_quote_list(
                    info["market"], info["category"], start=start, count=80
                )
                for quote in rows:
                    if quote["MaiChu"] == 0 or (
                        require_volume and quote["ZongLiang"] == 0
                    ):
                        continue
                    code = f"{prefix}.{quote['code']}"
                    ticks[code] = Tick(
                        code=code,
                        last=quote["MaiChu"],
                        buy1=quote["MaiRuJia"],
                        sell1=quote["MaiChuJia"],
                        low=quote["ZuiDi"],
                        high=quote["ZuiGao"],
                        volume=quote["ZongLiang"],
                        open=quote["JinKai"],
                        reference_price=quote_price(quote.get("ZuoJie")),
                        rate=quote_change_rate(quote["MaiChu"], quote.get("ZuoJie")),
                    )
                if len(rows) < 80:
                    break
                start += 80
        return ticks
