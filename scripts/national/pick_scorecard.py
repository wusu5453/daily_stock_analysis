#!/usr/bin/env python3
"""选股雷达（picks / breakout）前向记分卡。

背景
----
05-pick-breakout.yml 每个交易日 17:00 产出 pick-data.json / breakout-data.json，但只保留最新一份，
无法回答「这套规则到底有没有超额」。本脚本做两件事：

  1. 把历史记录（pick_history.jsonl / breakout_history.jsonl，由 build_pick.py 每次追加）里的
     每期入选股，用腾讯前复权日线回填 T+1 / T+5 / T+10 收益与相对中证1000 的超额，写回各自 evals；
  2. 输出 data/national/pick_scorecard.json（两条策略各自汇总 + 逐日明细），供 StarDeck 策略对比页读取。

口径与 Top10 记分卡（scripts/top10_scorecard.py）保持一致：
  - 数据日 D 收盘后出票 → D 之后第一个交易日**开盘价**入场；
  - T+1 / T+5 / T+10 收盘结算；
  - 基准 sh000852（中证1000）；未计交易成本、印花税、滑点；未剔除一字板买不进；
  - 0 只命中的交易日也记录（n=0），避免「只统计有票的日子」带来的偏差。

Usage:
    python scripts/national/pick_scorecard.py --dir data/national
    python scripts/national/pick_scorecard.py --dir data/national --offline   # 只重算汇总，不联网
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# 复用 Top10 记分卡的行情抓取与口径常量
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from top10_scorecard import CST, DEFAULT_BENCHMARK, HORIZONS, _ret, fetch_daily_bars  # noqa: E402

IDX = {"d1": 0, "d5": 4, "d10": 9}
STRATEGIES = (("pick", "选股雷达·精选", "pick_history.jsonl"),
              ("breakout", "底部横盘突破", "breakout_history.jsonl"))


def _now() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M")


def load_history(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("asOf"):
            rows.append(obj)
    rows.sort(key=lambda r: r["asOf"])
    return rows


def save_history(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _complete(ev: Dict[str, Any]) -> bool:
    return all(ev.get(k) is not None for k, _ in HORIZONS) or ev.get("status") in ("expired", "no_entry_bar")


def evaluate_record(rec: Dict[str, Any], bench_by_date: Dict[str, List[Any]], tdays: List[str],
                    benchmark: str, offline: bool) -> bool:
    """为单条记录补齐 evals（每个代码 + 基准），返回是否有变化。"""
    evals: Dict[str, Any] = rec.get("evals") or {}
    changed = False
    as_of = rec["asOf"]
    try:
        d0 = datetime.strptime(as_of, "%Y-%m-%d").date()
    except ValueError:
        return False
    if (datetime.now(CST).date() - d0).days > 60:
        for code in rec.get("codes") or []:
            if code not in evals:
                evals[code] = {"status": "expired"}
                changed = True
        rec["evals"] = evals
        return changed

    codes = rec.get("codes") or []
    pending = [c for c in codes if not _complete(evals.get(c) or {})]
    bench_pending = not _complete(evals.get(benchmark) or {})
    if not pending and not bench_pending:
        return False
    if offline or not tdays:
        return False

    entry_date = tdays[0]
    today = datetime.now(CST).strftime("%Y-%m-%d")

    if bench_pending:
        b0 = bench_by_date.get(entry_date)
        if b0:
            ev_b: Dict[str, Any] = {"status": "ok", "entry_date": entry_date, "entry_open": round(b0[1], 4)}
            for key, _ in HORIZONS:
                idx = IDX[key]
                if len(tdays) > idx and tdays[idx] in bench_by_date:
                    ev_b[key] = _ret(bench_by_date[tdays[idx]][2], b0[1])
                else:
                    ev_b[key] = None
            ev_b["updated"] = today
            evals[benchmark] = ev_b
            changed = True

    if pending:
        def _fetch(code: str) -> Tuple[str, List[List[Any]]]:
            return code, fetch_daily_bars(code, 180)

        with ThreadPoolExecutor(max_workers=6) as pool:
            fetched = dict(pool.map(_fetch, pending))
        for code in pending:
            bars = fetched.get(code) or []
            by_date = {b[0]: b for b in bars}
            eb = by_date.get(entry_date)
            if not eb:
                if len(tdays) > 10:
                    evals[code] = {"status": "no_entry_bar", "entry_date": entry_date, "updated": today}
                    changed = True
                continue
            ev_c: Dict[str, Any] = {"status": "ok", "entry_date": entry_date, "entry_open": round(eb[1], 4)}
            for key, _ in HORIZONS:
                idx = IDX[key]
                if len(tdays) > idx and tdays[idx] in by_date:
                    ev_c[key] = _ret(by_date[tdays[idx]][2], eb[1])
                else:
                    ev_c[key] = None
            ev_c["updated"] = today
            if evals.get(code) != ev_c:
                evals[code] = ev_c
                changed = True

    rec["evals"] = evals
    return changed


def _mean(xs: List[float]) -> Optional[float]:
    return sum(xs) / len(xs) if xs else None


def _stats(obs: List[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, label in HORIZONS:
        vals = [o[key] for o in obs if o.get(key) is not None]
        exc = [o[key + "_excess"] for o in obs if o.get(key + "_excess") is not None]
        bench_vals = [o[key + "_bench"] for o in obs if o.get(key + "_bench") is not None]
        out[key] = {
            "label": label,
            "n": len(vals),
            "mean": round(_mean(vals), 6) if vals else None,
            "win_rate": round(sum(1 for v in vals if v > 0) / len(vals), 4) if vals else None,
            "bench_mean": round(_mean(bench_vals), 6) if bench_vals else None,
            "excess_mean": round(_mean(exc), 6) if exc else None,
            "excess_win_rate": round(sum(1 for v in exc if v > 0) / len(exc), 4) if exc else None,
        }
    return out


def summarize(rows: List[Dict[str, Any]], benchmark: str) -> Dict[str, Any]:
    obs: List[Dict[str, Any]] = []
    days: List[Dict[str, Any]] = []
    for rec in rows:
        evals = rec.get("evals") or {}
        bench = evals.get(benchmark) or {}
        codes = rec.get("codes") or []
        names = rec.get("names") or [""] * len(codes)
        day_obs: List[Dict[str, Any]] = []
        for i, code in enumerate(codes):
            ev = evals.get(code) or {}
            if ev.get("status") != "ok":
                continue
            row: Dict[str, Any] = {"asOf": rec["asOf"], "code": code,
                                   "name": names[i] if i < len(names) else ""}
            for key, _ in HORIZONS:
                r = ev.get(key)
                b = bench.get(key)
                row[key] = r
                row[key + "_bench"] = b
                row[key + "_excess"] = round(r - b, 6) if (r is not None and b is not None) else None
            day_obs.append(row)
            obs.append(row)
        day = {"asOf": rec["asOf"], "n": len(codes), "evaluated": len(day_obs), "horizons": _stats(day_obs)}
        days.append(day)
    pending = sum(1 for d in days if d["evaluated"] == 0 and d["n"] > 0)
    return {
        "nDates": len(rows),
        "nObs": len(obs),
        "pendingDates": pending,
        "horizons": _stats(obs),
        "days": days,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="data/national", help="数据目录（history 与 scorecard 都在这里）")
    ap.add_argument("--benchmark", default=DEFAULT_BENCHMARK)
    ap.add_argument("--offline", action="store_true", help="不联网，只用已有 evals 重算汇总")
    args = ap.parse_args()

    base = Path(args.dir)
    bench_by_date: Dict[str, List[Any]] = {}
    tdays: List[str] = []
    if not args.offline:
        bench_bars = fetch_daily_bars(args.benchmark, 180)
        if not bench_bars:
            print("[WARN] 基准日线获取失败，改为 offline 汇总", file=sys.stderr)
        bench_by_date = {b[0]: b for b in bench_bars}
        all_days = [b[0] for b in bench_bars]

    result: Dict[str, Any] = {
        "updatedAt": _now(),
        "benchmark": args.benchmark,
        "note": ("数据日 asOf 收盘后出票 → 次日开盘价入场，T+1/T+5/T+10 收盘结算；"
                 "超额 = 个股收益 − 中证1000 同窗口收益；未计成本滑点。"),
    }

    for key, label, fname in STRATEGIES:
        path = base / fname
        rows = load_history(path)
        total_changed = 0
        for rec in rows:
            if not bench_by_date or not all_days:
                continue
            t = [d for d in all_days if d > rec["asOf"]]
            if evaluate_record(rec, bench_by_date, t, args.benchmark, False):
                total_changed += 1
        if total_changed:
            save_history(path, rows)
        summary = summarize(rows, args.benchmark)
        summary["label"] = label
        result[key] = summary
        print(f"[{key}] dates={summary['nDates']} obs={summary['nObs']} "
              f"d1_n={summary['horizons']['d1']['n']} d5_n={summary['horizons']['d5']['n']} "
              f"changed={total_changed}")

    out = base / "pick_scorecard.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[OK] {out} updatedAt={result['updatedAt']}")


if __name__ == "__main__":
    main()
