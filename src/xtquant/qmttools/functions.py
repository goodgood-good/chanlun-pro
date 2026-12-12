"""批量公式数据读取器，用于 xtdata.get_tabular_formula。"""
from xtquant import xtdata
from xtquant import xtbson as _BSON_


def call_formula_batch(formula_names, stock_codes, period, start_time = "", end_time = "", count=-1, dividend_type = "none", extend_params = []):
    import copy
    params = []
    for name in formula_names:
        for stock in stock_codes:
            param = {
                'formulaname': name, 'stockcode': stock, 'period': period
                , 'starttime': start_time, 'endtime': end_time, 'count': count
                , 'dividendtype': dividend_type, 'extendparam': {}
                , 'create': True, 'datademand': 0
            }

            if extend_params:
                for extend in extend_params:
                    param['extendparam'] = extend
                    params.append(copy.deepcopy(param))
            else:
                params.append(param)

    client = xtdata.get_client()
    result = client.commonControl(
        'callformulabatch'
        , _BSON_.BSON.encode(
            {"params": params}
        )
    )
    result = _BSON_.BSON.decode(result)
    return result.get("result", {})
