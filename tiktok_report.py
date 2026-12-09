#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TikTok Ads 数据拉取模块
========================
通过 TikTok Business API v1.3 的 report/integrated/get 同步报表接口，
拉取广告账户（advertiser）昨日基础数据，输出与 meta_report 相同的 summary 结构。

关键差异（与 Meta 不同，务必注意）：
  - 认证：Token 放 Access-Token 请求头，不是 Authorization: Bearer
  - 响应：HTTP 恒为 200，要看 body 里的 code == 0 才算成功
  - 报表：GET report/integrated/get/，report_type=BASIC，data_level=AUCTION_CAMPAIGN
  - 分页：data.list + page_info.total_page
  - 日期：按广告账户时区解析 start_date/end_date
"""

import ast
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta

from meta_report import (
    fnum, safe_div, zero_summary, normalize_ad_tiktok, add_summary,
    daterange, mock_summary_tiktok,
)

BASE = "https://business-api.tiktok.com/open_api/v1.3"

# 同步报表指标（BASIC 层级）
# 重要：名称字段（campaign_name/ad_name）在 TikTok v1.3 里属于 metrics，
#       放在 dimensions 会报 "campaign_name is not supported in dimensions"。
#       按层级由 _params 动态追加，不在全局列表里。
METRICS = [
    "spend", "impressions", "reach", "clicks", "ctr", "cpc", "cpm",
    "conversion", "conversion_value", "video_play_actions", "link_click", "engagement",
]
# 若某些指标在特定账户/层级不可用，脚本会自动去掉可选指标降级重试（见 tiktok_get 的 metrics 参数）
# 注意：TikTok BASIC 报表不支持 video_views/link_click/engagement/conversion_value，
#       视频观看请用 video_play_actions（实测有效），在此映射为统一的 video_views 字段。
OPTIONAL_METRICS = {"reach", "ctr", "cpc", "cpm", "conversion_value", "video_play_actions", "link_click", "engagement"}
CORE_METRICS = ["spend", "impressions", "clicks", "conversion"]



def _request_once(full_url, token, max_retries):
    """单次 HTTP 请求 + 限流退避，返回解析后的 payload。"""
    last_err = None
    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(
                full_url,
                headers={"Access-Token": token, "User-Agent": "meta-daily-report/2.0"},
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            raise RuntimeError("TikTok HTTP {}: {}".format(e.code, body[:200]))
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < max_retries - 1:
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError("TikTok 请求失败: {}".format(e))
    raise last_err or RuntimeError("TikTok 请求失败")


def _is_metric_error(payload):
    """判断错误是否与指标/维度字段不可用有关（可降级重试）。"""
    msg = str(payload.get("message", "")).lower()
    keywords = ("metric", "dimension", "field", "invalid", "not support", "unsupported", "parameter")
    return any(k in msg for k in keywords)


def _invalid_metric_names(payload):
    """从报错里精确解析出无效指标名，避免误删有效指标。

    报错形如：... Invalid metric fields: ['engagement', 'link_click', ...].
    需匹配真正紧跟方括号的那一段，避免误匹配前文 "invalid metric fields and ..."。
    """
    msg = str(payload.get("message", ""))
    names = []
    for m in re.finditer(r"[Ii]nvalid\s+(?:metric|field)s?[^\[\]]*?\[([^\]]*)\]", msg):
        for part in m.group(1).split(","):
            part = part.strip()
            if not part:
                continue
            try:
                name = ast.literal_eval(part)
            except (ValueError, SyntaxError):
                name = part.strip("'\" ")
            if isinstance(name, str):
                names.append(name)
    return names


def tiktok_get(path, params, token, max_retries=4):
    """带指标降级、错误码检查、限流退避、分页的 TikTok API GET。"""
    url = "{}/{}".format(BASE, path.lstrip("/"))
    all_rows = []
    page = 1
    total_page = 1

    # 指标降级：若某些可选指标报错，逐步剔除后重试
    metrics = json.loads(params.get("metrics", "[]"))
    while True:
        q = dict(params)
        q["metrics"] = json.dumps(metrics)
        q["page"] = page
        full_url = url + "?" + urllib.parse.urlencode(q)

        payload = _request_once(full_url, token, max_retries)
        code = payload.get("code")

        if code == 40100:  # 限流
            time.sleep(min(2 ** max_retries * 5, 30))
            continue
        if code != 0:
            if _is_metric_error(payload):
                # 优先精确删除报错点名的无效指标，避免误删 video_play_actions 这类有效指标
                bad = _invalid_metric_names(payload)
                bad = [b for b in bad if b in metrics]
                if bad:
                    metrics = [m for m in metrics if m not in bad]
                    continue
                # 兜底：报错没点名时再逐个剔除可选指标
                optional = [m for m in metrics if m in OPTIONAL_METRICS]
                if optional:
                    drop = optional[-1]
                    metrics = [m for m in metrics if m != drop]
                    continue
            raise RuntimeError("TikTok API code={} message={}".format(
                code, payload.get("message", "")))
        break

    while page <= total_page:
        q = dict(params)
        q["metrics"] = json.dumps(metrics)
        q["page"] = page
        full_url = url + "?" + urllib.parse.urlencode(q)
        payload = _request_once(full_url, token, max_retries)

        code = payload.get("code")
        if code != 0:
            if code == 40100:
                time.sleep(min(2 ** max_retries * 5, 30))
                continue
            raise RuntimeError("TikTok API code={} message={}".format(
                code, payload.get("message", "")))

        data = payload.get("data", {})
        all_rows.extend(data.get("list", []))
        page_info = data.get("page_info", {})
        total_page = int(page_info.get("total_page", 1)) or 1
        page += 1
        if page <= total_page:
            time.sleep(0.2)

    return all_rows


def fetch_tiktok(config, report_date, errors):
    """拉取所有 TikTok 账户数据，输出与 Meta fetch_all 相同结构。"""
    tk = config.get("tiktok", {})
    token = tk.get("access_token", "")
    version = tk.get("api_version", "v1.3")
    delay = tk.get("request_delay_seconds", 0.4)
    lookback = config.get("lookback_days", 7)
    dates = daterange(report_date, lookback)
    prev_date = (report_date - timedelta(days=1)).isoformat()
    report_str = report_date.isoformat()

    accounts_out = []
    trend_map = {d: zero_summary() for d in dates}

    for acct in tk.get("accounts", []):
        aid = str(acct["id"])
        aname = acct.get("name", aid)
        acct_obj = {
            "id": aid, "name": aname, "country": acct.get("country", "未分类"),
            "campaigns": [],
            "summary": zero_summary(), "prev_summary": zero_summary(),
            "platform": "tiktok", "daily": [],
        }

        # --- 账户层级：近 N 天逐日（用 AUCTION_CAMPAIGN 拉全部 campaign 后按日期汇总）---
        try:
            rows = tiktok_get(
                "report/integrated/get/",
                _params(aid, dates[0], report_str, "AUCTION_CAMPAIGN", ["campaign_id", "stat_time_day"]),
                token,
            )
            by_date = {}
            for r in rows:
                d = r.get("dimensions", {}).get("stat_time_day")
                # TikTok 返回 "2026-11-25 00:00:00"，需截取日期部分才能与 dates 匹配
                if d:
                    d = str(d)[:10]
                by_date.setdefault(d, []).append(r)
            for d in dates:
                s = _normalize_rows(by_date.get(d, []))
                for k in ("spend", "impressions", "clicks", "conversions", "conv_value",
                          "link_clicks", "video_views", "engagements"):
                    trend_map[d][k] += s[k]
                # 保留账户级逐日数据，供"分国家"维度聚合 7 日趋势
                acct_obj["daily"].append({"date": d, **s})
                if d == report_str:
                    acct_obj["summary"] = s
                if d == prev_date:
                    acct_obj["prev_summary"] = s
        except Exception as e:  # noqa: BLE001
            errors.append("[TikTok] 账户 {} 逐日拉取失败: {}".format(aname, e))
        time.sleep(delay)

        # --- 广告系列层级：近 2 天 ---
        camp_rows = []
        try:
            camp_rows = tiktok_get(
                "report/integrated/get/",
                _params(aid, prev_date, report_str, "AUCTION_CAMPAIGN", ["campaign_id", "stat_time_day"]),
                token,
            )
        except Exception as e:  # noqa: BLE001
            errors.append("[TikTok] 账户 {} 广告系列拉取失败: {}".format(aname, e))
        time.sleep(delay)

        camps = {}
        for r in camp_rows:
            dim = r.get("dimensions", {})
            met = r.get("metrics", {})
            cid = str(dim.get("campaign_id", "unknown"))
            d = dim.get("stat_time_day")
            if d:
                d = str(d)[:10]  # 去掉时间部分，与 report_str 匹配
            c = camps.setdefault(cid, {
                "id": cid,
                "name": met.get("campaign_name") or "未命名广告系列",
                "_cur": [], "_prev": [], "ads": {},
            })
            (c["_cur"] if d == report_str else c["_prev"]).append(r)

        # --- 广告层级：昨日 ---
        ad_rows = []
        try:
            ad_rows = tiktok_get(
                "report/integrated/get/",
                _params(aid, report_str, report_str, "AUCTION_AD", ["ad_id", "stat_time_day"]),
                token,
            )
        except Exception as e:  # noqa: BLE001
            errors.append("[TikTok] 账户 {} 广告拉取失败: {}".format(aname, e))
        for r in ad_rows:
            dim = r.get("dimensions", {})
            met = r.get("metrics", {})
            cid = str(dim.get("campaign_id", "unknown"))
            c = camps.setdefault(cid, {
                "id": cid, "name": "未命名广告系列", "_cur": [], "_prev": [], "ads": {},
            })
            if c["name"] == "未命名广告系列" and met.get("campaign_name"):
                c["name"] = met["campaign_name"]
            adid = str(dim.get("ad_id", "unknown"))
            c["ads"].setdefault(adid, {
                "id": adid, "name": met.get("ad_name") or "未命名广告", "rows": [],
            })["rows"].append(r)

        for c in camps.values():
            c["summary"] = _normalize_rows(c.pop("_cur"))
            c["prev_summary"] = _normalize_rows(c.pop("_prev"))
            ads = []
            for ad in c.pop("ads").values():
                ad["summary"] = _normalize_rows(ad.pop("rows"))
                ads.append(ad)
            c["ads"] = ads
            acct_obj["campaigns"].append(c)
        accounts_out.append(acct_obj)

    trend = []
    for d in dates:
        s = trend_map[d]
        s["ctr"] = safe_div(s["clicks"], s["impressions"]) * 100
        s["cpc"] = safe_div(s["spend"], s["clicks"])
        s["cpm"] = safe_div(s["spend"], s["impressions"]) * 1000
        s["roas"] = safe_div(s["conv_value"], s["spend"])
        s["cpa"] = safe_div(s["spend"], s["conversions"])
        trend.append({"date": d, **s})

    totals = zero_summary()
    totals_prev = zero_summary()
    for a in accounts_out:
        for k in ("spend", "impressions", "reach", "clicks", "purchases", "leads", "conv_value",
                  "link_clicks", "video_views", "engagements", "conversations", "conversions"):
            totals[k] += a["summary"][k]
            totals_prev[k] += a["prev_summary"][k]
    for s in (totals, totals_prev):
        s["ctr"] = safe_div(s["clicks"], s["impressions"]) * 100
        s["cpc"] = safe_div(s["spend"], s["clicks"])
        s["cpm"] = safe_div(s["spend"], s["impressions"]) * 1000
        s["roas"] = safe_div(s["conv_value"], s["spend"])
        s["cpa"] = safe_div(s["spend"], s["conversions"])

    return {
        "accounts": accounts_out,
        "totals": totals,
        "totals_prev": totals_prev,
        "daily_trend": trend,
    }


def _params(advertiser_id, start, end, data_level, dimensions):
    # 名称字段属于 metrics（实测 v1.3：放 dimensions 会报 not supported）
    dims = list(dimensions)
    metrics = list(METRICS)
    name_metrics = {
        "AUCTION_CAMPAIGN": "campaign_name",
        "AUCTION_ADGROUP": "adgroup_name",
        "AUCTION_AD": "ad_name",
    }
    nm = name_metrics.get(data_level)
    if nm and nm not in metrics:
        metrics.append(nm)
    # 注意：AUCTION_AD 层级不接受 campaign_id 作为 dimension（API 报 do not match）
    #       ad 数据无法直接归属系列，会归到"未命名广告系列"下，指标本身不受影响
    return {
        "advertiser_id": str(advertiser_id),
        "report_type": "BASIC",
        "data_level": data_level,
        "dimensions": json.dumps(dims),
        "metrics": json.dumps(metrics),
        "start_date": start,
        "end_date": end,
        "page_size": 1000,
    }


def _normalize_rows(rows):
    """把 TikTok 报表行归一化为统一 summary 结构。"""
    s = zero_summary()
    for r in rows:
        m = r.get("metrics", {})
        s["spend"] += fnum(m.get("spend"))
        s["impressions"] += fnum(m.get("impressions"))
        s["clicks"] += fnum(m.get("clicks"))
        s["reach"] += fnum(m.get("reach"))
        conv = fnum(m.get("conversion"))
        s["purchases"] += conv
        s["conversions"] += conv
        s["conv_value"] += fnum(m.get("conversion_value"))
        # TikTok BASIC 报表无 video_views 指标，用 video_play_actions（视频播放次数）作为观看数
        s["video_views"] += fnum(m.get("video_play_actions") or m.get("video_views"))
        # TikTok BASIC 报表不支持 link_click / engagement，通常为 0（互动口径仅 Meta 有）
        s["link_clicks"] += fnum(m.get("link_click"))
        s["engagements"] += fnum(m.get("engagement"))
    s["ctr"] = safe_div(s["clicks"], s["impressions"]) * 100
    s["cpc"] = safe_div(s["spend"], s["clicks"])
    s["cpm"] = safe_div(s["spend"], s["impressions"]) * 1000
    s["roas"] = safe_div(s["conv_value"], s["spend"])
    s["cpa"] = safe_div(s["spend"], s["conversions"])
    return s


def build_tiktok_mock(config, report_date):
    """模拟数据，结构与 fetch_tiktok 一致。"""
    tk = config.get("tiktok", {})
    lookback = config.get("lookback_days", 7)
    dates = daterange(report_date, lookback)
    prev_date = (report_date - timedelta(days=1)).isoformat()
    report_str = report_date.isoformat()
    accounts_out = []
    trend_map = {d: zero_summary() for d in dates}

    for i, acct in enumerate(tk.get("accounts", [])):
        aid = str(acct["id"])
        aname = acct.get("name", aid)
        scale = 0.8 + (i % 4) * 0.4
        obj = {
            "id": aid, "name": aname, "campaigns": [],
            "summary": zero_summary(), "prev_summary": zero_summary(),
            "platform": "tiktok",
        }
        for d in dates:
            s = mock_summary_tiktok(scale)
            add_summary(trend_map[d], s)
            if d == report_str:
                obj["summary"] = s
            if d == prev_date:
                obj["prev_summary"] = s
        for ci in range(3):
            c = {
                "id": "tt_cmp_{}_{}".format(i, ci),
                "name": ["短视频带货", "直播引流", "品牌曝光"][ci],
                "summary": mock_summary_tiktok(scale * 0.4),
                "prev_summary": mock_summary_tiktok(scale * 0.38),
                "ads": [],
            }
            for ai in range(3):
                c["ads"].append({
                    "id": "tt_ad_{}_{}_{}".format(i, ci, ai),
                    "name": "素材 {} - {}".format(ci + 1, ["甲", "乙", "丙"][ai]),
                    "summary": mock_summary_tiktok(scale * 0.13),
                })
            agg = zero_summary()
            for ad in c["ads"]:
                add_summary(agg, ad["summary"])
            c["summary"] = agg
            obj["campaigns"].append(c)
        accounts_out.append(obj)

    trend = []
    for d in dates:
        s = trend_map[d]
        s["ctr"] = safe_div(s["clicks"], s["impressions"]) * 100
        s["cpc"] = safe_div(s["spend"], s["clicks"])
        s["cpm"] = safe_div(s["spend"], s["impressions"]) * 1000
        s["roas"] = safe_div(s["conv_value"], s["spend"])
        s["cpa"] = safe_div(s["spend"], s["conversions"])
        trend.append({"date": d, **s})

    totals = zero_summary()
    totals_prev = zero_summary()
    for a in accounts_out:
        add_summary(totals, a["summary"])
        add_summary(totals_prev, a["prev_summary"])
    for s in (totals, totals_prev):
        s["ctr"] = safe_div(s["clicks"], s["impressions"]) * 100
        s["cpc"] = safe_div(s["spend"], s["clicks"])
        s["cpm"] = safe_div(s["spend"], s["impressions"]) * 1000
        s["roas"] = safe_div(s["conv_value"], s["spend"])
        s["cpa"] = safe_div(s["spend"], s["conversions"])

    return {
        "accounts": accounts_out,
        "totals": totals,
        "totals_prev": totals_prev,
        "daily_trend": trend,
    }
