#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
盘后选股计划脚本 (Task A)
功能：全市场过滤（东财优先，限流自动切新浪 stock_zh_a_spot_sina 兜底）
      + 8 策略打分与综合评分（放量突破 / 缩量回踩 / 超跌反转 / 趋势质量 / 资金热度 / 均衡多因子 / 低波质量 / 双低选股）
      + 按综合分降序、达标才进计划（不强求每个策略硬凑一只）
      + 输出各策略独立选股分组 strategy_groups（每策略最多保留前 20 只，空则 []）
      + 重点候选近 7 天公告高危排雷（命中默认剔除，输出横框摘要）
输出：data/plan.json、data/last_after_market.json
"""

from __future__ import annotations

import json
import re
import sys
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import pytz
from tenacity import retry, retry_if_not_exception_type, stop_after_attempt, wait_exponential

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

BJ = pytz.timezone("Asia/Shanghai")

TOTAL_CAPITAL = 100_000.0
MAX_POSITION_PCT = 0.30
MIN_AVG_AMOUNT = 80_000_000
LOOKBACK_DAYS = 60
CANDIDATE_POOL_LIMIT = 200
STRATEGY_GROUP_MAX_ITEMS = 20

MIN_COMPOSITE_SCORE = 62.0
FALLBACK_COMPOSITE_SCORE = 57.0
STRONG_STRATEGY_THRESHOLD = 65.0
STRATEGY_PICK_THRESHOLD = 65.0

ANNOUNCEMENT_CHECK_LIMIT = 20
ANNOUNCEMENT_LOOKBACK_DAYS = 7
REJECT_ON_HIGH_RISK = True

HIGH_RISK_KEYWORDS = [
    "减持", "立案", "退市", "*ST", "ST",
    "暂停上市", "风险警示", "留置", "冻结", "违规",
]
WATCH_KEYWORDS = ["问询", "监管函", "业绩预亏", "业绩下滑"]

ENABLED_STRATEGIES = [
    "breakout",
    "pullback",
    "oversold",
    "trend_quality",
    "money_flow",
    "balanced_multi",
    "low_vol_quality",
    "double_low",
]

STRATEGY_LABELS = {
    "breakout": "放量突破",
    "pullback": "缩量回踩",
    "oversold": "超跌反转",
    "trend_quality": "趋势质量",
    "money_flow": "资金热度",
    "balanced_multi": "均衡多因子",
    "low_vol_quality": "低波质量",
    "double_low": "双低选股",
}

_HIST_ERR_LOGGED = 0


def now_bj() -> datetime:
    return datetime.now(BJ)


def log(msg: str) -> None:
    print(f"[{now_bj().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def _is_rate_limit_error(exc: BaseException) -> bool:
    err_str = f"{type(exc).__name__}: {exc}"
    keywords = ("Push2RateLimitError", "RemoteDisconnected", "Connection aborted", "限流")
    return any(k in err_str for k in keywords)


@retry(
    stop=stop_after_attempt(2),
    wait=wait_exponential(multiplier=1.5, min=2, max=8),
    retry=retry_if_not_exception_type((ValueError, AttributeError)),
    reraise=True,
)
def safe_ak_call(func, *args, **kwargs):
    time.sleep(0.5)
    return func(*args, **kwargs)


def is_trading_day(dt: Optional[datetime] = None) -> bool:
    dt = dt or now_bj()
    return dt.weekday() < 5


def _clean_code(raw_code: Any) -> str:
    s = str(raw_code).strip().lower()
    s = re.sub(r"^(sh|sz|bj)", "", s)
    return s.zfill(6) if s.isdigit() and len(s) <= 6 else s


def _to_prefix_symbol(code: str) -> str:
    clean = _clean_code(code)
    if clean.startswith(("6", "9", "5")):
        return f"sh{clean}"
    return f"sz{clean}"


def _to_float_series(series: pd.Series, default: float = 0.0) -> pd.Series:
    return pd.to_numeric(series, errors="coerce").fillna(default)


def _to_float(val: Any, default: float = 0.0) -> float:
    try:
        v = float(val)
        return default if (np.isnan(v) or np.isinf(v)) else v
    except Exception:
        return default


def _match_keywords(text: str, keywords: List[str]) -> List[str]:
    upper_text = (text or "").upper()
    hits: List[str] = []
    for kw in keywords:
        if kw.upper() in upper_text:
            hits.append(kw)
    return hits


def check_stock_announcements(code: str, name: str, lookback_days: int = ANNOUNCEMENT_LOOKBACK_DAYS) -> Dict[str, Any]:
    """检查单只股票名称及近 N 天公告高危信号"""
    import akshare as ak

    clean = _clean_code(code)
    high_hits: List[str] = _match_keywords(name, HIGH_RISK_KEYWORDS)
    watch_hits: List[str] = _match_keywords(name, WATCH_KEYWORDS)
    titles_matched: List[str] = []
    cutoff_date = (now_bj() - timedelta(days=lookback_days)).date()

    try:
        fn = getattr(ak, "stock_notice_report", None)
        if callable(fn):
            df = safe_ak_call(fn, symbol=clean)
            if df is not None and not df.empty:
                title_col = next((c for c in ["公告标题", "标题", "公告名称", "title"] if c in df.columns), None)
                date_col = next((c for c in ["公告日期", "日期", "发布时间", "date"] if c in df.columns), None)
                if title_col:
                    sub = df.copy()
                    if date_col:
                        dt_col = pd.to_datetime(sub[date_col], errors="coerce")
                        sub = sub[dt_col.isna() | (dt_col.dt.date >= cutoff_date)]
                    for _, r in sub.head(20).iterrows():
                        title = str(r.get(title_col, "") or "")
                        h = _match_keywords(title, HIGH_RISK_KEYWORDS)
                        w = _match_keywords(title, WATCH_KEYWORDS)
                        if h or w:
                            high_hits.extend(h)
                            watch_hits.extend(w)
                            if title:
                                titles_matched.append(title[:40])
    except Exception:
        pass

    high_hits = sorted(set(high_hits))
    watch_hits = sorted(set(watch_hits))
    is_high_risk = len(high_hits) > 0
    return {
        "code": clean,
        "name": name,
        "high_risk": is_high_risk,
        "auto_buy_allowed": not is_high_risk,
        "high_risk_keywords": high_hits,
        "watch_keywords": watch_hits,
        "matched_titles": titles_matched[:3],
    }


def screen_announcements_for_pool(
    candidates: List[Dict[str, Any]],
    limit: int = ANNOUNCEMENT_CHECK_LIMIT,
    lookback_days: int = ANNOUNCEMENT_LOOKBACK_DAYS,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """对重点候选（最多 limit 只）做近 lookback_days 天公告排雷"""
    to_check = candidates[:limit]
    rest = candidates[limit:]
    checked_count = len(to_check)
    kept: List[Dict[str, Any]] = []
    excluded: List[Dict[str, Any]] = []
    risk_items_desc: List[str] = []

    for item in to_check:
        res = check_stock_announcements(item["code"], item.get("name", ""), lookback_days=lookback_days)
        item["high_risk"] = res["high_risk"]
        item["auto_buy_allowed"] = res["auto_buy_allowed"]
        item["risk_keywords"] = res["high_risk_keywords"]
        item["watch_keywords"] = res["watch_keywords"]

        if res["high_risk"] and REJECT_ON_HIGH_RISK:
            kw_str = "/".join(res["high_risk_keywords"])
            reason_msg = f"命中高危公告/名称信号({kw_str})"
            excluded.append({
                "code": item["code"],
                "name": item.get("name", ""),
                "keywords": res["high_risk_keywords"],
                "reason": reason_msg,
                "candidate": item,
            })
            risk_items_desc.append(f"{item['code']} {item.get('name', '')}({kw_str})")
        else:
            if res["watch_keywords"]:
                item["reason"] = f"{item.get('reason', '')} | 关注:{'/'.join(res['watch_keywords'])}"
            kept.append(item)

    for item in rest:
        item["high_risk"] = False
        item["auto_buy_allowed"] = True
        item["risk_keywords"] = []
        item["watch_keywords"] = []
        kept.append(item)

    high_risk_count = len(excluded)
    if high_risk_count > 0:
        summary_text = (
            f"已对盘后选股计划池内 {checked_count} 只重点候选做近期（近 {lookback_days} 天）公告排雷，"
            f"检出 {high_risk_count} 只高危信号并已剔除禁买：{', '.join(risk_items_desc)}。"
        )
    else:
        summary_text = (
            f"已对盘后选股计划池内 {checked_count} 只重点候选做近期（近 {lookback_days} 天）公告排雷，"
            f"未检出减持 / 立案 / 退市等高风险信号。"
        )

    summary = {
        "checked_count": checked_count,
        "lookback_days": lookback_days,
        "high_risk_count": high_risk_count,
        "excluded_count": len(excluded),
        "excluded_codes": [x["code"] for x in excluded],
        "summary_text": summary_text,
        "checked_at": now_bj().isoformat(),
    }
    return kept, excluded, summary


def _fetch_spot_em() -> pd.DataFrame:
    import akshare as ak

    log("尝试通过【东方财富】获取全市场实时行情...")
    df = safe_ak_call(ak.stock_zh_a_spot_em)
    if df is None or df.empty:
        raise RuntimeError("东方财富 stock_zh_a_spot_em 返回空数据")

    df = df.rename(columns={
        "代码": "code",
        "名称": "name",
        "最新价": "price",
        "涨跌幅": "pct_chg",
        "成交额": "amount",
        "换手率": "turnover",
        "市盈率-动态": "pe",
        "总市值": "total_mv",
        "流通市值": "circ_mv",
    })
    df["code"] = df["code"].map(_clean_code)
    for col in ("price", "pct_chg", "amount", "turnover", "pe", "total_mv", "circ_mv"):
        df[col] = _to_float_series(df[col], 0.0) if col in df.columns else 0.0
    return df


def _fetch_spot_sina() -> pd.DataFrame:
    import akshare as ak

    log("东方财富不可用，自动切换【新浪财经 stock_zh_a_spot_sina】兜底获取沪深A股行情（不含北交所）...")
    df = safe_ak_call(ak.stock_zh_a_spot_sina)
    if df is None or df.empty:
        raise RuntimeError("新浪财经 stock_zh_a_spot_sina 返回空数据")

    df = df.rename(columns={
        "代码": "raw_code",
        "名称": "name",
        "最新价": "price",
        "涨跌幅": "pct_chg",
        "成交额": "amount",
        "换手率": "turnover",
        "市盈率": "pe",
        "总市值": "total_mv",
        "流通市值": "circ_mv",
    })
    df["code"] = df["raw_code"].map(_clean_code)
    for col in ("price", "pct_chg", "amount", "turnover", "pe", "total_mv", "circ_mv"):
        df[col] = _to_float_series(df[col], 0.0) if col in df.columns else 0.0
    return df


def get_all_a_share_codes() -> pd.DataFrame:
    df = pd.DataFrame()
    source_used = "eastmoney"

    try:
        df = _fetch_spot_em()
    except Exception as e:
        log(f"东方财富获取失败（{_is_rate_limit_error(e) and '触发限流/断连' or e}），准备切新浪兜底")
        try:
            df = _fetch_spot_sina()
            source_used = "sina_fallback"
        except Exception as e2:
            log(f"新浪财经兜底也失败: {e2}")
            traceback.print_exc()
            return pd.DataFrame()

    if df is None or df.empty:
        return pd.DataFrame()

    df = df[df["code"].astype(str).str.match(r"^(00|30|60|68)\d{4}$")]
    df = df[~df["name"].astype(str).str.contains(r"ST|退|^N|^C", regex=True, na=False)]
    df = df[df["price"] > 1.0]
    df = df[df["amount"] >= MIN_AVG_AMOUNT * 0.5]

    keep_cols = ["code", "name", "price", "pct_chg", "amount", "turnover", "pe", "total_mv", "circ_mv"]
    result = df[keep_cols].drop_duplicates(subset=["code"]).copy()
    result.attrs["source"] = source_used
    log(f"行情来源: {source_used} | 初步过滤后剩余 {len(result)} 只股票")
    return result


def _fetch_hist_em(code: str, start: str, end: str) -> Optional[pd.DataFrame]:
    import akshare as ak

    df = safe_ak_call(
        ak.stock_zh_a_hist_em,
        symbol=code,
        period="daily",
        start_date=start,
        end_date=end,
        adjust="qfq",
    )
    if df is None or df.empty:
        return None
    df = df.rename(columns={
        "日期": "date", "开盘": "open", "收盘": "close",
        "最高": "high", "最低": "low", "成交量": "volume", "成交额": "amount",
    })
    return df


def _fetch_hist_sina(code: str, start: str, end: str) -> Optional[pd.DataFrame]:
    import akshare as ak

    prefix_sym = _to_prefix_symbol(code)
    df = safe_ak_call(ak.stock_zh_a_hist_sina, symbol=prefix_sym)
    if df is None or df.empty:
        return None
    df = df.reset_index()
    date_col = "date" if "date" in df.columns else df.columns[0]
    df = df.rename(columns={
        date_col: "date", "open": "open", "close": "close",
        "high": "high", "low": "low", "volume": "volume", "amount": "amount",
    })
    if "date" in df.columns:
        dt_series = pd.to_datetime(df["date"], errors="coerce")
        start_dt = pd.to_datetime(start, format="%Y%m%d", errors="coerce")
        end_dt = pd.to_datetime(end, format="%Y%m%d", errors="coerce")
        mask = pd.Series(True, index=df.index)
        if pd.notna(start_dt):
            mask &= dt_series >= start_dt
        if pd.notna(end_dt):
            mask &= dt_series <= end_dt
        df = df[mask].copy()
    return df


def get_hist_daily(code: str, days: int = LOOKBACK_DAYS, prefer_sina: bool = False) -> Optional[pd.DataFrame]:
    global _HIST_ERR_LOGGED

    clean = _clean_code(code)
    end = now_bj().strftime("%Y%m%d")
    start = (now_bj() - timedelta(days=days * 2 + 30)).strftime("%Y%m%d")

    df: Optional[pd.DataFrame] = None
    if prefer_sina:
        try:
            df = _fetch_hist_sina(clean, start, end)
        except Exception as e_sina:
            if _HIST_ERR_LOGGED < 3:
                _HIST_ERR_LOGGED += 1
                log(f"  [调试] {clean} 新浪日线异常: {e_sina}")
            try:
                df = _fetch_hist_em(clean, start, end)
            except Exception:
                return None
    else:
        try:
            df = _fetch_hist_em(clean, start, end)
        except Exception:
            try:
                df = _fetch_hist_sina(clean, start, end)
            except Exception as e_sina2:
                if _HIST_ERR_LOGGED < 3:
                    _HIST_ERR_LOGGED += 1
                    log(f"  [调试] {clean} 新浪日线兜底异常: {e_sina2}")
                return None

    if df is None or df.empty or len(df) < 30:
        return None

    for col in ("open", "close", "high", "low", "volume"):
        if col not in df.columns:
            return None
        df[col] = _to_float_series(df[col], 0.0)

    if "amount" not in df.columns:
        df["amount"] = df["close"] * df["volume"]
    else:
        df["amount"] = _to_float_series(df["amount"], 0.0)

    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").reset_index(drop=True)
    return df.tail(days)


def _score_breakout(close: pd.Series, high: pd.Series, volume: pd.Series, amount: pd.Series,
                    ma5: float, ma10: float, ma20: float, vol_ratio: float, ret_5d: float) -> Tuple[float, List[str]]:
    high_20 = float(high.rolling(20).max().iloc[-2]) if len(high) >= 21 else float(high.max())
    last_close = float(close.iloc[-1])
    breakout = last_close > high_20
    bullish = (ma5 > ma10 > ma20) and (last_close > ma5)
    avg_amt_5 = float(amount.tail(5).mean())
    money_flow_5 = float((close.pct_change().fillna(0.0).tail(5) * amount.tail(5)).sum())

    s = 0.0
    tags: List[str] = []
    if bullish:
        s += 25.0
        tags.append("均线多头")
    if breakout:
        s += 25.0
        tags.append("放量突破20日高")
    s += min(max(vol_ratio, 0.0) * 14.0, 22.0)
    if vol_ratio >= 1.3:
        tags.append(f"量比{vol_ratio:.2f}")
    if ret_5d > 0:
        s += min(ret_5d * 1.5, 13.0)
    if money_flow_5 > 0:
        s += min(money_flow_5 / 1e8 * 4.0, 10.0)
    if avg_amt_5 >= MIN_AVG_AMOUNT:
        s += 5.0
    return round(min(s, 100.0), 1), tags


def _score_pullback(close: pd.Series, low: pd.Series, volume: pd.Series,
                    ma10: float, ma20: float) -> Tuple[float, List[str]]:
    last_close = float(close.iloc[-1])
    ret_20d = float((last_close / close.iloc[-21] - 1.0) * 100.0) if len(close) >= 21 and close.iloc[-21] > 0 else 0.0
    ret_5d = float((last_close / close.iloc[-6] - 1.0) * 100.0) if len(close) >= 6 and close.iloc[-6] > 0 else 0.0
    vol_ma3 = float(volume.tail(3).mean())
    vol_ma20 = float(volume.rolling(20).mean().iloc[-1])
    shrink_ratio = (vol_ma3 / vol_ma20) if vol_ma20 > 0 else 1.0

    near_ma20 = abs(last_close / ma20 - 1.0) <= 0.04 if ma20 > 0 else False
    above_ma20 = last_close >= ma20 * 0.98 if ma20 > 0 else False
    is_pullback = (-8.0 <= ret_5d <= 1.5) and (ret_20d > 2.0)
    rebound_candle = last_close >= float(low.iloc[-1]) * 1.015

    s = 0.0
    tags: List[str] = []
    if ret_20d > 3.0:
        s += min(ret_20d * 1.5, 25.0)
        tags.append(f"20日涨{ret_20d:.1f}%")
    if shrink_ratio <= 0.85:
        s += min((1.0 - shrink_ratio) * 60.0, 30.0)
        tags.append(f"缩量比{shrink_ratio:.2f}")
    if above_ma20:
        s += 15.0
        tags.append("守稳MA20")
    if near_ma20:
        s += 15.0
        tags.append("回踩均线")
    if is_pullback:
        s += 10.0
        tags.append("顺势回踩")
    if rebound_candle:
        s += 5.0
    return round(min(s, 100.0), 1), tags


def _score_oversold(close: pd.Series, high: pd.Series, low: pd.Series, volume: pd.Series) -> Tuple[float, List[str]]:
    """
    改进后：超跌反转
    仅在近5日跌幅 <= -5.0% 或近10日跌幅 <= -10.0% 时判定为急跌超跌，
    并按实际跌得更深的时间窗口展示对应跌幅标签。
    """
    last_close = float(close.iloc[-1])
    last_high = float(high.iloc[-1])
    last_low = float(low.iloc[-1])
    ret_5d = float((last_close / close.iloc[-6] - 1.0) * 100.0) if len(close) >= 6 and close.iloc[-6] > 0 else 0.0
    ret_10d = float((last_close / close.iloc[-11] - 1.0) * 100.0) if len(close) >= 11 and close.iloc[-11] > 0 else 0.0
    high_20 = float(high.rolling(20).max().iloc[-1])
    drawdown_20 = ((last_close / high_20) - 1.0) * 100.0 if high_20 > 0 else 0.0

    vol_ratio = float(volume.tail(2).mean() / volume.rolling(20).mean().iloc[-1]) if volume.rolling(20).mean().iloc[-1] > 0 else 1.0
    lower_shadow = (min(last_close, float(close.iloc[-2])) - last_low) / max(last_high - last_low, 1e-6) if len(close) >= 2 else 0.0
    day_ret = float((last_close / close.iloc[-2] - 1.0) * 100.0) if len(close) >= 2 and close.iloc[-2] > 0 else 0.0

    s = 0.0
    tags: List[str] = []
    has_5d_drop = ret_5d <= -5.0
    has_10d_drop = ret_10d <= -10.0
    has_sharp_drop = has_5d_drop or has_10d_drop

    if has_sharp_drop:
        if has_5d_drop and (not has_10d_drop or abs(ret_5d) >= abs(ret_10d) * 0.8):
            drop_mag = abs(ret_5d)
            tags.append(f"5日跌{ret_5d:.1f}%")
        else:
            drop_mag = abs(ret_10d) * 0.75
            tags.append(f"10日跌{ret_10d:.1f}%")
        s += min(drop_mag * 2.8, 36.0)

    if drawdown_20 <= -12.0 and has_sharp_drop:
        s += min((abs(drawdown_20) - 8.0) * 1.1, 24.0)
        tags.append(f"较20日高回撤{drawdown_20:.1f}%")
    if has_sharp_drop and day_ret > -0.8:
        s += 18.0
        tags.append("止跌企稳")
    if lower_shadow >= 0.50 and has_sharp_drop:
        s += 10.0
        tags.append("下影探底")
    if vol_ratio >= 1.20 and has_sharp_drop:
        s += 10.0
        tags.append("承接放量")
    return round(max(0.0, min(s, 96.0)), 1), tags


def _score_trend_quality(close: pd.Series, ma10: float, ma20: float) -> Tuple[float, List[str]]:
    window_20 = close.tail(20)
    rets_20 = window_20.pct_change().dropna()
    pos_days_ratio = float((rets_20 > 0).mean()) if len(rets_20) > 0 else 0.5
    vol_20 = float(rets_20.std() * np.sqrt(252) * 100.0) if len(rets_20) > 1 else 50.0
    ret_20d = float((close.iloc[-1] / close.iloc[-21] - 1.0) * 100.0) if len(close) >= 21 and close.iloc[-21] > 0 else 0.0

    rolling_max = window_20.cummax()
    max_dd_20 = float(((window_20 / rolling_max) - 1.0).min() * 100.0) if len(window_20) > 0 else 0.0
    above_ma20 = float(close.iloc[-1]) > ma20 and ma10 > ma20

    s = 0.0
    tags: List[str] = []
    if above_ma20:
        s += 22.0
        tags.append("趋势向上")
    if ret_20d > 0:
        s += min(ret_20d * 1.4, 24.0)
        tags.append(f"20日+{ret_20d:.1f}%")
    s += max(0.0, (pos_days_ratio - 0.45) * 45.0)
    if pos_days_ratio >= 0.55:
        tags.append(f"阳线占比{pos_days_ratio * 100:.0f}%")
    if abs(max_dd_20) <= 8.0:
        s += 14.0
        tags.append(f"20日回撤{max_dd_20:.1f}%")
    if vol_20 <= 45.0:
        s += 8.0
    return round(max(0.0, min(s, 95.0)), 1), tags


def _score_money_flow(close: pd.Series, volume: pd.Series, amount: pd.Series, vol_ratio: float) -> Tuple[float, List[str]]:
    avg_amt_5 = float(amount.tail(5).mean())
    pct_5 = close.pct_change().fillna(0.0).tail(5)
    flow_5 = float((pct_5 * amount.tail(5)).sum())
    ret_5d = float((close.iloc[-1] / close.iloc[-6] - 1.0) * 100.0) if len(close) >= 6 and close.iloc[-6] > 0 else 0.0

    s = 0.0
    tags: List[str] = []
    if avg_amt_5 >= MIN_AVG_AMOUNT:
        s += min(avg_amt_5 / 5e8 * 25.0, 30.0)
        tags.append(f"5日均额{avg_amt_5 / 1e8:.1f}亿")
    if flow_5 > 0:
        s += min(flow_5 / 1e8 * 8.0, 35.0)
        tags.append(f"资金代理+{flow_5 / 1e8:.2f}亿")
    s += min(max(vol_ratio, 0.0) * 12.0, 20.0)
    if vol_ratio >= 1.2:
        tags.append(f"量比{vol_ratio:.2f}")
    if 0 < ret_5d <= 18.0:
        s += min(ret_5d * 1.0, 15.0)
    return round(min(s, 100.0), 1), tags


def _score_balanced_multi(close: pd.Series, ma10: float, ma20: float, vol_ratio: float, amount: pd.Series) -> Tuple[float, List[str]]:
    """均衡多因子：适度基础分 + 收紧子项得分，拉开区分度"""
    last_close = float(close.iloc[-1])
    ret_10d = float((last_close / close.iloc[-11] - 1.0) * 100.0) if len(close) >= 11 and close.iloc[-11] > 0 else 0.0
    avg_amt_10 = float(amount.tail(10).mean())
    rets_20 = close.tail(20).pct_change().dropna()
    ann_vol = float(rets_20.std() * np.sqrt(252) * 100.0) if len(rets_20) > 1 else 45.0

    s = 4.0
    tags: List[str] = []

    if ma20 > 0:
        bias_20 = (last_close / ma20 - 1.0) * 100.0
        if -1.0 <= bias_20 <= 12.0:
            trend_pts = 26.0 - abs(bias_20 - 4.0) * 1.5
            s += max(4.0, min(26.0, trend_pts))
            tags.append(f"MA20偏离{bias_20:+.1f}%")
        elif bias_20 > 12.0:
            s += max(2.0, 14.0 - (bias_20 - 12.0) * 0.9)
            tags.append(f"偏离略高{bias_20:+.1f}%")

    vol_dist = abs(vol_ratio - 1.35)
    vol_pts = max(0.0, 22.0 - vol_dist * 15.0)
    s += min(22.0, vol_pts)
    tags.append(f"量比{vol_ratio:.2f}")

    if -5.0 <= ret_10d <= 20.0:
        mom_pts = 18.0 - abs(ret_10d - 6.0) * 1.0
        s += max(0.0, min(18.0, mom_pts))
        tags.append(f"10日{ret_10d:+.1f}%")

    liq_pts = min(7.0, max(0.0, (avg_amt_10 / 1e8 - 1.0) * 1.0))
    vol_calm_pts = max(0.0, min(8.0, (52.0 - ann_vol) * 0.25))
    s += liq_pts + vol_calm_pts
    if avg_amt_10 >= MIN_AVG_AMOUNT:
        tags.append(f"均额{avg_amt_10 / 1e8:.1f}亿")

    return round(max(0.0, min(s, 88.0)), 1), tags


def _score_low_vol_quality(close: pd.Series, ma20: float) -> Tuple[float, List[str]]:
    """低波质量：低基础分 + 波动率与回撤连续计分"""
    window_20 = close.tail(20)
    rets_20 = window_20.pct_change().dropna()
    ann_vol = float(rets_20.std() * np.sqrt(252) * 100.0) if len(rets_20) > 1 else 60.0
    rolling_max = window_20.cummax()
    max_dd_20 = abs(float(((window_20 / rolling_max) - 1.0).min() * 100.0)) if len(window_20) > 0 else 20.0
    pos_ratio = float((rets_20 > 0).mean()) if len(rets_20) > 0 else 0.5
    last_close = float(close.iloc[-1])

    s = 2.0
    tags: List[str] = []

    vol_score = max(0.0, min(32.0, (42.0 - ann_vol) * 1.35))
    s += vol_score
    tags.append(f"波动{ann_vol:.1f}%")

    dd_score = max(0.0, min(28.0, (10.0 - max_dd_20) * 3.4))
    s += dd_score
    tags.append(f"回撤-{max_dd_20:.1f}%")

    if ma20 > 0 and last_close >= ma20:
        s += 14.0
        tags.append("站上MA20")
    elif ma20 > 0 and last_close >= ma20 * 0.97:
        s += 5.0
    pos_score = max(0.0, min(10.0, (pos_ratio - 0.45) * 32.0))
    s += pos_score

    return round(max(0.0, min(s, 88.0)), 1), tags


def _score_double_low(close: pd.Series, high: pd.Series, spot_row: Optional[Dict[str, Any]] = None) -> Tuple[float, List[str]]:
    """双低选股：相对高位适度回撤 + 估值/换手低热度 + 适中价格"""
    spot_row = spot_row or {}
    last_close = float(close.iloc[-1])
    high_60 = float(high.tail(60).max()) if len(high) >= 20 else float(high.max())
    dd_60 = ((last_close / high_60) - 1.0) * 100.0 if high_60 > 0 else 0.0

    pe = _to_float(spot_row.get("pe"), 0.0)
    turnover = _to_float(spot_row.get("turnover"), 0.0)

    s = 6.0
    tags: List[str] = []

    if -35.0 <= dd_60 <= -3.0:
        low_pos_score = max(4.0, 34.0 - abs(dd_60 + 14.0) * 1.4)
        s += low_pos_score
        tags.append(f"60日回撤{dd_60:.1f}%")
    elif dd_60 < -35.0:
        s += max(0.0, 12.0 - (abs(dd_60) - 35.0) * 0.6)
        tags.append(f"深度回撤{dd_60:.1f}%")

    if 0.0 < pe <= 35.0:
        pe_score = max(5.0, 32.0 - pe * 0.75)
        s += pe_score
        tags.append(f"PE {pe:.1f}")
    elif 0.0 < turnover <= 8.0:
        to_score = max(4.0, 28.0 - turnover * 3.0)
        s += to_score
        tags.append(f"换手{turnover:.1f}%")
    else:
        s += 5.0

    if 3.0 <= last_close <= 28.0:
        price_score = max(6.0, 20.0 - abs(last_close - 12.0) * 0.6)
        s += price_score
        tags.append(f"现价{last_close:.2f}")
    elif last_close <= 60.0:
        s += 5.0

    return round(max(0.0, min(s, 92.0)), 1), tags


def calc_factors(hist: pd.DataFrame, spot_row: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    计算 8 大策略单项得分，并合成综合分：
    composite_score = min(100, 0.50 * 最高单项分 + 0.35 * 其余策略均分 + 共振加分)
    """
    if hist is None or len(hist) < 30:
        return {}

    close = hist["close"]
    high = hist["high"]
    low = hist["low"]
    volume = hist["volume"]
    amount = hist["amount"]

    ma5 = float(close.rolling(5).mean().iloc[-1])
    ma10 = float(close.rolling(10).mean().iloc[-1])
    ma20 = float(close.rolling(20).mean().iloc[-1])

    vol_ma5 = float(volume.rolling(5).mean().iloc[-1])
    vol_ma20 = float(volume.rolling(20).mean().iloc[-1])
    vol_ratio = float(vol_ma5 / vol_ma20) if vol_ma20 > 0 else 1.0

    ret_5d = float((close.iloc[-1] / close.iloc[-6] - 1.0) * 100.0) if len(close) >= 6 and close.iloc[-6] > 0 else 0.0
    high_20 = float(high.rolling(20).max().iloc[-2]) if len(high) >= 21 else float(high.max())
    breakout = 1.0 if float(close.iloc[-1]) > high_20 else 0.0
    bullish = 1.0 if (ma5 > ma10 > ma20 and float(close.iloc[-1]) > ma5) else 0.0
    avg_amount_5 = float(amount.tail(5).mean())
    money_flow_proxy = float((close.pct_change().fillna(0.0).tail(5) * amount.tail(5)).sum())

    strategy_scores: Dict[str, float] = {}
    strategy_tags: Dict[str, List[str]] = {}

    if "breakout" in ENABLED_STRATEGIES:
        sc, tg = _score_breakout(close, high, volume, amount, ma5, ma10, ma20, vol_ratio, ret_5d)
        strategy_scores["breakout"] = sc
        strategy_tags["breakout"] = tg
    if "pullback" in ENABLED_STRATEGIES:
        sc, tg = _score_pullback(close, low, volume, ma10, ma20)
        strategy_scores["pullback"] = sc
        strategy_tags["pullback"] = tg
    if "oversold" in ENABLED_STRATEGIES:
        sc, tg = _score_oversold(close, high, low, volume)
        strategy_scores["oversold"] = sc
        strategy_tags["oversold"] = tg
    if "trend_quality" in ENABLED_STRATEGIES:
        sc, tg = _score_trend_quality(close, ma10, ma20)
        strategy_scores["trend_quality"] = sc
        strategy_tags["trend_quality"] = tg
    if "money_flow" in ENABLED_STRATEGIES:
        sc, tg = _score_money_flow(close, volume, amount, vol_ratio)
        strategy_scores["money_flow"] = sc
        strategy_tags["money_flow"] = tg
    if "balanced_multi" in ENABLED_STRATEGIES:
        sc, tg = _score_balanced_multi(close, ma10, ma20, vol_ratio, amount)
        strategy_scores["balanced_multi"] = sc
        strategy_tags["balanced_multi"] = tg
    if "low_vol_quality" in ENABLED_STRATEGIES:
        sc, tg = _score_low_vol_quality(close, ma20)
        strategy_scores["low_vol_quality"] = sc
        strategy_tags["low_vol_quality"] = tg
    if "double_low" in ENABLED_STRATEGIES:
        sc, tg = _score_double_low(close, high, spot_row=spot_row)
        strategy_scores["double_low"] = sc
        strategy_tags["double_low"] = tg

    best_key = max(strategy_scores, key=lambda k: strategy_scores[k]) if strategy_scores else "breakout"
    top_score = float(strategy_scores.get(best_key, 0.0))
    other_list = [float(v) for k, v in strategy_scores.items() if k != best_key]
    other_avg = float(np.mean(other_list)) if other_list else 0.0

    strong_cnt = sum(1 for v in strategy_scores.values() if float(v) >= STRONG_STRATEGY_THRESHOLD)
    resonance_bonus = 10.0 if strong_cnt >= 3 else (5.0 if strong_cnt == 2 else 0.0)
    composite_score = round(min(100.0, 0.50 * top_score + 0.35 * other_avg + resonance_bonus), 1)

    best_label = STRATEGY_LABELS.get(best_key, best_key)
    best_tags = list(strategy_tags.get(best_key, []))
    if resonance_bonus > 0:
        best_tags.append(f"{strong_cnt}策略共振+{int(resonance_bonus)}分")

    return {
        "strategy_key": best_key,
        "strategy_name": best_label,
        "strategy_tags": best_tags,
        "strategy_scores": strategy_scores,
        "strategy_tags_map": strategy_tags,
        "top_strategy_score": round(top_score, 1),
        "other_avg_score": round(other_avg, 1),
        "resonance_count": strong_cnt,
        "resonance_bonus": resonance_bonus,
        "ma5": round(ma5, 2),
        "ma10": round(ma10, 2),
        "ma20": round(ma20, 2),
        "vol_ratio": round(vol_ratio, 2),
        "ret_5d": round(ret_5d, 2),
        "breakout": breakout,
        "bullish": bullish,
        "avg_amount_5": round(avg_amount_5, 2),
        "money_flow_proxy": round(money_flow_proxy, 2),
        "score": composite_score,
        "composite_score": composite_score,
        "last_close": round(float(close.iloc[-1]), 2),
        "last_high": round(float(high.iloc[-1]), 2),
        "last_low": round(float(low.iloc[-1]), 2),
    }


