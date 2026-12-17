#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
虚拟实盘交易引擎
运行时间：每个交易日 15:05 北京时间 (UTC 07:05) 盘后清算
功能：
  - 维护虚拟账户（初始 10 万）
  - 最多 3 只持仓，单票 ≤ 35%
  - 以损定仓（单笔最大亏损 ≤ 总资金 2%）
  - 模拟买入：早盘通过标的按当日开盘价成交（佣金万二）
  - 硬止损 / 移动止盈 / 时间止损
输出：data/portfolio.json
"""

from __future__ import annotations

import json
import sys
import time
import traceback
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import pytz
from tenacity import retry, stop_after_attempt, wait_exponential

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

BJ = pytz.timezone("Asia/Shanghai")

# ========== 核心参数 ==========
INIT_CAPITAL = 100_000.0
MAX_HOLDINGS = 3
MAX_SINGLE_PCT = 0.35          # 单票最大仓位
MAX_LOSS_PER_TRADE_PCT = 0.02  # 单笔最大亏损占总资金 2%
COMMISSION_RATE = 0.0002       # 万二
STAMP_TAX = 0.0005             # 印花税（卖出）
HARD_STOP_PCT = -0.05          # 硬止损 -5%
TRAILING_TRIGGER = 0.08        # 浮盈达 8% 启动移动止盈
TRAILING_DRAWDOWN = 0.03       # 从高点回撤 3% 触发
TIME_STOP_DAYS = 3             # 持仓满 3 日且收益 < 2% 平仓
TIME_STOP_MIN_RETURN = 0.02


def now_bj() -> datetime:
    return datetime.now(BJ)


def log(msg: str) -> None:
    print(f"[{now_bj().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=8))
def safe_ak_call(func, *args, **kwargs):
    time.sleep(0.5)
    return func(*args, **kwargs)


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default if default is not None else {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(data: Any, path: Path) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    log(f"已写入 {path}")


def init_portfolio() -> Dict[str, Any]:
    return {
        "init_capital": INIT_CAPITAL,
        "cash": INIT_CAPITAL,
        "positions": [],          # list of position dicts
        "closed_trades": [],      # 历史已平仓
        "equity_curve": [         # [{date, equity, cash, market_value}]
            {"date": now_bj().strftime("%Y-%m-%d"), "equity": INIT_CAPITAL, "cash": INIT_CAPITAL, "market_value": 0.0}
        ],
        "stats": {
            "total_trades": 0,
            "win_trades": 0,
            "loss_trades": 0,
            "total_pnl": 0.0,
            "win_rate": 0.0,
            "profit_factor": 0.0,   # 盈亏比
            "avg_win": 0.0,
            "avg_loss": 0.0,
        },
        "updated_at": now_bj().isoformat(),
        "version": "1.0",
    }


def get_daily_bar(code: str, date_str: Optional[str] = None) -> Optional[Dict]:
    """获取某只股票当日（或最近）OHLC"""
    import akshare as ak

    try:
        end = date_str or now_bj().strftime("%Y%m%d")
        start = (datetime.strptime(end, "%Y%m%d") - timedelta(days=10)).strftime("%Y%m%d") if date_str else (
            now_bj() - timedelta(days=10)
        ).strftime("%Y%m%d")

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
            "日期": "date", "开盘": "open", "收盘": "close",
            "最高": "high", "最低": "low", "成交量": "volume", "成交额": "amount",
        })
        df["date"] = pd.to_datetime(df["date"])
        row = df.iloc[-1]
        return {
            "date": row["date"].strftime("%Y-%m-%d"),
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "volume": float(row["volume"]),
            "amount": float(row["amount"]),
        }
    except Exception as e:
        log(f"获取 {code} 日线失败: {e}")
        return None


def calc_shares(buy_price: float, stop_price: float, total_equity: float) -> int:
    """
    以损定仓：单笔最大亏损 = total_equity * 2%
    股数 = 最大亏损金额 / (buy_price - stop_price)
    向下取整到 100 股整数倍
    """
    if buy_price <= stop_price or buy_price <= 0:
        return 0
    max_loss_amount = total_equity * MAX_LOSS_PER_TRADE_PCT
    risk_per_share = buy_price - stop_price
    shares = int(max_loss_amount / risk_per_share)
    shares = (shares // 100) * 100
    # 同时受单票仓位上限约束
    max_by_pct = int((total_equity * MAX_SINGLE_PCT) / buy_price / 100) * 100
    shares = min(shares, max_by_pct)
    return max(shares, 0)


def calc_commission(amount: float, is_sell: bool = False) -> float:
    fee = amount * COMMISSION_RATE
    if is_sell:
        fee += amount * STAMP_TAX
    return round(fee, 2)


def update_stats(portfolio: Dict) -> None:
    closed = portfolio.get("closed_trades", [])
    if not closed:
        return
    wins = [t for t in closed if t.get("pnl", 0) > 0]
    losses = [t for t in closed if t.get("pnl", 0) <= 0]
    total = len(closed)
    win_n = len(wins)
    loss_n = len(losses)
    total_pnl = sum(t.get("pnl", 0) for t in closed)
    avg_win = sum(t["pnl"] for t in wins) / win_n if win_n else 0.0
    avg_loss = abs(sum(t["pnl"] for t in losses) / loss_n) if loss_n else 0.0
    pf = (avg_win / avg_loss) if avg_loss > 0 else 0.0

    portfolio["stats"] = {
        "total_trades": total,
        "win_trades": win_n,
        "loss_trades": loss_n,
        "total_pnl": round(total_pnl, 2),
        "win_rate": round(win_n / total * 100, 2) if total else 0.0,
        "profit_factor": round(pf, 2),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
    }


def mark_to_market(portfolio: Dict, date_str: str) -> float:
    """用最新收盘价更新市值，返回总权益"""
    mv = 0.0
    for pos in portfolio["positions"]:
        bar = get_daily_bar(pos["code"], date_str.replace("-", ""))
        if bar:
            pos["last_price"] = bar["close"]
            pos["high_since_entry"] = max(pos.get("high_since_entry", pos["buy_price"]), bar["high"])
            pos["market_value"] = round(pos["shares"] * bar["close"], 2)
            pos["unrealized_pnl"] = round((bar["close"] - pos["buy_price"]) * pos["shares"], 2)
            pos["unrealized_pct"] = round((bar["close"] / pos["buy_price"] - 1) * 100, 2)
        mv += pos.get("market_value", 0)
    equity = portfolio["cash"] + mv
    # 更新曲线（同一天覆盖）
    curve = portfolio["equity_curve"]
    if curve and curve[-1]["date"] == date_str:
        curve[-1] = {"date": date_str, "equity": round(equity, 2), "cash": round(portfolio["cash"], 2), "market_value": round(mv, 2)}
    else:
        curve.append({"date": date_str, "equity": round(equity, 2), "cash": round(portfolio["cash"], 2), "market_value": round(mv, 2)})
    return equity


def check_exits(portfolio: Dict, date_str: str) -> List[Dict]:
    """检查止损/止盈/时间止损，返回平仓记录"""
    closed_today = []
    remain = []

    for pos in portfolio["positions"]:
        bar = get_daily_bar(pos["code"], date_str.replace("-", ""))
        if not bar:
            remain.append(pos)
            continue

        buy_price = pos["buy_price"]
        stop_price = pos["stop_loss"]
        high_since = max(pos.get("high_since_entry", buy_price), bar["high"])
        pos["high_since_entry"] = high_since

        exit_price = None
        exit_reason = None

        # 1. 硬止损：当日最低价触及止损线
        if bar["low"] <= stop_price:
            # 若开盘已破位，用开盘价；否则用止损价
            if bar["open"] <= stop_price:
                exit_price = bar["open"]
            else:
                exit_price = stop_price
            exit_reason = "硬止损"

        # 2. 移动止盈
        if exit_price is None:
            peak_return = high_since / buy_price - 1
            if peak_return >= TRAILING_TRIGGER:
                trailing_line = high_since * (1 - TRAILING_DRAWDOWN)
                if bar["low"] <= trailing_line or bar["close"] <= trailing_line:
                    exit_price = min(bar["close"], trailing_line) if bar["close"] <= trailing_line else trailing_line
                    # 更贴近实际：用当日收盘或触及时价格近似
                    exit_price = bar["close"] if bar["close"] <= trailing_line else trailing_line
                    exit_reason = "移动止盈"

        # 3. 时间止损
        if exit_price is None:
            entry_date = datetime.strptime(pos["entry_date"], "%Y-%m-%d")
            hold_days = (datetime.strptime(date_str, "%Y-%m-%d") - entry_date).days
            # 简化：用日历日近似交易日
            if hold_days >= TIME_STOP_DAYS:
                ret = bar["close"] / buy_price - 1
                if ret < TIME_STOP_MIN_RETURN:
                    exit_price = bar["close"]
                    exit_reason = f"时间止损({hold_days}日收益{ret*100:.1f}%)"

        if exit_price is not None:
            amount = exit_price * pos["shares"]
            fee = calc_commission(amount, is_sell=True)
            pnl = (exit_price - buy_price) * pos["shares"] - fee - pos.get("entry_fee", 0)
            trade = {
                "code": pos["code"],
                "name": pos.get("name", ""),
                "side": "sell",
                "shares": pos["shares"],
                "buy_price": buy_price,
                "sell_price": round(exit_price, 2),
                "entry_date": pos["entry_date"],
                "exit_date": date_str,
                "pnl": round(pnl, 2),
                "pnl_pct": round((exit_price / buy_price - 1) * 100, 2),
                "reason": exit_reason,
                "fee": fee,
            }
            portfolio["cash"] = round(portfolio["cash"] + amount - fee, 2)
            closed_today.append(trade)
            portfolio["closed_trades"].append(trade)
            log(f"  卖出 {pos['code']} {pos.get('name')} @ {exit_price:.2f} reason={exit_reason} pnl={pnl:.2f}")
        else:
            remain.append(pos)

    portfolio["positions"] = remain
    return closed_today


def try_buy(portfolio: Dict, safe_list: List[Dict], date_str: str) -> List[Dict]:
    """对早盘通过且有空余仓位的标的执行买入（按开盘价）"""
    bought = []
    free_slots = MAX_HOLDINGS - len(portfolio["positions"])
    if free_slots <= 0:
        log("仓位已满，跳过买入")
        return bought

    # 已持仓代码
    held_codes = {p["code"] for p in portfolio["positions"]}

    # 按评分排序
    candidates = sorted(
        [c for c in safe_list if c["code"] not in held_codes],
        key=lambda x: x.get("score", 0),
        reverse=True,
    )[:free_slots]

    equity = portfolio["cash"] + sum(p.get("market_value", 0) for p in portfolio["positions"])

    for c in candidates:
        code = c["code"]
        bar = get_daily_bar(code, date_str.replace("-", ""))
        if not bar:
            log(f"  无法获取 {code} 行情，跳过")
            continue

        buy_price = bar["open"]  # 模拟按开盘价成交
        stop_loss = c.get("stop_loss") or round(buy_price * (1 + HARD_STOP_PCT), 2)

        shares = calc_shares(buy_price, stop_loss, equity)
        if shares < 100:
            log(f"  {code} 计算股数不足 100，跳过")
            continue

        cost = buy_price * shares
        fee = calc_commission(cost, is_sell=False)
        total_cost = cost + fee

        if total_cost > portfolio["cash"]:
            # 资金不足，尝试减少股数
            shares = int(portfolio["cash"] / (buy_price * 1.001) / 100) * 100
            if shares < 100:
                log(f"  {code} 资金不足，跳过")
                continue
            cost = buy_price * shares
            fee = calc_commission(cost, is_sell=False)
            total_cost = cost + fee

        portfolio["cash"] = round(portfolio["cash"] - total_cost, 2)
        pos = {
            "code": code,
            "name": c.get("name", ""),
            "shares": shares,
            "buy_price": round(buy_price, 2),
            "stop_loss": stop_loss,
            "entry_date": date_str,
            "entry_fee": fee,
            "high_since_entry": bar["high"],
            "last_price": bar["close"],
            "market_value": round(shares * bar["close"], 2),
            "unrealized_pnl": round((bar["close"] - buy_price) * shares, 2),
            "unrealized_pct": round((bar["close"] / buy_price - 1) * 100, 2),
            "score": c.get("score"),
            "reason": c.get("reason"),
        }
        portfolio["positions"].append(pos)
        trade = {
            "code": code,
            "name": c.get("name", ""),
            "side": "buy",
            "shares": shares,
            "price": round(buy_price, 2),
            "date": date_str,
            "fee": fee,
            "cost": round(total_cost, 2),
        }
        # 买入也记入 closed_trades 方便交割单展示（或单独 trades 列表）
        if "all_trades" not in portfolio:
            portfolio["all_trades"] = []
        portfolio["all_trades"].append(trade)
        bought.append(trade)
        log(f"  买入 {code} {c.get('name')} {shares}股 @ {buy_price:.2f} cost={total_cost:.2f}")

        # 更新 equity 用于下一只计算
        equity = portfolio["cash"] + sum(p.get("market_value", 0) for p in portfolio["positions"])

    return bought


def run_daily(portfolio: Dict) -> Dict:
    date_str = now_bj().strftime("%Y-%m-%d")
    log(f"开始盘后清算 {date_str}")

    # 1. 先检查现有持仓的退出条件
    check_exits(portfolio, date_str)

    # 2. 读取早盘安全名单，尝试买入
    morning = load_json(DATA_DIR / "morning_check.json", {})
    safe_list = morning.get("safe_list", [])
    if safe_list:
        log(f"早盘安全名单 {len(safe_list)} 只，尝试开仓")
        try_buy(portfolio, safe_list, date_str)
    else:
        log("无安全名单或未生成，跳过买入")

    # 3. 市值标记
    equity = mark_to_market(portfolio, date_str)
    update_stats(portfolio)
    portfolio["updated_at"] = now_bj().isoformat()
    portfolio["last_trade_date"] = date_str

    log(f"清算完成 | 现金 {portfolio['cash']:.2f} | 总权益 {equity:.2f} | 持仓 {len(portfolio['positions'])} 只")
    return portfolio


def main():
    log("=" * 60)
    log("开始执行【虚拟实盘交易引擎】")
    log("=" * 60)

    try:
        port_path = DATA_DIR / "portfolio.json"
        portfolio = load_json(port_path)
        if not portfolio or "cash" not in portfolio:
            log("初始化新虚拟账户 100,000 元")
            portfolio = init_portfolio()

        portfolio = run_daily(portfolio)
        save_json(portfolio, port_path)

        # 简要摘要
        stats = portfolio.get("stats", {})
        log(f"累计交易 {stats.get('total_trades', 0)} 笔 | 胜率 {stats.get('win_rate', 0)}% | 盈亏比 {stats.get('profit_factor', 0)}")
        log("虚拟实盘任务完成")
        return 0
    except Exception as e:
        log(f"任务异常: {e}")
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
