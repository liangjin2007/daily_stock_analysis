#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""沪市 A 股 / ETF 推荐最小逻辑（学习用途）。

从 ``src/core/etf_rotation.py`` 和 ``src/services/screening/scorer.py`` 抽离。
两种运行方式：
    python learning/learningA.py --demo        # 合成数据，离线零配置
    python learning/learningA.py               # 全市场：抓所有 60xxxx + ETF 日线，
                                               # 规则筛出候选后补基本面，再调用本机
                                               # opencode CLI 的金融 skill 研究次日候选
输入价格必须是**前复权**；未在线验证的字段一律标记为待验证，不构成投资建议。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
os.environ.setdefault("TQDM_DISABLE", "1")
os.environ.setdefault("EFINANCE_CALL_TIMEOUT", "10")
socket.setdefaulttimeout(15)

TRADING_DAYS_PER_YEAR = 244
MAX_FORWARD_FILL_DAYS = 5
MIN_VOL_FLOOR = 0.05
CASH = "CASH"
SCORING_MODES = ("return", "vol_adjusted", "composite")
WEIGHTING_MODES = ("equal", "inverse_vol")
ETF_PREFIXES = ("51", "52", "56", "58", "15", "16", "18")
DEFAULT_ETF_POOL = ("510300", "510500", "159915", "512890", "513100", "518880")
CACHE_DIR = Path(__file__).resolve().parent / ".cache" / "daily"
FAIL_CACHE_DIR = Path(__file__).resolve().parent / ".cache" / "failed"
FAIL_CACHE_TTL_SECONDS = 3600
UNIVERSE_CACHE = Path(__file__).resolve().parent / ".cache" / "universe.json"
UNIVERSE_CACHE_TTL_SECONDS = 12 * 3600
REPORT_DIR = Path(__file__).resolve().parent / "reports"
FUNDAMENTAL_KEYS = {
    "status",
    "coverage",
    "pe_ratio",
    "pb_ratio",
    "total_mv",
    "circ_mv",
    "revenue_yoy",
    "net_profit_yoy",
    "gross_margin",
    "roe",
    "basic_eps",
    "ttm_cash_dividend_per_share",
    "ttm_dividend_yield_pct",
    "financialCurrency",
    "industry",
    "sector",
}


@dataclass(frozen=True)
class Params:
    """双动量轮动参数，与主仓库 RotationParams 的关键字段一一对应。"""

    lookback: int = 60
    top_n: int = 2
    rebalance: str = "weekly"
    switch_buffer_pct: float = 2.0
    cost_bps: float = 10.0
    scoring: str = "return"
    weighting: str = "equal"
    vol_window: int = 20

    def __post_init__(self) -> None:
        if self.lookback < 2:
            raise ValueError("lookback must be >= 2")
        if self.top_n < 1:
            raise ValueError("top_n must be >= 1")
        if self.rebalance not in ("weekly", "monthly"):
            raise ValueError("rebalance must be weekly or monthly")
        if self.scoring not in SCORING_MODES:
            raise ValueError(f"scoring must be one of {SCORING_MODES}")
        if self.weighting not in WEIGHTING_MODES:
            raise ValueError(f"weighting must be one of {WEIGHTING_MODES}")
        if self.switch_buffer_pct < 0 or self.cost_bps < 0:
            raise ValueError("switch_buffer_pct and cost_bps must be >= 0")
        if self.vol_window < 2:
            raise ValueError("vol_window must be >= 2")


def prepare_closes(closes: pd.DataFrame) -> pd.DataFrame:
    """按日期排序、去重、剔除非法价，并对最多 5 天的短停牌做前向填充。"""
    frame = closes.sort_index()
    frame = frame[~frame.index.duplicated(keep="last")].apply(pd.to_numeric, errors="coerce")
    frame = frame.replace([math.inf, -math.inf], math.nan).where(frame > 0)
    return frame.ffill(limit=MAX_FORWARD_FILL_DAYS)


def momentum_scores(closes: pd.DataFrame, lookback: int) -> pd.DataFrame:
    """区间收益率动量：close_t / close_{t-lookback} - 1。"""
    return closes / closes.shift(lookback) - 1.0


def annualized_volatility(closes: pd.DataFrame, window: int) -> pd.DataFrame:
    """日简单收益的滚动标准差，按年化。"""
    returns = closes.pct_change(fill_method=None)
    return returns.rolling(window, min_periods=window).std(ddof=0) * math.sqrt(TRADING_DAYS_PER_YEAR)


