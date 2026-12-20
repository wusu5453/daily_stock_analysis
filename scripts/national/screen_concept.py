# -*- coding: utf-8 -*-
"""按用户新口径做 A 股全市场选股：不看 PE，只看「概念 + 筹码 + 庄 + 人气」。

与 screen.py 的区别（2026-11-11 用户改规则）：
  - PE(TTM) 从硬门槛中移除，只作信息列展示；亏损股/微利股不再被排除
  - 评分体系从「业绩实物背书 + 技术四要素」改为四个维度各 4 项：
      C 概念  题材归属 / 当日主线行业 / 板块涨幅 / 标签丰富度
      K 筹码  获利比例 / 90%集中度 / 平均成本 / 筹码峰
      Z 庄    股东户数 / 机构龙虎榜净买 / 缩量横盘 / 低换手锁仓
      H 人气  东财人气榜 / 排名升温 / 成交额换手 / 涨停·龙虎榜上榜
  - 放开量比<=1、涨跌幅 -2~+5 的旧约束（题材股本就放量），只剔一字板与跌停
  - 异动池从「排除」改为「人气证据 + 风险标注」

数据通道（本机实测 2026-11-11）：
  tdx_daily_package  通达信盘后包      全市场 OHLC + 成交额，免 Key
  tencent_quote      qt.gtimg.cn       市值/换手/量比/PE(仅展示)/僵尸报价
  emappdata          stockrank POST    东财股吧人气榜 Top100（pageSize 上限 100）
  push2ex            getTopicZTPool    涨停池（含连板数/封单/所属行业/炸板次数）
  push2ex            getTopicZBPool    炸板池
  push2              api/qt/slist      个股概念板块归属 + 板块当日涨跌幅
  datacenter-web     RPT_ORGANIZATION_TRADE_DETAILS / RPT_DAILYBILLBOARD_DETAILSNEW
  tencent_kline      qfq 日线          地量/均线粘合/振幅/筹码分布
  holder_num_change  股东户数变化（散户多少）

用法：
  python screen_concept.py --date 2026-11-11 --top 15
  python screen_concept.py --date 2026-11-11 --mcap-min 30 --mcap-max 300 --top 20
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from datetime import date as _date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import requests

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import asd_runtime as a  # noqa: E402

DEFAULT_OUT = Path(__file__).resolve().parents[2] / "outputs"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

EXCLUDE_KW = ["航天", "航空", "火箭", "卫星", "北斗", "机器人", "军工",
              "船舶", "兵器", "导弹", "无人机"]
EXCLUDE_PREFIX = ("N", "C", "*ST", "ST", "PT", "S*ST", "XD", "XR", "DR")
SH_PREFIX = ("600", "601", "603", "605")
SZ_PREFIX = ("000", "001", "002", "003", "300", "301")


def is_a_share_stock(market: str, code: str) -> bool:
    if market == "sh":
        return code.startswith(SH_PREFIX)
    if market == "sz":
        return code.startswith(SZ_PREFIX)
    return False


def em_sess() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"})
    return s


def batch_quote(codes: list[str], size: int = 70) -> dict:
    out: dict = {}
    for i in range(0, len(codes), size):
        try:
            out.update(a.tencent_quote(codes[i:i + size]))
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] quote 批次 {i//size} 失败: {type(exc).__name__}", file=sys.stderr)
        time.sleep(0.10)
    return out


# ---------- 四个外部情绪源 ----------

def popularity_rank(s: requests.Session) -> dict:
    """东财股吧人气榜 Top100。返回 {code: {rk, his_rc}}。"""
    try:
        r = s.post("https://emappdata.eastmoney.com/stockrank/getAllCurrentList",
                   json={"appId": "appId01",
                         "globalId": "786e4c21-70dc-435a-93bb-38",
                         "marketType": "", "pageNo": 1, "pageSize": 100},
                   timeout=15)
        data = r.json().get("data") or []
        return {str(x["sc"])[-6:]: {"rk": int(x.get("rk") or 0),
                                    "his_rc": int(x.get("hisRc") or 0)} for x in data}
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] 人气榜不可用: {type(exc).__name__}", file=sys.stderr)
        return {}


def zt_pools(s: requests.Session, date: str) -> tuple[list, list]:
    """涨停池 + 炸板池。"""
    ymd = date.replace("-", "")
    out = []
    for endpoint, dpt in [("getTopicZTPool", "wz.ztzt"), ("getTopicZBPool", "wz.ztzt")]:
        try:
            r = s.get(f"https://push2ex.eastmoney.com/{endpoint}", params={
                "ut": "7eea3edcaed734bea9cbfc24409ed989", "dpt": dpt,
                "Pageindex": 0, "pagesize": 300, "sort": "fbt:asc", "date": ymd},
                timeout=15)
            pool = ((r.json().get("data") or {}).get("pool")) or []
            out.append(pool)
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] {endpoint} 不可用: {type(exc).__name__}", file=sys.stderr)
            out.append([])
    return out[0], out[1]


def concept_blocks(s: requests.Session, code: str) -> dict:
    """个股概念板块归属（push2 slist）。返回 tags / 板块涨幅均值 / 强势板块命中。"""
    mkt = "1" if code.startswith(("6", "9")) else "0"
    try:
        r = s.get("https://push2.eastmoney.com/api/qt/slist/get", params={
            "fltt": "2", "invt": "2", "secid": f"{mkt}.{code}",
            "spt": "3", "pi": "0", "pz": "200", "po": "1",
            "fields": "f12,f14,f3,f128"}, timeout=12)
        diff = ((r.json().get("data") or {}).get("diff")) or {}
        items = diff.values() if isinstance(diff, dict) else diff
        boards = [{"name": it.get("f14", ""),
                   "chg": float(it.get("f3") or 0)} for it in items if it.get("f14")]
        chgs = [b["chg"] for b in boards if isinstance(b["chg"], (int, float))]
        return {"tags": [b["name"] for b in boards],
                "n_tags": len(boards),
                "avg_board_chg": round(float(np.mean(chgs)), 2) if chgs else None,
                "n_up_boards": sum(1 for x in chgs if x > 0)}
    except Exception:  # noqa: BLE001
        return {"tags": [], "n_tags": 0, "avg_board_chg": None, "n_up_boards": 0}


def billboard(s: requests.Session, date: str) -> tuple[dict, set]:
    """龙虎榜机构净买 + 近 20 个自然日上榜名单。"""
    since = ( _date.fromisoformat(date) - timedelta(days=20) ).isoformat()
    inst: dict = {}
    listed: set = set()
    try:
        r = s.get("https://datacenter-web.eastmoney.com/api/data/v1/get", params={
            "reportName": "RPT_ORGANIZATION_TRADE_DETAILS", "columns": "ALL",
            "pageSize": 500, "sortColumns": "TRADE_DATE", "sortTypes": "-1",
            "filter": f"(TRADE_DATE>='{since}')"}, timeout=20)
        rows = ((r.json().get("result") or {}).get("data")) or []
        for x in rows:
            c = str(x.get("SECURITY_CODE") or "")
            if not c:
                continue
            net = float(x.get("BUY_AMT") or 0) - float(x.get("SELL_AMT") or 0)
            inst[c] = inst.get(c, 0.0) + net
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] 机构龙虎榜不可用: {type(exc).__name__}", file=sys.stderr)
    try:
        r = s.get("https://datacenter-web.eastmoney.com/api/data/v1/get", params={
            "reportName": "RPT_DAILYBILLBOARD_DETAILSNEW", "columns": "ALL",
            "pageSize": 500, "sortColumns": "TRADE_DATE", "sortTypes": "-1",
            "filter": f"(TRADE_DATE>='{since}')"}, timeout=20)
        rows = ((r.json().get("result") or {}).get("data")) or []
        for x in rows:
            c = str(x.get("SECURITY_CODE") or "")
            if c and len(c) == 6 and c[0] in "0136":
                listed.add(c)
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] 龙虎榜名单不可用: {type(exc).__name__}", file=sys.stderr)
    return inst, listed


# ---------- 量价 / 筹码 ----------

def tech_and_chip(symbol: str, quote: dict) -> dict:
    """140 根前复权日线：缩量横盘、振幅、锁仓、筹码集中度。"""
    res = {"kline_ok": False}
    try:
        k = a.tencent_kline(symbol, period="day", adjust="qfq", count=140)
    except Exception as exc:  # noqa: BLE001
        res["kline_error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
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
    res["dry"] = bool(res["dry_ratio"] is not None and res["dry_ratio"] < 0.80)

    ma5, ma10, ma20 = (float(np.nanmean(c[-n:])) for n in (5, 10, 20))
    spread = (max(ma5, ma10, ma20) - min(ma5, ma10, ma20)) / min(ma5, ma10, ma20)
    res["ma_spread_pct"] = round(spread * 100, 2)
    res["ma_converge"] = bool(spread < 0.035)

    amp20 = float((np.nanmax(h[-20:]) - np.nanmin(l[-20:])) / np.nanmin(l[-20:]) * 100)
    res["amp20_pct"] = round(amp20, 2)
    res["tight_box"] = bool(res["dry"] and amp20 < 18)          # 缩量窄幅 = 吸筹/锁仓
    res["ret20_pct"] = round(float((c[-1] / c[-21] - 1) * 100), 2)
    res["locked"] = bool(float(quote.get("turnover_pct") or 0) < 3.0 and res["ret20_pct"] > 0)

    hi, lo = float(np.nanmax(h[-120:])), float(np.nanmin(l[-120:]))
    res["pos120"] = round((c[-1] - lo) / (hi - lo), 3) if hi > lo else None

    try:
        fmc = float(quote.get("float_mcap_yi") or 0)
        px = float(quote.get("price") or 0)
        if fmc > 0 and px > 0:
            turn = v * 100.0 / (fmc * 1e8 / px) * 100.0
            cdf = pd.DataFrame({"date": pd.to_datetime(k["date"]), "high": h, "low": l,
                                "close": c, "turn": np.clip(turn, 0, 100)})
            chip = a.chip_distribution(cdf)
            res["profit_ratio"] = round(float(chip["profit_ratio"]), 3)
            res["concentration_90"] = round(float(chip["concentration_90"]), 4)
            res["avg_cost"] = round(float(chip["avg_cost"]), 2)
            res["peak_price"] = round(float(chip["peak_price"]), 2)
            res["chip_concentrated"] = bool(res["concentration_90"] < 0.15)
            res["above_cost"] = bool(px > res["avg_cost"])
            res["near_peak"] = bool(abs(px / res["peak_price"] - 1) < 0.10)
            res["profit_mid"] = bool(0.45 <= res["profit_ratio"] <= 0.85)
    except Exception as exc:  # noqa: BLE001
        res["chip_error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    ap.add_argument("--mcap-min", type=float, default=50)
    ap.add_argument("--mcap-max", type=float, default=200)
    ap.add_argument("--allow-theme", action="store_true", help="保留航天/机器人/军工概念股，不做名称关键词剔除")
    ap.add_argument("--turn-min", type=float, default=0.3)
    ap.add_argument("--turn-max", type=float, default=25.0)
    ap.add_argument("--limit-tech", type=int, default=120, help="做 K线/筹码的候选数上限")
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--out", default=str(DEFAULT_OUT / "screen_concept_latest.json"))
    args = ap.parse_args()

    print(f"[1/7] 通达信盘后包 {args.date} ...", file=sys.stderr)
    pkg = a.tdx_daily_package(args.date)
    pkg = pkg[pkg["market"].isin(["sh", "sz"])].copy()
    pkg["code"] = pkg["code"].astype(str).str.zfill(6)
    pkg = pkg[[is_a_share_stock(m, c) for m, c in zip(pkg["market"], pkg["code"])]]
    pkg = pkg[pkg["volume"] > 0]
    pkg = pkg[~pkg["name"].str.upper().str.contains("ST|退", regex=True, na=False)]
    print(f"      A股个股 {len(pkg)} 只（剔科创/北交所/ST/停牌）", file=sys.stderr)

    print("[2/7] 腾讯批量行情（PE 仅展示，不筛）...", file=sys.stderr)
    q = batch_quote(pkg["code"].tolist())
    print(f"      取到 {len(q)} 只报价", file=sys.stderr)

    s = em_sess()
    print("[3/7] 人气榜 / 涨停池 / 炸板池 / 龙虎榜 ...", file=sys.stderr)
    pop = popularity_rank(s)
    zt, zb = zt_pools(s, args.date)
    inst, bill = billboard(s, args.date)
    zt_codes = {str(x["c"]) for x in zt}
    zb_codes = {str(x["c"]) for x in zb}
    zt_info = {str(x["c"]): x for x in zt}
    # 当日主线行业：涨停数 >= 3 的 hybk
    hy_counter = Counter(x.get("hybk") or "" for x in zt)
    mainline = {k for k, n in hy_counter.items() if k and n >= 3}
    amount_rank = pkg[["code", "amount"]].copy()
    amount_rank["amt_pct"] = amount_rank["amount"].rank(pct=True)
    amt_pct = dict(zip(amount_rank["code"], amount_rank["amt_pct"]))
    print(f"      人气榜 {len(pop)} / 涨停 {len(zt)} / 炸板 {len(zb)} / "
          f"龙虎榜 {len(bill)} / 机构净买 {len(inst)}；主线行业 {sorted(mainline)}",
          file=sys.stderr)

    print("[4/7] 硬门槛（无 PE 条件）...", file=sys.stderr)
    try:
        monitor = {str(x.get("code")) for x in a.em_stock_monitor() if x.get("code")}
    except Exception:  # noqa: BLE001
        monitor = set()
    try:
        an = a.em_price_anomaly(page_size=200)
        anomaly = {str(it.get("code"))[-6:] for it in (an.get("items") or [])
                   if isinstance(it, dict) and it.get("code")}
    except Exception:  # noqa: BLE001
        anomaly = set()

    rows = []
    for _, r in pkg.iterrows():
        code = r["code"]
        qq = q.get(code)
        if not qq or qq.get("is_stale"):
            continue
        name = str(qq.get("name") or r["name"])
        if name.upper().startswith(EXCLUDE_PREFIX) or "退" in name:
            continue
        if (not args.allow_theme and any(kw in name for kw in EXCLUDE_KW)) or code in monitor:
            continue
        mcap = float(qq.get("mcap_yi") or 0)
        turn = float(qq.get("turnover_pct") or 0)
        chg = float(qq.get("change_pct") or 0)
        px, lu, ld = (float(qq.get(k) or 0) for k in ("price", "limit_up", "limit_down"))
        if not (args.mcap_min <= mcap <= args.mcap_max):
            continue
        if not (args.turn_min <= turn <= args.turn_max):
            continue
        if chg <= -9.5:                                   # 不接跌停/近跌停
            continue
        # 一字板：买不进且量价失真
        if lu > 0 and px >= lu * 0.999 and abs(float(r["high"]) - float(r["low"])) < 1e-6:
            continue
        rows.append({
            "code": code, "name": name, "close": px,
            "mcap_yi": round(mcap, 2), "pe_ttm": qq.get("pe_ttm"), "pb": qq.get("pb"),
            "turnover_pct": turn, "vol_ratio": qq.get("vol_ratio"),
            "change_pct": chg, "amount_wan": qq.get("amount_wan"),
            "amt_pct": round(float(amt_pct.get(code) or 0), 3),
            "pop_rk": pop.get(code, {}).get("rk"),
            "pop_his_rc": pop.get(code, {}).get("his_rc"),
            "in_zt": code in zt_codes, "in_zb": code in zb_codes,
            "in_billboard": code in bill, "in_anomaly": code in anomaly,
            "inst_net_wan": round(inst.get(code, 0) / 1e4, 2),
            "zt_lbc": (zt_info.get(code) or {}).get("lbc"),
            "zt_hybk": (zt_info.get(code) or {}).get("hybk"),
        })
    print(f"      硬门槛通过 {len(rows)} 只（旧口径含 PE 时为 656 只）", file=sys.stderr)

    # 两条候选来源，避免只选到已启动的票：
    #   A 情绪已起：人气榜 / 涨停·炸板 / 龙虎榜 / 成交额前列
    #   B 庄在吸筹：全市场最低量比 + 最低换手（洗盘末期）
    def emo_score(x):
        return (3 if x["in_zt"] else 0) + (2 if x["pop_rk"] else 0) + \
               (1 if x["in_billboard"] else 0) + (1 if x["amt_pct"] > 0.8 else 0) + \
               (1 if x["zt_lbc"] and x["zt_lbc"] >= 2 else 0)
    A = sorted(rows, key=lambda x: (-emo_score(x), x["pop_rk"] or 9999))[: args.limit_tech // 2]
    B = sorted(rows, key=lambda x: ((x["vol_ratio"] or 99), x["turnover_pct"]))[: args.limit_tech // 2]
    seen, short = set(), []
    for x in A + B:
        if x["code"] not in seen:
            seen.add(x["code"])
            short.append(x)
    print(f"[5/7] 情绪线 {len(A)} + 吸筹线 {len(B)} → 去重 {len(short)} 只，跑 K线/筹码 ...",
          file=sys.stderr)
    for i, row in enumerate(short, 1):
        row.update(tech_and_chip(row["code"], q[row["code"]]))
        if i % 30 == 0:
            print(f"      {i}/{len(short)}", file=sys.stderr)

    # 四维打分（各 4 项）
    def score_dims(x):
        tags = x.get("tags") or []
        zt_hy = x.get("zt_hybk") or ""
        # 涨停池用行业简称（"汽车零部"），slist 用全称（"汽车零部件"）→ 双向子串匹配
        hit_mainline = bool(
            (zt_hy and zt_hy in mainline)
            or any(any(m in t or t in m for m in mainline) for t in tags if t)
        )
        C = [
            hit_mainline,                                             # C1 命中当日主线
            bool((x.get("n_up_boards") or 0) >= 3),                  # C2 所属板块多数飘红
            bool((x.get("n_tags") or 0) >= 8),                       # C3 题材标签丰富
            bool((x.get("avg_board_chg") or -9) > 0),                # C4 板块均值上涨
        ]
        K = [bool(x.get("profit_mid")), bool(x.get("chip_concentrated")),
             bool(x.get("above_cost")), bool(x.get("near_peak"))]
        Z = [bool(x.get("holder_concentrating")), bool((x.get("inst_net_wan") or 0) > 0),
             bool(x.get("tight_box")), bool(x.get("locked"))]
        H = [bool(x.get("pop_rk") and x["pop_rk"] <= 100),
             bool((x.get("pop_his_rc") or 0) > 0),
             bool((x.get("amt_pct") or 0) > 0.8 or (x.get("turnover_pct") or 0) > 3),
             bool(x.get("in_zt") or x.get("in_zb") or x.get("in_billboard") or x.get("in_anomaly"))]
        return C, K, Z, H

    for x in short:
        C, K, Z, H = score_dims(x)
        x["dim_C"], x["dim_K"], x["dim_Z"], x["dim_H"] = sum(C), sum(K), sum(Z), sum(H)
        x["score"] = sum(map(sum, (C, K, Z, H)))
        x["dim_detail"] = {"C": C, "K": K, "Z": Z, "H": H}
    short.sort(key=lambda x: (-x["score"], x["pop_rk"] or 9999))

    # 概念归属只对前 30 查（每只一次请求，限流）
    pool_c = short[: min(30, len(short))]
    print(f"[6/7] 对前 {len(pool_c)} 只查概念板块归属 ...", file=sys.stderr)
    for x in pool_c:
        x.update(concept_blocks(s, x["code"]))
        time.sleep(0.25)
    # 股东户数只对前 20 查（datacenter 1 次/秒）
    pool_h = short[: min(20, len(short))]
    print(f"      对前 {len(pool_h)} 只补查股东户数 ...", file=sys.stderr)
    for x in pool_h:
        try:
            hs = a.holder_num_change(x["code"], page_size=2)
            if hs:
                x["holder_change_pct"] = round(float(hs[0].get("change_ratio") or 0), 2)
                x["holder_date"] = hs[0].get("date")
                x["holder_concentrating"] = bool(x["holder_change_pct"] < 0)
        except Exception as exc:  # noqa: BLE001
            x["holder_error"] = type(exc).__name__

    for x in short:
        C, K, Z, H = score_dims(x)
        x["dim_C"], x["dim_K"], x["dim_Z"], x["dim_H"] = sum(C), sum(K), sum(Z), sum(H)
        x["score"] = sum(map(sum, (C, K, Z, H)))
        x["dim_detail"] = {"C": C, "K": K, "Z": Z, "H": H}
    short.sort(key=lambda x: (-x["score"], x["pop_rk"] or 9999))
    top = short[: args.top]

    print("[7/7] 汇总 ...", file=sys.stderr)
    payload = {
        "date": args.date,
        "mode": "concept_chip_zhuang_popularity (PE 不参与筛选)",
        "source": "tdx package + tencent quote/kline + emappdata rank + push2ex pools + push2 slist + datacenter billboard",
        "universe": len(pkg), "quotes_ok": len(q), "hard_pass": len(rows),
        "tech_checked": len(short),
        "market_context": {
            "zt_count": len(zt), "zb_count": len(zb),
            "mainline_industries": sorted(mainline),
            "industry_zt_counts": hy_counter.most_common(12),
            "pop_rank_size": len(pop), "billboard_size": len(bill),
        },
        "hard_rules": {
            "mcap_yi": [args.mcap_min, args.mcap_max],
            "pe_ttm": "REMOVED — 只展示不筛选",
            "turnover_pct": [args.turn_min, args.turn_max],
            "exclude": "科创板/北交所/ST/退市/重点监控池/一字板/跌停/僵尸报价" + ("" if args.allow_theme else "/航天机器人"),
            "anomaly_pool": "不再排除，作为人气证据 + 风险标注",
        },
        "dimensions": {
            "C 概念": ["命中当日主线行业", "所属板块≥3个飘红", "题材标签≥8", "板块均值涨幅>0"],
            "K 筹码": ["获利比例0.45-0.85", "90%集中度<0.15", "现价>平均成本", "贴近筹码峰<10%"],
            "Z 庄": ["股东户数减少", "龙虎榜机构净买", "缩量窄幅横盘", "低换手锁仓不跌"],
            "H 人气": ["人气榜Top100", "排名升温hisRc>0", "成交额前20%/换手>3%", "涨停·炸板·龙虎榜·异动上榜"],
        },
        "candidates": top,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    print("\nCODE   NAME      CLOSE  市值亿  PE(仅展示) 换手%  涨跌% 人气rk | C K Z H 总/16 | 概念/行业")
    for x in top:
        print(f"{x['code']} {x['name']:<8} {x['close']:>7.2f} {x['mcap_yi']:>7.1f} "
              f"{str(x['pe_ttm']):>10} {x['turnover_pct']:>6.2f} {x['change_pct']:>6.2f} "
              f"{str(x.get('pop_rk') or '-'):>6} | {x['dim_C']} {x['dim_K']} {x['dim_Z']} {x['dim_H']} "
              f"{x['score']:>2}/16 | {','.join((x.get('tags') or [])[:4]) or x.get('zt_hybk') or '-'}")
    print(f"\nJSON: {out}")


if __name__ == "__main__":
    main()
