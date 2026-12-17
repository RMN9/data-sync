#!/usr/bin/env python3
"""Collects a public consumption ranking for three windows: day, week, month.

Data comes from the public JSON endpoint that backs the ranking page. No auth,
no keys, direct connection only. Transport: curl when available, otherwise a
minimal TLS client on raw sockets — no third-party packages required.

Per window the script records, for every model that can be matched to a local
catalog: its position, its consumption volume in the unit the source reports
(tokens, characters, hours, images) and the change against the previous window.

Result (data/usage.json):

    {"updated_at": "...", "default_period": "day", "count": 347,
     "periods": {"day": {"as_of": ..., "models": {id: {rank, pos, score,
                 label, growth_pct, unit, value}}}, "week": {...}, "month": {...}}}

Free entries, service routers and `~*` aliases are dropped. When a window
fails the script exits non-zero and leaves the previous file untouched, so a
bad run can never publish a partial snapshot.

Usage:
    python3 -B scripts/trends.py
    python3 -B scripts/trends.py --dry-run
    python3 -B scripts/trends.py --periods week --print 50
"""

import sys

sys.dont_write_bytecode = True

import argparse
import gzip
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))

URL_PAGE = "https://openrouter.ai/rankings?view=%s"
URL_DATA = "https://openrouter.ai/api/frontend/v1/public/stats/rankings/models?view=%s"
URL_INDEX = "https://openrouter.ai/api/v1/models"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

PERIODS = ("day", "week", "month")
FREE_RX = re.compile(r"(?::free\b|\(free\)|\[free\])", re.I)
VARIANT_RX = re.compile(r":([a-z0-9_-]+)$")
UNIT_TEXT = "tokens"
UNIT_CHARS = "characters"
UNIT_HOURS = "hours"
UNIT_IMAGES = "images"


# ----------------------------------------------------------------------- HTTP
def curl_available():
    return shutil.which("curl") is not None


def http_get_curl(url, timeout=180):
    """GET through the system curl: a raw-socket TLS client occasionally
    truncated large reads, curl does not."""
    args = ["curl", "-sS", "--connect-timeout", "15",
            "--max-time", str(min(int(timeout), 60)), "-o", "-",
            "-w", "\n%{http_code}", url]
    try:
        res = subprocess.run(args, capture_output=True, timeout=timeout + 20)
    except (OSError, subprocess.SubprocessError) as exc:
        return 0, b"", ("curl failed: %s" % exc)
    out = res.stdout
    idx = out.rfind(b"\n")
    code = out[idx + 1:].strip() if idx >= 0 else b""
    body = out[:idx] if idx >= 0 else out
    try:
        status = int(code or 0)
    except ValueError:
        status = 0
    return status, body, (res.stderr or b"").decode("utf-8", "replace")[:300]


def http_get_socket(url, timeout=180):
    """Minimal direct GET on raw sockets, HTTP/1.1 with Connection: close."""
    p = urlparse(url)
    host, port = p.hostname, p.port or (443 if p.scheme == "https" else 80)
    path = p.path or "/"
    if p.query:
        path += "?" + p.query
    last = None
    for attempt in range(3):
        try:
            sock = socket.create_connection((host, port), timeout=timeout)
            if p.scheme == "https":
                ctx = ssl.create_default_context()
                sock = ctx.wrap_socket(sock, server_hostname=host)
            sock.settimeout(timeout)
            req = ("GET %s HTTP/1.1\r\nHost: %s\r\nUser-Agent: %s\r\n"
                   "Accept: text/html,application/json;q=0.9,*/*;q=0.8\r\n"
                   "Accept-Language: en-US,en;q=0.8\r\n"
                   "Accept-Encoding: identity\r\nConnection: close\r\n\r\n") % (path, host, UA)
            sock.sendall(req.encode("ascii"))
            chunks, head_done, body = [], False, b""
            while True:
                part = sock.recv(65536)
                if not part:
                    break
                chunks.append(part)
            sock.close()
            blob = b"".join(chunks)
            hdr, _, body = blob.partition(b"\r\n\r\n")
            first = hdr.split(b"\r\n", 1)[0].decode("iso-8859-1", "replace")
            try:
                status = int(first.split(" ")[1])
            except (IndexError, ValueError):
                status = 0
            if "content-encoding: gzip" in hdr.decode("iso-8859-1", "replace").lower():
                body = gzip.decompress(body)
            return status, body, ""
        except (OSError, ssl.SSLError) as exc:
            last = exc
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
    return 0, b"", str(last)


