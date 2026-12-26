#!/usr/bin/env python3
import datetime
import json
import os
import sys
import time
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
                "User-Agent": "python-urllib",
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
        raise RuntimeError("unexpected payload shape")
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
    print("HTTP %s, %d records" % (status, len(items)))
    if not items:
        raise RuntimeError("empty list")


if __name__ == "__main__":
    main()
