import gzip
import os
from concurrent.futures import ThreadPoolExecutor

from cl_app.services.static_precompress import gzip_is_current, precompress_directory, static_asset_token


def test_template_version_sees_asset_changes_but_ignores_tests_and_gzip_files(tmp_path):
    original = static_asset_token(tmp_path)
    source = tmp_path / "js" / "tools" / "chart.js"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"1" * 1500)
    first = static_asset_token(tmp_path)
    assert first != original
    ignored = tmp_path / "js" / "__tests__" / "only.test.js"
    ignored.parent.mkdir()
    ignored.write_text("test", encoding="utf-8")
    assert precompress_directory(tmp_path)[:2] == (1, 0)
    assert static_asset_token(tmp_path) == first
    previous = source.stat().st_mtime_ns - 2_000_000_000
    os.utime(source, ns=(previous, previous))
    rolled_back = static_asset_token(tmp_path)
    assert rolled_back != first
    source.write_bytes(b"2" * 1501)
    os.utime(source, ns=(previous, previous))
    assert static_asset_token(tmp_path) != rolled_back
    source.unlink()
    assert static_asset_token(tmp_path) == original
    (tmp_path / "favicon.ico").write_bytes(b"icon")
    assert static_asset_token(tmp_path) != original


def test_startup_compresses_only_browser_assets(tmp_path):
    payload = b"chart data " * 256
    assets = [
        "datafeeds/udf/dist/bundle.js",
        "css/chart.css",
        "datafeeds/udf/lib/feed.js",
        "datafeeds/udf/node_modules/compiler/index.js",
        "js/__tests__/chart.test.js",
        "charting_library/bundles_unused/old.js",
    ]
    for name in assets:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(precompress_directory, [str(tmp_path)] * 2))
    compressed = {
        path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*.gz")
    }
    assert compressed == {"datafeeds/udf/dist/bundle.js.gz", "css/chart.css.gz"}
    for name in compressed:
        assert gzip.decompress((tmp_path / name).read_bytes()) == payload
    assert not list(tmp_path.rglob("*.tmp"))
    assert precompress_directory(str(tmp_path))[:2] == (0, 2)


def test_runtime_cache_refreshes_when_source_is_rolled_back(tmp_path):
    static = tmp_path / "static"
    cache = tmp_path / "gzip"
    script = static / "js/chart.js"
    script.parent.mkdir(parents=True)
    script.write_bytes(b"1" * 1500)
    assert precompress_directory(static, cache)[:2] == (1, 0)
    variant = cache / "js/chart.js.gz"
    assert not list(static.rglob("*.gz"))
    assert gzip.decompress(variant.read_bytes()) == script.read_bytes()

    previous_time = script.stat().st_mtime_ns - 2_000_000_000
    script.write_bytes(b"2" * 1500)
    os.utime(script, ns=(previous_time, previous_time))
    assert not gzip_is_current(script, variant, mirrored=True)
    assert precompress_directory(static, cache)[:2] == (1, 0)
    assert gzip.decompress(variant.read_bytes()) == script.read_bytes()
    assert precompress_directory(static, cache)[:2] == (0, 1)
    script.write_bytes(b"3" * 1700)
    os.utime(script, ns=(previous_time, previous_time))
    assert not gzip_is_current(script, variant, mirrored=True)
    assert precompress_directory(static, cache)[:2] == (1, 0)
    assert gzip.decompress(variant.read_bytes()) == script.read_bytes()
    assert gzip_is_current(script, variant, mirrored=True)

def test_interactive_charts_preload_kdj_and_macd_from_the_shared_template():
    from html.parser import HTMLParser
    from pathlib import Path
    from urllib.parse import urlsplit

    from jinja2 import Environment, FileSystemLoader

    app = Path(__file__).resolve().parents[1] / "web/chanlun_chart/cl_app"
    folder = app / "static/js/tv_indicators"
    scripts = {}
    inline = []
    class StudyScripts(HTMLParser):
        def handle_starttag(self, tag, attrs):
            data = dict(attrs)
            if tag == "script":
                factory = data["data-chart-study"]
                assert factory not in scripts
                self.factory = factory
                scripts[factory] = Path(urlsplit(data.get("src","")).path).name
                if factory == "TvIdxKDJ":
                    assert data.get("nonce") == "chart-test" and "src" not in data

        def handle_data(self, text):
            if getattr(self, "factory", None) == "TvIdxKDJ":
                inline.append(text)

        def handle_endtag(self, tag):
            if tag == "script":
                self.factory = None

    env = Environment(loader=FileSystemLoader(app / "templates"))
    original = (folder / "chart_idx_kdj.js").read_text(encoding="utf-8-sig")
    html = env.get_template("chart_indicators.html").render(
        chart_kdj_source=lambda:original, csp_nonce="chart-test", static_asset_token="test", url_for=lambda endpoint, filename: "/static/" + filename)
    StudyScripts().feed(html)
    assert scripts == {"TvIdxMACDBackend":"chart_idx_macd_backend.js", "TvIdxKDJ":""}
    assert "".join(inline) == original
    assert (folder / scripts["TvIdxMACDBackend"]).is_file()
    for template in ("index.html", "notification_current_chart.html", "notification_viewer.html"):
        assert "include 'chart_indicators.html'" in (app / "templates" / template).read_text(encoding="utf-8-sig")
