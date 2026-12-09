#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动投放精简日报（云端版，Meta + TikTok），只读 + 飞书私聊推送。

与本地 agent_daily_push.py 的报告格式完全一致，仅改动两处：
  1) 凭证从环境变量读取（META_TOKEN / TIKTOK_TOKEN / FEISHU_*），不依赖本地 json 文件；
  2) 推送走飞书自建应用机器人 API（feishu_push），不依赖本机 lark-cli 登录态。

环境变量：
  META_TOKEN        Meta 长期令牌（ads_read）
  TIKTOK_TOKEN      TikTok 长期令牌
  FEISHU_APP_ID     自建应用 App ID
  FEISHU_APP_SECRET 自建应用 App Secret
  FEISHU_OPEN_ID    接收人（你）在该应用下的 open_id
  META_API_VERSION  Meta API 版本，默认 v27.0
  KPI_TARGET/CHALLENGE/THRESHOLD/CHANNEL  CPM KPI，均有内置兜底

用法：
  python cloud_daily_push.py --dry-run              # 预览，不推送、不校验飞书凭证
  python cloud_daily_push.py --date 2026-12-07 --dry-run
  python cloud_daily_push.py                        # 默认昨日（北京时间）并推送
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode
from urllib.request import urlopen, Request
from urllib.error import HTTPError

from feishu_push import send_private, check

META_ACCOUNT = "act_967460256230518"
META_ADSET = "120252467638580544"
TIKTOK_ADVERTISER = "7715284267794530322"
TIKTOK_ADGROUP = "1883889166372865"
TIKTOK_AD = "1883889336934481"
CAP_USD = 50.0
TIKTOK_START = "2026-12-07"
TIKTOK_BASE = "https://business-api.tiktok.com/open_api/v1.3"


def money(v):
    return "${:,.2f}".format(float(v or 0))


def num(v):
    return "{:,}".format(int(float(v or 0)))


def load_cpm_kpi():
    """KPI 从环境变量读，失败用已知基准兜底（与本地 config.json 一致）。"""
    def f(name, default):
        try:
            return float(os.environ.get(name, "") or default)
        except ValueError:
            return default
    return {
        "target": f("KPI_TARGET", 0.30),
        "challenge": f("KPI_CHALLENGE", 0.29),
        "threshold": f("KPI_THRESHOLD", 0.32),
        "channel": f("KPI_CHANNEL", 0.31),
    }


# ---------- Meta ----------
def meta_api(path, token):
    ver = os.environ.get("META_API_VERSION", "v27.0")
    url = "https://graph.facebook.com/" + ver + path
    url += ("&" if "?" in path else "?") + "access_token=" + quote(token)
    try:
        with urlopen(url, timeout=30) as r:
            return json.load(r)
    except HTTPError as e:
        return {"error": "HTTP {}".format(e.code)}
    except Exception as e:
        return {"error": repr(e)[:120]}


def first_row(resp):
    if isinstance(resp, dict) and isinstance(resp.get("data"), list) and resp["data"]:
        return resp["data"][0]
    return {}


def fetch_meta(date, token):
    tr = quote(json.dumps({"since": date, "until": date}))
    fields = "spend,impressions,clicks,ctr,cpc,cpm,reach"
    day = first_row(meta_api("/{}/insights?time_range={}&fields={}".format(META_ACCOUNT, tr, fields), token))
    acct = meta_api("/{}?fields=amount_spent,spend_cap".format(META_ACCOUNT), token)
    adset = meta_api("/{}?fields=lifetime_budget,status".format(META_ADSET), token)
    total = float(acct.get("amount_spent", 0) or 0) / 100.0 if isinstance(acct, dict) else 0.0
    status = adset.get("status", "?") if isinstance(adset, dict) else "?"
    return {
        "day_spend": float(day.get("spend") or 0),
        "impressions": int(float(day.get("impressions") or 0)),
        "clicks": int(float(day.get("clicks") or 0)),
        "cpm": float(day.get("cpm") or 0),
        "total": total,
        "status": status,
    }