def composite_scores(closes: pd.DataFrame, lookback: int) -> pd.DataFrame:
    """多周期复合动量：短期 0.4 + 中期 0.4 + 长期 0.2。"""
    if lookback < 3:
        return momentum_scores(closes, lookback)
    parts = ((max(5, lookback // 3), 0.4), (lookback, 0.4), (lookback * 2, 0.2))
    total = pd.DataFrame(0.0, index=closes.index, columns=closes.columns, dtype=float)
    valid = pd.DataFrame(True, index=closes.index, columns=closes.columns, dtype=bool)
    for window, weight in parts:
        part = momentum_scores(closes, window)
        valid &= part.notna()
        total = total + part.fillna(0.0) * weight
    return total.where(valid)


def factor_scores(closes: pd.DataFrame, params: Params) -> pd.DataFrame:
    """按 scoring 模式输出每个标的在每个交易日的排名得分。"""
    if params.scoring == "return":
        return momentum_scores(closes, params.lookback)
    if params.scoring == "composite":
        return composite_scores(closes, params.lookback)
    raw = momentum_scores(closes, params.lookback)
    vol = annualized_volatility(closes, params.vol_window)
    return raw.where(raw.notna() & vol.notna()) / vol.clip(lower=MIN_VOL_FLOOR)


def rebalance_dates(index: pd.DatetimeIndex, rebalance: str) -> pd.DatetimeIndex:
    """每周/每月最后一个有行情的交易日。"""
    if len(index) == 0:
        return index
    period = "W" if rebalance == "weekly" else "M"
    keys = index.to_period(period)
    is_last = keys != keys.to_series().shift(-1).values
    return index[is_last]


def select_holdings(
    scores: pd.Series,
    current: Sequence[str],
    params: Params,
) -> Tuple[str, ...]:
    """绝对动量闸门 + 换仓缓冲：得分必须为正，持有标的合格且在缓冲内则保留。"""
    eligible = scores.replace([math.inf, -math.inf], math.nan).dropna()
    eligible = eligible[eligible > 0].sort_values(ascending=False, kind="mergesort")
    if eligible.empty:
        return ()
    slots = min(params.top_n, len(eligible))
    anchor = float(eligible.iloc[slots - 1])
    if params.scoring == "vol_adjusted":
        cutoff = anchor * max(0.0, 1.0 - params.switch_buffer_pct / 100.0)
    else:
        cutoff = anchor - params.switch_buffer_pct / 100.0
    kept = [code for code in current if code in eligible.index and eligible[code] >= cutoff]
    kept = sorted(kept, key=lambda code: eligible[code], reverse=True)[:slots]
    newcomers = [code for code in eligible.index if code not in kept][: slots - len(kept)]
    return tuple(sorted(kept + newcomers, key=lambda code: eligible[code], reverse=True))


def holdings_to_weights(
    holdings: Sequence[str],
    top_n: int,
    safe_asset: Optional[str],
    weighting: str = "equal",
    vols: Optional[pd.Series] = None,
) -> Dict[str, float]:
    """风险预算按名额分配；反波动率模式下按已实现波动倒数分配；空缺转防守/现金。"""
    if not holdings:
        return {safe_asset: 1.0} if safe_asset else {CASH: 1.0}
    budget = len(holdings) / top_n
    weights: Dict[str, float] = {}
    inverse: Dict[str, float] = {}
    if weighting == "inverse_vol" and vols is not None:
        for code in holdings:
            value = vols.get(code) if code in vols.index else None
            if value is not None and pd.notna(value) and math.isfinite(float(value)) and float(value) > 0:
                inverse[code] = 1.0 / float(value)
    if len(inverse) == len(holdings):
        total = sum(inverse.values())
        weights = {code: budget * inverse[code] / total for code in holdings}
    else:
        weights = {code: budget / len(holdings) for code in holdings}
    rest = round(1.0 - sum(weights.values()), 10)
    if rest > 1e-9:
        weights[safe_asset if safe_asset else CASH] = rest
    return weights


def latest_signal(
    closes: pd.DataFrame,
    params: Params,
    safe_asset: Optional[str] = None,
    current: Sequence[str] = (),
) -> Dict[str, object]:
    """用截止到最后一个有效交易日的数据算最新信号（不返回未来信息）。"""
    frame = prepare_closes(closes)
    candidates = [code for code in frame.columns if code not in (safe_asset, CASH)]
    scores = factor_scores(frame[candidates], params)
    valid_days = scores.dropna(how="all").index
    if len(valid_days) == 0:
        raise ValueError("not enough price history to compute a signal")
    day = valid_days[-1]
    row = scores.loc[day]
    vols = None
    if params.weighting == "inverse_vol" or params.scoring == "vol_adjusted":
        vols = annualized_volatility(frame[candidates], params.vol_window).loc[day]
    holdings = select_holdings(row, current, params)
    weights = holdings_to_weights(holdings, params.top_n, safe_asset, params.weighting, vols)
    ranked = row.replace([math.inf, -math.inf], math.nan).dropna().sort_values(ascending=False)
    return {"date": day, "scores": ranked, "holdings": holdings, "weights": weights}


def run_backtest(
    closes: pd.DataFrame,
    params: Params,
    safe_asset: Optional[str] = None,
    with_costs: bool = True,
) -> Dict[str, object]:
    """规则回测：信号在调仓日收盘产生，下一交易日收盘执行，权重再下一日开始生效。"""
    frame = prepare_closes(closes)
    risk_pool = [code for code in frame.columns if code not in (safe_asset, CASH)]
    scores = factor_scores(frame[risk_pool], params)
    rebalance_days = set(rebalance_dates(frame.index, params.rebalance))
    sessions = list(frame.index)

    equity_curve: Dict[pd.Timestamp, float] = {}
    benchmark_curve: Dict[pd.Timestamp, float] = {}
    trades: List[dict] = []
    weights: Dict[str, float] = {}
    current: Tuple[str, ...] = ()
    pending: Optional[Tuple[int, Dict[str, float]]] = None
    equity = 1.0
    benchmark = 1.0

    for i, day in enumerate(sessions):
        if i == 0:
            equity_curve[day] = equity
            benchmark_curve[day] = benchmark
            continue
        returns = frame.iloc[i] / frame.iloc[i - 1] - 1.0

        if pending is not None and i >= pending[0]:
            target = pending[1]
            turnover = 0.5 * sum(
                abs(target.get(code, 0.0) - weights.get(code, 0.0))
                for code in set(target) | set(weights)
            )
            if with_costs:
                equity *= 1.0 - turnover * params.cost_bps / 10000.0
            trades.append(
                {"exec_date": day, "from": dict(weights), "to": dict(target), "turnover": turnover}
            )
            weights = target
            current = tuple(code for code in weights if code not in (safe_asset, CASH))
            pending = None

        portfolio_return = 0.0
        for code, weight in weights.items():
            if code in returns.index and pd.notna(returns[code]):
                portfolio_return += weight * float(returns[code])
        equity *= 1.0 + portfolio_return

        valid_returns = [
            returns[code] for code in risk_pool if code in returns.index and pd.notna(returns[code])
        ]
        if valid_returns:
            benchmark *= 1.0 + float(np.mean(valid_returns))
        equity_curve[day] = equity
        benchmark_curve[day] = benchmark

        if day in rebalance_days and i + 2 < len(sessions):
            row = scores.loc[day]
            holdings = select_holdings(row, current, params)
            vols = None
            if params.weighting == "inverse_vol" or params.scoring == "vol_adjusted":
                vols = annualized_volatility(frame[risk_pool], params.vol_window).loc[day]
            target = holdings_to_weights(holdings, params.top_n, safe_asset, params.weighting, vols)
            pending = (i + 2, target)

    return {
        "equity": pd.Series(equity_curve),
        "benchmark": pd.Series(benchmark_curve),
        "trades": trades,
        "final_weights": weights,
    }


def score_a_share(snapshot: pd.DataFrame, tech_weight: float = 0.45) -> pd.DataFrame:
    """个股规则打分：价值/流动性/稳定性 + 动量/活跃度，对应 scorer.py 的默认权重。"""
    if not 0.0 <= tech_weight <= 1.0:
        raise ValueError("tech_weight must be between 0 and 1")
    result = snapshot.copy()
    weights = {
        "value": (1.0 - tech_weight) * 0.50,
        "liquidity": (1.0 - tech_weight) * 0.25,
        "stability": (1.0 - tech_weight) * 0.25,
        "momentum": tech_weight * 0.55,
        "activity": tech_weight * 0.45,
    }
    total = pd.Series(0.0, index=result.index, dtype=float)
    for factor, weight in weights.items():
        column = f"factor_{factor}_score"
        values = result[column] if column in result.columns else pd.Series(50.0, index=result.index)
        total = total + pd.to_numeric(values, errors="coerce").fillna(50.0) * weight
    result["screen_score"] = total.clip(0.0, 100.0)
    return result.sort_values("screen_score", ascending=False)


def make_demo_closes() -> pd.DataFrame:
    """合成沪市 ETF 前复权风格价格，便于零配置演示。"""
    rng = np.random.default_rng(7)
    sessions = pd.bdate_range("2024-01-02", periods=400)
    codes = ["510300", "510500", "159915", "518880", "511880"]
    drifts = [0.00035, 0.00020, -0.00010, 0.00025, 0.00002]
    vols = [0.011, 0.015, 0.022, 0.008, 0.0005]
    data = {
        code: np.exp(np.cumsum(rng.normal(drift, vol, len(sessions))))
        for code, drift, vol in zip(codes, drifts, vols)
    }
    return pd.DataFrame(data, index=sessions)


def make_demo_snapshot() -> pd.DataFrame:
    """合成个股因子快照，仅用于演示 score_a_share。"""
    return pd.DataFrame(
        {
            "code": ["600519", "601318", "510300"],
            "factor_value_score": [70.0, 82.0, 55.0],
            "factor_liquidity_score": [88.0, 85.0, 90.0],
            "factor_stability_score": [80.0, 66.0, 78.0],
            "factor_momentum_score": [60.0, 45.0, 72.0],
            "factor_activity_score": [65.0, 50.0, 58.0],
        }
    )


def _akshare_worker(conn, func_name: str, kwargs: dict) -> None:
    try:
        import akshare as ak

        frame = getattr(ak, func_name)(**kwargs)
        conn.send(("ok", frame))
    except Exception as exc:
        try:
            conn.send(("err", f"{type(exc).__name__}: {exc}"))
        except Exception:
            pass
    finally:
        conn.close()


def _akshare_call(func_name: str, timeout: float = 20.0, **kwargs):
    """在独立进程里调用 akshare，超时强杀，避免网络卡死整个脚本。"""
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    parent_conn, child_conn = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_akshare_worker, args=(child_conn, func_name, kwargs))
    process.start()
    child_conn.close()
    payload = None
    try:
        if parent_conn.poll(timeout):
            payload = parent_conn.recv()
    finally:
        parent_conn.close()
        process.join(1.0)
        if process.is_alive():
            process.terminate()
            process.join(1.0)
    if payload is None:
        raise TimeoutError(f"akshare.{func_name} timed out after {timeout}s")
    status, value = payload
    if status != "ok":
        raise RuntimeError(value)
    return value


def fetch_shanghai_stock_universe(limit: int) -> List[Tuple[str, str]]:
    """免费获取当前上市的 60 开头沪市股票；AkShare 优先（不含退市），Baostock 兜底。"""
    codes: Dict[str, str] = {}
    try:
        frame = _akshare_call("stock_info_a_code_name", 40.0)
        for code, name in zip(frame["code"], frame["name"]):
            text = str(code).strip()
            if len(text) == 6 and text.startswith("60"):
                codes[text] = str(name)
    except Exception as exc:
        print(f"[universe] AkShare 列表失败: {exc}")
    if not codes:
        try:
            from data_provider.baostock_fetcher import BaostockFetcher

            frame = BaostockFetcher().get_stock_list()
            if frame is not None and not frame.empty:
                for code, name in zip(frame["code"], frame["name"]):
                    text = str(code).strip()
                    if len(text) == 6 and text.startswith("60"):
                        codes[text] = str(name)
        except Exception as exc:
            print(f"[universe] Baostock 列表失败: {exc}")
    return sorted(codes.items())[:limit]


def _etf_rows_from_frame(frame: pd.DataFrame, code_col: str, name_col: str) -> Dict[str, str]:
    codes: Dict[str, str] = {}
    for code, name in zip(frame[code_col], frame[name_col]):
        text = re.sub(r"\D", "", str(code))
        label = str(name)
        if len(text) == 6 and text.startswith(ETF_PREFIXES):
            codes[text] = label
    return codes


def fetch_etf_universe(limit: int) -> List[Tuple[str, str]]:
    """免费获取当前上市 ETF；优先同花顺 ETF 列表，再新浪，最后 fund_name_em。"""
    codes: Dict[str, str] = {}
    try:
        frame = _akshare_call("fund_etf_spot_ths", 20.0)
        codes = _etf_rows_from_frame(frame, "基金代码", "基金名称")
    except Exception as exc:
        print(f"[universe] 同花顺 ETF 列表失败: {exc}")
    if not codes:
        try:
            frame = _akshare_call("fund_etf_category_sina", 20.0, symbol="ETF基金")
            codes = _etf_rows_from_frame(frame, "代码", "名称")
        except Exception as exc:
            print(f"[universe] 新浪 ETF 列表失败: {exc}")
    if not codes:
        try:
            frame = _akshare_call("fund_name_em", 20.0)
            code_col = "基金代码" if "基金代码" in frame.columns else frame.columns[0]
            name_col = "基金简称" if "基金简称" in frame.columns else frame.columns[-1]
            codes = _etf_rows_from_frame(frame, code_col, name_col)
        except Exception as exc:
            print(f"[universe] fund_name_em 列表失败（改用默认池）: {exc}")
            for code in DEFAULT_ETF_POOL:
                codes[code] = code
    return sorted(codes.items())[:limit]


def _read_universe_cache() -> Dict[str, object]:
    try:
        return json.loads(UNIVERSE_CACHE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def load_or_fetch_universe(max_stocks: int, max_etfs: int, refresh: bool = False) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
    """股票/ETF 代码表分侧缓存 12 小时；网络失败时退回旧缓存，避免每次卡在列表接口。"""
    cache = _read_universe_cache()
    now = time.time()
    cached_stocks = [tuple(item) for item in cache.get("stocks", [])]
    cached_etfs = [tuple(item) for item in cache.get("etfs", [])]
    stocks_fresh = (
        not refresh
        and cached_stocks
        and now - float(cache.get("stocks_ts", 0.0)) < UNIVERSE_CACHE_TTL_SECONDS
    )
    etfs_fresh = (
        not refresh
        and cached_etfs
        and now - float(cache.get("etfs_ts", 0.0)) < UNIVERSE_CACHE_TTL_SECONDS
    )
    if max_stocks <= 0:
        stocks = cached_stocks
    else:
        stocks = cached_stocks if stocks_fresh else fetch_shanghai_stock_universe(10000)
        if not stocks:
            stocks = cached_stocks
    if max_etfs <= 0:
        etfs = cached_etfs
    else:
        etfs = cached_etfs if etfs_fresh else fetch_etf_universe(10000)
        if not etfs:
            etfs = cached_etfs
    payload = {
        "stocks": stocks,
        "stocks_ts": cache.get("stocks_ts", 0.0) if (max_stocks <= 0 or stocks_fresh) else now,
        "etfs": etfs,
        "etfs_ts": cache.get("etfs_ts", 0.0) if (max_etfs <= 0 or etfs_fresh) else now,
    }
    try:
        UNIVERSE_CACHE.parent.mkdir(parents=True, exist_ok=True)
        UNIVERSE_CACHE.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return stocks[:max_stocks], etfs[:max_etfs]


def create_cn_data_manager():
    """构建 A 股专用数据管理器：跳过 yfinance（对 A 股易 429）和未安装的 pytdx。"""
    try:
        import data_provider.akshare_fetcher as akshare_fetcher

        akshare_fetcher._AKSHARE_HISTORY_CALL_TIMEOUT = float(
            os.environ.get("AKSHARE_CALL_TIMEOUT", "12")
        )
    except Exception:
        pass
    from data_provider import DataFetcherManager

    base = DataFetcherManager()
    try:
        fetchers = base._get_fetchers_snapshot()
    except Exception:
        return base
    excluded = {"YfinanceFetcher"}
    if importlib.util.find_spec("pytdx") is None:
        excluded.add("PytdxFetcher")
    eligible = [fetcher for fetcher in fetchers if getattr(fetcher, "name", "") not in excluded]
    if not eligible:
        return base
    try:
        return DataFetcherManager(fetchers=eligible)
    except Exception:
        return base


def _close_from_frame(df: pd.DataFrame) -> pd.Series:
    """把 DataFetcherManager 的标准日线帧转成以日期为索引的 close 序列。"""
    frame = df.copy()
    if "date" in frame.columns:
        frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
        frame = frame.dropna(subset=["date"]).set_index("date")
    elif not isinstance(frame.index, pd.DatetimeIndex):
        frame.index = pd.to_datetime(frame.index, errors="coerce")
    if "close" not in frame.columns:
        raise ValueError("daily frame has no close column")
    series = pd.to_numeric(frame["close"], errors="coerce").dropna()
    series.name = "close"
    return series


def fetch_daily_for_codes(
    codes: Sequence[Tuple[str, str]],
    days: int,
    workers: int,
    use_cache: bool,
) -> Tuple[Dict[str, pd.Series], Dict[str, str]]:
    """并发抓取日线；成功缓存 12 小时、失败缓存 1 小时，--refresh 可强制重抓。"""
    try:
        manager = create_cn_data_manager()
    except Exception as exc:
        raise RuntimeError(
            "无法导入 data_provider；请先安装依赖：pip install -r requirements.txt"
        ) from exc

    closes: Dict[str, pd.Series] = {}
    failed: Dict[str, str] = {}

    def fetch_one(item: Tuple[str, str]):
        code = item[0]
        path = CACHE_DIR / f"{code}.csv"
        fail_path = FAIL_CACHE_DIR / f"{code}.fail"
        if use_cache and fail_path.exists() and time.time() - fail_path.stat().st_mtime < FAIL_CACHE_TTL_SECONDS:
            return code, None, "cached-failure"
        if use_cache and path.exists() and time.time() - path.stat().st_mtime < 12 * 3600:
            try:
                cached = pd.read_csv(path, index_col=0, parse_dates=True)
                if "close" in cached.columns and len(cached) >= 30:
                    return code, cached["close"].dropna(), "cache"
            except Exception:
                pass
        try:
            frame, source = manager.get_daily_data(code, days=days)
            series = _close_from_frame(frame)
            if len(series) < 30:
                raise ValueError(f"too few bars: {len(series)}")
            if use_cache:
                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                series.to_csv(path)
                fail_path.unlink(missing_ok=True)
            return code, series, source
        except Exception as exc:
            if use_cache:
                FAIL_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                fail_path.write_text(str(exc), encoding="utf-8")
            return code, None, str(exc)

    total = len(codes)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fetch_one, item) for item in codes]
        done = 0
        for future in as_completed(futures):
            code, series, info = future.result()
            if series is None:
                failed[code] = str(info)
            else:
                closes[code] = series
            done += 1
            if done % 10 == 0 or done == total:
                print(f"[daily] 进度 {done}/{total}", flush=True)
    return closes, failed


def feature_rows(frame: pd.DataFrame, lookback: int) -> pd.DataFrame:
    """从日线算动量/波动，并映射到与 score_a_share 一致的因子分。"""
    rows: List[dict] = []
    for code in frame.columns:
        series = frame[code].dropna()
        if len(series) < lookback + 10:
            continue
        momentum = float(series.iloc[-1] / series.iloc[-1 - lookback] - 1.0)
        returns = series.pct_change().dropna()
        vol = float(returns.tail(20).std(ddof=0) * math.sqrt(TRADING_DAYS_PER_YEAR))
        rows.append(
            {
                "code": code,
                "momentum_pct": round(momentum * 100.0, 2),
                "vol_annual_pct": round(vol * 100.0, 2),
                "factor_momentum_score": float(np.clip(50.0 + momentum * 120.0, 0.0, 100.0)),
                "factor_stability_score": float(np.clip(100.0 - vol * 150.0, 0.0, 100.0)),
                "factor_liquidity_score": 50.0,
                "factor_value_score": 50.0,
                "factor_activity_score": 50.0,
            }
        )
    return pd.DataFrame(rows)


def shortlist_candidates(
    closes: Dict[str, pd.Series],
    names: Dict[str, str],
    top_per_side: int,
    lookback: int,
) -> pd.DataFrame:
    """规则先筛：股票/ETF 各取前 N，再按规则分合并排序。"""
    if not closes:
        return pd.DataFrame()
    frame = prepare_closes(pd.DataFrame(closes))
    features = feature_rows(frame, lookback)
    if features.empty:
        return features
    features["is_etf"] = features["code"].map(lambda code: code.startswith(ETF_PREFIXES))
    features["name"] = features["code"].map(lambda code: names.get(code, code))
    stock_part = features[~features["is_etf"]].copy()
    etf_part = features[features["is_etf"]].copy()
    if not stock_part.empty:
        stock_part = score_a_share(stock_part, tech_weight=0.60).head(top_per_side)
    if not etf_part.empty:
        etf_part = score_a_share(etf_part, tech_weight=0.80).head(top_per_side)
    combined = pd.concat([stock_part, etf_part], ignore_index=True)
    return combined.sort_values("screen_score", ascending=False).reset_index(drop=True)


def long_term_features(frame: pd.DataFrame, window: int = 250) -> pd.DataFrame:
    """长期视角特征：区间收益、年化波动、最大回撤、距高点、长期均线。"""
    rows: List[dict] = []
    for code in frame.columns:
        series = frame[code].dropna()
        if len(series) < 120:
            continue
        span = min(window, len(series) - 1)
        ret = float(series.iloc[-1] / series.iloc[-1 - span] - 1.0)
        returns = series.pct_change().dropna()
        vol = float(returns.tail(min(span, 250)).std(ddof=0) * math.sqrt(TRADING_DAYS_PER_YEAR))
        window_series = series.tail(span + 1)
        max_dd = float((window_series / window_series.cummax() - 1.0).min())
        ma = float(series.tail(min(250, len(series))).mean())
        above_ma = bool(series.iloc[-1] > ma)
        dist_high = float(series.iloc[-1] / window_series.max() - 1.0)
        ret_score = float(np.clip(50.0 + ret * 100.0, 0.0, 100.0))
        vol_score = float(np.clip(100.0 - vol * 150.0, 0.0, 100.0))
        dd_score = float(np.clip(100.0 + max_dd * 150.0, 0.0, 100.0))
        trend_score = 100.0 if above_ma else 30.0
        long_score = 0.35 * ret_score + 0.30 * vol_score + 0.20 * dd_score + 0.15 * trend_score
        rows.append(
            {
                "code": code,
                "ret_long_pct": round(ret * 100.0, 2),
                "vol_annual_pct": round(vol * 100.0, 2),
                "max_drawdown_pct": round(max_dd * 100.0, 2),
                "dist_high_pct": round(dist_high * 100.0, 2),
                "above_ma": above_ma,
                "long_score": round(long_score, 2),
            }
        )
    return pd.DataFrame(rows)


def long_term_shortlist(
    closes: Dict[str, pd.Series],
    names: Dict[str, str],
    top_n: int,
    window: int = 250,
) -> pd.DataFrame:
    """长期稳健筛选：收益、波动、回撤、长期均线，不追短期动量。"""
    if not closes:
        return pd.DataFrame()
    frame = prepare_closes(pd.DataFrame(closes))
    features = long_term_features(frame, window)
    if features.empty:
        return features
    filtered = features[
        (features["ret_long_pct"] > -20.0)
        & (features["vol_annual_pct"] < 60.0)
        & (features["max_drawdown_pct"] > -55.0)
    ].copy()
    if filtered.empty:
        filtered = features.copy()
    filtered["is_etf"] = filtered["code"].map(lambda code: code.startswith(ETF_PREFIXES))
    filtered["name"] = filtered["code"].map(lambda code: names.get(code, code))
    return filtered.sort_values("long_score", ascending=False).head(top_n).reset_index(drop=True)


def heuristic_gain(momentum_pct: float, vol_pct: float) -> Tuple[float, float]:
    """纯规则基线：动量方向 + 波动区间，仅作 skill 研究的输入，不是预测承诺。"""
    center = max(-2.0, min(5.0, momentum_pct * 0.20))
    spread = max(0.8, min(4.0, vol_pct / 3.0))
    return round(center - spread / 2.0, 1), round(center + spread / 2.0, 1)


def summarize_fundamental_context(ctx: object) -> Dict[str, object]:
    """只保留关键基本面字段，避免把整块上下文塞进 prompt。"""
    picked: Dict[str, object] = {}

    def walk(obj: object, path: str = "") -> None:
        if isinstance(obj, dict):
            for key, value in obj.items():
                child = f"{path}.{key}" if path else str(key)
                walk(value, child)
        elif isinstance(obj, list):
            for index, value in enumerate(obj[:5]):
                walk(value, f"{path}[{index}]")
        elif isinstance(obj, (str, int, float, bool)):
            leaf = re.sub(r"\[\d+\]$", "", path).split(".")[-1]
            if leaf in FUNDAMENTAL_KEYS and obj not in ("", None):
                picked[path] = obj

    walk(ctx)
    return picked


def fetch_fundamentals(
    codes: Sequence[str],
    managers: object,
    budget_seconds: float,
) -> Dict[str, object]:
    """只为短名单抓基本面；ETF 多数不支持，直接跳过以免阻塞。"""
    summary: Dict[str, object] = {}
    for code in codes:
        if str(code).startswith(ETF_PREFIXES):
            summary[code] = {"note": "ETF 基本面多数不适用，已跳过"}
            continue
        try:
            ctx = managers.get_fundamental_context(code, budget_seconds=budget_seconds)
            summary[code] = summarize_fundamental_context(ctx)
        except Exception as exc:
            summary[code] = {"error": str(exc)}
    return summary


def build_research_prompt(
    shortlist: pd.DataFrame,
    fundamentals: Dict[str, object],
    as_of: str,
    pick_count: int,
) -> str:
    """把日线规则结果与基本面整理成可交给金融 skill 的研究简报。"""
    lines = [
        "# 次日候选研究任务",
        "",
        f"数据截止交易日：{as_of}。以下是本地免费行情/基本面接口抓取的候选，"
        "请用 `.opencode/skills/china-stock-research-orchestrator` 路由，"
        "并按需要调用 `financial-health`、`business-decomposition-order-quality`、"
        "`industry-competition-moat`、`risk-warning-catalysts`、`jingshui` 方法研究。",
        "",
        "## 硬性要求",
        "- 严格区分「事实 / 解读 / 待验证问题」；接口数据没有公开链接时标注「本地接口」，不要编造来源。",
        f"- 只挑选最可能上涨的前 {pick_count} 个，给出 ID、名称、上涨原因、预估涨幅区间、置信度、主要风险。",
        "- 预估涨幅必须标明是情景假设，不是收益承诺；数据不足时写「待验证」。",
        "- 最后输出一个 JSON 数组，元素字段固定为 id、name、reason、estimated_gain_pct、confidence、risk。",
        "",
        "## 候选数据（规则基线）",
        "",
    ]
    for _, row in shortlist.iterrows():
        code = str(row["code"])
        low, high = heuristic_gain(float(row["momentum_pct"]), float(row["vol_annual_pct"]))
        fund = fundamentals.get(code, {})
        lines.extend(
            [
                f"### {code} {row['name']} ({'ETF' if row['is_etf'] else '沪市A股'})",
                f"- 规则分: {float(row['screen_score']):.1f}",
                f"- 动量(60日): {float(row['momentum_pct']):+.2f}% | 年化波动: {float(row['vol_annual_pct']):.2f}%",
                f"- 规则涨幅基线: {low:+.1f}% ~ {high:+.1f}%（仅为研究输入）",
                f"- 基本面: {json.dumps(fund, ensure_ascii=False, default=str)[:1500]}",
                "",
            ]
        )
    return "\n".join(lines)


def build_long_term_prompt(
    shortlist: pd.DataFrame,
    fundamentals: Dict[str, object],
    as_of: str,
    pick_count: int,
) -> str:
    """长期持有研究简报：只用 jingshui 技能，不追短线动量。"""
    lines = [
        "# A 股长期持有候选研究任务（熊市防守）",
        "",
        f"数据截止交易日：{as_of}。当前 A 股处于熊市环境，目标是筛选适合**长期持有（1–3 年）**的标的，"
        "不是次日短线。",
        "只使用 `.opencode/skills/jingshui`：先读 `SKILL.md`、`references/选股操作手册.md`、"
        "`references/财报分析框架.md`；**不要使用 `china-stock-research-orchestrator` 或其他技能**。",
        "",
        "## 方法要求",
        "- 按静水体系：优先考虑「长线股权红利」（银行/公用事业/高股息）与「被错杀的优质成长蓝筹（戴维斯双击）」；"
        "成长股再套用 40% 闸门、财报六判别、定性 10 问、比较矩阵。",
        "- 静水「5 不买」中的“股价创一年新高”是短线成长筛选条件，熊市长期持有不应机械套用，请说明取舍。",
        "- 严格区分「事实 / 解读 / 待验证问题」；本地接口数据标注「本地接口」，没有公开链接不要编造来源。",
        f"- 只推荐最值得长期跟踪的前 {pick_count} 个：ID、名称、长期逻辑、关键财务/估值/分红、主要风险、"
        "建议仓位（10 份规则）、置信度。",
        "- 明确这是学习研究，不构成投资建议，不给具体买卖指令。",
        "- 最后输出 JSON 数组，字段固定为 id、name、horizon、thesis、key_metrics、risks、"
        "position_plan、confidence。",
        "",
        "## 候选数据（长期稳健规则基线）",
        "",
    ]
    for _, row in shortlist.iterrows():
        code = str(row["code"])
        fund = fundamentals.get(code, {})
        lines.extend(
            [
                f"### {code} {row['name']} ({'ETF' if row['is_etf'] else '沪市A股'})",
                f"- 长期稳健分: {float(row['long_score']):.1f}",
                f"- 区间收益: {float(row['ret_long_pct']):+.2f}% | 年化波动: {float(row['vol_annual_pct']):.2f}%"
                f" | 最大回撤: {float(row['max_drawdown_pct']):.2f}% | 距区间高点: {float(row['dist_high_pct']):+.2f}%"
                f" | 站上长期均线: {bool(row['above_ma'])}",
                f"- 基本面: {json.dumps(fund, ensure_ascii=False, default=str)[:2000]}",
                "",
            ]
        )
    return "\n".join(lines)


def extract_cli_text(raw: str) -> str:
    """兼容 opencode --format json 的 JSONL / 数组输出，失败时回退原文。"""
    text = (raw or "").strip()
    if not text:
        return ""
    decoder = json.JSONDecoder()
    parts: List[str] = []
    index = 0
    parsed = False
    while index < len(text):
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            break
        try:
            event, next_index = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            break
        if next_index <= index:
            break
        index = next_index
        parsed = True
        events = event if isinstance(event, list) else [event]
        for item in events:
            if not isinstance(item, dict):
                continue
            if str(item.get("type", "")).lower() != "text":
                continue
            value = item.get("text")
            if value is None and isinstance(item.get("part"), dict):
                value = item["part"].get("text")
            if value:
                parts.append(str(value))
    if not parsed or not parts:
        return text
    return "\n".join(parts)


def run_skill_research(prompt: str, timeout: int, model: Optional[str] = None) -> str:
    """调用本机 opencode CLI（与 src/llm/local_cli_backend.py 的 preset 一致）。"""
    configured = os.environ.get("OPENCODE_BIN", "opencode")
    executable = shutil.which(configured) or configured
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as handle:
        handle.write(prompt)
        prompt_path = handle.name
    try:
        instruction = (
            "请读取附带的研究简报，按其中指定的金融 skill 完成研究，"
            "只输出最终结论与要求的 JSON 数组。"
        )
        command = [executable, "--pure", "run", "--format", "json"]
        if model:
            command += ["--model", model]
        command += [instruction, "--file", prompt_path]
        completed = subprocess.run(
            command,
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if completed.returncode != 0:
            raise RuntimeError((completed.stderr or completed.stdout or "opencode CLI failed").strip())
        return extract_cli_text(completed.stdout)
    finally:
        try:
            os.unlink(prompt_path)
        except OSError:
            pass


def parse_picks(research: str) -> Optional[List[dict]]:
    """从研究文本里抽取 JSON 数组；失败时返回 None 并保留原文。"""
    blocks = re.findall(r"```(?:json)?\s*(.*?)```", research, flags=re.S)
    candidates = list(blocks) + [research]
    for candidate in candidates:
        match = re.search(r"\[\s*\{.*?\}\s*\]", candidate, flags=re.S)
        if match is None:
            continue
        try:
            value = json.loads(match.group(0))
            if isinstance(value, list) and all(isinstance(item, dict) for item in value):
                return value
        except json.JSONDecodeError:
            continue
    return None


def _configure_provider_logging(verbose: bool) -> None:
    """默认压掉数据源逐条 WARNING，保留本脚本自己的汇总输出。"""
    if verbose:
        return
    for name in ("data_provider", "data_provider.base", "data_provider.akshare_fetcher"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    for name in ("yfinance", "urllib3"):
        logging.getLogger(name).setLevel(logging.ERROR)


def _failure_summary(failed: Dict[str, str]) -> str:
    buckets: Counter = Counter()
    for message in failed.values():
        text = str(message).lower()
        if "cached-failure" in text:
            buckets["缓存失败(1h内跳过)"] += 1
        elif "pytdx" in text:
            buckets["pytdx 未安装"] += 1
        elif "rate" in text or "429" in text or "too many" in text:
            buckets["限流"] += 1
        elif "timeout" in text or "超过" in text or "timed out" in text:
            buckets["超时"] += 1
        elif "退市" in text or "未查询到" in text or "no value" in text or "empty" in text:
            buckets["无数据/退市"] += 1
        else:
            buckets["其它"] += 1
    return "，".join(f"{name} {count}" for name, count in buckets.most_common()) or "无"


def run_full_pipeline(args: argparse.Namespace) -> None:
    """全市场模式：抓数 -> 规则筛 -> 补基本面 -> skill 研究 -> 次日候选。"""
    _configure_provider_logging(getattr(args, "verbose", False))
    stocks, etfs = load_or_fetch_universe(args.max_stocks, args.max_etfs, args.refresh)
    print(f"[universe] 沪市60股票 {len(stocks)} 只，ETF {len(etfs)} 只")
    universe = stocks + etfs
    if not universe:
        print("[universe] 没有可用标的，退出")
        return

    try:
        closes, failed = fetch_daily_for_codes(universe, args.days, args.workers, not args.refresh)
    except RuntimeError as exc:
        print(f"[daily] {exc}")
        return
    print(f"[daily] 成功 {len(closes)}，失败 {len(failed)}；失败分类: {_failure_summary(failed)}")
    names = dict(stocks)
    names.update(dict(etfs))

    strategy = getattr(args, "strategy", "momentum")
    if strategy == "long-term":
        candidate_limit = getattr(args, "long_term_candidates", 60)
        window = getattr(args, "long_term_window", 250)
        shortlist = long_term_shortlist(closes, names, candidate_limit, window)
        if shortlist.empty:
            print("[long-term] 没有足够长期历史数据的候选，退出")
            return
        print("[long-term] 规则候选（长期稳健）:")
        print(
            shortlist[
                [
                    "code",
                    "name",
                    "is_etf",
                    "ret_long_pct",
                    "vol_annual_pct",
                    "max_drawdown_pct",
                    "dist_high_pct",
                    "long_score",
                ]
            ].to_string(index=False)
        )
        prompt_prefix, report_prefix = "long_term", "long_term"
    else:
        shortlist = shortlist_candidates(closes, names, args.top_per_side, args.lookback)
        if shortlist.empty:
            print("[shortlist] 没有足够历史数据的候选，退出")
            return
        print("[shortlist] 规则候选:")
        print(
            shortlist[["code", "name", "is_etf", "momentum_pct", "vol_annual_pct", "screen_score"]]
            .to_string(index=False)
        )
        prompt_prefix, report_prefix = "research", "next_day"

    from data_provider import DataFetcherManager

    fundamentals = fetch_fundamentals(
        [str(code) for code in shortlist["code"]],
        DataFetcherManager(),
        args.fundamental_budget,
    )
    as_of = max((series.index.max() for series in closes.values()), default=datetime.now()).strftime("%Y-%m-%d")
    if strategy == "long-term":
        prompt = build_long_term_prompt(shortlist, fundamentals, as_of, args.picks)
        print_label = "长期候选（skill 输出，学习研究，不构成投资建议）"
    else:
        prompt = build_research_prompt(shortlist, fundamentals, as_of, args.picks)
        print_label = "次日候选（skill 输出，预估涨幅为情景假设，非投资建议）"

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    prompt_path = REPORT_DIR / f"{prompt_prefix}_prompt_{as_of}.md"
    prompt_path.write_text(prompt, encoding="utf-8")
    print(f"[research] 研究简报: {prompt_path}")

    if args.prompt_only or args.no_research:
        print("[research] 已跳过 opencode CLI 调用")
        return
    try:
        research = run_skill_research(prompt, args.research_timeout, args.model)
    except Exception as exc:
        print(f"[research] opencode CLI 调用失败: {exc}")
        return
    report_path = REPORT_DIR / f"{report_prefix}_picks_{as_of}.md"
    report_path.write_text(research, encoding="utf-8")
    print(f"[research] 研究结果: {report_path}")

    picks = parse_picks(research)
    if picks is None:
        print(research)
        return
    print(print_label)
    for item in picks:
        if strategy == "long-term":
            print(
                f"- {item.get('id', '?')} | {item.get('name', '')} | "
                f"{item.get('confidence', '待验证')} | {item.get('thesis', '')}"
            )
        else:
            print(
                f"- {item.get('id', '?')} | {item.get('name', '')} | "
                f"{item.get('estimated_gain_pct', '待验证')} | {item.get('reason', '')}"
            )


def run_research_only(prompt_path: Path, args: argparse.Namespace) -> None:
    """复用已生成的研究简报，只补跑 opencode CLI 研究并写出次日候选。"""
    prompt = prompt_path.read_text(encoding="utf-8")
    match = re.search(r"(\d{4}-\d{2}-\d{2})", prompt_path.stem)
    as_of = match.group(1) if match else datetime.now().strftime("%Y-%m-%d")
    try:
        research = run_skill_research(prompt, args.research_timeout, args.model)
    except Exception as exc:
        print(f"[research] opencode CLI 调用失败: {exc}")
        return
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    is_long_term = prompt_path.stem.startswith("long_term")
    report_prefix = "long_term" if is_long_term else "next_day"
    report_path = REPORT_DIR / f"{report_prefix}_picks_{as_of}.md"
    report_path.write_text(research, encoding="utf-8")
    print(f"[research] 研究结果: {report_path}")
    picks = parse_picks(research)
    if picks is None:
        print(research)
        return
    if is_long_term:
        print("长期候选（skill 输出，学习研究，不构成投资建议）:")
        for item in picks:
            print(
                f"- {item.get('id', '?')} | {item.get('name', '')} | "
                f"{item.get('confidence', '待验证')} | {item.get('thesis', '')}"
            )
        return
    print("次日候选（skill 输出，预估涨幅为情景假设，非投资建议）:")
    for item in picks:
        print(
            f"- {item.get('id', '?')} | {item.get('name', '')} | "
            f"{item.get('estimated_gain_pct', '待验证')} | {item.get('reason', '')}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="沪市 A 股 / ETF 推荐最小逻辑（学习用途）")
    parser.add_argument("--csv", help="前复权收盘价 CSV：第一列日期，其余每列一个代码")
    parser.add_argument("--demo", action="store_true", help="用合成数据演示（不抓网络）")
    parser.add_argument("--safe-asset", default="511880", help="防守 ETF；传 cash 表示空仓持币")
    parser.add_argument("--top-n", type=int, default=2)
    parser.add_argument("--lookback", type=int, default=60)
    parser.add_argument("--scoring", choices=SCORING_MODES, default="return")
    parser.add_argument("--weighting", choices=WEIGHTING_MODES, default="equal")
    parser.add_argument("--no-backtest", action="store_true")
    parser.add_argument("--max-stocks", type=int, default=1500, help="沪市60股票抓取上限")
    parser.add_argument("--max-etfs", type=int, default=400, help="ETF 抓取上限")
    parser.add_argument("--top-per-side", type=int, default=5, help="股票/ETF 各取多少进入基本面与研究")
    parser.add_argument("--strategy", choices=("momentum", "long-term"), default="momentum", help="选股策略：短线动量或长期持有")
    parser.add_argument("--long-term-candidates", type=int, default=60, help="长期模式进入研究的候选数")
    parser.add_argument("--long-term-window", type=int, default=250, help="长期模式回看交易日数")
    parser.add_argument("--picks", type=int, default=5, help="让 skill 最终给出几个候选")
    parser.add_argument("--days", type=int, default=160, help="每只标的抓取的日线天数")
    parser.add_argument("--workers", type=int, default=6, help="并发抓取线程数（免费源不宜过大）")
    parser.add_argument("--refresh", action="store_true", help="忽略 12 小时本地缓存")
    parser.add_argument("--fundamental-budget", type=float, default=5.0)
    parser.add_argument("--research-timeout", type=int, default=600)
    parser.add_argument("--prompt-only", action="store_true", help="只写研究简报，不调用 opencode CLI")
    parser.add_argument("--no-research", action="store_true", help="只输出规则候选与基本面")
    parser.add_argument("--model", default=os.environ.get("OPENCODE_MODEL"), help="opencode 模型，如 opencode-go/hy4-flash")
    parser.add_argument("--research-prompt", help="复用已有研究简报，只补跑 opencode CLI 研究")
    parser.add_argument("--verbose", action="store_true", help="保留数据源逐条 WARNING 日志")
    args = parser.parse_args()

    if args.research_prompt:
        run_research_only(Path(args.research_prompt), args)
        return

    if not (args.demo or args.csv):
        run_full_pipeline(args)
        return

    safe_asset = None if args.safe_asset.lower() == "cash" else args.safe_asset
    params = Params(
        lookback=args.lookback,
        top_n=args.top_n,
        scoring=args.scoring,
        weighting=args.weighting,
    )
    closes = make_demo_closes() if args.demo else pd.read_csv(
        args.csv, index_col=0, parse_dates=True
    )

    signal = latest_signal(closes, params, safe_asset=safe_asset)
    print(f"数据截止: {signal['date'].date()}")
    print("动量得分:")
    print(signal["scores"].round(4).to_string())
    print("目标持仓:", signal["weights"])

    if not args.no_backtest:
        result = run_backtest(closes, params, safe_asset=safe_asset)
        equity = result["equity"]
        benchmark = result["benchmark"]
        print(f"回测区间: {equity.index[0].date()} -> {equity.index[-1].date()}")
        print(f"策略累计: {equity.iloc[-1] - 1:.2%} | 等权基准: {benchmark.iloc[-1] - 1:.2%}")
        print(f"调仓次数: {len(result['trades'])}")

    print("个股规则打分（合成快照）:")
    print(score_a_share(make_demo_snapshot())[["code", "screen_score"]].to_string(index=False))


if __name__ == "__main__":
    exit_code = 0
    try:
        main()
    except Exception:
        import traceback

        traceback.print_exc()
        exit_code = 1
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(exit_code)
