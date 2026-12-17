#!/usr/bin/env python3
"""Snapshot collector for the public data repository.

Pulls public price lists from two independent aggregator APIs, normalizes them
into a flat dictionary and writes a diff of everything that moved since the
previous run. Nothing here is specific to any particular downstream consumer:
the output is a plain machine-readable dataset.

Outputs (./out/):
  state.json     - full flat state, overwritten each run
  events.jsonl   - append-only feed of changes

Every event says which source it came from, so a consumer never has to
guess which of the two aggregators moved a price:
  {"e": "v_upd", "g": "A1", "c": <item>, "p": <provider>, "m": "m2",
   "a": <old>, "b": <new>, "t": <unix ts>}
"""
import concurrent.futures as cf
import json
import os
import sys
import time
import urllib.error
import urllib.request

# ---- configuration -------------------------------------------------------

# Aggregator endpoints (public APIs, no auth required).
SRC_A = {
    "code": "A1",
    "name": "polza",
    "list": "https://polza.ai/api/v1/models?include_providers=true",
}
SRC_B = {
    "code": "B2",
    "name": "routerai",
    "list": "https://routerai.ru/api/v1/models",
    "detail": "https://routerai.ru/api/v1/models/%s/endpoints",
}
SRC_NAME = {SRC_A["code"]: SRC_A["name"], SRC_B["code"]: SRC_B["name"]}

# Служебный слот -> имя метрики, как оно приходит от этого агрегатора.
# Нужно только для записи в событие: внутри состояния слоты короткие и удобные.
SLOT_RAW = {
    SRC_A["code"]: {
        "m1": "prompt_per_million", "m2": "completion_per_million",
        "m3": "input_cache_read_per_million",
        "m4": "input_cache_write_per_million", "m5": "tier_min",
        "m6": "video_per_second", "m7": "per_request",
        "m8": "audio_per_minute", "m9": "tts_per_million_characters",
    },
    SRC_B["code"]: {
        "m1": "prompt", "m2": "completion", "m3": "input_cache_read",
        "m4": "input_cache_write", "m5": "image", "m6": "seconds",
        "m7": "request", "m8": "audio", "m9": "characters_per_million",
    },
}


def slot_name(code, slot):
    """Имя метрики агрегатора по служебному слоту (без кодов в событии)."""
    return SLOT_RAW.get(code, {}).get(slot, slot)

# Metric keys are mapped to opaque slots so that the feed stays generic.
# m1 input tokens, m2 output tokens, m3 cached read, m4 cache write,
# m5 per image, m6 per second, m7 per request, m8 per minute,
# m9 per 1k characters, m10 unknown/numeric extra.
METRIC_SLOTS = {
    "prompt_per_million": "m1",
    "prompt": "m1",
    "completion_per_million": "m2",
    "completion": "m2",
    "input_cache_read_per_million": "m3",
    "input_cache_read": "m3",
    "input_cache_write_per_million": "m4",
    "input_cache_write": "m4",
    "tier_min": "m5",
    "image": "m5",
    "seconds": "m6",
    "video_per_second": "m6",
    "per_request": "m7",
    "request": "m7",
    "stt_per_minute": "m8",
    "audio_per_minute": "m8",
    "tts_per_million_characters": "m9",
    "characters_per_million": "m9",
}
# Numeric keys that carry no price meaning and must never become slots.
SERVICE_KEYS = {"currency", "overrides", "discount", "markup", "min_price",
                "max_price", "free", "trial"}

DRIFT = 1.0          # percent; below this the move is treated as noise
WORKERS = 8          # detail requests in flight
RETRIES = 3
RETRY_STATUSES = (429, 500, 502, 503, 504)   # transient upstream failures
RETRY_BACKOFF = 1.5  # seconds; grows linearly: 1.5, 3.0, ...
UA = "snapshot/1.0"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "out")
os.makedirs(OUT, exist_ok=True)

STATE = os.path.join(OUT, "state.json")
EVENTS = os.path.join(OUT, "events.jsonl")
# История хранится бессрочно: ради неё всё и делается. Рост ~120 КБ в сутки.
EVENTS_MAX_AGE = 0
MIN_EXPECTED = 100   # sanity floor: a short response must never wipe the state


def log(*a):
    print(*a, flush=True)


def get_json(url, timeout=60, retries=None):
    """GET + parse JSON, retrying transient upstream failures.

    Aggregator APIs intermittently answer 5xx or stall mid-body; a single
    hiccup used to abort the whole run and skip a collection slot. Only
    transient conditions are retried - a 4xx that is not 429 is a genuine
    answer (bad slug, gone model) and is raised immediately.
    """
    attempts = RETRIES if retries is None else retries
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_STATUSES:
                raise
            err = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            err = e
        if attempt < attempts - 1:
            time.sleep(RETRY_BACKOFF * (attempt + 1))
    raise err


def slot(metric, units=None):
    """Map a provider metric name to an opaque slot code."""
    if metric in SERVICE_KEYS:
        return None
    if metric in METRIC_SLOTS:
        return METRIC_SLOTS[metric]
    if units:
        u = str(units).lower()
        for probe, s in (("token", "m1"), ("second", "m6"), ("minute", "m8")):
            if probe in u:
                return s
    if metric.startswith("_"):
        return None
    return "m10"


