#!/usr/bin/env python3
"""
process_ebird.py
Reads MyEBirdData.csv (eBird personal data export), rolls every observation
up to species level using the eBird/Clements taxonomy, and writes birds.json
for the website grid. Covers every country in the export (world life list);
pass --country to limit it to one country (e.g. --country IN).

How taxa are counted (same rules as eBird's own life lists):
  species                                  → counted
  subspecies / group (issf), form,
  intergrade                               → counted as their parent species
  Feral Pigeon                             → counted as Rock Pigeon (eBird rule)
  other domestic types, spuhs ("duck sp."),
  slashes ("Common/Rain Quail"), hybrids   → not counted

Usage:
    python process_ebird.py --api-key YOUR_EBIRD_API_KEY
    python process_ebird.py --api-key KEY --csv path/to/MyEBirdData.csv --out birds.json
    python process_ebird.py --api-key KEY --country IN --out birds-india.json
"""

import argparse
import csv
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import requests

EBIRD_TAXONOMY_URL  = "https://api.ebird.org/v2/ref/taxonomy/ebird"
EBIRD_COUNTRIES_URL = "https://api.ebird.org/v2/ref/region/list/country/world"

# Categories that roll up to a countable species via the taxonomy's "reportAs" field
ROLL_UP_CATEGORIES = {"issf", "form", "intergrade"}
# Categories that never count towards a life list
NOT_COUNTED        = {"domestic", "spuh", "slash", "hybrid"}
# Domestic taxa that eBird nonetheless counts (Feral Pigeon → Rock Pigeon)
COUNTABLE_DOMESTIC = {"rocpig1"}
ALL_CATEGORIES     = ["species", *sorted(ROLL_UP_CATEGORIES), *sorted(NOT_COUNTED)]


def _headers(api_key: str | None) -> dict:
    return {"X-eBirdApiToken": api_key} if api_key else {}


def fetch_taxonomy(api_key: str | None, locale: str) -> tuple[dict, dict]:
    """
    Fetch the full eBird taxonomy (all categories, not just species).
    Returns (by_sci, by_code): sciName → taxon and speciesCode → taxon.
    """
    print(f"Fetching eBird taxonomy (locale={locale})…", flush=True)
    resp = requests.get(
        EBIRD_TAXONOMY_URL,
        params={"cat": ",".join(ALL_CATEGORIES), "locale": locale, "fmt": "json"},
        headers=_headers(api_key),
        timeout=90,
    )
    resp.raise_for_status()
    taxa = resp.json()
    by_sci  = {t["sciName"]: t for t in taxa}
    by_code = {t["speciesCode"]: t for t in taxa}
    n_species = sum(1 for t in taxa if t.get("category") == "species")
    print(f"  → {len(taxa)} taxa ({n_species} species)", flush=True)
    return by_sci, by_code


def fetch_country_names(api_key: str | None) -> dict:
    """Country code → name from eBird. Falls back to codes if the call fails."""
    try:
        resp = requests.get(EBIRD_COUNTRIES_URL, headers=_headers(api_key), timeout=30)
        resp.raise_for_status()
        return {c["code"]: c["name"] for c in resp.json()}
    except Exception as e:  # names are cosmetic; never fail the build over them
        print(f"  ⚠ Could not fetch country names ({e}); using codes", flush=True)
        return {}


def resolve_species(sci: str, by_sci: dict, by_code: dict) -> tuple[dict | None, str]:
    """
    Map a CSV scientific name to its countable species taxon.
    Returns (species_taxon, category) — species_taxon is None if not countable.
    """
    tx = by_sci.get(sci)
    if tx is None:
        # Older exports / taxonomy drift: fall back to the binomial
        tx = by_sci.get(" ".join(sci.split()[:2]))
        if tx is None or tx.get("category") != "species":
            return None, "unmatched"

    cat = tx.get("category", "species")
    if cat == "species":
        return tx, cat
    if cat in ROLL_UP_CATEGORIES or tx["speciesCode"] in COUNTABLE_DOMESTIC:
        parent = by_code.get(tx.get("reportAs", ""))
        if parent and parent.get("category") == "species":
            return parent, cat
        return None, "unmatched"
    return None, cat  # domestic / spuh / slash / hybrid