def http_get_retry(url, timeout=180, transport="auto"):
    """GET with three attempts. Returns (status, body, note)."""
    last = (0, b"", "")
    for attempt in range(3):
        if transport in ("auto", "curl") and curl_available():
            status, body, note = http_get_curl(url, timeout)
        else:
            status, body, note = http_get_socket(url, timeout)
        if status == 200:
            return status, body, note
        last = (status, body, note)
        if attempt < 2:
            time.sleep(1.5 * (attempt + 1))
    return last


# ---------------------------------------------------------------- normalize
def fmt_human(value, unit):
    if unit == UNIT_TEXT:
        for div, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
            if value >= div:
                return "%.1f%s" % (value / div, suf)
        return "%.0f" % value
    if unit == UNIT_CHARS:
        for div, suf in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
            if value >= div:
                return "%.1f%s" % (value / div, suf)
        return "%.0f" % value
    if unit == UNIT_HOURS:
        return "%.0f h" % value
    return "%.0f" % value


def volume_and_unit(row):
    tokens = float(row.get("total_prompt_tokens") or 0) + float(row.get("total_completion_tokens") or 0)
    chars = float(row.get("total_native_tokens_reasoning") or 0)
    seconds = float(row.get("total_native_tokens_cached") or 0)
    images = float(row.get("total_native_tokens_completion") or 0)
    metric = float(row.get("rankingMetricValue") or 0)
    if chars > 0 and metric <= 0:
        return chars, UNIT_CHARS
    if seconds > 0 and metric <= 0:
        return seconds / 3600.0, UNIT_HOURS
    if metric > 0:
        return metric, UNIT_TEXT
    if images > 0:
        return images, UNIT_IMAGES
    return 0.0, UNIT_TEXT


def base_permaslug(perm):
    return VARIANT_RX.sub("", str(perm or "").strip())


def parse_period(payload):
    """Ranking rows -> {base_permaslug: row with the largest volume}."""
    data = payload.get("data") if isinstance(payload, dict) and "data" in payload else payload
    if not isinstance(data, list) or not data:
        raise SystemExit("unexpected response: no ranking rows")
    best = {}
    dates = []
    for row in data:
        perm = str(row.get("model_permaslug") or "").strip()
        variant = str(row.get("variant") or "").strip().lower()
        if not perm or variant == "free" or FREE_RX.search(perm):
            continue
        if row.get("date"):
            dates.append(str(row["date"]))
        base = base_permaslug(perm)
        if base.lower().startswith("openrouter/"):
            continue
        cur = best.get(base)
        if cur is None or float(row.get("rankingMetricValue") or 0) > float(cur.get("rankingMetricValue") or 0):
            best[base] = row
    as_of = max(dates) if dates else ""
    return best, as_of


_INDEX_CACHE = {}


def load_index(timeout, transport="auto"):
    """canonical slug -> id, from the public model index."""
    status, raw, _ = http_get_retry(URL_INDEX, timeout=timeout, transport=transport)
    if status != 200:
        raise SystemExit("model index unavailable: HTTP %s" % status)
    data = json.loads(raw.decode("utf-8"))
    items = data.get("data") if isinstance(data, dict) else data
    plain, variant = [], []
    for m in items or []:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "").strip()
        if not mid:
            continue
        (variant if ":" in mid else plain).append(m)
    mapping, ids = {}, {}
    for group in (plain, variant):
        for m in group:
            mid = str(m.get("id") or "").strip()
            base_id = base_permaslug(mid)
            ids[mid.lower()] = mid
            for key in (m.get("canonical_slug"), mid):
                key = str(key or "").strip()
                if not key:
                    continue
                mapping.setdefault(key.lower(), base_id)
                mapping.setdefault(base_permaslug(key).lower(), base_id)
    _INDEX_CACHE["map"] = mapping
    _INDEX_CACHE["ids"] = ids
    _INDEX_CACHE["raw"] = items
    return mapping, ids


