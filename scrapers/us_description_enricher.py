#!/usr/bin/env python3
"""
US Description Enricher

Writes a factual `description` for US account providers that have none, from
regulator data only:

- Banks:          FDIC BankFind API (charter class, HQ city, establishment date,
                  holding company, total assets, domestic offices, FDIC cert)
- Credit unions:  NCUA quarterly call report (charter type, HQ city, year
                  organized, total assets, members, branch count, charter no.)

Matching is conservative. A provider gets a description only when it maps to
exactly one regulator record:

1. Banks: the provider's website host equals the FDIC website host, and only
   one active FDIC institution uses that host.
2. Banks (fallback): the normalized name matches exactly one FDIC institution,
   and no credit union has the same normalized name.
3. Credit unions: the normalized name (without "credit union"/"FCU") matches
   exactly one NCUA credit union. A state hint in the name ("... (MO)") must
   agree with the NCUA state.

Providers that already have a description are never changed. Everything that
does not match is listed in the report, not guessed.

Usage:
    python3 scrapers/us_description_enricher.py --dry-run
    python3 scrapers/us_description_enricher.py
    python3 scrapers/us_description_enricher.py --refresh   # re-download regulator data
"""

import argparse
import collections
import csv
import io
import json
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Optional

from plaid_scraper import ACCOUNT_PROVIDERS_PATH, load_json, save_json
from us_institution_enricher import (
    NCUA_ZIP_URL,
    REFERENCE_PATH,
    http_get,
    normalize_name,
    normalize_website,
    state_hint,
    website_host,
)

FDIC_PROFILE_URL = (
    "https://api.fdic.gov/banks/institutions"
    "?filters=ACTIVE:1"
    "&fields=NAME,CERT,CITY,STALP,STNAME,ESTYMD,ASSET,REPDTE,NAMEHCR,WEBADDR,OFFDOM,BKCLASS"
    "&limit=10000&format=json"
)

STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "the District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "PR": "Puerto Rico", "VI": "the U.S. Virgin Islands", "GU": "Guam", "AS": "American Samoa",
    "MP": "the Northern Mariana Islands",
}

# FDIC BKCLASS -> noun phrase (with article)
BANK_CLASS = {
    "N": "a nationally chartered commercial bank",
    "SM": "a state-chartered commercial bank and Federal Reserve member",
    "NM": "a state-chartered commercial bank",
    "SB": "a state-chartered savings bank",
    "SA": "a savings institution",
    "SI": "a state-chartered savings institution",
    "SL": "a state-chartered savings and loan association",
    "OI": "an insured US branch of a foreign bank",
}

# NCUA CU_TYPE -> noun phrase (with article)
CU_TYPE = {
    "1": "a federally chartered credit union",
    "2": "a state-chartered, federally insured credit union",
}

# Keep these tokens upper case when title-casing registry names
KEEP_UPPER = {"USA", "US", "NA", "N.A.", "FSB", "MHC", "ESOP", "LLC", "II", "III", "IV", "FCU", "PSB", "SSB"}
SHORT_WORDS = {"OAK", "ONE", "NEW", "BAY", "ELK", "SUN", "RED", "BIG", "OLD", "AND", "THE", "FOR", "TWO", "AIR", "SEA", "ICE", "ASH", "ELM", "FOX", "OWL", "WAY", "TOP", "SPA", "USA"}
SMALL_WORDS = {"of", "and", "the", "for", "in", "at", "de", "del"}
CORP_SUFFIX = {"INC": "Inc.", "CORP": "Corp.", "CO": "Co.", "LTD": "Ltd."}
# FDIC abbreviates holding company names ("FIRST NATL BCORP")
EXPAND = {
    "BCORP": "Bancorp", "FINL": "Financial", "BK": "Bank", "NATL": "National", "CMTY": "Community",
    "CNTY": "County", "TR": "Trust", "STK": "Stock", "BCSHS": "Bancshares", "BKSHS": "Bankshares",
    "BANSHARES": "Bancshares", "HLDG": "Holding", "HOLDG": "Holding", "HLDGS": "Holdings", "SVCS": "Services",
    "SVC": "Service", "GRP": "Group", "ASSN": "Association", "INVT": "Investment", "MGMT": "Management",
}


