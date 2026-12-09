#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Meta Ads 每日日报生成器
========================
从 Meta Marketing API (Graph API v27+) 拉取指定广告账户的广告基础数据，
按「账户汇总 + 广告系列 / 广告下钻」结构生成 JSON 数据，并渲染成单文件 HTML 看板。

特性：
  - 零第三方依赖（仅用 Python 标准库），无需 pip install
  - 支持 --mode mock 用模拟数据跑通全流程
  - 自动分页、限流退避重试、错误收集不中断整体
  - 日期按配置时区计算，默认统计「昨日」

用法：
  python meta_report.py --mode mock
  python meta_report.py --mode real --config config.json
  python meta_report.py --mode real --date 2026-11-24
"""

import argparse
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------------------
# 指标定义
# ---------------------------------------------------------------------------
PURCHASE_TYPES = {
    "purchase", "omni_purchase", "offsite_conversion.fb_pixel_purchase",
    "offsite_conversion.fb_pixel_purchase_int", "omni_shopping_purchase",
}
LEAD_TYPES = {
    "lead", "omni_lead", "offsite_conversion.fb_pixel_lead",
    "complete_registration", "submit_application", "contact",
}
LINK_CLICK_TYPES = {"link_click"}
VIDEO_VIEW_TYPES = {"video_view"}
ENGAGEMENT_TYPES = {"post_engagement", "page_engagement"}
CONVERSATION_TYPES = {
    "onsite_conversion.messaging_conversation_started_7d",
    "onsite_conversion.messaging_first_reply",
    "onsite_conversion.total_messaging_connection",
}

FIELDS = (
    "account_id,account_name,campaign_id,campaign_name,"
    "adset_id,adset_name,ad_id,ad_name,"
    "spend,impressions,reach,clicks,ctr,cpc,cpm,actions,action_values"
)


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def local_today(offset_hours):
    tz = timezone(timedelta(hours=offset_hours))
    return datetime.now(tz).date()


def daterange(end_date, days):
    """返回 [end_date-days+1, ..., end_date] 的日期字符串列表。"""
    return [(end_date - timedelta(days=i)).isoformat() for i in reversed(range(days))]


def fnum(value):
    """安全转 float。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def safe_div(a, b):
    return a / b if b else 0.0


def extract_actions(raw):
    """从 actions / action_values 列表中抽取各类事件数。"""
    out = {
        "purchases": 0.0, "leads": 0.0, "conv_value": 0.0,
        "link_clicks": 0.0, "video_views": 0.0,
        "engagements": 0.0, "conversations": 0.0,
    }
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        atype = str(item.get("action_type", ""))
        val = fnum(item.get("value"))
        if atype in PURCHASE_TYPES:
            out["purchases"] += val
        if atype in LEAD_TYPES:
            out["leads"] += val
        if atype in LINK_CLICK_TYPES:
            out["link_clicks"] += val
        if atype in VIDEO_VIEW_TYPES:
            out["video_views"] += val
        if atype in ENGAGEMENT_TYPES:
            out["engagements"] += val
        if atype in CONVERSATION_TYPES:
            out["conversations"] += val
    return out


def normalize(raw_rows):
    """把同一层级的若干 API 行合并成一个 summary 指标字典。"""
    s = {
        "spend": 0.0, "impressions": 0.0, "reach": 0.0, "clicks": 0.0,
        "purchases": 0.0, "leads": 0.0, "conv_value": 0.0,
        "link_clicks": 0.0, "video_views": 0.0,
        "engagements": 0.0, "conversations": 0.0,
    }
    for row in raw_rows:
        s["spend"] += fnum(row.get("spend"))
        s["impressions"] += fnum(row.get("impressions"))
        s["reach"] += fnum(row.get("reach"))
        s["clicks"] += fnum(row.get("clicks"))
        a = extract_actions(row.get("actions"))
        av = extract_actions(row.get("action_values"))
        for k in ("purchases", "leads", "link_clicks", "video_views", "engagements", "conversations"):
            s[k] += a[k]
        # 购买金额只从 action_values 取（actions 中的同名 value 是次数，非金额）
        s["conv_value"] += av["purchases"] if av["purchases"] else 0.0
    s["conversions"] = s["purchases"] + s["leads"]
    s["ctr"] = safe_div(s["clicks"], s["impressions"]) * 100
    s["cpc"] = safe_div(s["spend"], s["clicks"])
    s["cpm"] = safe_div(s["spend"], s["impressions"]) * 1000
    s["roas"] = safe_div(s["conv_value"], s["spend"])
    s["cpa"] = safe_div(s["spend"], s["conversions"])
    return s