def load_cached_index():
    """Rebuild the slug/id maps from the local copy written by save_index()."""
    path = os.path.join(default_out_dir(), "index.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            blob = json.load(fh)
    except (OSError, ValueError):
        return None
    items = blob.get("models") or []
    if not items:
        return None
    plain, variant = [], []
    for m in items:
        mid = str(m.get("id") or "").strip()
        if not mid:
            continue
        (variant if ":" in mid else plain).append(m)
    mapping, ids = {}, {}
    for group in (plain, variant):
        for m in group:
            mid = str(m.get("id") or "").strip()
            base_id = base_permaslug(mid)
            ids[mid.lower()] = mid
            for key in (m.get("canonical_slug"), mid):
                key = str(key or "").strip()
                if not key:
                    continue
                mapping.setdefault(key.lower(), base_id)
                mapping.setdefault(base_permaslug(key).lower(), base_id)
    return mapping, ids


def save_index(items):
    """Keep a local copy of the public index so a later run can work without
    the source being reachable. Store the fields the ranking needs only."""
    if not items:
        return None
    slim = []
    for m in items:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "").strip()
        if not mid:
            continue
        arch = m.get("architecture") or {}
        slim.append({
            "id": mid,
            "canonical_slug": m.get("canonical_slug"),
            "name": m.get("name"),
            "context_length": m.get("context_length"),
            "pricing": m.get("pricing"),
            "input_modalities": arch.get("input_modalities"),
            "output_modalities": arch.get("output_modalities"),
        })
    path = os.path.join(default_out_dir(), "index.json")
    write_atomic(path, {"t": int(time.time()), "count": len(slim), "models": slim})
    return path


def load_ids(site_dir):
    """Local catalog when present, otherwise what the index already gave us."""
    path = os.path.join(site_dir, "data", "catalog.json")
    if not os.path.isfile(path):
        alt = os.path.join(ROOT, "data", "catalog.json")
        if os.path.isfile(alt):
            path = alt
        else:
            return _INDEX_CACHE.get("ids") or {}
    with open(path, "r", encoding="utf-8") as fh:
        catalog = json.load(fh)
    ids = {}
    for m in catalog if isinstance(catalog, list) else catalog.get("models", []):
        cid = str(m.get("id") or "").strip()
        if cid:
            ids[cid.lower()] = cid
    return ids


def match_cid(slug, ids):
    low = str(slug or "").strip().lower()
    if not low:
        return None
    if low in ids:
        return ids[low]
    bare = low.lstrip("~")
    if bare in ids:
        return ids[bare]
    return None


def growth_pct(row):
    ch = row.get("change")
    if ch is None:
        return None
    try:
        pct = float(ch) * 100.0
    except (TypeError, ValueError):
        return None
    if pct != pct:
        return None
    return int(round(pct))


def build_period(rows, perm_map, ids, top=0):
    picked = []
    for base, row in rows.items():
        perm = str(row.get("model_permaslug") or "").strip()
        slug = perm_map.get(perm.lower()) or perm_map.get(base.lower()) or base_permaslug(perm)
        if not slug:
            continue
        low = slug.lower()
        if FREE_RX.search(low) or low.startswith("~") or low.startswith("openrouter/"):
            continue
        if "openrouter" in low:
            continue
        cid = match_cid(slug, ids)
        if not cid:
            continue
        value, unit = volume_and_unit(row)
        if value <= 0:
            continue
        picked.append((cid, row, value, unit))
    picked.sort(key=lambda x: x[2], reverse=True)
    if not picked:
        raise SystemExit("no ranking row matched the local catalog")
    if top and top > 0:
        picked = picked[:top]
    best_value = picked[0][2]
    models = {}
    for i, (cid, row, value, unit) in enumerate(picked, 1):
        models[cid] = {
            "rank": i,
            "pos": i,
            "score": round(value / best_value, 4) if best_value else 0.0,
            "label": fmt_human(value, unit),
            "growth_pct": growth_pct(row),
            "unit": unit,
            "value": round(value, 3),
        }
    return models, len(rows)