def title_case(raw: str) -> str:
    """'ATLANTIC UNION BANKSHARES CORP' -> 'Atlantic Union Bankshares Corp.'"""
    words = []
    # "PLAN&TR" / "BANCORP &AFFILIATES" -> "PLAN & TR" / "BANCORP & AFFILIATES"; keep "F&M"
    raw = re.sub(r"(?<=[A-Za-z]{3})\s*&\s*|\s*&\s*(?=[A-Za-z]{3})", " & ", raw)
    for i, token in enumerate(raw.split()):
        upper = token.upper().rstrip(",")
        trail = "," if token.endswith(",") else ""
        if upper in EXPAND:
            words.append(EXPAND[upper] + trail)
        elif upper in CORP_SUFFIX:
            words.append(CORP_SUFFIX[upper] + trail)
        elif (upper in KEEP_UPPER
              or (len(upper) <= 4 and upper.isalpha() and not re.search(r"[AEIOUY]", upper))
              or ("&" in upper and len(upper) <= 5)
              or (len(upper) == 3 and upper.isalpha() and upper not in SHORT_WORDS)):
            words.append(upper + trail)
        elif i > 0 and upper.lower() in SMALL_WORDS:
            words.append(upper.lower() + trail)
        else:
            words.append("-".join(p[:1].upper() + p[1:].lower() for p in token.split("-")))
    return " ".join(words)


def money(thousands: Optional[float]) -> Optional[str]:
    """FDIC/NCUA amounts -> '$38.3 billion' / '$412 million'."""
    if thousands is None:
        return None
    dollars = float(thousands) * 1000
    if dollars >= 1e9:
        value = dollars / 1e9
        return f"${value:.1f} billion" if value < 100 else f"${value:,.0f} billion"
    if dollars >= 1e6:
        return f"${dollars / 1e6:,.0f} million"
    return None


def month_year(date_str: str) -> Optional[str]:
    for fmt in ("%m/%d/%Y", "%m/%d/%Y %H:%M:%S"):
        try:
            return datetime.strptime(date_str.strip(), fmt).strftime("%B %Y")
        except (ValueError, AttributeError):
            continue
    return None


def city_case(city: str) -> str:
    """'MC ALLEN' -> 'Mc Allen', 'ST LOUIS' -> 'St Louis', 'WINSTON-SALEM' -> 'Winston-Salem'"""
    if not city.isupper():
        return city
    return " ".join("-".join(p.capitalize() for p in w.split("-")) for w in city.lower().split())


def city_name(city: str, state: str) -> str:
    city = city_case(city or "")
    # FDIC writes Virginia's independent cities as "Richmond City"
    if state == "VA" and city.endswith(" City") and city not in {"Jersey City"}:
        city = city[: -len(" City")]
    return city


def location(city: str, state: str) -> str:
    st = STATE_NAMES.get(state, state)
    return f"{city}, {st}" if city else st


# --------------------------------------------------------------------------
# Reference data
# --------------------------------------------------------------------------

def load_fdic_profiles(refresh: bool) -> list[dict]:
    REFERENCE_PATH.mkdir(parents=True, exist_ok=True)
    cache = REFERENCE_PATH / "fdic-profiles.json"
    if cache.exists() and not refresh:
        payload = load_json(cache)
    else:
        print("Fetching FDIC BankFind institution profiles...")
        raw = http_get(FDIC_PROFILE_URL)
        if raw is None:
            raise SystemExit("FDIC fetch failed")
        payload = json.loads(raw)
        save_json(cache, payload)
    banks = [row["data"] for row in payload.get("data", [])]
    print(f"  FDIC: {len(banks)} active institutions")
    return banks


