from chanlun.screening.calculation_revision import (
    computation_digest,
    runtime_source_files,
    source_digest,
)


def test_workers_and_saved_results_include_the_same_runtime_sources(tmp_path):
    root = tmp_path / "src/chanlun"
    paths = [
        root / "screening/rules.py",
        root / "screening/worker_pool.py",
        root.parent / "xtquant/xtdata.py",
        root / "exchange/data/a_share_test.json",
        tmp_path / "pyproject.toml",
        tmp_path / "poetry.lock",
    ]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"baseline")

    assert runtime_source_files(root, tmp_path) == sorted(paths)
    initial = computation_digest(root, tmp_path)
    runtime = source_digest(sorted(paths), tmp_path)
    (root / "screening/worker_pool.py").write_bytes(b"new scheduling")
    assert computation_digest(root, tmp_path) == initial
    assert source_digest(runtime_source_files(root, tmp_path), tmp_path) != runtime
    (root / "screening/new_rule.py").write_bytes(b"new calculation")
    assert computation_digest(root, tmp_path) != initial
