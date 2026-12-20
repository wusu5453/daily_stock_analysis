# -*- coding: utf-8 -*-
"""
抓取股指期货每日成交持仓排名（真实数据），生成 data/futures-data.js/json
数据源：中金所官方 XML http://www.cffex.com.cn/sj/ccpm/YYYYMM/DD/{PRODUCT}.xml
  datatypeid=1 成交量排名 / 2 持买单量(多单)排名 / 0 持卖单量(空单)排名
品种：IF 沪深300 / IH 上证50 / IC 中证500 / IM 中证1000
说明：中金所没有"中证2000"股指期货，用户口径接近的是 IM(中证1000)/IC(中证500)。
每个品种取主力合约（多单+空单持仓合计最大的合约），并给出全部合约的目标席位多空明细。
"""
import os
import json
import datetime
import xml.etree.ElementTree as ET
from collections import defaultdict

for k in ["http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"]:
    os.environ.pop(k, None)
os.environ["NO_PROXY"] = "*"

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(BASE, "..")
DATA_DIR = os.environ.get("NATIONAL_DATA_DIR") or os.path.join(BASE, "..", "..", "data", "national")
os.makedirs(DATA_DIR, exist_ok=True)

UA = {"User-Agent": "Mozilla/5.0", "Referer": "http://www.cffex.com.cn/"}
XML_TPL = "http://www.cffex.com.cn/sj/ccpm/{ym}/{dd}/{prod}.xml"

# 目标席位（简称关键字 -> 展示名）。中金所席位名形如 中信期货(代客)/国泰君安(代客)
FOCUS = [
    ("中信期货", "中信期货"),
    ("国泰君安", "国泰君安"),
    ("中信建投", "中信建投"),
    ("海通期货", "海通期货"),
    ("华泰期货", "华泰期货"),
    ("东证期货", "东证期货"),
    ("银河期货", "银河期货"),
    ("广发期货", "广发期货"),
    ("国投期货", "国投期货"),
    ("中金财富", "中金财富"),
    ("摩根大通", "摩根大通"),
    ("瑞银期货", "瑞银期货"),
]
PRODUCTS = [
    ("IF", "沪深300"),
    ("IH", "上证50"),
    ("IC", "中证500"),
    ("IM", "中证1000"),
]


def log(*a):
    print(*a, flush=True)


def to_int(v):
    try:
        return int(float(v))
    except Exception:
        return 0


def latest_trade_day():
    """从今天往前找中金所已发布持仓排名的最近交易日（最多回溯 8 个自然日）。"""
    d = datetime.date.today()
    for _ in range(8):
        if d.weekday() < 5:
            ym = d.strftime("%Y%m")
            dd = d.strftime("%d")
            try:
                r = requests.get(XML_TPL.format(ym=ym, dd=dd, prod="IF"), headers=UA, timeout=20)
                root = ET.fromstring(r.content)
                days = {x.findtext("tradingday") for x in root.findall("data")}
                if days:
                    latest = max(days)
                    return latest[:4] + "-" + latest[4:6] + "-" + latest[6:8]
            except Exception:
                pass
        d -= datetime.timedelta(days=1)
    raise RuntimeError("中金所近 8 日无持仓排名数据")


def fetch_product(prod, asof):
    """返回 {prod, name, contracts:[{code, long, short, longChg, shortChg, seats}]}"""
    d = asof.replace("-", "")
    ym, dd = d[:6], d[6:]
    r = requests.get(XML_TPL.format(ym=ym, dd=dd, prod=prod), headers=UA, timeout=25)
    root = ET.fromstring(r.content)
    rows = root.findall("data")
    if not rows:
        raise RuntimeError(prod + " 无数据 asOf=" + asof)

    # {contract: {dt: {seat: (vol, chg)}}}
    agg = defaultdict(lambda: defaultdict(dict))
    for x in rows:
        code = x.findtext("instrumentid") or ""
        dt = x.findtext("datatypeid")
        seat = (x.findtext("shortname") or "").strip()
        vol = to_int(x.findtext("volume"))
        chg = to_int(x.findtext("varvolume"))
        if code and dt in ("0", "2") and seat:
            agg[code][dt][seat] = (vol, chg)

    contracts = []
    for code in sorted(agg):
        long_map = agg[code].get("2", {})
        short_map = agg[code].get("0", {})
        seats = {}
        for seat in set(long_map) | set(short_map):
            lv, lc = long_map.get(seat, (0, 0))
            sv, sc = short_map.get(seat, (0, 0))
            seats[seat] = {"long": lv, "longChg": lc, "short": sv, "shortChg": sc}
        contracts.append({
            "code": code,
            "long": sum(v[0] for v in long_map.values()),
            "short": sum(v[0] for v in short_map.values()),
            "seats": seats,
        })
    return contracts