# ---------- TikTok ----------
def tiktok_get(path, params, token):
    url = TIKTOK_BASE + path + "?" + urlencode(params)
    req = Request(url, headers={"Access-Token": token})
    with urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_tiktok(date, token):
    r = tiktok_get("/report/integrated/get/", {
        "advertiser_id": TIKTOK_ADVERTISER,
        "report_type": "BASIC",
        "data_level": "AUCTION_AD",
        "dimensions": json.dumps(["ad_id"]),
        "metrics": json.dumps(["spend", "impressions", "clicks", "cpm"]),
        "start_date": date,
        "end_date": date,
        "page": 1,
        "page_size": 10,
    }, token)
    rows = (r.get("data") or {}).get("list") or []
    row = next((x for x in rows if str((x.get("dimensions") or {}).get("ad_id")) == TIKTOK_AD), {})
    m = row.get("metrics") or {}
    try:
        rc = tiktok_get("/report/integrated/get/", {
            "advertiser_id": TIKTOK_ADVERTISER,
            "report_type": "BASIC",
            "data_level": "AUCTION_AD",
            "dimensions": json.dumps(["ad_id"]),
            "metrics": json.dumps(["spend"]),
            "start_date": TIKTOK_START,
            "end_date": date,
            "page": 1,
            "page_size": 10,
        }, token)
        cr = (rc.get("data") or {}).get("list") or []
        crow = next((x for x in cr if str((x.get("dimensions") or {}).get("ad_id")) == TIKTOK_AD), {})
        total = float((crow.get("metrics") or {}).get("spend") or 0)
    except Exception:
        total = float(m.get("spend") or 0)
    try:
        rg = tiktok_get("/adgroup/get/", {
            "advertiser_id": TIKTOK_ADVERTISER,
            "adgroup_ids": json.dumps([TIKTOK_ADGROUP]),
            "page": 1, "page_size": 10,
        }, token)
        ag = ((rg.get("data") or {}).get("list") or [{}])[0]
        status = ag.get("secondary_status", "?")
    except Exception:
        status = "?"
    return {
        "day_spend": float(m.get("spend") or 0),
        "impressions": int(float(m.get("impressions") or 0)),
        "clicks": int(float(m.get("clicks") or 0)),
        "cpm": float(m.get("cpm") or 0),
        "total": total,
        "status": status,
    }


# ---------- 报告 ----------
def status_cn(s):
    s = str(s or "")
    if "DELIVERY_OK" in s or s == "ACTIVE":
        return "投放中"
    if "NOT_START" in s or "SCHEDULED" in s:
        return "未开始"
    if "PAUSED" in s or "INACTIVE" in s:
        return "已暂停"
    return s


def build(date, meta_token, tiktok_token):
    meta = fetch_meta(date, meta_token)
    tik = fetch_tiktok(date, tiktok_token)
    L = ["**投放日报 · {}**".format(date), ""]

    def block(name, d):
        p = min(100.0, d["total"] / CAP_USD * 100) if CAP_USD else 0
        L.append("**{}**".format(name))
        L.append("花费 {} / ${:.0f}（{:.1f}%）· 展示 {} · 点击 {} · CPM {}".format(
            money(d["day_spend"]), CAP_USD, p, num(d["impressions"]), num(d["clicks"]), money(d["cpm"])))
        L.append("累计 {} · 剩余 {} · {}".format(
            money(d["total"]), money(max(0.0, CAP_USD - d["total"])), status_cn(d["status"])))
        L.append("")

    block("Meta", meta)
    block("TikTok", tik)
    k = load_cpm_kpi()

    def cpm_cmp(d):
        c = float(d.get("cpm") or 0)
        if not c:
            return "无数据"
        if k["target"] and c <= k["target"]:
            return "{}（优于目标）".format(money(c))
        if k["target"]:
            return "{}（{:.1f}× 目标）".format(money(c), c / k["target"])
        return money(c)

    L.append("东南亚 KPI 对照 · CPM 目标 {} / 挑战 {} / 门槛 {}（全渠道累计 {}）· Meta {} · TikTok {}".format(
        money(k["target"]), money(k["challenge"]), money(k["threshold"]), money(k["channel"]),
        cpm_cmp(meta), cpm_cmp(tik)))
    L.append("两条广告均 $50 硬上限，花完自动停，不追加。")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description="自动投放精简日报（云端版）")
    ap.add_argument("--date", help="报告日期 YYYY-MM-DD，默认昨日（北京时间）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    date = args.date or (datetime.now(timezone(timedelta(hours=8))) - timedelta(days=1)).strftime("%Y-%m-%d")

    meta_token = os.environ.get("META_TOKEN", "")
    tiktok_token = os.environ.get("TIKTOK_TOKEN", "")
    if not meta_token or not tiktok_token:
        print("缺少 META_TOKEN / TIKTOK_TOKEN 环境变量", file=sys.stderr)
        sys.exit(2)

    report = build(date, meta_token, tiktok_token)
    print("=" * 60)
    print(report)
    print("=" * 60)

    resp = send_private(report, dry=args.dry_run)
    if args.dry_run:
        print("DRY-RUN 未推送")
        return
    check(resp)
    print("已推送")


if __name__ == "__main__":
    main()
