#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Эталон параметров моделей из OpenRouter /api/v1/models (запуск из GH Actions).

OpenRouter — первый источник появления моделей и эталон по параметрам
рассуждений (`reasoning.supported_efforts`, `mandatory`, `default_enabled`,
`default_effort`, `supported_parameters`). Запускается в GitHub Actions вне
геоблока openrouter.ai; пишет data/openrouter_reasoning.json (все модели).
"""
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.dont_write_bytecode = True
BASE = "https://openrouter.ai/api/v1"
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
            with urllib.request.urlopen(req, timeout=45) as r:
                return json.loads(r.read().decode("utf-8")), r.status
        except Exception as e:  # noqa: BLE001
            last = e
            if i + 1 < tries:
                time.sleep(2 * (i + 1))
    raise RuntimeError("GET %s failed: %s" % (url, last))


def main():
    payload, status = fetch(BASE + "/models")
    items = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(items, list) or not items:
        raise RuntimeError("unexpected /models payload")
    now = int(time.time())
    models = {}
    for m in items:
        if not isinstance(m, dict):
            continue
        cid = str(m.get("id") or "").strip().lower()
        if not cid:
            continue
        r = m.get("reasoning")
        r = r if isinstance(r, dict) else {}
        efforts = [str(e).lower() for e in (r.get("supported_efforts") or [])
                   if isinstance(e, (str, int, float))]
        models[cid] = {
            "name": m.get("name"),
            "reasoning": bool(r) or bool(m.get("reasoning")) or any(
                p in (m.get("supported_parameters") or [])
                for p in ("reasoning", "include_reasoning")
            ),
            "reasoning_info": ({
                "levels": efforts,
                "can_disable": (not bool(r.get("mandatory", False)))
                               and ("none" in efforts or not r.get("mandatory")),
                "default_enabled": r.get("default_enabled"),
                "default_effort": r.get("default_effort"),
            } if r else None),
            "supported_parameters": m.get("supported_parameters") or [],
            "description": m.get("description"),
        }
    out = {
        "collected_at": now,
        "collected_utc": datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
                                   .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": BASE + "/models",
        "http_status": status,
        "count": len(models),
        "models": models,
    }
    os.makedirs(DATA, exist_ok=True)
    jp = os.path.join(DATA, "openrouter_reasoning.json")
    with open(jp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
        f.write("\n")
    with_levels = sum(1 for v in models.values()
                      if (v.get("reasoning_info") or {}).get("levels"))
    print("openrouter_reasoning: HTTP %s, %d models, %d with levels -> %s" %
          (status, len(models), with_levels, jp))


if __name__ == "__main__":
    main()