def load_ncua_profiles(refresh: bool) -> list[dict]:
    REFERENCE_PATH.mkdir(parents=True, exist_ok=True)
    cache = REFERENCE_PATH / "ncua-profiles.json"
    if cache.exists() and not refresh:
        profiles = load_json(cache)
        print(f"  NCUA: {len(profiles)} credit unions (cached)")
        return profiles

    print("Fetching NCUA call report data...")
    now = datetime.now()
    year, month = now.year, ((now.month - 1) // 3 + 1) * 3
    raw, quarter = None, None
    for _ in range(6):
        quarter = f"{year}-{month:02d}"
        raw = http_get(NCUA_ZIP_URL.format(quarter=quarter))
        if raw and raw[:2] == b"PK":
            break
        raw = None
        month -= 3
        if month < 1:
            month += 12
            year -= 1
    if raw is None:
        raise SystemExit("NCUA fetch failed")
    print(f"  Using quarter {quarter}")

    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        def read(suffix: str) -> list[dict]:
            name = next(n for n in archive.namelist() if n.upper().endswith(suffix.upper()))
            return list(csv.DictReader(io.StringIO(archive.read(name).decode("latin-1"))))
        foicu = read("FOICU.txt")
        fs220 = {r["CU_NUMBER"].strip(): r for r in read("FS220.txt")}
        branches = collections.Counter(r["CU_NUMBER"].strip() for r in read("Credit Union Branch Information.txt"))

    profiles = []
    for row in foicu:
        charter = (row.get("CU_NUMBER") or "").strip()
        if not charter:
            continue
        fin = fs220.get(charter, {})

        def num(key: str) -> Optional[float]:
            value = (fin.get(key) or fin.get(key.upper()) or "").strip()
            try:
                return float(value)
            except ValueError:
                return None

        assets = num("ACCT_010")
        profiles.append({
            "charter": charter,
            "name": (row.get("CU_NAME") or "").strip(),
            "city": (row.get("CITY") or "").strip(),
            "state": (row.get("STATE") or "").strip().upper(),
            "type": (row.get("CU_TYPE") or "").strip(),
            "year_opened": (row.get("YEAR_OPENED") or "").strip(),
            # FS220 reports whole dollars; store thousands like FDIC
            "assets_thousands": assets / 1000 if assets is not None else None,
            "members": num("ACCT_083"),
            "branches": branches.get(charter, 0),
            "cycle_date": (row.get("CYCLE_DATE") or "").split(" ")[0],
        })
    save_json(cache, profiles)
    print(f"  NCUA: {len(profiles)} credit unions cached to {cache}")
    return profiles


# --------------------------------------------------------------------------
# Description text
# --------------------------------------------------------------------------

FILLER = {"and", "of", "the", "company", "co", "inc", "na"}


def name_token_list(name: str) -> list:
    text = normalize_name(name.replace("&", " and "))
    text = re.sub(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])", " ", text)  # "bank7" -> "bank 7"
    return [t for t in text.split() if t not in FILLER]


def name_tokens(name: str) -> set:
    return set(name_token_list(name))


def bank_key(name: str) -> str:
    """Name key: 'Wells Fargo Bank N.A' and 'Wells Fargo Bank, National Association' agree.
    Word order is kept: 'First Midwest Bank' is not 'First Bank Midwest'."""
    text = re.sub(r"national\s+association|national\s+assoc\b|\bn\.?\s?a\.?$", " ", name, flags=re.I)
    return " ".join(name_token_list(text))


def city_hint_agrees(name: str, city: str) -> bool:
    """'Peoples Bank (Coldwater, KS)': a city in the parentheses must match the registry city."""
    paren = re.search(r"\(([^)]*)\)", name)
    if not paren:
        return True
    words = [w for w in re.split(r"[,\s]+", paren.group(1)) if w and not (len(w) == 2 and w.isupper())]
    if not words:
        return True  # state code only
    return (city or "").lower().replace(" city", "") in paren.group(1).lower()


def same_entity(a: str, b: str) -> bool:
    """True when one name's words are all in the other ('International Bank Chicago' ~ 'International Bank of Chicago')."""
    ka, kb = bank_key(a), bank_key(b)
    ta, tb = set(ka.split()), set(kb.split())
    if ka.replace(" ", "") == kb.replace(" ", ""):  # "CCF Bank" ~ "CCFBank"
        return True
    return bool(ta and tb) and (ta <= tb or tb <= ta)


