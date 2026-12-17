#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
盘后选股计划脚本 (Task A)
运行时间：每个交易日 16:00 北京时间 (UTC 08:00)
功能：全市场过滤 + 经典量价/均线/资金因子筛选 3~5 只次日关注标的
输出：data/plan.json
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
import pytz
from tenacity import retry, stop_after_attempt, wait_exponential

# 项目根目录
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

# 北京时区
BJ = pytz.timezone("Asia/Shanghai")

# 资金参数
TOTAL_CAPITAL = 100_000.0
MAX_POSITION_PCT = 0.30          # 单票最大仓位建议 30%
MIN_AVG_AMOUNT = 80_000_000     # 日均成交额下限 8000万（流动性过滤）
LOOKBACK_DAYS = 60


def now_bj() -> datetime:
    return datetime.now(BJ)


def log(msg: str) -> None:
    print(f"[{now_bj().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
def safe_ak_call(func, *args, **kwargs):
    """带重试的 akshare 调用，防止偶发网络问题"""
    time.sleep(0.8)  # 简单限流
    return func(*args, **kwargs)


def is_trading_day(dt: Optional[datetime] = None) -> bool:
    """粗略判断是否为交易日（周一到周五，不考虑节假日）"""
    dt = dt or now_bj()
    return dt.weekday() < 5


def get_all_a_share_codes() -> pd.DataFrame:
    """获取全A股列表（剔除 ST、退市风险、北交所等）"""
    import akshare as ak

    log("获取全A股代码列表...")
    try:
        # 沪深京 A 股实时行情（含名称、市值等）
        df = safe_ak_call(ak.stock_zh_a_spot_em)
        if df is None or df.empty:
            raise RuntimeError("stock_zh_a_spot_em 返回空")

        # 标准化列名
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

        # 过滤
        df = df[df["code"].astype(str).str.match(r"^(00|30|60|68)")]  # 主板+创业板+科创
        df = df[~df["name"].astype(str).str.contains(r"ST|退|N|C", case=False, na=False)]
        df = df[df["price"] > 1.0]  # 剔除超低价
        df = df[df["amount"] > MIN_AVG_AMOUNT * 0.5]  # 当日成交额粗滤

        log(f"初步过滤后剩余 {len(df)} 只股票")
        return df[["code", "name", "price", "pct_chg", "amount", "turnover", "pe", "total_mv", "circ_mv"]].copy()
    except Exception as e:
        log(f"获取全市场列表失败: {e}")
        traceback.print_exc()
        return pd.DataFrame()


def get_hist_daily(code: str, days: int = LOOKBACK_DAYS) -> Optional[pd.DataFrame]:
    """获取个股近 N 日日线（前复权）"""
    import akshare as ak

    try:
        # 股票代码格式：sh600000 / sz000001
        if code.startswith(("6", "9")):
            symbol = f"sh{code}"
        else:
            symbol = f"sz{code}"

        end = now_bj().strftime("%Y%m%d")
        start = (now_bj() - timedelta(days=days + 30)).strftime("%Y%m%d")

        df = safe_ak_call(
            ak.stock_zh_a_hist,
            symbol=code,
            period="daily",
            start_date=start,
            end_date=end,
            adjust="qfq",
        )
        if df is None or df.empty or len(df) < 30:
            return None

        df = df.rename(columns={
            "日期": "date",
            "开盘": "open",
            "收盘": "close",
            "最高": "high",
            "最低": "low",
            "成交量": "volume",
            "成交额": "amount",
            "振幅": "amplitude",
            "涨跌幅": "pct_chg",
            "涨跌额": "change",
            "换手率": "turnover",
        })
        df["date"] = pd.to_datetime(df["date"])
        df = df.sort_values("date").reset_index(drop=True)
        return df.tail(days)
    except Exception:
        return None


def calc_factors(hist: pd.DataFrame) -> Dict[str, float]:
    """计算经典技术因子"""
    if hist is None or len(hist) < 30:
        return {}

    close = hist["close"]
    high = hist["high"]
    low = hist["low"]
    volume = hist["volume"]
    amount = hist["amount"]

    # 均线
    ma5 = close.rolling(5).mean().iloc[-1]
    ma10 = close.rolling(10).mean().iloc[-1]
    ma20 = close.rolling(20).mean().iloc[-1]
    ma60 = close.rolling(60).mean().iloc[-1] if len(close) >= 60 else ma20

    # 量比（近5日均量 / 近20日均量）
    vol_ma5 = volume.rolling(5).mean().iloc[-1]
    vol_ma20 = volume.rolling(20).mean().iloc[-1]
    vol_ratio = float(vol_ma5 / vol_ma20) if vol_ma20 > 0 else 1.0

    # 近5日涨幅
    ret_5d = float((close.iloc[-1] / close.iloc[-6] - 1) * 100) if len(close) >= 6 else 0.0

    # 突破：今日收盘创近20日新高
    high_20 = high.rolling(20).max().iloc[-2] if len(high) >= 21 else high.max()
    breakout = 1.0 if close.iloc[-1] > high_20 else 0.0

    # 多头排列
    bullish = 1.0 if (ma5 > ma10 > ma20 and close.iloc[-1] > ma5) else 0.0

    # 近5日平均成交额
    avg_amount_5 = float(amount.tail(5).mean())

    # 资金净流入粗略代理：涨幅 * 成交额加权
    money_flow_proxy = float((close.pct_change().tail(5) * amount.tail(5)).sum())

    # 综合评分（0~100）
    score = 0.0
    score += min(vol_ratio * 15, 25)          # 量能
    score += 20 if bullish else 0
    score += 20 if breakout else 0
    score += min(max(ret_5d, 0) * 2, 15)      # 近期动量
    score += min(money_flow_proxy / 1e8 * 5, 15)
    if avg_amount_5 > MIN_AVG_AMOUNT:
        score += 5

    return {
        "ma5": float(ma5),
        "ma10": float(ma10),
        "ma20": float(ma20),
        "vol_ratio": round(vol_ratio, 2),
        "ret_5d": round(ret_5d, 2),
        "breakout": breakout,
        "bullish": bullish,
        "avg_amount_5": avg_amount_5,
        "money_flow_proxy": money_flow_proxy,
        "score": round(score, 1),
        "last_close": float(close.iloc[-1]),
        "last_high": float(high.iloc[-1]),
        "last_low": float(low.iloc[-1]),
    }


def select_candidates(spot_df: pd.DataFrame, max_n: int = 5) -> List[Dict[str, Any]]:
    """主筛选逻辑"""
    candidates = []
    codes = spot_df["code"].tolist()
    log(f"开始逐只计算因子，共 {len(codes)} 只（可能较慢，请耐心）...")

    for i, code in enumerate(codes):
        if i > 0 and i % 30 == 0:
            log(f"  进度 {i}/{len(codes)}")
            time.sleep(1.5)  # 额外限流

        hist = get_hist_daily(str(code))
        if hist is None:
            continue

        factors = calc_factors(hist)
        if not factors or factors.get("score", 0) < 35:
            continue

        # 流动性硬门槛
        if factors["avg_amount_5"] < MIN_AVG_AMOUNT:
            continue

        # 次新过滤：上市不足 60 个交易日粗略跳过（hist 长度不足）
        if len(hist) < 45:
            continue

        row = spot_df[spot_df["code"] == code].iloc[0]
        name = str(row["name"])
        price = float(row["price"]) if pd.notna(row["price"]) else factors["last_close"]

        # 建议买入区间：现价附近 ±1.5%
        buy_low = round(price * 0.985, 2)
        buy_high = round(price * 1.015, 2)

        # 硬止损：买入中枢下方 5%
        stop_loss = round(price * 0.95, 2)

        # 建议仓位（基于评分）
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
            "code": str(code),
            "name": name,
            "price": price,
            "score": factors["score"],
            "reason": reason,
            "buy_range": [buy_low, buy_high],
            "stop_loss": stop_loss,
            "suggest_position_pct": pos_pct,
            "vol_ratio": factors["vol_ratio"],
            "ret_5d": factors["ret_5d"],
            "avg_amount_5": round(factors["avg_amount_5"] / 1e8, 2),  # 亿
            "factors": factors,
        })

    # 按评分降序，取前 max_n
    candidates = sorted(candidates, key=lambda x: x["score"], reverse=True)[:max_n]
    log(f"最终选出 {len(candidates)} 只候选")
    return candidates


