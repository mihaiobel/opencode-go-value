#!/usr/bin/env python3
"""Refresh the Artificial Analysis values in data/latest.json and print the result.

Standard library only (urllib, json, re, sys).

For each model id in the data file the matching Artificial Analysis page is looked
up, in this order (first 200 wins):

    /models/<id>   /models/<dashed-id>   /models/releases/<dashed-id>
    and the same again with a trailing -contributor / -free removed

The page embeds its model list as JSON (one entry per reasoning variant). Only the
variants of the matching release are used, never a neighbouring release. Of those
the variant with the highest Intelligence Index is taken; its name is stored as
``aa_variant`` so the choice stays visible. Values:

    aa_intelligence    Intelligence Index
    aa_speed_tps       output speed, tokens per second
    aa_cost_per_task   cost per Intelligence Index task, USD
    aa_status          ok (all three), partial (some), no_data (none or no page)

Nothing is guessed: no page or no matching release means ``no_data``. When a page
cannot be fetched or read (network trouble, blocked, layout change) the old values
are kept, unless the index version changed in the meantime, because scores of
different index versions must not be mixed. If no page at all can be read the
script fails and the data file is left alone.

One request per second. Progress goes to stderr, the JSON to stdout:

    python3 scripts/fetch_aa.py --data data/latest.json > data/latest.json.tmp
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import re
import sys
import time
import urllib.error
import urllib.request

USER_AGENT = "opencode-go-value/1.0 (+https://github.com/mihaiobel/opencode-go-value)"
MODELS_URL = "https://artificialanalysis.ai/models/"
DELAY = 1.0
TIMEOUT = 40
AA_FIELDS = ("aa_intelligence", "aa_speed_tps", "aa_cost_per_task")

_last_request = 0.0


def get(url: str) -> tuple[int | None, str | None]:
    """Throttled GET. Return (status, body); status None on network error."""
    global _last_request
    wait = DELAY - (time.monotonic() - _last_request)
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except Exception as exc:  # noqa: BLE001 - network trouble: report, keep going
        print(f"  warn: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None, None
    finally:
        _last_request = time.monotonic()


def base_slug(model_id: str) -> str:
    """AA slugs are dashed and carry no Go-only suffix: 'x-1.3-contributor' -> 'x-1-3'."""
    slug = model_id.replace(".", "-")
    while True:
        stripped = re.sub(r"-(contributor|free)$", "", slug)
        if stripped == slug:
            return slug
        slug = stripped


def candidates(model_id: str) -> list[str]:
    dashed = model_id.replace(".", "-")
    base = base_slug(model_id)
    paths = [model_id, dashed, "releases/" + dashed, base, "releases/" + base]
    return [MODELS_URL + p for p in dict.fromkeys(paths)]


def page_payload(html: str) -> str:
    """Join the page's embedded data chunks into one text."""
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', html)
    parts = []
    for chunk in chunks:
        try:
            parts.append(json.loads('"' + chunk + '"'))
        except json.JSONDecodeError:
            continue
    return "".join(parts)


def page_models(payload: str) -> list[dict]:
    """All model entries (one per reasoning variant) embedded in the page."""
    decoder = json.JSONDecoder()
    found: dict[str, dict] = {}
    for match in re.finditer(r'"(?:initialModels|models)":', payload):
        try:
            value, _ = decoder.raw_decode(payload[match.end():])
        except json.JSONDecodeError:
            continue
        if not isinstance(value, list):
            continue
        for entry in value:
            if isinstance(entry, dict) and isinstance(entry.get("slug"), str):
                found.setdefault(entry["slug"], entry)
    return list(found.values())


def _number(value, digits: int):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), digits)


def pick_variant(models: list[dict], base: str) -> dict | None:
    """Best variant of the release *base* (or a dated re-release such as base-1017)."""
    release_ok = re.compile(re.escape(base) + r"(-\d{4})?$")
    own = [m for m in models
           if release_ok.fullmatch(str((m.get("release") or {}).get("slug") or ""))]
    if not own:
        return None
    scored = [m for m in own if _number(m.get("intelligenceIndex"), 1) is not None]
    if scored:
        return max(scored, key=lambda m: m["intelligenceIndex"])
    return own[0]


