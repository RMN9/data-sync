import concurrent.futures as cf
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.request

from plusvibe_collect import collect as collect_plusvibe

try:
    import urllib3
except ImportError:
    urllib3 = None

SRC_A = {
    "code": "polza",
    "name": "polza",
    "list": "https://polza.ai/api/v1/models?include_providers=true",
}
SRC_B = {
    "code": "routerai",
    "name": "routerai",
    "list": "https://routerai.ru/api/v1/models",
    "detail": "https://routerai.ru/api/v1/models/%s/endpoints",
}
SRC_NAME = {SRC_A["code"]: SRC_A["name"], SRC_B["code"]: SRC_B["name"]}

METRIC_NAMES = {

    "prompt_per_million": "tok_in",
    "completion_per_million": "tok_out",
    "input_cache_read_per_million": "tok_cache",
    "input_cache_write_per_million": "tok_cache_write",
    "per_request": "req",
    "tier_min": "img",
    "video_per_second": "sec",
    "stt_per_minute": "min",

    "prompt": "tok_in",
    "completion": "tok_out",
    "input_cache_read": "tok_cache",
    "input_cache_write": "tok_cache_write",
    "image": "img",
    "seconds": "sec",
    "request": "req",
    "audio": "min",
    "characters_per_million": "min",
}

SERVICE_KEYS = {"currency", "overrides", "discount", "markup", "min_price",
                "max_price", "free", "trial"}

DRIFT = 1.0
WORKERS = 8
RETRIES = 5
RETRY_STATUSES = (429, 500, 502, 503, 504)
RETRY_BACKOFF = 1.5
UA = "snapshot/1.0"
READ_TIMEOUT = 45
SRC_A_TIMEOUT = 90
ACCEPT_ENCODING = "gzip, deflate"

POOL = None
try:
    if urllib3 is not None:
        POOL = urllib3.PoolManager(num_pools=WORKERS, maxsize=WORKERS,
                                   block=False, timeout=READ_TIMEOUT,
                                   retries=False)
except Exception:
    POOL = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "out")
os.makedirs(OUT, exist_ok=True)

STATE = os.path.join(OUT, "state.json")
EVENTS = os.path.join(OUT, "events.jsonl")
META_CACHE = os.path.join(OUT, "meta_cache.json")
META_TTL = 7 * 24 * 3600
META_MAX_PER_RUN = 120
PLUSVIBE_CONFIG = os.path.join(ROOT, "data", "plusvibe_config.json")

EVENTS_MAX_AGE = 0
MIN_EXPECTED = 100

def log(*a):
    print(*a, flush=True)

