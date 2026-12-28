#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Забрать у OpenRouter ВСЕ метаданные о рассуждениях для модели(ей).

Запускается из GitHub Actions (вне геоблока openrouter.ai):
    python3 -B scripts/openrouter_reasoning.py tencent/hy4.1-flash z-ai/glm-5.3-flash
Пишет сырые ответы в data/openrouter_reasoning.json — без интерпретаций,
чтобы увидеть, отдаёт ли OpenRouter реальные уровни рассуждений.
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
            with urllib.request.urlopen(req, timeout=40) as r:
                body = r.read().decode("utf-8")
                try:
                    return json.loads(body), r.status
                except json.JSONDecodeError:
                    return {"_raw": body[:2000]}, r.status
        except Exception as e:  # noqa: BLE001
            last = e
            if i + 1 < tries:
                time.sleep(2 * (i + 1))
    return {"_error": str(last)}, 0


def main():
    models = [a for a in sys.argv[1:] if a]
    if not models:
        models = ["tencent/hy4.1-flash", "z-ai/glm-5.3-flash"]
    now = int(time.time())
    out = {
        "collected_at": now,
        "collected_utc": datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
                                   .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "models": {},
    }
    all_models, list_status = fetch(BASE + "/models")
    items = all_models.get("data") if isinstance(all_models, dict) else all_models
    if not isinstance(items, list):
        items = []
    out["list_status"] = list_status
    out["list_count"] = len(items)
    for model in models:
        rec = {"status": {}, "list_entry": None, "detail": None, "endpoints": None}
        if isinstance(items, list):
            rec["list_entry"] = next((m for m in items
                                      if isinstance(m, dict) and m.get("id") == model), None)
        d, s = fetch("%s/models/%s" % (BASE, model))
        rec["detail"], rec["status"]["detail"] = d, s
        e, s = fetch("%s/models/%s/endpoints" % (BASE, model))
        rec["endpoints"], rec["status"]["endpoints"] = e, s
        out["models"][model] = rec
        # Печатаем только поля, так или иначе связанные с рассуждениями
        for tag, obj in (("list", rec["list_entry"]), ("detail", d), ("endpoints", e)):
            if isinstance(obj, dict):
                rp = {k: v for k, v in obj.items() if "reason" in k.lower() or "effort" in k.lower()}
                if rp:
                    print("%s [%s]: %s" % (model, tag, json.dumps(rp, ensure_ascii=False)[:600]))
    os.makedirs(DATA, exist_ok=True)
    jp = os.path.join(DATA, "openrouter_reasoning.json")
    with open(jp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print("written %s (%d bytes)" % (jp, os.path.getsize(jp)))


if __name__ == "__main__":
    main()
