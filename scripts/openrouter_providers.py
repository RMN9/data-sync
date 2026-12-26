#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Забрать ТОЛЬКО данные о провайдерах с https://openrouter.ai/api/v1/providers.

Запускается из GitHub Actions (вне геоблока): python3 -B scripts/openrouter_providers.py
Пишет:
  data/openrouter_providers.json  — {"collected_at": ..., "source": ..., "count": ..., "data": [...]}
  data/openrouter_providers.txt   — по одному идентификатору провайдера на строку
"""
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.dont_write_bytecode = True
URL = "https://openrouter.ai/api/v1/providers"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")


def fetch(url, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Sravni-AI-data-sync/1.0",
                "Accept": "application/json",
            })
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode("utf-8")), r.status
        except Exception as e:
            last = e
            if i + 1 < tries:
                time.sleep(2 * (i + 1))
    raise RuntimeError("GET %s failed: %s" % (url, last))


def main():
    payload, status = fetch(URL)
    items = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise RuntimeError("unexpected payload shape: %s" % type(items).__name__)
    now = int(time.time())
    out = {
        "collected_at": now,
        "collected_utc": datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
                                   .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": URL,
        "http_status": status,
        "count": len(items),
        "data": items,
    }
    os.makedirs(DATA, exist_ok=True)
    jp = os.path.join(DATA, "openrouter_providers.json")
    tp = os.path.join(DATA, "openrouter_providers.txt")
    with open(jp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
        f.write("\n")
    names = sorted(str(x.get("id") or x.get("name") or "").strip()
                   for x in items if isinstance(x, dict))
    names = [n for n in names if n]
    with open(tp, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(names) + "\n")
    print("openrouter_providers: HTTP %s, %d records -> %s , %s" %
          (status, len(items), jp, tp))
    if not items:
        raise RuntimeError("empty provider list")


if __name__ == "__main__":
    main()
