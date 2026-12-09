#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
双平台广告日报统一入口（Meta + TikTok）
========================================
复用 meta_report 的 Meta 拉取逻辑与 tiktok_report 的 TikTok 拉取逻辑，
组装成统一数据结构，渲染支持平台切换的 HTML 看板。

用法：
  python daily_report.py --mode mock                    # 双平台模拟数据
  python daily_report.py --mode mock --platform meta    # 仅 Meta
  python daily_report.py --mode real                    # 双平台真实数据
  python daily_report.py --mode real --platform tiktok  # 仅 TikTok
  python daily_report.py --date 2026-11-24
"""

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

import meta_report as meta
import tiktok_report as tiktok
import google_report as google

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
YTD_START_MONTH_DAY = "01-01"  # KPI 年度起始（自然年）


def _ytd_fetch_meta(config, report_date, errors, start_date=None, by_country=None):
    """拉 Meta 账户级年初至今累计（汇总单行，无需分页）。

    by_country 传入时，同时按账户所属国家累加，供国家页年均 benchmark 用。
    """
    token = config.get("access_token", "")
    since = start_date or "{}-{}".format(report_date.year, YTD_START_MONTH_DAY)
    out = meta.zero_summary()
    for acct in config.get("accounts", []):
        try:
            rows = meta.graph_get(
                acct["id"] + "/insights",
                {
                    "level": "account",
                    "fields": meta.FIELDS,
                    "time_range": json.dumps({"since": since, "until": report_date.isoformat()}),
                    "limit": 500,
                },
                token, config.get("api_version", "v27.0"),
            )
            if rows:
                s = meta.normalize(rows)
                for k in METRIC_KEYS:
                    out[k] += s.get(k, 0.0)
                if by_country is not None:
                    cc = acct.get("country") or "未分类"
                    cs = by_country.setdefault(cc, meta.zero_summary())
                    for k in METRIC_KEYS:
                        cs[k] += s.get(k, 0.0)
        except Exception as e:  # noqa: BLE001
            errors.append("[Meta YTD] {} 拉取失败: {}".format(acct.get("name", acct["id"]), e))
        time.sleep(config.get("request_delay_seconds", 0.4))
    return out


def _month_windows(since_str, until_str):
    """把 [since, until] 切成≤30天的窗口（TikTok stat_time_day 维度限制）。"""
    cur = date.fromisoformat(since_str)
    end = date.fromisoformat(until_str)
    windows = []
    while cur <= end:
        w_end = min(cur + timedelta(days=29), end)
        windows.append((cur.isoformat(), w_end.isoformat()))
        cur = w_end + timedelta(days=1)
    return windows


def _ytd_fetch_tiktok(config, report_date, errors, start_date=None, by_country=None):
    """拉 TikTok 年初至今累计。用 stat_time_day 按月分批（campaign_id 维度全年汇总会严重漏数）。

    by_country 传入时，同时按账户所属国家累加，供国家页年均 benchmark 用。
    """
    tk = config.get("tiktok", {})
    token = tk.get("access_token", "")
    if not token or token.startswith("YOUR_"):
        return meta.zero_summary()
    since = start_date or "{}-{}".format(report_date.year, YTD_START_MONTH_DAY)
    windows = _month_windows(since, report_date.isoformat())
    out = meta.zero_summary()
    for acct in tk.get("accounts", []):
        aid = str(acct["id"])
        cc = acct.get("country") or "未分类"
        cs = (by_country.setdefault(cc, meta.zero_summary())
              if by_country is not None else None)
        for w_start, w_end in windows:
            try:
                rows = tiktok.tiktok_get(
                    "report/integrated/get/",
                    {
                        "advertiser_id": aid,
                        "report_type": "BASIC",
                        "data_level": "AUCTION_CAMPAIGN",
                        "dimensions": json.dumps(["stat_time_day"]),
                        "metrics": json.dumps(["spend", "impressions", "clicks", "video_play_actions", "conversion"]),
                        "start_date": w_start,
                        "end_date": w_end,
                        "page_size": 1000,
                    },
                    token,
                )
                for r in rows:
                    m = r.get("metrics", {})
                    vals = {
                        "spend": meta.fnum(m.get("spend")),
                        "impressions": meta.fnum(m.get("impressions")),
                        "clicks": meta.fnum(m.get("clicks")),
                        "video_views": meta.fnum(m.get("video_play_actions")),
                        "conversions": meta.fnum(m.get("conversion")),
                        "purchases": meta.fnum(m.get("conversion")),
                    }
                    for k, v in vals.items():
                        out[k] += v
                        if cs is not None:
                            cs[k] += v
            except Exception as e:  # noqa: BLE001
                errors.append("[TikTok YTD] {} {}~{} 拉取失败: {}".format(
                    acct.get("name", aid), w_start, w_end, e))
            time.sleep(tk.get("request_delay_seconds", 0.4))
    return out


def fetch_ytd(config, report_date, errors, cache_path=None, force=False, google_cache_path=None):
    """年初至今累计（Meta + TikTok + Google），各平台独立缓存、增量更新。"""
    cache = {}
    if cache_path and os.path.exists(cache_path) and not force:
        try:
            cache = json.load(open(cache_path, "r", encoding="utf-8"))
        except Exception:  # noqa: BLE001
            cache = {}
    year = report_date.year
    cached = cache.get(str(year))
    start_date = None
    base = None
    skip_pull = False
    if cached and cached.get("last_date"):
        last = date.fromisoformat(cached["last_date"])
        if last == report_date:
            # 同一天重跑：直接复用缓存，避免重复累计
            base = cached.get("summary")
            skip_pull = True
        elif last < report_date:
            start_date = (last + timedelta(days=1)).isoformat()
            base = cached.get("summary")
    # 无缓存 / 缓存过期太远 → 全年重拉
    # 旧缓存没有 by_country（国家维度是后加的功能）→ 强制全量重拉一次补全
    if base is not None and "by_country" not in base:
        base = None
        start_date = None
        skip_pull = False
    if base is None:
        start_date = None

    # Google YTD 用独立缓存，避免改动 Meta/TikTok 的历史累计口径
    gcache = {}
    if google_cache_path and os.path.exists(google_cache_path) and not force:
        try:
            gcache = json.load(open(google_cache_path, "r", encoding="utf-8"))
        except Exception:  # noqa: BLE001
            gcache = {}
    gcached = gcache.get(str(year))
    gbase = None
    gstart = None
    gskip = False
    if gcached and gcached.get("last_date"):
        g_last = date.fromisoformat(gcached["last_date"])
        if g_last == report_date:
            gbase = gcached.get("summary")
            gskip = True
        elif g_last < report_date:
            gstart = (g_last + timedelta(days=1)).isoformat()
            gbase = gcached.get("summary")
    if gbase is None:
        gstart = None

    # 本次拉取同时按国家累计（增量模式下只含新增天数，稍后与 base 合并）
    country_delta = {}
    google_country_delta = {}
    meta_s = (meta.zero_summary() if skip_pull else
              _ytd_fetch_meta(config, report_date, errors,
                              start_date=start_date, by_country=country_delta))
    tk_s = (meta.zero_summary() if skip_pull else
            _ytd_fetch_tiktok(config, report_date, errors,
                              start_date=start_date, by_country=country_delta))
    google_s = (None if gskip else
                google.fetch_google_ytd(report_date, errors, start_date=gstart,
                                        by_country=google_country_delta))
    # base 里按平台/国家分存累计值；增量模式下只需把本次增量加到对应位置
    base_meta = (base or {}).get("by_platform", {}).get("meta")
    base_tk = (base or {}).get("by_platform", {}).get("tiktok")
    base_google = (gbase or {}).get("by_platform", {}).get("google") or gbase
    cum_meta = meta.zero_summary()
    cum_tk = meta.zero_summary()
    cum_google = meta.zero_summary()
    for s, cum in ((base_meta, cum_meta), (meta_s, cum_meta),
                   (base_tk, cum_tk), (tk_s, cum_tk),
                   (base_google, cum_google), (google_s, cum_google)):
        if not s:
            continue
        for k in METRIC_KEYS:
            cum[k] += s.get(k, 0.0)
    total = meta.zero_summary()
    for cum in (cum_meta, cum_tk, cum_google):
        for k in METRIC_KEYS:
            total[k] += cum[k]
    total["by_platform"] = {"meta": cum_meta, "tiktok": cum_tk, "google": cum_google}

    # 按国家累计：base（历史）+ 本次增量，三平台合并到同一国家桶
    base_country = (base or {}).get("by_country", {})
    google_base_country = (gbase or {}).get("by_country", {})
    by_country = {}
    google_by_country = {}
    for src_map, tgt_map in (
        (base_country, by_country),
        (google_base_country, google_by_country),
        (country_delta, by_country),
        (google_country_delta, google_by_country),
    ):
        for cname, cs in src_map.items():
            tgt = tgt_map.setdefault(cname, meta.zero_summary())
            for k in METRIC_KEYS:
                tgt[k] += cs.get(k, 0.0)
    for cs in by_country.values():
        _finalize(cs)
    for cs in google_by_country.values():
        _finalize(cs)
    total["by_country"] = by_country

    total["last_date"] = report_date.isoformat()
    total["since"] = "{}-01-01".format(year)
    if cache_path:
        cache[str(year)] = {"last_date": report_date.isoformat(), "summary": total}
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
    if google_cache_path:
        # 拉取失败时保留原缓存日期，下次还会重试补这段区间
        google_last = ((gcached or {}).get("last_date") if google_s is None
                       else report_date.isoformat()) or report_date.isoformat()
        gcache[str(year)] = {"last_date": google_last,
                             "summary": cum_google, "by_country": google_by_country}
        with open(google_cache_path, "w", encoding="utf-8") as f:
            json.dump(gcache, f, ensure_ascii=False, indent=2)
    return total


METRIC_KEYS = ("spend", "impressions", "reach", "clicks", "purchases", "leads", "conv_value",
               "link_clicks", "video_views", "engagements", "conversations", "conversions")
COUNTRY_ORDER = ["印尼", "菲律宾", "泰国", "越南", "马来西亚", "缅甸", "柬埔寨", "其他", "未分类"]


def _finalize(s):
    """补全派生指标（含 CPV）。"""
    s["ctr"] = meta.safe_div(s["clicks"], s["impressions"]) * 100
    s["cpc"] = meta.safe_div(s["spend"], s["clicks"])
    s["cpm"] = meta.safe_div(s["spend"], s["impressions"]) * 1000
    s["cpv"] = meta.safe_div(s["spend"], s["video_views"])
    s["roas"] = meta.safe_div(s["conv_value"], s["spend"])
    s["cpa"] = meta.safe_div(s["spend"], s["conversions"])
    return s


def _sum_into(target, src):
    for k in METRIC_KEYS:
        target[k] += src.get(k, 0.0)


def _pct_change(cur, prev):
    """返回变化百分比；前值为 0 时返回 None。"""
    if not prev:
        return None
    return (cur - prev) / prev * 100


def _country_insights(co, symbol="$"):
    """基于某国 7 日趋势、昨日/前日与平台结构，生成较深入的中文洞察。"""
    out = []
    t, p = co["totals"], co["totals_prev"]
    trend = co["daily_trend"]
    if t["spend"] <= 0:
        hist = [d for d in trend if d.get("spend", 0) > 0]
        if hist:
            out.append("昨日无投放；近 7 日累计花费 {sym}{:.0f}，最近投放日 {}（{sym}{:.0f}）——疑似已停投。".format(
                sum(d["spend"] for d in hist), hist[-1]["date"][5:], hist[-1]["spend"], sym=symbol))
        else:
            out.append("昨日无投放，近 7 日也无投放记录。")
        return out

    # 1) 昨日花费环比
    chg = _pct_change(t["spend"], p["spend"])
    if chg is not None and abs(chg) >= 5:
        out.append("昨日花费{} {:.1f}%（{sym}{:.0f} → {sym}{:.0f}）。".format(
            "上升" if chg > 0 else "回落", abs(chg), p["spend"], t["spend"], sym=symbol))
    elif p["spend"] == 0:
        out.append("前日零投放，昨日启动投放 {sym}{:.0f}。".format(t["spend"], sym=symbol))
    else:
        out.append("昨日花费与前日基本持平（{sym}{:.0f}）。".format(t["spend"], sym=symbol))

    # 2) 近 7 日走势方向 + 峰谷
    valid = [d for d in trend if d.get("spend", 0) > 0]
    spend_chg = 0.0
    if len(valid) >= 4:
        half = len(valid) // 2
        early = sum(d["spend"] for d in valid[:half]) / half
        late = sum(d["spend"] for d in valid[half:]) / (len(valid) - half)
        if early > 0:
            spend_chg = (late - early) / early * 100
            if abs(spend_chg) >= 10:
                seg = "近 7 日在{}：前半段日均 {sym}{:.0f} → 后半段 {sym}{:.0f}（{}{:.0f}%）。".format(
                    "放量" if spend_chg > 0 else "收量", early, late,
                    "↑" if spend_chg > 0 else "↓", abs(spend_chg), sym=symbol)
            else:
                seg = "近 7 日投放节奏平稳，日均花费 {sym}{:.0f}。".format((early + late) / 2, sym=symbol)
            peak = max(valid, key=lambda x: x["spend"])
            low = min(valid, key=lambda x: x["spend"])
            if peak["date"] != low["date"] and low["spend"] > 0 and peak["spend"] >= low["spend"] * 1.5:
                seg += " 峰值 {} {sym}{:.0f}、低谷 {} {sym}{:.0f}，相差 {:.1f} 倍。".format(
                    peak["date"][5:], peak["spend"], low["date"][5:], low["spend"],
                    peak["spend"] / low["spend"], sym=symbol)
            out.append(seg)

        # 3) 量效背离：花费与点击反向变化时给出判断
        if abs(spend_chg) >= 15:
            c_early = sum(d.get("clicks", 0) for d in valid[:half]) / half
            c_late = sum(d.get("clicks", 0) for d in valid[half:]) / (len(valid) - half)
            if c_early > 0 and c_late > 0:
                click_chg = (c_late - c_early) / c_early * 100
                if spend_chg > 0 and click_chg <= -10:
                    out.append("量增质降：花费走高但日均点击{:.0f}%，新增预算的获客效率在变差。".format(click_chg))
                elif spend_chg < 0 and click_chg >= 10:
                    out.append("提质缩量：花费收窄但日均点击+{:.0f}%，单位预算产出改善。".format(click_chg))

    # 4) 昨日效率 vs 7 日均值，取偏离最大的两项
    if len(valid) >= 2:
        devs = []
        for key, label, unit in (("ctr", "CTR", "%"), ("cpc", "CPC", ""), ("cpm", "CPM", "")):
            avg = sum(d.get(key, 0) for d in valid) / len(valid)
            cur = t.get(key, 0)
            if avg > 0:
                diff = (cur - avg) / avg * 100
                if abs(diff) >= 12:
                    devs.append((abs(diff), label, diff, cur, unit))
        for _, label, diff, cur, unit in sorted(devs, reverse=True)[:2]:
            val = "{:.2f}{}".format(cur, unit) if unit else "{:.3f}".format(cur)
            out.append("昨日{} {}，较 7 日均值{} {:.0f}%。".format(
                label, val, "偏高" if diff > 0 else "偏低", abs(diff)))

    # 5) 平台花费结构
    pspend = {k: v.get("spend", 0) for k, v in co.get("platforms", {}).items() if v.get("spend", 0) > 0}
    if len(pspend) >= 2 and t["spend"] > 0:
        topk = max(pspend, key=pspend.get)
        top_label = "Meta" if topk == "meta" else "TikTok"
        other_label = "TikTok" if topk == "meta" else "Meta"
        share = pspend[topk] / t["spend"] * 100
        extra = "；投放高度依赖单一平台" if share >= 85 else ""
        out.append("平台结构：{}占 {:.0f}%（{sym}{:.0f}），{}占 {:.0f}%{}。".format(
            top_label, share, pspend[topk], other_label, 100 - share, extra, sym=symbol))

    # 6) 观看 → 点击漏斗 / 互动效率
    if t.get("video_views", 0) > 0 and t.get("clicks", 0) > 0:
        out.append("观看漏斗：每千次播放带来 {:.1f} 次点击（播放 {} / 点击 {}）。".format(
            t["clicks"] / t["video_views"] * 1000, int(t["video_views"]), int(t["clicks"])))
    elif t.get("engagements", 0) > 0 and t.get("clicks", 0) > 0:
        out.append("互动效率：每 100 次点击产生 {:.1f} 次互动（互动 {}）。".format(
            t["engagements"] / t["clicks"] * 100, int(t["engagements"])))

    # 7) 转化信号
    if t.get("conversions", 0) > 0:
        cpa = t.get("cpa", 0)
        out.append("昨日转化 {} 次{}。".format(
            int(t["conversions"]), "，CPA {:.2f}".format(cpa) if cpa else ""))

    # 8) 关注点：基于上面已识别的信号给一条可行动建议
    ctr_low = any("CTR" in x and "偏低" in x for x in out)
    cpc_high = any("CPC" in x and "偏高" in x for x in out)
    cpm_high = any("CPM" in x and "偏高" in x for x in out)
    if ctr_low and cpc_high:
        out.append("关注点：点击率下滑叠加点击成本上升，建议排查素材疲劳与受众定向。")
    elif ctr_low:
        out.append("关注点：点击率走低，建议检查素材吸引力与落地页匹配。")
    elif cpc_high:
        out.append("关注点：点击成本上升，建议复核竞价与出价策略。")
    elif cpm_high:
        out.append("关注点：曝光成本上升，留意竞品投放带来的竞价压力。")
    elif spend_chg <= -15:
        out.append("关注点：预算连续收窄，需确认是主动控量还是预算受限。")
    elif spend_chg >= 15:
        out.append("关注点：预算明显放量，建议同步盯住效率指标是否同步恶化。")

    if not out:
        out.append("各项指标平稳，无明显波动。")
    return out


def combine(meta_data, tk_data, platform, mode, config, report_date, ytd=None, google_data=None):
    """把 Meta / TikTok / Google 数据组装成统一结构，含国家维度聚合与 YTD KPI。"""
    platforms = {}
    if platform in ("all", "meta") and meta_data:
        platforms["meta"] = {
            "label": "Meta",
            "accounts": meta_data["accounts"],
            "totals": meta_data["totals"],
            "totals_prev": meta_data["totals_prev"],
            "daily_trend": meta_data["daily_trend"],
        }
    if platform in ("all", "tiktok") and tk_data:
        platforms["tiktok"] = {
            "label": "TikTok",
            "accounts": tk_data["accounts"],
            "totals": tk_data["totals"],
            "totals_prev": tk_data["totals_prev"],
            "daily_trend": tk_data["daily_trend"],
        }
    if platform in ("all", "google") and google_data:
        platforms["google"] = {
            "label": "Google",
            "accounts": google_data["accounts"],
            "totals": google_data["totals"],
            "totals_prev": google_data["totals_prev"],
            "daily_trend": google_data["daily_trend"],
        }

    # 补全各平台 totals 的 CPV
    for pv in platforms.values():
        _finalize(pv["totals"])
        _finalize(pv["totals_prev"])

    # 多平台合计（仅 all 模式）
    combined_totals = None
    combined_prev = None
    if platform == "all" and len(platforms) >= 2:
        combined_totals = meta.zero_summary()
        combined_prev = meta.zero_summary()
        for p in platforms.values():
            _sum_into(combined_totals, p["totals"])
            _sum_into(combined_prev, p["totals_prev"])
        _finalize(combined_totals)
        _finalize(combined_prev)

    # ---- 按国家聚合（跨平台）----
    dates = [t["date"] for t in next(iter(platforms.values()))["daily_trend"]] if platforms else []
    countries = {}

    def get_country(name):
        return countries.setdefault(name, {
            "name": name,
            "totals": meta.zero_summary(),
            "totals_prev": meta.zero_summary(),
            "trend_map": {d: meta.zero_summary() for d in dates},
            "platforms": {},
            "account_count": 0,
        })

    for pkey, pv in platforms.items():
        for a in pv["accounts"]:
            cname = a.get("country") or "未分类"
            co = get_country(cname)
            _sum_into(co["totals"], a.get("summary") or {})
            _sum_into(co["totals_prev"], a.get("prev_summary") or {})
            for day in a.get("daily", []):
                d = day.get("date")
                if d in co["trend_map"]:
                    _sum_into(co["trend_map"][d], day)
            pco = co["platforms"].setdefault(pkey, meta.zero_summary())
            _sum_into(pco, a.get("summary") or {})
            co["account_count"] += 1

    def _country_rank(name):
        return COUNTRY_ORDER.index(name) if name in COUNTRY_ORDER else len(COUNTRY_ORDER)

    country_list = []
    for cname in sorted(countries, key=_country_rank):
        co = countries[cname]
        _finalize(co["totals"])
        _finalize(co["totals_prev"])
        for pco in co["platforms"].values():
            _finalize(pco)
        co["daily_trend"] = [
            {"date": d, **_finalize(co["trend_map"][d])} for d in dates
        ]
        co.pop("trend_map", None)
        co["insights"] = _country_insights(co, config.get("currency_symbol", "$"))
        country_list.append(co)

    # 各国年度平均成本指标（benchmark 小字参考）：来自 YTD 按国家累计
    ytd_by_country = (ytd or {}).get("by_country", {}) or {}
    for co in country_list:
        ys = ytd_by_country.get(co["name"])
        co["ytd_avg"] = None
        if ys and ys.get("spend", 0) > 0:
            sym = config.get("currency_symbol", "$")
            spend = ys.get("spend", 0)
            imp = ys.get("impressions", 0)
            cpm_v = meta.safe_div(spend, imp) * 1000
            cpc_v = meta.safe_div(spend, ys.get("clicks", 0))
            ctr_v = meta.safe_div(ys.get("clicks", 0), imp) * 100
            cpv_v = meta.safe_div(spend, ys.get("video_views", 0))
            co["ytd_avg"] = {
                "cpm": sym + "{:.3f}".format(cpm_v),
                "cpc": sym + "{:.3f}".format(cpc_v),
                "ctr": "{:.2f}%".format(ctr_v),
                "cpv": sym + "{:.4f}".format(cpv_v),
                # 前端算「优于/差于年均」用原始数值，避免解析带符号字符串
                "cpm_v": cpm_v, "cpc_v": cpc_v, "ctr_v": ctr_v, "cpv_v": cpv_v,
            }

    errors = []
    if meta_data:
        errors.extend(meta_data.get("errors", []))
    if tk_data:
        errors.extend(tk_data.get("errors", []))
    if google_data:
        errors.extend(google_data.get("errors", []))

    # YTD 派生指标（供年度 KPI 用）
    if ytd:
        _finalize(ytd)
        for ys in ytd.get("by_platform", {}).values():
            _finalize(ys)

    return {
        "meta_info": {
            "report_date": report_date.isoformat(),
            "generated_at": (
                datetime.now() + timedelta(hours=config.get("timezone_offset_hours", 8))
            ).strftime("%Y-%m-%d %H:%M:%S"),
            "mode": mode,
            "platform": platform,
            "platforms": [p for p in ("meta", "tiktok", "google") if p in platforms],
            "currency_symbol": config.get("currency_symbol", "$"),
            "lookback_days": config.get("lookback_days", 7),
        },
        "combined": {"totals": combined_totals, "totals_prev": combined_prev},
        "platforms": platforms,
        "countries": country_list,
        "kpi_config": config.get("kpi"),
        "kpi_ytd": ytd,
        "errors": errors,
    }


def main():
    ap = argparse.ArgumentParser(description="双平台广告日报（Meta + TikTok）")
    ap.add_argument("--mode", choices=["real", "mock"], default="real")
    ap.add_argument("--platform", choices=["all", "meta", "tiktok", "google"], default="all")
    ap.add_argument("--config", default=os.path.join(BASE_DIR, "config.json"))
    ap.add_argument("--date", help="统计日期 YYYY-MM-DD，默认昨日")
    ap.add_argument("--output-dir", default=os.path.join(BASE_DIR, "output"))
    ap.add_argument("--no-ytd", action="store_true", help="跳过 YTD 累计拉取（年度 KPI 将无数据）")
    ap.add_argument("--refresh-ytd", action="store_true", help="强制全量重拉 YTD（忽略缓存）")
    args = ap.parse_args()

    if not os.path.exists(args.config):
        print("[错误] 找不到配置文件：{}".format(args.config))
        sys.exit(1)
    with open(args.config, "r", encoding="utf-8") as f:
        config = json.load(f)

    if args.date:
        report_date = datetime.strptime(args.date, "%Y-%m-%d").date()
    else:
        report_date = meta.local_today(config.get("timezone_offset_hours", 8)) - timedelta(days=1)

    errors = []
    meta_data = tk_data = google_data = None

    if args.platform in ("all", "meta"):
        if args.mode == "mock":
            meta_data = meta.build_mock(config, report_date)
        else:
            token = config.get("access_token", "")
            if not token or token.startswith("YOUR_"):
                print("[错误] Meta access_token 未填写（如需跳过请用 --platform tiktok）。")
                sys.exit(1)
            meta_data = meta.fetch_all(config, report_date, errors)

    if args.platform in ("all", "tiktok"):
        if args.mode == "mock":
            tk_data = tiktok.build_tiktok_mock(config, report_date)
        else:
            tk_cfg = config.get("tiktok", {})
            token = tk_cfg.get("access_token", "")
            if not token or token.startswith("YOUR_"):
                print("[警告] TikTok access_token 未填写，跳过 TikTok 数据（可用 --platform meta 只看 Meta）。")
            else:
                tk_data = tiktok.fetch_tiktok(config, report_date, errors)

    if args.platform in ("all", "google"):
        if args.mode == "mock":
            google_data = google.build_google_mock(config, report_date, config.get("lookback_days", 7))
        else:
            try:
                google_data = google.fetch_google(config, report_date, errors,
                                                  config.get("lookback_days", 7))
            except Exception as exc:
                errors.append("[Google] 加载失败: {}".format(str(exc)[:200]))

    # YTD 累计（年度 KPI 用）：mock 模式造模拟值，real 模式拉真实数据
    ytd = None
    if not args.no_ytd:
        ytd_cache = os.path.join(args.output_dir, "ytd_cache.json")
        if args.mode == "mock":
            ytd = meta.zero_summary()
            for k in METRIC_KEYS:
                ytd[k] = sum(meta.mock_summary_tiktok(30).get(k, 0) for _ in range(1))
            ytd["by_platform"] = {"meta": dict(ytd), "tiktok": dict(ytd),
                                  "google": dict(ytd)}
            ytd["last_date"] = report_date.isoformat()
        else:
            print("[信息] 拉取年初至今(YTD)累计数据（年度 KPI 用，含 Google）...")
            google_ytd_cache = os.path.join(args.output_dir, "ytd_google_cache.json")
            ytd = fetch_ytd(config, report_date, errors, ytd_cache,
                            force=args.refresh_ytd, google_cache_path=google_ytd_cache)
            gp = (ytd.get("by_platform") or {}).get("google") or meta.zero_summary()
            print("[信息] YTD 完成：花费 {:.0f}  曝光 {:.2f}亿  点击 {:.2f}亿"
                  "（Google：花费 {:.0f}，点击 {:.0f}）".format(
                      ytd["spend"], ytd["impressions"] / 1e8, ytd["clicks"] / 1e8,
                      gp.get("spend", 0), gp.get("clicks", 0)))

    data = combine(meta_data, tk_data, args.platform, args.mode, config, report_date, ytd, google_data)

    os.makedirs(args.output_dir, exist_ok=True)
    date_str = report_date.isoformat()
    json_path = os.path.join(args.output_dir, "daily_data_{}.json".format(date_str))
    html_path = os.path.join(args.output_dir, "daily_report_{}.html".format(date_str))

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    html = render_daily_html(data).replace("__TITLE_DATE__", date_str)
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html)

    # 同步一份到独立的静态发布目录（site/），供在线分享链接使用。
    # 该目录只放 index.html，绝不包含 config.json 等任何凭证文件。
    site_dir = os.path.join(BASE_DIR, "site")
    os.makedirs(site_dir, exist_ok=True)
    site_index = os.path.join(site_dir, "index.html")
    with open(site_index, "w", encoding="utf-8") as f:
        f.write(html)

    print("[完成] 数据日期：{}  模式：{}  平台：{}".format(
        date_str, data["meta_info"]["mode"], data["meta_info"]["platform"]))
    for pk, pv in data["platforms"].items():
        print("       {}：{} 个账户  总花费 {}{:,.2f}  点击 {:,}".format(
            pv["label"], len(pv["accounts"]),
            data["meta_info"]["currency_symbol"], pv["totals"]["spend"],
            int(pv["totals"]["clicks"])))
    if data["errors"]:
        print("       注意：{} 项错误".format(len(data["errors"])))
    print("       JSON : {}".format(json_path))
    print("       HTML : {}".format(html_path))
    print("       SITE : {}".format(site_index))
    return html_path


# ---------------------------------------------------------------------------
# 看板渲染
# ---------------------------------------------------------------------------
def render_daily_html(data):
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return DAILY_HTML_TEMPLATE.replace("__DATA__", payload)


DAILY_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>东南亚广告日报 · __TITLE_DATE__</title>
<style>
  :root{
    --bg:#f5f7fa; --panel:#ffffff; --text:#1f2937; --muted:#6b7280;
    --border:#e5e7eb; --accent:#2563eb; --accent-soft:#eff6ff;
    --up:#dc2626; --down:#16a34a; --shadow:0 1px 3px rgba(16,24,40,.08);
    --meta:#2563eb; --tiktok:#111827; --google:#ea8609;
  }
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;font-size:14px;line-height:1.5;padding:28px 20px 60px;position:relative}
  body::before{content:"";position:fixed;left:0;right:0;top:0;height:4px;z-index:20;background:linear-gradient(90deg,var(--meta) 0%,#7c3aed 45%,var(--google) 100%)}
  .wrap{max-width:1280px;margin:0 auto}
  header{display:flex;justify-content:space-between;align-items:flex-end;flex-wrap:wrap;gap:12px;margin-bottom:16px;padding:18px 22px;border:1px solid var(--border);border-radius:16px;background:linear-gradient(120deg,#ffffff 0%,#f8fbff 100%);box-shadow:var(--shadow);position:relative;overflow:hidden}
  header::after{content:"";position:absolute;right:-50px;top:-70px;width:200px;height:200px;border-radius:50%;background:radial-gradient(circle,rgba(37,99,235,.12),transparent 70%);pointer-events:none}
  h1{font-size:25px;font-weight:700;letter-spacing:-.3px;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
  h1 .dot{width:12px;height:12px;border-radius:4px;background:linear-gradient(135deg,var(--meta),var(--google));box-shadow:0 2px 6px rgba(37,99,235,.3)}
  .plat-chips{display:inline-flex;gap:6px;flex-wrap:wrap}
  .plat-chip{display:inline-flex;align-items:center;gap:5px;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:600;background:#f3f4f6;color:#6b7280;white-space:nowrap}
  .plat-chip::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}
  .plat-chip.meta{background:#eff6ff;color:#2563eb}
  .plat-chip.tiktok{background:#f3f4f6;color:#111827}
  .plat-chip.google{background:#fff7ed;color:#c2410c}
  .sub{color:var(--muted);font-size:13px;margin-top:6px}
  .badge{display:inline-block;padding:5px 12px;border-radius:999px;background:var(--accent-soft);color:var(--accent);font-size:12px;font-weight:600;box-shadow:inset 0 0 0 1px rgba(37,99,235,.08)}
  .badge.mock{background:#fef3c7;color:#b45309}
  .nav{display:flex;gap:6px;margin-bottom:20px;flex-wrap:wrap;border-bottom:1px solid var(--border);padding-bottom:0}
  .navtab{padding:10px 20px;cursor:pointer;font-size:14px;font-weight:600;color:var(--muted);border-bottom:2px solid transparent;margin-bottom:-1px;border-radius:8px 8px 0 0;transition:.15s}
  .navtab:hover{color:var(--accent);background:#f8fafc}
  .navtab.active{color:var(--accent);border-bottom-color:var(--accent);background:var(--accent-soft)}
  .view{display:none}
  .view.active{display:block}
  .kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(155px,1fr));gap:14px;margin-bottom:20px}
  .kpi-group{margin-bottom:16px}
  .kpi-group:last-child{margin-bottom:0}
  .kpi-group-title{font-size:13px;font-weight:700;color:var(--text);margin:0 0 10px;display:flex;align-items:center;gap:10px}
  .kpi-group-title::before{content:"";width:3px;height:14px;background:var(--accent);border-radius:2px}
  .kpi-group-title span{font-size:11px;font-weight:500;color:var(--muted)}
  .kpi-group .kpis{margin-bottom:0}
  .kpi{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:16px 18px;box-shadow:var(--shadow);transition:transform .18s,box-shadow .18s}
  .kpi:hover{transform:translateY(-2px);box-shadow:0 8px 22px rgba(16,24,40,.11)}
  .kpi .label{color:var(--muted);font-size:12px;font-weight:500}
  .kpi .value{font-size:23px;font-weight:700;margin:8px 0 4px;letter-spacing:-.5px}
  .kpi .delta{font-size:12px;font-weight:600}
  .up{color:var(--up)} .down{color:var(--down)} .flat{color:var(--muted)}
  .panel{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:20px;box-shadow:var(--shadow);margin-bottom:20px}
  .panel h2{font-size:16px;font-weight:700;margin-bottom:16px;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
  .panel h2::before{content:"";width:4px;height:16px;background:var(--accent);border-radius:2px}
  .panel h2 .hint{font-size:12px;font-weight:500;color:var(--muted);margin-left:auto}
  .chart-wrap{width:100%;overflow-x:auto}
  svg{display:block;width:100%;height:auto}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{padding:10px 12px;text-align:right;border-bottom:1px solid var(--border);white-space:nowrap}
  th{color:var(--muted);font-weight:600;font-size:12px;background:#fafbfc}
  th:first-child,td:first-child{text-align:left}
  tr.row{cursor:pointer}
  tr.row:hover{background:var(--accent-soft)}
  tr.subrow td{background:#fafbfc;color:var(--muted)}
  tr.adrow td{background:#fff;color:#374151;font-size:12px}
  .caret{display:inline-block;width:12px;color:var(--muted);transition:transform .15s}
  .caret.open{transform:rotate(90deg)}
  .name-cell{display:flex;align-items:center;gap:6px}
  .pill{font-size:11px;padding:1px 7px;border-radius:6px;background:#f3f4f6;color:#6b7280}
  .pill.meta{background:#eff6ff;color:#2563eb}
  .pill.tiktok{background:#f3f4f6;color:#111827}
  .pill.google{background:#fef3c7;color:#b45309}
  .tfoot td{font-weight:700;background:#fafbfc;border-top:2px solid var(--border)}
  tr.countryrow td{background:#eef2ff;color:#1e3a8a;font-weight:700;font-size:13px;border-top:2px solid #c7d2fe;padding:10px 12px}
  .countryrow .pill{background:#dbeafe;color:#1e40af;margin-left:10px;font-weight:600}
  .err{background:#fef2f2;border:1px solid #fecaca;color:#b91c1c;padding:12px 16px;border-radius:10px;margin-bottom:18px;font-size:13px}
  .foot{color:var(--muted);font-size:12px;text-align:center;margin-top:24px}
  .chips{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:18px}
  .chip{padding:8px 16px;border:1px solid var(--border);border-radius:999px;background:var(--panel);color:var(--muted);cursor:pointer;font-size:13px;font-weight:600;transition:.15s}
  .chip:hover{border-color:var(--accent)}
  .chip.active{background:var(--accent);border-color:var(--accent);color:#fff}
  .chip .cs{opacity:.75;font-size:11px;margin-left:5px}
  .cmp-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px;margin-bottom:20px}
  .cmp-card{border:1px solid var(--border);border-radius:10px;padding:16px;background:#fff}
  .cmp-card h3{font-size:14px;margin-bottom:12px;display:flex;align-items:center;gap:8px}
  .cmp-row{display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid #f1f3f5;font-size:13px}
  .cmp-row:last-child{border-bottom:none}
  .cmp-row .k{color:var(--muted)}
  .cmp-row .v{font-weight:600}
  .insight{background:#f8fafc;border:1px solid var(--border);border-left:3px solid var(--accent);border-radius:8px;padding:14px 18px;color:#374151;font-size:13px;line-height:1.8}
  .insight ul{margin:0;padding-left:18px}
  .insight li{margin:3px 0}
  .empty{color:var(--muted);font-size:13px;padding:16px;text-align:center}
  .kpi-note{font-size:12px;color:var(--muted);margin-top:10px;line-height:1.8}
  .kpi .bench{font-size:11px;color:var(--muted);margin-top:8px;padding-top:8px;border-top:1px dashed var(--border);line-height:1.6}
  .kpi .bench b{color:#475569;font-weight:600}
  .kpi .avgbench{margin-top:8px;padding-top:8px;border-top:1px dashed var(--border);line-height:1.5}
  .kpi .avgbench.good{color:#15803d}
  .kpi .avgbench.good b{color:#15803d}
  .kpi .avgbench.bad{color:#b91c1c}
  .kpi .avgbench.bad b{color:#b91c1c}
  .kpi .avgbench.neutral{color:#6b7280}
  .kpi .avgbench.neutral b{color:#475569}
  .kpi .avgbench .avgref{display:block;font-size:10px;color:#9ca3af;margin-top:3px}
  .bench-tbl{width:100%;border-collapse:collapse;font-size:13px}
  .bench-tbl th,.bench-tbl td{padding:10px 12px;border-bottom:1px solid var(--border);text-align:left;white-space:nowrap}
  .bench-tbl th{color:var(--muted);font-weight:500;font-size:12px;background:#f8fafc}
  .bench-tbl td b{font-weight:600}
  .kpi-achieved{padding:12px 16px;border-radius:10px;margin:12px 0 14px;font-size:13px;background:#f0fdf4;border:1px solid #bbf7d0;color:#065f46;line-height:1.7}
  .kpi-achieved b{font-weight:700}
  .bench-tbl td.hit{background:#ecfdf5;color:#065f46}
  .bench-tbl td.hit.challenge{background:#f5f3ff;color:#6d28d9}
  .bench-tbl td.hit b{font-weight:700}
  .bench-tbl td .tag{display:inline-block;margin-left:6px;padding:1px 6px;border-radius:8px;font-size:10px;font-weight:600;background:#d1fae5;color:#065f46}
  .bench-tbl td.hit.challenge .tag{background:#ede9fe;color:#6d28d9}
  @media(max-width:640px){body{padding:16px 10px 40px}.kpi .value{font-size:20px}}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1><span class="dot"></span> 东南亚广告日报 <span class="plat-chips" id="header-platforms"></span></h1>
      <div class="sub" id="subtitle"></div>
    </div>
    <div id="badges"></div>
  </header>
  <div class="nav" id="nav">
    <div class="navtab active" data-v="sea">东南亚总览</div>
    <div class="navtab" data-v="country">分国家</div>
    <div class="navtab" data-v="customer">年度KPI</div>
  </div>
  <div id="errors"></div>

  <!-- ============ 视图 1：东南亚总览 ============ -->
  <div id="view-sea" class="view active">
    <div class="panel">
      <h2>东南亚加总 · 昨日 <span class="hint" id="sea-hint"></span></h2>
      <div class="kpis" id="sea-kpis"></div>
      <div class="kpi-note" id="sea-note"></div>
    </div>
    <div class="panel">
      <h2>分平台拆解 · 昨日</h2>
      <div style="overflow-x:auto"><table id="platform-table">
        <thead><tr>
          <th>平台</th><th>花费</th><th>曝光</th><th>点击</th><th>观看</th><th>互动</th>
          <th>转化</th><th>CPM</th><th>CPC</th><th>CTR</th><th>CPV</th>
        </tr></thead><tbody id="platform-body"></tbody>
      </table></div>
    </div>
    <div class="panel">
      <h2>东南亚整体 · 近 7 日趋势</h2>
      <div class="chart-wrap"><svg id="sea-trend" viewBox="0 0 1000 260" preserveAspectRatio="xMidYMid meet"></svg></div>
    </div>
    <div class="panel">
      <h2>账户明细（点击展开广告系列与广告）</h2>
      <div style="overflow-x:auto">
        <table id="detail">
          <thead><tr>
            <th>账户 / 广告系列 / 广告</th><th>花费</th><th>展示</th><th>覆盖</th>
            <th>点击</th><th>链接点击</th><th>视频观看</th><th>互动</th><th>对话</th>
            <th>CTR</th><th>CPC</th><th>CPM</th><th>转化</th><th>ROAS</th>
          </tr></thead>
          <tbody id="tbody"></tbody>
          <tfoot class="tfoot" id="tfoot"></tfoot>
        </table>
      </div>
    </div>
  </div>

  <!-- ============ 视图 2：分国家 ============ -->
  <div id="view-country" class="view">
    <div class="chips" id="country-chips"></div>
    <div class="panel">
      <h2>Insight · 波动观察 <span class="hint">基于近 7 日趋势自动生成</span></h2>
      <div class="insight" id="country-insight"></div>
    </div>
    <div class="panel">
      <h2 id="country-title">昨日数据</h2>
      <div class="kpis" id="country-kpis"></div>
      <div class="kpi-note" id="country-note"></div>
    </div>
    <div class="cmp-grid" id="country-platform"></div>
    <div class="panel">
      <h2 id="country-trend-title">近 7 日趋势</h2>
      <div class="chart-wrap"><svg id="country-trend" viewBox="0 0 1000 260" preserveAspectRatio="xMidYMid meet"></svg></div>
    </div>
  </div>

  <!-- ============ 视图 3：年度 KPI（纯基准，不做达成判断） ============ -->
  <div id="view-customer" class="view">
    <div class="panel">
      <h2>年度 KPI 基准 <span class="hint" id="kpi-period"></span></h2>
      <div class="kpi-note" style="margin-top:0">以下用全渠道累计数据（含 TikTok / Meta / Google 等）对照年度 KPI 基准。绿色 = 已达年度目标，紫色 = 已超挑战值；累计数据截至 11/15，高亮仅供参考，不代表全年最终达成。</div>
      <div class="kpi-achieved" id="kpi-achieved"></div>
      <div style="overflow-x:auto"><table class="bench-tbl">
        <thead><tr>
          <th>指标</th><th>权重</th><th>上周期</th><th id="kpi-actual-head">全渠道累计</th><th>门槛</th><th>目标</th><th>挑战</th><th>单位</th><th>方向</th>
        </tr></thead><tbody id="kpi-body"></tbody>
      </table></div>
    </div>
    <div class="panel">
      <h2>平台年度累计（YTD）<span class="hint" id="kpi-ytd-period"></span></h2>
      <div class="kpi-note" style="margin-top:0">Meta / TikTok / Google 三平台广告后台年初至今累计，Google 已纳入；与上方客户全渠道基准口径不同，仅用于查看平台结构与年度效率。</div>
      <div style="overflow-x:auto"><table class="bench-tbl">
        <thead><tr><th>平台</th><th>花费</th><th>展示</th><th>点击</th><th>CTR</th><th>CPM</th><th>CPC</th><th>观看</th><th>转化</th></tr></thead>
        <tbody id="kpi-platform-body"></tbody>
      </table></div>
    </div>
    <div class="panel">
      <h2>说明</h2>
      <div class="kpi-note" id="kpi-note"></div>
    </div>
  </div>

  <div class="foot" id="foot"></div>
</div>

<script id="report-data" type="application/json">__DATA__</script>
<script>
const D = JSON.parse(document.getElementById('report-data').textContent);
const SYM = D.meta_info.currency_symbol || '$';
const mi = D.meta_info;
let activeCountry = null;
let activePlatform = 'all';

// 分享直达链接：?view=country&country=印尼 -> 打开即停在「分国家 · 印尼」页
const QS = new URLSearchParams(location.search);
if(QS.get('country')) activeCountry = QS.get('country');
const qsView = QS.get('view');
if(['sea','country','customer'].includes(qsView)){
  document.querySelectorAll('#nav .navtab').forEach(x=>x.classList.toggle('active',x.dataset.v===qsView));
  document.querySelectorAll('.view').forEach(v=>v.classList.remove('active'));
  document.getElementById('view-'+qsView).classList.add('active');
}

const fmtInt = n => Math.round(n||0).toLocaleString('zh-CN');
const fmtMoney = n => SYM + Number(n||0).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2});
const fmtPct = n => Number(n||0).toFixed(2) + '%';
const fmtNum = n => Number(n||0).toFixed(2);
function delta(cur, prev){
  if(!prev) return {cls:'flat', txt:'—'};
  const r=(cur-prev)/prev*100;
  return {cls:r>0.05?'up':r<-0.05?'down':'flat', txt:(r>0?'+':'')+r.toFixed(1)+'% vs 前日'};
}
function deltaCell(cur, prev){ const d=delta(cur,prev); return `<span class="${d.cls}">${d.txt}</span>`; }

const PLAT_LABEL={meta:'Meta',tiktok:'TikTok',google:'Google'};
document.getElementById('header-platforms').innerHTML =
  (mi.platforms||[]).map(p=>`<span class="plat-chip ${p}">${PLAT_LABEL[p]||p}</span>`).join('');
document.getElementById('subtitle').textContent =
  `统计日期 ${mi.report_date} · ${mi.platforms.length} 个平台 · ${D.countries.length} 个国家 · 生成于 ${mi.generated_at}`;
document.getElementById('badges').innerHTML =
  `<span class="badge">数据日期 ${mi.report_date}</span> ` +
  (mi.mode==='mock' ? `<span class="badge mock">模拟数据</span>` : '');
document.getElementById('foot').textContent = `东南亚广告日报 · ${mi.platforms.map(p=>({meta:'Meta',tiktok:'TikTok',google:'Google'})[p]||p).join(' + ')}`;

if(D.errors && D.errors.length){
  document.getElementById('errors').innerHTML =
    `<div class="err"><strong>⚠ 部分数据拉取失败（${D.errors.length} 项）：</strong><br>` +
    D.errors.map(e=>'· '+e).join('<br>') + '</div>';
}

document.querySelectorAll('#nav .navtab').forEach(t=>t.addEventListener('click',()=>{
  document.querySelectorAll('#nav .navtab').forEach(x=>x.classList.remove('active'));
  t.classList.add('active');
  document.querySelectorAll('.view').forEach(v=>v.classList.remove('active'));
  document.getElementById('view-'+t.dataset.v).classList.add('active');
}));

/* ---------- KPI 卡片 ---------- */
// KPI 仅作为基准对照展示，不做达成判断（这两个渠道不代表全部线上广告总体效果）
const BENCH={};
((D.kpi_config||{}).items||[]).forEach(it=>{BENCH[it.metric]=it;});
function fmtBench(it){
  const u=it.unit||'';
  return `门槛 ${it.threshold}${u} · 目标 ${it.target}${u} · 挑战 ${it.challenge}${u}`;
}
function kpiDefs(t, p){
  // 最后一位为分组：scale=投放量级，eff=成本与效率
  const defs=[
    ['总花费',fmtMoney(t.spend),t.spend,p?p.spend:0,null,'scale'],
    ['展示次数',fmtInt(t.impressions),t.impressions,p?p.impressions:0,'impressions','scale'],
    ['点击次数',fmtInt(t.clicks),t.clicks,p?p.clicks:0,'clicks','scale'],
    ['视频观看',fmtInt(t.video_views),t.video_views,p?p.video_views:0,null,'scale'],
    ['互动次数',fmtInt(t.engagements),t.engagements,p?p.engagements:0,null,'scale'],
  ];
  if(t.conversions>0 || (p&&p.conversions>0)) defs.push(['转化次数',fmtInt(t.conversions),t.conversions,p?p.conversions:0,null,'scale']);
  defs.push(
    ['CPM',fmtMoney(t.cpm),null,null,'cpm','eff'],
    ['CPC',fmtMoney(t.cpc),null,null,'cpc','eff'],
    ['CTR',fmtPct(t.ctr),null,null,'ctr','eff'],
    ['CPV',SYM+Number(t.cpv||0).toFixed(4),null,null,'cpv','eff']
  );
  return defs;
}
// 与年均对比：成本类越低越好，CTR 越高越好。返回结论标签 HTML。
// avgBench 形如 {cpm_v,cpc_v,ctr_v,cpv_v,cpm,cpc,ctr,cpv}；t 为昨日 totals。
function avgCompareTag(bk, t, avgBench){
  if(!avgBench || !bk) return '';
  const lowerBetter = (bk!=='ctr');           // CPM/CPC/CPV 越低越好；CTR 越高越好
  const cur=t[bk], avg=avgBench[bk+'_v'];
  if(cur==null || avg==null || avg<=0 || cur<=0) return ''; // 零投放/无基数不打分
  const diff=(cur-avg)/avg*100;               // 正=高于年均
  if(Math.abs(diff)<5)                        // ±5% 内视作接近年均，避免噪音
    return `<div class="bench avgbench neutral">接近年均 <b>${avgBench[bk]}</b></div>`;
  const good = lowerBetter ? diff<0 : diff>0;
  const word = good ? '优于' : '差于';
  const pct = Math.abs(diff)>=1000 ? Math.round(Math.abs(diff)) : Math.abs(diff).toFixed(0);
  return `<div class="bench avgbench ${good?'good':'bad'}">${word}年均 <b>${pct}%</b>`+
    `<span class="avgref">年均 ${avgBench[bk]}</span></div>`;
}
function renderKpis(t, p, elId, withBench, avgBench){
  const defs=kpiDefs(t,p);
  const groups=[
    ['scale','投放量级','花费 · 曝光 · 点击 · 观看 · 互动'],
    ['eff','成本与效率','CPM · CPC · CTR · CPV']
  ];
  document.getElementById(elId).innerHTML=groups.map(([gk,title,sub])=>{
    const cards=defs.filter(d=>d[5]===gk).map(([l,v,c,pv,bk])=>{
      const bit=withBench&&bk?BENCH[bk]:null;
      const bench=bit?`<div class="bench">年度基准 <b>${fmtBench(bit)}</b></div>`:'';
      // 分国家页：成本与效率卡下方给一句带颜色的「优于/差于年均」结论
      const noSpend = avgBench && t.spend<=0;
      const ab=(gk==='eff'&&bk)
        ? (noSpend ? `<div class="bench avgbench neutral">昨日无投放</div>` : avgCompareTag(bk,t,avgBench))
        : '';
      return `<div class="kpi"><div class="label">${l}</div><div class="value">${v}</div>`+
        `<div class="delta">${c!==null?deltaCell(c,pv):''}</div>${bench}${ab}</div>`;
    }).join('');
    return `<div class="kpi-group"><div class="kpi-group-title">${title}<span>${sub}</span></div>`+
      `<div class="kpis">${cards}</div></div>`;
  }).join('');
}

/* ---------- 趋势图 ---------- */
function renderTrend(data, label, svgId, titleId){
  const svg=document.getElementById(svgId);
  if(titleId) document.getElementById(titleId).textContent=`${label} · 近 7 日趋势`;
  const W=1000,H=260,pad={l:64,r:64,t:24,b:36};
  const hasConv=data.some(d=>d.conversions>0);
  const lineKey=hasConv?'ctr':'ctr';
  const lineLabel='CTR';
  const maxSpend=Math.max(...data.map(d=>d.spend||0),1);
  const maxLine=Math.max(...data.map(d=>d[lineKey]||0),1);
  const iw=W-pad.l-pad.r, ih=H-pad.t-pad.b, bw=iw/data.length*0.5;
  let s='';
  for(let i=0;i<=4;i++){
    const y=pad.t+ih-ih*i/4;
    s+=`<line x1="${pad.l}" y1="${y}" x2="${W-pad.r}" y2="${y}" stroke="#eef1f5"/>`;
    s+=`<text x="${pad.l-8}" y="${y+4}" text-anchor="end" fill="#9ca3af" font-size="11">${SYM}${fmtInt(maxSpend*i/4)}</text>`;
    s+=`<text x="${W-pad.r+8}" y="${y+4}" text-anchor="start" fill="#9ca3af" font-size="11">${(maxLine*i/4).toFixed(1)}%</text>`;
  }
  const pts=[];
  data.forEach((d,i)=>{
    const cx=pad.l+iw*(i+0.5)/data.length;
    const bh=ih*((d.spend||0)/maxSpend), y=pad.t+ih-bh;
    s+=`<rect x="${cx-bw/2}" y="${y}" width="${bw}" height="${bh}" rx="3" fill="#bfdbfe"/>`;
    s+=`<text x="${cx}" y="${pad.t+ih+16}" text-anchor="middle" fill="#6b7280" font-size="11">${d.date.slice(5)}</text>`;
    pts.push([cx, pad.t+ih-ih*((d[lineKey]||0)/maxLine)]);
  });
  s+=`<polyline points="${pts.map(p=>p.join(',')).join(' ')}" fill="none" stroke="#2563eb" stroke-width="2.5"/>`;
  pts.forEach(p=>{s+=`<circle cx="${p[0]}" cy="${p[1]}" r="3.5" fill="#2563eb"/>`;});
  s+=`<text x="${pad.l}" y="14" fill="#6b7280" font-size="11">■ 花费　— ${lineLabel}</text>`;
  svg.innerHTML=s;
}

/* ---------- 视图1：东南亚总览 ---------- */
function renderSea(){
  const c=D.combined;
  if(c.totals){
    renderKpis(c.totals,c.totals_prev,'sea-kpis');
    const hasConv=c.totals.conversions>0||c.totals.conv_value>0;
    document.getElementById('sea-note').textContent = hasConv
      ? '口径：互动含 Meta 互动数据；TikTok 不提供互动指标。'
      : '口径：当前账户无购买转化记录；互动仅 Meta 有（TikTok 接口不提供）。';
  }
  document.getElementById('sea-hint').textContent = `${mi.platforms.length} 平台 · ${D.countries.length} 国家`;
  // 分平台表
  const rows=[];
  mi.platforms.forEach(p=>{
    const pv=D.platforms[p], t=pv.totals;
    rows.push([pv.label,t]);
  });
  if(c.totals) rows.push(['合计',c.totals]);
  document.getElementById('platform-body').innerHTML=rows.map(([name,t],i)=>{
    const cls=i===rows.length-1?'tfoot':'';
    return `<tr class="${cls}"><td>${name}</td><td>${fmtMoney(t.spend)}</td><td>${fmtInt(t.impressions)}</td>`+
      `<td>${fmtInt(t.clicks)}</td><td>${fmtInt(t.video_views)}</td><td>${fmtInt(t.engagements)}</td>`+
      `<td>${fmtInt(t.conversions)}</td><td>${fmtMoney(t.cpm)}</td><td>${fmtMoney(t.cpc)}</td>`+
      `<td>${fmtPct(t.ctr)}</td><td>${SYM+Number(t.cpv||0).toFixed(4)}</td></tr>`;
  }).join('');
  // 趋势：优先用 combined 的逐日（这里用 meta+tiktok 的 daily_trend 相加）
  renderTrend(combinedTrend(), '东南亚整体', 'sea-trend', null);
}
function combinedTrend(){
  const ps=mi.platforms.map(p=>D.platforms[p].daily_trend);
  if(!ps.length) return [];
  const map={};
  ps.forEach(arr=>arr.forEach(d=>{
    const x=map[d.date]||(map[d.date]={date:d.date,spend:0,impressions:0,clicks:0,conversions:0,ctr_num:0});
    ['spend','impressions','clicks','conversions'].forEach(k=>x[k]+=d[k]||0);
  }));
  return Object.values(map).sort((a,b)=>a.date.localeCompare(b.date)).map(x=>({
    date:x.date,spend:x.spend,impressions:x.impressions,clicks:x.clicks,
    conversions:x.conversions,ctr:x.impressions?(x.clicks/x.impressions*100):0
  }));
}

/* ---------- 明细表（沿用三级下钻） ---------- */
function rowHtml(name, sm, prev, opt){
  opt=opt||{};
  const pad=opt.pad||0, caret=opt.caret||'', cls=opt.cls||'row';
  const hasConv=(D.combined.totals && D.combined.totals.conversions>0);
  const cells=[
    `<td style="padding-left:${12+pad}px"><div class="name-cell">${caret}<span>${name}</span>${opt.tag?`<span class="pill">${opt.tag}</span>`:''}</div></td>`,
    `<td>${fmtMoney(sm.spend)}</td>`,`<td>${fmtInt(sm.impressions)}</td>`,`<td>${fmtInt(sm.reach)}</td>`,
    `<td>${fmtInt(sm.clicks)}</td>`,`<td>${fmtInt(sm.link_clicks||0)}</td>`,
    `<td>${fmtInt(sm.video_views||0)}</td>`,`<td>${fmtInt(sm.engagements||0)}</td>`,
    `<td>${fmtInt(sm.conversations||0)}</td>`,
    `<td>${fmtPct(sm.ctr)}</td>`,`<td>${fmtMoney(sm.cpc)}</td>`,`<td>${fmtMoney(sm.cpm)}</td>`,
    `<td>${fmtInt(sm.conversions)}</td>`,
    `<td>${hasConv?fmtNum(sm.roas)+'x':'-'}${prev&&hasConv?deltaCell(sm.roas,prev.roas):''}</td>`
  ];
  return `<tr class="${cls}" ${opt.attr||''}>${cells.join('')}</tr>`;
}
function renderDetail(){
  const allAccounts=[], giOf=new Map();
  mi.platforms.forEach(p=>D.platforms[p].accounts.forEach(a=>{
    giOf.set(a,allAccounts.length); allAccounts.push(a);
  }));
  // 按国家分组，组顺序沿用「分国家」页的国家排序
  const groups={};
  allAccounts.forEach(a=>{
    const cn=a.country||'未分类';
    if(!groups[cn]) groups[cn]={name:cn,accounts:[],spend:0};
    groups[cn].accounts.push(a);
    groups[cn].spend+=(a.summary&&a.summary.spend)||0;
  });
  const order=D.countries.map(c=>c.name);
  const names=Object.keys(groups).sort((x,y)=>{
    const ix=order.indexOf(x), iy=order.indexOf(y);
    if(ix>=0&&iy>=0) return ix-iy;
    if(ix>=0) return -1;
    if(iy>=0) return 1;
    return groups[y].spend-groups[x].spend;
  });
  const tbody=document.getElementById('tbody');
  tbody.innerHTML='';
  names.forEach((cn,ci)=>{
    const g=groups[cn];
    tbody.insertAdjacentHTML('beforeend',
      `<tr class="countryrow"><td colspan="14"><span class="caret open" data-toggle="country-${ci}">▼</span> <b>${cn}</b><span class="pill">${g.accounts.length} 个账户 · ${fmtMoney(g.spend)}</span></td></tr>`);
    g.accounts.sort((a,b)=>((b.summary&&b.summary.spend)||0)-((a.summary&&a.summary.spend)||0)).forEach(a=>{
      const gi=giOf.get(a), tag=a.platform||(mi.platforms.find(p=>D.platforms[p].accounts.includes(a))||'meta');
      tbody.insertAdjacentHTML('beforeend', rowHtml(a.name,a.summary,a.prev_summary,
        {caret:`<span class="caret" data-toggle="acc-${gi}">▶</span>`,tag:tag,
         attr:`data-acc="${gi}" data-cc-group="${ci}"`}));
      (a.campaigns||[]).forEach((c,cj)=>{
        tbody.insertAdjacentHTML('beforeend', rowHtml(c.name,c.summary,c.prev_summary,
          {pad:22,cls:'subrow',caret:`<span class="caret" data-toggle="cmp-${gi}-${cj}">▶</span>`,
           attr:`data-acc-child="${gi}" data-cmp="${gi}-${cj}" data-cc-group="${ci}" data-init-hidden="1" style="display:none"`}));
        (c.ads||[]).forEach(ad=>{
          tbody.insertAdjacentHTML('beforeend', rowHtml(ad.name,ad.summary,null,
            {pad:44,cls:'adrow',attr:`data-cmp-child="${gi}-${cj}" data-cc-group="${ci}" data-init-hidden="1" style="display:none"`}));
        });
      });
    });
  });
  if(D.combined.totals) document.getElementById('tfoot').innerHTML=rowHtml('合计',D.combined.totals,null,{tag:allAccounts.length+' 个账户'});
  tbody.onclick=e=>{
    const tog=e.target.closest('[data-toggle]');
    if(!tog) return;
    const key=tog.dataset.toggle, open=tog.classList.toggle('open');
    tog.textContent=open?'▼':'▶';
    if(key.startsWith('acc-')){
      const ai=key.split('-')[1];
      tbody.querySelectorAll(`[data-acc-child="${ai}"]`).forEach(r=>r.style.display=open?'':'none');
      if(!open) tbody.querySelectorAll(`[data-cmp^="${ai}-"]`).forEach(r=>{
        if(r.hasAttribute('data-acc-child')){r.style.display='none';const c=r.querySelector('[data-toggle]');if(c){c.classList.remove('open');c.textContent='▶';}}
      });
    } else if(key.startsWith('cmp-')){
      const cid=key.replace('cmp-','');
      tbody.querySelectorAll(`[data-cmp-child="${cid}"]`).forEach(r=>r.style.display=open?'':'none');
    } else if(key.startsWith('country-')){
      const ci=key.split('-')[1];
      tbody.querySelectorAll(`[data-cc-group="${ci}"]`).forEach(r=>{
        r.style.display=open ? (r.getAttribute('data-init-hidden')?'none':'') : 'none';
      });
    }
  };
}

/* ---------- 视图2：分国家 ---------- */
function renderCountryChips(){
  const cs=D.countries;
  if(!activeCountry && cs.length){
    // 默认选花费最高的国家
    activeCountry=cs.reduce((a,b)=>(b.totals.spend||0)>(a.totals.spend||0)?b:a,cs[0]).name;
  }
  document.getElementById('country-chips').innerHTML=cs.map(c=>
    `<div class="chip ${c.name===activeCountry?'active':''}" data-c="${c.name}">${c.name}<span class="cs">${fmtMoney(c.totals.spend)}</span></div>`).join('');
  document.querySelectorAll('#country-chips .chip').forEach(el=>el.addEventListener('click',()=>{
    activeCountry=el.dataset.c;renderCountryChips();renderCountry();
  }));
}
function renderCountry(){
  const co=D.countries.find(c=>c.name===activeCountry);
  if(!co) return;
  document.getElementById('country-title').innerHTML=`${co.name} · 昨日 <span class="hint">${co.account_count} 个账户</span>`;
  renderKpis(co.totals,co.totals_prev,'country-kpis',false,co.ytd_avg);
  const ytdNote = co.ytd_avg
    ? ' 成本与效率卡的「优于/差于年均」对比该国年初至今平均水平：绿色=优于、红色=差于（CPM/CPC/CPV 越低越好，CTR 越高越好），±5% 内视作接近；仅作参考，非 KPI 达成判断。'
    : '';
  document.getElementById('country-note').textContent = (co.totals.conversions>0
    ? '口径：互动含 Meta 互动数据。'
    : '口径：互动仅 Meta 有（TikTok 接口不提供）；当前无购买转化。') + ytdNote;
  // 分平台小卡
  const phtml=mi.platforms.filter(p=>co.platforms[p]).map(p=>{
    const t=co.platforms[p], label=({meta:'Meta',tiktok:'TikTok',google:'Google'})[p]||p;
    const cls=p;
    return `<div class="cmp-card"><h3><span class="pill ${cls}">${label}</span></h3>`+
      [['花费',fmtMoney(t.spend)],['曝光',fmtInt(t.impressions)],['点击',fmtInt(t.clicks)],
       ['观看',fmtInt(t.video_views)],['互动',fmtInt(t.engagements)],
       ['CPM',fmtMoney(t.cpm)],['CPC',fmtMoney(t.cpc)],['CTR',fmtPct(t.ctr)],['CPV',SYM+Number(t.cpv||0).toFixed(4)]]
      .map(([k,v])=>`<div class="cmp-row"><span class="k">${k}</span><span class="v">${v}</span></div>`).join('')+'</div>';
  }).join('');
  document.getElementById('country-platform').innerHTML=phtml||'<div class="empty">该国无数据</div>';
  // 趋势
  renderTrend(co.daily_trend,co.name,'country-trend','country-trend-title');
  // insight
  const ins=co.insights||[];
  document.getElementById('country-insight').innerHTML=ins.length
    ? '<ul>'+ins.map(x=>`<li>${x}</li>`).join('')+'</ul>' : '<div class="empty">暂无洞察</div>';
}

/* ---------- 视图3：年度 KPI（全渠道累计 vs 年度基准，高亮已达成） ---------- */
// 已达年度目标/挑战的判断（仅用于视觉高亮，不计算达成率）
function kpiHit(actual, it){
  const th=Number(it.threshold), tg=Number(it.target), ch=Number(it.challenge);
  if(it.direction==='lower'){
    if(actual<=ch) return {cls:'challenge', txt:'超挑战'};
    if(actual<=tg) return {cls:'target', txt:'达目标'};
    return null;
  }
  if(actual>=ch) return {cls:'challenge', txt:'超挑战'};
  if(actual>=tg) return {cls:'target', txt:'达目标'};
  return null;
}
function renderKpi(){
  const cfg=D.kpi_config||{};
  const items=cfg.items||[];
  const ac=cfg.all_channel||{};
  const act=ac.totals||{};
  document.getElementById('kpi-period').textContent=cfg.period||'';
  document.getElementById('kpi-actual-head').textContent='全渠道累计 · 截至 '+(ac.as_of||'-');
  let hitCount=0; const hitNames=[];
  document.getElementById('kpi-body').innerHTML=items.length?items.map(it=>{
    const u=it.unit||'';
    const dir=it.direction==='lower'?'越低越好':'越高越好';
    const prev=(it.prev!==undefined&&it.prev!==null)?it.prev:'-';
    let av=Number(act[it.metric]||0);
    if(it.divisor) av=av/it.divisor;
    const digits=(u==='%'||u==='亿次'||it.key==='cpm')?2:3;
    const f=v=>Number(v).toFixed(digits);
    const pstr=(prev==='-')?'-':f(prev)+u;
    const hit=kpiHit(av,it);
    if(hit){hitCount++; hitNames.push(it.name.replace(/^TECNO SEA数媒投放/,''));}
    const tdcls=hit?` class="hit${hit.cls==='challenge'?' challenge':''}"`:'';
    const tag=hit?`<span class="tag">${hit.txt}</span>`:'';
    return `<tr><td><b>${it.name}</b></td><td>${it.weight}%</td><td>${pstr}</td>`+
      `<td${tdcls}><b>${f(av)}${u}</b>${tag}</td><td>${f(it.threshold)}${u}</td><td><b>${f(it.target)}${u}</b></td><td>${f(it.challenge)}${u}</td>`+
      `<td>${u}</td><td>${dir}</td></tr>`;
  }).join(''):'<tr><td colspan="9" class="empty">无 KPI 配置</td></tr>';
  document.getElementById('kpi-achieved').innerHTML=
    `全渠道累计已达年度目标：<b>${hitCount} / ${items.length}</b> 项`+
    (hitNames.length?`（${hitNames.join('、')}）`:'')+
    `　<span style="font-size:11px;font-weight:400">绿色 = 达目标 · 紫色 = 超挑战</span>`;
  const wsum=items.reduce((s,it)=>s+Number(it.weight||0),0);
  document.getElementById('kpi-note').innerHTML=
    `· 高亮仅表示全渠道累计值已达年度目标（绿色）或超出挑战值（紫色），口径为 ${ac.source||'全渠道数据表'}，截至 ${ac.as_of||'-'}；KPI 为全年目标，不代表全年最终完成情况。<br>`+
    `· 指标权重合计 ${wsum}%；本页不计算达成率或加权评分。成本类指标（CPM/CPC）越低越好，判断方向相反。<br>`+
    `· 下方「平台年度累计（YTD）」为广告后台实际拉数，已含 Google；客户基准表截至 ${ac.as_of||'-'}，两者口径与时间窗不同，不直接比较。<br>`+
    `· 爆款视频量（播放 300 万+的视频条数）属社媒内容维度，广告后台无法提供单条视频播放明细，未纳入。`;
  const ytd=D.kpi_ytd||{};
  const yps=ytd.by_platform||{};
  document.getElementById('kpi-ytd-period').textContent=(ytd.since||'')+' ~ '+(ytd.last_date||'');
  const yNames={meta:'Meta',tiktok:'TikTok',google:'Google'};
  const yRows=['meta','tiktok','google'].filter(k=>yps[k]).map(k=>{
    const s=yps[k];
    return `<tr><td><b>${yNames[k]||k}</b></td><td>${fmtMoney(s.spend)}</td><td>${fmtInt(s.impressions)}</td>`+
      `<td>${fmtInt(s.clicks)}</td><td>${fmtPct(s.ctr)}</td><td>${fmtMoney(s.cpm)}</td>`+
      `<td>${SYM+fmtNum(s.cpc)}</td><td>${fmtInt(s.video_views)}</td><td>${fmtInt(s.conversions)}</td></tr>`;
  });
  document.getElementById('kpi-platform-body').innerHTML=yRows.length
    ? yRows.join('') : '<tr><td colspan="9" class="empty">无 YTD 数据</td></tr>';
}

renderSea();
renderDetail();
renderCountryChips();
renderCountry();
renderKpi();
</script>
</body>
</html>"""


if __name__ == "__main__":
    main()
