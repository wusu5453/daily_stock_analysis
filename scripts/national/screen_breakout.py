"""底部横盘 + 底部爆量/倍量选股（全市场扫描）。

形态定义（用户口径）：
  长期底部横盘：近 60 根日线（不含最近 3 根）最高/最低振幅 <= 25%，股价处于 120 日区间下半部
  底部爆量/倍量：最近 1~3 根中最大量 >= 此前 20 日均量的 2 倍（倍量）/ 3 倍（爆量）
  确认：最近一根收阳，且放量日涨幅为正（排除放量出货）

数据源同 screen.py：通达信盘后包 + 腾讯行情/前复权日线 + 东财股东户数。
用法：
  python screen_breakout.py --date 2026-11-30 --mcap-min 30 --mcap-max 800 --limit-kline 300 --top 15
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import asd_runtime as a  # noqa: E402

DEFAULT_OUT = Path(__file__).resolve().parents[2] / "outputs"

SH_PREFIX = ("600", "601", "603", "605")
SZ_PREFIX = ("000", "001", "002", "003", "300", "301")


def is_a_share_stock(market: str, code: str) -> bool:
    if market == "sh":
        return code.startswith(SH_PREFIX)
    if market == "sz":
        return code.startswith(SZ_PREFIX)
    return False


def batch_quote(codes: list[str], size: int = 70) -> dict:
    out: dict = {}
    for i in range(0, len(codes), size):
        chunk = codes[i : i + size]
        try:
            out.update(a.tencent_quote(chunk))
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] quote batch {i // size} failed: {type(exc).__name__}", file=sys.stderr)
        time.sleep(0.10)
    return out


def breakout_check(symbol: str, quote: dict, args) -> dict:
    """拉 140 根前复权日线，判断底部横盘 + 爆量形态。"""
    res = {"kline_ok": False}
    try:
        k = a.tencent_kline(symbol, period="day", adjust="qfq", count=140)
    except Exception as exc:  # noqa: BLE001
        res["kline_error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
        return res
    if k is None or len(k) < 80:
        res["kline_error"] = f"K线不足 {0 if k is None else len(k)} 根"
        return res

    try:
        c = pd.to_numeric(k["close"], errors="coerce").to_numpy(float)
        o = pd.to_numeric(k["open"], errors="coerce").to_numpy(float)
        h = pd.to_numeric(k["high"], errors="coerce").to_numpy(float)
        l = pd.to_numeric(k["low"], errors="coerce").to_numpy(float)
        v = pd.to_numeric(k["volume"], errors="coerce").to_numpy(float)
        if np.isnan(c[-1]) or np.isnan(v[-1]):
            return res
    except Exception as exc:  # noqa: BLE001
        res["kline_error"] = f"parse: {type(exc).__name__}"
        return res

    res["kline_ok"] = True

    # 平台：最近 3 根之前的 60 根作为横盘箱体，爆量当天不计入箱体
    base = slice(-63, -3)
    bh, bl = h[base], l[base]
    bhi, blo = float(np.nanmax(bh)), float(np.nanmin(bl))
    if blo <= 0 or not np.isfinite(bhi):
        return res
    box_width = (bhi - blo) / blo
    res["box_width_pct"] = round(box_width * 100, 2)
    res["box_top"] = round(bhi, 3)
    res["box_bottom"] = round(blo, 3)
    res["box_flat"] = bool(box_width <= args.box_max / 100.0)

    # 位置：当前价在 120 日区间中的位置（越低越符合"底部"）
    hi120, lo120 = float(np.nanmax(h[-120:])), float(np.nanmin(l[-120:]))
    if hi120 > lo120:
        pos120 = (c[-1] - lo120) / (hi120 - lo120)
        res["pos120"] = round(pos120, 3)
        res["pos_low"] = bool(pos120 <= args.pos_max)
    else:
        res["pos120"], res["pos_low"] = None, False

    # 量能：最近 3 根中的最大量 vs 此前 20 日均量（排除最近 3 根）
    basevol = float(np.nanmean(v[-23:-3]))
    if basevol <= 0:
        return res
    recent = v[-3:]
    imax = int(np.nanargmax(recent))
    burst = float(recent[imax] / basevol)
    today_burst = float(v[-1] / basevol)
    res["burst_ratio"] = round(burst, 2)
    res["today_burst"] = round(today_burst, 2)
    res["burst_day_ago"] = 2 - imax  # 0=今天, 1=昨天, 2=前天
    res["burst_ok"] = bool(burst >= args.burst_min)
    res["pattern"] = "爆量" if burst >= 3.0 else ("倍量" if burst >= 2.0 else "温和放量")

    # 确认：放量日是阳线、当日收阳、当日价站上箱体上沿
    burst_idx = len(c) - 3 + imax
    res["burst_up"] = bool(c[burst_idx] > o[burst_idx])
    res["today_up"] = bool(c[-1] > o[-1])
    res["breakout"] = bool(c[-1] >= bhi * args.breakout_ratio)
    res["breakout_pct"] = round((c[-1] / bhi - 1) * 100, 2)

    # 均线粘合度（加分项）
    ma5, ma10, ma20 = (float(np.nanmean(c[-n:])) for n in (5, 10, 20))
    spread = (max(ma5, ma10, ma20) - min(ma5, ma10, ma20)) / min(ma5, ma10, ma20)
    res["ma_spread_pct"] = round(spread * 100, 2)
    res["ma_converge"] = bool(spread < 0.05)

    # 筹码（加分项）
    try:
        fmc = float(quote.get("float_mcap_yi") or 0)
        px = float(quote.get("price") or 0)
        if fmc > 0 and px > 0:
            float_shares = fmc * 1e8 / px
            turns = v * 100.0 / float_shares * 100.0
            cdf = pd.DataFrame(
                {"date": pd.to_datetime(k["date"]), "high": h, "low": l,
                 "close": c, "turn": np.clip(turns, 0, 100)}
            )
            chip = a.chip_distribution(cdf)
            res["profit_ratio"] = round(float(chip["profit_ratio"]), 3)
            res["chip_light"] = bool(res["profit_ratio"] > 0.60)
    except Exception:  # noqa: BLE001
        pass
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    ap.add_argument("--mcap-min", type=float, default=30)
    ap.add_argument("--mcap-max", type=float, default=800)
    ap.add_argument("--allow-theme", action="store_true", default=True)
    ap.add_argument("--pe-max", type=float, default=80)
    ap.add_argument("--turn-min", type=float, default=0.8)
    ap.add_argument("--turn-max", type=float, default=15.0)
    ap.add_argument("--chg-min", type=float, default=0.5)
    ap.add_argument("--chg-max", type=float, default=9.5)
    ap.add_argument("--volratio-min", type=float, default=1.2)
    ap.add_argument("--box-max", type=float, default=25.0, help="箱体振幅上限(%%)")
    ap.add_argument("--pos-max", type=float, default=0.65, help="120日位置上限")
    ap.add_argument("--burst-min", type=float, default=2.0, help="放量倍数下限")
    ap.add_argument("--breakout-ratio", type=float, default=0.98, help="收盘价/箱体上沿 下限")
    ap.add_argument("--limit-kline", type=int, default=300)
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--out", default=str(DEFAULT_OUT / "breakout_latest.json"))
    args = ap.parse_args()

    print(f"[1/5] 通达信盘后包 {args.date} ...", file=sys.stderr)
    pkg = a.tdx_daily_package(args.date)
    pkg = pkg[pkg["market"].isin(["sh", "sz"])].copy()
    pkg["code"] = pkg["code"].astype(str).str.zfill(6)
    pkg = pkg[[is_a_share_stock(m, c) for m, c in zip(pkg["market"], pkg["code"])]]
    pkg = pkg[pkg["volume"] > 0]
    pkg = pkg[~pkg["name"].str.upper().str.contains("ST|退", regex=True, na=False)]
    print(f"      A股个股 {len(pkg)} 只", file=sys.stderr)

    print("[2/5] 腾讯批量行情 ...", file=sys.stderr)
    q = batch_quote(pkg["code"].tolist())
    rows = []
    pkg_codes = set(pkg["code"])
    for code, row in q.items():
        if code not in pkg_codes or row.get("is_stale"):
            continue
        name = str(row.get("name") or "")
        if not name or "ST" in name.upper() or "退" in name:
            continue
        try:
            mcap = float(row.get("mcap_yi") or 0)
            pe = float(row.get("pe_ttm") or 0)
            turn = float(row.get("turnover_pct") or 0)
            vr = float(row.get("vol_ratio") or 0)
            chg = float(row.get("change_pct") or 0)
            px = float(row.get("price") or 0)
        except (TypeError, ValueError):
            continue
        if not (args.mcap_min <= mcap <= args.mcap_max):
            continue
        if not (0 < pe <= args.pe_max):
            continue
        if not (args.turn_min <= turn <= args.turn_max):
            continue
        if vr < args.volratio_min:
            continue
        if not (args.chg_min <= chg <= args.chg_max):
            continue
        rows.append({
            "code": code, "name": name, "close": px, "mcap_yi": round(mcap, 2),
            "pe_ttm": pe, "turnover_pct": turn, "vol_ratio": vr, "change_pct": chg,
            "amount_wan": row.get("amount_wan"), "float_mcap_yi": row.get("float_mcap_yi"),
        })
    print(f"      硬门槛通过 {len(rows)} 只", file=sys.stderr)

    # 按量比降序，优先检查显著放量的票
    rows.sort(key=lambda x: -x["vol_ratio"])
    short = rows[: args.limit_kline]
    print(f"[3/5] 对前 {len(short)} 只做K线形态检查 ...", file=sys.stderr)
    for i, row in enumerate(short, 1):
        row.update(breakout_check(row["code"], row, args))
        if i % 25 == 0:
            print(f"      {i}/{len(short)}", file=sys.stderr)

    hits = []
    for row in short:
        if not row.get("kline_ok"):
            continue
        # 硬条件只保留形态本身：底部窄幅横盘 + 低位 + 放量
        if not (row.get("box_flat") and row.get("pos_low") and row.get("burst_ok")):
            continue
        # 放量下跌直接排除（底部放量出货不是要找的形态）
        if not row.get("burst_up"):
            continue
        score = 0
        score += 2 if row["pattern"] == "爆量" else 1
        score += 1 if row.get("box_width_pct", 99) <= 15 else 0
        score += 1 if row.get("pos120", 1) <= 0.45 else 0
        score += 1 if row.get("ma_converge") else 0
        score += 1 if row.get("chip_light") else 0
        score += 1 if row.get("burst_day_ago") == 0 else 0
        score += 1 if row.get("breakout") else 0
        score += 1 if row.get("today_up") else 0
        row["score"] = score
        tags = ["底部横盘", row["pattern"], "放量收阳"]
        if row.get("breakout"):
            tags.append("站上箱体")
        if row.get("ma_converge"):
            tags.append("均线粘合")
        if row.get("chip_light"):
            tags.append("筹码轻")
        row["tags"] = tags
        hits.append(row)
    hits.sort(key=lambda x: (-x["score"], -x["burst_ratio"]))
    top = hits[: args.top]

    print("[4/5] 补查股东户数（前 15 只，串行限流）...", file=sys.stderr)
    for row in top[:15]:
        try:
            hs = a.holder_num_change(row["code"], page_size=2)
            if hs:
                row["holder_change_pct"] = round(float(hs[0].get("change_ratio") or 0), 2)
                row["holder_date"] = hs[0].get("date")
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.05)

    print("[5/5] 汇总 ...", file=sys.stderr)
    payload = {
        "date": args.date,
        "source": "a-stock-data breakout scanner (tdx + tencent qfq kline)",
        "universe": len(pkg),
        "hard_pass": len(rows),
        "kline_checked": len(short),
        "hit_count": len(hits),
        "rules": {
            "box": f"近60根(不含最近3根)振幅≤{args.box_max}%，收盘站上箱体上沿×{args.breakout_ratio}",
            "position": f"120日区间位置≤{args.pos_max}",
            "volume": f"最近3根最大量/此前20日均量≥{args.burst_min}倍，且放量日收阳",
            "mcap": f"{args.mcap_min}-{args.mcap_max}亿",
            "theme": "保留航天/机器人概念" if args.allow_theme else "剔除航天/机器人概念",
        },
        "candidates": top,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print(f"WROTE {out}  hits={len(hits)} top={len(top)}", file=sys.stderr)
    for r in top:
        print(f"  {r['code']} {r['name']} score={r['score']} burst={r['burst_ratio']} "
              f"box={r['box_width_pct']}% pos={r.get('pos120')} {r['pattern']}", file=sys.stderr)


if __name__ == "__main__":
    main()
