# -*- coding: utf-8 -*-
"""
抓取真实数据，生成小程序数据文件 data/real-data.js
数据源：
  - ETF 份额：上海证券交易所官方 query.sse.com.cn（按日）
  - 指数日线：腾讯行情 web.ifzq.gtimg.cn（前复权日K）
口径：
  - 份额标签对应上交所宽基 ETF：
      上证50=510050, 沪深300=510300(+510310+510330), 中证500=510500,
      中证1000=512100, 科创50=588000
  - 指数标签对应腾讯指数代码
"""
import os
import sys
import json
import time
import datetime

# 绕过本机代理（东财/上交所须直连）
for k in ["http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"]:
    os.environ.pop(k, None)
os.environ["NO_PROXY"] = "*"

import requests
import akshare as ak

OUT_DIR = os.environ.get("NATIONAL_DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", "national")
os.makedirs(OUT_DIR, exist_ok=True)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"

# ---------------- 配置 ----------------
# 份额：每个标签由若干上交所 ETF 组成，单位原始为“份”
SHARE_GROUPS = {
    "上证50":   ["510050"],
    "沪深300":  ["510300", "510310", "510330"],
    "中证500":  ["510500"],
    "中证1000": ["512100"],
    "科创50":   ["588000"],
}
ALL_ETF = sorted({c for v in SHARE_GROUPS.values() for c in v})

# 指数：腾讯代码
INDEX_CODES = {
    "上证指数": "sh000001",
    "创业板指": "sz399006",
    "上证50":   "sh000016",
    "沪深300":  "sh000300",
    "中证500":  "sh000905",
    "中证1000": "sh000852",
    "科创50":   "sh000688",
}

SSE_URL = "https://query.sse.com.cn/commonQuery.do"
SSE_HEADERS = {"Referer": "https://www.sse.com.cn/", "User-Agent": UA}
SSE_PARAMS_BASE = {
    "isPagination": "true",
    "pageHelp.pageSize": "10000",
    "pageHelp.pageNo": "1",
    "pageHelp.beginPage": "1",
    "pageHelp.cacheSize": "1",
    "pageHelp.endPage": "1",
    "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
}

TODAY = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date()


def log(*a):
    print(*a, flush=True)


