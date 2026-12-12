"""判断三根合并 K 线能否形成分型，以及两个异向分型能否连接为一笔。"""

from chanlun.core.types import FX, CLKline


def fractal_kind(left: CLKline, middle: CLKline, right: CLKline):
    """识别包含处理后的三 K 分型，不决定是否作为笔端点。"""
    if getattr(middle, "initial_context_alternatives", ()):
        return None
    alternatives = getattr(left, "initial_context_alternatives", ())
    if alternatives:
        # 初始方向不明时，所有可能的左肩都须满足同一分型条件。
        kinds = {fractal_kind(candidate, middle, right) for candidate in alternatives}
        return next(iter(kinds)) if len(kinds) == 1 else None
    if middle.h > left.h and middle.h > right.h and middle.l > left.l and middle.l > right.l:
        return "ding"
    if middle.l < left.l and middle.l < right.l and middle.h < left.h and middle.h < right.h:
        return "di"
    return None


def is_strictly_more_extreme(later: FX, earlier: FX) -> bool:
    """只比较同类分型的严格极值；相等不会触发替换。

    调用方仍须核对两者之间是否有合格反向结构，不能用价格比较跳笔。
    """
    if later.type != earlier.type:
        return False
    return later.val > earlier.val if later.type == "ding" else later.val < earlier.val


def old_pair_geometry_valid(first: FX, second: FX) -> bool:
    """两中心索引至少相差四根合并 K 线，且顶分型中心的高低价均严格高于底分型中心。"""
    if first.type == second.type or second.k.index - first.k.index < 4:
        return False
    top, bottom = (first, second) if first.type == "ding" else (second, first)
    return top.k.h > bottom.k.h and top.k.l > bottom.k.l


def old_pair_valid(first: FX, second: FX, interval_extremes) -> bool:
    """复核顶价和底价是否等于两中心闭区间的最高价和最低价。相同极值允许重复出现。"""
    if not old_pair_geometry_valid(first, second) or interval_extremes is None:
        return False
    top, bottom = (first, second) if first.type == "ding" else (second, first)
    return interval_extremes == (top.val, bottom.val)