def zero_summary():
    return normalize([])


def normalize_ad_tiktok(rows):
    """TikTok 模块用的别名，保持接口统一（当前未直接调用，预留）。"""
    return normalize(rows)


def mock_summary_tiktok(scale):
    """TikTok 模拟数据：结构与 mock_summary 一致，数值分布略有差异。"""
    import random as _rnd
    rnd = _rnd.Random()
    imps = int(scale * rnd.uniform(50000, 300000))
    clicks = int(imps * rnd.uniform(0.006, 0.025))
    spend = round(clicks * rnd.uniform(0.15, 1.2), 2)
    reach = int(imps * rnd.uniform(0.5, 0.85))
    purchases = int(clicks * rnd.uniform(0.005, 0.05))
    leads = int(clicks * rnd.uniform(0.01, 0.08))
    conv_value = round(purchases * rnd.uniform(15, 90), 2)
    s = {
        "spend": spend, "impressions": imps, "reach": reach, "clicks": clicks,
        "purchases": purchases, "leads": leads, "conv_value": conv_value,
        "link_clicks": int(clicks * rnd.uniform(0.4, 0.8)),
        "video_views": int(imps * rnd.uniform(0.1, 0.4)),
        "engagements": int(imps * rnd.uniform(0.02, 0.12)),
        "conversations": int(clicks * rnd.uniform(0.005, 0.03)),
        "conversions": purchases + leads,
    }
    s["ctr"] = safe_div(clicks, imps) * 100
    s["cpc"] = safe_div(spend, clicks)
    s["cpm"] = safe_div(spend, imps) * 1000
    s["roas"] = safe_div(conv_value, spend)
    s["cpa"] = safe_div(spend, s["conversions"])
    return s


# ---------------------------------------------------------------------------
# 真实 API 拉取
# ---------------------------------------------------------------------------
def graph_get(path, params, token, version, max_retries=4):
    """带分页与限流退避的 Graph API GET，返回所有 data 行。"""
    all_rows = []
    url = "https://graph.facebook.com/{}/{}".format(version, path.lstrip("/"))
    query = dict(params)
    query["access_token"] = token
    after = None

    while True:
        q = dict(query)
        if after:
            q["after"] = after
        full_url = url + "?" + urllib.parse.urlencode(q)
        last_err = None
        for attempt in range(max_retries):
            try:
                req = urllib.request.Request(full_url, headers={"User-Agent": "meta-daily-report/1.0"})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")
                try:
                    err = json.loads(body).get("error", {})
                except Exception:
                    err = {}
                code = err.get("code")
                # 限流类错误退避重试；其它错误直接抛出由上层收集
                if code in (4, 17, 32, 613) and attempt < max_retries - 1:
                    wait = min(2 ** attempt * 2, 20)
                    time.sleep(wait)
                    last_err = RuntimeError("限流，重试 {}/{}".format(attempt + 1, max_retries))
                    continue
                raise RuntimeError("Meta API 错误 {}: {} ({})".format(e.code, err.get("message", body)[:200], code))
            except Exception as e:  # noqa: BLE001
                last_err = e
                if attempt < max_retries - 1:
                    time.sleep(2 ** attempt)
                    continue
                raise RuntimeError("请求失败: {}".format(e))
        else:
            raise last_err or RuntimeError("请求失败")

        all_rows.extend(payload.get("data", []))
        paging = payload.get("paging", {})
        cursors = paging.get("cursors", {})
        nxt = paging.get("next")
        if nxt and cursors.get("after"):
            after = cursors["after"]
            time.sleep(0.2)
        else:
            break
    return all_rows