def trade_dates_from_index(n=800):
    """用上证指数日K拿到真实交易日历"""
    p = {"param": "sh000001,day,,,%d,qfq" % n}
    r = requests.get("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                     params=p, headers={"User-Agent": UA, "Referer": "https://finance.qq.com"}, timeout=15)
    d = r.json()["data"]["sh000001"]
    key = "qfqday" if "qfqday" in d else "day"
    return [row[0] for row in d[key]]


def sse_share_on(date_str):
    """返回 {code: 份额(份)}，失败返回 None"""
    p = dict(SSE_PARAMS_BASE)
    p["STAT_DATE"] = "%s-%s-%s" % (date_str[:4], date_str[4:6], date_str[6:])
    try:
        r = requests.get(SSE_URL, params=p, headers=SSE_HEADERS, timeout=12)
        j = r.json()
        res = j.get("result")
        if not res:
            return None
        out = {}
        for row in res:
            code = str(row.get("SEC_CODE", "")).zfill(6)
            if code in ALL_ETF:
                v = row.get("TOT_VOL")
                if v is not None:
                    out[code] = float(v)
        return out if out else None
    except Exception as e:
        return None


def fetch_index(code, count=800):
    """腾讯指数日K -> {date: close}"""
    p = {"param": "%s,day,,,%d,qfq" % (code, count)}
    r = requests.get("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                     params=p, headers={"User-Agent": UA, "Referer": "https://finance.qq.com"}, timeout=15)
    d = r.json()["data"][code]
    key = "qfqday" if "qfqday" in d else "day"
    return {row[0]: float(row[2]) for row in d[key]}


def main():
    log("[1/4] 获取真实交易日历...")
    all_dates = trade_dates_from_index(800)
    log("  交易日数量:", len(all_dates), "最新:", all_dates[-1], "最早:", all_dates[0])

    # 采样日期：近3月每日、近1年每周、更早每月，控制总量约130个
    dates_dt = [datetime.date.fromisoformat(x) for x in all_dates if x <= TODAY.isoformat()]
    sampled = set()
    for dt in dates_dt:
        days_ago = (TODAY - dt).days
        if days_ago <= 95:            # 近3月：每个交易日
            sampled.add(dt)
        elif days_ago <= 400:         # 近1年多：每周一
            if dt.weekday() == 0:
                sampled.add(dt)
        else:                         # 更早：每月首个交易日
            if dt.day <= 7:
                sampled.add(dt)
    sample_dates = sorted(sampled)
    log("[2/4] 份额采样日期数:", len(sample_dates),
        "范围:", sample_dates[0], "~", sample_dates[-1])

    log("[3/4] 拉取上交所官方 ETF 份额（并发）...")
    from concurrent.futures import ThreadPoolExecutor, as_completed

    def task(dt):
        ds = dt.strftime("%Y%m%d")
        return ds, sse_share_on(ds)

    share_rows = {}
    fail = 0
    with ThreadPoolExecutor(max_workers=10) as ex:
        futures = [ex.submit(task, dt) for dt in sample_dates]
        for i, fut in enumerate(as_completed(futures), 1):
            try:
                ds, got = fut.result()
                if got:
                    share_rows[ds] = got
                else:
                    fail += 1
            except Exception:
                fail += 1
            if i % 30 == 0 or i == len(sample_dates):
                log("  进度 %d/%d 成功%d 失败%d" % (i, len(sample_dates), len(share_rows), fail))

    log("[4/4] 拉取指数日线...")
    index_hist = {}
    for name, code in INDEX_CODES.items():
        try:
            index_hist[name] = fetch_index(code, 800)
            log("  ", name, len(index_hist[name]))
        except Exception as e:
            log("  ", name, "ERR", str(e)[:60])
        time.sleep(0.1)

    # 组装：按采样日期的份额
    keys = sorted(share_rows.keys())
    dates = ["%s-%s-%s" % (k[:4], k[4:6], k[6:]) for k in keys]

    share_series = {}
    for label, codes in SHARE_GROUPS.items():
        vals = []
        for k in keys:
            s = sum(share_rows[k].get(c, 0) for c in codes)
            vals.append(round(s / 1e4, 2))  # TOT_VOL单位万份 -> 亿份
        share_series[label] = vals
    # 6只合计（各标签代表ETF之和，去重ETF）
    vals = []
    for k in keys:
        s = sum(share_rows[k].get(c, 0) for c in ALL_ETF)
        vals.append(round(s / 1e4, 2))  # 万份 -> 亿份
    share_series["6只合计"] = vals

    index_series = {}
    for name, hist in index_hist.items():
        arr = []
        for ds in keys:
            d = "%s-%s-%s" % (ds[:4], ds[4:6], ds[6:])
            arr.append(round(hist[d], 2) if d in hist else None)
        # 填充缺失：用最近一个已知值
        last = None
        for i, v in enumerate(arr):
            if v is None:
                arr[i] = last if last is not None else 0
            else:
                last = v
        index_series[name] = arr

    changes = [0] + [round(share_series["6只合计"][i] - share_series["6只合计"][i - 1], 2)
                     for i in range(1, len(dates))]

    data = {
        "asOf": dates[-1] if dates else TODAY.isoformat(),
        "source": "上海证券交易所官方ETF份额 + 腾讯行情指数日线",
        "dates": dates,
        "shareSeries": share_series,
        "indexSeries": index_series,
        "changes": changes,
    }

    out_path = os.path.join(OUT_DIR, "real-data.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    log("写出:", out_path, "日期数:", len(dates), "大小:", os.path.getsize(out_path))

    # 同时输出 JS 包装版供小程序 require
    js_path = os.path.join(OUT_DIR, "real-data.js")
    with open(js_path, "w", encoding="utf-8") as f:
        f.write("module.exports = ")
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    log("写出:", js_path)

    # 打印摘要
    log("\n=== 摘要 ===")
    log("截至:", data["asOf"])
    log("6只合计份额(亿份) 首:", share_series["6只合计"][0], "末:", share_series["6只合计"][-1])
    for label in SHARE_GROUPS:
        log(" ", label, "末值:", share_series[label][-1])
    log("指数末值:", {k: v[-1] for k, v in index_series.items()})


if __name__ == "__main__":
    main()
