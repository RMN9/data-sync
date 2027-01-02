"""Public PlusVibe text prices. No API key and no requests from the web server.

Only explicit source-ID -> existing canonical-ID mappings enter the price feed.
Unmapped records remain in source_details for review; no fuzzy matching is done.
"""
import copy
import hashlib
import json
import math
import re
import time

SOURCE = "plusvibe"
PRICE_FIELDS = {
    "inputRub": "tok_in", "outputRub": "tok_out",
    "cachedInputRub": "tok_cache", "cachedWriteInputRub": "tok_cache_write",
    "requestFeePerRequest": "req",
}
MODALITIES = {"текст": "text", "изображение": "image", "аудио": "audio"}


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (ValueError, TypeError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def modalities(values):
    return sorted({MODALITIES.get(str(x).lower(), str(x).lower()) for x in values})


def billing(variant):
    """Keep request fees, minimum charges and context tiers distinct."""
    out = {"currency": "RUB", "token_unit": 1000000}
    for source, target in (
        ("requestFeePerRequest", "request_fee_rub"),
        ("minChargePerRequest", "minimum_charge_rub"),
        ("cachedWriteInputRub", "cache_write_rub"),
        ("cachedWriteInput1hRub", "cache_write_1h_rub"),
    ):
        value = number(variant.get(source))
        if value is not None:
            currency_key = "requestFeeCurrency" if source == "requestFeePerRequest" else "minChargeCurrency"
            if source in ("requestFeePerRequest", "minChargePerRequest") and variant.get(currency_key, "RUB") != "RUB":
                raise ValueError("unsupported request-charge currency")
            out[target] = value
    tiers = variant.get("contextTiers") or []
    if not isinstance(tiers, list):
        raise ValueError("contextTiers must be an array")
    if tiers:
        out["context_tiers"] = []
        for tier in tiers:
            if not isinstance(tier, dict) or not number(tier.get("minContextTokens")):
                raise ValueError("invalid context tier")
            clean = {k: number(tier[k]) for k in (
                "minContextTokens", "inputRub", "outputRub", "cachedInputRub",
                "cachedWriteInputRub", "cachedWriteInput1hRub",
            ) if k in tier}
            if any(v is None for v in clean.values()):
                raise ValueError("invalid context-tier price")
            out["context_tiers"].append(clean)
    for source, target in (
        ("claudeCodeOnly", "claude_code_only"), ("gate", "gate"),
        ("ignoresMaxTokens", "ignores_max_tokens"),
        ("imageInput", "image_input"), ("imageInputNote", "image_input_note"),
    ):
        if variant.get(source) is not None:
            out[target] = variant[source]
    return out


def parse_catalog(raw, config):
    if not isinstance(raw, list):
        raise ValueError("catalog must be an array")
    aliases = config["aliases"]
    blocks, models, pending = {}, {}, []
    text_count = 0
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("invalid model record")
        caps = item.get("caps") or {}
        if item.get("kind") not in (None, "text") or "text" not in modalities(caps.get("modalitiesOut") or []):
            continue
        text_count += 1
        source_id = str(item.get("apiModel") or item.get("model") or "").strip()
        if not source_id or "|" in source_id:
            raise ValueError("invalid source model ID")
        candidates = {aliases[key] for key in (source_id, str(item.get("model") or "")) if key in aliases}
        if len(candidates) > 1:
            raise ValueError("conflicting explicit model mappings")
        cid = next(iter(candidates), None)
        if not cid:
            # Retain discovery/prices, but not volatile speed/uptime counters:
            # metrics must not trigger a full website rebuild every poll.
            keys = set(PRICE_FIELDS) | {
                "pinAs", "addressAs", "providerAlias", "provider", "label",
                "maxContext", "maxOutput", "currency", "isDefault",
                "minChargePerRequest", "minChargeCurrency", "requestFeeCurrency",
                "cachedWriteInput1hRub", "contextTiers", "claudeCodeOnly", "gate",
                "ignoresMaxTokens", "imageInput", "imageInputNote",
            }
            pending.append({"model": item.get("model"), "apiModel": source_id,
                            "label": item.get("displayLabel"),
                            "variants": [{k: v for k, v in variant.items() if k in keys}
                                         for variant in item.get("variants", []) if isinstance(variant, dict)]})
            continue
        if not isinstance(cid, str) or "|" in cid or not re.fullmatch(r"[a-z0-9][a-z0-9._/-]*", cid):
            raise ValueError("invalid canonical mapping")
        if cid in models:
            raise ValueError("two source records map to one canonical model")
        providers, prices, limits = {}, {}, {}
        variants = item.get("variants")
        if not isinstance(variants, list) or not variants:
            raise ValueError("model variants are missing")
        for variant in variants:
            if not isinstance(variant, dict):
                raise ValueError("invalid variant")
            if variant.get("currency", "RUB") != "RUB":
                raise ValueError("unsupported token currency")
            route = str(variant.get("pinAs") or variant.get("addressAs") or "").strip()
            pname = str(variant.get("providerAlias") or variant.get("provider") or route.partition(":")[2]).strip()
            if not pname or not route or "|" in pname or "|" in route:
                raise ValueError("variant has no stable pinned route")
            pp = {metric: number(variant.get(field)) for field, metric in PRICE_FIELDS.items()}
            if pp["tok_in"] is None or pp["tok_out"] is None:
                raise ValueError("text variant has no finite RUB token prices")
            if variant.get("requestFeePerRequest") is not None and pp["req"] is None:
                raise ValueError("invalid per-request fee")
            pp = {k: v for k, v in pp.items() if v is not None}
            desc = {
                "model_alias": route,
                "display_name": str(variant.get("label") or pname).replace(" · по умолчанию", ""),
                "billing": billing(variant),
                "quant": str(variant.get("quantization") or ""),
                "context": number(variant.get("maxContext")),
                "max_out": number(variant.get("maxOutput")),
                "source_type": variant.get("sourceType"),
                "stores_data_in_russia": variant.get("stores_data_in_russia"),
            }
            if pname in providers:
                # The bare/default and explicitly pinned addresses can describe
                # the same channel. A conflicting tariff must not win by order.
                previous = providers[pname]
                if (previous["model_alias"] != route or prices[pname] != pp
                        or previous["billing"] != desc["billing"]):
                    raise ValueError("conflicting duplicate channel")
                for limit in ("context", "max_out"):
                    known = [n for n in (previous.get(limit), desc.get(limit)) if n]
                    if known:
                        previous[limit] = min(known)
                if previous.get("max_out"):
                    limits[pname] = int(previous["max_out"])
                continue
            providers[pname], prices[pname] = desc, pp
            if desc["max_out"]:
                limits[pname] = int(desc["max_out"])
        models[cid] = {"model_alias": source_id, "providers": providers}
        blocks[cid] = {
            "f": {"n": str(item.get("displayLabel") or source_id), "t": "text",
                  "c": int(number(caps.get("contextWindow")) or 0),
                  "i": ",".join(modalities(caps.get("modalitiesIn") or ["text"])),
                  "o": "text"},
            "p": prices, "m": limits,
        }
    if text_count < config.get("min_text_models", 40) or not models:
        raise ValueError("catalog coverage below the safe minimum")
    details = {"models": models, "pending": pending, "text_count": text_count,
               "catalog_url": config["catalog_url"], "schema": 1}
    revision_data = {"details": details, "prices": {cid: m["p"] for cid, m in blocks.items()}}
    details["revision"] = hashlib.sha256(json.dumps(revision_data, ensure_ascii=False,
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return blocks, details


def collect(get_json, config, previous, now=None):
    now = int(time.time()) if now is None else int(now)
    old = (previous.get("source_details") or {}).get(SOURCE) or {}
    try:
        raw = get_json(config["catalog_url"], timeout=45, retries=2)
        blocks, details = parse_catalog(raw, config)
        if old.get("models") and len(blocks) < len(old["models"]) * config.get("min_coverage_ratio", 0.75):
            raise ValueError("mapped model coverage dropped unexpectedly")
        if old.get("text_count") and details["text_count"] < old["text_count"] * config.get("min_coverage_ratio", 0.75):
            raise ValueError("source model coverage dropped unexpectedly")
        details.update(status="ok", last_success=now)
        return blocks, details
    except Exception as error:
        # Rebuild the last complete slice, including limits and conditions.
        # Never turn a timeout, schema break or partial catalog into deletions.
        blocks = {}
        for key, fields in (previous.get("fields") or {}).items():
            if not key.startswith(SOURCE + "|"):
                continue
            cid = key.split("|", 1)[1]
            pp = copy.deepcopy(((previous.get("prov") or {}).get(SOURCE) or {}).get(cid) or {})
            limits = {p: v for key2, v in (previous.get("limits") or {}).items()
                      if key2.startswith(SOURCE + "|" + cid + "|")
                      for p in [key2.split("|", 2)[2]]}
            blocks[cid] = {"f": copy.deepcopy(fields), "p": pp, "m": limits}
        details = copy.deepcopy(old)
        details.update(status="stale" if blocks else "unavailable", error_type=type(error).__name__)
        return blocks, details
