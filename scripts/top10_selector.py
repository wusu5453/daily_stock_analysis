#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Top10 选股流水线 — 候选池 -> 因子打分 -> (可选)LLM 重排 -> Top10

设计目标
--------
1. 候选池来源可插拔：
   - 妙想智能选股（默认，全市场自然语言筛选，返回带因子列的结果）
   - 本地 watchlist.csv（可从同花顺导出代码列表；存在时作为额外候选池）
   - 妙想自选股（东财账户自选，作为加分项，不作为唯一来源）
2. 因子打分完全确定性，不依赖 LLM：动量 / 活跃度 / 量能 / 流动性 / 估值 / 市值，
   并施加涨停、过热换手、微盘、亏损等风险惩罚。
3. LLM 只做「重排 + 生成理由」，失败时自动降级为纯因子 Top10，不影响主链路。
4. 输出 JSON + Markdown，供 GitHub Actions 写入 STOCK_LIST 并触发深度分析。

用法
----
    python scripts/top10_selector.py \
        --pool-query "今日涨幅2%-6%，换手率3%-15%，成交额大于2亿，非ST，非北交所" \
        --top-n 10 --shortlist 24

环境变量
--------
    MX_APIKEY            必填，妙想 API Key
    POOL_QUERY           可选，覆盖默认筛选问句
    TOP_N                可选，默认 10
    SHORTLIST_SIZE       可选，默认 24（进入 LLM 重排的数量）
    WATCHLIST_CSV        可选，本地自选股 CSV 路径（列：代码 / code / SECURITY_CODE）
    USE_LLM              可选，0/1，默认 1
    GEMINI_API_KEY       可选，Gemini（LLM 重排）三档主链用
    GEMINI_MODEL         可选，主模型，默认 gemini-helium
    GEMINI_MODEL_FALLBACK 可选，第二档，默认 gemini-3.8-flash
    LITELLM_FALLBACK_MODELS  可选，逗号分隔的追加回退模型（如 gemini/gemini-3.5-flash-lite，
                         或 nvidia_nim/<模型ID>、groq/<模型ID>）
    NVIDIA_NIM_API_KEY   可选，NVIDIA Build 渠道（Kimi K3.1 Pro 等）
    GROQ_API_KEY         可选，Groq 渠道（Qwen3.8-27B 等）
    TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID  可选，直接推送 Top10 摘要
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    import requests
except ImportError:  # pragma: no cover
    print("ERROR: requests not installed", file=sys.stderr)
    sys.exit(2)


MX_SCREEN_URL = "https://mkapi2.dfcfs.com/finskillshub/api/claw/stock-screen"
MX_ZIXUAN_URL = "https://mkapi2.dfcfs.com/finskillshub/api/claw/self-select/get"

DEFAULT_POOL_QUERY = (
    "今日涨幅大于2%小于6%，换手率大于3%小于15%，成交额大于2亿，"
    "非ST，非北交所，总市值大于50亿小于1000亿的A股"
)

# 因子权重（总和 1.0）
FACTOR_WEIGHTS = {
    "momentum": 0.25,
    "activity": 0.20,
    "volume": 0.15,
    "liquidity": 0.10,
    "valuation": 0.20,
    "size": 0.10,
}


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def parse_cn_number(value: Any) -> Optional[float]:
    """把 '6.21亿' / '334.70万' / '1.90万亿' / '22.05' 解析成 float。"""
    if value is None:
        return None
    s = str(value).strip().replace(",", "").replace("%", "")
    if not s or s in ("-", "--", "None", "nan"):
        return None
    multiplier = 1.0
    for unit, mult in (("万亿", 1e12), ("亿", 1e8), ("万", 1e4)):
        if s.endswith(unit):
            multiplier = mult
            s = s[: -len(unit)]
            break
    try:
        return float(s) * multiplier
    except ValueError:
        return None


def pick_column(row: Dict[str, Any], *keywords: str) -> Any:
    """按关键字从字段名取值（兼容中文显示名与英文原始键，忽略日期后缀）。"""
    for key in row:
        if all(kw in key for kw in keywords):
            return row[key]
    return None


def pick_raw(row: Dict[str, Any], *prefixes: str) -> Any:
    """从妙想原始键取值，按前缀匹配（如 '010000_TURNOVER_RATE'）。"""
    for prefix in prefixes:
        for key in row:
            if key.startswith(prefix):
                return row[key]
    return None