def build_strategy_groups(all_scored: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    改进后：各策略按单项分降序独立筛选；同组内去重，
    单票在非主推策略分组中最多出现 2 次（除非该策略分 >= 72.0），既减刷屏又不漏高分项。
    """
    secondary_appearances: Dict[str, int] = {}
    groups: List[Dict[str, Any]] = []

    for s_key in ENABLED_STRATEGIES:
        s_label = STRATEGY_LABELS.get(s_key, s_key)
        raw_matched: List[Dict[str, Any]] = []

        for item in all_scored:
            fac = item.get("factors") or {}
            scores_map = fac.get("strategy_scores") or {}
            s_score = _to_float(scores_map.get(s_key), 0.0)
            if s_score < STRATEGY_PICK_THRESHOLD:
                continue

            tags_map = fac.get("strategy_tags_map") or {}
            s_tags = tags_map.get(s_key) or []
            s_reason = f"[{s_label}] " + (" + ".join(s_tags[:3]) if s_tags else f"策略分 {s_score:.1f}")

            raw_matched.append({
                "code": str(item.get("code", "")),
                "name": item["name"],
                "price": item["price"],
                "score": item["score"],
                "strategy_score": round(s_score, 1),
                "strategy": s_label,
                "strategy_key": s_key,
                "reason": s_reason,
                "_is_primary": (item.get("strategy_key") == s_key),
            })

        raw_matched.sort(key=lambda x: (_to_float(x.get("strategy_score")), _to_float(x.get("score"))), reverse=True)

        seen_in_group = set()
        final_items: List[Dict[str, Any]] = []
        for entry in raw_matched:
            code = entry["code"]
            if code in seen_in_group:
                continue
            s_score = _to_float(entry.get("strategy_score"))
            if not entry.get("_is_primary"):
                used_cnt = secondary_appearances.get(code, 0)
                if used_cnt >= 2 and s_score < 72.0:
                    continue

            seen_in_group.add(code)
            if not entry.get("_is_primary"):
                secondary_appearances[code] = secondary_appearances.get(code, 0) + 1

            clean_entry = {k: v for k, v in entry.items() if k != "_is_primary"}
            final_items.append(clean_entry)
            if len(final_items) >= STRATEGY_GROUP_MAX_ITEMS:
                break

        groups.append({
            "key": s_key,
            "name": s_label,
            "items": final_items,
        })

    return groups


def select_candidates(
    spot_df: pd.DataFrame,
    max_n: int = 5,
    prefer_sina: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]]]:
    all_scored: List[Dict[str, Any]] = []
    records = spot_df.to_dict("records")
    total = len(records)
    valid_hist_cnt = 0
    log(f"开始逐只计算因子，共 {total} 只（日线优先模式：{'新浪' if prefer_sina else '东财'}）...")

    for idx, row in enumerate(records, start=1):
        if idx > 1 and idx % 25 == 0:
            log(f"  因子计算进度 {idx}/{total}（已拿到 {valid_hist_cnt} 只有效历史线）")
            time.sleep(1.0)

        code = str(row["code"])
        hist = get_hist_daily(code, prefer_sina=prefer_sina)
        if hist is None or len(hist) < 40:
            continue
        valid_hist_cnt += 1

        factors = calc_factors(hist, spot_row=row)
        if not factors or float(factors.get("avg_amount_5", 0.0)) < MIN_AVG_AMOUNT:
            continue

        name = str(row.get("name", ""))
        price = float(row.get("price") or 0.0)
        if price <= 0:
            price = float(factors["last_close"])
        price = round(price, 2)

        buy_low = round(price * 0.985, 2)
        buy_high = round(price * 1.015, 2)
        stop_loss = round(price * 0.95, 2)

        score_val = float(factors["score"])
        pos_pct = round(min(0.15 + max(score_val - FALLBACK_COMPOSITE_SCORE, 0.0) / 100.0 * 0.15, MAX_POSITION_PCT), 3)

        strat_name = str(factors.get("strategy_name", "放量突破"))
        tags = factors.get("strategy_tags", [])
        detail_str = " + ".join(tags[:3]) if tags else "综合因子达标"
        reason = f"[{strat_name}] {detail_str}"

        all_scored.append({
            "code": code,
            "name": name,
            "price": price,
            "score": score_val,
            "strategy": strat_name,
            "strategy_key": factors.get("strategy_key", "breakout"),
            "reason": reason,
            "buy_range": [buy_low, buy_high],
            "stop_loss": stop_loss,
            "suggest_position_pct": pos_pct,
            "vol_ratio": factors["vol_ratio"],
            "ret_5d": factors["ret_5d"],
            "avg_amount_5": round(float(factors["avg_amount_5"]) / 1e8, 2),
            "high_risk": False,
            "auto_buy_allowed": True,
            "factors": factors,
        })

    all_scored.sort(key=lambda x: float(x["score"]), reverse=True)
    strategy_groups = build_strategy_groups(all_scored)

    qualified = [x for x in all_scored if float(x["score"]) >= MIN_COMPOSITE_SCORE]
    threshold_used = MIN_COMPOSITE_SCORE
    if len(qualified) < 2:
        fallback_items = [x for x in all_scored if float(x["score"]) >= FALLBACK_COMPOSITE_SCORE]
        if len(fallback_items) > len(qualified):
            qualified = fallback_items
            threshold_used = FALLBACK_COMPOSITE_SCORE

    log(
        f"有效日线共 {valid_hist_cnt} 只 | 综合分达标 {len(qualified)} 只（阈值 {threshold_used} 分） | 开始重点公告排雷..."
    )

    priority_pool = qualified[:ANNOUNCEMENT_CHECK_LIMIT]
    _, excluded, ann_summary = screen_announcements_for_pool(
        priority_pool,
        limit=ANNOUNCEMENT_CHECK_LIMIT,
        lookback_days=ANNOUNCEMENT_LOOKBACK_DAYS,
    )
    excluded_codes = {x["code"] for x in excluded}

    final_candidates = [c for c in qualified if c["code"] not in excluded_codes][:max_n]

    log(ann_summary["summary_text"])
    return final_candidates, excluded, ann_summary, strategy_groups


def build_plan(
    candidates: List[Dict],
    excluded: List[Dict],
    ann_summary: Dict[str, Any],
    strategy_groups: List[Dict[str, Any]],
    data_source: str,
    threshold_used: float = MIN_COMPOSITE_SCORE,
) -> Dict[str, Any]:
    now = now_bj()
    return {
        "generated_at": now.isoformat(),
        "trade_date": now.strftime("%Y-%m-%d"),
        "next_focus_date": (now + timedelta(days=1)).strftime("%Y-%m-%d"),
        "capital": TOTAL_CAPITAL,
        "max_single_position_pct": MAX_POSITION_PCT,
        "ranking_mode": "composite_score_desc",
        "min_composite_score": threshold_used,
        "data_source": data_source,
        "strategies": [STRATEGY_LABELS.get(k, k) for k in ENABLED_STRATEGIES],
        "strategy_groups": strategy_groups,
        "announcement_check": ann_summary,
        "risk_excluded": excluded,
        "candidates": candidates,
        "market_note": f"数据源 {data_source}（akshare），8策略综合评分 + 公告高危排雷，仅供学习研究，不构成投资建议",
        "status": "ok" if candidates else "empty",
    }


def save_json(data: Dict, path: Path) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    log(f"已写入 {path}")


def has_valid_existing_plan(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
        return isinstance(content, dict) and content.get("status") in ("ok", "empty")
    except Exception:
        return False


def main() -> int:
    log("=" * 60)
    log("开始执行【盘后选股计划】任务")
    log("=" * 60)

    plan_path = DATA_DIR / "plan.json"

    if not is_trading_day():
        log("今日非交易日（周末），跳过选股")
        if not has_valid_existing_plan(plan_path):
            plan = {
                "generated_at": now_bj().isoformat(),
                "trade_date": now_bj().strftime("%Y-%m-%d"),
                "candidates": [],
                "strategy_groups": [],
                "status": "non_trading_day",
                "market_note": "非交易日",
            }
            save_json(plan, plan_path)
        return 0

    try:
        spot = get_all_a_share_codes()
        if spot.empty:
            raise RuntimeError("主备行情源均无法获取股票列表")

        data_source = str(spot.attrs.get("source", "unknown"))
        prefer_sina = data_source == "sina_fallback"
        spot = spot.sort_values("amount", ascending=False).head(CANDIDATE_POOL_LIMIT)
        log(f"深度计算候选池：{len(spot)} 只（数据源：{data_source}）")

        candidates, excluded, ann_summary, strategy_groups = select_candidates(
            spot, max_n=5, prefer_sina=prefer_sina
        )
        qualified_cnt = sum(1 for c in candidates if float(c.get("score", 0)) >= MIN_COMPOSITE_SCORE)
        threshold_used = MIN_COMPOSITE_SCORE if qualified_cnt == len(candidates) and len(candidates) >= 2 else FALLBACK_COMPOSITE_SCORE

        plan = build_plan(
            candidates,
            excluded,
            ann_summary,
            strategy_groups,
            data_source,
            threshold_used=threshold_used,
        )
        save_json(plan, plan_path)

        summary = {
            "time": now_bj().isoformat(),
            "source": data_source,
            "count": len(candidates),
            "codes": [c["code"] for c in candidates],
            "high_risk_excluded_count": len(excluded),
        }
        save_json(summary, DATA_DIR / "last_after_market.json")
        log("盘后选股任务完成")
        return 0
    except Exception as e:
        log(f"任务异常: {e}")
        traceback.print_exc()
        if has_valid_existing_plan(plan_path):
            log("检测到已有有效 plan.json，本次异常不覆盖原有计划，保留历史有效数据")
        else:
            fail_plan = {
                "generated_at": now_bj().isoformat(),
                "candidates": [],
                "strategy_groups": [],
                "status": "error",
                "error": str(e),
            }
            save_json(fail_plan, plan_path)
        return 1


if __name__ == "__main__":
    sys.exit(main())