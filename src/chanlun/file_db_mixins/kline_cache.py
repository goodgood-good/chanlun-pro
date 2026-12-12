"""使用 Parquet 保存和读取 K 线缓存。"""

from __future__ import annotations

import datetime
import pathlib
import random
from typing import Union

import pandas as pd

from chanlun import fun
from chanlun.persistence.file_lock import interprocess_file_lock
from chanlun.tools.log_util import LogUtil


class _KlineCacheMixin:
    """Persist并检索唯一的生产K线缓存格式。"""

    def _kline_parquet_path(self, market: str, code: str, frequency: str) -> pathlib.Path:
        return self.klines_path / market / f"{code.replace('.', '_')}_{frequency}.parquet"

    def save_klines_parquet(
        self, market: str, code: str, frequency: str, df: pd.DataFrame
    ) -> bool:
        """原子性地将K线数据帧保存为Parquet格式（pyarrow + zstd）。"""
        path = self._kline_parquet_path(market, code, frequency)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._make_unique_tmp_path(path)
        try:
            df.to_parquet(tmp, engine="pyarrow", compression="zstd", index=False)
            # 那个使用封闭历史机制的调用者可能已经拥有``.parquet.lock``用于获取数据的接口了。
            # 而Publication/cleanup则使用一种不同的锁定机制，这种锁定仅会在最终替换操作时使用，从不会进行“序列化”处理。
            with interprocess_file_lock(path.with_suffix(path.suffix + ".publish.lock")):
                self._replace_cache_file(tmp, path)
            return True
        except Exception as exc:
            try:
                if tmp.exists():
                    tmp.unlink(missing_ok=True)
            except Exception as cleanup_exc:
                LogUtil.debug(
                    f"[FileCacheDB.save_klines_parquet] cleanup tmp failed "
                    f"path={tmp} err={cleanup_exc}"
                )
            LogUtil.warning(
                f"[FileCacheDB.save_klines_parquet] write failed "
                f"market={market} code={code} freq={frequency} err={exc}"
            )
            return False

    def load_klines_parquet(
        self, market: str, code: str, frequency: str
    ) -> Union[None, pd.DataFrame]:
        """读取 Parquet 格式的 K 线缓存。读取失败按缓存未命中处理，保留原文件。"""
        path = self._kline_parquet_path(market, code, frequency)
        try:
            if not path.is_file():
                return None
            return pd.read_parquet(path, engine="pyarrow")
        except Exception as exc:
            # 路径可能已指向另一个写入器提供的健康替换。读者在自身读取失败后无法安全地移除它。
            LogUtil.debug(
                f"[FileCacheDB.load_klines_parquet] cache miss "
                f"path={path} error={type(exc).__name__}"
            )
            return None

    def get_tdx_klines(
        self, market: str, code: str, frequency: str
    ) -> Union[None, pd.DataFrame]:
        """返回单一的parquet格式存储的K线缓存数据。"""
        _klines = self.load_klines_parquet(market, code, frequency)
        if _klines is None:
            return None

        # Parquet 会保留来源数据类型，部分供应商仍可能给出字符串；
        # 在下游日期时间运算前先规范化。
        if _klines is not None and len(_klines) > 0 and "date" in _klines.columns:
            if not pd.api.types.is_datetime64_any_dtype(_klines["date"]):
                _klines["date"] = pd.to_datetime(_klines["date"], errors="coerce")

        if len(_klines) > 0:
            if _klines["date"].isnull().any():
                return None
            # 丢弃最后一根：缓存写入时末根通常是尚未收盘的当前 bar，不作为
            # 历史数据返回，调用方按需从实时源补全最新 bar。
            _klines = _klines.iloc[0:-1]

        # 随机概率清理历史缓存，真正的并发节流由 _try_run_cleanup 保证。
        if random.randint(0, 1000) <= 5:
            self._try_run_cleanup(
                f"tdx::{market}",
                lambda: self.clear_tdx_old_klines(market),
            )
        return _klines

    def save_tdx_klines(
        self, market: str, code: str, frequency: str, kline: pd.DataFrame
    ):
        """使用Parquet缓存格式持久化K线数据。"""
        return self.save_klines_parquet(market, code, frequency, kline)

    def clear_tdx_old_klines(self, market):
        """删除超过 15 天的 Parquet K 线缓存文件。"""
        del_lt_times = fun.datetime_to_int(datetime.datetime.now()) - (
            15 * 24 * 60 * 60
        )
        market_dir = self.klines_path / market
        for filename in market_dir.glob("*.parquet"):
            try:
                if filename.stat().st_mtime >= del_lt_times:
                    continue
                with interprocess_file_lock(
                    filename.with_suffix(filename.suffix + ".publish.lock"),
                    timeout_seconds=0.01, poll_seconds=0.01,
                ):
                    if filename.stat().st_mtime < del_lt_times:
                        filename.unlink(missing_ok=True)
            except Exception as exc:
                LogUtil.debug(
                    f"[FileCacheDB.clear_tdx_old_klines] unlink failed "
                    f"file={filename} err={exc}"
                )
        return True


