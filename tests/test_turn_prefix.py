from collections import OrderedDict

from chanlun.cl_utils.strict_chart_runtime import build_strict_chart_cd
from chanlun.core import center_scan
from chanlun.core.point_evidence import _source_context, _turn_context
from tests.test_structure_pipeline import sample_frame


def test_cold_and_cached_turn_prefixes_replay_once(monkeypatch):
    runtime = build_strict_chart_cd(market="currency", code="FIXTURE", frequency="5m",
                                    frame=sample_frame(), last_bar_closed=True)
    source = _source_context(runtime.cd.structure_analysis())
    ends = range(3, len(source.units) + 1)
    monkeypatch.setattr(center_scan, "_CACHE", OrderedDict())
    expected = {end: _turn_context(source, end) for end in ends}
    center_scan._CACHE.clear()
    for end in ends:
        if end % 2 == 0 and end != len(source.units):
            _turn_context(source, end)

    scanner = center_scan.MinimumCenterScanner()
    appended = []
    append = scanner.append_locked

    def track(unit):
        appended.append(unit.unit_id)
        return append(unit)

    monkeypatch.setattr(scanner, "append_locked", track)
    for end in ends:
        assert _turn_context(source, end, scanner=scanner) == expected[end]
    assert appended == [unit.unit_id for unit in source.canonical_units]
