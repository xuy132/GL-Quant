#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
虚拟实盘交易引擎
运行时间：每个交易日 15:05 北京时间 (UTC 07:05) 盘后清算
功能：
  - 维护虚拟账户（初始 10 万）
  - 最多 3 只持仓，单票 ≤ 35%
  - 以损定仓（单笔最大亏损 ≤ 总资金 2%）
  - 高危禁买第二道闸门：拦截 morning_check 标记高危/禁买、plan 剔除高危及名称含风险标识标的
  - 模拟买入：早盘安全名单且非禁买标的按当日【开盘价】成交（扣除佣金）
  - 硬止损 / 移动止盈 / 时间止损 + 沪深300基准曲线记录
输出：data/portfolio.json
"""

from __future__ import annotations

import json
import re
import sys
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import pandas as pd
import pytz
from tenacity import retry, retry_if_not_exception_type, stop_after_attempt, wait_exponential

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

BJ = pytz.timezone("Asia/Shanghai")

# ========== 核心参数 ==========
INIT_CAPITAL = 100_000.0
MAX_HOLDINGS = 3
MAX_SINGLE_PCT = 0.35          # 单票最大仓位
MAX_LOSS_PER_TRADE_PCT = 0.02  # 单笔最大亏损占总资金 2%
COMMISSION_RATE = 0.0002       # 佣金万二
STAMP_TAX = 0.0005             # 印花税（卖出）
HARD_STOP_PCT = -0.05          # 硬止损 -5%
TRAILING_TRIGGER = 0.08        # 浮盈达 8% 启动移动止盈
TRAILING_DRAWDOWN = 0.03       # 从高点回撤 3% 触发
TIME_STOP_DAYS = 3             # 持仓满 3 个交易日且收益 < 2% 平仓
TIME_STOP_MIN_RETURN = 0.02

BLOCKED_NAME_KEYWORDS = ("ST", "*ST", "退", "暂停", "风险警示")

# 内存级当日行情缓存
_BAR_CACHE: Dict[str, Optional[Dict[str, Any]]] = {}
_HS300_CACHE: Dict[str, Optional[float]] = {}


def now_bj() -> datetime:
    return datetime.now(BJ)


def log(msg: str) -> None:
    print(f"[{now_bj().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def _clean_code(raw_code: Any) -> str:
    s = str(raw_code).strip().lower()
    s = re.sub(r"^(sh|sz|bj)", "", s)
    return s.zfill(6) if s.isdigit() and len(s) <= 6 else s


def _to_prefix_symbol(code: str) -> str:
    clean = _clean_code(code)
    if clean.startswith(("6", "9", "5")):
        return f"sh{clean}"
    return f"sz{clean}"


def _to_float(val: Any, default: float = 0.0) -> float:
    try:
        v = float(val)
        return default if pd.isna(v) else v
    except Exception:
        return default


@retry(
    stop=stop_after_attempt(2),
    wait=wait_exponential(multiplier=1.5, min=2, max=6),
    retry=retry_if_not_exception_type((ValueError, AttributeError)),
    reraise=True,
)
def safe_ak_call(func, *args, **kwargs):
    time.sleep(0.8)
    return func(*args, **kwargs)


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default if default is not None else {}
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return default if default is not None else {}
        return json.loads(raw)
    except Exception as e:
        log(f"读取 {path} 失败，使用默认值: {e}")
        return default if default is not None else {}


def save_json(data: Any, path: Path) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    log(f"已写入 {path}")


def init_portfolio() -> Dict[str, Any]:
    today = now_bj().strftime("%Y-%m-%d")
    return {
        "init_capital": INIT_CAPITAL,
        "initial_capital": INIT_CAPITAL,
        "cash": INIT_CAPITAL,
        "total_assets": INIT_CAPITAL,
        "total_return_pct": 0.0,
        "max_drawdown_pct": 0.0,
        "positions": [],
        "closed_trades": [],
        "trades": [],
        "all_trades": [],
        "equity_curve": [
            {
                "date": today,
                "equity": INIT_CAPITAL,
                "benchmark": INIT_CAPITAL,
                "cash": INIT_CAPITAL,
                "market_value": 0.0,
            }
        ],
        "stats": {
            "total_trades": 0,
            "win_trades": 0,
            "loss_trades": 0,
            "open_positions": 0,
            "total_pnl": 0.0,
            "win_rate": 0.0,
            "profit_loss_ratio": 0.0,
            "profit_factor": 0.0,
            "avg_win": 0.0,
            "avg_loss": 0.0,
        },
        "updated_at": now_bj().isoformat(),
        "version": "1.4",
    }


def _fetch_bar_from_em_hist(code: str, date_str: Optional[str]) -> Optional[Dict[str, Any]]:
    import akshare as ak

    clean = _clean_code(code)
    end = (date_str or now_bj().strftime("%Y%m%d")).replace("-", "")
    start = (datetime.strptime(end, "%Y%m%d") - timedelta(days=15)).strftime("%Y%m%d")

    df = safe_ak_call(
        ak.stock_zh_a_hist_em,
        symbol=clean,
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
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").reset_index(drop=True)
    row = df.iloc[-1]

    open_p = _to_float(row["open"])
    close_p = _to_float(row["close"])
    high_p = _to_float(row["high"])
    low_p = _to_float(row["low"])
    if close_p <= 0:
        return None

    return {
        "date": row["date"].strftime("%Y-%m-%d"),
        "open": open_p if open_p > 0 else close_p,
        "high": high_p if high_p > 0 else max(open_p, close_p),
        "low": low_p if low_p > 0 else min(open_p, close_p),
        "close": close_p,
        "volume": _to_float(row["volume"]),
        "amount": _to_float(row["amount"]),
        "source": "em_hist",
    }


def _fetch_bar_from_sina_hist(code: str) -> Optional[Dict[str, Any]]:
    """备用兜底 1：从新浪历史日线获取最近一根行情"""
    import akshare as ak

    prefix_sym = _to_prefix_symbol(code)
    df = safe_ak_call(ak.stock_zh_a_hist_sina, symbol=prefix_sym)
    if df is None or df.empty:
        return None

    df = df.reset_index()
    date_col = "date" if "date" in df.columns else df.columns[0]
    df["date"] = pd.to_datetime(df[date_col], errors="coerce")
    df = df.dropna(subset=["date"]).sort_values("date").reset_index(drop=True)
    if df.empty:
        return None

    row = df.iloc[-1]
    open_p = _to_float(row.get("open"))
    close_p = _to_float(row.get("close"))
    high_p = _to_float(row.get("high"))
    low_p = _to_float(row.get("low"))
    if close_p <= 0:
        return None

    return {
        "date": row["date"].strftime("%Y-%m-%d"),
        "open": open_p if open_p > 0 else close_p,
        "high": high_p if high_p > 0 else max(open_p, close_p),
        "low": low_p if low_p > 0 else min(open_p, close_p),
        "close": close_p,
        "volume": _to_float(row.get("volume")),
        "amount": _to_float(row.get("amount")),
        "source": "sina_hist",
    }


def _fetch_bar_from_sina_spot(code: str) -> Optional[Dict[str, Any]]:
    """备用兜底 2：从新浪实时行情获取当日快照（沪深 A 股）"""
    import akshare as ak

    clean = _clean_code(code)
    df = safe_ak_call(ak.stock_zh_a_spot_sina)
    if df is None or df.empty:
        return None

    df = df.copy()
    df["clean_code"] = df["代码"].map(_clean_code)
    matched = df[df["clean_code"] == clean]
    if matched.empty:
        return None

    row = matched.iloc[0]
    close_p = _to_float(row.get("最新价"))
    if close_p <= 0:
        return None
    open_p = _to_float(row.get("今开"), close_p)
    high_p = _to_float(row.get("最高"), max(open_p, close_p))
    low_p = _to_float(row.get("最低"), min(open_p, close_p))

    return {
        "date": now_bj().strftime("%Y-%m-%d"),
        "open": open_p if open_p > 0 else close_p,
        "high": high_p if high_p > 0 else close_p,
        "low": low_p if low_p > 0 else close_p,
        "close": close_p,
        "volume": _to_float(row.get("成交量")),
        "amount": _to_float(row.get("成交额")),
        "source": "sina_spot",
    }


def get_daily_bar(code: str, date_str: Optional[str] = None) -> Optional[Dict[str, Any]]:
    clean = _clean_code(code)
    cache_key = f"{clean}_{(date_str or 'latest').replace('-', '')}"
    if cache_key in _BAR_CACHE:
        return _BAR_CACHE[cache_key]

    bar: Optional[Dict[str, Any]] = None
    try:
        bar = _fetch_bar_from_em_hist(clean, date_str)
    except Exception as e:
        log(f"获取 {clean} 东财历史日线失败（{e}），尝试新浪历史日线/快照兜底...")
        try:
            bar = _fetch_bar_from_sina_hist(clean)
        except Exception:
            bar = None
        if bar is None:
            try:
                bar = _fetch_bar_from_sina_spot(clean)
            except Exception as e2:
                log(f"获取 {clean} 新浪快照兜底也失败: {e2}")
                bar = None

    _BAR_CACHE[cache_key] = bar
    return bar


def get_hs300_close(date_str: str) -> Optional[float]:
    """获取沪深300（000300）收盘点位，优先 index_zh_hist_em，失败切 index_zh_daily_sina 兜底"""
    key = date_str.replace("-", "")
    if key in _HS300_CACHE:
        return _HS300_CACHE[key]

    import akshare as ak

    val: Optional[float] = None
    try:
        start = (datetime.strptime(key, "%Y%m%d") - timedelta(days=15)).strftime("%Y%m%d")
        df = safe_ak_call(
            ak.index_zh_hist_em,
            symbol="000300",
            period="daily",
            start_date=start,
            end_date=key,
        )
        if df is not None and not df.empty:
            close_col = "收盘" if "收盘" in df.columns else df.columns[2]
            val = _to_float(df.iloc[-1][close_col], 0.0)
            if val <= 0:
                val = None
    except Exception as e:
        log(f"获取沪深300（index_zh_hist_em）失败（{e}），尝试新浪指数 index_zh_daily_sina 兜底...")
        try:
            df_sina = safe_ak_call(ak.index_zh_daily_sina, symbol="sh000300")
            if df_sina is not None and not df_sina.empty:
                close_col = "close" if "close" in df_sina.columns else df_sina.columns[4]
                val = _to_float(df_sina.iloc[-1][close_col], 0.0)
                if val <= 0:
                    val = None
        except Exception as e2:
            log(f"获取沪深300新浪指数兜底也失败: {e2}")
            val = None

    _HS300_CACHE[key] = val
    return val


def _collect_blocked_codes(morning: Dict[str, Any], plan: Dict[str, Any]) -> Set[str]:
    """汇总早盘排雷与盘后选股中已标记高危/禁买的股票代码"""
    blocked: Set[str] = set()
    if isinstance(morning, dict):
        for r in morning.get("rejected", []) or []:
            code = _clean_code(r.get("code"))
            if code and (r.get("high_risk") is True or r.get("auto_buy_allowed") is False):
                blocked.add(code)
    if isinstance(plan, dict):
        for r in plan.get("risk_excluded", []) or []:
            code = _clean_code(r.get("code"))
            if code:
                blocked.add(code)
        for c in plan.get("candidates", []) or []:
            code = _clean_code(c.get("code"))
            if code and (c.get("high_risk") is True or c.get("auto_buy_allowed") is False):
                blocked.add(code)
    return blocked


def _is_buy_blocked(candidate: Dict[str, Any], blocked_codes: Set[str]) -> Optional[str]:
    """第二道高危禁买闸门：命中禁买返回拦截原因，否则返回 None"""
    code = _clean_code(candidate.get("code"))
    name = str(candidate.get("name", "") or "")
    upper_name = name.upper()

    if not code:
        return "股票代码为空"
    if code in blocked_codes:
        return "命中盘后/早盘高危禁买名单"
    if candidate.get("high_risk") is True:
        return "标有高风险标记(high_risk=True)"
    if candidate.get("auto_buy_allowed") is False:
        return "标有禁买标记(auto_buy_allowed=False)"
    if isinstance(candidate.get("risk_keywords"), list) and len(candidate.get("risk_keywords")) > 0:
        return f"命中高危关键词({','.join(str(x) for x in candidate.get('risk_keywords'))})"

    for kw in BLOCKED_NAME_KEYWORDS:
        if kw.upper() in upper_name:
            return f"名称含风险标识({kw})"

    return None


def calc_shares(buy_price: float, stop_price: float, total_equity: float) -> int:
    if buy_price <= stop_price or buy_price <= 0:
        return 0
    max_loss_amount = total_equity * MAX_LOSS_PER_TRADE_PCT
    risk_per_share = buy_price - stop_price
    shares = int(max_loss_amount / risk_per_share)
    shares = (shares // 100) * 100
    max_by_pct = int((total_equity * MAX_SINGLE_PCT) / buy_price / 100) * 100
    shares = min(shares, max_by_pct)
    return max(shares, 0)


def calc_commission(amount: float, is_sell: bool = False) -> float:
    fee = amount * COMMISSION_RATE
    if is_sell:
        fee += amount * STAMP_TAX
    return round(fee, 2)


def _estimate_trading_days(entry_date_str: str, current_date_str: str) -> int:
    start = datetime.strptime(entry_date_str, "%Y-%m-%d").date()
    end = datetime.strptime(current_date_str, "%Y-%m-%d").date()
    if end <= start:
        return 0
    days = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        if cur.weekday() < 5:
            days += 1
        cur += timedelta(days=1)
    return days


def update_stats(portfolio: Dict[str, Any]) -> None:
    closed = portfolio.get("closed_trades", [])
    open_cnt = len(portfolio.get("positions", []))

    if not closed:
        portfolio["stats"] = {
            "total_trades": 0,
            "win_trades": 0,
            "loss_trades": 0,
            "open_positions": open_cnt,
            "total_pnl": 0.0,
            "win_rate": 0.0,
            "profit_loss_ratio": 0.0,
            "profit_factor": 0.0,
            "avg_win": 0.0,
            "avg_loss": 0.0,
        }
        return

    wins = [t for t in closed if _to_float(t.get("pnl")) > 0]
    losses = [t for t in closed if _to_float(t.get("pnl")) <= 0]
    total = len(closed)
    win_n = len(wins)
    loss_n = len(losses)
    total_pnl = sum(_to_float(t.get("pnl")) for t in closed)
    avg_win = sum(_to_float(t.get("pnl")) for t in wins) / win_n if win_n else 0.0
    avg_loss = abs(sum(_to_float(t.get("pnl")) for t in losses) / loss_n) if loss_n else 0.0
    pl_ratio = round(avg_win / avg_loss, 2) if avg_loss > 0 else 0.0

    portfolio["stats"] = {
        "total_trades": total,
        "win_trades": win_n,
        "loss_trades": loss_n,
        "open_positions": open_cnt,
        "total_pnl": round(total_pnl, 2),
        "win_rate": round(win_n / total * 100, 2),
        "profit_loss_ratio": pl_ratio,
        "profit_factor": pl_ratio,
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
    }


def _calc_max_drawdown_pct(curve: List[Dict[str, Any]]) -> float:
    if not curve:
        return 0.0
    peak = -1.0
    max_dd = 0.0
    for pt in curve:
        eq = _to_float(pt.get("equity"))
        if eq <= 0:
            continue
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak * 100.0
        if dd > max_dd:
            max_dd = dd
    return round(max_dd, 2)


def mark_to_market(portfolio: Dict[str, Any], date_str: str) -> float:
    init_cap = _to_float(portfolio.get("init_capital", portfolio.get("initial_capital")), INIT_CAPITAL)
    portfolio["init_capital"] = init_cap
    portfolio["initial_capital"] = init_cap
    mv = 0.0

    for pos in portfolio.get("positions", []):
        bar = get_daily_bar(pos["code"], date_str.replace("-", ""))
        if bar:
            close_p = _to_float(bar["close"], _to_float(pos.get("last_price"), _to_float(pos["buy_price"])))
            high_p = _to_float(bar["high"], close_p)
            buy_p = _to_float(pos["buy_price"], close_p)
            shares = int(pos.get("shares", 0))

            pos["last_price"] = round(close_p, 2)
            pos["high_since_entry"] = round(max(_to_float(pos.get("high_since_entry"), buy_p), high_p), 2)
            pos["market_value"] = round(shares * close_p, 2)
            pos["unrealized_pnl"] = round((close_p - buy_p) * shares, 2)
            pos["unrealized_pct"] = round((close_p / buy_p - 1) * 100, 2) if buy_p > 0 else 0.0
        mv += _to_float(pos.get("market_value"))

    cash = _to_float(portfolio.get("cash"), init_cap)
    equity = round(cash + mv, 2)
    portfolio["total_assets"] = equity
    portfolio["total_return_pct"] = round((equity / init_cap - 1) * 100, 2) if init_cap > 0 else 0.0

    hs_close = get_hs300_close(date_str)
    base_hs = portfolio.get("_hs300_base")
    if hs_close is not None:
        if not base_hs:
            base_hs = hs_close
            portfolio["_hs300_base"] = base_hs
        benchmark_val = round(init_cap * (hs_close / base_hs), 2)
    else:
        prev_bench = portfolio["equity_curve"][-1].get("benchmark", init_cap) if portfolio.get("equity_curve") else init_cap
        benchmark_val = round(_to_float(prev_bench, init_cap), 2)

    curve = portfolio.setdefault("equity_curve", [])
    point = {
        "date": date_str,
        "equity": equity,
        "benchmark": benchmark_val,
        "cash": round(cash, 2),
        "market_value": round(mv, 2),
    }
    if curve and curve[-1].get("date") == date_str:
        curve[-1] = point
    else:
        curve.append(point)

    portfolio["max_drawdown_pct"] = _calc_max_drawdown_pct(curve)
    return equity


def check_exits(portfolio: Dict[str, Any], date_str: str) -> List[Dict[str, Any]]:
    closed_today: List[Dict[str, Any]] = []
    remain: List[Dict[str, Any]] = []

    for pos in portfolio.get("positions", []):
        bar = get_daily_bar(pos["code"], date_str.replace("-", ""))
        if not bar:
            remain.append(pos)
            continue

        buy_price = _to_float(pos["buy_price"])
        stop_price = _to_float(pos.get("stop_loss"), buy_price * (1 + HARD_STOP_PCT))
        high_since = max(_to_float(pos.get("high_since_entry"), buy_price), _to_float(bar["high"]))
        pos["high_since_entry"] = round(high_since, 2)

        exit_price: Optional[float] = None
        exit_reason: Optional[str] = None

        if _to_float(bar["low"]) <= stop_price:
            open_p = _to_float(bar["open"], stop_price)
            exit_price = open_p if open_p <= stop_price else stop_price
            exit_reason = "硬止损"

        if exit_price is None and buy_price > 0:
            peak_return = high_since / buy_price - 1.0
            if peak_return >= TRAILING_TRIGGER:
                trailing_line = high_since * (1.0 - TRAILING_DRAWDOWN)
                low_p = _to_float(bar["low"])
                close_p = _to_float(bar["close"])
                if low_p <= trailing_line or close_p <= trailing_line:
                    exit_price = close_p if close_p <= trailing_line else trailing_line
                    exit_reason = "移动止盈"

        if exit_price is None and buy_price > 0:
            hold_days = _estimate_trading_days(str(pos.get("entry_date", date_str)), date_str)
            if hold_days >= TIME_STOP_DAYS:
                close_p = _to_float(bar["close"])
                ret = close_p / buy_price - 1.0
                if ret < TIME_STOP_MIN_RETURN:
                    exit_price = close_p
                    exit_reason = f"时间止损({hold_days}日收益{ret * 100:.1f}%)"

        if exit_price is not None and exit_price > 0:
            shares = int(pos.get("shares", 0))
            amount = exit_price * shares
            fee = calc_commission(amount, is_sell=True)
            entry_fee = _to_float(pos.get("entry_fee"))
            pnl = (exit_price - buy_price) * shares - fee - entry_fee

            sell_record = {
                "code": pos["code"],
                "name": pos.get("name", ""),
                "side": "sell",
                "shares": shares,
                "buy_price": round(buy_price, 2),
                "sell_price": round(exit_price, 2),
                "price": round(exit_price, 2),
                "entry_date": pos.get("entry_date", date_str),
                "exit_date": date_str,
                "date": date_str,
                "pnl": round(pnl, 2),
                "pnl_pct": round((exit_price / buy_price - 1.0) * 100, 2) if buy_price > 0 else 0.0,
                "reason": exit_reason,
                "fee": fee,
            }
            portfolio["cash"] = round(_to_float(portfolio.get("cash")) + amount - fee, 2)
            closed_today.append(sell_record)
            portfolio.setdefault("closed_trades", []).append(sell_record)
            portfolio.setdefault("trades", []).append(sell_record)
            portfolio.setdefault("all_trades", []).append(sell_record)
            log(f"  卖出 {pos['code']} {pos.get('name', '')} @ {exit_price:.2f} | {exit_reason} | 盈亏 {pnl:+.2f}")
        else:
            remain.append(pos)

    portfolio["positions"] = remain
    return closed_today


def try_buy(
    portfolio: Dict[str, Any],
    safe_list: List[Dict[str, Any]],
    date_str: str,
    blocked_codes: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    bought: List[Dict[str, Any]] = []
    positions = portfolio.setdefault("positions", [])
    free_slots = MAX_HOLDINGS - len(positions)
    if free_slots <= 0:
        log("持仓已达上限（3只），跳过买入")
        return bought

    blocked = blocked_codes or set()
    held_codes = {_clean_code(p.get("code")) for p in positions}

    allowed_list: List[Dict[str, Any]] = []
    for c in safe_list:
        code = _clean_code(c.get("code"))
        name = str(c.get("name", ""))
        if not code or code in held_codes:
            continue

        block_reason = _is_buy_blocked(c, blocked)
        if block_reason:
            log(f"  [高危禁买拦截] {code} {name} -> {block_reason}，跳过自动买入")
            continue

        allowed_list.append(c)

    candidates = sorted(
        allowed_list,
        key=lambda x: _to_float(x.get("score")),
        reverse=True,
    )[:free_slots]

    if not candidates:
        log("无可买入的安全且非高危标的，跳过开仓")
        return bought

    equity = _to_float(portfolio.get("cash")) + sum(_to_float(p.get("market_value")) for p in positions)

    for c in candidates:
        code = _clean_code(c.get("code"))
        name = str(c.get("name", ""))

        bar = get_daily_bar(code, date_str.replace("-", ""))
        if not bar:
            log(f"  无法获取 {code} 行情，跳过买入")
            continue

        buy_price = _to_float(bar.get("open"), _to_float(bar.get("close")))
        if buy_price <= 0:
            continue

        stop_loss = _to_float(c.get("stop_loss"), round(buy_price * (1.0 + HARD_STOP_PCT), 2))
        if stop_loss >= buy_price:
            stop_loss = round(buy_price * (1.0 + HARD_STOP_PCT), 2)

        shares = calc_shares(buy_price, stop_loss, equity)
        if shares < 100:
            log(f"  {code} 按风控计算股数不足 100 股，跳过")
            continue

        cost = buy_price * shares
        fee = calc_commission(cost, is_sell=False)
        total_cost = cost + fee

        cash = _to_float(portfolio.get("cash"))
        if total_cost > cash:
            shares = int(cash / (buy_price * 1.001) / 100) * 100
            if shares < 100:
                log(f"  {code} 可用现金不足 100 股，跳过")
                continue
            cost = buy_price * shares
            fee = calc_commission(cost, is_sell=False)
            total_cost = cost + fee

        portfolio["cash"] = round(cash - total_cost, 2)
        close_p = _to_float(bar.get("close"), buy_price)
        high_p = _to_float(bar.get("high"), max(buy_price, close_p))

        pos = {
            "code": code,
            "name": name,
            "shares": shares,
            "buy_price": round(buy_price, 2),
            "stop_loss": round(stop_loss, 2),
            "entry_date": date_str,
            "entry_fee": fee,
            "high_since_entry": round(high_p, 2),
            "last_price": round(close_p, 2),
            "market_value": round(shares * close_p, 2),
            "unrealized_pnl": round((close_p - buy_price) * shares, 2),
            "unrealized_pct": round((close_p / buy_price - 1.0) * 100, 2) if buy_price > 0 else 0.0,
            "score": _to_float(c.get("score")),
            "strategy": str(c.get("strategy", "")),
            "reason": str(c.get("reason", "")),
        }
        positions.append(pos)

        buy_record = {
            "code": code,
            "name": name,
            "side": "buy",
            "shares": shares,
            "price": round(buy_price, 2),
            "date": date_str,
            "fee": fee,
            "cost": round(total_cost, 2),
            "pnl": 0.0,
            "pnl_pct": 0.0,
            "reason": f"早盘安全名单开仓({c.get('reason', '')})",
        }
        portfolio.setdefault("trades", []).append(buy_record)
        portfolio.setdefault("all_trades", []).append(buy_record)
        bought.append(buy_record)

        log(f"  买入 {code} {name} {shares}股 @ {buy_price:.2f} | 成本 {total_cost:.2f}")
        equity = _to_float(portfolio.get("cash")) + sum(_to_float(p.get("market_value")) for p in positions)

    return bought


def run_daily(portfolio: Dict[str, Any]) -> Dict[str, Any]:
    date_str = now_bj().strftime("%Y-%m-%d")
    log(f"开始盘后清算 {date_str}")

    check_exits(portfolio, date_str)

    morning = load_json(DATA_DIR / "morning_check.json", {})
    plan = load_json(DATA_DIR / "plan.json", {})
    blocked_codes = _collect_blocked_codes(morning, plan)
    if blocked_codes:
        log(f"已加载高危禁买名单（{len(blocked_codes)} 只）：{sorted(blocked_codes)}")

    safe_list = morning.get("safe_list", []) if isinstance(morning, dict) else []
    if safe_list:
        log(f"早盘安全名单 {len(safe_list)} 只，尝试开仓")
        try_buy(portfolio, safe_list, date_str, blocked_codes=blocked_codes)
    else:
        log("无安全名单或未生成，跳过买入")

    equity = mark_to_market(portfolio, date_str)
    update_stats(portfolio)
    portfolio["updated_at"] = now_bj().isoformat()
    portfolio["last_trade_date"] = date_str

    log(f"清算完成 | 现金 {portfolio['cash']:.2f} | 总权益 {equity:.2f} | 持仓 {len(portfolio['positions'])} 只")
    return portfolio


def main() -> int:
    log("=" * 60)
    log("开始执行【虚拟实盘交易引擎】")
    log("=" * 60)

    try:
        port_path = DATA_DIR / "portfolio.json"
        portfolio = load_json(port_path)
        if not isinstance(portfolio, dict) or "cash" not in portfolio:
            log("初始化新虚拟账户 100,000 元")
            portfolio = init_portfolio()

        portfolio.setdefault("positions", [])
        portfolio.setdefault("closed_trades", [])
        portfolio.setdefault("trades", [])
        portfolio.setdefault("all_trades", [])
        portfolio.setdefault("equity_curve", [])
        init_cap = _to_float(portfolio.get("init_capital", portfolio.get("initial_capital")), INIT_CAPITAL)
        portfolio["init_capital"] = init_cap
        portfolio["initial_capital"] = init_cap

        portfolio = run_daily(portfolio)
        save_json(portfolio, port_path)

        stats = portfolio.get("stats", {})
        log(
            f"累计平仓 {stats.get('total_trades', 0)} 笔 | "
            f"胜率 {stats.get('win_rate', 0)}% | "
            f"盈亏比 {stats.get('profit_loss_ratio', 0)} | "
            f"总收益率 {portfolio.get('total_return_pct', 0)}%"
        )
        log("虚拟实盘任务完成")
        return 0
    except Exception as e:
        log(f"任务异常: {e}")
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())