def bank_description(name: str, bank: dict) -> str:
    state = (bank.get("STALP") or "").upper()
    kind = BANK_CLASS.get(bank.get("BKCLASS") or "", "an FDIC-insured bank")
    where = location(city_name(bank.get("CITY", ""), state), state)
    legal = (bank.get("NAME") or "").strip()
    if legal.isupper():
        legal = title_case(legal)
    legal = re.sub(r"\s{2,}", " ", legal)
    if same_entity(name, legal):
        if name.isupper():
            name = legal  # "HANMI BANK" -> "Hanmi Bank"
        parts = [f"{name} is {kind} headquartered in {where}."]
    else:
        # A brand or division: the facts below describe the chartered bank
        parts = [f"{name} is part of {legal}, {kind} headquartered in {where}."]

    est = (bank.get("ESTYMD") or "")[-4:]
    if est.isdigit():
        parts.append(f"FDIC records date its establishment to {est}.")

    holding = (bank.get("NAMEHCR") or "").strip()
    if holding and normalize_name(holding) != normalize_name(name):
        holding = title_case(holding)
        parts.append(f"Its holding company is {holding}{'' if holding.endswith('.') else '.'}")

    assets = money(bank.get("ASSET"))
    offices = bank.get("OFFDOM")
    as_of = month_year(bank.get("REPDTE") or "")
    facts = []
    if assets:
        facts.append(f"total assets of about {assets}")
    if isinstance(offices, int) and offices > 0:
        facts.append(f"{offices} domestic office{'s' if offices != 1 else ''}")
    if facts:
        parts.append(f"It reported {' and '.join(facts)}{f' as of {as_of}' if as_of else ''}.")

    parts.append(f"Deposits are insured by the FDIC (certificate #{bank.get('CERT')}).")
    return " ".join(parts)


def credit_union_description(name: str, cu: dict) -> str:
    state = cu["state"]
    kind = CU_TYPE.get(cu["type"], "a credit union")
    parts = [f"{name} is {kind} headquartered in {location(city_case(cu['city']), state)}."]
    if cu["year_opened"].isdigit() and int(cu["year_opened"]) > 1800:
        parts.append(f"It was organized in {cu['year_opened']}.")

    facts = []
    assets = money(cu["assets_thousands"])
    if assets:
        facts.append(f"total assets of about {assets}")
    if cu["members"]:
        facts.append(f"{int(cu['members']):,} members")
    if cu["branches"]:
        facts.append(f"{cu['branches']} branch{'es' if cu['branches'] != 1 else ''}")
    as_of = month_year(cu["cycle_date"])
    if facts:
        joined = facts[0] if len(facts) == 1 else f"{', '.join(facts[:-1])} and {facts[-1]}"
        parts.append(f"It reported {joined}{f' as of {as_of}' if as_of else ''}, according to NCUA call report data.")

    if cu["type"] in ("1", "2"):
        parts.append(f"Deposits are insured by the NCUA (charter #{cu['charter']}).")
    return " ".join(parts)


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------

CU_RE = re.compile(r"\b(credit union|fcu|federal credit union)\b", re.I)
# Login-channel suffixes on provider names: "Gesa Credit Union - Personal", "Bank of X Business"
CHANNEL_RE = re.compile(
    r"[\s\-\u2013(]+(personal|business|commercial|retail|consumer|corporate|treasury|cash management|online|mobile)"
    r"(\s+(banking|online banking|accounts?))?\)?\s*$",
    re.I,
)


def base_name(name: str) -> str:
    # "Stockman Bank - Personal/Small Business (eBank)" -> "Stockman Bank"
    name = re.split(r"\s+[-\u2013]\s+", name)[0].strip()
    previous = None
    while previous != name:
        previous = name
        name = CHANNEL_RE.sub("", name).strip()
    return name


def cu_key(name: str) -> str:
    """'Navy Federal Credit Union' and NCUA 'NAVY FEDERAL' -> 'navy'"""
    key = normalize_name(name, drop_credit_union=True)
    return re.sub(r"\s+federal$", "", key).strip()


