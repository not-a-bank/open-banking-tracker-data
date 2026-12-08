#!/usr/bin/env python3
"""
GLEIF Description Enricher

Writes a factual `description` (and `legalEntityIdentifier`) for non-US
account providers that have a BIC but no description, from GLEIF data only:

- BIC -> LEI:         GLEIF BIC-to-LEI relationship file (published monthly)
- Entity data:        GLEIF LEI API (legal name, legal form, HQ city/country,
                      creation date, category: general entity or branch)
- Parent / head office: GLEIF Level 2 relationship golden copy
                      (IS_ULTIMATELY_CONSOLIDATED_BY, IS_INTERNATIONAL_BRANCH_OF)
- Legal form names:   GLEIF entity-legal-forms API (ISO 20275 ELF codes)

Matching is conservative. A provider gets a description only when:

1. its BIC maps to exactly one LEI (exact 11-character BIC first, then the
   8-character institution code when only one LEI uses it), and
2. the LEI's headquarters or legal country equals the provider's countryHQ
   (a UK record with an Irish BIC is skipped, not described as the Irish
   entity), and
3. the provider name shares at least one distinctive word with the GLEIF
   legal name or one of its other names.

US providers are skipped: scrapers/us_description_enricher.py covers them
from FDIC and NCUA data. Records with a description are never changed.

Usage:
    python3 scrapers/gleif_description_enricher.py --dry-run
    python3 scrapers/gleif_description_enricher.py
    python3 scrapers/gleif_description_enricher.py --refresh
"""

import argparse
import collections
import csv
import io
import json
import re
import subprocess
import time
import unicodedata
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Optional

BASE_PATH = Path(__file__).parent.parent
ACCOUNT_PROVIDERS_PATH = BASE_PATH / "data" / "account-providers"
REFERENCE_PATH = BASE_PATH / "scraped-data" / "reference" / "gleif"

BIC_LEI_LATEST = "https://mapping.gleif.org/api/v2/bic-lei/latest"
GOLDEN_COPY_LATEST = "https://goldencopy.gleif.org/api/v2/golden-copies/publishes/latest"
LEI_RECORDS_URL = "https://api.gleif.org/api/v1/lei-records?filter%5Blei%5D={leis}&page%5Bsize%5D=200"
ELF_URL = "https://api.gleif.org/api/v1/entity-legal-forms/{code}"

USER_AGENT = "open-banking-tracker-data/gleif-description-enricher"
BATCH = 100
REQUEST_DELAY = 1.1  # GLEIF API allows 60 requests per minute

BANK_TYPE_LABEL = {
    "retail": "a retail bank", "credit-union": "a credit union", "universal": "a universal bank",
    "private": "a private bank", "development": "a development bank", "challenger": "a challenger bank",
    "central": "a central bank", "corporate": "a corporate bank", "commercial": "a commercial bank",
    "business": "a business bank", "investment": "an investment bank", "community": "a community bank",
    "cooperative": "a cooperative bank", "savings": "a savings bank",
}

# Words that do not identify an institution
GENERIC = {
    "bank", "banca", "banco", "banque", "bancorp", "the", "of", "and", "de", "del", "della", "di", "du", "des",
    "la", "le", "el", "et", "und", "fur", "der", "die", "das", "van", "group", "company", "co", "ltd", "limited",
    "plc", "sa", "ag", "nv", "bv", "spa", "srl", "gmbh", "kg", "eg", "as", "asa", "ab", "oy", "oyj", "inc",
    "corp", "corporation", "national", "international", "financial", "finance", "trust", "savings", "branch",
    "credit", "commercial", "berhad", "bhd", "pjsc", "jsc", "ojsc", "pao", "ao", "tbk", "pt", "public",
    "joint", "stock", "holding", "holdings", "services", "capital", "investment", "investments", "first",
    "sociedad", "anonima", "societe", "anonyme", "aktiengesellschaft", "kreditbank", "sparkasse", "volksbank",
    "raiffeisenbank", "eg", "cooperativa", "cooperative", "popolare", "credito", "cassa", "risparmio",
}


