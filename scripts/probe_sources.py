# -*- coding: utf-8 -*-
"""Probe reachability of the HTTP data sources used by StarDeck's national data.

Runs on a GitHub-hosted runner (ubuntu-latest, US). One line per source:
[OK]/[FAIL] name: detail. Exit code 1 if any source failed.
"""
import json
import sys
import time

import requests

DATE = sys.argv[1] if len(sys.argv) > 1 else "20261218"
DAY = f"{DATE[:4]}-{DATE[4:6]}-{DATE[6:]}"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"
R = []


def probe(name, fn):
    t0 = time.time()
    try:
        ok, detail = fn()
    except Exception as e:
        ok, detail = False, f"{type(e).__name__}: {str(e)[:160]}"
    R.append((name, ok, detail))
    print(("[OK]  " if ok else "[FAIL]") + f" {name}: {detail} ({time.time() - t0:.1f}s)", flush=True)


def p_ip():
    r = requests.get("https://ipinfo.io/json", timeout=15)
    j = r.json()
    return True, f"{j.get('ip')} {j.get('city')}/{j.get('country')} {j.get('org', '')}"


def p_em_zt():
    r = requests.get(
        "https://push2ex.eastmoney.com/getTopicZTPool",
        params={"ut": "7eea3edcaed734bea9cbfc24409ed989", "dpt": "wz.ztzt", "Pageindex": 0,
                "pagesize": 10000, "sort": "fbt:asc", "date": DATE},
        headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}, timeout=25)
    d = (r.json().get("data") or {})
    return (r.status_code == 200 and bool(d.get("pool"))), \
        f"http={r.status_code} pool={len(d.get('pool') or [])} qdate={d.get('qdate')}"


def p_sse():
    p = {"isPagination": "true", "pageHelp.pageSize": "10000", "pageHelp.pageNo": "1",
         "pageHelp.beginPage": "1", "pageHelp.cacheSize": "1", "pageHelp.endPage": "1",
         "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L", "STAT_DATE": DAY}
    r = requests.get("https://query.sse.com.cn/commonQuery.do", params=p,
                     headers={"Referer": "https://www.sse.com.cn/", "User-Agent": UA}, timeout=30)
    j = r.json()
    res = j.get("result")
    head = json.dumps(res[0], ensure_ascii=False)[:140] if res else json.dumps(j, ensure_ascii=False)[:140]
    return (r.status_code == 200 and bool(res)), f"http={r.status_code} rows={len(res) if res else 0} head={head}"


def p_cffex():
    r = requests.get(f"http://www.cffex.com.cn/sj/ccpm/{DATE[:6]}/{DATE[6:]}/IF.xml",
                     headers={"User-Agent": UA, "Referer": "http://www.cffex.com.cn/"}, timeout=25)
    return (r.status_code == 200 and b"<rank" in r.content), f"http={r.status_code} bytes={len(r.content)}"


def p_tdx():
    r = requests.get(f"https://www.tdx.com.cn/products/data/data/g4day/{DATE}.zip",
                     headers={"User-Agent": UA}, timeout=150)
    return (r.status_code == 200 and r.content[:2] == b"PK"), f"http={r.status_code} bytes={len(r.content)}"


def p_tx_kline():
    r = requests.get("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                     params={"param": "sh000001,day,,,10,qfq"},
                     headers={"User-Agent": UA, "Referer": "https://finance.qq.com"}, timeout=20)
    d = (r.json().get("data") or {}).get("sh000001") or {}
    k = d.get("qfqday") or d.get("day") or []
    return (r.status_code == 200 and len(k) > 0), f"http={r.status_code} bars={len(k)} last={k[-1][0] if k else None}"


def p_tx_quote():
    r = requests.get("https://qt.gtimg.cn/q=sh510300", headers={"User-Agent": UA}, timeout=15)
    return (r.status_code == 200 and "~" in r.text), f"http={r.status_code} len={len(r.content)}"


def p_em_lhb():
    import akshare as ak
    df = ak.stock_lhb_detail_em(start_date=DATE, end_date=DATE)
    return (len(df) > 0), f"rows={len(df)} cols={len(df.columns) if hasattr(df, 'columns') else '?'}"


probe("ip", p_ip)
probe("eastmoney_zt_pool", p_em_zt)
probe("sse_etf_share", p_sse)
probe("cffex_index_futures", p_cffex)
probe("tdx_daily_package", p_tdx)
probe("tencent_kline", p_tx_kline)
probe("tencent_quote", p_tx_quote)
probe("akshare_eastmoney_lhb", p_em_lhb)

bad = [n for n, ok, _ in R if not ok]
print("\n===== SUMMARY =====")
print(f"PASS {len(R) - len(bad)}/{len(R)} | FAIL: {', '.join(bad) if bad else 'none'}")
sys.exit(0 if not bad else 1)