def percentile_ranks(values: List[Optional[float]]) -> List[float]:
    """百分位排名 0..1，None 记 0.5（中性）。"""
    valid = [(i, v) for i, v in enumerate(values) if v is not None]
    out = [0.5] * len(values)
    if not valid:
        return out
    valid.sort(key=lambda t: t[1])
    n = len(valid)
    for rank, (idx, _) in enumerate(valid):
        out[idx] = rank / (n - 1) if n > 1 else 0.5
    return out


def sweetspot_score(value: Optional[float], low: float, high: float, cap: float) -> float:
    """区间内得高分，过低/过高线性衰减，超过 cap 归零。"""
    if value is None:
        return 0.5
    if value < low:
        return max(0.0, 0.5 + 0.5 * value / low) if low else 0.5
    if value <= high:
        return 1.0
    if value >= cap:
        return 0.0
    return (cap - value) / (cap - high)


# ---------------------------------------------------------------------------
# 候选池
# ---------------------------------------------------------------------------

def fetch_screened_pool(api_key: str, query: str) -> Tuple[List[Dict[str, Any]], str]:
    """妙想智能选股：自然语言 -> 全市场候选池（含因子列）。"""
    resp = requests.post(
        MX_SCREEN_URL,
        headers={"Content-Type": "application/json", "apikey": api_key},
        json={"keyword": query},
        timeout=60,
    )
    resp.raise_for_status()
    result = resp.json()
    if result.get("status") != 0:
        raise RuntimeError(f"选股接口错误: {result.get('message')}")

    inner = result.get("data", {}).get("data", {})
    rows = inner.get("allResults", {}).get("result", {}).get("dataList", [])
    source = "dataList"
    if not rows:
        # 回退：解析 partialResults Markdown 表格
        text = inner.get("partialResults", "")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if len(lines) >= 3:
            header = [c.strip() for c in lines[0].split("|") if c.strip()]
            for ln in lines[2:]:
                cells = [c.strip() for c in ln.split("|") if c.strip()]
                if len(cells) == len(header):
                    rows.append(dict(zip(header, cells)))
            source = "partialResults"
    return rows, source


def fetch_zixuan_codes(api_key: str) -> Set[str]:
    """东财自选股代码集合（用于加分）。失败返回空集合，不影响主链路。"""
    try:
        resp = requests.post(
            MX_ZIXUAN_URL,
            headers={"Content-Type": "application/json", "apikey": api_key},
            json={},
            timeout=30,
        )
        resp.raise_for_status()
        result = resp.json()
        rows = (
            result.get("data", {})
            .get("allResults", {})
            .get("result", {})
            .get("dataList", [])
        )
        return {str(r.get("SECURITY_CODE", "")).zfill(6) for r in rows if r.get("SECURITY_CODE")}
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 自选股读取失败，跳过加分: {exc}", file=sys.stderr)
        return set()


def fetch_watchlist_csv(path: Optional[str]) -> Set[str]:
    """本地自选股 CSV（同花顺导出），列名兼容 代码/code/SECURITY_CODE/证券代码。"""
    if not path or not os.path.exists(path):
        return set()
    codes: Set[str] = set()
    with open(path, "r", encoding="utf-8-sig", errors="ignore") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            return codes
        code_col = next(
            (c for c in reader.fieldnames if c and c.strip().lower() in
             ("代码", "code", "security_code", "证券代码", "股票代码")),
            None,
        )
        if code_col is None:
            for c in reader.fieldnames:
                if c and re.search(r"代码|code", str(c), re.I):
                    code_col = c
                    break
        if code_col is None:
            return codes
        for row in reader:
            raw = str(row.get(code_col, "")).strip()
            m = re.search(r"(\d{6})", raw)
            if m:
                codes.add(m.group(1))
    return codes


# ---------------------------------------------------------------------------
# 因子打分
# ---------------------------------------------------------------------------