def http_get(url: str, retries: int = 4) -> Optional[bytes]:
    delay = 2.0
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.api+json"})
            with urllib.request.urlopen(req, timeout=300) as resp:
                return resp.read()
        except Exception as e:  # noqa: BLE001
            if attempt == retries:
                print(f"  Error fetching {url[:120]}: {e}")
                return None
            time.sleep(delay)
            delay *= 2
    return None


def load_json(path: Path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


# --------------------------------------------------------------------------
# Text helpers
# --------------------------------------------------------------------------

def is_latin(text: str) -> bool:
    for ch in text or "":
        if ch.isalpha() and not unicodedata.name(ch, "").startswith("LATIN"):
            return False
    return True


def fold(text: str) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()


def distinctive_words(name: str) -> set:
    words = re.findall(r"[a-z0-9]+", fold((name or "").replace("&", " and ")))
    return {w for w in words if w not in GENERIC and len(w) > 1}


def squash(name: str) -> str:
    """'I & M Bank Ltd' and 'IANDM BANK LTD' -> 'iandmbankltd'"""
    return re.sub(r"[^a-z0-9]", "", fold((name or "").replace("&", "and")))


def sentence_end(text: str) -> str:
    """Avoid 'Ltd..' when a name ends with a period."""
    return text if text.endswith(".") else text + "."


def cap_first(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


BANK_WORD = re.compile(r"bank|banca|banco|banque|banka|bancă|sparkasse|kasse|credit union|caisse|cassa|cooperativ|"
                       r"raiffeisen|savings|pankki|spar|kredit|crédit|credito|crédito", re.I)


def city_case(city: str) -> str:
    if not city.isupper():
        return city
    return " ".join("-".join(p.capitalize() for p in w.split("-")) for w in city.lower().split())


THE_COUNTRIES = {"United Kingdom", "Netherlands", "Philippines", "Bahamas", "Gambia", "Maldives", "Seychelles",
                 "Comoros", "Marshall Islands", "Solomon Islands", "Cayman Islands", "United Arab Emirates",
                 "Dominican Republic", "Central African Republic", "Czech Republic", "British Virgin Islands",
                 "Faroe Islands", "Cook Islands", "Turks & Caicos Islands", "Channel Islands"}


def country_names(codes: set) -> dict:
    """English country names from the ICU data in Node.js (Intl.DisplayNames)."""
    script = (
        "const d=new Intl.DisplayNames(['en'],{type:'region'});"
        "const out={};for(const c of JSON.parse(process.argv[1])){try{out[c]=d.of(c)}catch(e){}};"
        "console.log(JSON.stringify(out))"
    )
    raw = subprocess.run(["node", "-e", script, json.dumps(sorted(codes))], capture_output=True, text=True, check=True)
    return json.loads(raw.stdout)


def with_the(country: str) -> str:
    return f"the {country}" if country in THE_COUNTRIES else country


# --------------------------------------------------------------------------
# GLEIF reference data
# --------------------------------------------------------------------------

def load_bic_lei(refresh: bool) -> dict:
    cache = REFERENCE_PATH / "lei-bic.csv"
    if refresh or not cache.exists():
        meta = json.loads(http_get(BIC_LEI_LATEST))
        print(f"Downloading BIC-LEI file {meta['data']['attributes']['fileName']}...")
        raw = http_get(meta["data"]["attributes"]["downloadLink"])
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            cache.write_bytes(z.read(next(n for n in z.namelist() if n.endswith(".csv"))))
    by_bic = collections.defaultdict(set)
    for row in csv.DictReader(open(cache, encoding="utf-8")):
        by_bic[row["BIC"].strip().upper()].add(row["LEI"].strip())
    print(f"  BIC-LEI: {len(by_bic)} BICs")
    return by_bic


def load_relationships(refresh: bool, wanted: set) -> tuple[dict, dict]:
    """Ultimate parent and head office for the wanted LEIs, from the Level 2 golden copy."""
    cache = REFERENCE_PATH / "relationships.json"
    if cache.exists() and not refresh:
        cached = load_json(cache)
        return cached["parent"], cached["head_office"]
    meta = json.loads(http_get(GOLDEN_COPY_LATEST))["data"]["rr"]["full_file"]["csv"]
    print(f"Downloading GLEIF relationship golden copy ({meta['size_human_readable']})...")
    raw = http_get(meta["url"])
    parent, head_office = {}, {}
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        name = next(n for n in z.namelist() if n.endswith(".csv"))
        with z.open(name) as f:
            for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")):
                start = row["Relationship.StartNode.NodeID"]
                if start not in wanted or row["Relationship.RelationshipStatus"] != "ACTIVE":
                    continue
                kind = row["Relationship.RelationshipType"]
                if kind == "IS_ULTIMATELY_CONSOLIDATED_BY":
                    parent[start] = row["Relationship.EndNode.NodeID"]
                elif kind == "IS_INTERNATIONAL_BRANCH_OF":
                    head_office[start] = row["Relationship.EndNode.NodeID"]
    save_json(cache, {"parent": parent, "head_office": head_office})
    print(f"  Relationships: {len(parent)} parents, {len(head_office)} head offices")
    return parent, head_office


def load_lei_records(leis: set, refresh: bool) -> dict:
    cache = REFERENCE_PATH / "lei-records.json"
    records = {} if refresh or not cache.exists() else load_json(cache)
    missing = sorted(lei for lei in leis if lei not in records)
    if missing:
        print(f"Fetching {len(missing)} LEI records from the GLEIF API...")
    for i in range(0, len(missing), BATCH):
        chunk = missing[i:i + BATCH]
        raw = http_get(LEI_RECORDS_URL.format(leis=",".join(chunk)))
        if raw:
            for item in json.loads(raw).get("data", []):
                a = item["attributes"]
                e = a["entity"]
                records[a["lei"]] = {
                    "legalName": e["legalName"]["name"],
                    "otherNames": [n["name"] for n in (e.get("otherNames") or []) + (e.get("transliteratedOtherNames") or [])],
                    "legalForm": (e.get("legalForm") or {}).get("id"),
                    "legalFormOther": (e.get("legalForm") or {}).get("other"),
                    "category": e.get("category"),
                    "creationDate": e.get("creationDate"),
                    "status": e.get("status"),
                    "hq": e.get("headquartersAddress") or {},
                    "legal": e.get("legalAddress") or {},
                    "otherAddresses": e.get("transliteratedOtherAddresses") or [],
                }
        if (i // BATCH) % 20 == 0:
            save_json(cache, records)
            print(f"  {min(i + BATCH, len(missing))}/{len(missing)}")
        time.sleep(REQUEST_DELAY)
    save_json(cache, records)
    return records


def load_legal_forms(codes: set) -> dict:
    cache = REFERENCE_PATH / "legal-forms.json"
    forms = load_json(cache) if cache.exists() else {}
    for code in sorted(c for c in codes if c and c not in forms and re.match(r"^[A-Z0-9]{4}$", c)):
        raw = http_get(ELF_URL.format(code=code))
        name = None
        if raw:
            names = json.loads(raw)["data"]["attributes"].get("names") or []
            en = next((n.get("localName") for n in names if n.get("languageCode") == "en"), None)
            # Machine transliterations ("Qi ye", "GongGongDanChe") read badly: use English,
            # else a local name that is already in Latin script ("Aktiengesellschaft")
            local = next((n.get("localName") for n in names if n.get("localName") and is_latin(n["localName"])), None)
            name = en or local
        forms[code] = name
        time.sleep(REQUEST_DELAY)
    save_json(cache, forms)
    return forms


# --------------------------------------------------------------------------
# Description
# --------------------------------------------------------------------------

def latin_name(rec: dict) -> Optional[str]:
    if is_latin(rec["legalName"]):
        return rec["legalName"]
    return next((n for n in rec["otherNames"] if is_latin(n)), None)


def latin_city(rec: dict) -> Optional[str]:
    city = (rec["hq"] or {}).get("city") or (rec["legal"] or {}).get("city")
    if city and is_latin(city):
        return city_case(city.strip())
    for addr in rec["otherAddresses"]:
        if addr.get("city") and is_latin(addr["city"]):
            return city_case(addr["city"].strip())
    return None


def describe(provider: dict, lei: str, rec: dict, records: dict, parent: dict, head_office: dict,
             forms: dict, countries: dict) -> str:
    name = provider["name"].strip()
    legal = latin_name(rec)
    cc0 = (rec["hq"] or {}).get("country") or (rec["legal"] or {}).get("country")
    office = bool(provider.get("countryHQ") and provider["countryHQ"] != cc0 and legal)
    if (not office and name.isupper() and legal and not legal.isupper() and not re.search(r"'[a-z]", legal)
            and squash(legal).startswith(squash(name)[:6])):
        name = legal.rstrip(".") if legal.endswith("..") else legal  # "3 CAPITAL HOLDINGS LTD" -> "3 Capital Holdings Ltd."
    cc = (rec["hq"] or {}).get("country") or (rec["legal"] or {}).get("country")
    country = with_the(countries.get(cc, cc))
    city = latin_city(rec)
    where = f"{city}, {country}" if city and fold(city) not in fold(country) else country
    kind = next((BANK_TYPE_LABEL[t] for t in provider.get("bankType") or [] if t in BANK_TYPE_LABEL), None)
    if not kind or (kind == "a retail bank" and not BANK_WORD.search(name + " " + (legal or ""))):
        kind = "a financial institution"  # bankType "retail" is a data default, not a fact

    head = records.get(head_office.get(lei, ""))
    own_country = provider.get("countryHQ")
    if office:
        # The BIC maps to the head office: this record is its office in another country.
        # Legal form, creation date and parent describe the head office, so leave them out.
        owner = latin_name(head) if rec["category"] == "BRANCH" and head and latin_name(head) else legal
        office_country = countries.get(own_country, own_country)
        return " ".join([
            sentence_end(f"{name} is the {office_country} office of {owner}, which is headquartered in {where}"),
            f"Its SWIFT/BIC code is {provider['bic'].strip().upper()}.",
            sentence_end(f"The Legal Entity Identifier (LEI) of {owner} is {lei}"),
        ])
    elif rec["category"] == "BRANCH" and head and latin_name(head):
        hcc = (head["hq"] or {}).get("country") or (head["legal"] or {}).get("country")
        parts = [f"{name} is a branch of {latin_name(head)} ({countries.get(hcc, hcc)}), located in {where}."]
    else:
        parts = [f"{name} is {kind} headquartered in {where}."]
        if legal and squash(legal) != squash(name):
            parts.append(sentence_end(f"Its registered legal name is {legal}"))

    form = forms.get(rec["legalForm"] or "") or (rec["legalFormOther"] if rec["legalFormOther"] and is_latin(rec["legalFormOther"]) else None)
    if form and not form.isupper():
        parts.append(sentence_end(f"Its legal form is {cap_first(form)}"))

    created = (rec.get("creationDate") or "")[:4]
    if created.isdigit() and 1500 < int(created) <= 2026:
        parts.append(f"GLEIF lists {created} as its creation date.")

    top = parent.get(lei)
    if top and top != lei and top in records and latin_name(records[top]):
        tcc = (records[top]["hq"] or {}).get("country") or (records[top]["legal"] or {}).get("country")
        suffix = f" ({countries.get(tcc, tcc)})" if tcc and tcc != cc else ""
        parts.append(sentence_end(f"Its ultimate parent company is {latin_name(records[top])}{suffix}"))

    parts.append(f"Its SWIFT/BIC code is {provider['bic'].strip().upper()} and its Legal Entity Identifier (LEI) is {lei}.")
    return " ".join(parts)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--refresh", action="store_true", help="Re-download GLEIF files and LEI records")
    parser.add_argument("--samples", type=int, default=8)
    args = parser.parse_args()
    REFERENCE_PATH.mkdir(parents=True, exist_ok=True)

    by_bic = load_bic_lei(args.refresh)
    by_bic8 = collections.defaultdict(set)
    for b, leis in by_bic.items():
        by_bic8[b[:8]] |= leis

    stats = collections.Counter()
    candidates = []  # (path, provider, lei)
    for path in sorted(ACCOUNT_PROVIDERS_PATH.glob("*.json")):
        provider = load_json(path)
        if provider.get("countryHQ") in (None, "US") or provider.get("description") or provider.get("desription"):
            continue
        if not isinstance(provider.get("bic"), str):
            continue
        stats["with_bic"] += 1
        bic = provider["bic"].strip().upper()
        full = bic if len(bic) == 11 else bic + "XXX"
        exact = by_bic.get(full, set())
        pool = exact if exact else by_bic8.get(bic[:8], set())
        if len(bic) not in (8, 11) or len(pool) != 1:
            stats["no_lei" if not pool else "bic_ambiguous"] += 1
            continue
        candidates.append((path, provider, next(iter(pool))))
    print(f"  {len(candidates)} providers map to exactly one LEI")

    own = {lei for _, _, lei in candidates}
    parent, head_office = load_relationships(args.refresh, own)
    records = load_lei_records(own | set(parent.values()) | set(head_office.values()), args.refresh)
    forms = load_legal_forms({r.get("legalForm") for r in records.values()})
    codes = {(r["hq"] or {}).get("country") for r in records.values()} | {(r["legal"] or {}).get("country") for r in records.values()}
    countries = country_names({c for c in codes if c})

    samples, skipped = [], []
    for path, provider, lei in candidates:
        rec = records.get(lei)
        if not rec:
            stats["lei_not_found"] += 1
            continue
        names = [rec["legalName"]] + rec["otherNames"]
        latin_names = [n for n in names if is_latin(n)]
        provider_words = distinctive_words(provider["name"])
        gleif_words = set().union(set(), *(distinctive_words(n) for n in latin_names))
        name_ok = (not provider_words or bool(provider_words & gleif_words)
                   or squash(provider["name"]) in {squash(n) for n in latin_names})
        countries_of_lei = {(rec["hq"] or {}).get("country"), (rec["legal"] or {}).get("country")}
        same_country = provider["countryHQ"] in countries_of_lei

        if not latin_names:
            # GLEIF has only a non-Latin name (e.g. Chinese): the names cannot be compared.
            # Accept only in the same country; the BIC-LEI file is the evidence.
            if not same_country:
                stats["country_mismatch"] += 1
                skipped.append({"id": provider["id"], "reason": "country", "lei": lei, "gleif": rec["legalName"]})
                continue
            stats["non_latin_name"] += 1
        elif not name_ok:
            stats["name_mismatch"] += 1
            skipped.append({"id": provider["id"], "reason": "name", "lei": lei, "gleif": rec["legalName"]})
            continue
        elif not same_country:
            # A real foreign branch has a BIC with the branch country ("DEUTVNVX" for Vietnam).
            # A BIC from another country means the record's BIC is wrong: skip it.
            if provider["bic"].strip().upper()[4:6] != provider["countryHQ"]:
                stats["bic_country_mismatch"] += 1
                skipped.append({"id": provider["id"], "reason": "bic_country", "lei": lei, "gleif": rec["legalName"]})
                continue
            stats["foreign_office"] += 1

        text = describe(provider, lei, rec, records, parent, head_office, forms, countries)
        stats["written"] += 1
        if len(samples) < args.samples:
            samples.append((provider["id"], text))
        if not args.dry_run:
            updated = {}
            for k, v in provider.items():
                if k in ("legalEntityIdentifier", "description", "desription"):
                    continue
                updated[k] = v
                if k == "name":
                    updated["description"] = text
            if "description" not in updated:
                updated["description"] = text
            updated["legalEntityIdentifier"] = provider.get("legalEntityIdentifier") or lei
            save_json(path, updated)

    save_json(REFERENCE_PATH / "skipped.json", skipped)
    print("\nResults")
    for k, v in sorted(stats.items()):
        print(f"  {k}: {v}{' (dry run)' if k == 'written' and args.dry_run else ''}")
    print(f"  skipped list: {REFERENCE_PATH / 'skipped.json'}")
    print("\nSamples")
    for pid, text in samples:
        print(f"- {pid}\n  {text}")


if __name__ == "__main__":
    main()
