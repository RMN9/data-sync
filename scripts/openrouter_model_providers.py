#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Собрать паспорта провайдеров для одной модели OpenRouter (запуск из GH Actions).

Обходит геоблок: вызывается из воркера GitHub Actions, где openrouter.ai
доступен. Забирает:
  - /api/v1/models/<slug>/endpoints  — список эндпоинтов модели;
  - /api/v1/providers                — паспорта провайдеров (страна, дата-центры,
    политика конфиденциальности, ToS, статус-страница).
Соединяет их по `provider_name` / `id` / `slug` и пишет отчёт в
data/openrouter_model_providers.json + краткую таблицу в .txt.

    python3 -B scripts/openrouter_model_providers.py deepseek/deepseek-v4.1-flash-1214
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
                    return {"_raw": body[:1000]}, r.status
        except Exception as e:  # noqa: BLE001
            last = e
            if i + 1 < tries:
                time.sleep(2 * (i + 1))
    raise RuntimeError("GET %s failed: %s" % (url, last))


def norm(s):
    return str(s or "").strip().lower().replace("_", "-")


def passport_index(items):
    idx = {}
    for x in items:
        if not isinstance(x, dict):
            continue
        for k in ("slug", "id", "name"):
            v = norm(x.get(k))
            if v:
                idx.setdefault(v, x)
    return idx


def main():
    model = sys.argv[1] if len(sys.argv) > 1 else "deepseek/deepseek-v4.1-flash-1214"
    ep_url = "%s/models/%s/endpoints" % (BASE, model)
    pr_url = "%s/providers" % BASE
    try:
        endpoints, ep_status = fetch(ep_url)
    except RuntimeError as e:
        print("endpoints fetch failed: %s" % e)
        endpoints, ep_status = {}, 0
    providers, pr_status = fetch(pr_url)
    pr_items = providers.get("data") if isinstance(providers, dict) else providers
    ep_data = endpoints.get("data") if isinstance(endpoints, dict) else endpoints
    print("endpoints HTTP %s shape=%s keys=%s" % (
        ep_status, type(ep_data).__name__,
        list(endpoints)[:8] if isinstance(endpoints, dict) else "-"))
    if isinstance(ep_data, dict):
        # /models/<slug>/endpoints может вернуть {"data": {"endpoints": [...]}}
        # или {"data": {"<provider>": [...]}} / {"data": {"models": [...]}}
        for k in ("endpoints", "providers", "models"):
            v = ep_data.get(k)
            if isinstance(v, list):
                ep_data = v
                break
        else:
            flat = []
            for k, v in ep_data.items():
                if isinstance(v, list):
                    flat += [dict(x, provider_name=x.get("provider_name") or k)
                             if isinstance(x, dict) else x for x in v]
            ep_data = flat
    ep_items = ep_data if isinstance(ep_data, list) else []
    print("providers HTTP %s shape=%s count=%s" % (
        pr_status, type(pr_items).__name__, len(pr_items) if isinstance(pr_items, list) else "-"))
    if not isinstance(pr_items, list):
        raise RuntimeError("providers payload shape: %s / %s" % (type(pr_items).__name__, str(providers)[:300]))
    idx = passport_index(pr_items)

    # Если /models/<slug>/endpoints недоступен, берём эндпоинты из /models/<slug>
    # или из общего /models (поле `endpoints` / `providers` у нужной модели).
    if not ep_items:
        m_url = "%s/models/%s" % (BASE, model)
        try:
            m, m_status = fetch(m_url)
            m_obj = m.get("data") if isinstance(m, dict) else m
            if isinstance(m_obj, dict):
                eps = m_obj.get("endpoints") or m_obj.get("providers") or []
                if isinstance(eps, dict):
                    eps = list(eps.values())
                ep_items = eps if isinstance(eps, list) else []
                print("model detail HTTP %s endpoints=%d" % (m_status, len(ep_items)))
        except RuntimeError as e:
            print("model detail failed: %s" % e)
    if not ep_items:
        all_url = "%s/models" % BASE
        all_models, all_status = fetch(all_url)
        items = all_models.get("data") if isinstance(all_models, dict) else all_models
        if isinstance(items, list):
            for m in items:
                if isinstance(m, dict) and m.get("id") == model:
                    eps = m.get("endpoints") or m.get("providers") or []
                    if isinstance(eps, dict):
                        eps = list(eps.values())
                    ep_items = eps if isinstance(eps, list) else []
                    print("models list HTTP %s matched %s endpoints=%d" %
                          (all_status, model, len(ep_items)))
                    break

    rows = []
    for e in ep_items:
        if not isinstance(e, dict):
            continue
        name = e.get("provider_name") or e.get("name") or e.get("id") or ""
        slug = norm(e.get("provider_name")) or norm(e.get("id"))
        p = idx.get(slug) or idx.get(norm(name)) or {}
        # базовый slug без суффикса тарифа (/flex, /priority, /fp8 ...)
        base = slug.split("/", 1)[0]
        if not p and base:
            p = idx.get(base) or {}
        rows.append({
            "endpoint_name": e.get("name"),
            "provider_name": name,
            "provider_slug": p.get("slug") or base or slug,
            "passport_found": bool(p),
            "headquarters": p.get("headquarters"),
            "datacenters": p.get("datacenters"),
            "privacy_policy_url": p.get("privacy_policy_url"),
            "terms_of_service_url": p.get("terms_of_service_url"),
            "status_page_url": p.get("status_page_url"),
            "pricing": e.get("pricing"),
            "pricing_units": e.get("pricing_units"),
            "context_length": e.get("context_length"),
            "max_completion_tokens": e.get("max_completion_tokens"),
            "supported_parameters": e.get("supported_parameters"),
        })

    now = int(time.time())
    out = {
        "collected_at": now,
        "collected_utc": datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
                                   .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": model,
        "endpoints_url": ep_url,
        "providers_url": pr_url,
        "http_status": {"endpoints": ep_status, "providers": pr_status},
        "endpoints_count": len(ep_items),
        "providers_count": len(pr_items),
        "matched": sum(1 for r in rows if r["passport_found"]),
        "rows": rows,
    }
    os.makedirs(DATA, exist_ok=True)
    jp = os.path.join(DATA, "openrouter_model_providers.json")
    tp = os.path.join(DATA, "openrouter_model_providers.txt")
    with open(jp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
        f.write("\n")
    lines = ["%s | %s | HQ=%s | DC=%s | passport=%s" % (
        r["provider_name"], r["provider_slug"], r["headquarters"],
        ",".join(r["datacenters"] or []) or "-", r["passport_found"])
        for r in rows]
    with open(tp, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    print("model %s: HTTP %s/%s, %d endpoints, %d passports, matched %d" %
          (model, ep_status, pr_status, len(ep_items), len(pr_items), out["matched"]))
    if not ep_items:
        raise RuntimeError("empty endpoints list")


if __name__ == "__main__":
    main()