def values_of(variant: dict) -> dict:
    cost = ((variant.get("intelligenceIndexCostPerTask") or {}).get("cost") or {}).get("total")
    speed = (variant.get("headline") or {}).get("outputSpeed")
    out = {
        "aa_intelligence": _number(variant.get("intelligenceIndex"), 1),
        "aa_speed_tps": _number(speed, 1),
        "aa_cost_per_task": _number(cost, 2),
    }
    have = sum(out[k] is not None for k in AA_FIELDS)
    out["aa_status"] = "ok" if have == 3 else "partial" if have else "no_data"
    out["aa_variant"] = variant.get("name") if have else None
    return out


def lookup(model_id: str):
    """Return (state, url, values, version). state: found | missing | unreadable."""
    base = base_slug(model_id)
    blocked = False
    for url in candidates(model_id):
        status, body = get(url)
        if status == 404:
            continue
        if status != 200 or not body:
            print(f"  {status} {url}", file=sys.stderr)
            blocked = True
            continue
        payload = page_payload(body)
        models = page_models(payload)
        if not models:
            print(f"  no model data in {url}", file=sys.stderr)
            return "unreadable", url, None, None
        version = re.search(r"Intelligence Index v[\d.]+", payload)
        variant = pick_variant(models, base)
        if variant is None:
            return "missing", url, None, version.group(0) if version else None
        return "found", url, values_of(variant), version.group(0) if version else None
    return ("unreadable" if blocked else "missing"), None, None, None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="fetch_aa.py",
        description="Refresh the Artificial Analysis values in the data file; JSON goes to stdout.",
    )
    parser.add_argument("--data", default="data/latest.json",
                        help="catalog to refresh (default: data/latest.json)")
    args = parser.parse_args(argv)

    with open(args.data, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    meta = data.setdefault("meta", {})
    models = data.get("models", [])

    results = {}
    versions: dict[str, int] = {}
    for model in models:
        mid = model["id"]
        state, url, values, version = lookup(mid)
        results[mid] = (state, url, values)
        if version:
            versions[version] = versions.get(version, 0) + 1
        shown = (values or {}).get("aa_intelligence")
        print(f"{mid}: {state} {shown if shown is not None else ''} {url or ''}".rstrip(),
              file=sys.stderr)

    found = sum(1 for state, _, _ in results.values() if state == "found")
    if not found:
        print("error: no Artificial Analysis page could be read, data left alone", file=sys.stderr)
        return 1

    old_version = meta.get("aa_index_version")
    new_version = max(versions, key=versions.get) if versions else old_version
    if new_version and new_version.startswith("Intelligence"):
        new_version = "Artificial Analysis " + new_version
    version_changed = bool(old_version) and new_version != old_version

    empty = {"aa_intelligence": None, "aa_speed_tps": None, "aa_cost_per_task": None,
             "aa_status": "no_data", "aa_variant": None}
    urls = []
    for model in models:
        state, url, values = results[model["id"]]
        if state == "found":
            model.update(values)
            urls.append(url)
        elif state == "missing" or version_changed:
            model.update(empty)
        # unreadable on an unchanged index version: keep what is there
        if model.get("aa_variant") is None:
            model.pop("aa_variant", None)
        # keep "free" (and what follows it) at the end, as fetch_go.py writes it
        for key in ("free", "excluded_reason"):
            if key in model:
                model[key] = model.pop(key)

    meta["aa_index_version"] = new_version
    meta["aa_as_of"] = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
    kept = [u for u in meta.get("source_urls", []) if not u.startswith(MODELS_URL)]
    meta["source_urls"] = kept + urls

    ok = sum(1 for m in models if m.get("aa_status") == "ok")
    print(f"{found} pages read, {ok} of {len(models)} models with full data, {new_version}",
          file=sys.stderr)
    json.dump(data, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
