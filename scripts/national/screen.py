"""按用户硬规则做 A 股全市场选股（数据源：a-stock-data runtime）。

数据链路（本机实测 2026-11-11）：
  1) tdx_daily_package(date)  通达信官网盘后包 -> 全市场当日 OHLC + 成交额，免 Key 不封 IP
  2) tencent_quote(codes)     腾讯批量         -> 总市值/PE/PB/换手/量比/涨跌幅/僵尸报价
  3) em_stock_monitor / em_price_anomaly       -> 事件与监管风险名单
  4) tencent_kline(qfq)       腾讯前复权日线   -> 地量/均线粘合/多头阳线/位置
  5) holder_num_change(datacenter-web)         -> 股东户数变化（散户多少）
  6) chip_distribution(本地)                   -> 获利比例（套牢盘轻重）

硬规则（用户长期口径）：
  市值 50-200 亿 · 剔除科创板/北交所 · 剔除航天/机器人 · 散户多/套牢盘多排除
  · 机构主导 · 业绩实物背书 · 地量+十字星+均线粘合+多头阳线 · 先排除再保留

用法：
  python screen.py --date 2026-11-11
  python screen.py --date 2026-11-11 --mcap-min 50 --mcap-max 200 --limit-tech 80 --top 12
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

# 行业禁用关键词（名称口径近似；最终候选必须人工/WebSearch 复核真实申万行业）
EXCLUDE_KW = [
    "航天", "航空", "火箭", "卫星", "北斗", "机器人", "军工",
    "船舶", "兵器", "导弹", "无人机",
]
# 次新/风险警示前缀（不能用子串，否则名称里的字母 N/C 会被误杀）
EXCLUDE_PREFIX = ("N", "C", "*ST", "ST", "PT", "S*ST", "XD", "XR", "DR")

SH_PREFIX = ("600", "601", "603", "605")
SZ_PREFIX = ("000", "001", "002", "003", "300", "301")


def is_a_share_stock(market: str, code: str) -> bool:
    """只留沪深主板 + 创业板；天然排除科创(688/689)、北交所、B股、ETF、债券、指数。"""
    if market == "sh":
        return code.startswith(SH_PREFIX)
    if market == "sz":
        return code.startswith(SZ_PREFIX)
    return False


def doji_flag(row) -> bool:
    """当日十字星：实体极小且上下影线均长于实体。"""
    pc = row["prev_close"]
    if not pc or pc <= 0:
        return False
    body = abs(row["close"] - row["open"]) / pc
    upper = (row["high"] - max(row["open"], row["close"])) / pc
    lower = (min(row["open"], row["close"]) - row["low"]) / pc
    return body < 0.006 and upper > body and lower > body


def batch_quote(codes: list[str], size: int = 70) -> dict:
    out: dict = {}
    for i in range(0, len(codes), size):
        chunk = codes[i : i + size]
        try:
            out.update(a.tencent_quote(chunk))
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] quote 批次 {i//size} 失败: {type(exc).__name__}", file=sys.stderr)
        time.sleep(0.10)
    return out


def risk_codes() -> tuple[set[str], list[str]]:
    codes: set[str] = set()
    notes: list[str] = []
    try:
        for x in a.em_stock_monitor():
            if x.get("code"):
                codes.add(str(x["code"]))
        notes.append(f"监控池 {len(codes)} 只")
    except Exception as exc:  # noqa: BLE001
        notes.append(f"监控池不可用({type(exc).__name__})")
    try:
        an = a.em_price_anomaly(page_size=200)
        items = an.get("items", []) if isinstance(an, dict) else []
        n = 0
        for it in items:
            if not isinstance(it, dict):
                continue
            for key in ("code", "STKCODE", "SECURITY_CODE", "f12", "SECCODE"):
                if it.get(key):
                    codes.add(str(it[key])[-6:])
                    n += 1
                    break
        notes.append(f"异动池 {n} 条")
    except Exception as exc:  # noqa: BLE001
        notes.append(f"异动池不可用({type(exc).__name__})")
    return codes, notes


def tech_checks(symbol: str, quote: dict) -> dict:
    """拉 140 根前复权日线，算四要素 + 位置 + 筹码。"""
    res = {"kline_ok": False}
    try:
        k = a.tencent_kline(symbol, period="day", adjust="qfq", count=140)
    except Exception as exc:  # noqa: BLE001
        res["kline_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        return res
    if k is None or len(k) < 60:
        res["kline_error"] = f"K线仅 {0 if k is None else len(k)} 根"
        return res
    res["kline_ok"] = True
    c = pd.to_numeric(k["close"], errors="coerce").to_numpy(float)
    o = pd.to_numeric(k["open"], errors="coerce").to_numpy(float)
    h = pd.to_numeric(k["high"], errors="coerce").to_numpy(float)
    l = pd.to_numeric(k["low"], errors="coerce").to_numpy(float)
    v = pd.to_numeric(k["volume"], errors="coerce").to_numpy(float)

    vol5 = float(np.nanmean(v[-5:]))
    vol20 = float(np.nanmean(v[-25:-5]))
    res["dry_ratio"] = round(vol5 / vol20, 3) if vol20 > 0 else None
    res["dry"] = bool(res["dry_ratio"] is not None and res["dry_ratio"] < 0.75)

    ma5, ma10, ma20 = (float(np.nanmean(c[-n:])) for n in (5, 10, 20))
    spread = (max(ma5, ma10, ma20) - min(ma5, ma10, ma20)) / min(ma5, ma10, ma20)
    res["ma_spread_pct"] = round(spread * 100, 2)
    res["ma_converge"] = bool(spread < 0.025)

    res["bullish"] = bool(c[-1] > o[-1] and c[-1] > ma5 and ma5 > ma20)

    body = np.abs(c[-5:] - o[-5:]) / c[-6:-1]
    up = (h[-5:] - np.maximum(c[-5:], o[-5:])) / c[-6:-1]
    dn = (np.minimum(c[-5:], o[-5:]) - l[-5:]) / c[-6:-1]
    res["doji_recent"] = bool(np.any((body < 0.006) & (up > body) & (dn > body)))

    hi, lo = float(np.nanmax(h[-120:])), float(np.nanmin(l[-120:]))
    res["pos120"] = round((c[-1] - lo) / (hi - lo), 3) if hi > lo else None
    res["pos_ok"] = bool(res["pos120"] is not None and 0.35 <= res["pos120"] <= 0.85)

    # 筹码分布：需要 turn（换手率百分数），用流通市值反推流通股本
    try:
        fmc = float(quote.get("float_mcap_yi") or 0)
        px = float(quote.get("price") or 0)
        if fmc > 0 and px > 0:
            float_shares = fmc * 1e8 / px  # 股
            turn = v * 100.0 / float_shares * 100.0  # 手 -> 股 -> %
            cdf = pd.DataFrame(
                {"date": pd.to_datetime(k["date"]), "high": h, "low": l,
                 "close": c, "turn": np.clip(turn, 0, 100)}
            )
            chip = a.chip_distribution(cdf)
            res["profit_ratio"] = round(float(chip["profit_ratio"]), 3)
            res["chip_light"] = bool(res["profit_ratio"] > 0.60)
    except Exception as exc:  # noqa: BLE001
        res["chip_error"] = f"{type(exc).__name__}: {str(exc)[:100]}"

    # 股东户数单独走第二阶段：datacenter 经 em_get 串行限流（1 次/秒），不能对全部候选查
    return res


def holder_check(symbol: str) -> dict:
    out: dict = {}
    try:
        hs = a.holder_num_change(symbol, page_size=2)
        if hs:
            out["holder_change_pct"] = round(float(hs[0].get("change_ratio") or 0), 2)
            out["holder_date"] = hs[0].get("date")
            out["holder_concentrating"] = bool(out["holder_change_pct"] < 0)
    except Exception as exc:  # noqa: BLE001
        out["holder_error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="交易日 YYYY-MM-DD，盘后包需已发布")
    ap.add_argument("--mcap-min", type=float, default=50)
    ap.add_argument("--mcap-max", type=float, default=200)
    ap.add_argument("--allow-theme", action="store_true", help="保留航天/机器人/军工概念股，不做名称关键词剔除")
    ap.add_argument("--pe-max", type=float, default=60)
    ap.add_argument("--turn-min", type=float, default=0.3)
    ap.add_argument("--turn-max", type=float, default=6.0)
    ap.add_argument("--volratio-max", type=float, default=1.0)
    ap.add_argument("--limit-tech", type=int, default=80)
    ap.add_argument("--top", type=int, default=12)
    ap.add_argument("--out", default=str(DEFAULT_OUT / "screen_latest.json"))
    args = ap.parse_args()

    print(f"[1/6] 通达信盘后包 {args.date} ...", file=sys.stderr)
    pkg = a.tdx_daily_package(args.date)
    pkg = pkg[pkg["market"].isin(["sh", "sz"])].copy()
    pkg["code"] = pkg["code"].astype(str).str.zfill(6)
    pkg = pkg[[is_a_share_stock(m, c) for m, c in zip(pkg["market"], pkg["code"])]]
    pkg = pkg[pkg["volume"] > 0]
    pkg = pkg[~pkg["name"].str.upper().str.contains("ST|退", regex=True, na=False)]
    pkg["doji_today"] = pkg.apply(doji_flag, axis=1)
    print(f"      A股个股 {len(pkg)} 只（已排除科创/北交所/ST/停牌）", file=sys.stderr)

    print(f"[2/6] 腾讯批量行情（市值/PE/换手/量比）...", file=sys.stderr)
    codes = pkg["code"].tolist()
    q = batch_quote(codes)
    print(f"      成功取到 {len(q)} 只报价", file=sys.stderr)

    print("[3/6] 监管/异动风险名单 ...", file=sys.stderr)
    risky, risk_notes = risk_codes()
    print("      " + "; ".join(risk_notes), file=sys.stderr)

    rows = []
    for _, r in pkg.iterrows():
        code = r["code"]
        qq = q.get(code)
        if not qq or qq.get("is_stale"):
            continue
        name = str(qq.get("name") or r["name"])
        upper = name.upper()
        if upper.startswith(EXCLUDE_PREFIX) or "退" in name:
            continue
        if not args.allow_theme and any(kw in name for kw in EXCLUDE_KW):
            continue
        if code in risky:
            continue
        mcap = float(qq.get("mcap_yi") or 0)
        pe = float(qq.get("pe_ttm") or 0)
        turn = float(qq.get("turnover_pct") or 0)
        vr = float(qq.get("vol_ratio") or 0)
        chg = float(qq.get("change_pct") or 0)
        if not (args.mcap_min <= mcap <= args.mcap_max):
            continue
        if not (0 < pe <= args.pe_max):
            continue
        if not (args.turn_min <= turn <= args.turn_max):
            continue
        if vr <= 0 or vr > args.volratio_max:
            continue
        if not (-2.0 <= chg <= 5.0):
            continue
        rows.append({
            "code": code, "name": name, "close": qq.get("price"),
            "mcap_yi": round(mcap, 2), "pe_ttm": pe, "pb": qq.get("pb"),
            "turnover_pct": turn, "vol_ratio": vr, "change_pct": chg,
            "amount_wan": qq.get("amount_wan"), "doji_today": bool(r["doji_today"]),
        })
    print(f"      硬门槛通过 {len(rows)} 只", file=sys.stderr)

    # 先按地量程度排序，再做技术形态（控制腾讯 K 线请求数）
    rows.sort(key=lambda x: (x["vol_ratio"], x["turnover_pct"]))
    short = rows[: args.limit_tech]
    print(f"[4/6] 对前 {len(short)} 只做技术形态/筹码/股东户数 ...", file=sys.stderr)
    for i, row in enumerate(short, 1):
        row.update(tech_checks(row["code"], q[row["code"]]))
        if i % 20 == 0:
            print(f"      {i}/{len(short)}", file=sys.stderr)

    stage1 = ["doji_today", "dry", "ma_converge", "bullish", "doji_recent",
              "pos_ok", "chip_light"]
    for row in short:
        row["score_stage1"] = sum(1 for k in stage1 if row.get(k) is True)
    short.sort(key=lambda x: (-x["score_stage1"], x["vol_ratio"]))

    # 第二阶段：只对前 20 只查股东户数（东财限流 1 次/秒）
    stage2_pool = short[: min(20, len(short))]
    print(f"[5/6] 对前 {len(stage2_pool)} 只补查股东户数（串行限流）...", file=sys.stderr)
    for row in stage2_pool:
        row.update(holder_check(row["code"]))

    soft = stage1 + ["holder_concentrating"]
    for row in short:
        row["score"] = sum(1 for k in soft if row.get(k) is True)
        row["passed"] = [k for k in soft if row.get(k) is True]
        row["missing"] = [k for k in soft if row.get(k) is not True]
    short.sort(key=lambda x: (-x["score"], x["vol_ratio"]))
    top = short[: args.top]

    print("[6/6] 汇总 ...", file=sys.stderr)
    payload = {
        "date": args.date,
        "source": "a-stock-data V3.10.4 (tdx package + tencent quote/kline + eastmoney datacenter)",
        "universe": len(pkg),
        "quotes_ok": len(q),
        "hard_pass": len(rows),
        "tech_checked": len(short),
        "risk_notes": risk_notes,
        "hard_rules": {
            "mcap_yi": [args.mcap_min, args.mcap_max],
            "pe_ttm": [0, args.pe_max],
            "turnover_pct": [args.turn_min, args.turn_max],
            "vol_ratio_max": args.volratio_max,
            "change_pct": [-2, 5],
            "exclude": "科创板/北交所/ST/退市/监控池/异动池/僵尸报价" + ("" if args.allow_theme else "/航天机器人"),
        },
        "soft_factors": soft,
        "candidates": top,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"[6/6] 写出 {out}", file=sys.stderr)

    print("\nCODE   NAME      CLOSE  市值亿  PE   换手%  量比  涨跌%  分数  满足项")
    for r in top:
        print(f"{r['code']} {r['name']:<8} {r['close']:>7.2f} {r['mcap_yi']:>7.1f} "
              f"{r['pe_ttm']:>6.1f} {r['turnover_pct']:>6.2f} {r['vol_ratio']:>5.2f} "
              f"{r['change_pct']:>6.2f} {r['score']:>4}/8  {','.join(r['passed'])}")
    print(f"\nJSON: {out}")


if __name__ == "__main__":
    main()
