#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
盘后选股计划脚本 (Task A)
运行时间：每个交易日 16:00 北京时间 (UTC 08:00)
功能：全市场过滤（东财优先，限流自动切新浪 stock_zh_a_spot_sina 兜底）+ 经典量价/均线/资金因子筛选 3~5 只次日关注标的
输出：data/plan.json
"""

from __future__ import annotations

import json
import re
import sys
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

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

# 记录历史日线兜底调试信息，仅打印前几次避免刷屏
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
    """
    备用数据源：新浪财经沪深 A 股实时行情（akshare >= 1.20.46 接口名为 stock_zh_a_spot_sina）
    注：新浪接口不包含北交所标的（43/83/87/920等）。
    """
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
        ak.stock_zh_a_hist,
        symbol=code,
        period="daily",
        start_date=start,
        end_date=end,
        adjust="qfq",
    )
    if df is None or df.empty:
        return None
    df = df.rename(columns={
        "日期": "date",
        "开盘": "open",
        "收盘": "close",
        "最高": "high",
        "最低": "low",
        "成交量": "volume",
        "成交额": "amount",
    })
    return df


def _fetch_hist_sina(code: str, start: str, end: str) -> Optional[pd.DataFrame]:
    """akshare >= 1.20.46 新浪历史日线接口为 stock_zh_a_hist_sina"""
    import akshare as ak

    prefix_sym = _to_prefix_symbol(code)
    df = safe_ak_call(
        ak.stock_zh_a_hist_sina,
        symbol=prefix_sym,
    )
    if df is None or df.empty:
        return None
    df = df.reset_index()
    date_col = "date" if "date" in df.columns else df.columns[0]
    df = df.rename(columns={
        date_col: "date",
        "open": "open",
        "close": "close",
        "high": "high",
        "low": "low",
        "volume": "volume",
        "amount": "amount",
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
    """获取个股近 N 日日线（前复权），支持优先新浪或东财失败自动切新浪兜底"""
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


def calc_factors(hist: pd.DataFrame) -> Dict[str, float]:
    if hist is None or len(hist) < 30:
        return {}

    close = hist["close"]
    high = hist["high"]
    low = hist["low"]
    volume = hist["volume"]
    amount = hist["amount"]

    ma5 = close.rolling(5).mean().iloc[-1]
    ma10 = close.rolling(10).mean().iloc[-1]
    ma20 = close.rolling(20).mean().iloc[-1]

    vol_ma5 = volume.rolling(5).mean().iloc[-1]
    vol_ma20 = volume.rolling(20).mean().iloc[-1]
    vol_ratio = float(vol_ma5 / vol_ma20) if vol_ma20 > 0 else 1.0

    ret_5d = float((close.iloc[-1] / close.iloc[-6] - 1) * 100) if len(close) >= 6 and close.iloc[-6] > 0 else 0.0

    high_20 = high.rolling(20).max().iloc[-2] if len(high) >= 21 else high.max()
    breakout = 1.0 if close.iloc[-1] > high_20 else 0.0

    bullish = 1.0 if (ma5 > ma10 > ma20 and close.iloc[-1] > ma5) else 0.0
    avg_amount_5 = float(amount.tail(5).mean())
    money_flow_proxy = float((close.pct_change().fillna(0).tail(5) * amount.tail(5)).sum())

    score = 0.0
    score += min(vol_ratio * 15, 25)
    score += 20 if bullish else 0
    score += 20 if breakout else 0
    score += min(max(ret_5d, 0) * 2, 15)
    score += min(max(money_flow_proxy, 0) / 1e8 * 5, 15)
    if avg_amount_5 >= MIN_AVG_AMOUNT:
        score += 5

    return {
        "ma5": round(float(ma5), 2),
        "ma10": round(float(ma10), 2),
        "ma20": round(float(ma20), 2),
        "vol_ratio": round(vol_ratio, 2),
        "ret_5d": round(ret_5d, 2),
        "breakout": breakout,
        "bullish": bullish,
        "avg_amount_5": round(avg_amount_5, 2),
        "money_flow_proxy": round(money_flow_proxy, 2),
        "score": round(score, 1),
        "last_close": round(float(close.iloc[-1]), 2),
        "last_high": round(float(high.iloc[-1]), 2),
        "last_low": round(float(low.iloc[-1]), 2),
    }


def select_candidates(spot_df: pd.DataFrame, max_n: int = 5, prefer_sina: bool = False) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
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

        factors = calc_factors(hist)
        if not factors or factors.get("score", 0) < 35:
            continue

        if factors["avg_amount_5"] < MIN_AVG_AMOUNT:
            continue

        name = str(row.get("name", ""))
        price = float(row.get("price") or 0.0)
        if price <= 0:
            price = factors["last_close"]
        price = round(price, 2)

        buy_low = round(price * 0.985, 2)
        buy_high = round(price * 1.015, 2)
        stop_loss = round(price * 0.95, 2)

        pos_pct = min(0.18 + (factors["score"] - 35) / 100 * 0.12, MAX_POSITION_PCT)
        pos_pct = round(pos_pct, 3)

        reason_parts = []
        if factors["bullish"]:
            reason_parts.append("均线多头")
        if factors["breakout"]:
            reason_parts.append("量价突破")
        if factors["vol_ratio"] > 1.3:
            reason_parts.append(f"量比{factors['vol_ratio']}")
        if factors["ret_5d"] > 3:
            reason_parts.append(f"5日涨{factors['ret_5d']}%")
        reason = " + ".join(reason_parts) if reason_parts else "综合评分靠前"

        candidates.append({
            "code": code,
            "name": name,
            "price": price,
            "score": factors["score"],
            "reason": reason,
            "buy_range": [buy_low, buy_high],
            "stop_loss": stop_loss,
            "suggest_position_pct": pos_pct,
            "vol_ratio": factors["vol_ratio"],
            "ret_5d": factors["ret_5d"],
            "avg_amount_5": round(factors["avg_amount_5"] / 1e8, 2),
            "factors": factors,
        })

    candidates = sorted(candidates, key=lambda x: x["score"], reverse=True)[:max_n]
    log(f"有效日线共 {valid_hist_cnt} 只，最终选出 {len(candidates)} 只候选")
    return candidates


def build_plan(candidates: List[Dict], data_source: str) -> Dict[str, Any]:
    now = now_bj()
    return {
        "generated_at": now.isoformat(),
        "trade_date": now.strftime("%Y-%m-%d"),
        "next_focus_date": (now + timedelta(days=1)).strftime("%Y-%m-%d"),
        "capital": TOTAL_CAPITAL,
        "max_single_position_pct": MAX_POSITION_PCT,
        "data_source": data_source,
        "candidates": candidates,
        "market_note": f"数据源 {data_source}（akshare），仅供学习研究，不构成投资建议",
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

        candidates = select_candidates(spot, max_n=5, prefer_sina=prefer_sina)
        plan = build_plan(candidates, data_source)
        save_json(plan, plan_path)

        summary = {
            "time": now_bj().isoformat(),
            "source": data_source,
            "count": len(candidates),
            "codes": [c["code"] for c in candidates],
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
                "status": "error",
                "error": str(e),
            }
            save_json(fail_plan, plan_path)
        return 1


if __name__ == "__main__":
    sys.exit(main())