def normalize_rows(raw_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把妙想中文列映射到统一字段。"""
    norm: List[Dict[str, Any]] = []
    for r in raw_rows:
        code = str(r.get("SECURITY_CODE") or pick_column(r, "代码") or "").strip()
        if not re.fullmatch(r"\d{6}", code):
            continue
        name = str(r.get("SECURITY_SHORT_NAME") or pick_column(r, "名称") or "").strip()
        raw_st = pick_raw(r, "010000_CUSTOM_IFSTSTOCK_IFSTSTOCK_") or pick_column(r, "ST股票")
        is_st = str(raw_st or "").strip() == "是" or "ST" in name.upper()
        norm.append(
            {
                "code": code,
                "name": name,
                "market": str(r.get("MARKET_SHORT_NAME") or pick_column(r, "市场代码简称") or ""),
                "price": parse_cn_number(r.get("NEWEST_PRICE") or pick_column(r, "最新价")),
                "chg": parse_cn_number(r.get("CHG") or pick_column(r, "涨跌幅")),
                "turnover": parse_cn_number(
                    pick_raw(r, "010000_TURNOVER_RATE") or pick_column(r, "换手率")
                ),
                "volume_ratio": parse_cn_number(
                    pick_raw(r, "010000_LIANGBI") or pick_column(r, "量比")
                ),
                "amount": parse_cn_number(
                    pick_raw(r, "010000_TRADING_VOLUMES") or pick_column(r, "成交额")
                ),
                "pe": parse_cn_number(pick_raw(r, "010000_PE_D") or pick_column(r, "市盈率")),
                "pb": parse_cn_number(pick_raw(r, "010000_PB") or pick_column(r, "市净率")),
                "float_mv": parse_cn_number(
                    pick_raw(r, "010000_CIRCULATION_MARKET_VALUE") or pick_column(r, "流通市值")
                ),
                "is_st": is_st,
                "raw": r,
            }
        )
    return norm


def score_pool(rows: List[Dict[str, Any]], watchlist: Set[str]) -> List[Dict[str, Any]]:
    """确定性因子打分，返回按得分降序排列的候选列表。"""
    if not rows:
        return []

    chg_rank = percentile_ranks([r["chg"] for r in rows])
    amount_rank = percentile_ranks([math.log10(r["amount"] + 1) if r["amount"] else None for r in rows])
    # 估值：PE/PB 越小越好；负 PE 记 None 并在惩罚里处理
    pe_values = [r["pe"] if r["pe"] is not None and r["pe"] > 0 else None for r in rows]
    pb_values = [r["pb"] if r["pb"] is not None and r["pb"] > 0 else None for r in rows]
    pe_rank = percentile_ranks(pe_values)
    pb_rank = percentile_ranks(pb_values)
    size_rank = percentile_ranks([math.log10(r["float_mv"] + 1) if r["float_mv"] else None for r in rows])

    for i, r in enumerate(rows):
        # 动量：涨幅越高越好，但 >8% 视为追高，用 sweetspot 抑制
        momentum = 0.7 * chg_rank[i] + 0.3 * sweetspot_score(r["chg"], 2, 6, 9)
        # 活跃度：换手率 3%-15% 为佳
        activity = sweetspot_score(r["turnover"], 3, 15, 25)
        # 量能：量比 1.0-2.5 为佳
        volume = sweetspot_score(r["volume_ratio"], 1.0, 2.5, 5.0)
        liquidity = amount_rank[i]
        # 估值：PE 与 PB 各半，越小越好（排名已反转）
        valuation = 0.5 * (1 - pe_rank[i]) + 0.5 * (1 - pb_rank[i])
        size = size_rank[i]

        base = (
            FACTOR_WEIGHTS["momentum"] * momentum
            + FACTOR_WEIGHTS["activity"] * activity
            + FACTOR_WEIGHTS["volume"] * volume
            + FACTOR_WEIGHTS["liquidity"] * liquidity
            + FACTOR_WEIGHTS["valuation"] * valuation
            + FACTOR_WEIGHTS["size"] * size
        ) * 100

        penalty = 0.0
        reasons: List[str] = []
        if r["is_st"]:
            penalty += 30
            reasons.append("ST 风险")
        if r["chg"] is not None and r["chg"] >= 9.5:
            penalty += 18
            reasons.append("涨停追高风险")
        if r["turnover"] is not None and r["turnover"] > 20:
            penalty += 12
            reasons.append("换手过热")
        if r["float_mv"] is not None and r["float_mv"] < 3e8:
            penalty += 10
            reasons.append("微盘流动性")
        if r["pe"] is not None and r["pe"] < 0:
            penalty += 8
            reasons.append("亏损(PE<0)")
        if r["pe"] is not None and r["pe"] > 150:
            penalty += 6
            reasons.append("估值极高")
        if r["code"] in watchlist:
            base += 3
            reasons.append("自选股加分")

        r["factor_scores"] = {
            "momentum": round(momentum * 100, 1),
            "activity": round(activity * 100, 1),
            "volume": round(volume * 100, 1),
            "liquidity": round(liquidity * 100, 1),
            "valuation": round(valuation * 100, 1),
            "size": round(size * 100, 1),
        }
        r["base_score"] = round(base, 2)
        r["penalty"] = round(penalty, 2)
        r["score"] = round(max(0.0, base - penalty), 2)
        r["risk_notes"] = reasons
        r.pop("raw", None)

    rows.sort(key=lambda x: x["score"], reverse=True)
    return rows


# ---------------------------------------------------------------------------
# LLM 重排（可选，失败自动降级）
# ---------------------------------------------------------------------------

DEFAULT_PRIMARY_MODEL = "gemini-helium"
DEFAULT_FALLBACK_MODEL = "gemini-3.8-flash"
DEFAULT_LAST_RESORT_MODEL = "gemini-3.5-flash-lite"


def model_chain() -> List[str]:
    """三档模型链：主模型 → 第二档 → LITELLM_FALLBACK_MODELS 追加项（去重、保序）。"""
    raw: List[str] = [
        os.getenv("GEMINI_MODEL", DEFAULT_PRIMARY_MODEL).strip(),
        os.getenv("GEMINI_MODEL_FALLBACK", DEFAULT_FALLBACK_MODEL).strip(),
    ]
    raw.extend(os.getenv("LITELLM_FALLBACK_MODELS", "").split(","))
    raw.append(DEFAULT_LAST_RESORT_MODEL)
    chain: List[str] = []
    for name in raw:
        name = name.strip()
        if not name:
            continue
        if "/" not in name:
            name = f"gemini/{name}"
        if name not in chain:
            chain.append(name)
    return chain


def llm_rerank(
    shortlist: List[Dict[str, Any]], top_n: int
) -> Optional[Tuple[List[Dict[str, Any]], str]]:
    if os.getenv("USE_LLM", "1") == "0":
        return None
    chain = model_chain()
    if not chain:
        return None
    try:
        import litellm  # type: ignore
    except ImportError:
        print("[warn] litellm 未安装，跳过大模型重排", file=sys.stderr)
        return None

    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    lines = []
    for i, s in enumerate(shortlist, 1):
        lines.append(
            f"{i}. {s['code']} {s['name']} | 因子分{s['score']} | "
            f"涨{s['chg']}% 换手{s['turnover']}% 量比{s['volume_ratio']} "
            f"成交额{s['amount']} PE{s['pe']} 流通市值{s['float_mv']} | "
            f"风险:{','.join(s['risk_notes']) or '无'}"
        )
    prompt = (
        "你是A股短线选股助手。以下是按量化因子打分排序的候选股，请结合动量、量能、"
        "估值与风险，从中挑出最适合次日关注的前{}只，输出严格JSON数组，"
        "每项含 code、reason(不超过40字)、risk(不超过20字)。不要输出其他文字。\n\n{}"
    ).format(top_n, "\n".join(lines))

    # 新版 Gemini 模型在 litellm 中不接受 temperature 等参数，统一让 litellm 丢弃不支持的参数，
    # 避免回退档位因为 UnsupportedParamsError 直接失败
    try:
        litellm.drop_params = True  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass

    text = ""
    used_model = ""
    last_err = ""
    for model in chain:
        kwargs: Dict[str, Any] = {}
        if model.startswith("gemini/"):
            if not gemini_key:
                last_err = f"{model}: GEMINI_API_KEY 未设置"
                continue
            kwargs["api_key"] = gemini_key
        try:
            resp = litellm.completion(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                timeout=180,
                **kwargs,
            )
            text = resp.choices[0].message.content or ""
            used_model = model
            break
        except Exception as exc:  # noqa: BLE001
            last_err = f"{model}: {exc}"
            print(
                f"[warn] LLM 重排 {model} 失败，切下一档: {str(exc)[:160]}",
                file=sys.stderr,
            )
            continue
    if not text:
        print(f"[warn] LLM 重排全部失败，降级为纯因子排序: {last_err[:200]}", file=sys.stderr)
        return None

    try:
        cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M)
        picks = json.loads(cleaned)
        if not isinstance(picks, list) or not picks:
            return None
        by_code = {s["code"]: s for s in shortlist}
        result: List[Dict[str, Any]] = []
        for p in picks[:top_n]:
            code = str(p.get("code", "")).strip()
            if code not in by_code:
                continue
            item = dict(by_code[code])
            item["llm_reason"] = str(p.get("reason", ""))[:60]
            item["llm_risk"] = str(p.get("risk", ""))[:30]
            result.append(item)
        return (result, used_model) if result else None
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] LLM 重排结果解析失败，降级为纯因子排序: {exc}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------

def format_amount(v: Optional[float]) -> str:
    if v is None:
        return "-"
    if v >= 1e12:
        return f"{v/1e12:.2f}万亿"
    if v >= 1e8:
        return f"{v/1e8:.2f}亿"
    if v >= 1e4:
        return f"{v/1e4:.0f}万"
    return f"{v:.0f}"


def render_markdown(picks: List[Dict[str, Any]], meta: Dict[str, Any]) -> str:
    ts = meta["generated_at"]
    lines = [
        f"# Top10 选股快照 · {ts}",
        "",
        f"- 候选池：{meta['pool_source']}，共 {meta['pool_size']} 只",
        f"- 打分方式：因子打分" + (f" + LLM 重排（{meta.get('llm_model') or '未知模型'}）" if meta.get("llm_used") else "（LLM 未参与）"),
        f"- 筛选问句：{meta['pool_query']}",
        "",
        "| 排名 | 代码 | 名称 | 得分 | 涨幅 | 换手 | 量比 | 成交额 | PE | 流通市值 | 理由 |",
        "|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for i, s in enumerate(picks, 1):
        reason = s.get("llm_reason") or ("；".join(s.get("risk_notes", [])) or "因子综合居前")
        lines.append(
            f"| {i} | {s['code']} | {s['name']} | {s['score']} | "
            f"{s['chg'] if s['chg'] is not None else '-'}% | "
            f"{s['turnover'] if s['turnover'] is not None else '-'}% | "
            f"{s['volume_ratio'] if s['volume_ratio'] is not None else '-'} | "
            f"{format_amount(s['amount'])} | {s['pe'] if s['pe'] is not None else '-'} | "
            f"{format_amount(s['float_mv'])} | {reason} |"
        )
    lines += [
        "",
        "> 风险提示：本清单由量化因子自动生成，仅供研究参考，不构成投资建议。",
        "",
    ]
    return "\n".join(lines)


def send_telegram(text: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        return False
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": text, "parse_mode": "Markdown", "disable_web_page_preview": True},
            timeout=30,
        )
        return resp.status_code == 200
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] Telegram 推送失败: {exc}", file=sys.stderr)
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="Top10 选股流水线")
    ap.add_argument("--pool-query", default=(os.getenv("POOL_QUERY", "").strip() or DEFAULT_POOL_QUERY))
    ap.add_argument("--top-n", type=int, default=int(os.getenv("TOP_N", "10")))
    ap.add_argument("--shortlist", type=int, default=int(os.getenv("SHORTLIST_SIZE", "24")))
    ap.add_argument("--watchlist-csv", default=os.getenv("WATCHLIST_CSV", ""))
    ap.add_argument("--output-dir", default="data")
    args = ap.parse_args()

    api_key = os.getenv("MX_APIKEY", "").strip()
    if not api_key:
        print("ERROR: MX_APIKEY 未设置", file=sys.stderr)
        return 2

    print(f"[1/4] 拉取候选池: {args.pool_query}")
    raw_rows, source = fetch_screened_pool(api_key, args.pool_query)
    print(f"      候选 {len(raw_rows)} 只（来源 {source}）")

    watchlist = fetch_zixuan_codes(api_key) | fetch_watchlist_csv(args.watchlist_csv)
    print(f"[2/4] 自选股加分池 {len(watchlist)} 只")

    print("[3/4] 因子打分 ...")
    rows = normalize_rows(raw_rows)
    scored = score_pool(rows, watchlist)
    if not scored:
        print("ERROR: 候选池为空", file=sys.stderr)
        return 3

    shortlist = scored[: max(args.shortlist, args.top_n)]
    llm_out = llm_rerank(shortlist, args.top_n)
    llm_used = llm_out is not None
    llm_model = llm_out[1] if llm_out else ""
    if llm_out:
        picks = llm_out[0]
    else:
        picks = shortlist[: args.top_n]
    print(f"[4/4] 输出 Top{len(picks)}" + (f"（LLM 重排: {llm_model}）" if llm_used else "（纯因子）"))

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    meta = {
        "generated_at": now,
        "pool_source": source,
        "pool_size": len(scored),
        "pool_query": args.pool_query,
        "llm_used": llm_used,
        "llm_model": llm_model,
        "weights": FACTOR_WEIGHTS,
    }
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "top10_latest.json"
    md_path = out_dir / "top10_latest.md"
    json_path.write_text(
        json.dumps({"meta": meta, "picks": picks}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    md = render_markdown(picks, meta)
    md_path.write_text(md, encoding="utf-8")

    codes = ",".join(s["code"] for s in picks)
    (out_dir / "top10_codes.txt").write_text(codes, encoding="utf-8")

    print("\n=== STOCK_LIST ===")
    print(codes)
    print("\n=== 摘要 ===")
    print(md)
    send_telegram(f"📈 Top{len(picks)} 选股快照（{now}）\n{codes}\n详见仓库 data/top10_latest.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