def is_credit_union(provider: dict) -> bool:
    return "credit-union" in (provider.get("bankType") or []) or bool(CU_RE.search(provider.get("name", "")))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="Report matches without writing files")
    parser.add_argument("--refresh", action="store_true", help="Re-download FDIC and NCUA data")
    parser.add_argument("--samples", type=int, default=5, help="Sample descriptions to print")
    args = parser.parse_args()

    banks = load_fdic_profiles(args.refresh)
    cus = load_ncua_profiles(args.refresh)

    by_host = collections.defaultdict(list)
    by_bank_name = collections.defaultdict(list)
    for bank in banks:
        site = normalize_website(bank.get("WEBADDR"))
        if site:
            by_host[website_host(site)].append(bank)
        by_bank_name[bank_key(bank.get("NAME", ""))].append(bank)

    by_cu_name = collections.defaultdict(list)
    for cu in cus:
        by_cu_name[cu_key(cu["name"])].append(cu)

    stats = collections.Counter()
    samples = []
    unmatched = []

    for path in sorted(ACCOUNT_PROVIDERS_PATH.glob("*.json")):
        provider = load_json(path)
        if provider.get("countryHQ") != "US":
            continue
        stats["us"] += 1
        if provider.get("description") or provider.get("desription"):
            stats["has_description"] += 1
            continue

        full_name = (provider.get("name") or "").strip()
        name = base_name(full_name) or full_name
        if name.isupper():
            name = title_case(name)  # "BRANCH BANKING AND TRUST COMPANY" -> "Branch Banking and Trust Company"
        description, how = None, None

        if is_credit_union(provider):
            hint = state_hint(name)
            candidates = by_cu_name.get(cu_key(name), [])
            if hint:
                candidates = [c for c in candidates if c["state"] == hint]
            if len(candidates) == 1:
                description, how = credit_union_description(name, candidates[0]), "ncua_name"
            else:
                stats[f"cu_{'ambiguous' if candidates else 'no_match'}"] += 1
        else:
            site = normalize_website(provider.get("websiteUrl"))
            host_matches = by_host.get(website_host(site), []) if site else []
            hint = state_hint(name)
            if hint:
                # "Bank Midwest (MN)" must not take the facts of an Iowa charter
                host_matches = [b for b in host_matches if (b.get("STALP") or "").upper() == hint]
            if len(host_matches) == 1:
                description, how = bank_description(name, host_matches[0]), "fdic_website"
            else:
                name_matches = by_bank_name.get(bank_key(name), [])
                hint = state_hint(name)
                if hint:
                    name_matches = [b for b in name_matches if (b.get("STALP") or "").upper() == hint]
                name_matches = [b for b in name_matches if city_hint_agrees(full_name, b.get("CITY", ""))]
                cu_clash = bool(by_cu_name.get(cu_key(name)))
                if len(name_matches) == 1 and not cu_clash:
                    description, how = bank_description(name, name_matches[0]), "fdic_name"
                else:
                    stats[f"bank_{'ambiguous' if len(host_matches) > 1 or len(name_matches) > 1 else 'no_match'}"] += 1

        if not description:
            unmatched.append({"id": provider["id"], "name": full_name, "websiteUrl": provider.get("websiteUrl")})
            continue

        stats[how] += 1
        if len(samples) < args.samples or provider["id"] == "atlantic-union-bank":
            samples.append((provider["id"], how, description))

        if not args.dry_run:
            # Put description right after name so files read naturally
            updated = {}
            for k, v in provider.items():
                updated[k] = v
                if k == "name":
                    updated["description"] = description
            if "description" not in updated:
                updated["description"] = description
            save_json(path, updated)

    report = REFERENCE_PATH / "us-description-unmatched.json"
    save_json(report, unmatched)

    print("\nResults")
    for key, value in sorted(stats.items()):
        print(f"  {key}: {value}")
    print(f"  written: {sum(stats[k] for k in ('fdic_website', 'fdic_name', 'ncua_name'))}{' (dry run)' if args.dry_run else ''}")
    print(f"  unmatched list: {report}")
    print("\nSamples")
    for pid, how, text in samples:
        print(f"- {pid} [{how}]\n  {text}")


if __name__ == "__main__":
    main()
