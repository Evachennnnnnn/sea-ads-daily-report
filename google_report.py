#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Google Ads 拉数模块（并入东南亚三平台日报）
==========================================
复用 google-ads-daily-report 的凭证配置（google_config.json），
产出与 meta_report/tiktok_report 一致的 accounts / totals / daily_trend 结构，
供 daily_report.py 的 combine() 作为第三个平台聚合。

只读 Google Ads API，不做任何写入。凭证不打印、不进 HTML。
"""

import json
import os
from datetime import timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# 云端：prep_config.py 在仓库根生成 google_config.json；本地旧路径作兜底
GOOGLE_CONFIG = os.path.join(BASE_DIR, "google_config.json")
if not os.path.exists(GOOGLE_CONFIG):
    GOOGLE_CONFIG = os.path.normpath(os.path.join(
        BASE_DIR, "..", "google-ads-daily-report", "google_config.json"))

# 与 meta_report.normalize 的 key 保持一致，未提供的指标填 0
ZERO_KEYS = ("spend", "impressions", "reach", "clicks", "purchases", "leads",
             "conv_value", "link_clicks", "video_views", "engagements",
             "conversations", "conversions")


def zero_summary():
    import meta_report as meta
    return meta.zero_summary()


def _load_config():
    if not os.path.exists(GOOGLE_CONFIG):
        return None
    with open(GOOGLE_CONFIG, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if not cfg.get("refresh_token") or not cfg.get("client_id"):
        return None
    return cfg


def _client(cfg):
    from google.ads.googleads.client import GoogleAdsClient
    keys = ("developer_token", "client_id", "client_secret", "refresh_token",
            "login_customer_id")
    creds = {k: cfg[k] for k in keys if cfg.get(k)}
    creds["use_proto_plus"] = True
    return GoogleAdsClient.load_from_dict(creds)


def _query(cfg, customer_id, query):
    client = _client(cfg)
    service = client.get_service("GoogleAdsService")
    rows = []
    for batch in service.search_stream(customer_id=str(customer_id), query=query):
        rows.append(batch)
    return client, service, rows


def fetch_google(config, report_date, errors, lookback_days=7):
    """拉 Google Ads 昨日/前日/7日趋势，返回与 Meta/TikTok 同构的 dict。"""
    cfg = _load_config()
    if not cfg:
        errors.append("[Google] 未找到有效凭证 google_config.json，跳过 Google")
        return None

    customer_ids = [str(x) for x in (cfg.get("customer_ids") or [])]
    if not customer_ids:
        errors.append("[Google] 配置缺少 customer_ids，跳过 Google")
        return None
    account_country_map = {str(k): v for k, v in (cfg.get("account_country_map") or {}).items()}

    try:
        client, service, _ = _query(cfg, customer_ids[0],
                                    "SELECT customer.id FROM customer LIMIT 1")
    except Exception as exc:
        errors.append("[Google] 客户端初始化失败: {}".format(str(exc)[:300]))
        return None

    import meta_report as meta
    dates = [(report_date - timedelta(days=i)).isoformat()
             for i in range(lookback_days - 1, -1, -1)]
    report_str = report_date.isoformat()
    prev_str = (report_date - timedelta(days=1)).isoformat()

    # GAQL：account 层级按天拉（segments.date 在 SELECT 会过滤掉零花费空行）
    gql = """
        SELECT segments.date, metrics.impressions, metrics.clicks,
               metrics.cost_micros, metrics.conversions,
               metrics.video_trueview_views, metrics.engagements
        FROM customer
        WHERE segments.date BETWEEN '{start}' AND '{end}'
    """.format(start=dates[0], end=report_str).strip()

    accounts = []
    daily_map = {d: meta.zero_summary() for d in dates}
    for cid in customer_ids:
        acct_obj = {
            "id": cid,
            "name": cfg.get("account_names", {}).get(cid, "Google " + cid),
            "country": account_country_map.get(cid, "未分类"),
            "platform": "google",
            "campaigns": [], "summary": None, "prev_summary": None, "daily": [],
        }
        try:
            by_date = {d: [] for d in dates}
            stream = service.search_stream(customer_id=cid, query=gql)
            for batch in stream:
                for row in batch.results:
                    d = str(row.segments.date)
                    if d in by_date:
                        by_date[d].append(row.metrics)
            for d in dates:
                s = meta.zero_summary()
                for m in by_date[d]:
                    s["spend"] += float(getattr(m, "cost_micros", 0)) / 1_000_000
                    s["impressions"] += float(getattr(m, "impressions", 0))
                    s["clicks"] += float(getattr(m, "clicks", 0))
                    s["conversions"] += float(getattr(m, "conversions", 0))
                    s["video_views"] += float(getattr(m, "video_trueview_views", 0))
                    s["engagements"] += float(getattr(m, "engagements", 0))
                meta._finalize(s) if hasattr(meta, "_finalize") else None
                for k in ("spend", "impressions", "clicks", "conversions",
                          "video_views", "engagements"):
                    daily_map[d][k] += s.get(k, 0)
                acct_obj["daily"].append({"date": d, **s})
                if d == report_str:
                    acct_obj["summary"] = s
                if d == prev_str:
                    acct_obj["prev_summary"] = s
            if acct_obj["summary"] is None:
                acct_obj["summary"] = meta.zero_summary()
            if acct_obj["prev_summary"] is None:
                acct_obj["prev_summary"] = meta.zero_summary()
        except Exception as exc:
            errors.append("[Google] 账号 {} 拉取失败: {}".format(cid, str(exc)[:200]))
            acct_obj["summary"] = meta.zero_summary()
            acct_obj["prev_summary"] = meta.zero_summary()
        accounts.append(acct_obj)

    totals = meta.zero_summary()
    totals_prev = meta.zero_summary()
    for a in accounts:
        for k in ZERO_KEYS:
            totals[k] += a["summary"].get(k, 0)
            totals_prev[k] += a["prev_summary"].get(k, 0)
    for s in (totals, totals_prev):
        s["ctr"] = meta.safe_div(s["clicks"], s["impressions"]) * 100
        s["cpc"] = meta.safe_div(s["spend"], s["clicks"])
        s["cpm"] = meta.safe_div(s["spend"], s["impressions"]) * 1000
        s["cpv"] = meta.safe_div(s["spend"], s["video_views"])

    daily_trend = []
    for d in dates:
        s = daily_map[d]
        daily_trend.append({
            "date": d, "spend": s["spend"], "impressions": s["impressions"],
            "clicks": s["clicks"], "conversions": s["conversions"],
            "ctr": meta.safe_div(s["clicks"], s["impressions"]) * 100,
        })

    return {
        "accounts": accounts,
        "totals": totals,
        "totals_prev": totals_prev,
        "daily_trend": daily_trend,
        "errors": [],
    }


def fetch_google_ytd(report_date, errors, start_date=None, by_country=None):
    """拉 Google Ads 年初至今累计（账户级汇总，按国家可选拆分）。

    - start_date 传入时只拉增量区间；默认从当年 1 月 1 日到报告日。
    - by_country 传入时同时按账号所属国家累加，供国家页年均 benchmark 用。
    - 初始化失败返回 None，调用方应保留已有缓存，避免 YTD 被清零。
    """
    import meta_report as meta

    cfg = _load_config()
    if not cfg:
        errors.append("[Google YTD] 未找到有效凭证 google_config.json，跳过")
        return None
    customer_ids = [str(x) for x in (cfg.get("customer_ids") or [])]
    if not customer_ids:
        errors.append("[Google YTD] 配置缺少 customer_ids，跳过")
        return None
    try:
        client, service, _ = _query(cfg, customer_ids[0],
                                    "SELECT customer.id FROM customer LIMIT 1")
    except Exception as exc:
        errors.append("[Google YTD] 客户端初始化失败: {}".format(str(exc)[:300]))
        return None

    since = start_date or "{}-01-01".format(report_date.year)
    until = report_date.isoformat()
    gql = """
        SELECT segments.date, metrics.impressions, metrics.clicks,
               metrics.cost_micros, metrics.conversions,
               metrics.video_trueview_views, metrics.engagements
        FROM customer
        WHERE segments.date BETWEEN '{start}' AND '{end}'
    """.format(start=since, end=until).strip()

    account_country_map = {str(k): v for k, v in (cfg.get("account_country_map") or {}).items()}
    out = meta.zero_summary()
    for cid in customer_ids:
        try:
            s = meta.zero_summary()
            for batch in service.search_stream(customer_id=cid, query=gql):
                for row in batch.results:
                    m = row.metrics
                    s["spend"] += float(getattr(m, "cost_micros", 0)) / 1_000_000
                    s["impressions"] += float(getattr(m, "impressions", 0))
                    s["clicks"] += float(getattr(m, "clicks", 0))
                    s["conversions"] += float(getattr(m, "conversions", 0))
                    s["video_views"] += float(getattr(m, "video_trueview_views", 0))
                    s["engagements"] += float(getattr(m, "engagements", 0))
            for k in ("spend", "impressions", "clicks", "conversions",
                      "video_views", "engagements"):
                out[k] += s[k]
                if by_country is not None:
                    cc = account_country_map.get(cid, "未分类")
                    by_country.setdefault(cc, meta.zero_summary())[k] += s[k]
        except Exception as exc:
            errors.append("[Google YTD] 账号 {} 拉取失败: {}".format(cid, str(exc)[:200]))
    return out


def build_google_mock(config, report_date, lookback_days=7):
    """mock 模式：Google 造一份最小数据，便于无凭证时验证合并渲染。"""
    import random
    import meta_report as meta
    rng = random.Random(int(report_date.strftime("%Y%m%d")))
    dates = [(report_date - timedelta(days=i)).isoformat()
             for i in range(lookback_days - 1, -1, -1)]
    countries = ["菲律宾", "泰国", "印尼"]
    accounts = []
    daily_map = {d: meta.zero_summary() for d in dates}
    for country in countries:
        acct = {
            "id": "google-mock-" + country, "name": "Google " + country,
            "country": country, "platform": "google",
            "campaigns": [], "summary": None, "prev_summary": None, "daily": [],
        }
        for d in dates:
            imp = rng.randint(20000, 200000)
            clk = int(imp * rng.uniform(0.005, 0.02))
            spend = round(clk * rng.uniform(0.02, 0.08), 2)
            s = meta.zero_summary()
            s.update({"spend": spend, "impressions": imp, "clicks": clk,
                      "conversions": rng.randint(0, 5), "video_views": int(imp * 0.3),
                      "engagements": rng.randint(100, 2000)})
            s["ctr"] = meta.safe_div(clk, imp) * 100
            s["cpc"] = meta.safe_div(spend, clk)
            s["cpm"] = meta.safe_div(spend, imp) * 1000
            s["cpv"] = meta.safe_div(spend, s["video_views"])
            for k in ("spend", "impressions", "clicks", "conversions", "video_views", "engagements"):
                daily_map[d][k] += s[k]
            acct["daily"].append({"date": d, **s})
            if d == dates[-1]:
                acct["summary"] = s
            if d == dates[-2]:
                acct["prev_summary"] = s
        accounts.append(acct)
    totals = meta.zero_summary()
    totals_prev = meta.zero_summary()
    for a in accounts:
        for k in ZERO_KEYS:
            totals[k] += a["summary"].get(k, 0)
            totals_prev[k] += a["prev_summary"].get(k, 0)
    for s in (totals, totals_prev):
        s["ctr"] = meta.safe_div(s["clicks"], s["impressions"]) * 100
        s["cpc"] = meta.safe_div(s["spend"], s["clicks"])
        s["cpm"] = meta.safe_div(s["spend"], s["impressions"]) * 1000
        s["cpv"] = meta.safe_div(s["spend"], s["video_views"])
    daily_trend = [{"date": d, "spend": daily_map[d]["spend"],
                    "impressions": daily_map[d]["impressions"], "clicks": daily_map[d]["clicks"],
                    "conversions": daily_map[d]["conversions"],
                    "ctr": meta.safe_div(daily_map[d]["clicks"], daily_map[d]["impressions"]) * 100}
                   for d in dates]
    return {"accounts": accounts, "totals": totals, "totals_prev": totals_prev,
            "daily_trend": daily_trend, "errors": []}


if __name__ == "__main__":
    import argparse
    from datetime import date
    ap = argparse.ArgumentParser(description="Google Ads 拉数（并入主日报用）")
    ap.add_argument("--mode", choices=["real", "mock"], default="real")
    ap.add_argument("--date", help="统计日期 YYYY-MM-DD")
    args = ap.parse_args()
    rd = date.fromisoformat(args.date) if args.date else date.today() - timedelta(days=1)
    errs = []
    data = (fetch_google({}, rd, errs) if args.mode == "real"
            else build_google_mock({}, rd))
    print("Google 账户数:", len(data["accounts"]) if data else 0)
    if data:
        print("花费 $%.2f | 点击 %d | 展示 %d" % (
            data["totals"]["spend"], data["totals"]["clicks"], data["totals"]["impressions"]))
    print("错误:", errs)