def fetch_all(config, report_date, errors):
    """拉取全部账户三个层级的数据。"""
    token = config["access_token"]
    version = config.get("api_version", "v27.0")
    delay = config.get("request_delay_seconds", 0.4)
    lookback = config.get("lookback_days", 7)
    dates = daterange(report_date, lookback)
    prev_date = (report_date - timedelta(days=1)).isoformat()
    report_str = report_date.isoformat()

    accounts_out = []
    daily_trend_map = {d: zero_summary() for d in dates}

    for acct in config["accounts"]:
        aid = acct["id"]
        aname = acct.get("name", aid)
        acct_obj = {
            "id": aid, "name": aname, "country": acct.get("country", "未分类"),
            "campaigns": [], "summary": None, "prev_summary": None, "daily": [],
        }

        # --- 账户层级：近 N 天逐日（趋势 + 昨日 + 前日对比）---
        try:
            rows = graph_get(
                "{}/insights".format(aid),
                {
                    "level": "account",
                    "fields": FIELDS,
                    "time_range": json.dumps({"since": dates[0], "until": report_str}),
                    "time_increment": 1,
                    "limit": 500,
                },
                token, version,
            )
            by_date = {}
            for r in rows:
                by_date.setdefault(r.get("date_start"), []).append(r)
            for d in dates:
                s = normalize(by_date.get(d, []))
                if d in daily_trend_map:
                    for k in ("spend", "impressions", "reach", "clicks", "conversions", "conv_value",
                              "link_clicks", "video_views", "engagements", "conversations"):
                        daily_trend_map[d][k] += s[k]
                # 保留账户级逐日数据，供"分国家"维度聚合 7 日趋势
                acct_obj["daily"].append({"date": d, **s})
                if d == report_str:
                    acct_obj["summary"] = s
                if d == prev_date:
                    acct_obj["prev_summary"] = s
            if acct_obj["summary"] is None:
                acct_obj["summary"] = zero_summary()
            if acct_obj["prev_summary"] is None:
                acct_obj["prev_summary"] = zero_summary()
        except Exception as e:  # noqa: BLE001
            errors.append("账户 {} 层级拉取失败: {}".format(aname, e))
            acct_obj["summary"] = zero_summary()
            acct_obj["prev_summary"] = zero_summary()
        time.sleep(delay)

        # --- 广告系列层级：近 2 天（昨日 + 前日）---
        camp_rows = []
        try:
            camp_rows = graph_get(
                "{}/insights".format(aid),
                {
                    "level": "campaign",
                    "fields": FIELDS,
                    "time_range": json.dumps({"since": prev_date, "until": report_str}),
                    "time_increment": 1,
                    "limit": 500,
                },
                token, version,
            )
        except Exception as e:  # noqa: BLE001
            errors.append("账户 {} 广告系列拉取失败: {}".format(aname, e))
        time.sleep(delay)

        camps = {}
        for r in camp_rows:
            cid = r.get("campaign_id", "unknown")
            c = camps.setdefault(cid, {
                "id": cid,
                "name": r.get("campaign_name", "未命名广告系列"),
                "_cur": [], "_prev": [], "ads": {},
            })
            (c["_cur"] if r.get("date_start") == report_str else c["_prev"]).append(r)

        # --- 广告层级：昨日 ---
        ad_rows = []
        try:
            ad_rows = graph_get(
                "{}/insights".format(aid),
                {
                    "level": "ad",
                    "fields": FIELDS,
                    "time_range": json.dumps({"since": report_str, "until": report_str}),
                    "limit": 500,
                },
                token, version,
            )
        except Exception as e:  # noqa: BLE001
            errors.append("账户 {} 广告拉取失败: {}".format(aname, e))
        for r in ad_rows:
            cid = r.get("campaign_id", "unknown")
            c = camps.setdefault(cid, {
                "id": cid,
                "name": r.get("campaign_name", "未命名广告系列"),
                "_cur": [], "_prev": [], "ads": {},
            })
            adid = r.get("ad_id", "unknown")
            c["ads"].setdefault(adid, {
                "id": adid, "name": r.get("ad_name", "未命名广告"), "rows": [],
            })["rows"].append(r)
        time.sleep(delay)

        for c in camps.values():
            c["summary"] = normalize(c.pop("_cur"))
            c["prev_summary"] = normalize(c.pop("_prev"))
            c_ads = []
            for ad in c.pop("ads").values():
                ad["summary"] = normalize(ad.pop("rows"))
                c_ads.append(ad)
            c["ads"] = c_ads
            acct_obj["campaigns"].append(c)
        accounts_out.append(acct_obj)

    trend = []
    for d in dates:
        s = daily_trend_map[d]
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
        "meta": {
            "report_date": report_str,
            "generated_at": datetime.now(timezone(timedelta(hours=config.get("timezone_offset_hours", 8)))).strftime("%Y-%m-%d %H:%M:%S"),
            "api_version": version,
            "lookback_days": lookback,
            "currency_symbol": config.get("currency_symbol", "$"),
            "mode": "real",
            "account_count": len(accounts_out),
        },
        "totals": totals,
        "totals_prev": totals_prev,
        "daily_trend": trend,
        "accounts": accounts_out,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# 模拟数据