def write_atomic(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".u_", suffix=".json", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=1, sort_keys=False)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def default_out_dir():
    env = os.environ.get("SYNC_OUT_DIR")
    if env and os.path.isdir(env):
        return env
    root = os.path.dirname(ROOT)
    if os.path.isdir(os.path.join(root, ".github")):
        return os.path.join(root, "data")
    return os.path.join(ROOT, "data")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Public consumption ranking for day/week/month")
    ap.add_argument("--out-dir", default=None, help="output directory (default ./data)")
    ap.add_argument("--out", default=None, help="output file (default <out-dir>/usage.json)")
    ap.add_argument("--catalog", default=None, help="local catalog.json used to match ids")
    ap.add_argument("--periods", default="day,week,month", help="comma separated: day,week,month")
    ap.add_argument("--top", type=int, default=0, help="keep only N models (0 = all)")
    ap.add_argument("--print", dest="show", type=int, default=15, help="rows to print")
    ap.add_argument("--timeout", type=int, default=180, help="request timeout, sec")
    ap.add_argument("--transport", default="auto", choices=("auto", "curl", "socket"),
                    help="HTTP transport: auto / curl / socket")
    ap.add_argument("--dry-run", action="store_true", help="do not write the file")
    ap.add_argument("--no-page-check", action="store_true",
                    help="skip the HTML page request (saves traffic)")
    args = ap.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass

    periods = [p.strip().lower() for p in str(args.periods).split(",") if p.strip()]
    bad = [p for p in periods if p not in PERIODS]
    if bad:
        raise SystemExit("unknown period(s): %s (available: %s)" % (", ".join(bad), ", ".join(PERIODS)))

    out_path = os.path.abspath(args.out) if args.out else os.path.join(default_out_dir(), "usage.json")
    started = time.time()

    # Прокси не используем никогда; curl читает эти переменные сам — гасим их.
    for v in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "SYNC_PROXY"):
        os.environ.pop(v, None)

    print("transport: %s (direct, no proxy)" % args.transport)
    print("periods: %s" % ", ".join(periods))

    try:
        perm_map, ids = load_index(args.timeout, transport=args.transport)
        print("index: %d slug mappings, %d ids" % (len(perm_map), len(ids)))
        saved = save_index(_INDEX_CACHE.get("raw"))
        if saved:
            print("index copy: %s" % saved)
    except (OSError, ssl.SSLError) as exc:
        cached = load_cached_index()
        if not cached:
            raise SystemExit("no connection to %s: %s — %s left untouched"
                             % (URL_INDEX, exc, os.path.basename(out_path)))
        perm_map, ids = cached
        print("[warn] index unreachable (%s), using local copy: %d ids"
              % (str(exc)[:60], len(ids)))

    if args.catalog:
        with open(args.catalog, "r", encoding="utf-8") as fh:
            catalog = json.load(fh)
        local = {}
        for m in catalog if isinstance(catalog, list) else catalog.get("models", []):
            cid = str(m.get("id") or "").strip()
            if cid:
                local[cid.lower()] = cid
        if local:
            ids = local
            print("catalog: %d ids (%s)" % (len(ids), args.catalog))

    result = {
        "updated_at": datetime.now(timezone(timedelta(hours=3))).replace(microsecond=0).isoformat(),
        "default_period": periods[0],
        "count": 0,
        "periods": {},
    }
    failed = False
    for period in periods:
        try:
            if not args.no_page_check:
                status, page, _ = http_get_retry(URL_PAGE % period, timeout=args.timeout,
                                                 transport=args.transport)
                if status != 200:
                    print("  %s: page not available (HTTP %s)" % (period, status))
                    failed = True
                    continue
            status, raw, _ = http_get_retry(URL_DATA % period, timeout=args.timeout,
                                            transport=args.transport)
            if status != 200:
                print("  %s: data not available (HTTP %s)" % (period, status))
                failed = True
                continue
            rows, as_of = parse_period(json.loads(raw.decode("utf-8")))
            models, total = build_period(rows, perm_map, ids, args.top)
        except (OSError, ssl.SSLError) as exc:
            print("  %s: network error: %s" % (period, exc))
            failed = True
            continue
        result["periods"][period] = {
            "as_of": as_of,
            "ranked_total": total,
            "count": len(models),
            "models": models,
        }
        print("  %s: rows %d, ranked 1..%d, as of %s"
              % (period, total, len(models), as_of))

    if not result["periods"]:
        raise SystemExit("no period collected — %s left untouched" % os.path.basename(out_path))
    default_block = result["periods"].get(result["default_period"]) or list(result["periods"].values())[0]
    result["count"] = len(default_block["models"])

    for period, block in result["periods"].items():
        show = min(args.show, len(block["models"]))
        print("\ntop-%d (%s):" % (show, period))
        for cid, info in list(block["models"].items())[:show]:
            growth = "" if info["growth_pct"] is None else " %+d%%" % info["growth_pct"]
            print("#%-2d  %-52s %-16s%s" % (info["rank"], cid, info["label"], growth))

    if args.dry_run:
        print("\n--dry-run: %s unchanged" % out_path)
        return 0
    if failed and len(result["periods"]) < len(periods):
        print("\nnot all periods collected — file NOT rewritten")
        return 1
    write_atomic(out_path, result)
    print("\nwritten: %s (%.1f KB, %.1fs)" % (
        out_path, os.path.getsize(out_path) / 1024.0, time.time() - started))
    return 0


if __name__ == "__main__":
    sys.exit(main())
