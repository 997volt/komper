#!/usr/bin/env python3
"""Harvest GPU listings and per-chip specs.

Two stores, two very different mechanisms:
  morele  schema.org ItemList on the category page. Server-side pagination does
          not work there, so one page yields 30 products.
  x-kom   product tiles inside window.__INITIAL_STATE__. Paginates properly.

Specs come from a morele product page, one request per chip, and are cached in
data/gpus.csv - a chip whose specs are already known costs no request.

Outputs:
  data/prices.json              every listing seen, with price and stock
  data/history/YYYY-MM.jsonl    cheapest price per store+chip, appended
  data/gpus.csv                 one row per chip + VRAM (merged, never truncated)

Nothing here is scheduled or retried. Run by hand or from a timer.

    python3 tools/harvest.py --pages 1 --xkom-pages 4
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import re
import statistics
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# Identifies itself, as PLAN.md section 10 promises. A named crawler with a
# contact URL is more likely to be emailed than silently blocked - and being
# blockable is the price of being honest about what this is.
UA = "Komper/0.1 (+https://komper-git.pages.dev/metodologia/)"
CATEGORY = "https://www.morele.net/kategoria/karty-graficzne-12/"
XKOM_CATEGORY = "https://www.x-kom.pl/g-5/c/345-karty-graficzne.html"
SFERIS_CATEGORY = "https://www.sferis.pl/karty-graficzne-2889"
LD = re.compile(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S)

CHIP = re.compile(
    r"\b(Radeon RX \d{4}(?: XT| GRE)?"
    r"|GeForce RTX \d{4}(?: Ti| SUPER)?"
    r"|Arc [AB]\d{3})\b",
    re.I,
)
# sferis writes memory as "12G" where morele writes "12GB"; "GB?" accepts
# both while still refusing "4GD6" or "128BIT".
VRAM = re.compile(r"\b(\d{1,2})\s?GB?D?\b", re.I)

# Polish attribute names -> our columns
SPEC_MAP = {
    "procesory strumieniowe": "shaders",
    "taktowanie rdzenia w trybie boost": "boost_mhz",
    "szyna danych": "bus_bits",
    "taktowanie pamięci": "mem_mhz",
    "rekomendowana moc zasilacza": "psu_w",
    "długość karty": "length_mm",
    "ilość pamięci ram": "vram_gb",
}


def fetch(url: str, timeout: int = 30) -> str:
    """Fetch a page, asking for compression.

    Both stores serve gzip and urllib does not request it by default: the morele
    category page is 1.2 MB uncompressed and 95 KB compressed. Same number of
    requests, ~12x less data - which is the part of politeness we can actually
    control, since the 30-products-per-page cap is fixed server-side.
    """
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept-Language": "pl-PL,pl;q=0.9",
            "Accept-Encoding": "gzip",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = gzip.decompress(raw)
    return raw.decode("utf-8", "ignore")


def ld_blocks(html: str):
    for block in LD.findall(html):
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        yield from (data if isinstance(data, list) else [data])


def number(value) -> float | None:
    match = re.search(r"-?\d+(?:[.,]\d+)?", str(value or "").replace(" ", ""))
    return float(match.group(0).replace(",", ".")) if match else None


# Canonical casing per token. Slugs arrive entirely lowercase, product names do
# not, and the two must produce the same key or one chip becomes two.
CASE = {
    "geforce": "GeForce", "radeon": "Radeon", "arc": "Arc",
    "rtx": "RTX", "rx": "RX", "gtx": "GTX", "gt": "GT",
    "ti": "Ti", "super": "SUPER", "xt": "XT", "gre": "GRE", "xtx": "XTX",
}


def normalise_chip(raw: str) -> str:
    words = [CASE.get(w.lower(), w) for w in raw.strip().split()]
    out = " ".join(words)
    # slug form "arc b580" -> "Arc B580"
    out = re.sub(r"\b([ab])(\d{3})\b", lambda m: m.group(1).upper() + m.group(2), out)
    return re.sub(r"\s+", " ", out)


# Calibration constant per architecture family. Single source of truth: both the
# harvest path and tools/specs.py read this, because two copies drifted once and
# left six chips calibrated at 1.00 regardless of their architecture.
ARCH_EFF = {
    "Blackwell": 1.00, "Ada": 1.00, "Ampere": 1.00, "Turing": 1.00,
    "RDNA4": 1.45, "RDNA3": 1.30, "RDNA2": 1.15, "Battlemage": 0.78,
}

# Numeric columns, normalised on write so the CSV reads as data rather than as
# a float dump: 4608.0 and 4608 are the same number but only one is pleasant to
# read and grep. Both writers go through as_int().
NUMERIC_FIELDS = (
    "vram_gb", "shaders", "boost_mhz", "bus_bits", "mem_mhz",
    "psu_w", "length_mm", "arch_eff", "perf_adj",
)


def as_int(value):
    """Integral values become ints; everything else is left alone."""
    if value is None or value == "":
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return value
    return int(number) if number.is_integer() else number


# Column order of data/gpus.csv. tools/specs.py writes with the same list.
ROW_FIELDS = [
    "key", "chip", "vram_gb", "arch", "shaders", "boost_mhz", "bus_bits",
    "mem_mhz", "psu_w", "length_mm", "arch_eff", "perf_adj", "note",
]


def key_of(chip: str, vram: int) -> str:
    return re.sub(r"[^a-z0-9]+", "-", f"{chip} {vram}gb".lower()).strip("-")


def arch_of(chip: str) -> str:
    """Label the architecture. Every RTX 30xx was being called Ada, which is a
    mislabel that only shows up once the calibration constants diverge."""
    if "Radeon" in chip:
        number = int(chip.split()[2])
        if number >= 9000:
            return "RDNA4"
        if number >= 7000:
            return "RDNA3"
        if number >= 6000:
            return "RDNA2"
        return "RDNA1"
    if "RTX" in chip:
        gen = int(re.search(r"\d{4}", chip).group(0))
        if gen >= 5000:
            return "Blackwell"
        if gen >= 4000:
            return "Ada"
        if gen >= 3000:
            return "Ampere"
        return "Turing"
    if "Arc" in chip:
        return "Battlemage" if chip.split()[-1].upper().startswith("B") else "Alchemist"
    return "?"


def sweep(page: int) -> list[dict]:
    """One page of the category listing.

    morele paginates through the path, not a query string: ?page=2 returns page
    one, while /,,,,,,,,0,,,,/2/ returns page two. The whole GPU catalogue is
    17 pages of 30, so a full sweep is ~17 requests rather than one per product.
    """
    base = CATEGORY.rstrip("/")
    url = f"{base}/" if page == 1 else f"{base}/,,,,,,,,0,,,,/{page}/"
    html = fetch(url)
    out = []
    for block in ld_blocks(html):
        if block.get("@type") != "ItemList":
            continue
        for el in block.get("itemListElement") or []:
            item = el.get("item") or {}
            name = item.get("name") or ""
            offer = item.get("offers") or {}
            chip_match = CHIP.search(name)
            if not chip_match:
                continue
            vram_match = VRAM.search(name)
            out.append(
                {
                    "store": "morele",
                    "url": item.get("url"),
                    "name": name,
                    "chip": normalise_chip(chip_match.group(1)),
                    "vram_gb": int(vram_match.group(1)) if vram_match else None,
                    "price_pln": number(offer.get("price")),
                    "currency": offer.get("priceCurrency"),
                }
            )
    return out


def sweep_sferis(pages: int = 5, delay: float = 0.0) -> list[dict]:
    """sferis publishes the category as schema.org ItemList, like morele does.

    Pagination is ?p=N and it genuinely works; ?page=N returns page one, which is
    the same trap morele has. The whole GPU catalogue is four pages of 30.
    """
    out: list[dict] = []
    seen: set[str] = set()

    for page in range(1, pages + 1):
        url = SFERIS_CATEGORY if page == 1 else f"{SFERIS_CATEGORY}?p={page}"
        html = fetch(url)
        before = len(out)
        for block in ld_blocks(html):
            if block.get("@type") != "ItemList":
                continue
            for element in block.get("itemListElement") or []:
                item = element.get("item") or {}
                link = item.get("url")
                if not link or link in seen:
                    continue
                name = item.get("name") or ""
                chip_match, vram_match = CHIP.search(name), VRAM.search(name)
                if not chip_match:
                    continue
                offer = item.get("offers") or {}
                if isinstance(offer, list):
                    offer = offer[0] if offer else {}
                seen.add(link)
                out.append(
                    {
                        "store": "sferis",
                        "url": link,
                        "name": name,
                        "chip": normalise_chip(chip_match.group(1)),
                        "vram_gb": int(vram_match.group(1)) if vram_match else None,
                        "price_pln": number(offer.get("price")),
                        "currency": offer.get("priceCurrency") or "PLN",
                        "in_stock": "instock" in str(offer.get("availability", "")).lower(),
                        "is_outlet": False,
                    }
                )
        if len(out) == before:
            break
        if page < pages:
            time.sleep(delay)
    return out


def sweep_xkom(pages: int = 3, delay: float = 0.0) -> list[dict]:
    """x-kom renders product tiles into window.__INITIAL_STATE__.

    Unlike morele it paginates server-side: ?page=N returns a genuinely different
    set (about 29 new GPUs per page, 134 across five). No specs though - the
    listing carries only tracking ids in productParameters.
    """
    out: list[dict] = []

    for page in range(1, pages + 1):
        url = XKOM_CATEGORY if page == 1 else f"{XKOM_CATEGORY}?page={page}"
        html = fetch(url)
        match = re.search(r"window\.__INITIAL_STATE__\['app'\]\s*=\s*", html)
        if not match:
            break
        state, _ = json.JSONDecoder().raw_decode(html, match.end())
        before = len(out)

        def walk(node):
            if isinstance(node, dict):
                name = node.get("fullName") or node.get("name")
                price = node.get("price")
                link = node.get("productLink")
                if (
                    isinstance(name, str)
                    and isinstance(price, (int, float))
                    and "priceInfo" in node
                    and link
                ):
                    chip_match = CHIP.search(name)
                    if chip_match:
                        vram_match = VRAM.search(name)
                        status = str(node.get("availabilityStatus") or "")
                        out.append(
                            {
                                "store": "x-kom",
                                "url": "https://www.x-kom.pl" + link,
                                "name": name,
                                "chip": normalise_chip(chip_match.group(1)),
                                "vram_gb": int(vram_match.group(1)) if vram_match else None,
                                "price_pln": float(price),
                                "currency": "PLN",
                                "in_stock": status.lower().startswith("avail"),
                                "is_outlet": bool(node.get("isOutlet")),
                            }
                        )
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(state)
        if len(out) == before:
            break
        if page < pages:
            time.sleep(delay)

    return out


def append_history(data_dir: Path, listings: list[dict], scraped_at: str) -> tuple[Path, int]:
    """Append one row per store+chip+VRAM per run, cheapest price and offer count.

    Deliberately not per-listing: the product needs "what did this chip cost at
    this store over time", and per-listing rows would be ~10x the volume for
    detail that prices.json already snapshots in git.

    Sharded by month so git stores each month's file once. A single growing file
    would be rewritten in full on every commit, and Cloudflare clones the repo on
    every build.
    """
    month = scraped_at[:7]
    path = data_dir / "history" / f"{month}.jsonl"
    path.parent.mkdir(exist_ok=True)

    # min answers "what do I pay now"; median answers "is this chip cheaper than
    # usual". The minimum is one listing and jumps when that listing vanishes, so
    # a deal signal built on it alone measures listing turnover.
    agg: dict[tuple[str, str, int], list[float]] = {}
    seen: set[str] = set()
    for rec in listings:
        if rec.get("is_outlet") or rec.get("in_stock") is False:
            continue
        if not rec.get("chip") or not rec.get("vram_gb") or not rec.get("price_pln"):
            continue
        url = rec.get("url")
        if not url or url in seen:
            continue
        seen.add(url)
        key = (rec["store"], rec["chip"], int(rec["vram_gb"]))
        agg.setdefault(key, []).append(rec["price_pln"])

    with path.open("a") as fh:
        for (store, chip, vram), prices in sorted(agg.items()):
            fh.write(
                json.dumps(
                    {"t": scraped_at, "s": store, "c": chip, "v": vram,
                     "p": round(min(prices), 2),
                     "m": round(statistics.median(prices), 2),
                     "n": len(prices)},
                    ensure_ascii=False,
                )
                + "\n"
            )
    return path, len(agg)


def details(url: str) -> dict:
    html = fetch(url)
    for block in ld_blocks(html):
        if block.get("@type") != "Product":
            continue
        props = {
            (p.get("name") or "").strip().lower(): p.get("value")
            for p in block.get("additionalProperty") or []
            if isinstance(p, dict)
        }
        rec = {col: number(props[key]) for key, col in SPEC_MAP.items() if key in props}
        rec["gtin13"] = block.get("gtin13")
        rec["mpn"] = block.get("mpn")
        offer = block.get("offers") or {}
        if isinstance(offer, list):
            offer = offer[0] if offer else {}
        rec["seller"] = (offer.get("seller") or {}).get("name")
        rec["in_stock"] = "instock" in str(offer.get("availability", "")).lower()
        rec["price_pln"] = number(offer.get("price"))
        return rec
    return {}


def main() -> int:
    ap = argparse.ArgumentParser()
    # 17 pages cover the whole GPU catalogue; the loop stops early on an empty page.
    ap.add_argument("--pages", type=int, default=17)
    ap.add_argument("--details", type=int, default=14)
    ap.add_argument("--xkom-pages", type=int, default=4)
    ap.add_argument("--sferis-pages", type=int, default=5)
    ap.add_argument("--delay", type=float, default=4.0)
    ap.add_argument("--data", default="data")
    args = ap.parse_args()
    data = Path(args.data)

    listings: list[dict] = []
    seen_urls: set[str] = set()
    for page in range(1, args.pages + 1):
        try:
            got = sweep(page)
        except Exception as exc:  # noqa: BLE001
            print(f"morele page {page} FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
            if not listings:
                raise
            break
        fresh = [r for r in got if r.get("url") and r["url"] not in seen_urls]
        print(f"morele page {page}: {len(got)} gpu listings, {len(fresh)} new")
        # morele wraps around past the last page, so an empty page is not the
        # termination condition - a page with nothing new is.
        if not fresh:
            print("  nothing new - catalogue exhausted")
            break
        seen_urls.update(r["url"] for r in fresh)
        listings += fresh
        if page < args.pages:
            time.sleep(args.delay)

    # A store failing must not take the other one down with it: a WAF block on
    # one shop should still publish the other shop's prices.
    failed_stores: list[str] = []
    try:
        sferis = sweep_sferis(args.sferis_pages, args.delay)
        print(f"sferis: {len(sferis)} gpu listings")
        listings += sferis
    except Exception as exc:  # noqa: BLE001
        print(f"sferis FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        failed_stores.append("sferis")
    time.sleep(args.delay)

    try:
        xkom = sweep_xkom(args.xkom_pages, args.delay)
        print(f"x-kom: {len(xkom)} gpu listings over {args.xkom_pages} page(s)")
        listings += xkom
    except Exception as exc:  # noqa: BLE001 - any store failure is informational
        print(f"x-kom FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        failed_stores.append("x-kom")
    time.sleep(args.delay)

    # the category page renders one server-side ItemList and paginates client-side,
    # so sweep pages repeat the same 30 products. Dedupe on url before anything else.
    seen: set[str] = set()
    unique = []
    for rec in listings:
        if rec.get("url") and rec["url"] not in seen:
            seen.add(rec["url"])
            unique.append(rec)
    if len(unique) != len(listings):
        print(f"deduped {len(listings) - len(unique)} repeated listings")
    listings = unique

    # cheapest listing per (chip, vram) becomes the representative for specs
    groups: dict[tuple[str, int], list[dict]] = {}
    for rec in listings:
        if rec["chip"] and rec["vram_gb"]:
            groups.setdefault((rec["chip"], rec["vram_gb"]), []).append(rec)
    print(f"{len(groups)} distinct chip+vram groups from {len(listings)} listings")

    # Specs do not change. If the chip already has a complete row, do not ask for
    # its detail page again - that request buys nothing and is pure load.
    known: dict[str, dict] = {}
    existing_csv = data / "gpus.csv"
    if existing_csv.exists():
        for row in csv.DictReader(existing_csv.open()):
            known[row["key"]] = row

    rows = []
    reused = 0
    for (chip, vram), members in sorted(groups.items(), key=lambda kv: kv[0][0]):
        if len(rows) >= args.details:
            break
        prior = known.get(key_of(chip, vram))
        if prior and all(prior.get(c) for c in ("shaders", "boost_mhz", "bus_bits", "mem_mhz")):
            reused += 1
            continue
        with_specs = [r for r in members if r["store"] == "morele"]
        if not with_specs:
            print(f"  {chip:<18} {vram:>2}GB  no morele listing, specs unavailable")
            continue
        cheapest = min(with_specs, key=lambda r: r["price_pln"] or 1e9)
        spec = details(cheapest["url"])
        time.sleep(args.delay)
        print(f"  {chip:<18} {vram:>2}GB  {spec.get('shaders') or '?':>5} sp  {spec.get('price_pln')}")
        rows.append(
            {
                "key": key_of(chip, vram),
                "chip": chip,
                "vram_gb": vram,
                "arch": arch_of(chip),
                "shaders": spec.get("shaders"),
                "boost_mhz": spec.get("boost_mhz"),
                "bus_bits": spec.get("bus_bits"),
                "mem_mhz": spec.get("mem_mhz"),
                "psu_w": spec.get("psu_w"),
                "length_mm": spec.get("length_mm"),
                "arch_eff": ARCH_EFF.get(arch_of(chip), 1.0),
                "perf_adj": 1.0,
                "note": f"specs from morele listing {cheapest['url'].rsplit('-', 1)[-1].strip('/')}; "
                f"arch_eff {arch_of(chip)}={ARCH_EFF.get(arch_of(chip), 1.0)}; "
                f"{len(members)} offers across {len({r['store'] for r in members})} store(s)",
            }
        )

    data.mkdir(exist_ok=True)
    csv_path = data / "gpus.csv"
    print(f"specs reused from gpus.csv: {reused} (no detail requests)")
    # Merge, never truncate: tools/specs.py adds chips that this listing path
    # cannot reach, and rewriting the file would silently delete them.
    existing: dict[str, dict] = {}
    if csv_path.exists():
        for row in csv.DictReader(csv_path.open()):
            existing[row["key"]] = row
    for row in rows:
        existing[row["key"]] = row
    merged = sorted(existing.values(), key=lambda r: r["key"])
    for row in merged:
        for field in NUMERIC_FIELDS:
            if field in row:
                row[field] = as_int(row[field])
    with csv_path.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(merged[0].keys()))
        writer.writeheader()
        writer.writerows(merged)
    scraped_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    (data / "prices.json").write_text(
        json.dumps(
            {"scraped_at": scraped_at, "records": listings,
             "failed_stores": failed_stores},
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )
    hist_path, hist_rows = append_history(data, listings, scraped_at)
    print(f"{hist_rows} rows appended -> {hist_path}")
    print(f"\n{len(rows)} harvested, {len(merged)} rows in {csv_path}")
    print(f"{len(listings)} listings -> {data/'prices.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