def _retryable(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in RETRY_STATUSES
    if isinstance(exc, (urllib.error.URLError, TimeoutError, OSError,
                        json.JSONDecodeError)):
        return True
    return urllib3 is not None and isinstance(exc, urllib3.exceptions.HTTPError)

def _drop_pool():
    try:
        if POOL is not None:
            POOL.clear()
    except Exception:
        pass

def get_json(url, timeout=READ_TIMEOUT, retries=None):
    attempts = RETRIES if retries is None else retries
    err = None
    for attempt in range(attempts):
        try:
            if POOL is not None:
                r = POOL.request("GET", url, retries=False, timeout=timeout,
                                 headers={"User-Agent": UA,
                                          "Accept-Encoding": ACCEPT_ENCODING})
                body = r.data
                status = r.status
                enc = (r.headers.get("Content-Encoding") or "").lower()
                if status >= 400:
                    r.release_conn()
                    raise urllib.error.HTTPError(url, status, "", {}, None)
                r.release_conn()
            else:
                req = urllib.request.Request(url, headers={
                    "User-Agent": UA,
                    "Accept-Encoding": ACCEPT_ENCODING,
                })
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    body = r.read()
                    enc = (r.headers.get("Content-Encoding") or "").lower()
            if enc == "gzip" and body[:2] == b"\x1f\x8b":
                body = gzip.decompress(body)
            return json.loads(body.decode("utf-8"))
        except Exception as e:
            if not _retryable(e):
                raise
            err = e
            _drop_pool()
        if attempt < attempts - 1:
            time.sleep(RETRY_BACKOFF * (attempt + 1))
    raise err

def metric_name(metric, units=None):
    if metric in SERVICE_KEYS:
        return None
    if metric in METRIC_NAMES:
        return METRIC_NAMES[metric]
    if units:
        u = str(units).lower()
        if "second" in u:
            return "sec"
        if "minute" in u:
            return "min"
    return None

def to_float(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None

def collect_a(prev=None):
    prev = prev or {}
    raw = get_json(SRC_A["list"], timeout=SRC_A_TIMEOUT)
    items = raw.get("data", raw) if isinstance(raw, dict) else raw
    out = {}
    for it in items:
        cid = (it.get("id") or "").strip()
        if not cid:
            continue
        prev_p = (prev.get(cid) or {})
        provs = {}
        # Максимум токенов ответа провайдера (то же поле, что в Polza listings:
        # `providers[].max_completion_tokens`). Храним отдельно от цен —
        # это не тариф, а лимит выхода: на сайте показывается после имени.
        maxes = {}
        for p in (it.get("providers") or []):
            name = p.get("name") or "auto"
            pr = p.get("pricing") or {}
            prices = {}
            for k, v in pr.items():
                s = metric_name(k)
                f = to_float(v)
                if s and f is not None:
                    prices[s] = f

            tiers = pr.get("tiers")
            if isinstance(tiers, list):
                costs = [to_float(t.get("cost_rub")) for t in tiers
                         if isinstance(t, dict)]
                costs = [c for c in costs if c is not None]
                if costs:
                    prices["img"] = min(costs)
            if prices:
                provs[name] = prices
            mc = to_float(p.get("max_completion_tokens"))
            if mc is not None and mc > 0:
                maxes[name] = int(mc)
        if not provs and prev_p:
            provs = prev_p
        arch = it.get("architecture") or {}
        out[cid] = {
            "f": {
                "n": it.get("name"),
                "t": it.get("type"),
                "c": it.get("context_length"),
                "i": ",".join(sorted(arch.get("input_modalities") or [])),
                "o": ",".join(sorted(arch.get("output_modalities") or [])),
            },
            "p": provs,
            "m": maxes,
        }
    return out

def _detail(slug):
    for attempt in range(2):
        try:
            return get_json(SRC_B["detail"] % slug)
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return {"data": {"endpoints": []}}
            if attempt < 1:
                time.sleep(1.5 * (attempt + 1))
        except Exception:
            if attempt < 1:
                time.sleep(1.5 * (attempt + 1))
    return None

def collect_b(prev):
    raw = get_json(SRC_B["list"])
    items = raw.get("data", raw) if isinstance(raw, dict) else raw
    out = {}
    failed = []

    def one(it):
        slug = (it.get("id") or "").strip()
        if not slug:
            return None
        det = _detail(slug)
        if det is None:
            return (slug, None, it)
        eps = ((det or {}).get("data") or {}).get("endpoints") or []
        provs = {}
        maxes = {}
        for ep in eps:
            name = ep.get("tag") or ep.get("provider_name") or "auto"
            pr = ep.get("pricing") or {}
            units = ep.get("pricing_units") or {}
            prices = {}
            for k, v in pr.items():
                s = metric_name(k, units.get(k))
                f = to_float(v)
                if not s or f is None:
                    continue
                u = str(units.get(k, "")).lower()
                if u in ("token", "tokens"):
                    f = f * 1e6
                prices[s] = round(f, 6)
            if prices:
                provs[name] = prices
            mc = to_float(ep.get("max_completion_tokens"))
            if mc is not None and mc > 0:
                maxes[name] = int(mc)
        return (slug, provs, it, maxes)

    with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for res in pool.map(one, items):
            if not res:
                continue
            slug, provs, it, maxes = res
            arch = it.get("architecture") or {}
            fields = {
                "n": it.get("name"),
                "t": it.get("type"),
                "c": it.get("context_length"),
                "i": ",".join(sorted(arch.get("input_modalities") or [])),
                "o": ",".join(sorted(arch.get("output_modalities") or [])),
            }
            if provs is None:

                old = (prev.get(slug) or {}).get("p") or {}
                old_m = (prev.get(slug) or {}).get("m") or {}
                if old:
                    out[slug] = {"f": fields, "p": old, "m": old_m}
                    failed.append(slug)
                    continue
                provs = {}
            out[slug] = {"f": fields, "p": provs, "m": maxes}
    if failed:
        log("src_b: detail failed for %d ids, kept previous values" % len(failed))
    return out

def flatten(blocks):
    flat = {}
    for code, data in blocks.items():
        for cid, m in data.items():
            for pn, prices in (m.get("p") or {}).items():
                for s, v in prices.items():
                    flat["%s|%s|%s|%s" % (code, cid, pn, s)] = v
    return flat

def fields_flat(blocks):
    out = {}
    for code, data in blocks.items():
        for cid, m in data.items():
            f = m.get("f") or {}
            out["%s|%s" % (code, cid)] = {
                "n": f.get("n"), "t": f.get("t"), "c": f.get("c"),
                "i": f.get("i"), "o": f.get("o"),
            }
    return out

LEGACY_AGG = {"A1": "polza", "B2": "routerai"}
LEGACY_METRIC = {
    "m1": "tok_in", "m2": "tok_out", "m3": "tok_cache", "m4": "tok_cache_write",
    "m5": "img", "m6": "sec", "m7": "req", "m8": "min",
}

def normalize_state(old_flat, old_fields, old_prov):
    flat, prov = {}, {}
    for k, v in (old_flat or {}).items():
        parts = k.split("|")
        if len(parts) != 4:
            continue
        code, cid, pn, slot = parts

        m = LEGACY_METRIC.get(slot)
        if m is None and slot not in LEGACY_METRIC:
            m = slot if slot in METRIC_NAMES.values() else None
        if not m:
            continue
        agg = LEGACY_AGG.get(code, code)
        flat["%s|%s|%s|%s" % (agg, cid, pn, m)] = v
    fields = {}
    for k, v in (old_fields or {}).items():
        parts = k.split("|")
        if len(parts) != 2:
            continue
        code, cid = parts
        fields["%s|%s" % (LEGACY_AGG.get(code, code), cid)] = v
    for code, cids in (old_prov or {}).items():
        agg = LEGACY_AGG.get(code, code)
        for cid, provs in (cids or {}).items():
            newprovs = {}
            for pn, prices in (provs or {}).items():
                np = {}
                for slot, val in (prices or {}).items():
                    m = (LEGACY_METRIC.get(slot)
                         if slot in LEGACY_METRIC
                         else (slot if slot in METRIC_NAMES.values() else None))
                    if m:
                        np[m] = val
                if np:
                    newprovs[pn] = np
            if newprovs:
                prov.setdefault(agg, {})[cid] = newprovs
    return flat, fields, prov

def diff_values(old, new, drift=DRIFT):
    out = []
    for k in set(old) & set(new):
        a, b = old[k], new[k]
        if a == b:
            continue
        try:
            pct = abs((b - a) / a * 100) if a else 999.0
        except (ZeroDivisionError, TypeError):
            pct = 999.0
        if pct >= drift or k.startswith("plusvibe|"):
            code, cid, pn, s = k.split("|", 3)
            out.append({"e": "v_upd", "g": SRC_NAME.get(code, code),
                        "c": cid, "p": pn, "m": s,
                        "a": a, "b": b})
    return out

def diff_members(old, new):
    add, rem = [], []
    for k in set(new) - set(old):
        code, cid, pn, s = k.split("|", 3)
        add.append({"e": "v_add", "g": SRC_NAME.get(code, code), "c": cid,
                    "p": pn, "m": s, "b": new[k]})
    for k in set(old) - set(new):
        code, cid, pn, s = k.split("|", 3)
        rem.append({"e": "v_del", "g": SRC_NAME.get(code, code), "c": cid,
                    "p": pn, "m": s, "a": old[k]})
    return add, rem

def diff_fields(old, new):
    add, rem, chg = [], [], []
    for k in set(new) - set(old):
        code, cid = k.split("|", 1)
        add.append({"e": "i_add", "g": SRC_NAME.get(code, code), "c": cid})
    for k in set(old) - set(new):
        code, cid = k.split("|", 1)
        rem.append({"e": "i_del", "g": SRC_NAME.get(code, code), "c": cid})
    for k in set(old) & set(new):
        if old[k] != new[k]:
            code, cid = k.split("|", 1)
            chg.append({"e": "i_upd", "g": SRC_NAME.get(code, code), "c": cid})
    return add, rem, chg

def read_events(path):
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            return [ln for ln in f.read().splitlines() if ln.strip()]
    except Exception:
        return []

def write_events(path, lines):
    kept = lines
    if EVENTS_MAX_AGE:
        cutoff = int(time.time()) - EVENTS_MAX_AGE
        kept = []
        for ln in lines:
            try:
                if int(json.loads(ln).get("t") or 0) >= cutoff:
                    kept.append(ln)
            except Exception:
                continue
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(kept) + ("\n" if kept else ""))
    os.replace(tmp, path)
    return len(kept)


# --- Эталон параметров моделей из OpenRouter + created/tools из RouterAI ---

OR_REASONING = os.path.join(ROOT, "data", "openrouter_reasoning.json")


def load_openrouter_reference():
    """Эталонные данные по уровням рассуждений из OpenRouter /api/v1/models.

    Собирается workflow openrouter-reasoning.yml в GitHub Actions (вне геоблока).
    """
    try:
        with open(OR_REASONING, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d.get("models") or {} if isinstance(d, dict) else {}
    except Exception:
        return {}


def load_meta_cache():
    try:
        with open(META_CACHE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) and isinstance(d.get("cids"), dict) else {"cids": {}}
    except Exception:
        return {"cids": {}}


def save_meta_cache(cache):
    tmp = META_CACHE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, META_CACHE)


def collect_model_meta(items_by_slug, cache):
    """Собрать created/tools из RouterAI + эталонные reasoning_info из OpenRouter.

    Уровни рассуждений (`levels`), `can_disable`, дефолты — ТОЛЬКО из эталона
    OpenRouter (`data/openrouter_reasoning.json`). Из /models и /endpoints
    берём лишь `created` и `tools`, без выдумывания шкал.
    """
    now = int(time.time())
    cids = cache["cids"]
    out = {}
    ref = load_openrouter_reference()
    todo = []
    for slug, item in items_by_slug.items():
        cid = slug.lower()
        r_ref = ref.get(cid) or {}
        ri_ref = r_ref.get("reasoning_info")
        hit = cids.get(cid)
        if hit and (now - int(hit.get("t") or 0)) < META_TTL and hit.get("ok"):
            rec = dict(hit)
            if ri_ref is not None:
                rec["reasoning"] = bool(r_ref.get("reasoning"))
                rec["reasoning_info"] = ri_ref
            out[slug] = rec
            continue
        todo.append((slug, item))
    # Ограничение на один прогон: новые модели (более свежий created) идут
    # первыми, чтобы tencent/hy4.1-flash и ему подобные не ждали нескольких
    # прогонов до прогрева кэша.
    todo.sort(key=lambda p: (int(p[1].get("created") or 0), p[0]), reverse=True)
    todo = todo[:META_MAX_PER_RUN]
    if todo:
        log("meta: opros %d modeley (cache %d, limit %d)" % (len(todo), len(cids), META_MAX_PER_RUN))

    def one(pair):
        slug, item = pair
        cid = slug.lower()
        params = set(item.get("supported_parameters") or [])
        try:
            det = _detail(slug)
            if det is not None:
                for ep in ((det.get("data") or {}).get("endpoints") or []):
                    for p in (ep.get("supported_parameters") or []):
                        if isinstance(p, str):
                            params.add(p)
        except Exception:
            pass
        r_ref = ref.get(cid) or {}
        ri_ref = r_ref.get("reasoning_info")
        if not params and ri_ref is None:
            return None
        return {
            "created": int(item.get("created") or 0) or None,
            "tools": "tools" in params or None,
            "reasoning": bool(r_ref["reasoning"]) if ri_ref is not None else None,
            "reasoning_info": ri_ref,
            "t": now,
            "ok": True,
            "slug": slug,
        }

    with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for res in pool.map(one, todo):
            if res is None:
                continue
            cids[res["slug"].lower()] = res
            out[res["slug"]] = res
    save_meta_cache(cache)
    return out


def main():
    prev = {}
    old_flat, old_fields, old_prov = {}, {}, {}
    if os.path.exists(STATE):
        try:
            with open(STATE, "r", encoding="utf-8") as f:
                prev = json.load(f)
            old_flat = prev.get("flat") or {}
            old_fields = prev.get("fields") or {}
            old_prov = prev.get("prov") or {}

            old_flat, old_fields, old_prov = normalize_state(
                old_flat, old_fields, old_prov)
            log("state: %d values, %d items" % (len(old_flat), len(old_fields)))
        except Exception as e:
            log("[warn] state not readable: %s" % e)

    meta_cache = load_meta_cache()
    old_meta = prev.get("meta") or {} if os.path.exists(STATE) else {}

    t0 = time.time()
    a = collect_a(old_prov)
    log("src_a: %d items, %.1fs" % (len(a), time.time() - t0))
    if len(a) < MIN_EXPECTED:
        log("[abort] src_a returned %d items, expected >= %d" % (len(a), MIN_EXPECTED))
        return 1
    t1 = time.time()
    b = collect_b(old_prov)
    log("src_b: %d items, %.1fs" % (len(b), time.time() - t1))
    if len(b) < MIN_EXPECTED:
        log("[abort] src_b returned %d items, expected >= %d" % (len(b), MIN_EXPECTED))
        return 1
    log("collected in %.1fs" % (time.time() - t0))

    blocks = {SRC_A["code"]: a, SRC_B["code"]: b}
    source_details = dict(prev.get("source_details") or {})
    try:
        with open(PLUSVIBE_CONFIG, encoding="utf-8") as f:
            plusvibe_config = json.load(f)
    except (OSError, ValueError):
        plusvibe_config = {}  # collect_plusvibe retains its last slice on error
    c, plusvibe_details = collect_plusvibe(get_json, plusvibe_config, prev)
    if c:
        blocks["plusvibe"] = c
    source_details["plusvibe"] = plusvibe_details
    log("plusvibe: %s, %d canonical models, %d pending" % (
        plusvibe_details["status"], len(c), len(plusvibe_details.get("pending") or [])))
    new_flat = flatten(blocks)
    new_fields = fields_flat(blocks)

    # Мета по RouterAI: /models + union /endpoints, с кэшем по cid.
    try:
        raw_b = get_json(SRC_B["list"])
        items_b = raw_b.get("data", raw_b) if isinstance(raw_b, dict) else raw_b
        items_by_slug = {
            (it.get("id") or "").strip(): it
            for it in items_b
            if isinstance(it, dict) and (it.get("id") or "").strip()
        }
        new_meta = collect_model_meta(items_by_slug, meta_cache)
    except Exception as e:
        log("[warn] meta fetch failed: %s" % e)
        new_meta = {}
    # Не затираем уже собранную мета пустым срезом.
    meta_out = dict(old_meta)
    meta_out.update(new_meta)
    # Эталон OpenRouter — источник правды по уровням рассуждений для ВСЕХ
    # моделей, независимо от кэша /endpoints и лимита META_MAX_PER_RUN.
    ref = load_openrouter_reference()
    for cid, m in ref.items():
        if not isinstance(m, dict):
            continue
        ri = m.get("reasoning_info")
        if ri is None:
            continue
        cur = dict(meta_out.get(cid) or {})
        cur["reasoning"] = bool(m.get("reasoning"))
        cur["reasoning_info"] = ri
        meta_out[cid] = cur

    events = []
    if old_flat:
        events += diff_values(old_flat, new_flat)
        add, rem = diff_members(old_flat, new_flat)
        events += add + rem
        ia, ir, iu = diff_fields(old_fields, new_fields)
        events += ia + ir + iu
        log("events: %d (v_upd %d, v_add %d, v_del %d, i_add %d, i_del %d, i_upd %d)" % (
            len(events),
            sum(1 for c in events if c["e"] == "v_upd"),
            len(add), len(rem), len(ia), len(ir), len(iu)))
    else:
        log("no previous state - baseline run, no events")

    # Old site consumers must not guess that a new source's events belong to
    # Polza/RouterAI. Only the upgraded importers recognise this event prefix.
    for event in events:
        if event.get("g") == "plusvibe":
            event["e"] = "pv_" + event["e"]
            if event.get("m"):
                event["m"] = "pv_" + event["m"]
    old_plusvibe = (prev.get("source_details") or {}).get("plusvibe") or {}
    if any(old_plusvibe.get(k) != plusvibe_details.get(k) for k in ("revision", "status")):
        events.append({"e": "pv_meta", "g": "plusvibe"})

    # Лимит выхода провайдера (`max_completion_tokens`) — отдельным разделом,
    # чтобы не смешивать с ценами: ключ `agg|cid|provider` -> число токенов.
    limits = {}
    for code, data in blocks.items():
        for cid, m in data.items():
            for pname, mc in ((m.get("m") or {}).items()):
                if isinstance(mc, (int, float)) and mc > 0:
                    limits["%s|%s|%s" % (code, cid, pname)] = int(mc)

    ts = int(time.time())
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"t": ts, "flat": new_flat, "fields": new_fields,
                   "meta": meta_out,
                   "source_details": source_details,
                   "limits": limits,
                   "prov": {code: {cid: (m.get("p") or {})
                                   for cid, m in data.items()}
                            for code, data in blocks.items()}},
                  f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, STATE)

    lines = read_events(EVENTS)
    for c in events:
        c["t"] = ts
        lines.append(json.dumps(c, ensure_ascii=False, separators=(",", ":")))
    kept = write_events(EVENTS, lines)
    log("state %d bytes, events %d lines" % (os.path.getsize(STATE), kept))
    log("t=%d" % ts)
    return 0

if __name__ == "__main__":
    sys.exit(main())
