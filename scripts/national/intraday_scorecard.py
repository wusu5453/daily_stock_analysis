# -*- coding: utf-8 -*-
"""盘中十佳 · 记分卡回填（纯规则，不调用 LLM）。

读 data/intraday/intraday_history.jsonl 里的每一期快照，用腾讯前复权日线回填：
  d0        快照价 → 当日收盘
  d1_open   快照价 → 次日开盘（含隔夜跳空）
  d1_close  快照价 → 次日收盘
并计算相对基准「中证1000（sh000852）」同窗口涨跌的超额 = 个股收益 − 基准收益。

时点口径
--------
- 同一交易日若有多条快照（例如手动补跑），取当天最后一条作为被评估快照。
- 当日 bar 只有在该交易日 15:05 之后（或已是历史日期）才视为「已收盘」；次日收盘同理。
  因此 12:00 运行时：前一日快照的 d0 / d1_open 可回填，d1_close 要等当天收盘后的下一轮再补。
- 个股收益用前复权价计算：用快照前一根 K 线的 qfq 价 / 快照给出的昨收涨跌幅反推的原始昨收
  得到复权系数，避免快照之后除权除息把收益算歪。
- 基准收益用中证1000 指数快照点位 → 对应日收盘/次日开盘/次日收盘。

用法
  python scripts/national/intraday_scorecard.py --dir data/intraday
  python scripts/national/intraday_scorecard.py --dir data/intraday --dry-run
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import asd_runtime as a  # noqa: E402

CST = timezone(timedelta(hours=8))
BENCHMARK = "sh000852"
BENCHMARK_NAME = "中证1000"
TITLE = "盘中十佳 · 记分卡"
CLOSE_FINAL_HM = 15 * 60 + 5  # 15:05 之后当日 bar 视为收盘定格


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def num(v):
    try:
        if v is None:
            return None
        f = float(v)
        return None if (f != f) else f
    except (TypeError, ValueError):
        return None


def r2(v):
    return None if v is None else round(float(v), 2)


def sym_of(code: str) -> str:
    """沪深主板 + 创业板 6 位码 -> 腾讯带前缀 symbol。"""
    code = str(code).strip()
    return ("sh" if code.startswith(("6",)) else "sz") + code


def is_final(bar_date: str, today: str, now_hm: int) -> bool:
    if bar_date < today:
        return True
    return bar_date == today and now_hm >= CLOSE_FINAL_HM


def load_history(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("asOf") and rec.get("picks"):
            out.append(rec)
    return out


def last_by_date(records: list[dict]) -> list[dict]:
    """同一交易日多期快照 → 只保留当天最后一条（按 generatedAt 排序后覆盖）。"""
    by = {}
    for rec in records:
        d = rec["asOf"]
        prev = by.get(d)
        if prev is None or str(rec.get("generatedAt", "")) >= str(prev.get("generatedAt", "")):
            by[d] = rec
    return [by[d] for d in sorted(by.keys())]


class Bars:
    """腾讯日线缓存：symbol -> (dates[], {date: {open, close}}, qfq?)"""

    def __init__(self):
        self.cache = {}

    def get(self, symbol: str, adjust):
        key = (symbol, adjust or "none")
        if key in self.cache:
            return self.cache[key]
        df = a.tencent_kline(symbol, period="day", adjust=adjust, count=45)
        dates, rows = [], {}
        for _, row in df.iterrows():
            d = str(row["date"])[:10]
            dates.append(d)
            rows[d] = {"open": num(row["open"]), "close": num(row["close"])}
        dates.sort()
        self.cache[key] = (dates, rows)
        return self.cache[key]


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------

def agg_window(rows: list[dict], ret_key: str, exc_key: str) -> dict:
    rets = [r[ret_key] for r in rows if r.get(ret_key) is not None]
    excs = [r[exc_key] for r in rows if r.get(exc_key) is not None]
    if not rets:
        return {"n": 0, "avg": None, "median": None, "win": None, "win_rate": None,
                "avg_excess": None, "excess_win": None, "excess_win_rate": None}
    out = {
        "n": len(rets),
        "avg": r2(statistics.mean(rets)),
        "median": r2(statistics.median(rets)),
        "win": sum(1 for x in rets if x > 0),
        "win_rate": r2(100.0 * sum(1 for x in rets if x > 0) / len(rets)),
        "avg_excess": None,
        "excess_win": None,
        "excess_win_rate": None,
    }
    if excs:
        out["avg_excess"] = r2(statistics.mean(excs))
        out["excess_win"] = sum(1 for x in excs if x > 0)
        out["excess_win_rate"] = r2(100.0 * out["excess_win"] / len(excs))
    return out


def pct(a_px, b_px):
    if a_px is None or b_px is None or b_px <= 0:
        return None
    return (a_px / b_px - 1.0) * 100.0


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def build_scorecard(records: list[dict], now: datetime, lookback: int = 60) -> dict:
    today = now.strftime("%Y-%m-%d")
    now_hm = now.hour * 60 + now.minute
    snaps = last_by_date(records)[-lookback:]
    bars = Bars()

    # 基准指数日线（提供交易日历 + 基准自身收益）
    idx_dates, idx_rows = bars.get(BENCHMARK, None)
    days_out = []

    for rec in snaps:
        d0 = rec["asOf"]
        bench = rec.get("benchmark") or {}
        b_snap = num(bench.get("price"))
        picks_out = []

        # 交易日历里的下一个交易日
        later = [d for d in idx_dates if d > d0]
        d1 = later[0] if later else None

        # 基准快照 → 各窗口
        bench_ret = {"d0": None, "d1_open": None, "d1_close": None}
        if b_snap:
            for key, bar_date, field in (("d0", d0, "close"),
                                         ("d1_open", d1, "open"),
                                         ("d1_close", d1, "close")):
                if not bar_date:
                    continue
                row = idx_rows.get(bar_date)
                if not row:
                    continue
                final = is_final(bar_date, today, now_hm)
                if key == "d0" and not final:
                    continue
                if key == "d1_open" and not (is_final(d0, today, now_hm) and row.get("open")):
                    continue
                if key == "d1_close" and not final:
                    continue
                bench_ret[key] = pct(row.get(field), b_snap)

        for p in rec.get("picks", []):
            code = str(p.get("code", "")).strip()
            price = num(p.get("price"))
            chg = num(p.get("chg_pct"))
            item = {
                "rank": p.get("rank"), "code": code, "name": p.get("name"),
                "score": num(p.get("score")),
                "snap_price": r2(price), "snap_chg_pct": r2(chg),
                "close_d0": None, "ret_d0": None, "excess_d0": None,
                "open_d1": None, "ret_d1_open": None, "excess_d1_open": None,
                "close_d1": None, "ret_d1_close": None, "excess_d1_close": None,
                "status": "pending",
            }
            if price and price > 0 and code:
                try:
                    s_dates, s_rows = bars.get(sym_of(code), "qfq")
                except Exception as exc:  # noqa: BLE001
                    item["error"] = f"{type(exc).__name__}: {str(exc)[:80]}"
                    s_dates, s_rows = [], {}

                # 复权系数：快照日的原始价与 qfq 价可能不同（快照之后除权除息）
                factor = 1.0
                prev_bars = [d for d in s_dates if d < d0]
                if prev_bars and chg is not None and chg > -99.0:
                    q_prev = s_rows[prev_bars[-1]].get("close")
                    raw_prev = price / (1.0 + chg / 100.0)
                    if q_prev and raw_prev > 0:
                        factor = q_prev / raw_prev
                entry = price * factor

                row_d0 = s_rows.get(d0)
                if row_d0 and is_final(d0, today, now_hm):
                    item["close_d0"] = r2(row_d0["close"])
                    item["ret_d0"] = pct(row_d0["close"], entry)
                    if bench_ret["d0"] is not None and item["ret_d0"] is not None:
                        item["excess_d0"] = item["ret_d0"] - bench_ret["d0"]

                    if d1 and d1 in s_rows:
                        row_d1 = s_rows[d1]
                        if row_d1.get("open"):
                            item["open_d1"] = r2(row_d1["open"])
                            item["ret_d1_open"] = pct(row_d1["open"], entry)
                            if bench_ret["d1_open"] is not None and item["ret_d1_open"] is not None:
                                item["excess_d1_open"] = item["ret_d1_open"] - bench_ret["d1_open"]
                        if row_d1.get("close") and is_final(d1, today, now_hm):
                            item["close_d1"] = r2(row_d1["close"])
                            item["ret_d1_close"] = pct(row_d1["close"], entry)
                            if bench_ret["d1_close"] is not None and item["ret_d1_close"] is not None:
                                item["excess_d1_close"] = item["ret_d1_close"] - bench_ret["d1_close"]

                if item["ret_d1_close"] is not None:
                    item["status"] = "done"
                elif item["ret_d0"] is not None:
                    item["status"] = "partial"
            picks_out.append(item)

        stats = {
            "d0": agg_window(picks_out, "ret_d0", "excess_d0"),
            "d1_open": agg_window(picks_out, "ret_d1_open", "excess_d1_open"),
            "d1_close": agg_window(picks_out, "ret_d1_close", "excess_d1_close"),
        }
        done_n = sum(1 for x in picks_out if x["status"] == "done")
        partial_n = sum(1 for x in picks_out if x["status"] == "partial")
        day_status = "done" if picks_out and done_n == len(picks_out) else (
            "partial" if (done_n or partial_n) else "pending")

        days_out.append({
            "date": d0,
            "generatedAt": rec.get("generatedAt"),
            "session": rec.get("session"),
            "benchmark": {"code": BENCHMARK, "name": BENCHMARK_NAME,
                          "snapshot": r2(b_snap), "chg_pct": r2(num(bench.get("chg_pct")))},
            "bench_ret": {k: r2(v) for k, v in bench_ret.items()},
            "status": day_status,
            "stats": stats,
            "picks": picks_out,
        })

    all_picks = [p for d in days_out for p in d["picks"]]
    summary = {
        "days": len(days_out),
        "picks": len(all_picks),
        "days_done": sum(1 for d in days_out if d["status"] == "done"),
        "d0": agg_window(all_picks, "ret_d0", "excess_d0"),
        "d1_open": agg_window(all_picks, "ret_d1_open", "excess_d1_open"),
        "d1_close": agg_window(all_picks, "ret_d1_close", "excess_d1_close"),
    }
    return {
        "title": TITLE,
        "asOf": days_out[-1]["date"] if days_out else None,
        "updatedAt": now.strftime("%Y-%m-%d %H:%M:%S"),
        "benchmark": {"code": BENCHMARK, "name": BENCHMARK_NAME},
        "windows": {
            "d0": "快照价 → 当日收盘",
            "d1_open": "快照价 → 次日开盘（含隔夜跳空）",
            "d1_close": "快照价 → 次日收盘",
        },
        "note": ("收益均以 12:00 快照价为买入基准（前复权口径），超额 = 个股收益 − 中证1000 同窗口收益；"
                 "A 股 T+1，d0 仅为浮动盈亏，不代表可卖出。"),
        "summary": summary,
        "days": days_out,
    }


def fmt_pct(v):
    return "NA" if v is None else "%+.2f%%" % v


def print_report(sc: dict):
    s = sc["summary"]
    print("[OK] scorecard asOf=%s days=%d picks=%d" % (sc.get("asOf"), s["days"], s["picks"]), flush=True)
    for key, label in (("d0", "当日收盘"), ("d1_open", "次日开盘"), ("d1_close", "次日收盘")):
        w = s[key]
        print("  %s: n=%s avg=%s 胜率=%s%% 超额=%s 超额胜率=%s%%" % (
            label, w["n"], fmt_pct(w["avg"]), w["win_rate"], fmt_pct(w["avg_excess"]), w["excess_win_rate"]),
            flush=True)
    for d in sc["days"]:
        a0, a1, a2 = d["stats"]["d0"], d["stats"]["d1_open"], d["stats"]["d1_close"]
        print("  %s [%s] d0 avg=%s exc=%s | d1_open avg=%s exc=%s | d1_close avg=%s exc=%s" % (
            d["date"], d["status"], fmt_pct(a0["avg"]), fmt_pct(a0["avg_excess"]),
            fmt_pct(a1["avg"]), fmt_pct(a1["avg_excess"]), fmt_pct(a2["avg"]), fmt_pct(a2["avg_excess"])),
            flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(Path(__file__).resolve().parents[2] / "data" / "intraday"))
    ap.add_argument("--lookback", type=int, default=60, help="最多回填最近 N 期快照")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    t0 = time.time()
    out_dir = Path(args.dir)
    now = datetime.now(CST)
    records = load_history(out_dir / "intraday_history.jsonl")
    if not records:
        print("[SKIP] 没有 intraday_history.jsonl 或内容为空，跳过记分卡", flush=True)
        return 0
    try:
        sc = build_scorecard(records, now, lookback=args.lookback)
    except Exception as exc:  # noqa: BLE001
        print("[ERROR] 记分卡计算失败: %s: %s" % (type(exc).__name__, str(exc)[:200]), file=sys.stderr)
        return 2

    print_report(sc)
    if args.dry_run:
        print(json.dumps(sc, ensure_ascii=False, indent=1)[:1500])
    else:
        out_dir.mkdir(parents=True, exist_ok=True)
        target = out_dir / "intraday_scorecard.json"
        target.write_text(json.dumps(sc, ensure_ascii=False, indent=1), encoding="utf-8")
        print("[OK] wrote %s (%.1fs)" % (target, time.time() - t0), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