def load_species(csv_path: Path, by_sci: dict, by_code: dict,
                 country: str | None) -> tuple[dict, Counter, set]:
    """
    Read the eBird CSV and aggregate observations per species.
    Returns (species_by_code, skipped_by_category, unmatched_sci_names).
    """
    print(f"Reading {csv_path}…", flush=True)
    seen: dict[str, dict] = {}
    skipped: Counter = Counter()
    unmatched: set[str] = set()
    rows = 0

    with open(csv_path, newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            cc = row.get("State/Province", "").split("-")[0].strip()
            if country and cc != country:
                continue
            sci = row.get("Scientific Name", "").strip()
            if not sci:
                continue
            rows += 1

            sp, cat = resolve_species(sci, by_sci, by_code)
            if sp is None:
                skipped[cat] += 1
                if cat == "unmatched":
                    unmatched.add(sci)
                continue

            code = sp["speciesCode"]
            date = row.get("Date", "").strip()
            entry = seen.get(code)
            if entry is None:
                entry = seen[code] = {"taxon": sp, "countries": set(), "firstSeen": date}
            if cc:
                entry["countries"].add(cc)
            if date and (not entry["firstSeen"] or date < entry["firstSeen"]):
                entry["firstSeen"] = date

    scope = f"in {country}" if country else "worldwide"
    print(f"  → {rows} observation rows, {len(seen)} species {scope}", flush=True)
    if skipped:
        print("  · not counted: " + ", ".join(f"{k} {v}" for k, v in sorted(skipped.items())), flush=True)
    if unmatched:
        print(f"  ⚠ {len(unmatched)} names not found in taxonomy:", flush=True)
        for s in sorted(unmatched)[:10]:
            print(f"      {s}", flush=True)
        if len(unmatched) > 10:
            print(f"      … and {len(unmatched) - 10} more", flush=True)
    return seen, skipped, unmatched


def build_json(seen: dict, country_names: dict, unmatched: set, country: str | None) -> dict:
    """Group species by Order → Family in taxonomic order, plus per-country totals."""
    ordered = sorted(seen.values(), key=lambda e: float(e["taxon"].get("taxonOrder", 0)))

    orders_map: dict[str, dict] = {}
    for e in ordered:
        tx = e["taxon"]
        ord_name = tx.get("order", "Unknown Order")
        fam_name = tx.get("familyComName", "Unknown Family")
        fams = orders_map.setdefault(ord_name, {})
        fam = fams.setdefault(fam_name, {
            "name":    fam_name,
            "sciName": tx.get("familySciName", ""),
            "species": [],
        })
        fam["species"].append({
            "comName":     tx["comName"],
            "sciName":     tx["sciName"],
            "speciesCode": tx["speciesCode"],
            "countries":   sorted(e["countries"]),
            "firstSeen":   e["firstSeen"],
        })

    orders_list = [
        {
            "name":     ord_name,
            "count":    sum(len(f["species"]) for f in fams.values()),
            "families": list(fams.values()),
        }
        for ord_name, fams in orders_map.items()
    ]

    per_country = Counter(c for e in seen.values() for c in e["countries"])
    countries = [
        {"code": c, "name": country_names.get(c, c), "count": n}
        for c, n in sorted(per_country.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    return {
        "generated":  datetime.now(timezone.utc).isoformat(),
        "scope":      country or "world",
        "total_seen": len(seen),
        "countries":  countries,
        "orders":     orders_list,
        "unmatched":  sorted(unmatched),
    }


def main():
    parser = argparse.ArgumentParser(description="Build birds.json from eBird export + taxonomy")
    parser.add_argument("--api-key", default=os.environ.get("EBIRD_API_KEY"), help="eBird API key")
    parser.add_argument("--csv",     default="MyEBirdData.csv", help="Path to eBird CSV export")
    parser.add_argument("--out",     default="birds.json",      help="Output JSON path")
    parser.add_argument("--country", default=None,
                        help="Limit to one country code, e.g. IN (default: all countries)")
    parser.add_argument("--locale",  default="en_IN",
                        help="eBird locale for common names (default en_IN, matches Indian eBird names)")
    args = parser.parse_args()

    if not args.api_key:
        sys.exit("Error: eBird API key required (--api-key or EBIRD_API_KEY env var)")

    csv_path = Path(args.csv)
    if not csv_path.exists():
        sys.exit(f"Error: CSV not found at {csv_path}")

    country = args.country.upper() if args.country else None
    by_sci, by_code = fetch_taxonomy(args.api_key, args.locale)
    country_names   = fetch_country_names(args.api_key)
    seen, _, unmatched = load_species(csv_path, by_sci, by_code, country)
    result = build_json(seen, country_names, unmatched, country)

    out_path = Path(args.out)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    top = ", ".join(f"{c['name']} {c['count']}" for c in result["countries"][:5])
    print(f"\n✓ Written {result['total_seen']} species across {len(result['orders'])} orders → {out_path}")
    print(f"  by country: {top}")


if __name__ == "__main__":
    main()
