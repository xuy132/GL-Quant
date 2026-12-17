#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
早盘竞价排雷脚本 (Task B)
运行时间：每个交易日 09:26 北京时间 (UTC 01:26)
功能：读取昨日 plan.json，检查名称风险 + 集合竞价开盘涨跌幅（东财优先，限流自动切新浪 stock_zh_a_spot_sina 兜底，必要时历史线降级），输出安全名单
输出：data/morning_check.json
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

# 排雷阈值
LOW_OPEN_THRESHOLD = -3.0   # 低开超过 -3% 剔除
HIGH_OPEN_THRESHOLD = 7.0   # 高开超过 7% 剔除（追高风险）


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


def _to_float(val: Any) -> Optional[float]:
    try:
        if val is None or pd.isna(val):
            return None
        f = float(val)
        return None if pd.isna(f) else f
    except Exception:
        return None


@retry(
    stop=stop_after_attempt(2),
    wait=wait_exponential(multiplier=1.5, min=2, max=6),
    retry=retry_if_not_exception_type((ValueError, AttributeError)),
    reraise=True,
)
def safe_ak_call(func, *args, **kwargs):
    time.sleep(0.8)
    return func(*args, **kwargs)


def load_plan() -> Dict[str, Any]:
    path = DATA_DIR / "plan.json"
    if not path.exists():
        log("plan.json 不存在，返回空")
        return {"candidates": [], "status": "no_plan"}
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return {"candidates": [], "status": "empty_plan"}
        return json.loads(raw)
    except Exception as e:
        log(f"读取 plan.json 失败: {e}")
        return {"candidates": [], "status": "invalid_plan"}


def _fetch_snapshot_em() -> pd.DataFrame:
    import akshare as ak

    log("尝试通过【东方财富】获取早盘/实时快照...")
    df = safe_ak_call(ak.stock_zh_a_spot_em)
    if df is None or df.empty:
        raise RuntimeError("东方财富 stock_zh_a_spot_em 返回空")
    df = df.rename(columns={
        "代码": "code",
        "名称": "name",
        "最新价": "price",
        "涨跌幅": "pct_chg",
        "今开": "open",
        "昨收": "pre_close",
        "最高": "high",
        "最低": "low",
        "成交额": "amount",
    })
    df["code"] = df["code"].map(_clean_code)
    return df


def _fetch_snapshot_sina() -> pd.DataFrame:
    import akshare as ak

    log("东方财富不可用，自动切换【新浪财经 stock_zh_a_spot_sina】兜底获取沪深A股快照...")
    df = safe_ak_call(ak.stock_zh_a_spot_sina)
    if df is None or df.empty:
        raise RuntimeError("新浪财经 stock_zh_a_spot_sina 返回空")
    df = df.rename(columns={
        "代码": "raw_code",
        "名称": "name",
        "最新价": "price",
        "涨跌幅": "pct_chg",
        "今开": "open",
        "昨收": "pre_close",
        "最高": "high",
        "最低": "low",
        "成交额": "amount",
    })
    df["code"] = df["raw_code"].map(_clean_code)
    return df


def _fetch_fallback_bar_sina(code: str) -> Optional[Dict[str, Any]]:
    """快照接口均不可用时的最后兜底：通过新浪历史日线接口取最近 2 根日线估算"""
    import akshare as ak

    clean = _clean_code(code)
    prefix_sym = _to_prefix_symbol(clean)
    try:
        df = safe_ak_call(ak.stock_zh_a_hist_sina, symbol=prefix_sym)
        if df is None or df.empty:
            return None
        df = df.reset_index()
        date_col = "date" if "date" in df.columns else df.columns[0]
        df["date"] = pd.to_datetime(df[date_col], errors="coerce")
        df = df.dropna(subset=["date"]).sort_values("date").reset_index(drop=True)
        if df.empty:
            return None

        last_row = df.iloc[-1]
        prev_close = _to_float(df.iloc[-2]["close"]) if len(df) >= 2 else None
        opn = _to_float(last_row.get("open"))
        close_p = _to_float(last_row.get("close"))
        amt = _to_float(last_row.get("amount")) or 0.0

        open_pct: Optional[float] = None
        if prev_close and prev_close > 0 and opn and opn > 0:
            open_pct = round((opn / prev_close - 1.0) * 100.0, 2)

        return {
            "name": "",
            "price": close_p,
            "open": opn,
            "pre_close": prev_close,
            "open_pct": open_pct,
            "pct_chg": open_pct,
            "amount": amt,
            "source": "hist_sina_fallback",
        }
    except Exception:
        return None


def get_auction_snapshot(codes: List[str]) -> Dict[str, Dict[str, Any]]:
    """获取目标股票的开盘价与涨跌幅快照（东财优先，限流自动切新浪，缺失单票补新浪历史线兜底）"""
    result: Dict[str, Dict[str, Any]] = {}
    target_set = {_clean_code(c) for c in codes if _clean_code(c)}
    if not target_set:
        return result

    df = pd.DataFrame()
    source_used = "eastmoney"
    try:
        df = _fetch_snapshot_em()
    except Exception as e:
        log(f"东方财富快照获取失败（{e}），准备切换新浪兜底")
        try:
            df = _fetch_snapshot_sina()
            source_used = "sina_spot"
        except Exception as e2:
            log(f"新浪财经兜底快照获取也失败: {e2}")
            df = pd.DataFrame()

    if df is not None and not df.empty and "code" in df.columns:
        sub = df[df["code"].isin(target_set)]
        for _, r in sub.iterrows():
            code = str(r["code"])
            pre = _to_float(r.get("pre_close"))
            opn = _to_float(r.get("open"))
            price = _to_float(r.get("price"))
            pct = _to_float(r.get("pct_chg"))
            amount = _to_float(r.get("amount")) or 0.0

            open_pct: Optional[float] = None
            if pre is not None and pre > 0 and opn is not None and opn > 0:
                open_pct = round((opn / pre - 1.0) * 100.0, 2)
            elif pct is not None:
                open_pct = round(pct, 2)

            result[code] = {
                "name": str(r.get("name", "")),
                "price": price,
                "open": opn,
                "pre_close": pre,
                "open_pct": open_pct,
                "pct_chg": pct,
                "amount": amount,
                "source": source_used,
            }

    missing_codes = [c for c in target_set if c not in result]
    for code in missing_codes:
        fb = _fetch_fallback_bar_sina(code)
        if fb is not None:
            result[code] = fb

    return result