def to_float(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---- collectors ----------------------------------------------------------

def collect_a(prev=None):
    """Return {cid: {"f": {field: value}, "p": {provider: {slot: value}}}}.

    `prev` is this source's provider map from the previous run. When a model
    comes back with no parseable providers, its last known providers are kept
    instead of being dropped, so a partial upstream response cannot look like
    a mass removal.
    """
    prev = prev or {}
    raw = get_json(SRC_A["list"])
    items = raw.get("data", raw) if isinstance(raw, dict) else raw
    out = {}
    for it in items:
        cid = (it.get("id") or "").strip()
        if not cid:
            continue
        prev_p = (prev.get(cid) or {})
        provs = {}
        for p in (it.get("providers") or []):
            name = p.get("name") or "auto"
            pr = p.get("pricing") or {}
            prices = {}
            for k, v in pr.items():
                s = slot(k)
                f = to_float(v)
                if s and f is not None:
                    prices[s] = f
            # tiered media pricing: keep the entry price only
            tiers = pr.get("tiers")
            if isinstance(tiers, list):
                costs = [to_float(t.get("cost_rub")) for t in tiers
                         if isinstance(t, dict)]
                costs = [c for c in costs if c is not None]
                if costs:
                    prices["m5"] = min(costs)
            if prices:
                provs[name] = prices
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
        }
    return out


def _detail(slug):
    """Detail request. Returns None on network failure (NOT an empty list)."""
    for attempt in range(RETRIES):
        try:
            return get_json(SRC_B["detail"] % slug)
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return {"data": {"endpoints": []}}   # genuine "no endpoints"
            if attempt < RETRIES - 1:
                time.sleep(1.5 * (attempt + 1))
        except Exception:
            if attempt < RETRIES - 1:
                time.sleep(1.5 * (attempt + 1))
    return None


def collect_b(prev):
    """Return {cid: {...}}. `prev` keeps providers alive across a flaky run."""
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
            return (slug, None, it)          # explicit failure marker
        eps = ((det or {}).get("data") or {}).get("endpoints") or []
        provs = {}
        for ep in eps:
            name = ep.get("tag") or ep.get("provider_name") or "auto"
            pr = ep.get("pricing") or {}
            units = ep.get("pricing_units") or {}
            prices = {}
            for k, v in pr.items():
                s = slot(k, units.get(k))
                f = to_float(v)
                if not s or f is None:
                    continue
                u = str(units.get(k, "")).lower()
                if u in ("token", "tokens"):
                    f = f * 1e6
                prices[s] = round(f, 6)
            if prices:
                provs[name] = prices
        return (slug, provs, it)

    with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for res in pool.map(one, items):
            if not res:
                continue
            slug, provs, it = res
            arch = it.get("architecture") or {}
            fields = {
                "n": it.get("name"),
                "t": it.get("type"),
                "c": it.get("context_length"),
                "i": ",".join(sorted(arch.get("input_modalities") or [])),
                "o": ",".join(sorted(arch.get("output_modalities") or [])),
            }
            if provs is None:
                # detail request failed: reuse the providers we already know
                # so a transient outage cannot look like a mass removal.
                old = (prev.get(slug) or {}).get("p") or {}
                if old:
                    out[slug] = {"f": fields, "p": old}
                    failed.append(slug)
                    continue
                provs = {}
            out[slug] = {"f": fields, "p": provs}
    if failed:
        log("src_b: detail failed for %d ids, kept previous values" % len(failed))
    return out


# ---- normalization -------------------------------------------------------

def flatten(blocks):
    """{ "SRC|cid|provider|slot": value }"""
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


# ---- diff ----------------------------------------------------------------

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
        if pct >= drift:
            code, cid, pn, s = k.split("|", 3)
            out.append({"e": "v_upd", "agg": SRC_NAME.get(code, code),
                        "c": cid, "p": pn, "m": slot_name(code, s),
                        "a": a, "b": b})
    return out


def diff_members(old, new):
    add, rem = [], []
    for k in set(new) - set(old):
        code, cid, pn, s = k.split("|", 3)
        add.append({"e": "v_add", "agg": SRC_NAME.get(code, code), "c": cid,
                    "p": pn, "m": slot_name(code, s), "b": new[k]})
    for k in set(old) - set(new):
        code, cid, pn, s = k.split("|", 3)
        rem.append({"e": "v_del", "agg": SRC_NAME.get(code, code), "c": cid,
                    "p": pn, "m": slot_name(code, s), "a": old[k]})
    return add, rem


def diff_fields(old, new):
    add, rem, chg = [], [], []
    for k in set(new) - set(old):
        code, cid = k.split("|", 1)
        add.append({"e": "i_add", "agg": SRC_NAME.get(code, code), "c": cid})
    for k in set(old) - set(new):
        code, cid = k.split("|", 1)
        rem.append({"e": "i_del", "agg": SRC_NAME.get(code, code), "c": cid})
    for k in set(old) & set(new):
        if old[k] != new[k]:
            code, cid = k.split("|", 1)
            chg.append({"e": "i_upd", "agg": SRC_NAME.get(code, code), "c": cid})
    return add, rem, chg


# ---- events file ---------------------------------------------------------

def read_events(path):
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            return [ln for ln in f.read().splitlines() if ln.strip()]
    except Exception:
        return []


def write_events(path, lines):
    """Rewrite the feed atomically. Events are kept forever when
    EVENTS_MAX_AGE is 0, so the history can be read back at any date."""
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


# ---- main ----------------------------------------------------------------

def main():
    old_flat, old_fields, old_prov = {}, {}, {}
    if os.path.exists(STATE):
        try:
            with open(STATE, "r", encoding="utf-8") as f:
                prev = json.load(f)
            old_flat = prev.get("flat") or {}
            old_fields = prev.get("fields") or {}
            old_prov = prev.get("prov") or {}
            log("state: %d values, %d items" % (len(old_flat), len(old_fields)))
        except Exception as e:
            log("[warn] state not readable: %s" % e)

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
    new_flat = flatten(blocks)
    new_fields = fields_flat(blocks)
    log("flat: %d values" % len(new_flat))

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

    ts = int(time.time())
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"t": ts, "flat": new_flat, "fields": new_fields,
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
