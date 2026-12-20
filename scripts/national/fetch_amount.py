# -*- coding: utf-8 -*-
"""
把 ETF 份额换算为规模金额（亿元）：金额 = 份额(万份) × ETF不复权收盘价 / 10000
数据源：
  - 份额：上交所官方查询接口（按日）
  - 价格：腾讯行情日K（不复权，规模测算须用实际价而非前复权）
输出：data/amount-data.json + data/amount-data.js（结构与 real-data 一致，字段 amountSeries）
"""
import os
import json
import datetime

for k in ["http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"]:
    os.environ.pop(k, None)
os.environ["NO_PROXY"] = "*"

import requests

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
OUT_DIR = os.environ.get("NATIONAL_DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", "national")
os.makedirs(OUT_DIR, exist_ok=True)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
HEADERS = {"User-Agent": UA, "Referer": "https://finance.qq.com"}

SHARE_GROUPS = {
    "上证50":   ["510050"],
    "沪深300":  ["510300", "510310", "510330"],
    "中证500":  ["510500"],
    "中证1000": ["512100"],
    "科创50":   ["588000"],
}
ALL_ETF = sorted({c for v in SHARE_GROUPS.values() for c in v})
INDEX_CODES = {
    "上证指数": "sh000001", "创业板指": "sz399006", "上证50": "sh000016",
    "沪深300": "sh000300", "中证500": "sh000905", "中证1000": "sh000852",
    "科创50": "sh000688",
}
SSE_URL = "https://query.sse.com.cn/commonQuery.do"
SSE_HEADERS = {"Referer": "https://www.sse.com.cn/", "User-Agent": UA}
SSE_PARAMS_BASE = {
    "isPagination": "true", "pageHelp.pageSize": "10000", "pageHelp.pageNo": "1",
    "pageHelp.beginPage": "1", "pageHelp.cacheSize": "1", "pageHelp.endPage": "1",
    "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
}
KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
TODAY = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date()


def log(*a):
    print(*a, flush=True)


def kline(code, count=900, fq=""):
    """返回 {date: close}；fq='' 为不复权实际价"""
    p = {"param": "%s,day,,,%d,%s" % (code, count, fq)}
    r = requests.get(KLINE_URL, params=p, headers=HEADERS, timeout=15)
    node = r.json()["data"][code]
    key = "qfqday" if (fq == "qfq" and "qfqday" in node) else "day"
    return {row[0]: float(row[2]) for row in node[key]}


def trade_dates(count=900):
    return sorted(kline("sh000001", count, "qfq").keys())


def sse_share_on(ds):
    p = dict(SSE_PARAMS_BASE)
    p["STAT_DATE"] = "%s-%s-%s" % (ds[:4], ds[4:6], ds[6:])
    try:
        r = requests.get(SSE_URL, params=p, headers=SSE_HEADERS, timeout=12)
        res = r.json().get("result")
        if not res:
            return None
        out = {}
        for row in res:
            code = str(row.get("SEC_CODE", "")).zfill(6)
            if code in ALL_ETF and row.get("TOT_VOL") is not None:
                out[code] = float(row["TOT_VOL"])  # 单位：万份
        return out if out else None
    except Exception:
        return None


def main():
    log("[1/4] 读取份额数据的日期序列（保证金额与份额逐点对齐）...")
    with open(os.path.join(OUT_DIR, "real-data.json"), encoding="utf-8") as f:
        real = json.load(f)
    dates = real["dates"]  # 严格复用份额数据的日期，逐点对应
    log("  日期数", len(dates), dates[0], "~", dates[-1])
    sample_dates = [datetime.date.fromisoformat(x) for x in dates]
    log("[2/4] 采样日期", len(sample_dates))

    from concurrent.futures import ThreadPoolExecutor, as_completed
    share_rows = {}

    def task(dt):
        ds = dt.strftime("%Y%m%d")
        return ds, sse_share_on(ds)

    with ThreadPoolExecutor(max_workers=10) as ex:
        futures = [ex.submit(task, dt) for dt in sample_dates]
        for fut in as_completed(futures):
            try:
                ds, got = fut.result()
                if got:
                    share_rows[ds] = got
            except Exception:
                pass
    log("  份额抓取成功", len(share_rows), "/", len(sample_dates))

    log("[3/4] 拉取 ETF 不复权价格 + 指数日线...")
    price_hist = {}
    for c in ALL_ETF:
        price_hist[c] = kline("sh" + c, 900, "")
        log("  ", c, "价格bars", len(price_hist[c]), "末价", list(price_hist[c].values())[-1])
    index_hist = {}
    for name, code in INDEX_CODES.items():
        index_hist[name] = kline(code, 900, "qfq")

    def price_at(c, d):
        px = price_hist[c].get(d)
        if px is not None:
            return px
        cands = [p for dt, p in price_hist[c].items() if dt <= d]
        return cands[-1] if cands else 0

    # 金额 = 份额数据里逐点的份额(亿份) × 该组加权均价(元)，保证与份额逐点严格对齐
    amount_series = {}
    for label, codes in SHARE_GROUPS.items():
        shares_yi = real["shareSeries"][label]
        vals = []
        for i, d in enumerate(dates):
            row = share_rows.get(d.replace("-", ""))
            if row and any(row.get(c, 0) for c in codes):
                weights = {c: row.get(c, 0) for c in codes}
            else:
                weights = {c: 1 for c in codes}
            wsum = sum(weights.values()) or 1
            avg_px = sum(weights[c] * price_at(c, d) for c in codes) / wsum
            vals.append(round(shares_yi[i] * avg_px, 2))
        amount_series[label] = vals

    amount_series["6只合计"] = [
        round(sum(amount_series[label][i] for label in SHARE_GROUPS), 2)
        for i in range(len(dates))
    ]

    index_series = {}
    for name, hist in index_hist.items():
        arr = []
        for d in dates:
            arr.append(round(hist[d], 2) if d in hist else None)
        last = None
        for i, v in enumerate(arr):
            if v is None:
                arr[i] = last if last is not None else 0
            else:
                last = v
        index_series[name] = arr

    changes = [0] + [round(amount_series["6只合计"][i] - amount_series["6只合计"][i - 1], 2)
                     for i in range(1, len(dates))]

    data = {
        "asOf": dates[-1],
        "source": "上交所官方ETF份额 × 腾讯行情ETF不复权收盘价 + 腾讯指数日线",
        "unit": "亿元",
        "dates": dates,
        "amountSeries": amount_series,
        "indexSeries": index_series,
        "changes": changes,
    }
    for fn, wrap in [("amount-data.json", False), ("amount-data.js", True)]:
        with open(os.path.join(OUT_DIR, fn), "w", encoding="utf-8") as f:
            if wrap:
                f.write("module.exports = ")
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            if wrap:
                f.write("\n")

    log("[4/4] 完成")
    log("截至:", data["asOf"], "日期数:", len(dates))
    log("6只合计金额(亿元) 首:", amount_series["6只合计"][0], "末:", amount_series["6只合计"][-1])
    for label in SHARE_GROUPS:
        log("  ", label, "末值亿元:", amount_series[label][-1])
    log("今日金额变化(亿元):", changes[-1])


if __name__ == "__main__":
    main()
