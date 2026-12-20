# -*- coding: utf-8 -*-
"""
抓取龙虎榜真实数据，生成 data/lhb-data.js/json
数据源：东方财富龙虎榜（akshare 接口，直连）
包含：
  - 每日上榜个股（近5日）
  - 热门个股买卖席位明细
  - 活跃营业部/席位聚合排行
"""
import os
import json
import time
import datetime
from collections import defaultdict

for k in ["http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"]:
    os.environ.pop(k, None)
os.environ["NO_PROXY"] = "*"

import akshare as ak
import pandas as pd

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(BASE, "..")
DATA_DIR = os.environ.get("NATIONAL_DATA_DIR") or os.path.join(BASE, "..", "..", "data", "national")
os.makedirs(DATA_DIR, exist_ok=True)

UA = "Mozilla/5.0"
# 用户持仓代码（来自 config.json holdings）
HOLDINGS = {
    "300570": "太辰光", "301563": "云汉芯城", "300468": "四方精创", "002815": "崇达技术",
    "600821": "金开新能", "300633": "开立医疗", "000017": "深中华A", "301408": "华人健康",
    "002154": "报喜鸟", "000498": "山东路桥", "000892": "ST欢瑞"
}

def log(*a):
    print(*a, flush=True)


def recent_trade_days(n=5):
    """取最近 n 个交易日（倒序，最新在前）。当天盘后数据未出时以昨天为截止。"""
    now = datetime.datetime.now()
    cutoff = now.strftime("%Y%m%d")
    if now.hour < 16:  # 当天龙虎榜尚未发布，截止到前一自然日
        cutoff = (now.date() - datetime.timedelta(days=1)).strftime("%Y%m%d")
    try:
        cal = ak.tool_trade_date_hist_sina()
        days = sorted({str(d).replace("-", "")[:8] for d in cal["trade_date"]})
        days = [d for d in days if d <= cutoff]
        picked = days[-n:][::-1]
        if picked:
            return picked
    except Exception as e:
        log("  交易日历获取失败，降级为工作日推算:", str(e)[:80])
    # 降级：从 cutoff 往前推工作日（跳过周末）
    days = []
    d = datetime.datetime.strptime(cutoff, "%Y%m%d").date()
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d.strftime("%Y%m%d"))
        d -= datetime.timedelta(days=1)
    return days


DATES = recent_trade_days(5)


def to_yi(v):
    """元 -> 亿元"""
    try:
        f = float(v)
        if f != f or f in (float('inf'), float('-inf')):  # NaN / Inf
            return 0.0
        return round(f / 1e8, 3)
    except Exception:
        return 0.0


def fmt_date(s):
    s = str(s).replace("-", "")
    return "%s-%s-%s" % (s[:4], s[4:6], s[6:8])


def classify_seat(name):
    """席位类型标注"""
    if "机构专用" in name:
        return "机构"
    if "深股通" in name or "沪股通" in name or "北向" in name:
        return "北向"
    if "拉萨" in name or "东方财富证券" in name:
        return "散户大本营"
    known = ["中信证券", "国泰海通", "华泰证券", "银河证券", "招商证券", "国信证券", "广发证券"]
    for k in known:
        if k in name:
            return "券商总部"
    return "游资营业部"


