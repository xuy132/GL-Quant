#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
早盘竞价排雷脚本 (Task B)
运行时间：每个交易日 09:26 北京时间 (UTC 01:26)
功能：读取昨日 plan.json，检查隔夜公告 + 集合竞价表现，输出安全名单
输出：data/morning_check.json
"""

from __future__ import annotations

import json
import sys
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
import pytz
from tenacity import retry, stop_after_attempt, wait_exponential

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


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=8))
def safe_ak_call(func, *args, **kwargs):
    time.sleep(0.6)
    return func(*args, **kwargs)


def load_plan() -> Dict[str, Any]:
    path = DATA_DIR / "plan.json"
    if not path.exists():
        log("plan.json 不存在，返回空")
        return {"candidates": [], "status": "no_plan"}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def get_auction_snapshot(codes: List[str]) -> Dict[str, Dict]:
    """
    获取集合竞价/开盘相关快照。
    09:26 后可获取开盘价、涨跌幅等信息。
    使用实时行情接口近似。
    """
    import akshare as ak

    result = {}
    try:
        df = safe_ak_call(ak.stock_zh_a_spot_em)
        if df is None or df.empty:
            return result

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
        df["code"] = df["code"].astype(str)

        for code in codes:
            row = df[df["code"] == code]
            if row.empty:
                continue
            r = row.iloc[0]
            pre = float(r["pre_close"]) if pd.notna(r.get("pre_close")) else None
            opn = float(r["open"]) if pd.notna(r.get("open")) else None
            price = float(r["price"]) if pd.notna(r.get("price")) else None
            pct = float(r["pct_chg"]) if pd.notna(r.get("pct_chg")) else None

            # 开盘涨跌幅
            open_pct = None
            if pre and opn and pre > 0:
                open_pct = round((opn / pre - 1) * 100, 2)

            result[code] = {
                "name": str(r["name"]),
                "price": price,
                "open": opn,
                "pre_close": pre,
                "open_pct": open_pct,
                "pct_chg": pct,
                "amount": float(r["amount"]) if pd.notna(r.get("amount")) else 0,
            }
    except Exception as e:
        log(f"获取实时行情失败: {e}")
    return result


def check_announcements(code: str, name: str) -> List[str]:
    """
    检查近期公告风险关键词（简化版）。
    真实环境可对接巨潮/东方财富公告接口。
    这里做关键词+近期异常波动粗检。
    """
    risks = []
    # 名称本身含风险词
    risk_words = ["ST", "退", "*ST", "暂停"]
    for w in risk_words:
        if w in name:
            risks.append(f"名称含风险标识: {w}")

    # 可扩展：调用 ak.stock_notice_report 等
    try:
        import akshare as ak
        # 近几日公告标题粗查（接口可能变动，做好容错）
        # 此处仅示例，失败不影响主流程
        pass
    except Exception:
        pass
    return risks


def run_morning_check(plan: Dict) -> Dict[str, Any]:
    candidates = plan.get("candidates", [])
    if not candidates:
        return {
            "generated_at": now_bj().isoformat(),
            "trade_date": now_bj().strftime("%Y-%m-%d"),
            "safe_list": [],
            "rejected": [],
            "status": "no_candidates",
            "note": "昨日无选股计划或非交易日",
        }

    codes = [c["code"] for c in candidates]
    log(f"待检查标的: {codes}")

    snapshot = get_auction_snapshot(codes)
    safe_list = []
    rejected = []

    for c in candidates:
        code = c["code"]
        name = c.get("name", "")
        reasons = []

        # 1. 公告/名称风险
        ann_risks = check_announcements(code, name)
        reasons.extend(ann_risks)

        snap = snapshot.get(code)
        if not snap:
            reasons.append("无法获取实时行情数据")
            rejected.append({
                "code": code,
                "name": name,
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

        # 2. 成交额异常低（开盘后仍极低可能流动性问题）
        if snap.get("amount", 0) < 5_000_000 and open_pct is not None:
            # 仅作提示，不强制剔除
            pass

        if reasons:
            rejected.append({
                "code": code,
                "name": name,
                "reject_reasons": reasons,
                "open_pct": open_pct,
                "snapshot": snap,
                "original": c,
            })
        else:
            # 通过
            item = {
                **c,
                "open_pct": open_pct,
                "open_price": snap.get("open"),
                "current_price": snap.get("price"),
                "check_time": now_bj().isoformat(),
                "status": "safe",
            }
            safe_list.append(item)

    # 按原评分排序
    safe_list = sorted(safe_list, key=lambda x: x.get("score", 0), reverse=True)

    result = {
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
    return result


def save_json(data: Dict, path: Path) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    log(f"已写入 {path}")


def main():
    log("=" * 60)
    log("开始执行【早盘竞价排雷】任务")
    log("=" * 60)

    try:
        plan = load_plan()
        result = run_morning_check(plan)
        save_json(result, DATA_DIR / "morning_check.json")

        log(f"安全名单 {result.get('safe_count', 0)} 只，剔除 {result.get('reject_count', 0)} 只")
        for s in result.get("safe_list", []):
            log(f"  PASS {s['code']} {s['name']} score={s.get('score')}")
        for r in result.get("rejected", []):
            log(f"  REJECT {r['code']} {r['name']} reason={r.get('reject_reasons')}")

        log("早盘排雷任务完成")
        return 0
    except Exception as e:
        log(f"任务异常: {e}")
        traceback.print_exc()
        fail = {
            "generated_at": now_bj().isoformat(),
            "safe_list": [],
            "rejected": [],
            "status": "error",
            "error": str(e),
        }
        save_json(fail, DATA_DIR / "morning_check.json")
        return 1


if __name__ == "__main__":
    sys.exit(main())