# ---------------------------------------------------------------------------
def mock_summary(scale):
    rnd = random.Random()
    imps = int(scale * rnd.uniform(8000, 60000))
    clicks = int(imps * rnd.uniform(0.008, 0.035))
    spend = round(clicks * rnd.uniform(0.25, 1.8), 2)
    reach = int(imps * rnd.uniform(0.6, 0.9))
    purchases = int(clicks * rnd.uniform(0.01, 0.09))
    leads = int(clicks * rnd.uniform(0.02, 0.15))
    conv_value = round(purchases * rnd.uniform(20, 120), 2)
    s = {
        "spend": spend, "impressions": imps, "reach": reach, "clicks": clicks,
        "purchases": purchases, "leads": leads, "conv_value": conv_value,
        "link_clicks": int(clicks * rnd.uniform(0.3, 0.7)),
        "video_views": int(imps * rnd.uniform(0.05, 0.3)),
        "engagements": int(imps * rnd.uniform(0.03, 0.15)),
        "conversations": int(clicks * rnd.uniform(0.01, 0.06)),
        "conversions": purchases + leads,
    }
    s["ctr"] = safe_div(clicks, imps) * 100
    s["cpc"] = safe_div(spend, clicks)
    s["cpm"] = safe_div(spend, imps) * 1000
    s["roas"] = safe_div(conv_value, spend)
    s["cpa"] = safe_div(spend, s["conversions"])
    return s


def add_summary(dst, src):
    for k in ("spend", "impressions", "reach", "clicks", "purchases", "leads", "conv_value",
              "link_clicks", "video_views", "engagements", "conversations", "conversions"):
        dst[k] += src[k]


def build_mock(config, report_date):
    random.seed(20261125)
    lookback = config.get("lookback_days", 7)
    dates = daterange(report_date, lookback)
    prev_date = (report_date - timedelta(days=1)).isoformat()
    trend_map = {d: zero_summary() for d in dates}
    accounts_out = []

    for i, acct in enumerate(config["accounts"]):
        scale = random.uniform(0.6, 1.8)
        acct_obj = {
            "id": acct["id"], "name": acct.get("name", acct["id"]),
            "campaigns": [], "summary": zero_summary(), "prev_summary": zero_summary(),
        }
        # 账户逐日
        for d in dates:
            s = mock_summary(scale)
            add_summary(trend_map[d], s)
            if d == report_date.isoformat():
                acct_obj["summary"] = s
            if d == prev_date:
                acct_obj["prev_summary"] = s
        # 广告系列 + 广告
        for ci in range(random.randint(2, 4)):
            c = {
                "id": "cmp_{}_{}".format(i, ci),
                "name": ["夏季大促", "新品推广", "再营销", "品牌曝光", "转化冲刺"][ci % 5],
                "summary": mock_summary(scale * 0.4),
                "prev_summary": mock_summary(scale * 0.38),
                "ads": [],
            }
            for ai in range(random.randint(2, 4)):
                c["ads"].append({
                    "id": "ad_{}_{}_{}".format(i, ci, ai),
                    "name": "素材 {} - {}".format(ci + 1, ["A", "B", "C", "D"][ai % 4]),
                    "summary": mock_summary(scale * 0.13),
                })
            # 让 campaign 汇总约等于其 ads 之和
            agg = zero_summary()
            for ad in c["ads"]:
                add_summary(agg, ad["summary"])
            c["summary"] = agg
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
        add_summary(totals, a["summary"])
        add_summary(totals_prev, a["prev_summary"])
    for s in (totals, totals_prev):
        s["ctr"] = safe_div(s["clicks"], s["impressions"]) * 100
        s["cpc"] = safe_div(s["spend"], s["clicks"])
        s["cpm"] = safe_div(s["spend"], s["impressions"]) * 1000
        s["roas"] = safe_div(s["conv_value"], s["spend"])
        s["cpa"] = safe_div(s["spend"], s["conversions"])

    return {
        "meta": {
            "report_date": report_date.isoformat(),
            "generated_at": datetime.now(timezone(timedelta(hours=config.get("timezone_offset_hours", 8)))).strftime("%Y-%m-%d %H:%M:%S"),
            "api_version": config.get("api_version", "v27.0"),
            "lookback_days": lookback,
            "currency_symbol": config.get("currency_symbol", "$"),
            "mode": "mock",
            "account_count": len(accounts_out),
        },
        "totals": totals, "totals_prev": totals_prev,
        "daily_trend": trend, "accounts": accounts_out, "errors": [],
    }


