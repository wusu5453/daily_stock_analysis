# -*- coding: utf-8 -*-
"""盘中十佳 v0 — 工作日 12:00 午间快照选股（纯规则，不调用 LLM）。

定位
----
盘后 Top10 的盘中补充观察池：每天午间固定时点快照 + 历史留痕，
用于事后由 intraday_scorecard.py 回填当日收盘 / 次日开盘 / 次日收盘并检验有没有超额，
不构成实盘追高建议。

数据链路（全部为 GitHub Actions runner 已验证可访问的源）
  1) 腾讯指数 K 线 sh000852      -> 判断是否交易日 + 上一个交易日（取通达信封用）
  2) 通达信盘后包(上一交易日)     -> 沪深主板 + 创业板全市场代码/名称（剔除科创/北交）
  3) 腾讯批量实时行情 qt.gtimg.cn -> 现价/涨幅/换手/量比/成交额/市值/最高最低等
  4) 东财 clist（可选富化）       -> 行业归属 + 主力净流入；被限流/失败自动跳过
  5) 腾讯前复权日线 tencent_kline -> 入选候选的均线/位置/5日涨幅等技术结构

硬规则（对齐 Top10 的候选池口径，另剔科创/北交）
  沪深主板 + 创业板 · 非 ST/*ST/退市/次新 · 总市值 50-1000 亿
  涨幅 2%-7% · 换手率 3%-15% · 成交额 >= 2 亿 · 量比 1.0-8.0 · 振幅 0.3%-15%

打分（0-100，权重见 WEIGHTS_FULL / WEIGHTS_NO_SECTOR）
  momentum  当日涨幅甜区(60%) + 5日涨幅温和(40%)
  volume    量比(60%) + 成交额(40%)
  activity  换手率甜区
  liquidity 主力净流入占比(50%) + 成交额(50%)（无东财数据时退化为成交额）
  trend     均线站上/多头排列 + 60日区间位置 + 20日新高 + 乖离惩罚
  sector    所属行业当日中位涨幅/上涨占比的全行业分位（无东财数据时退出权重）
扣分：冲高回落(>=4% 扣 6 / >=6% 或触板回落 扣 10)、5日涨幅>20% 扣 6、乖离20日线>10% 扣 4、振幅>9% 扣 3

用法
  python scripts/national/intraday_pick.py --out-dir data/intraday
  python scripts/national/intraday_pick.py --dry-run --kline-limit 40   # 本地试跑不落盘
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import asd_runtime as a  # noqa: E402

CST = timezone(timedelta(hours=8))
BENCHMARK = "sh000852"
BENCHMARK_NAME = "中证1000"

TITLE = "盘中十佳"

WEIGHTS_FULL = {
    "momentum": 0.20,
    "volume": 0.20,
    "activity": 0.10,
    "liquidity": 0.15,
    "trend": 0.25,
    "sector": 0.10,
}
WEIGHTS_NO_SECTOR = {
    "momentum": 0.22,
    "volume": 0.22,
    "activity": 0.11,
    "liquidity": 0.17,
    "trend": 0.28,
}

RULES = {
    "universe": "沪深主板 + 创业板（剔除科创板 688/689、北交所、ST/*ST/退市、次新）",
    "mcap": "总市值 50-1000 亿",
    "chg": "涨幅 2%-7%",
    "turnover": "换手率 3%-15%",
    "amount": "成交额 >= 2 亿",
    "vol_ratio": "量比 1.0-8.0",
    "amplitude": "振幅 0.3%-15%（剔除一字板/停牌）",
    "exclude": "涨停/接近涨停剔除；冲高回落、5日涨幅过高、乖离过大扣分",
}

EXCLUDE_PREFIX = ("N", "C", "*ST", "ST", "PT", "S*ST", "XD", "XR", "DR")

EM_FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
EM_FIELDS = "f2,f3,f5,f6,f8,f10,f12,f14,f15,f16,f17,f18,f20,f21,f26,f62,f100"
EM_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def clamp(v, lo=0.0, hi=100.0):
    return max(lo, min(hi, float(v)))


def sweet(v, good_lo, good_hi, outer_lo, outer_hi):
    """甜区打分：落在 [good_lo, good_hi] 得 100，向外线性衰减到 0；None 给中性 50。"""
    if v is None:
        return 50.0
    v = float(v)
    if good_lo <= v <= good_hi:
        return 100.0
    if v < good_lo:
        if outer_lo is None:
            return 50.0
        if v <= outer_lo:
            return 0.0
        return 100.0 * (v - outer_lo) / (good_lo - outer_lo)
    if outer_hi is None:
        return 50.0
    if v >= outer_hi:
        return 0.0
    return 100.0 * (outer_hi - v) / (outer_hi - good_hi)


def num(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        return None if math.isnan(f) or math.isinf(f) else f
    s = str(v).strip().replace(",", "").replace("%", "")
    if s in ("", "-", "--", "None", "nan"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def market_of(code: str):
    """沪深主板 + 创业板；科创板/北交所返回 None（剔除）。"""
    if not (len(code) == 6 and code.isdigit()):
        return None
    if code.startswith(("600", "601", "603", "605")):
        return "sh"
    if code.startswith(("000", "001", "002", "003", "300", "301")):
        return "sz"
    return None


def is_a_share_stock(mkt: str, code: str) -> bool:
    """通达信箱的沪深主板+创业板（与 screen.py 口径一致，天然剔除科创/北交/指数/B股）。"""
    if mkt == "sh":
        return code.startswith(("600", "601", "603", "605"))
    if mkt == "sz":
        return code.startswith(("000", "001", "002", "003", "300", "301"))
    return False


def limit_pct_of(code: str) -> float:
    return 20.0 if code.startswith(("300", "301")) else 10.0


def session_of(now: datetime) -> str:
    if now.weekday() >= 5:
        return "weekend"
    hm = now.hour * 60 + now.minute
    if hm < 9 * 60 + 15:
        return "preopen"
    if hm < 9 * 60 + 30:
        return "auction"
    if hm <= 11 * 60 + 30:
        return "morning"
    if hm < 13 * 60:
        return "lunch_break"
    if hm <= 15 * 60:
        return "afternoon"
    return "closed"


def pct_rank(values, v):
    n = len(values)
    if n == 0 or v is None:
        return 50.0
    c = sum(1 for x in values if x <= v)
    return 100.0 * (c - 0.5) / n


# ---------------------------------------------------------------------------
# 数据抓取
# ---------------------------------------------------------------------------

def trade_context(now: datetime):
    """用中证1000日线判断：今天是否交易日、上一个已完成交易日。返回 (dates, trading_today, prev_trade)。"""
    k = a.tencent_kline(BENCHMARK, period="day", adjust=None, count=15)
    if k is None or len(k) == 0:
        raise RuntimeError("中证1000日线为空，无法判断交易日")
    dates = [str(x)[:10] for x in k["date"].tolist()]
    today = now.strftime("%Y-%m-%d")
    trading_today = bool(dates) and dates[-1] == today
    if trading_today:
        prev_trade = dates[-2] if len(dates) >= 2 else None
    else:
        prev_trade = dates[-1]
    return dates, trading_today, prev_trade


def fetch_universe(prev_trade: str):
    """上一交易日通达信封 -> 沪深主板 + 创业板代码/名称。"""
    pkg = a.tdx_daily_package(prev_trade.replace("-", ""))
    codes, names = [], {}
    for mkt, code, name in zip(pkg["market"].tolist(), pkg["code"].tolist(), pkg["name"].tolist()):
        code = str(code).strip()
        if is_a_share_stock(str(mkt), code) and market_of(code):
            codes.append(code)
            names[code] = str(name).strip()
    # 去重保序
    seen = set()
    uniq = []
    for c in codes:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq, names


def batch_tencent_quotes(codes, size=70):
    out = {}
    failed_chunks = 0
    for i in range(0, len(codes), size):
        chunk = codes[i:i + size]
        for attempt in range(2):
            try:
                out.update(a.tencent_quote(chunk))
                break
            except Exception as exc:  # noqa: BLE001
                if attempt == 1:
                    failed_chunks += 1
                    print(f"[WARN] tencent_quote chunk {i // size} 失败: {type(exc).__name__}: {str(exc)[:80]}",
                          file=sys.stderr)
                else:
                    time.sleep(0.8)
        time.sleep(0.06)
    return out, failed_chunks


def fetch_em_enrichment(timeout_total=80.0):
    """东财全市场列表（行业 f100 + 主力净流入 f62）。失败抛异常，由调用方降级。

    返回 (by_code, sector_stats):
      by_code[code] = {"industry": str|None, "main_inflow_yi": float|None}
      sector_stats[industry] = {"median_chg": float, "up_ratio": float, "n": int}
    """
    s = requests.Session()
    s.trust_env = False
    s.headers.update({"User-Agent": EM_UA, "Referer": "https://quote.eastmoney.com/"})
    rows, page, total = [], 1, None
    deadline = time.time() + timeout_total
    while True:
        if time.time() > deadline:
            raise RuntimeError("东财列表超时")
        data = None
        for attempt in range(3):
            try:
                r = s.get(
                    "https://push2.eastmoney.com/api/qt/clist/get",
                    params={"pn": page, "pz": 100, "po": 1, "np": 1, "fltt": 2, "invt": 2,
                            "fid": "f12", "fs": EM_FS, "fields": EM_FIELDS},
                    timeout=12,
                )
                j = r.json() if r.status_code == 200 else None
                if isinstance(j, dict) and j.get("rc") == 0 and isinstance(j.get("data"), dict):
                    data = j["data"]
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(1.5 * (attempt + 1))
        if data is None:
            raise RuntimeError(f"东财列表第 {page} 页失败")
        diff = data.get("diff") or []
        if total is None:
            total = int(data.get("total") or 0)
        rows.extend(diff)
        if not diff or len(rows) >= total:
            break
        page += 1
        time.sleep(0.35)

    by_code = {}
    ind_chgs = defaultdict(list)
    for x in rows:
        code = str(x.get("f12") or "").strip()
        if not code:
            continue
        ind = str(x.get("f100") or "").strip() or None
        flow = num(x.get("f62"))
        by_code[code] = {
            "industry": ind,
            "main_inflow_yi": (flow / 1e8 if flow is not None else None),
        }
        chg = num(x.get("f3"))
        if ind and chg is not None:
            ind_chgs[ind].append(chg)

    sector_stats = {}
    for ind, vals in ind_chgs.items():
        if len(vals) < 5:
            continue
        arr = np.array(vals, dtype=float)
        sector_stats[ind] = {
            "median_chg": float(np.median(arr)),
            "up_ratio": float((arr > 0).mean() * 100.0),
            "n": int(len(arr)),
        }
    return by_code, sector_stats


# ---------------------------------------------------------------------------
# 硬过滤 + 打分
# ---------------------------------------------------------------------------

def build_candidates(quotes, names):
    """对全市场快照做硬过滤，返回 (candidates, funnel, market_overview)。"""
    funnel = Counter({"universe": len(names)})
    candidates = []
    all_chg = []
    up = down = flat = 0
    limit_up = limit_down = 0
    for code, q in quotes.items():
        mkt = market_of(code)
        if not mkt:
            funnel["board_excluded"] += 1
            continue
        name = str(q.get("name") or names.get(code) or "").strip()
        if not name or q.get("is_stale"):
            funnel["stale_or_noname"] += 1
            continue
        price = num(q.get("price"))
        prev_close = num(q.get("last_close"))
        chg = num(q.get("change_pct"))
        high = num(q.get("high"))
        low = num(q.get("low"))
        if not price or price <= 0 or not prev_close or prev_close <= 0 or chg is None:
            funnel["bad_price"] += 1
            continue
        # 市场概览（全部 A 股，含被过滤的）
        all_chg.append(chg)
        if chg > 0:
            up += 1
        elif chg < 0:
            down += 1
        else:
            flat += 1
        lp = limit_pct_of(code)
        if chg >= lp - 0.5:
            limit_up += 1
        if chg <= -(lp - 0.5):
            limit_down += 1

        upper = name.upper()
        if any(upper.startswith(p) for p in EXCLUDE_PREFIX) or "ST" in upper or "退" in name:
            funnel["st_or_new_or_exdiv"] += 1
            continue

        mcap_yi = num(q.get("mcap_yi")) or 0.0
        turnover = num(q.get("turnover_pct"))
        amount_yi = (num(q.get("amount_wan")) or 0.0) / 1e4
        vol_ratio = num(q.get("vol_ratio"))
        amp = num(q.get("amplitude_pct"))
        if amp is None or amp <= 0:
            amp = (high - low) / prev_close * 100.0 if (high and low) else 0.0
        inflow_yi = None

        if not (50.0 <= mcap_yi <= 1000.0):
            funnel["mcap"] += 1
            continue
        if not (2.0 <= chg <= 7.0):
            funnel["chg"] += 1
            continue
        if turnover is None or not (3.0 <= turnover <= 15.0):
            funnel["turnover"] += 1
            continue
        if amount_yi < 2.0:
            funnel["amount"] += 1
            continue
        if vol_ratio is None or not (1.0 <= vol_ratio <= 8.0):
            funnel["vol_ratio"] += 1
            continue
        if not (0.3 <= amp <= 15.0):
            funnel["amplitude"] += 1
            continue
        if chg >= lp - 1.0:
            funnel["near_limit"] += 1
            continue

        candidates.append({
            "code": code,
            "name": name,
            "market": mkt,
            "price": price,
            "prev_close": prev_close,
            "open": num(q.get("open")),
            "high": high,
            "low": low,
            "chg_pct": chg,
            "turnover_pct": turnover,
            "vol_ratio": vol_ratio,
            "amount_yi": amount_yi,
            "mcap_yi": mcap_yi,
            "float_mcap_yi": num(q.get("float_mcap_yi")),
            "pe_ttm": num(q.get("pe_ttm")),
            "pb": num(q.get("pb")),
            "limit_up": num(q.get("limit_up")),
            "amplitude": amp,
            "main_inflow_yi": inflow_yi,
            "main_inflow_pct": None,
            "industry": None,
        })
    funnel["passed"] = len(candidates)
    market = {
        "n": up + down + flat,
        "up": up,
        "down": down,
        "flat": flat,
        "median_chg": round(float(np.median(all_chg)), 2) if all_chg else None,
        "limit_up": limit_up,
        "limit_down": limit_down,
    }
    return candidates, funnel, market


def aggregate_coarse_scores(candidates, em_by_code, sector_stats):
    """填充行业/资金/板块分，并算粗筛分（供选 kline 候选）。"""
    has_sector = bool(sector_stats)
    if em_by_code:
        for c in candidates:
            e = em_by_code.get(c["code"])
            if not e:
                continue
            c["industry"] = e.get("industry")
            inflow = e.get("main_inflow_yi")
            if inflow is not None and c["amount_yi"] > 0:
                c["main_inflow_yi"] = round(inflow, 3)
                c["main_inflow_pct"] = round(inflow / c["amount_yi"] * 100.0, 2)
    inds = list(sector_stats.keys())
    med_vals = [sector_stats[i]["median_chg"] for i in inds]
    up_vals = [sector_stats[i]["up_ratio"] for i in inds]
    for c in candidates:
        ind = c.get("industry")
        if has_sector and ind and ind in sector_stats:
            st = sector_stats[ind]
            c["sector_score"] = 0.6 * pct_rank(med_vals, st["median_chg"]) + 0.4 * pct_rank(up_vals, st["up_ratio"])
            c["sector_med"] = round(st["median_chg"], 2)
            c["sector_n"] = st["n"]
        else:
            c["sector_score"] = 50.0
            c["sector_med"] = None
            c["sector_n"] = None

    for c in candidates:
        chg_s = sweet(c["chg_pct"], 3.0, 6.5, 1.0, 9.0)
        vr_s = sweet(c["vol_ratio"], 1.8, 4.0, 1.0, 9.0)
        turn_s = sweet(c["turnover_pct"], 4.0, 9.0, 2.0, 18.0)
        amt_s = clamp((c["amount_yi"] - 1.5) / (10.0 - 1.5) * 100.0)
        if c.get("main_inflow_pct") is not None:
            inflow_s = clamp(50.0 + c["main_inflow_pct"] * 2.5)
            liq = 0.5 * inflow_s + 0.5 * amt_s
        else:
            liq = amt_s
        vol = 0.6 * vr_s + 0.4 * amt_s
        if has_sector and c.get("industry") in sector_stats:
            coarse = 0.25 * chg_s + 0.25 * vol + 0.15 * turn_s + 0.15 * liq + 0.20 * c["sector_score"]
        else:
            coarse = 0.3125 * chg_s + 0.3125 * vol + 0.1875 * turn_s + 0.1875 * liq
        c["coarse_score"] = round(coarse, 2)
    return candidates, has_sector


def tech_check(c: dict, trade_date: str):
    """拉 140 根前复权日线，用「截至上一交易日」的已完成 K 线算趋势结构。"""
    symbol = ("sh" if c["market"] == "sh" else "sz") + c["code"]
    out = {"ok": False}
    try:
        k = a.tencent_kline(symbol, period="day", adjust="qfq", count=140)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
        return out
    if k is None or len(k) < 60:
        out["error"] = f"K线仅 {0 if k is None else len(k)} 根"
        return out
    k = k.copy()
    k["date"] = k["date"].astype(str).str[:10]
    k = k[k["date"] < trade_date]
    if len(k) < 60:
        out["error"] = f"已完成K线仅 {len(k)} 根（次新/长期停牌）"
        return out
    cseries = pd.to_numeric(k["close"], errors="coerce").to_numpy(float)
    hseries = pd.to_numeric(k["high"], errors="coerce").to_numpy(float)
    lseries = pd.to_numeric(k["low"], errors="coerce").to_numpy(float)
    p = c["price"]
    ma5 = float(np.nanmean(cseries[-5:]))
    ma10 = float(np.nanmean(cseries[-10:]))
    ma20 = float(np.nanmean(cseries[-20:]))
    ma60 = float(np.nanmean(cseries[-60:]))
    high20 = float(np.nanmax(hseries[-20:]))
    high60 = float(np.nanmax(hseries[-60:]))
    low60 = float(np.nanmin(lseries[-60:]))
    high120 = float(np.nanmax(hseries[-120:])) if len(hseries) >= 120 else high60
    low120 = float(np.nanmin(lseries[-120:])) if len(lseries) >= 120 else low60
    chg5 = (p / cseries[-5] - 1.0) * 100.0 if cseries[-5] > 0 else 0.0
    chg20 = (p / cseries[-20] - 1.0) * 100.0 if cseries[-20] > 0 else 0.0
    bias20 = (p / ma20 - 1.0) * 100.0 if ma20 > 0 else 0.0
    pos60 = (p - low60) / (high60 - low60) * 100.0 if high60 > low60 else 50.0
    pos120 = (p - low120) / (high120 - low120) * 100.0 if high120 > low120 else 50.0
    ma_bull = bool(ma5 > ma10 > ma20)
    above_ma5 = bool(p > ma5)
    above_ma10 = bool(p > ma10)
    above_ma20 = bool(p > ma20)
    above_ma60 = bool(p > ma60)
    breakout20 = bool(p >= high20 * 0.999)

    pts = 0.0
    if above_ma5:
        pts += 10
    if above_ma10:
        pts += 10
    if above_ma20:
        pts += 15
    if above_ma60:
        pts += 10
    if ma_bull:
        pts += 10
    pts += 0.25 * sweet(pos60, 40.0, 85.0, 10.0, 100.0)
    if breakout20:
        pts += 20
    elif p >= high20 * 0.97:
        pts += 10
    if bias20 > 8.0:
        pts -= min(15.0, (bias20 - 8.0) * 3.0)
    trend_score = clamp(pts, 0.0, 100.0)

    out.update({
        "ok": True,
        "bars": int(len(k)),
        "ma5": round(ma5, 2),
        "ma10": round(ma10, 2),
        "ma20": round(ma20, 2),
        "ma60": round(ma60, 2),
        "above_ma5": above_ma5,
        "above_ma10": above_ma10,
        "above_ma20": above_ma20,
        "above_ma60": above_ma60,
        "ma_bull": ma_bull,
        "high20": round(high20, 2),
        "high60": round(high60, 2),
        "low60": round(low60, 2),
        "breakout20": breakout20,
        "bias20": round(bias20, 2),
        "pos60": round(pos60, 1),
        "pos120": round(pos120, 1),
        "chg5": round(chg5, 2),
        "chg20": round(chg20, 2),
        "trend_score": round(trend_score, 1),
    })
    return out


def finalize(c: dict, has_sector: bool):
    """技术面 + 最终加权 + 扣分 + 理由/风险标签。"""
    t = c["tech"]
    price = c["price"]
    prev_close = c["prev_close"]
    high = c.get("high") or price
    chg = c["chg_pct"]
    vr = c["vol_ratio"]
    turn = c["turnover_pct"]
    amp = c["amplitude"]
    amount_yi = c["amount_yi"]
    inflow_pct = c.get("main_inflow_pct")
    inflow_yi = c.get("main_inflow_yi")
    industry = c.get("industry")
    sector_score = c.get("sector_score", 50.0)

    chg_s = sweet(chg, 3.0, 6.5, 1.0, 9.0)
    chg5 = t["chg5"]
    chg5_s = sweet(chg5, 0.0, 12.0, -8.0, 25.0)
    vr_s = sweet(vr, 1.8, 4.0, 1.0, 9.0)
    amt_s = clamp((amount_yi - 1.5) / (10.0 - 1.5) * 100.0)
    turn_s = sweet(turn, 4.0, 9.0, 2.0, 18.0)
    if inflow_pct is not None:
        inflow_s = clamp(50.0 + inflow_pct * 2.5)
        liq = 0.5 * inflow_s + 0.5 * amt_s
    else:
        liq = amt_s
    momentum = 0.6 * chg_s + 0.4 * chg5_s
    volume = 0.6 * vr_s + 0.4 * amt_s
    activity = turn_s
    trend = t["trend_score"]

    # 扣分与风险
    penalty = 0.0
    risks = []
    hi_ret = (high - price) / prev_close * 100.0 if high and prev_close else 0.0
    touch_limit = bool(c.get("limit_up") and high >= c["limit_up"] * 0.999)
    if touch_limit and price < c["limit_up"] * 0.995:
        penalty += 10.0
        risks.append("触板回落（最高 %.1f%%）" % ((high / prev_close - 1) * 100.0))
    elif hi_ret >= 6.0:
        penalty += 10.0
        risks.append("冲高回落 %.1f%%" % hi_ret)
    elif hi_ret >= 4.0:
        penalty += 6.0
        risks.append("冲高回落 %.1f%%" % hi_ret)
    if chg5 > 20.0:
        penalty += 6.0
        risks.append("5日涨幅 %.1f%% 偏高" % chg5)
    if t["bias20"] > 10.0:
        penalty += 4.0
        risks.append("乖离20日线 %.1f%%" % t["bias20"])
    if amp > 9.0:
        penalty += 3.0
        risks.append("振幅 %.1f%% 波动大" % amp)

    comps = {
        "momentum": momentum,
        "volume": volume,
        "activity": activity,
        "liquidity": liq,
        "trend": trend,
    }
    if has_sector:
        comps["sector"] = sector_score
        weights = WEIGHTS_FULL
    else:
        weights = WEIGHTS_NO_SECTOR
    base = sum(weights[k] * comps[k] for k in weights)
    score = clamp(base - penalty, 0.0, 100.0)

    tags = []
    if t["above_ma20"] and t["ma_bull"]:
        tags.append("均线多头")
    elif t["above_ma20"]:
        tags.append("站上20日线")
    if t["breakout20"]:
        tags.append("20日新高")
    elif price >= t["high20"] * 0.97:
        tags.append("逼近20日高点")
    if vr >= 2.0:
        tags.append("量比 %.1f 放量" % vr)
    else:
        tags.append("量比 %.1f" % vr)
    if inflow_pct is not None and inflow_pct >= 3.0 and inflow_yi is not None:
        tags.append("主力净流入 %.2f亿(%.0f%%)" % (inflow_yi, inflow_pct))
    if industry and has_sector and sector_score >= 75.0:
        tags.append("%s 板块强(中位 %+.2f%%)" % (industry, c.get("sector_med", 0.0)))
    if 3.0 <= turn <= 9.0:
        tags.append("换手 %.1f%% 充分" % turn)
    if 0.0 <= chg5 <= 12.0:
        tags.append("5日涨幅 %.1f%% 温和" % chg5)
    if not risks:
        risks.append("无显著扣分项")

    return {
        "code": c["code"],
        "name": c["name"],
        "market": c["market"].upper(),
        "industry": industry,
        "price": round(price, 2),
        "chg_pct": round(chg, 2),
        "open": round(c["open"], 2) if c.get("open") else None,
        "high": round(high, 2) if high else None,
        "low": round(c["low"], 2) if c.get("low") else None,
        "prev_close": round(prev_close, 2),
        "amplitude": round(amp, 2),
        "turnover_pct": round(turn, 2),
        "vol_ratio": round(vr, 2),
        "amount_yi": round(amount_yi, 2),
        "mcap_yi": round(c["mcap_yi"], 1),
        "float_mcap_yi": round(c["float_mcap_yi"], 1) if c.get("float_mcap_yi") else None,
        "pe_ttm": round(c["pe_ttm"], 2) if c.get("pe_ttm") else None,
        "pb": round(c["pb"], 2) if c.get("pb") else None,
        "main_inflow_yi": inflow_yi,
        "main_inflow_pct": inflow_pct,
        "scores": {
            "momentum": round(momentum, 1),
            "volume": round(volume, 1),
            "activity": round(activity, 1),
            "liquidity": round(liq, 1),
            "trend": round(trend, 1),
            **({"sector": round(sector_score, 1)} if has_sector else {}),
        },
        "base_score": round(base, 2),
        "penalty": round(penalty, 1),
        "score": round(score, 2),
        "tags": tags,
        "risks": risks,
        "tech": {
            "ma5": t["ma5"],
            "ma10": t["ma10"],
            "ma20": t["ma20"],
            "ma60": t["ma60"],
            "bias20": t["bias20"],
            "pos60": t["pos60"],
            "pos120": t["pos120"],
            "chg5": t["chg5"],
            "chg20": t["chg20"],
            "high20": t["high20"],
            "breakout20": t["breakout20"],
            "ma_bull": t["ma_bull"],
        },
    }


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------

def render_md(result: dict) -> str:
    meta = result
    picks = result["picks"]
    session_label = {
        "morning": "早盘", "lunch_break": "午间休市", "afternoon": "午后",
        "closed": "已收盘", "preopen": "未开盘", "auction": "集合竞价",
        "weekend": "周末",
    }.get(meta["session"], meta["session"])
    lines = []
    lines.append("# %s · %s（%s）" % (TITLE, meta["asOf"], session_label))
    lines.append("")
    lines.append("- 生成时间：%s（北京时间）" % meta["generatedAt"])
    lines.append("- 数据源：%s" % meta["dataSource"])
    lines.append("- 规则：%s" % "；".join("%s=%s" % (k, v) for k, v in RULES.items()))
    fn = result["funnel"]
    rej = fn.get("rejected") or {}
    rej_txt = "、".join("%s 排除 %d" % (k, v) for k, v in rej.items() if v)
    lines.append("- 筛选漏斗：全市场 A 股 %d 只 → 硬过滤后 %d 只%s → 技术面校验 %d 只（K线不足/失败 %d 只）" % (
        fn.get("universe", 0), fn.get("passed", 0),
        ("（" + rej_txt + "）") if rej_txt else "",
        fn.get("kline_ok", 0), fn.get("kline_fail", 0)))
    mk = result["market"]
    lines.append("- 市场概览：A股 %d 只，上涨 %d / 下跌 %d / 平盘 %d，中位涨幅 %s%%，涨停 %d / 跌停 %d" % (
        mk["n"], mk["up"], mk["down"], mk["flat"],
        "%.2f" % mk["median_chg"] if mk["median_chg"] is not None else "NA",
        mk["limit_up"], mk["limit_down"]))
    if meta["session"] not in ("afternoon", "closed"):
        lines.append("")
        lines.append("> 注意：本次为盘中/午间快照（当前为%s，成交额/量比只累计了已开盘时段），不是收盘价，"
                     "结果用于事后跟踪验证，不代表当日最终收盘。" % session_label)
    lines.append("")
    lines.append("| 排名 | 代码 | 名称 | 现价 | 涨幅 | 换手 | 量比 | 成交额(亿) | 综合分 | 标签 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for p in picks:
        lines.append("| %d | %s | %s | %.2f | %+.2f%% | %.1f%% | %.2f | %.1f | %.1f | %s |" % (
            p["rank"], p["code"], p["name"], p["price"], p["chg_pct"],
            p["turnover_pct"], p["vol_ratio"], p["amount_yi"], p["score"], "；".join(p["tags"][:3])))
    lines.append("")
    lines.append("## 入选理由与风险")
    lines.append("")
    for p in picks:
        lines.append("%d. **%s（%s%s）** 综合分 %.1f：%s。风险：%s。" % (
            p["rank"], p["name"], p["code"], (" / " + p["industry"]) if p.get("industry") else "",
            p["score"], "；".join(p["tags"]), "；".join(p["risks"])))
    lines.append("")
    if result.get("sector_top"):
        lines.append("## 当日强势行业 Top5")
        lines.append("")
        lines.append("| 行业 | 中位涨幅 | 上涨占比 | 样本数 |")
        lines.append("|---|---|---|---|")
        for s in result["sector_top"]:
            lines.append("| %s | %+.2f%% | %.0f%% | %d |" % (
                s["industry"], s["median_chg"], s["up_ratio"], s["n"]))
        lines.append("")
    if result.get("near_miss"):
        lines.append("## 差一点入选（11-15 名）")
        lines.append("")
        for p in result["near_miss"]:
            lines.append("- %s（%s）综合分 %.1f，%s" % (p["name"], p["code"], p["score"], "；".join(p["tags"][:2])))
        lines.append("")
    lines.append("> 纯规则快照，不含 LLM 重排；A 股 T+1，盘中冲高不代表收盘价，请结合次日承接与自己的纪律使用。")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", default=str(Path(__file__).resolve().parents[2] / "data" / "intraday"))
    ap.add_argument("--top-n", type=int, default=10)
    ap.add_argument("--kline-limit", type=int, default=80)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="非交易日也强制生成（测试用，数据可能是上一交易日收盘）")
    ap.add_argument("--no-em", action="store_true", help="跳过东财行业/主力净流入富化")
    args = ap.parse_args()

    t0 = time.time()
    now = datetime.now(CST)
    today = now.strftime("%Y-%m-%d")
    session = session_of(now)
    print("[INFO] now=%s session=%s" % (now.strftime("%Y-%m-%d %H:%M:%S"), session), flush=True)

    dates, trading_today, prev_trade = trade_context(now)
    if not trading_today and not args.force:
        print("[SKIP] %s 非交易日或行情尚未开盘（指数最新K线 %s），不生成盘中快照" % (
            today, dates[-1] if dates else "NA"), flush=True)
        return 0
    trade_date = today if trading_today else dates[-1]
    if not prev_trade:
        print("[ERROR] 找不到上一个交易日", file=sys.stderr)
        return 2

    # 1) 全市场代码（上一交易日通达信封）
    codes, names = fetch_universe(prev_trade)
    print("[INFO] universe=%d (prev_trade=%s, trade_date=%s)" % (len(codes), prev_trade, trade_date), flush=True)

    # 2) 腾讯实时批量行情
    quotes, failed_chunks = batch_tencent_quotes(codes)
    print("[INFO] quotes=%d failed_chunks=%d (%.1fs)" % (len(quotes), failed_chunks, time.time() - t0), flush=True)
    if len(quotes) < len(codes) * 0.8:
        print("[ERROR] 腾讯行情缺失过多：%d/%d" % (len(quotes), len(codes)), file=sys.stderr)
        return 2

    # 3) 东财行业/资金富化（可选，失败降级）
    em_by_code, sector_stats = {}, {}
    if not args.no_em:
        try:
            em_by_code, sector_stats = fetch_em_enrichment()
            print("[INFO] em enrichment ok: codes=%d sectors=%d (%.1fs)" % (
                len(em_by_code), len(sector_stats), time.time() - t0), flush=True)
        except Exception as exc:  # noqa: BLE001
            print("[WARN] 东财行业/资金富化失败，降级为腾讯口径（无板块/主力净流入因子）：%s: %s" % (
                type(exc).__name__, str(exc)[:120]), file=sys.stderr, flush=True)

    # 4) 硬过滤
    candidates, funnel, market = build_candidates(quotes, names)
    print("[INFO] filtered candidates=%d funnel=%s (%.1fs)" % (
        len(candidates), dict(funnel), time.time() - t0), flush=True)
    if not candidates:
        print("[ERROR] 没有通过硬过滤的候选，无法生成盘中十佳", file=sys.stderr)
        return 3

    # 5) 板块分 + 粗筛
    candidates, has_sector = aggregate_coarse_scores(candidates, em_by_code, sector_stats)
    candidates.sort(key=lambda x: (-x["coarse_score"], -x["amount_yi"]))
    kline_pool = candidates[:max(1, args.kline_limit)]
    print("[INFO] kline_pool=%d has_sector=%s" % (len(kline_pool), has_sector), flush=True)

    # 6) 技术面校验 + 最终打分
    scored = []
    kline_fail = 0
    for i, c in enumerate(kline_pool):
        tech = tech_check(c, trade_date)
        if not tech.get("ok"):
            kline_fail += 1
            continue
        c["tech"] = tech
        scored.append(finalize(c, has_sector))
        if (i + 1) % 20 == 0:
            print("[INFO] kline checked %d/%d (%.1fs)" % (i + 1, len(kline_pool), time.time() - t0), flush=True)
    if not scored:
        print("[ERROR] 技术面校验后无可用候选（kline_fail=%d）" % kline_fail, file=sys.stderr)
        return 3
    scored.sort(key=lambda x: (-x["score"], -x["amount_yi"]))
    picks = []
    for i, p in enumerate(scored[:args.top_n], 1):
        p = dict(p)
        p["rank"] = i
        picks.append(p)
    near_miss = []
    for p in scored[args.top_n:args.top_n + 5]:
        near_miss.append({
            "code": p["code"], "name": p["name"], "score": p["score"],
            "chg_pct": p["chg_pct"], "amount_yi": p["amount_yi"], "tags": p["tags"],
        })

    # 7) 基准快照
    bench = {"code": BENCHMARK, "name": BENCHMARK_NAME, "price": None, "chg_pct": None}
    try:
        bq = a.tencent_quote([BENCHMARK])
        b = bq.get(BENCHMARK) or (next(iter(bq.values())) if bq else None)
        if b:
            bench["price"] = b.get("price")
            bench["chg_pct"] = b.get("change_pct")
    except Exception:  # noqa: BLE001
        pass

    sector_top = []
    if sector_stats:
        for ind, st in sector_stats.items():
            sector_top.append({"industry": ind, "median_chg": round(st["median_chg"], 2),
                               "up_ratio": round(st["up_ratio"], 1), "n": st["n"]})
        sector_top.sort(key=lambda x: (-x["median_chg"], -x["up_ratio"]))
        sector_top = sector_top[:5]

    result = {
        "title": TITLE,
        "asOf": trade_date,
        "generatedAt": now.strftime("%Y-%m-%d %H:%M:%S"),
        "session": session,
        "quoteClock": now.strftime("%H:%M"),
        "benchmark": bench,
        "dataSource": "腾讯行情 qt.gtimg.cn + 通达信封（上一交易日全市场名单）+ 腾讯前复权日线"
                      + ("；东财 clist 富化行业/主力净流入" if has_sector or em_by_code else "（无东财富化）"),
        "weights": WEIGHTS_FULL if has_sector else WEIGHTS_NO_SECTOR,
        "hasSector": bool(has_sector),
        "hasMainInflow": bool(any(p.get("main_inflow_pct") is not None for p in picks)),
        "rules": RULES,
        "funnel": {
            "universe": funnel.get("universe", 0),
            "passed": funnel.get("passed", 0),
            "kline_pool": len(kline_pool),
            "kline_ok": len(scored),
            "kline_fail": kline_fail,
            "rejected": {k: v for k, v in funnel.items() if k not in ("universe", "passed")},
        },
        "market": market,
        "sector_top": sector_top,
        "picks": picks,
        "near_miss": near_miss,
    }

    # 8) 落盘
    out_dir = Path(args.out_dir)
    if args.dry_run:
        print(json.dumps(result, ensure_ascii=False, indent=1)[:1200])
        print("\n" + render_md(result))
    else:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "intraday_latest.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        (out_dir / "intraday_latest.md").write_text(render_md(result), encoding="utf-8")
        rec = {
            "asOf": trade_date,
            "generatedAt": result["generatedAt"],
            "session": session,
            "benchmark": bench,
            "picks": [{"rank": p["rank"], "code": p["code"], "name": p["name"],
                       "price": p["price"], "chg_pct": p["chg_pct"], "score": p["score"]} for p in picks],
            "scores": {p["code"]: p["score"] for p in picks},
        }
        hist = out_dir / "intraday_history.jsonl"
        with hist.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    print("[OK] intraday asOf=%s session=%s picks=%d top=%s score=%.2f (%.1fs)" % (
        trade_date, session, len(picks),
        ("%s(%s)" % (picks[0]["name"], picks[0]["code"])) if picks else "NA",
        picks[0]["score"] if picks else 0.0, time.time() - t0), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
