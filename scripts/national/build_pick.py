# -*- coding: utf-8 -*-
"""把当日三个选股脚本的输出组装成 pick-data.json + breakout-data.json。

由 05-pick-breakout.yml 在 GitHub Actions 上调用：
  python scripts/national/screen.py --date D ... --out data/national/build/screen_free_D.json
  python scripts/national/screen_concept.py --date D ... --out .../screen_concept_free_D.json
  python scripts/national/screen_breakout.py --date D ... --out .../breakout_D.json
  python scripts/national/build_pick.py --date D --build-dir data/national/build --out-dir data/national

选股规则（把原先自动化 prompt 里的「人工挑选」固化成确定性规则）：
  洗盘经典 3 只（固定）：603868 飞科电器 / 002293 罗莱生活 / 603170 宝立食品
      · 在当日洗盘池内 -> 直接用池内数据
      · 不在池内       -> 用最新行情按原口径复核（quote + tech_checks + holder_check）
  规则放开 3 只：
      ① 洗盘池最高分（排除洗盘经典）
      ② 概念池「机器人」题材最高分
      ③ 概念池「机器人」题材 + 筹码集中（90% 集中度 < 0.15）最高分
      · 某条无命中 -> 顺延为概念池下一个最高分
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import screen as scr  # noqa: E402

CST = timezone(timedelta(hours=8))


def _append_history(path: Path, rec: dict) -> None:
    """按 asOf 追加/覆盖一条历史记录（供 pick_scorecard.py 做前向回填）。"""
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    rows = [r for r in rows if isinstance(r, dict) and r.get("asOf") != rec["asOf"]]
    rows.append(rec)
    rows.sort(key=lambda r: r.get("asOf", ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")

CLASSIC = [
    ("603868", "飞科电器", "洗盘四要素最齐全"),
    ("002293", "罗莱生活", "筹码最优"),
    ("603170", "宝立食品", "缩量小盘"),
]

WASH_SIGNS = [
    ("doji_today", "今日十字星"),
    ("dry", "地量"),
    ("ma_converge", "均线粘合"),
    ("bullish", "多头阳线"),
    ("doji_recent", "近期十字星"),
    ("pos_ok", "位置合适"),
    ("chip_light", "筹码轻"),
    ("holder_concentrating", "股东减少"),
]


def r2(v):
    if v is None:
        return None
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def r3(v):
    if v is None:
        return None
    try:
        return round(float(v), 3)
    except (TypeError, ValueError):
        return None


def wash_signals(x: dict) -> list:
    return [lab for key, lab in WASH_SIGNS if x.get(key) is True]


def concept_signals(x: dict, include_zero: bool = False) -> list:
    out = []
    for key, lab in (("dim_C", "概念"), ("dim_K", "筹码"), ("dim_Z", "庄"), ("dim_H", "人气")):
        v = int(x.get(key) or 0)
        if v > 0 or include_zero:
            out.append(f"{lab}{v}/4")
    if x.get("holder_concentrating") is True:
        out.append("股东减少")
    return out


def conv_wash(x: dict) -> dict:
    return {
        "code": x["code"], "name": x["name"], "close": r2(x.get("close")),
        "mcap": r2(x.get("mcap_yi")), "pe": r2(x.get("pe_ttm")),
        "turn": r2(x.get("turnover_pct")), "change": r2(x.get("change_pct")),
        "score": int(x.get("score") or 0), "signals": wash_signals(x),
        "holderChg": x.get("holder_change_pct"), "holderDate": x.get("holder_date"),
        "premium": True, "src": "洗盘",
    }


def conv_concept(x: dict) -> dict:
    return {
        "code": x["code"], "name": x["name"], "close": r2(x.get("close")),
        "mcap": r2(x.get("mcap_yi")), "pe": r2(x.get("pe_ttm")),
        "turn": r2(x.get("turnover_pct")), "change": r2(x.get("change_pct")),
        "score": int(x.get("score") or 0), "signals": concept_signals(x),
        "holderChg": x.get("holder_change_pct"), "holderDate": x.get("holder_date"),
        "premium": True, "src": "概念",
    }


def robot_tags(x: dict) -> list:
    return [t for t in (x.get("tags") or []) if "机器人" in str(t)]


def is_robot(x: dict) -> bool:
    return bool(robot_tags(x))


def chip_conc(x: dict) -> bool:
    if x.get("chip_concentrated") is True:
        return True
    c = x.get("concentration_90")
    try:
        return c is not None and float(c) < 0.15
    except (TypeError, ValueError):
        return False


def concept_score(x: dict) -> int:
    return sum(int(x.get(k) or 0) for k in ("dim_C", "dim_K", "dim_Z", "dim_H"))


def recheck(code: str) -> dict:
    """按原口径用最新行情复核一只股票（不在候选池时用）。"""
    q = scr.batch_quote([code])
    qq = q.get(code) or {}
    row = {
        "code": code, "name": qq.get("name") or code,
        "close": qq.get("price"), "mcap_yi": qq.get("mcap_yi"), "pe_ttm": qq.get("pe_ttm"),
        "turnover_pct": qq.get("turnover_pct"), "vol_ratio": qq.get("vol_ratio"),
        "change_pct": qq.get("change_pct"),
    }
    row.update(scr.tech_checks(code, qq))
    row.update(scr.holder_check(code))
    return row


def wash_pick(row: dict, code: str, name: str, group: str, tag: str, reason: str) -> dict:
    sigs = wash_signals(row)
    profit = row.get("profit_ratio")
    dry = row.get("dry_ratio")
    volr = row.get("vol_ratio")
    turn = row.get("turnover_pct")
    pros = f"换手{float(turn or 0):.2f}%、量比{float(volr or 0):.2f}"
    if row.get("dry") is True and dry is not None:
        pros += f"（地量比{dry}）"
    pros += f"；{'、'.join(sigs) if sigs else '无'}"
    if profit is not None:
        pros += f"；获利盘{round(float(profit) * 100)}%"
    pros += "。"
    return {
        "code": code, "name": row.get("name") or name,
        "close": r2(row.get("close")), "mcap": r2(row.get("mcap_yi")),
        "pe": r2(row.get("pe_ttm")), "turn": r2(turn), "change": r2(row.get("change_pct")),
        "score": len(sigs), "signals": sigs, "tag": tag, "pros": pros,
        "cons": wash_cons(row), "group": group, "reason": reason,
        "dry": dry, "maSpread": row.get("ma_spread_pct"), "profit": profit,
        "holderChg": row.get("holder_change_pct"), "holderDate": row.get("holder_date"),
    }


def wash_cons(row: dict) -> str:
    hc = row.get("holder_change_pct")
    pos = row.get("pos120")
    pr = row.get("profit_ratio")
    if hc is not None and float(hc) > 0:
        return f"股东户数+{float(hc):.2f}%有散户进场。"
    if pos is not None and float(pos) > 0.75:
        return f"120日位置{float(pos):.2f}偏高。"
    if pr is not None and float(pr) > 0.9:
        return f"获利盘{float(pr):.0%}偏高。"
    return "仍需盘面确认。"


def concept_cons(row: dict) -> str:
    chg = row.get("change_pct")
    avg = row.get("avg_board_chg")
    if chg is not None and float(chg) >= 9.5:
        return f"当日涨幅{float(chg):.2f}%追高风险。"
    if avg is not None and float(avg) < 0:
        return "所属板块均值飘绿。"
    return "仍需盘面确认。"


def concept_pick(row: dict, tag: str, reason: str) -> dict:
    C, K, Z, H = (int(row.get(k) or 0) for k in ("dim_C", "dim_K", "dim_Z", "dim_H"))
    score = C + K + Z + H
    sigs = concept_signals(row, include_zero=True)
    pr = row.get("profit_ratio")
    conc = row.get("concentration_90")
    hc = row.get("holder_change_pct")
    pros = f"四维{score}/16（概念{C}/筹码{K}/庄{Z}/人气{H}）；"
    if conc is not None:
        pros += f"90%集中度{float(conc):.4f}、"
    if pr is not None:
        pros += f"获利盘{float(pr) * 100:.0f}%"
    if hc is not None:
        pros += f"；股东户数{float(hc):+.2f}%"
    rt = robot_tags(row)
    pros += f"；题材：{'、'.join(rt) if rt else '概念'}"
    return {
        "code": row["code"], "name": row["name"], "close": r2(row.get("close")),
        "mcap": r2(row.get("mcap_yi")), "pe": r2(row.get("pe_ttm")),
        "turn": r2(row.get("turnover_pct")), "change": r2(row.get("change_pct")),
        "score": score, "signals": sigs, "tag": tag, "pros": pros,
        "cons": concept_cons(row), "group": "规则放开", "reason": reason,
        "dry": row.get("dry_ratio"), "maSpread": row.get("ma_spread_pct"),
        "profit": pr, "holderChg": hc, "holderDate": row.get("holder_date"),
    }


def build_picks(old_cands: list, new_cands: list) -> list:
    old_by_code = {x["code"]: x for x in old_cands}
    picks = []
    taken = set()
    for code, name, tag in CLASSIC:
        taken.add(code)
        if code in old_by_code:
            row = old_by_code[code]
            reason = "原精选保留（本次候选池内）"
        else:
            try:
                row = recheck(code)
            except Exception as exc:  # noqa: BLE001
                print(f"[WARN] recheck {code} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
                continue
            reason = "原精选保留（本次Top20池外，按原口径用最新行情复核）"
        picks.append(wash_pick(row, code, name, "洗盘经典", tag, reason))

    # ① 洗盘池最高分（排除洗盘经典）
    old_idx = {x["code"]: i for i, x in enumerate(old_cands)}
    wash_left = [x for x in old_cands if x["code"] not in taken]
    if wash_left:
        g1 = max(wash_left, key=lambda x: (int(x.get("score") or 0), -old_idx.get(x["code"], 0)))
        taken.add(g1["code"])
        picks.append(wash_pick(
            g1, g1["code"], g1["name"], "规则放开",
            f"洗盘扫描最高分 {len(wash_signals(g1))}/8",
            "市值上限放开到800亿后，本次洗盘扫描最高分"))
    else:
        print("[WARN] 洗盘池为空，规则放开①跳过", file=sys.stderr)

    # ② 概念池 机器人题材最高分；③ 机器人 + 筹码集中
    new_idx = {x["code"]: i for i, x in enumerate(new_cands)}

    def _best(cands_):
        if not cands_:
            return None
        return max(cands_, key=lambda x: (concept_score(x), -new_idx.get(x["code"], 0)))

    left = [x for x in new_cands if x["code"] not in taken]
    g2 = _best([x for x in left if is_robot(x)])
    if g2 is not None:
        tag2 = f"机器人概念龙头 {concept_score(g2)}/16"
        reason2 = "概念主线龙头，机器人概念不再剔除后入选"
    else:
        g2 = _best(left)
        tag2 = f"概念池最高分 {concept_score(g2)}/16" if g2 else ""
        reason2 = "机器人题材当日无命中，顺延为概念池最高分"
    if g2 is not None:
        taken.add(g2["code"])
        picks.append(concept_pick(g2, tag2, reason2))
    else:
        print("[WARN] 概念池为空，规则放开②跳过", file=sys.stderr)

    left = [x for x in new_cands if x["code"] not in taken]
    g3 = _best([x for x in left if is_robot(x) and chip_conc(x)])
    if g3 is not None:
        tag3 = f"机器人+筹码集中 {concept_score(g3)}/16"
        reason3 = "机器人概念+90%筹码集中，规则放开后入选"
    else:
        g3 = _best(left)
        tag3 = f"概念池次高分 {concept_score(g3)}/16" if g3 else ""
        reason3 = "机器人+筹码集中当日无命中，顺延为概念池下一个最高分"
    if g3 is not None:
        taken.add(g3["code"])
        picks.append(concept_pick(g3, tag3, reason3))
    else:
        print("[WARN] 概念池不足，规则放开③跳过", file=sys.stderr)
    return picks


def build_breakouts(bo: dict, date: str) -> dict:
    out = []
    for x in bo.get("candidates") or []:
        box = x.get("box_width_pct")
        pos = x.get("pos120")
        burst = x.get("burst_ratio")
        mas = x.get("ma_spread_pct")
        pat = x.get("pattern")
        bkp = x.get("breakout_pct")
        is_bo = bool(x.get("breakout"))
        try:
            pros = (f"60日箱体振幅{float(box):.2f}%，120日位置{float(pos):.3f}；"
                    f"近3日最大量/前20日均量={float(burst):.2f}倍（{pat}），放量日收阳；"
                    f"均线粘合{float(mas):.2f}%。")
        except (TypeError, ValueError):
            pros = f"近3日最大量/前20日均量={burst}倍（{pat}）。"
        if is_bo:
            cons = "收盘已站上箱体上沿；仍需量能确认。"
        else:
            try:
                cons = f"收盘距箱体上沿仍差{abs(float(bkp or 0)):.2f}%，未真正突破；仍需量能确认。"
            except (TypeError, ValueError):
                cons = "尚未真正突破；仍需量能确认。"
        out.append({
            "code": x.get("code"), "name": x.get("name"), "close": r2(x.get("close")),
            "mcap": r2(x.get("mcap_yi")), "pe": r2(x.get("pe_ttm")),
            "turn": r2(x.get("turnover_pct")), "change": r2(x.get("change_pct")),
            "volRatio": r2(x.get("vol_ratio")), "burst": r2(x.get("burst_ratio")),
            "box": r2(x.get("box_width_pct")), "pos": r3(x.get("pos120")),
            "pattern": x.get("pattern"), "breakoutPct": r2(x.get("breakout_pct")),
            "maSpread": r2(x.get("ma_spread_pct")), "score": int(x.get("score") or 0),
            "tags": x.get("tags") or [],
            "holderChg": x.get("holder_change_pct"), "holderDate": x.get("holder_date"),
            "pros": pros, "cons": cons,
        })
    return {
        "asOf": date,
        "source": bo.get("source") or "a-stock-data breakout scanner (tdx + tencent qfq kline)",
        "scan": {"universe": bo.get("universe"), "hardPass": bo.get("hard_pass"),
                 "klineChecked": bo.get("kline_checked"), "hitCount": bo.get("hit_count")},
        "rules": {
            "box": "近60根(不含最近3根)振幅≤25.0%，收盘站上箱体上沿×0.98",
            "position": "120日区间位置≤0.65",
            "volume": "最近3根最大量/此前20日均量≥2.0倍，且放量日收阳",
            "mcap": "30-800亿",
            "theme": "保留航天/机器人概念",
        },
        "note": f"数据日{date}。底部横盘+放量+位置筛选，命中{len(out)}只；评分为规则信号，非买入依据。",
        "breakouts": out,
    }


def _load(p: Path):
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] 读取 {p} 失败: {exc}", file=sys.stderr)
        return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="交易日 YYYY-MM-DD")
    ap.add_argument("--build-dir", default="data/national/build")
    ap.add_argument("--out-dir", default="data/national")
    args = ap.parse_args()

    bd = Path(args.build_dir)
    od = Path(args.out_dir)
    od.mkdir(parents=True, exist_ok=True)

    sf = _load(bd / f"screen_free_{args.date}.json")
    sc = _load(bd / f"screen_concept_free_{args.date}.json")
    bo = _load(bd / f"breakout_{args.date}.json")

    if sf is None and sc is None:
        print("[ERROR] 洗盘池与概念池输出都缺失，跳过 pick-data.json", file=sys.stderr)
    else:
        old_cands = (sf or {}).get("candidates") or []
        new_cands = (sc or {}).get("candidates") or []
        cands = [conv_wash(x) for x in old_cands] + [conv_concept(x) for x in new_cands]
        picks = build_picks(old_cands, new_cands)
        note = (f"数据日{args.date}。精选{len(picks)}只="
                f"洗盘经典3只（{'、'.join(p['name'] for p in picks[:3])}）"
                f"+规则放开{max(0, len(picks) - 3)}只（{'；'.join(p['tag'] for p in picks[3:])}）。"
                f"评分为规则信号，非买入依据。")
        payload = {
            "asOf": args.date,
            "source": "通达信盘后包 + 腾讯前复权日线",
            "scan": {
                "universe": (sf or sc).get("universe"),
                "hardPass": (sf or {}).get("hard_pass"),
                "techChecked": (sf or {}).get("tech_checked"),
                "oldCands": len(old_cands), "newCands": len(new_cands), "excluded": 0,
            },
            "rules": {
                "mcap": "30-800亿（已放开）",
                "exclude": "科创/北交所/ST/退市/监控池/异动池（航天机器人已放开）",
                "factor": "洗盘末期信号 + 概念/筹码/人气四维",
            },
            "note": note,
            "picks": picks,
            "candidates": cands,
            "excluded": [],
        }
        (od / "pick-data.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[OK] pick-data.json asOf={args.date} picks={len(picks)} cands={len(cands)}")
        for p in picks:
            print(f"   [{p['group']}] {p['code']} {p['name']} {p['tag']}")
        _append_history(od / "pick_history.jsonl", {
            "asOf": args.date,
            "recordedAt": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"),
            "trigger": os.getenv("GITHUB_EVENT_NAME", "manual"),
            "codes": [str(p.get("code", "")).zfill(6) for p in picks],
            "names": [str(p.get("name", "")) for p in picks],
            "tags": [p.get("tag", "") for p in picks],
            "scores": {str(p.get("code", "")).zfill(6): p.get("score") for p in picks},
            "candidatesCount": len(cands),
            "evals": {},
        })

    if bo is None:
        print("[WARN] breakout 输出缺失，跳过 breakout-data.json", file=sys.stderr)
    else:
        bp = build_breakouts(bo, args.date)
        (od / "breakout-data.json").write_text(json.dumps(bp, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[OK] breakout-data.json asOf={args.date} hits={len(bp['breakouts'])}")
        bos = bp["breakouts"]
        _append_history(od / "breakout_history.jsonl", {
            "asOf": args.date,
            "recordedAt": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"),
            "trigger": os.getenv("GITHUB_EVENT_NAME", "manual"),
            "codes": [str(p.get("code", "")).zfill(6) for p in bos],
            "names": [str(p.get("name", "")) for p in bos],
            "tags": [",".join(p.get("tags") or []) for p in bos],
            "scores": {str(p.get("code", "")).zfill(6): p.get("score") for p in bos},
            "hitCount": len(bos),
            "evals": {},
        })


if __name__ == "__main__":
    main()
