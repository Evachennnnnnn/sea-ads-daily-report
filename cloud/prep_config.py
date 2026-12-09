#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从环境变量（GitHub Secrets）生成运行时配置，凭证绝不写入仓库。

读取 config.template.json / google_config.template.json，把下面环境变量
注入对应字段，输出到 config.json / google_config.json（本地运行时生成，
github Actions 里仅存在于本次 runner，不 commit）。

必需环境变量：
  META_ACCESS_TOKEN       Meta 长期令牌
  TIKTOK_ACCESS_TOKEN     TikTok 长期令牌
  GOOGLE_DEVELOPER_TOKEN  Google Ads Developer Token
  GOOGLE_CLIENT_ID        OAuth client id
  GOOGLE_CLIENT_SECRET    OAuth client secret
  GOOGLE_REFRESH_TOKEN    OAuth refresh token
"""
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_template(name):
    with open(os.path.join(BASE, name), "r", encoding="utf-8") as f:
        return json.load(f)


def write_config(name, data):
    with open(os.path.join(BASE, name), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def required(name):
    v = os.environ.get(name, "").strip()
    if not v:
        print("缺少环境变量 {}".format(name), file=sys.stderr)
        sys.exit(2)
    return v


def main():
    cfg = load_template("config.template.json")
    cfg["access_token"] = required("META_ACCESS_TOKEN")
    cfg["tiktok"]["access_token"] = required("TIKTOK_ACCESS_TOKEN")
    write_config("config.json", cfg)

    gcfg = load_template("google_config.template.json")
    gcfg["developer_token"] = required("GOOGLE_DEVELOPER_TOKEN")
    gcfg["client_id"] = required("GOOGLE_CLIENT_ID")
    gcfg["client_secret"] = required("GOOGLE_CLIENT_SECRET")
    gcfg["refresh_token"] = required("GOOGLE_REFRESH_TOKEN")
    write_config("google_config.json", gcfg)

    print("配置已生成（凭证来自环境变量，未写入仓库）")


if __name__ == "__main__":
    main()
