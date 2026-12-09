#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端日报失败告警：任务失败时推飞书私聊，复用现有 Secrets，不打印凭证。

由 GitHub Actions 在 report/deploy 任一 job 失败时调用。
环境变量：
  FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_UNION_ID  飞书凭证与接收者
  RUN_URL     GitHub Actions 运行链接
  FAILED_JOB  失败的 job 名（report / deploy）
  FAILED_STEP 失败的步骤名（可选）
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def tenant_token(app_id, app_secret):
    body = json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8")
    req = Request(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urlopen(req, timeout=30) as r:
        resp = json.loads(r.read().decode("utf-8"))
    if resp.get("code") != 0:
        raise RuntimeError("获取 tenant_access_token 失败 code={}".format(resp.get("code")))
    return resp["tenant_access_token"]


def send_text(token, receive_id, text):
    receive_type = "union_id" if receive_id.startswith("on_") else "open_id"
    payload = {
        "receive_id": receive_id,
        "msg_type": "text",
        "content": json.dumps({"text": text}, ensure_ascii=False),
    }
    url = "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=" + receive_type
    req = Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                  headers={"Content-Type": "application/json",
                           "Authorization": "Bearer " + token}, method="POST")
    try:
        with urlopen(req, timeout=30) as r:
            resp = json.loads(r.read().decode("utf-8"))
    except HTTPError as e:
        raise RuntimeError("HTTP {}: {}".format(
            e.code, e.read().decode("utf-8", "replace")[:300]))
    if resp.get("code") != 0:
        raise RuntimeError("发送失败 code={}".format(resp.get("code")))


def main():
    app_id = os.environ.get("FEISHU_APP_ID", "")
    app_secret = os.environ.get("FEISHU_APP_SECRET", "")
    receive_id = os.environ.get("FEISHU_UNION_ID", "")
    run_url = os.environ.get("RUN_URL", "")
    failed_job = os.environ.get("FAILED_JOB", "未知")
    failed_step = os.environ.get("FAILED_STEP", "")
    dry = "--dry-run" in sys.argv

    if not all([app_id, app_secret, receive_id]) and not dry:
        print("错误：缺少飞书告警环境变量", file=sys.stderr)
        sys.exit(2)

    now = datetime.now(timezone(timedelta(hours=8)))
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    lines = [
        "【云端日报异常告警】",
        "统计日期：{}".format(yesterday),
        "失败环节：{}{}".format(failed_job, " / " + failed_step if failed_step else ""),
        "发生时间：{}".format(now.strftime("%Y-%m-%d %H:%M:%S") + " (UTC+8)"),
        "",
        "云端东南亚日报本次未正常完成，飞书推送和/或在线看板可能未更新。",
        "本地日报链路不受影响，照常推送。",
        "",
        "请查看失败详情：" + (run_url or "(未提供运行链接)"),
        "手动补跑：在 GitHub 仓库 Actions 页面重跑该工作流，或在本地运行 python daily_run.py。",
    ]
    text = "\n".join(lines)

    if dry:
        print("[DRY-RUN] 将发送 {} 字符到 {}".format(len(text), "飞书私聊"))
        print(text)
        return
    send_text(tenant_token(app_id, app_secret), receive_id, text)
    print("OK: 失败告警已推送飞书私聊")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("FAIL: 失败告警发送异常: {} {}".format(
            type(e).__name__, str(e)[:300]), file=sys.stderr)
        sys.exit(1)
