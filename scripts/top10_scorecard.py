#!/usr/bin/env python3
"""Top10 前向记分卡 — 记录每日选股并跟踪 T+1 / T+5 / T+10 真实收益。

用途：
  1. 把每次 Top10 选股结果追加到 data/top10_history.jsonl（同一选股日重跑则整体替换）；
  2. 用腾讯日线接口（前复权，无需 key）补齐每只票在选股日之后的走势；
  3. 以「选股日下一交易日开盘价」为入场价，统计 T+1/T+5/T+10 收盘收益、胜率、
     相对基准（默认中证1000 sh000852）的超额，并输出总分与按月汇总。

假设（报告中同步声明，避免自欺）：
  - 入场：选股日之后第一个交易日的开盘价（选股日 17:00 盘后出票，次日开盘才可买）；
  - 卖出：入场日起第 1 / 5 / 10 个交易日的收盘价；
  - 未计交易成本、印花税、滑点；未处理一字涨停买不进 / 停牌卖不出的情况；
  - 行情为前复权（qfq），除权除息按复权价处理。

Usage:
    python scripts/top10_scorecard.py --record data/top10_latest.json \
        --history data/top10_history.jsonl --output-dir data
    python scripts/top10_scorecard.py --offline            # 只汇总已有 evals，不联网
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CST = timezone(timedelta(hours=8))
HORIZONS = (("d1", "T+1"), ("d5", "T+5"), ("d10", "T+10"))
DEFAULT_BENCHMARK = "sh000852"  # 中证1000，贴近 50~1000 亿中小盘候选池
KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,{cnt},qfq"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"


# ---------------------------------------------------------------------------
# 行情
# ---------------------------------------------------------------------------
def _symbol(code: str) -> str:
    """6 位 A 股代码 → 腾讯 symbol（sh/sz 前缀）。"""
    code = code.strip()
    if code.startswith(("sh", "sz", "bj")):
        return code
    return ("sh" if code.startswith(("6", "9", "5")) else "sz") + code


def fetch_daily_bars(symbol: str, count: int = 180) -> List[List[Any]]:
    """拉取前复权日线，返回 [[date, open, close, high, low, volume], ...] 按日期升序。"""
    url = KLINE_URL.format(sym=_symbol(symbol), cnt=count)
    last_err: Optional[Exception] = None
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
            node = (payload.get("data") or {}).get(_symbol(symbol)) or {}
            if not isinstance(node, dict):
                raise ValueError(f"bad kline payload for {symbol}")
            rows = node.get("qfqday") or node.get("day") or []
            bars: List[List[Any]] = []
            for r in rows:
                if not isinstance(r, (list, tuple)) or len(r) < 3:
                    continue
                bars.append([str(r[0]), float(r[1]), float(r[2])])
            bars.sort(key=lambda b: b[0])
            return bars
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt == 0:
                time.sleep(1.5)
    print(f"[warn] 拉取 {symbol} 日线失败: {last_err}", file=sys.stderr)
    return []


# ---------------------------------------------------------------------------
# 历史读写
# ---------------------------------------------------------------------------
def load_history(path: Path) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    if not path.exists():
        return entries
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("pick_date"):
            entries.append(obj)
    entries.sort(key=lambda e: e["pick_date"])
    return entries


def save_history(path: Path, entries: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries)
    path.write_text(text, encoding="utf-8")


def record_pick(history_path: Path, record_path: Path, history: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """把本次 top10_latest.json 记录进历史（同 pick_date 覆盖）。"""
    if not record_path.exists():
        print(f"[warn] 未找到选股结果 {record_path}，跳过记录", file=sys.stderr)
        return None
    data = json.loads(record_path.read_text(encoding="utf-8"))
    meta = data.get("meta") or {}
    picks = data.get("picks") or []
    if not picks:
        print("[warn] 选股结果为空，跳过记录", file=sys.stderr)
        return None

    now = datetime.now(CST)
    pick_date = os.getenv("TOP10_PICK_DATE", "").strip() or now.strftime("%Y-%m-%d")
    entry = {
        "pick_date": pick_date,
        "recorded_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "generated_at": meta.get("generated_at", ""),
        "trigger": os.getenv("GITHUB_EVENT_NAME", "manual"),
        "codes": [str(p.get("code", "")).zfill(6) for p in picks if p.get("code")],
        "names": [str(p.get("name", "")) for p in picks],
        "scores": {str(p.get("code", "")).zfill(6): round(float(p.get("score", 0) or 0), 2) for p in picks},
        "llm_used": bool(meta.get("llm_used")),
        "llm_model": meta.get("llm_model", ""),
        "pool_size": meta.get("pool_size"),
        "pool_query": meta.get("pool_query", ""),
        "evals": {},
    }
    # 同一天重跑：用最新一次结果替换，保留已有行情评测（同一批代码的评测会在下一步重算）
    history = [e for e in history if e.get("pick_date") != pick_date]
    history.append(entry)
    history.sort(key=lambda e: e["pick_date"])
    save_history(history_path, history)
    print(f"[record] {pick_date} 记录 Top{len(entry['codes'])}: {','.join(entry['codes'])}")
    return entry


# ---------------------------------------------------------------------------
# 评测
# ---------------------------------------------------------------------------
def _ret(close: float, entry: float) -> Optional[float]:
    if entry and entry > 0 and close > 0:
        return round(close / entry - 1.0, 6)
    return None


def evaluate_entry(entry: Dict[str, Any], benchmark: str, offline: bool) -> bool:
    """为单条历史记录补齐 evals；返回是否有变化。"""
    pick_date = entry["pick_date"]
    evals: Dict[str, Any] = entry.get("evals") or {}
    changed = False

    # 超过 60 天仍未补齐的，标记 expired 不再浪费请求
    try:
        pd = datetime.strptime(pick_date, "%Y-%m-%d").date()
    except ValueError:
        return False
    if (datetime.now(CST).date() - pd).days > 60:
        for code in entry.get("codes", []):
            if code not in evals:
                evals[code] = {"status": "expired"}
                changed = True
        entry["evals"] = evals
        return changed

    def _complete(code: str) -> bool:
        ev = evals.get(code) or {}
        return all(ev.get(k) is not None for k, _ in HORIZONS) or ev.get("status") in ("expired", "no_entry_bar")

    pending = [c for c in entry.get("codes", []) if not _complete(c)]
    bench_pending = benchmark not in evals or not _complete(benchmark)
    if not pending and not bench_pending:
        return False
    if offline:
        return False

    # 基准日线同时充当交易日历
    bench_bars = fetch_daily_bars(benchmark, 180)
    if not bench_bars:
        return False
    bench_by_date = {b[0]: b for b in bench_bars}
    tdays = [b[0] for b in bench_bars if b[0] > pick_date]
    if not tdays:
        return False  # 还没有选股日之后的交易日，待揭晓
    entry_date = tdays[0]

    # 基准评测
    if bench_pending:
        b0 = bench_by_date.get(entry_date)
        if b0:
            ev_b: Dict[str, Any] = {"status": "ok", "entry_date": entry_date, "entry_open": round(b0[1], 4)}
            for key, _ in HORIZONS:
                idx = {"d1": 0, "d5": 4, "d10": 9}[key]
                if len(tdays) > idx and tdays[idx] in bench_by_date:
                    ev_b[key] = _ret(bench_by_date[tdays[idx]][2], b0[1])
                else:
                    ev_b[key] = None
            ev_b["updated"] = datetime.now(CST).strftime("%Y-%m-%d")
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
                # 选股日次日停牌/未上市/代码异常
                if len(tdays) > 10:
                    evals[code] = {"status": "no_entry_bar", "entry_date": entry_date,
                                   "updated": datetime.now(CST).strftime("%Y-%m-%d")}
                    changed = True
                continue
            ev_c: Dict[str, Any] = {"status": "ok", "entry_date": entry_date, "entry_open": round(eb[1], 4)}
            for key, _ in HORIZONS:
                idx = {"d1": 0, "d5": 4, "d10": 9}[key]
                if len(tdays) > idx and tdays[idx] in by_date:
                    ev_c[key] = _ret(by_date[tdays[idx]][2], eb[1])
                else:
                    ev_c[key] = None
            ev_c["updated"] = datetime.now(CST).strftime("%Y-%m-%d")
            if evals.get(code) != ev_c:
                evals[code] = ev_c
                changed = True

    entry["evals"] = evals
    return changed


# ---------------------------------------------------------------------------
# 统计与渲染
# ---------------------------------------------------------------------------
def _mean(xs: List[float]) -> Optional[float]:
    return sum(xs) / len(xs) if xs else None


def _pct(v: Optional[float]) -> str:
    if v is None:
        return "—"
    return f"{v * 100:+.2f}%"


def collect_observations(history: List[Dict[str, Any]], benchmark: str) -> List[Dict[str, Any]]:
    """展平成个股×选股日 的观测记录。"""
    obs: List[Dict[str, Any]] = []
    for entry in history:
        evals = entry.get("evals") or {}
        bench = evals.get(benchmark) or {}
        for i, code in enumerate(entry.get("codes", [])):
            ev = evals.get(code) or {}
            if ev.get("status") != "ok":
                continue
            row: Dict[str, Any] = {
                "pick_date": entry["pick_date"],
                "month": entry["pick_date"][:7],
                "code": code,
                "name": (entry.get("names") or [""] * (i + 1))[i] if i < len(entry.get("names") or []) else "",
                "rank": i + 1,
            }
            for key, _ in HORIZONS:
                r = ev.get(key)
                b = bench.get(key)
                row[key] = r
                row[key + "_bench"] = b
                row[key + "_excess"] = round(r - b, 6) if (r is not None and b is not None) else None
            obs.append(row)
    return obs


def summarize(obs: List[Dict[str, Any]], rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"horizons": {}, "groups": {}}
    for key, label in HORIZONS:
        vals = [o[key] for o in obs if o.get(key) is not None]
        exc = [o[key + "_excess"] for o in obs if o.get(key + "_excess") is not None]
        bench_vals = [o[key + "_bench"] for o in obs if o.get(key + "_bench") is not None]
        out["horizons"][key] = {
            "label": label,
            "n": len(vals),
            "mean": round(_mean(vals), 6) if vals else None,
            "median": round(sorted(vals)[len(vals) // 2], 6) if vals else None,
            "win_rate": round(sum(1 for v in vals if v > 0) / len(vals), 4) if vals else None,
            "bench_mean": round(_mean(bench_vals), 6) if bench_vals else None,
            "excess_mean": round(_mean(exc), 6) if exc else None,
            "excess_win_rate": round(sum(1 for v in exc if v > 0) / len(exc), 4) if exc else None,
            "best": round(max(vals), 6) if vals else None,
            "worst": round(min(vals), 6) if vals else None,
        }

    months = sorted({o["month"] for o in obs})
    for month in months:
        mrows = [o for o in obs if o["month"] == month]
        msum: Dict[str, Any] = {"n": len(mrows), "dates": len({o["pick_date"] for o in mrows})}
        for key, _ in HORIZONS:
            vals = [o[key] for o in mrows if o.get(key) is not None]
            exc = [o[key + "_excess"] for o in mrows if o.get(key + "_excess") is not None]
            msum[key] = round(_mean(vals), 6) if vals else None
            msum[key + "_excess"] = round(_mean(exc), 6) if exc else None
            msum[key + "_n"] = len(vals)
        out["groups"][month] = msum

    # 按排名（1~10）看因子分高低是否有效
    by_rank: Dict[str, Any] = {}
    for rank in range(1, 11):
        rrows = [o for o in obs if o.get("rank") == rank]
        vals = [o["d1"] for o in rrows if o.get("d1") is not None]
        vals5 = [o["d5"] for o in rrows if o.get("d5") is not None]
        if vals or vals5:
            by_rank[str(rank)] = {
                "n": len(vals),
                "d1_mean": round(_mean(vals), 6) if vals else None,
                "d5_mean": round(_mean(vals5), 6) if vals5 else None,
            }
    out["by_rank"] = by_rank
    return out


def render_markdown(history: List[Dict[str, Any]], summary: Dict[str, Any], benchmark: str,
                    obs: List[Dict[str, Any]], now_str: str) -> str:
    lines: List[str] = []
    lines.append(f"# Top10 前向记分卡 · 更新于 {now_str}")
    lines.append("")
    lines.append("> 口径：选股日之后第一个交易日**开盘价**入场，持有到 T+1 / T+5 / T+10 个交易日**收盘**；"
                 f"基准 = `{benchmark}`（中证1000）；未计交易成本与滑点，未剔除一字板买不进的情形。")
    lines.append("")
    n_dates = len(history)
    n_obs = len(obs)
    lines.append(f"- 已记录选股日：**{n_dates}** 天；已有可评测个股样本：**{n_obs}** 条")
    lines.append("")

    lines.append("## 一、总体表现（全部历史样本）")
    lines.append("")
    lines.append("| 持有期 | 样本数 | 平均收益 | 中位数 | 胜率 | 基准平均 | 平均超额 | 跑赢基准率 | 最好 | 最差 |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for key, label in HORIZONS:
        h = summary["horizons"][key]
        win = f"{h['win_rate'] * 100:.1f}%" if h["win_rate"] is not None else "—"
        exc_win = f"{h['excess_win_rate'] * 100:.1f}%" if h["excess_win_rate"] is not None else "—"
        lines.append(
            f"| {label} | {h['n']} | {_pct(h['mean'])} | {_pct(h['median'])} | "
            f"{win} | {_pct(h['bench_mean'])} | {_pct(h['excess_mean'])} | "
            f"{exc_win} | {_pct(h['best'])} | {_pct(h['worst'])} |"
        )
    lines.append("")
    if n_obs == 0:
        lines.append("⚠️ 还没有任何可评测样本（需等选股日之后出现至少 1 个交易日）。")
        lines.append("")
    else:
        lines.append("样本少于 30 条时结论不具备统计意义，仅作记录。")
        lines.append("")

    lines.append("## 二、最新一期明细")
    lines.append("")
    latest = None
    for entry in reversed(history):
        evals = entry.get("evals") or {}
        if any((evals.get(c) or {}).get("status") == "ok" for c in entry.get("codes", [])):
            latest = entry
            break
    if latest is None:
        last = history[-1] if history else None
        if last:
            lines.append(f"选股日 `{last['pick_date']}`：{', '.join(f'{c} {n}' for c, n in zip(last['codes'], last.get('names', [])))}")
            lines.append("")
            lines.append("⏳ 选股日之后尚无交易日，T+1 / T+5 / T+10 待揭晓。")
            lines.append("")
    else:
        evals = latest.get("evals") or {}
        bench = evals.get(benchmark) or {}
        lines.append(f"选股日 `{latest['pick_date']}`（入场日 {evals.get(benchmark, {}).get('entry_date') or '—'}，"
                     f"基准 {_pct(bench.get('d1'))} / {_pct(bench.get('d5'))} / {_pct(bench.get('d10'))}）")
        lines.append("")
        lines.append("| 排名 | 代码 | 名称 | 入场价 | T+1 | T+5 | T+10 |")
        lines.append("|---:|---|---|---:|---:|---:|---:|")
        for i, code in enumerate(latest["codes"]):
            ev = evals.get(code) or {}
            name = (latest.get("names") or [""] * (i + 1))[i]
            if ev.get("status") != "ok":
                status = {"no_entry_bar": "次日停牌/无行情", "expired": "已过期"}.get(ev.get("status", ""), "待揭晓")
                lines.append(f"| {i+1} | {code} | {name} | — | {status} | {status} | {status} |")
                continue
            lines.append(
                f"| {i+1} | {code} | {name} | {ev.get('entry_open', '—')} | "
                f"{_pct(ev.get('d1')) if ev.get('d1') is not None else '待揭晓'} | "
                f"{_pct(ev.get('d5')) if ev.get('d5') is not None else '待揭晓'} | "
                f"{_pct(ev.get('d10')) if ev.get('d10') is not None else '待揭晓'} |"
            )
        lines.append("")

    lines.append("## 三、按月汇总")
    lines.append("")
    if summary["groups"]:
        lines.append("| 月份 | 选股日数 | 样本数 | T+1 均值 | T+1 超额 | T+5 均值 | T+5 超额 | T+10 均值 | T+10 超额 |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        for month, m in summary["groups"].items():
            lines.append(
                f"| {month} | {m['dates']} | {m['n']} | {_pct(m['d1'])} | {_pct(m['d1_excess'])} | "
                f"{_pct(m['d5'])} | {_pct(m['d5_excess'])} | {_pct(m['d10'])} | {_pct(m['d10_excess'])} |"
            )
        lines.append("")
    else:
        lines.append("暂无。")
        lines.append("")

    if summary.get("by_rank"):
        lines.append("## 四、排名分组（因子分越高是否越强）")
        lines.append("")
        lines.append("| 排名 | 样本数 | T+1 均值 | T+5 均值 |")
        lines.append("|---:|---:|---:|---:|")
        for rank in sorted(summary["by_rank"], key=lambda x: int(x)):
            r = summary["by_rank"][rank]
            lines.append(f"| {rank} | {r['n']} | {_pct(r['d1_mean'])} | {_pct(r['d5_mean'])} |")
        lines.append("")

    lines.append("## 五、最近记录")
    lines.append("")
    lines.append("| 选股日 | 代码 | 名称 | T+1 | T+5 | T+10 | T+1 超额 |")
    lines.append("|---|---|---|---:|---:|---:|---:|")
    for entry in list(reversed(history))[:24]:
        evals = entry.get("evals") or {}
        bench = evals.get(benchmark) or {}
        for i, code in enumerate(entry.get("codes", [])):
            ev = evals.get(code) or {}
            name = (entry.get("names") or [""] * (i + 1))[i] if i < len(entry.get("names") or []) else ""
            if ev.get("status") == "ok":
                d1 = _pct(ev.get("d1")) if ev.get("d1") is not None else "待揭晓"
                d5 = _pct(ev.get("d5")) if ev.get("d5") is not None else "待揭晓"
                d10 = _pct(ev.get("d10")) if ev.get("d10") is not None else "待揭晓"
                exc = "—"
                if ev.get("d1") is not None and bench.get("d1") is not None:
                    exc = _pct(ev["d1"] - bench["d1"])
                lines.append(f"| {entry['pick_date']} | {code} | {name} | {d1} | {d5} | {d10} | {exc} |")
            else:
                status = "次日停牌/无行情" if ev.get("status") == "no_entry_bar" else "待揭晓"
                lines.append(f"| {entry['pick_date']} | {code} | {name} | {status} | {status} | {status} | — |")
    lines.append("")
    lines.append("> 本记分卡由脚本自动生成，仅为策略有效性跟踪，不构成投资建议。")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Top10 前向记分卡")
    ap.add_argument("--record", default="data/top10_latest.json", help="本次选股结果（为空则不记录）")
    ap.add_argument("--history", default="data/top10_history.jsonl")
    ap.add_argument("--output-dir", default="data")
    ap.add_argument("--benchmark", default=os.getenv("TOP10_BENCHMARK", DEFAULT_BENCHMARK))
    ap.add_argument("--offline", action="store_true", help="不联网，仅汇总已有 evals")
    args = ap.parse_args()

    history_path = Path(args.history)
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    history = load_history(history_path)

    if args.record and Path(args.record).exists() and not args.offline:
        record_pick(history_path, Path(args.record), history)
        history = load_history(history_path)

    if not history:
        print("[info] 历史为空，生成空记分卡")

    changed = False
    if not args.offline:
        for entry in history:
            try:
                if evaluate_entry(entry, args.benchmark, offline=False):
                    changed = True
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] 评测 {entry.get('pick_date')} 失败: {exc}", file=sys.stderr)
        if changed:
            save_history(history_path, history)

    obs = collect_observations(history, args.benchmark)
    summary = summarize(obs, history)
    now_str = datetime.now(CST).strftime("%Y-%m-%d %H:%M")

    md = render_markdown(history, summary, args.benchmark, obs, now_str)
    (out_dir / "top10_scorecard.md").write_text(md, encoding="utf-8")
    payload = {
        "updated_at": now_str,
        "benchmark": args.benchmark,
        "n_dates": len(history),
        "n_obs": len(obs),
        "summary": summary,
        "history_dates": [e["pick_date"] for e in history],
    }
    (out_dir / "top10_scorecard.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
