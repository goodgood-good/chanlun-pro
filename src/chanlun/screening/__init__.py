"""选股复用图表的结构快照。runner 执行批次，rules 核验资格，evidence 读取冻结证据。"""


class MarketDataContractError(ValueError):
    def __init__(self, reason, message):
        self.reason = reason
        super().__init__(f"{reason}: {message}")

SCREENING_PERIODS = ("5m", "30m")
POLICY = "independent_5m_30m_v1"
SELECTION_POLICY_VERSION = "symmetric-third-points-v1"
NOTIFICATION_LIFETIME = 30 * 60


def enabled(settings):
    return settings.get("timeframe_policy") == POLICY


def selection_periods(periods):
    """只接受各自独立计算的 5 分钟和 30 分钟周期。"""
    if (not isinstance(periods, (tuple, list)) or not periods or len(periods) > len(SCREENING_PERIODS)
            or any(period not in SCREENING_PERIODS for period in periods) or len(set(periods)) != len(periods)):
        raise ValueError("选股周期只支持 5m、30m，可任选其一或同时选择")
    return list(periods)


def independent_selection(point, frequency):
    return {"timeframe_policy": POLICY, "operating_role": "independent", "frequency": frequency,
            "selection_status": "confirmed", "selection_available_at": point["available_at"]}