def focus_rows(contract):
    """从某合约的席位表提取目标席位的聚多行"""
    seats = contract["seats"]
    out = []
    for key, disp in FOCUS:
        hit = None
        lv = lc = sv = sc = 0
        for name, d in seats.items():
            if key in name:
                if hit is None:
                    hit = name
                lv += d["long"]
                lc += d["longChg"]
                sv += d["short"]
                sc += d["shortChg"]
        if hit is None:
            continue
        out.append({
            "name": disp,
            "long": lv, "longChg": lc,
            "short": sv, "shortChg": sc,
            "net": lv - sv,
            "netChg": lc - sc,
        })
    return out


def main():
    asof = latest_trade_day()
    log("中金所持仓排名 asOf =", asof)

    products = []
    for prod, pname in PRODUCTS:
        try:
            contracts = fetch_product(prod, asof)
        except Exception as e:
            log("  ", prod, "抓取失败:", str(e)[:120])
            continue
        # 主力合约 = 多单+空单持仓合计最大
        main_c = max(contracts, key=lambda c: c["long"] + c["short"]) if contracts else None
        if not main_c:
            continue

        # 全部席位榜（按主力合约净持仓绝对值排序，只保留有持仓的）
        all_seats = []
        for name, d in main_c["seats"].items():
            lv, sv = d["long"], d["short"]
            if lv == 0 and sv == 0:
                continue
            all_seats.append({
                "name": name.replace("(代客)", ""),
                "long": lv, "longChg": d["longChg"],
                "short": sv, "shortChg": d["shortChg"],
                "net": lv - sv, "netChg": d["longChg"] - d["shortChg"],
            })
        all_seats.sort(key=lambda x: abs(x["net"]), reverse=True)
        all_seats = all_seats[:20]

        # 目标席位（主力合约 + 全合约合计）
        focus_main = focus_rows(main_c)
        # 全合约合计的目标席位
        focus_all_map = {}
        for c in contracts:
            for row in focus_rows(c):
                k = row["name"]
                if k not in focus_all_map:
                    focus_all_map[k] = {"name": k, "long": 0, "longChg": 0, "short": 0, "shortChg": 0}
                for f in ("long", "longChg", "short", "shortChg"):
                    focus_all_map[k][f] += row[f]
        focus_all = []
        for row in focus_all_map.values():
            row["net"] = row["long"] - row["short"]
            row["netChg"] = row["longChg"] - row["shortChg"]
            focus_all.append(row)
        focus_all.sort(key=lambda x: abs(x["net"]), reverse=True)

        products.append({
            "code": prod,
            "name": pname,
            "mainContract": main_c["code"],
            "totalLong": main_c["long"],
            "totalShort": main_c["short"],
            "net": main_c["short"] - main_c["long"],  # 正=净空
            "contracts": [c["code"] for c in contracts],
            "focusMain": focus_main,
            "focusAll": focus_all,
            "seats": all_seats,
        })
        log("  ", prod, pname, "主力", main_c["code"],
            "目标席位", len(focus_main), "席位总数", len(all_seats),
            "合计多", main_c["long"], "合计空", main_c["short"])

    payload = {
        "asOf": asof,
        "source": "中金所每日成交持仓排名（前20席位，含代客）",
        "note": "中金所股指期货仅 IF/IH/IC/IM 四个品种，没有中证2000；席位为期货公司代客持仓，非自营方向判断。",
        "products": products,
    }

    jpath = os.path.join(DATA_DIR, "futures-data.json")
    jsp = os.path.join(DATA_DIR, "futures-data.js")
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with open(jpath, "w", encoding="utf-8") as f:
        f.write(raw)
    with open(jsp, "w", encoding="utf-8") as f:
        f.write("module.exports = " + raw + "\n")
    log("写出:", jpath, "日期数 1 大小:", len(raw))
    log("写出:", jsp)
    log("=== 摘要 ===")
    log("截至:", asof, "品种:", len(products))
    for p in products:
        fm = {r["name"]: r for r in p["focusAll"]}
        c = fm.get("中信期货", {})
        g = fm.get("国泰君安", {})
        log("  %s %s 主力%s 中信净%s(变化%s) 国泰君安净%s(变化%s) 前20净空%s" % (
            p["code"], p["name"], p["mainContract"],
            c.get("net", 0), c.get("netChg", 0),
            g.get("net", 0), g.get("netChg", 0), p["net"]))


if __name__ == "__main__":
    main()
