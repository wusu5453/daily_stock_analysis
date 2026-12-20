#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Sentiment board daily refresh (rule-based scoring, not manual judgment).

Sources: Eastmoney limit-up/broken/limit-down/yesterday pools; TDX daily package
(all-market breadth + turnover); local futures-data.json (CFFEX net positions);
local real-data.json (SSE 6-ETF shares + 1y index series).

Scoring (fixed, auditable):
  shortTemp 0-100 (higher = hotter):
    25% limit-up / (limit-up + limit-down) * 100
    20% clamp(100 - 2 * broken-board rate %)
    25% clamp(promotion rate % / 40 * 100)
    15% clamp(50 + avg pct of yesterday limit-ups * 10)
    15% clamp(max consecutive boards * 12.5)
  midTemp 0-100 (higher = more opportunity):
    55% 100 - avg percentile of HS300 / CSI1000 level (past year)
    45% percentile of 20-day rolling change of 6-ETF combined shares (past year)

Output: data/sentiment-data.json + data/sentiment-data.js + data/sentiment-history.jsonl
"""
from __future__ import annotations

import argparse
import json
import sys
import os
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DATA = Path(os.environ.get("NATIONAL_DATA_DIR") or (HERE.parents[1] / "data" / "national"))
sys.path.insert(0, str(HERE))

import asd_runtime as a  # noqa: E402

T = json.loads((HERE / "sentiment_strings.json").read_text(encoding="utf-8"))
CN = timezone(timedelta(hours=8))
TODAY = datetime.now(CN).date()


def clamp(v, lo=0.0, hi=100.0):
    return max(lo, min(hi, v))


def ymd(d):
    return d.strftime("%Y%m%d")


def dash(d):
    return d.strftime("%Y-%m-%d")


def short_date(s):
    s = str(s or "")
    return s[5:10] if len(s) >= 10 else (s or T["none"])


def pct_rank(seq, v):
    if not seq:
        return 50.0
    return sum(1 for x in seq if x <= v) / len(seq) * 100.0


def fmt_amount(v):
    if abs(v) >= 1e12:
        return T["fmt_wanyi"] % f"{v / 1e12:.2f}"
    return T["fmt_yi"] % f"{v / 1e8:.0f}"


def a_share_mask(df):
    def keep(m, c):
        c = str(c)
        if m == "sh":
            return c.startswith(("600", "601", "603", "605", "688", "689"))
        if m == "sz":
            return c.startswith(("000", "001", "002", "003", "300", "301"))
        if m == "bj":
            return len(c) == 6 and c.startswith(("43", "83", "87", "920", "4", "8", "92"))
        return False
    return df.apply(lambda r: keep(r["market"], r["code"]), axis=1)


def band_idx(t):
    if t < 20:
        return 0
    if t < 40:
        return 1
    if t < 60:
        return 2
    if t < 80:
        return 3
    return 4


def state_of(score):
    return "cold" if score < 40 else ("mid" if score < 70 else "hot")


def _pool_qdate(ds):
    url = "https://push2ex.eastmoney.com/getTopicZTPool"
    params = {"ut": a.ZTB_UT, "dpt": "wz.ztzt", "Pageindex": 0, "pagesize": 1,
              "sort": "fbt:asc", "date": ds}
    headers = {"User-Agent": a.UA, "Referer": "https://quote.eastmoney.com/"}
    try:
        j = a.em_get(url, params=params, headers=headers, timeout=10).json()
        return str((j.get("data") or {}).get("qdate") or "")
    except Exception:
        return ""


def find_day_with_pools(start, days_back=12):
    d = start
    for _ in range(days_back + 1):
        if d.weekday() < 5:
            ds = ymd(d)
            if _pool_qdate(ds) == ds:
                zt = a.em_zt_pool(ds)
                if zt:
                    return d, zt
        d -= timedelta(days=1)
    return None, []


def calc_short(zt, zb, dt, yzt):
    zt_n, zb_n, dt_n = len(zt), len(zb), len(dt)
    yzt_n = len(yzt)
    zbr = zb_n / (zt_n + zb_n) * 100 if (zt_n + zb_n) else 0.0
    prom = sum(1 for x in yzt if (x.get("pct") or 0) >= 9.8)
    prom_rate = prom / yzt_n * 100 if yzt_n else 0.0
    avg_pct = sum((x.get("pct") or 0) for x in yzt) / yzt_n if yzt_n else 0.0
    max_h = max(((x.get("limit_days") or 0) for x in zt), default=0)
    c_zt = 100 * zt_n / (zt_n + dt_n) if (zt_n + dt_n) else 50.0
    c_zb = clamp(100 - 2 * zbr)
    c_prom = clamp(prom_rate / 40 * 100)
    c_yzt = clamp(50 + avg_pct * 10)
    c_h = clamp(max_h * 12.5)
    temp = 0.25 * c_zt + 0.20 * c_zb + 0.25 * c_prom + 0.15 * c_yzt + 0.15 * c_h
    return {
        "zt_n": zt_n, "zb_n": zb_n, "dt_n": dt_n, "yzt_n": yzt_n,
        "zbr": round(zbr, 1), "prom": prom, "prom_rate": round(prom_rate, 1),
        "avg_pct": round(avg_pct, 2), "max_h": max_h, "temp": round(temp),
    }


def fut_desc(p):
    n = p.get("net") or 0
    if n < 0:
        return T["fd_long"] % f"{abs(n):,}"
    return T["fd_short"] % f"{n:,}"


def build(D, zt):
    ds = ymd(D)
    zb = a.em_zb_pool(ds)
    dt = a.em_dt_pool(ds)
    yzt = a.em_yzt_pool(ds)
    sh = calc_short(zt, zb, dt, yzt)
    short_temp = sh["temp"]

    prev_day, prev_zt = find_day_with_pools(D - timedelta(days=1))
    prev_info = None
    if prev_day:
        prev_info = calc_short(prev_zt, a.em_zb_pool(ymd(prev_day)),
                               a.em_dt_pool(ymd(prev_day)), a.em_yzt_pool(ymd(prev_day)))
        prev_info["date"] = dash(prev_day)

    df = a.tdx_daily_package(ds)
    df["pct"] = (df["close"] / df["prev_close"] - 1) * 100
    A = df[a_share_mask(df)]
    up = int((A["pct"] > 0).sum())
    down = int((A["pct"] < 0).sum())
    flat = int((A["pct"] == 0).sum())
    down5 = int((A["pct"] <= -5).sum())
    total_n = up + down + flat
    up_ratio = round(up / total_n * 100, 1) if total_n else 0.0
    amount = float(A[A["market"].isin(["sh", "sz"])]["amount"].sum())

    fut_asof = T["none"]
    prods = {}
    try:
        fut = json.loads((DATA / "futures-data.json").read_text(encoding="utf-8"))
        fut_asof = fut.get("asOf") or T["none"]
        prods = {p.get("code"): p for p in fut.get("products", [])}
    except Exception:
        pass
    ic, im_, if_, ih = (prods.get(k, {}) for k in ("IC", "IM", "IF", "IH"))
    icim_wan = ((ic.get("net") or 0) + (im_.get("net") or 0)) / 10000.0
    im_wan = abs(im_.get("net") or 0) / 10000.0

    real_asof = T["none"]
    shares, changes, idxs = [], [], {}
    try:
        real = json.loads((DATA / "real-data.json").read_text(encoding="utf-8"))
        real_asof = real.get("asOf") or T["none"]
        shares = ((real.get("shareSeries") or {}).get("6只合计") or [])
        changes = real.get("changes") or []
        idxs = real.get("indexSeries") or {}
    except Exception:
        pass
    share_total = float(shares[-1]) if shares else 0.0
    share_chg = float(changes[-1]) if changes else 0.0
    roll20 = 0.0
    flow_pct = 50.0
    if len(changes) >= 21:
        roll20 = float(sum(changes[-20:]))
        rolls = [sum(changes[i - 19:i + 1]) for i in range(20, len(changes))]
        flow_pct = pct_rank(rolls[-240:], roll20)
    elif changes:
        roll20 = float(sum(changes))

    idx_pcts = []
    for nm in ("沪深300", "中证1000"):
        seq = idxs.get(nm) or []
        if seq:
            idx_pcts.append(pct_rank(seq[-250:], float(seq[-1])))
    val_pct = sum(idx_pcts) / len(idx_pcts) if idx_pcts else 50.0
    value_score = round(100 - val_pct)
    flow_score = round(clamp(flow_pct))
    mid_temp = round(0.55 * value_score + 0.45 * flow_score)

    breadth_score = round(clamp(up_ratio / 75 * 100))
    hedge_score = round(clamp(100 - icim_wan / 30 * 100))

    if sh["zt_n"] > sh["dt_n"]:
        zt_note, zt_tone = T["r_zt_more"], ("hot" if sh["zt_n"] > sh["dt_n"] * 2 else "mid")
    elif sh["dt_n"] > sh["zt_n"]:
        zt_note, zt_tone = T["r_dt_more"], "cold"
    else:
        zt_note, zt_tone = T["r_zt_flat"], "mid"
    breadth_tone = "hot" if up_ratio >= 55 else ("cold" if up_ratio < 25 else "mid")
    zbr_tone = "cold" if sh["zbr"] > 35 else ("hot" if sh["zbr"] < 20 else "mid")
    amount_tone = "hot" if amount >= 1.8e12 else ("cold" if amount < 1.0e12 else "mid")
    reads = [
        {"label": T["r_zt_dt"], "value": f"{sh['zt_n']} / {sh['dt_n']}", "note": zt_note, "tone": zt_tone},
        {"label": T["r_up"], "value": f"{up_ratio}%", "note": T["r_up_note"] % (up, down), "tone": breadth_tone},
        {"label": T["r_zbr"], "value": f"{sh['zbr']}%", "note": T["r_zbr_note"] % sh["zb_n"], "tone": zbr_tone},
        {"label": T["r_amt"], "value": fmt_amount(amount), "note": T["r_amt_note"], "tone": amount_tone},
    ]

    bi = band_idx(short_temp)
    short_band_txt = T["bands"][bi]
    short_state = state_of(short_temp)
    if prev_info:
        dlt = short_temp - prev_info["temp"]
        if dlt > 3:
            trend = T["d_up"]
        elif dlt < -3:
            trend = T["d_down"]
        else:
            trend = T["d_flat"]
        short_delta = T["d_vs"] % (short_date(prev_info["date"]), prev_info["temp"],
                                    T["bands"][band_idx(prev_info["temp"])], trend)
        if trend != T["d_flat"]:
            short_delta += T["d_gain"] % abs(dlt)
    else:
        trend = T["t_flat"]
        short_delta = T["d_na"]

    if mid_temp >= 70:
        mid_band = T["mid_bands"][3]
    elif mid_temp >= 55:
        mid_band = T["mid_bands"][2]
    elif mid_temp >= 40:
        mid_band = T["mid_bands"][1]
    else:
        mid_band = T["mid_bands"][0]
    mid_delta = T["mid_delta"] % (f"{val_pct:.0f}", T["mid_add"] if roll20 >= 0 else T["mid_sub"],
                                  f"{abs(roll20):.1f}", f"{flow_pct:.0f}")

    if short_temp < 40 and mid_temp >= 55:
        hl = 0
    elif short_temp < 40:
        hl = 1
    elif short_temp < 60:
        hl = 2
    elif short_temp < 80:
        hl = 3
    else:
        hl = 4
    same_dir = T["same"] if (short_temp >= 50) == (mid_temp >= 50) else T["diverge"]
    headline = T["headlines"][hl]
    sub = T["sub"] % (short_delta, mid_delta, same_dir)

    dims = [
        {"key": "short", "name": T["d_short"], "value": T["v_short"] % short_temp, "score": short_temp,
         "state": short_state, "label": T["labels_short"][bi],
         "insight": T["ins_short"] % (sh["prom_rate"], sh["prom"], sh["yzt_n"],
                                      f"{sh['avg_pct']:+.2f}%", sh["max_h"], sh["zbr"]),
         "src": T["src_four"] % short_date(dash(D))},
        {"key": "breadth", "name": T["d_breadth"], "value": T["v_pct"] % f"{up_ratio}",
         "score": breadth_score, "state": state_of(breadth_score),
         "label": (T["dl_breadth"][0] if breadth_score < 20 else T["dl_breadth"][1] if breadth_score < 40
                   else T["dl_breadth"][2] if breadth_score < 60 else T["dl_breadth"][3]),
         "insight": T["ins_breadth"] % (up, down, flat, down5, up_ratio),
         "src": T["src_tdx"] % short_date(dash(D))},
        {"key": "hedge", "name": T["d_hedge"], "value": T["v_hedge"] % f"{icim_wan:.1f}",
         "score": hedge_score, "state": state_of(hedge_score),
         "label": (T["dl_hedge"][2] if hedge_score >= 60 else T["dl_hedge"][1] if hedge_score >= 40
                   else T["dl_hedge"][0]),
         "insight": T["ins_hedge"] % (f"{icim_wan:.1f}", f"{im_wan:.1f}", fut_desc(if_), fut_desc(ih)),
         "src": T["src_cffex"] % short_date(fut_asof)},
        {"key": "flow", "name": T["d_flow"], "value": T["v_flow"] % f"{share_chg:+.2f}",
         "score": flow_score, "state": state_of(flow_score),
         "label": (T["dl_flow"][2] if flow_score >= 60 else T["dl_flow"][1] if flow_score >= 40
                   else T["dl_flow"][0]),
         "insight": T["ins_flow"] % (f"{share_total:.2f}", f"{share_chg:+.2f}",
                                      f"{roll20:+.2f}", f"{flow_pct:.0f}"),
         "src": T["src_sse"] % short_date(real_asof)},
        {"key": "value", "name": T["d_value"], "value": T["v_value"] % f"{val_pct:.0f}",
         "score": value_score, "state": state_of(value_score),
         "label": (T["dl_value"][2] if value_score >= 65 else T["dl_value"][1] if value_score >= 40
                   else T["dl_value"][0]),
         "insight": T["ins_value"] % f"{val_pct:.0f}",
         "src": T["src_idx"] % short_date(real_asof)},
    ]

    concl = T["concl"][bi]
    if trend == T["d_up"]:
        t_word = T["t_up"]
    elif trend == T["d_down"]:
        t_word = T["t_down"]
    else:
        t_word = T["t_flat"]
    j1 = {"n": 1, "tag": T["j1_tag"],
          "title": T["j1_title"] % (short_temp, t_word),
          "body": T["j1_body"] % (sh["zt_n"], sh["dt_n"], sh["zbr"], sh["prom_rate"],
                                  f"{sh['avg_pct']:+.2f}%", sh["max_h"], concl)}
    wi = 0 if up_ratio < 25 else (1 if up_ratio < 45 else (2 if up_ratio < 70 else 3))
    j2_tail = T["j2_tail_a"] if (icim_wan >= 10 and up_ratio < 45) else T["j2_tail_b"]
    j2 = {"n": 2, "tag": T["j2_tag"],
          "title": T["j2_title"] % (f"{up_ratio}", T["wdesc"][wi], f"{icim_wan:.1f}"),
          "body": T["j2_body"] % (up, down, down5, f"{icim_wan:.1f}", f"{im_wan:.1f}",
                                  fut_desc(if_), fut_desc(ih), j2_tail)}
    j3_tail = T["j3_tail_a"] if (roll20 > 0 and value_score >= 55) else T["j3_tail_b"]
    j3 = {"n": 3, "tag": T["j3_tag"],
          "title": T["j3_title"] % (T["j3_add"] if roll20 >= 0 else T["j3_sub"], f"{abs(roll20):.1f}", f"{share_chg:+.2f}"),
          "body": T["j3_body"] % (f"{share_total:.2f}", f"{share_chg:+.2f}", f"{roll20:+.2f}",
                                  f"{flow_pct:.0f}", f"{val_pct:.0f}", j3_tail)}

    ai = 0 if short_temp < 30 else (1 if short_temp < 55 else (2 if short_temp < 80 else 3))
    s1 = up_ratio >= 40
    s2 = sh["zbr"] <= 30
    s3 = sh["zt_n"] >= 80 and sh["dt_n"] <= 10
    met = sum([s1, s2, s3])
    action = {
        "stance": T["stances"][ai], "plan": T["plans"][ai],
        "signalsTitle": T["sig_title"] % met,
        "signals": [
            {"text": T["signals"][0], "now": T["now"] % f"{up_ratio}%"},
            {"text": T["signals"][1], "now": T["now"] % f"{sh['zbr']}%"},
            {"text": T["signals"][2], "now": T["now"] % f"{sh['zt_n']} / {sh['dt_n']}"},
        ],
        "warn": T["warn"],
    }

    zt_ind = Counter(x.get("industry") or T["none"] for x in zt).most_common(5)
    dt_ind = Counter(x.get("industry") or T["none"] for x in dt).most_common(3)
    ladder = Counter((x.get("limit_days") or 0) for x in zt)
    ladder_txt = T["ladder_sep"].join(
        T["ladder_fmt"] % (k, v) for k, v in sorted(ladder.items(), reverse=True))
    md = short_date(dash(D))
    l2 = T["join"].join(f"{n} {c}" for n, c in zt_ind) if zt_ind else T["w_none"]
    l3 = T["join"].join(f"{n} {c}" for n, c in dt_ind) if dt_ind else T["w_none"]
    leads = [
        {"name": T["w1"], "body": T["w1_body"] % (fut_desc(if_), fut_desc(ih), f"{share_chg:+.2f}")},
        {"name": T["w2"] % md, "body": l2},
        {"name": T["w3"] % md, "body": l3},
        {"name": T["w4"], "body": T["w4_body"] % (sh["max_h"], ladder_txt or T["ladder_empty"])},
    ]

    sources = [
        {"name": T["s1_name"], "host": T["s1_host"], "url": T["s1_url"], "use": T["s1_use"] % md},
        {"name": T["s2_name"], "host": T["s2_host"], "url": T["s2_url"], "use": T["s2_use"] % md},
        {"name": T["s3_name"], "host": T["s3_host"], "url": T["s3_url"], "use": T["s3_use"] % fut_asof},
        {"name": T["s4_name"], "host": T["s4_host"], "url": T["s4_url"], "use": T["s4_use"] % real_asof},
    ]
    built = TODAY.isoformat()
    note = T["note"] % (dash(D), T["weekday"][D.weekday()], built)

    return {
        "asOf": dash(D),
        "builtAt": built,
        "title": T["title"],
        "motto": T["motto"],
        "verdict": {
            "shortTemp": short_temp, "shortBand": short_band_txt, "shortDelta": short_delta,
            "midTemp": mid_temp, "midBand": mid_band, "midDelta": mid_delta,
            "headline": headline, "sub": sub,
        },
        "reads": reads,
        "dims": dims,
        "judgments": [j1, j2, j3],
        "action": action,
        "watch": {"title": T["w_title"], "leads": leads},
        "sources": sources,
        "note": note,
        "auto": True,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="YYYYMMDD; default = latest trading day with pool data")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    if args.date:
        D = datetime.strptime(args.date, "%Y%m%d").date()
        zt = a.em_zt_pool(ymd(D))
        if not zt:
            print(f"[ERROR] {args.date}: limit-up pool empty")
            sys.exit(2)
    else:
        D, zt = find_day_with_pools(TODAY)
        if not D:
            print("[ERROR] no trading day with pool data in last 12 days")
            sys.exit(2)

    cur = DATA / "sentiment-data.json"
    if not args.dry_run and not args.force and cur.exists():
        try:
            old = json.loads(cur.read_text(encoding="utf-8"))
            if old.get("asOf") == dash(D) and old.get("auto") is True:
                print(f"[SKIP] up to date: {dash(D)}")
                return
        except Exception:
            pass

    try:
        out = build(D, zt)
    except ValueError as e:
        print(f"[ERROR] tdx package unavailable: {e}")
        sys.exit(3)

    if args.dry_run:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return

    text = json.dumps(out, ensure_ascii=False, indent=2)
    cur.write_text(text, encoding="utf-8")
    (DATA / "sentiment-data.js").write_text("module.exports = " + text + "\n", encoding="utf-8")

    with (DATA / "sentiment-history.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "asOf": out["asOf"], "shortTemp": out["verdict"]["shortTemp"],
            "midTemp": out["verdict"]["midTemp"], "zt": out["reads"][0]["value"],
            "upRatio": out["reads"][1]["value"], "breakRate": out["reads"][2]["value"],
            "amount": out["reads"][3]["value"], "builtAt": out["builtAt"],
        }, ensure_ascii=False) + "\n")

    print(f"[OK] asOf={out['asOf']} short={out['verdict']['shortTemp']} "
          f"mid={out['verdict']['midTemp']} zt/dt={out['reads'][0]['value']} "
          f"up={out['reads'][1]['value']} zbr={out['reads'][2]['value']} amount={out['reads'][3]['value']}")


if __name__ == "__main__":
    main()
