#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
历史快速回测脚本（可独立本地运行）
逻辑与实盘引擎保持一致：
  盘后选股（简化因子） → 次日开盘买入 → 硬止损 / 移动止盈 / 时间止损
回测区间：过去约 6 个月
输出终端报告：总收益率、最大回撤、交易次数、胜率、盈亏比
"""

from __future__ import annotations

import sys
import time
import traceback
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import pytz

BJ = pytz.timezone("Asia/Shanghai")

# ========== 与实盘一致的参数 ==========
INIT_CAPITAL = 100_000.0
MAX_HOLDINGS = 3
MAX_SINGLE_PCT = 0.35
MAX_LOSS_PER_TRADE_PCT = 0.02
COMMISSION_RATE = 0.0002
STAMP_TAX = 0.0005
HARD_STOP_PCT = -0.05
TRAILING_TRIGGER = 0.08
TRAILING_DRAWDOWN = 0.03
TIME_STOP_DAYS = 3
TIME_STOP_MIN_RETURN = 0.02
MIN_AVG_AMOUNT = 80_000_000
LOOKBACK = 60


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def get_index_daily(symbol: str = "sh000300", days: int = 150) -> pd.DataFrame:
    """沪深300 作为基准"""
    import akshare as ak
    try:
        end = datetime.now().strftime("%Y%m%d")
        start = (datetime.now() - timedelta(days=days + 20)).strftime("%Y%m%d")
        df = ak.stock_zh_index_daily(symbol=symbol)
        df = df.rename(columns={"date": "date", "close": "close"})
        df["date"] = pd.to_datetime(df["date"])
        df = df.sort_values("date").tail(days)
        return df
    except Exception:
        # 备用
        try:
            df = ak.index_zh_a_hist(symbol="000300", period="daily", start_date=start, end_date=end)
            df = df.rename(columns={"日期": "date", "收盘": "close"})
            df["date"] = pd.to_datetime(df["date"])
            return df.sort_values("date")
        except Exception as e:
            log(f"获取指数失败: {e}")
            return pd.DataFrame()


def get_stock_list_sample(n: int = 80) -> List[str]:
    """获取一篮子高流动性股票作为回测宇宙（控制时间）"""
    import akshare as ak
    try:
        df = ak.stock_zh_a_spot_em()
        df = df.rename(columns={"代码": "code", "名称": "name", "成交额": "amount"})
        df = df[df["code"].astype(str).str.match(r"^(00|30|60)")]
        df = df[~df["name"].astype(str).str.contains(r"ST|退", na=False)]
        df = df.sort_values("amount", ascending=False).head(n)
        return df["code"].astype(str).tolist()
    except Exception as e:
        log(f"获取股票列表失败: {e}")
        # 兜底常见大票
        return ["600519", "000858", "601318", "000333", "600036", "601166",
                "000001", "600276", "002415", "300750", "601012", "002594"]


def get_hist(code: str, start: str, end: str) -> Optional[pd.DataFrame]:
    import akshare as ak
    try:
        time.sleep(0.35)
        df = ak.stock_zh_a_hist(symbol=code, period="daily", start_date=start, end_date=end, adjust="qfq")
        if df is None or df.empty or len(df) < 40:
            return None
        df = df.rename(columns={
            "日期": "date", "开盘": "open", "收盘": "close",
            "最高": "high", "最低": "low", "成交量": "volume", "成交额": "amount",
        })
        df["date"] = pd.to_datetime(df["date"])
        df = df.sort_values("date").reset_index(drop=True)
        return df
    except Exception:
        return None


def calc_score(hist: pd.DataFrame, idx: int) -> float:
    """在 idx 位置计算当日选股评分（只用到 idx 及之前数据）"""
    if idx < 30:
        return 0.0
    window = hist.iloc[: idx + 1]
    close = window["close"]
    high = window["high"]
    volume = window["volume"]
    amount = window["amount"]

    ma5 = close.rolling(5).mean().iloc[-1]
    ma10 = close.rolling(10).mean().iloc[-1]
    ma20 = close.rolling(20).mean().iloc[-1]
    vol_ma5 = volume.rolling(5).mean().iloc[-1]
    vol_ma20 = volume.rolling(20).mean().iloc[-1]
    vol_ratio = float(vol_ma5 / vol_ma20) if vol_ma20 > 0 else 1.0
    ret_5d = float((close.iloc[-1] / close.iloc[-6] - 1) * 100) if len(close) >= 6 else 0.0
    high_20 = high.iloc[-21:-1].max() if len(high) >= 21 else high.iloc[:-1].max()
    breakout = 1.0 if close.iloc[-1] > high_20 else 0.0
    bullish = 1.0 if (ma5 > ma10 > ma20 and close.iloc[-1] > ma5) else 0.0
    avg_amt = float(amount.tail(5).mean())

    score = 0.0
    score += min(vol_ratio * 15, 25)
    score += 20 if bullish else 0
    score += 20 if breakout else 0
    score += min(max(ret_5d, 0) * 2, 15)
    if avg_amt > MIN_AVG_AMOUNT:
        score += 10
    return round(score, 1)


def run_backtest(months: int = 6) -> Dict[str, Any]:
    log("=" * 60)
    log(f"开始回测（约 {months} 个月）")
    log("=" * 60)

    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=months * 31)
    start_str = start_dt.strftime("%Y%m%d")
    end_str = end_dt.strftime("%Y%m%d")

    codes = get_stock_list_sample(60)
    log(f"股票宇宙 {len(codes)} 只，拉取历史数据...")

    # 预加载
    hist_map: Dict[str, pd.DataFrame] = {}
    for i, code in enumerate(codes):
        if i % 10 == 0:
            log(f"  加载进度 {i}/{len(codes)}")
        h = get_hist(code, start_str, end_str)
        if h is not None and len(h) > 50:
            hist_map[code] = h
    log(f"成功加载 {len(hist_map)} 只股票历史")

    if not hist_map:
        log("无可用数据，退出")
        return {}

    # 统一交易日历（取交集中最长的）
    all_dates = sorted(set().union(*[set(df["date"]) for df in hist_map.values()]))
    all_dates = [d for d in all_dates if d >= pd.Timestamp(start_dt)]
    log(f"回测交易日数: {len(all_dates)}")

    # 账户状态
    cash = INIT_CAPITAL
    positions: List[Dict] = []
    closed: List[Dict] = []
    equity_curve = []

    for di, dt in enumerate(all_dates):
        date_str = dt.strftime("%Y-%m-%d")

        # ---- 先处理退出 ----
        remain = []
        for pos in positions:
            code = pos["code"]
            h = hist_map.get(code)
            if h is None:
                remain.append(pos)
                continue
            row = h[h["date"] == dt]
            if row.empty:
                remain.append(pos)
                continue
            row = row.iloc[0]
            buy_price = pos["buy_price"]
            stop = pos["stop_loss"]
            high_since = max(pos.get("high_since_entry", buy_price), float(row["high"]))
            pos["high_since_entry"] = high_since

            exit_price = None
            reason = None

            if float(row["low"]) <= stop:
                exit_price = float(row["open"]) if float(row["open"]) <= stop else stop
                reason = "硬止损"
            elif (high_since / buy_price - 1) >= TRAILING_TRIGGER:
                line = high_since * (1 - TRAILING_DRAWDOWN)
                if float(row["low"]) <= line or float(row["close"]) <= line:
                    exit_price = float(row["close"])
                    reason = "移动止盈"
            else:
                entry_dt = pd.Timestamp(pos["entry_date"])
                hold_days = (dt - entry_dt).days
                if hold_days >= TIME_STOP_DAYS:
                    ret = float(row["close"]) / buy_price - 1
                    if ret < TIME_STOP_MIN_RETURN:
                        exit_price = float(row["close"])
                        reason = "时间止损"

            if exit_price is not None:
                amount = exit_price * pos["shares"]
                fee = amount * (COMMISSION_RATE + STAMP_TAX)
                pnl = (exit_price - buy_price) * pos["shares"] - fee - pos.get("entry_fee", 0)
                cash += amount - fee
                closed.append({
                    "code": code,
                    "entry_date": pos["entry_date"],
                    "exit_date": date_str,
                    "pnl": pnl,
                    "reason": reason,
                })
            else:
                remain.append(pos)
        positions = remain

        # ---- 选股 + 次日开盘买（用今日收盘信息选，次日开盘买）----
        # 简化：在 di 日收盘后选股，在 di+1 日开盘买入
        if di + 1 >= len(all_dates):
            # 最后一天只做市值
            pass
        else:
            next_dt = all_dates[di + 1]
            free = MAX_HOLDINGS - len(positions)
            if free > 0:
                scored = []
                for code, h in hist_map.items():
                    if any(p["code"] == code for p in positions):
                        continue
                    idx_list = h.index[h["date"] == dt].tolist()
                    if not idx_list:
                        continue
                    idx = idx_list[0]
                    score = calc_score(h, idx)
                    if score < 40:
                        continue
                    avg_amt = float(h.iloc[max(0, idx - 4): idx + 1]["amount"].mean())
                    if avg_amt < MIN_AVG_AMOUNT:
                        continue
                    scored.append((code, score, h, idx))

                scored = sorted(scored, key=lambda x: x[1], reverse=True)[:free]

                for code, score, h, idx in scored:
                    # 次日开盘
                    next_rows = h[h["date"] == next_dt]
                    if next_rows.empty:
                        continue
                    next_row = next_rows.iloc[0]
                    buy_price = float(next_row["open"])
                    stop_loss = round(buy_price * (1 + HARD_STOP_PCT), 2)

                    equity_now = cash + sum(
                        p["shares"] * float(hist_map[p["code"]][hist_map[p["code"]]["date"] == dt]["close"].iloc[0])
                        if not hist_map[p["code"]][hist_map[p["code"]]["date"] == dt].empty else 0
                        for p in positions
                    )
                    risk_per_share = buy_price - stop_loss
                    if risk_per_share <= 0:
                        continue
                    shares = int((equity_now * MAX_LOSS_PER_TRADE_PCT) / risk_per_share)
                    shares = (shares // 100) * 100
                    max_by_pct = int((equity_now * MAX_SINGLE_PCT) / buy_price / 100) * 100
                    shares = min(shares, max_by_pct)
                    if shares < 100:
                        continue
                    cost = buy_price * shares
                    fee = cost * COMMISSION_RATE
                    if cost + fee > cash:
                        shares = int(cash / (buy_price * 1.001) / 100) * 100
                        if shares < 100:
                            continue
                        cost = buy_price * shares
                        fee = cost * COMMISSION_RATE
                    cash -= cost + fee
                    positions.append({
                        "code": code,
                        "shares": shares,
                        "buy_price": buy_price,
                        "stop_loss": stop_loss,
                        "entry_date": next_dt.strftime("%Y-%m-%d"),
                        "entry_fee": fee,
                        "high_since_entry": float(next_row["high"]),
                    })

        # 市值
        mv = 0.0
        for pos in positions:
            h = hist_map.get(pos["code"])
            if h is None:
                continue
            row = h[h["date"] == dt]
            if not row.empty:
                mv += pos["shares"] * float(row.iloc[0]["close"])
        equity = cash + mv
        equity_curve.append({"date": date_str, "equity": equity})

    # ========== 绩效统计 ==========
    if not equity_curve:
        log("无权益曲线")
        return {}

    eq = pd.Series([e["equity"] for e in equity_curve])
    total_return = (eq.iloc[-1] / INIT_CAPITAL - 1) * 100
    peak = eq.cummax()
    dd = (eq - peak) / peak
    max_dd = dd.min() * 100

    wins = [t for t in closed if t["pnl"] > 0]
    losses = [t for t in closed if t["pnl"] <= 0]
    n = len(closed)
    win_rate = len(wins) / n * 100 if n else 0.0
    avg_win = np.mean([t["pnl"] for t in wins]) if wins else 0.0
    avg_loss = abs(np.mean([t["pnl"] for t in losses])) if losses else 0.0
    profit_factor = avg_win / avg_loss if avg_loss > 0 else 0.0

    report = {
        "start": equity_curve[0]["date"],
        "end": equity_curve[-1]["date"],
        "init_capital": INIT_CAPITAL,
        "final_equity": round(eq.iloc[-1], 2),
        "total_return_pct": round(total_return, 2),
        "max_drawdown_pct": round(max_dd, 2),
        "total_trades": n,
        "win_rate_pct": round(win_rate, 2),
        "profit_factor": round(profit_factor, 2),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "equity_curve": equity_curve,
    }

    # 打印报告
    print("\n" + "=" * 60)
    print("           回测体检报告（与实盘逻辑一致）")
    print("=" * 60)
    print(f"  区间           : {report['start']} ~ {report['end']}")
    print(f"  初始资金       : {INIT_CAPITAL:,.0f}")
    print(f"  最终权益       : {report['final_equity']:,.2f}")
    print(f"  总收益率       : {report['total_return_pct']:.2f}%")
    print(f"  最大回撤       : {report['max_drawdown_pct']:.2f}%")
    print(f"  总交易次数     : {report['total_trades']}")
    print(f"  胜率           : {report['win_rate_pct']:.2f}%")
    print(f"  盈亏比         : {report['profit_factor']:.2f}")
    print(f"  平均盈利       : {report['avg_win']:.2f}")
    print(f"  平均亏损       : {report['avg_loss']:.2f}")
    print("=" * 60)
    if report["win_rate_pct"] > 55 and report["profit_factor"] > 1.5:
        print("  ★ 达标：胜率 > 55% 且 盈亏比 > 1.5，可考虑实盘观察")
    else:
        print("  × 未达标：请继续优化因子或参数后再投入实盘")
    print("=" * 60 + "\n")

    return report


def main():
    try:
        run_backtest(months=6)
        return 0
    except Exception as e:
        log(f"回测异常: {e}")
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