def check_name_risks(name: str) -> List[str]:
    """检查证券简称中的常见风险标识；后续可在此接入公告风险接口"""
    risks: List[str] = []
    risk_words = ["ST", "*ST", "退", "暂停", "风险警示"]
    upper_name = (name or "").upper()
    for w in risk_words:
        if w.upper() in upper_name:
            risks.append(f"名称含风险标识: {w}")
    return risks


def run_morning_check(plan: Dict[str, Any]) -> Dict[str, Any]:
    candidates = plan.get("candidates", []) if isinstance(plan, dict) else []
    if not candidates:
        return {
            "generated_at": now_bj().isoformat(),
            "trade_date": now_bj().strftime("%Y-%m-%d"),
            "safe_list": [],
            "rejected": [],
            "safe_count": 0,
            "reject_count": 0,
            "status": "no_candidates",
            "note": "昨日无选股计划或非交易日",
        }

    codes = [_clean_code(c.get("code")) for c in candidates if c.get("code")]
    log(f"待检查标的: {codes}")

    snapshot = get_auction_snapshot(codes)
    safe_list: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []

    for c in candidates:
        code = _clean_code(c.get("code"))
        name = str(c.get("name", ""))
        reasons: List[str] = []

        snap = snapshot.get(code)
        effective_name = name or (snap.get("name", "") if snap else "")
        reasons.extend(check_name_risks(effective_name))

        if not snap:
            reasons.append("无法获取实时/开盘行情数据")
            rejected.append({
                "code": code,
                "name": effective_name,
                "reject_reasons": reasons,
                "original": c,
            })
            continue

        open_pct = snap.get("open_pct")
        if open_pct is not None:
            if open_pct <= LOW_OPEN_THRESHOLD:
                reasons.append(f"大幅低开 {open_pct}% ≤ {LOW_OPEN_THRESHOLD}%")
            elif open_pct >= HIGH_OPEN_THRESHOLD:
                reasons.append(f"高开过多 {open_pct}% ≥ {HIGH_OPEN_THRESHOLD}%（追高风险）")

        if reasons:
            rejected.append({
                "code": code,
                "name": effective_name,
                "reject_reasons": reasons,
                "open_pct": open_pct,
                "snapshot": snap,
                "original": c,
            })
        else:
            item = {
                **c,
                "code": code,
                "name": effective_name,
                "open_pct": open_pct,
                "open_price": snap.get("open"),
                "current_price": snap.get("price"),
                "snapshot_source": snap.get("source"),
                "check_time": now_bj().isoformat(),
                "status": "safe",
            }
            safe_list.append(item)

    safe_list = sorted(safe_list, key=lambda x: float(x.get("score") or 0), reverse=True)

    return {
        "generated_at": now_bj().isoformat(),
        "trade_date": now_bj().strftime("%Y-%m-%d"),
        "plan_date": plan.get("trade_date"),
        "safe_list": safe_list,
        "rejected": rejected,
        "safe_count": len(safe_list),
        "reject_count": len(rejected),
        "status": "ok",
        "thresholds": {
            "low_open": LOW_OPEN_THRESHOLD,
            "high_open": HIGH_OPEN_THRESHOLD,
        },
        "note": "早盘竞价排雷完成，仅供学习研究",
    }


def save_json(data: Dict[str, Any], path: Path) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    log(f"已写入 {path}")


def has_valid_existing_check(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("status") == "ok" and len(data.get("safe_list", [])) > 0
    except Exception:
        return False


def main() -> int:
    log("=" * 60)
    log("开始执行【早盘竞价排雷】任务")
    log("=" * 60)

    out_path = DATA_DIR / "morning_check.json"

    try:
        plan = load_plan()
        result = run_morning_check(plan)

        if result.get("status") == "no_candidates" and has_valid_existing_check(out_path):
            log("当前无新候选且已有有效 morning_check.json，保留历史有效排雷结果")
            return 0

        save_json(result, out_path)
        log(f"安全名单 {result.get('safe_count', 0)} 只，剔除 {result.get('reject_count', 0)} 只")
        for s in result.get("safe_list", []):
            log(f"  PASS {s['code']} {s['name']} score={s.get('score')} open_pct={s.get('open_pct')}")
        for r in result.get("rejected", []):
            log(f"  REJECT {r['code']} {r['name']} reason={r.get('reject_reasons')}")

        log("早盘排雷任务完成")
        return 0
    except Exception as e:
        log(f"任务异常: {e}")
        traceback.print_exc()
        if not out_path.exists():
            fail = {
                "generated_at": now_bj().isoformat(),
                "safe_list": [],
                "rejected": [],
                "status": "error",
                "error": str(e),
            }
            save_json(fail, out_path)
        return 1


if __name__ == "__main__":
    sys.exit(main())