def main():
    log("[1/4] 拉取每日龙虎榜个股...")
    daily = []
    for d in DATES:
        try:
            df = ak.stock_lhb_detail_em(start_date=d, end_date=d)
            for _, r in df.iterrows():
                daily.append({
                    "date": fmt_date(r["上榜日"]),
                    "code": str(r["代码"]).zfill(6),
                    "name": str(r["名称"]),
                    "close": round(float(r["收盘价"]), 2),
                    "pct": round(float(r["涨跌幅"]), 2),
                    "net": to_yi(r["龙虎榜净买额"]),
                    "buy": to_yi(r["龙虎榜买入额"]),
                    "sell": to_yi(r["龙虎榜卖出额"]),
                    "turnover": round(float(r["换手率"]), 2) if pd.notna(r["换手率"]) else 0,
                    "reason": str(r["上榜原因"]),
                    "read": str(r["解读"]) if pd.notna(r["解读"]) else "",
                    "held": str(r["代码"]).zfill(6) in HOLDINGS
                })
            log("  ", d, len(df))
        except Exception as e:
            log("  ", d, "ERR", str(e)[:80])
        time.sleep(0.15)

    log("[2/4] 挑选热门股拉取席位明细...")
    # 最新一日净买额绝对值最大 + 持仓股优先
    latest = [x for x in daily if x["date"] == fmt_date(DATES[0])]
    latest_sorted = sorted(latest, key=lambda x: abs(x["net"]), reverse=True)
    held_codes = [x["code"] for x in latest if x["held"]]
    picked = []
    seen = set()
    for x in held_codes[:6] + [y["code"] for y in latest_sorted[:16]]:
        if x not in seen:
            seen.add(x)
            picked.append(x)
        if len(picked) >= 18:
            break

    seats_detail = {}
    for code in picked:
        # 找该股最新上榜日
        row = next((x for x in latest if x["code"] == code), None)
        if not row:
            continue
        date = row["date"].replace("-", "")
        obj = {"code": code, "name": row["name"], "date": row["date"],
               "pct": row["pct"], "net": row["net"], "buyList": [], "sellList": []}
        for flag, key in [("买入", "buyList"), ("卖出", "sellList")]:
            try:
                df = ak.stock_lhb_stock_detail_em(symbol=code, date=date, flag=flag)
                for _, r in df.iterrows():
                    obj[key].append({
                        "name": str(r["交易营业部名称"]),
                        "buy": to_yi(r["买入金额"]),
                        "sell": to_yi(r["卖出金额"]),
                        "net": to_yi(r["净额"]),
                        "type": classify_seat(str(r["交易营业部名称"]))
                    })
            except Exception:
                pass
            time.sleep(0.08)
        seats_detail[code] = obj
        log("  ", code, row["name"], "买", len(obj["buyList"]), "卖", len(obj["sellList"]))
    log("  席位明细个股数:", len(seats_detail))

    log("[3/4] 拉取活跃营业部聚合...")
    try:
        yy = ak.stock_lhb_hyyyb_em(start_date=DATES[-1], end_date=DATES[0])
        # 按营业部代码聚合（注意同名不同代码，取代码区分）
        agg = {}
        for _, r in yy.iterrows():
            code = str(r["营业部代码"])
            name = str(r["营业部名称"])
            d = fmt_date(r["上榜日"])
            if code not in agg:
                agg[code] = {"name": name, "code": code, "days": set(), "buy": 0.0,
                             "sell": 0.0, "net": 0.0, "stocks": {}, "type": classify_seat(name)}
            a = agg[code]
            a["days"].add(d)
            a["buy"] += to_yi(r["买入总金额"])
            a["sell"] += to_yi(r["卖出总金额"])
            a["net"] += to_yi(r["总买卖净额"])
            for s in str(r["买入股票"]).split():
                a["stocks"][s] = a["stocks"].get(s, 0) + 1
        active = []
        for a in agg.values():
            active.append({
                "name": a["name"], "code": a["code"], "type": a["type"],
                "days": len(a["days"]), "buy": round(a["buy"], 2),
                "sell": round(a["sell"], 2), "net": round(a["net"], 2),
                "topStocks": sorted(a["stocks"].items(), key=lambda x: -x[1])[:5]
            })
        active.sort(key=lambda x: -x["net"])
        active = active[:30]
        log("  活跃营业部数:", len(active))
    except Exception as e:
        log("  活跃营业部 ERR", type(e).__name__, str(e)[:120])
        active = []

    log("[4/4] 机构买卖统计...")
    try:
        jg = ak.stock_lhb_jgmmtj_em(start_date=DATES[-1], end_date=DATES[0])
        jg_list = []
        for _, r in jg.head(20).iterrows():
            jg_list.append({str(k): (round(float(v), 3) if isinstance(v, (int, float)) else str(v))
                            for k, v in r.items()})
    except Exception as e:
        log("  机构统计 ERR", type(e).__name__, str(e)[:100])
        jg_list = []

    result = {
        "asOf": fmt_date(DATES[0]),
        "range": [fmt_date(DATES[-1]), fmt_date(DATES[0])],
        "source": "东方财富龙虎榜数据中心（公开数据）",
        "holdings": HOLDINGS,
        "daily": daily,
        "hotStocks": [x for x in latest_sorted[:20]],
        "heldLhb": [x for x in daily if x["held"]],
        "seatsDetail": seats_detail,
        "activeSeats": active,
        "jgStats": jg_list
    }

    for ext in ("json", "js"):
        p = os.path.join(DATA_DIR, "lhb-data." + ext)
        with open(p, "w", encoding="utf-8") as f:
            if ext == "js":
                f.write("module.exports = ")
            json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
            if ext == "js":
                f.write("\n")
        log("写出:", p, os.path.getsize(p))

    log("\n=== 摘要 ===")
    log("上榜个股记录:", len(daily), "持仓上榜:", len(result["heldLhb"]))
    log("席位明细个股:", len(seats_detail), "活跃席位:", len(active))
    log("今日净买TOP:", [(x["name"], x["net"]) for x in latest_sorted[:5]])
    log("活跃席位TOP:", [(a["name"][:12], a["net"], a["days"]) for a in active[:5]])


if __name__ == "__main__":
    main()