def build_plan(candidates: List[Dict]) -> Dict[str, Any]:
    """组装 plan.json 结构"""
    now = now_bj()
    plan = {
        "generated_at": now.isoformat(),
        "trade_date": now.strftime("%Y-%m-%d"),
        "next_focus_date": (now + timedelta(days=1)).strftime("%Y-%m-%d"),
        "capital": TOTAL_CAPITAL,
        "max_single_position_pct": MAX_POSITION_PCT,
        "candidates": candidates,
        "market_note": "数据来源 akshare，仅供学习研究，不构成投资建议",
        "status": "ok" if candidates else "empty",
    }
    return plan


def save_json(data: Dict, path: Path) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    log(f"已写入 {path}")


def main():
    log("=" * 60)
    log("开始执行【盘后选股计划】任务")
    log("=" * 60)

    if not is_trading_day():
        log("今日非交易日（周末），跳过选股（仍写空计划）")
        plan = {
            "generated_at": now_bj().isoformat(),
            "trade_date": now_bj().strftime("%Y-%m-%d"),
            "candidates": [],
            "status": "non_trading_day",
            "market_note": "非交易日",
        }
        save_json(plan, DATA_DIR / "plan.json")
        return 0

    try:
        spot = get_all_a_share_codes()
        if spot.empty:
            raise RuntimeError("无法获取股票列表")

        # 为了演示/限流，实际生产可全量；这里可限制前 N 只高流动性
        # 按成交额排序取前 400 只做深度计算（避免 Actions 超时）
        spot = spot.sort_values("amount", ascending=False).head(400)
        log(f"深度计算候选池：{len(spot)} 只")

        candidates = select_candidates(spot, max_n=5)
        plan = build_plan(candidates)
        save_json(plan, DATA_DIR / "plan.json")

        # 同时写一份简要日志
        summary = {
            "time": now_bj().isoformat(),
            "count": len(candidates),
            "codes": [c["code"] for c in candidates],
        }
        save_json(summary, DATA_DIR / "last_after_market.json")
        log("盘后选股任务完成")
        return 0
    except Exception as e:
        log(f"任务异常: {e}")
        traceback.print_exc()
        # 写失败状态，避免前端空白
        fail_plan = {
            "generated_at": now_bj().isoformat(),
            "candidates": [],
            "status": "error",
            "error": str(e),
        }
        save_json(fail_plan, DATA_DIR / "plan.json")
        return 1


if __name__ == "__main__":
    sys.exit(main())