# ---------------------------------------------------------------------------
# HTML 渲染
# ---------------------------------------------------------------------------
def render_html(data):
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    html = HTML_TEMPLATE.replace("__DATA__", payload)
    return html


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Meta 广告日报 · __TITLE_DATE__</title>
<style>
  :root{
    --bg:#f5f7fa; --panel:#ffffff; --text:#1f2937; --muted:#6b7280;
    --border:#e5e7eb; --accent:#2563eb; --accent-soft:#eff6ff;
    --up:#dc2626; --down:#16a34a; --shadow:0 1px 3px rgba(16,24,40,.08);
  }
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;font-size:14px;line-height:1.5;padding:28px 20px 60px}
  .wrap{max-width:1280px;margin:0 auto}
  header{display:flex;justify-content:space-between;align-items:flex-end;flex-wrap:wrap;gap:12px;margin-bottom:22px}
  h1{font-size:24px;font-weight:700;letter-spacing:-.3px}
  h1 .dot{color:var(--accent)}
  .sub{color:var(--muted);font-size:13px;margin-top:4px}
  .badge{display:inline-block;padding:3px 10px;border-radius:999px;background:var(--accent-soft);color:var(--accent);font-size:12px;font-weight:600}
  .badge.mock{background:#fef3c7;color:#b45309}
  .kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:14px;margin-bottom:22px}
  .kpi{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:16px 18px;box-shadow:var(--shadow)}
  .kpi .label{color:var(--muted);font-size:12px;font-weight:500}
  .kpi .value{font-size:25px;font-weight:700;margin:8px 0 4px;letter-spacing:-.5px}
  .kpi .delta{font-size:12px;font-weight:600}
  .up{color:var(--up)} .down{color:var(--down)} .flat{color:var(--muted)}
  .panel{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:20px;box-shadow:var(--shadow);margin-bottom:22px}
  .panel h2{font-size:16px;font-weight:700;margin-bottom:16px;display:flex;align-items:center;gap:8px}
  .panel h2::before{content:"";width:4px;height:16px;background:var(--accent);border-radius:2px}
  .chart-wrap{width:100%;overflow-x:auto}
  svg{display:block;width:100%;height:auto}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{padding:10px 12px;text-align:right;border-bottom:1px solid var(--border);white-space:nowrap}
  th{color:var(--muted);font-weight:600;font-size:12px;background:#fafbfc;position:sticky;top:0}
  th:first-child,td:first-child{text-align:left}
  tr.row{cursor:pointer}
  tr.row:hover{background:var(--accent-soft)}
  tr.subrow td{background:#fafbfc;color:var(--muted)}
  tr.adrow td{background:#fff;color:#374151;font-size:12px}
  .caret{display:inline-block;width:12px;color:var(--muted);transition:transform .15s}
  .caret.open{transform:rotate(90deg)}
  .name-cell{display:flex;align-items:center;gap:6px}
  .pill{font-size:11px;padding:1px 7px;border-radius:6px;background:#f3f4f6;color:#6b7280}
  .tfoot td{font-weight:700;background:#fafbfc;border-top:2px solid var(--border)}
  .err{background:#fef2f2;border:1px solid #fecaca;color:#b91c1c;padding:12px 16px;border-radius:10px;margin-bottom:18px;font-size:13px}
  .foot{color:var(--muted);font-size:12px;text-align:center;margin-top:24px}
  .neg{color:var(--down)} .pos{color:var(--up)}
  @media(max-width:640px){body{padding:16px 10px 40px}.kpi .value{font-size:21px}}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1><span class="dot">●</span> Meta 广告日报</h1>
      <div class="sub" id="subtitle"></div>
    </div>
    <div id="badges"></div>
  </header>
  <div id="errors"></div>
  <div class="kpis" id="kpis"></div>

  <div class="panel">
    <h2>近 7 日趋势</h2>
    <div class="chart-wrap"><svg id="trend" viewBox="0 0 1000 240" preserveAspectRatio="xMidYMid meet"></svg></div>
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
  <div class="foot" id="foot"></div>
</div>

<script id="report-data" type="application/json">__DATA__</script>
<script>
const D = JSON.parse(document.getElementById('report-data').textContent);
const SYM = D.meta.currency_symbol || '$';
const m = D.meta, T = D.totals, P = D.totals_prev;

const fmtInt = n => Math.round(n).toLocaleString('zh-CN');
const fmtMoney = n => SYM + Number(n).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2});
const fmtPct = n => Number(n).toFixed(2) + '%';
const fmtNum = n => Number(n).toFixed(2);
function delta(cur, prev){
  if(!prev) return {cls:'flat', txt:'—'};
  const r = (cur-prev)/prev*100;
  const cls = r>0.05?'up':r<-0.05?'down':'flat';
  const sign = r>0?'+':'';
  return {cls, txt: sign + r.toFixed(1) + '% vs 前日'};
}
function deltaCell(cur, prev){
  const d = delta(cur, prev);
  return `<span class="${d.cls}">${d.txt}</span>`;
}

document.getElementById('subtitle').textContent =
  `统计日期 ${m.report_date} · 对比 ${(new Date(new Date(m.report_date).getTime()-86400000)).toISOString().slice(0,10)} · ${m.account_count} 个广告账户 · 生成于 ${m.generated_at}`;
document.getElementById('badges').innerHTML =
  `<span class="badge">API ${m.api_version}</span> ` +
  (m.mode==='mock' ? `<span class="badge mock">模拟数据</span>` : '');
document.getElementById('foot').textContent =
  `数据来源：Meta Marketing API (${m.api_version}) · 本报表由 meta-ads-daily-report 自动生成`;

if(D.errors && D.errors.length){
  document.getElementById('errors').innerHTML =
    `<div class="err"><strong>⚠ 部分数据拉取失败（${D.errors.length} 项）：</strong><br>` +
    D.errors.map(e=>'· '+e).join('<br>') + '</div>';
}

const hasConv = T.conversions>0 || T.conv_value>0;
const kpiDefs = [
  {label:'总花费', val:fmtMoney(T.spend), cur:T.spend, prev:P.spend},
  {label:'展示次数', val:fmtInt(T.impressions), cur:T.impressions, prev:P.impressions},
  {label:'覆盖人数', val:fmtInt(T.reach), cur:T.reach, prev:P.reach},
  {label:'点击次数', val:fmtInt(T.clicks), cur:T.clicks, prev:P.clicks},
  {label:'视频观看', val:fmtInt(T.video_views), cur:T.video_views, prev:P.video_views},
  {label:'链接点击', val:fmtInt(T.link_clicks), cur:T.link_clicks, prev:P.link_clicks},
  {label:'互动次数', val:fmtInt(T.engagements), cur:T.engagements, prev:P.engagements},
  {label:'对话次数', val:fmtInt(T.conversations), cur:T.conversations, prev:P.conversations},
  {label:'平均 CTR', val:fmtPct(T.ctr), cur:T.ctr, prev:P.ctr},
  {label:'单次点击成本', val:fmtMoney(T.cpc), cur:T.cpc, prev:P.cpc},
];
if(hasConv){
  kpiDefs.push(
    {label:'转化次数', val:fmtInt(T.conversions), cur:T.conversions, prev:P.conversions},
    {label:'转化价值', val:fmtMoney(T.conv_value), cur:T.conv_value, prev:P.conv_value},
    {label:'ROAS', val:fmtNum(T.roas)+'x', cur:T.roas, prev:P.roas},
    {label:'单次转化成本', val:fmtMoney(T.cpa), cur:T.cpa, prev:P.cpa}
  );
}
document.getElementById('kpis').innerHTML = kpiDefs.map(k=>`
  <div class="kpi"><div class="label">${k.label}</div>
  <div class="value">${k.val}</div><div class="delta">${deltaCell(k.cur,k.prev)}</div></div>`).join('');
if(!hasConv){
  document.getElementById('kpis').insertAdjacentHTML('afterend',
    '<div class="err" style="background:#fffbeb;border-color:#fde68a;color:#92400e">ℹ 这些账户未配置购买 / 线索转化追踪，因此不展示转化、ROAS、单次转化成本等指标。看板以展示、点击、视频观看、互动等基础数据为主。</div>');
}

// 趋势图：花费柱 + 折线（有转化用 ROAS，否则用 CTR）
(function(){
  const svg = document.getElementById('trend');
  const W=1000,H=240,pad={l:60,r:60,t:20,b:34};
  const data=D.daily_trend;
  const lineKey = hasConv ? 'roas' : 'ctr';
  const lineLabel = hasConv ? 'ROAS' : 'CTR';
  const maxSpend=Math.max(...data.map(d=>d.spend),1);
  const maxLine=Math.max(...data.map(d=>d[lineKey]),1);
  const iw=W-pad.l-pad.r, ih=H-pad.t-pad.b;
  const bw=iw/data.length*0.5;
  let s='';
  for(let i=0;i<=4;i++){
    const y=pad.t+ih-ih*i/4;
    s+=`<line x1="${pad.l}" y1="${y}" x2="${W-pad.r}" y2="${y}" stroke="#eef1f5"/>`;
    s+=`<text x="${pad.l-8}" y="${y+4}" text-anchor="end" fill="#9ca3af" font-size="11">${SYM}${fmtInt(maxSpend*i/4)}</text>`;
    s+=`<text x="${W-pad.r+8}" y="${y+4}" text-anchor="start" fill="#9ca3af" font-size="11">${lineLabel==='ROAS'?(maxLine*i/4).toFixed(1)+'x':(maxLine*i/4).toFixed(1)+'%'}</text>`;
  }
  const pts=[];
  data.forEach((d,i)=>{
    const cx=pad.l+iw*(i+0.5)/data.length;
    const bh=ih*(d.spend/maxSpend);
    const y=pad.t+ih-bh;
    s+=`<rect x="${cx-bw/2}" y="${y}" width="${bw}" height="${bh}" rx="3" fill="#bfdbfe"/>`;
    s+=`<text x="${cx}" y="${pad.t+ih+16}" text-anchor="middle" fill="#6b7280" font-size="11">${d.date.slice(5)}</text>`;
    const ry=pad.t+ih-ih*(d[lineKey]/maxLine);
    pts.push([cx,ry]);
  });
  s+=`<polyline points="${pts.map(p=>p.join(',')).join(' ')}" fill="none" stroke="#2563eb" stroke-width="2.5"/>`;
  pts.forEach((p,i)=>{s+=`<circle cx="${p[0]}" cy="${p[1]}" r="3.5" fill="#2563eb"/>`;});
  s+=`<text x="${pad.l}" y="14" fill="#6b7280" font-size="11">■ 花费　— ${lineLabel}</text>`;
  svg.innerHTML=s;
})();

function rowHtml(prefix, name, sm, prev, opt){
  opt=opt||{};
  const pad=opt.pad||0, caret=opt.caret||'', cls=opt.cls||'row';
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

const tbody=document.getElementById('tbody');
D.accounts.forEach((a,ai)=>{
  const main=rowHtml('acc', a.name, a.summary, a.prev_summary, {
    caret:'<span class="caret" data-toggle="acc-'+ai+'">▶</span>',
    tag:'账户', attr:`data-acc="${ai}"`
  });
  tbody.insertAdjacentHTML('beforeend', main);
  a.campaigns.forEach((c,ci)=>{
    let sub=rowHtml('', c.name, c.summary, c.prev_summary, {
      pad:22, cls:'subrow hidden', caret:'<span class="caret" data-toggle="cmp-'+ai+'-'+ci+'">▶</span>',
      attr:`data-acc-child="${ai}" data-cmp="${ai}-${ci}" style="display:none"`
    });
    tbody.insertAdjacentHTML('beforeend', sub);
    c.ads.forEach(ad=>{
      let ar=rowHtml('', ad.name, ad.summary, null, {
        pad:44, cls:'adrow hidden', attr:`data-cmp-child="${ai}-${ci}" style="display:none"`
      });
      tbody.insertAdjacentHTML('beforeend', ar);
    });
  });
});

tbody.addEventListener('click', e=>{
  const tog=e.target.closest('[data-toggle]');
  if(!tog) return;
  const key=tog.getAttribute('data-toggle');
  const open=tog.classList.toggle('open');
  tog.textContent=open?'▼':'▶';
  if(key.startsWith('acc-')){
    const ai=key.split('-')[1];
    tbody.querySelectorAll(`[data-acc-child="${ai}"]`).forEach(r=>r.style.display=open?'':'none');
    if(!open) tbody.querySelectorAll(`[data-cmp^="${ai}-"]`).forEach(r=>{
      if(r.hasAttribute('data-acc-child')){
        r.style.display='none';
        const c=r.querySelector('[data-toggle]'); if(c){c.classList.remove('open');c.textContent='▶';}
      }
    });
  } else if(key.startsWith('cmp-')){
    const cid=key.replace('cmp-','');
    tbody.querySelectorAll(`[data-cmp-child="${cid}"]`).forEach(r=>r.style.display=open?'':'none');
  }
});

document.getElementById('tfoot').innerHTML = rowHtml('','合计',T,null,{tag:`${m.account_count} 个账户`});
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Meta 广告每日日报生成器")
    ap.add_argument("--mode", choices=["real", "mock"], default="real", help="数据来源：real=真实API，mock=模拟数据")
    ap.add_argument("--config", default=os.path.join(BASE_DIR, "config.json"), help="配置文件路径")
    ap.add_argument("--date", help="统计日期 YYYY-MM-DD，默认昨日")
    ap.add_argument("--output-dir", default=os.path.join(BASE_DIR, "output"), help="输出目录")
    args = ap.parse_args()

    config_path = args.config
    if not os.path.exists(config_path):
        example = os.path.join(BASE_DIR, "config.example.json")
        print("[错误] 找不到配置文件：{}".format(config_path))
        print("       请先复制 {} 为 config.json 并填入 Token 与账户 ID。".format(example))
        if args.mode == "mock":
            print("       模拟模式也需要配置文件（可先用示例文件的账户列表）。")
        sys.exit(1)

    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)

    if args.mode == "real":
        token = config.get("access_token", "")
        if not token or token.startswith("YOUR_"):
            print("[错误] config.json 中的 access_token 尚未填写。")
            sys.exit(1)

    if args.date:
        report_date = datetime.strptime(args.date, "%Y-%m-%d").date()
    else:
        report_date = local_today(config.get("timezone_offset_hours", 8)) - timedelta(days=1)

    if args.mode == "mock":
        data = build_mock(config, report_date)
    else:
        data = fetch_all(config, report_date, [])

    os.makedirs(args.output_dir, exist_ok=True)
    date_str = report_date.isoformat()
    json_path = os.path.join(args.output_dir, "data_{}.json".format(date_str))
    html_path = os.path.join(args.output_dir, "meta_daily_report_{}.html".format(date_str))

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    html = render_html(data).replace("__TITLE_DATE__", date_str)
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html)

    print("[完成] 数据日期：{}  模式：{}".format(date_str, data["meta"]["mode"]))
    print("       账户数：{}  总花费：{}{:,.2f}  ROAS：{:.2f}x".format(
        data["meta"]["account_count"],
        data["meta"]["currency_symbol"], data["totals"]["spend"], data["totals"]["roas"]))
    if data["errors"]:
        print("       注意：{} 项错误，详见 JSON。".format(len(data["errors"])))
    print("       JSON : {}".format(json_path))
    print("       HTML : {}".format(html_path))
    return html_path


if __name__ == "__main__":
    main()
