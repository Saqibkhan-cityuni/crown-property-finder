#!/usr/bin/env python3
"""
Crown Property Finder
=====================

Finds land and buildings in England & Wales that are still registered to
companies that have been DISSOLVED. When a company is dissolved, anything it
still owns usually passes to the Crown as "bona vacantia" and can be bought
from the Government Legal Department (or the Duchy of Lancaster / Duchy of
Cornwall in their areas).

Pipeline
--------
1. Companies House API  -> list of dissolved companies (date range + SIC codes)
2. HM Land Registry API -> "UK companies that own property" dataset (CCOD)
3. Match the two on company registration number (and name as a fallback)
4. Write matches.csv and an HTML report you can open in any browser

Only the Python standard library is used, so no installs are needed.

Quick start
-----------
    export CH_API_KEY="your-companies-house-key"
    export LR_API_KEY="your-land-registry-key"
    python3 crown_property_finder.py --from 2024-01-01 --to 2024-12-31

Try it with made-up data first (no keys needed):
    python3 crown_property_finder.py --demo
"""

from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import html
import io
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

CH_BASE = "https://api.company-information.service.gov.uk"
CH_SITE = "https://find-and-update.company-information.service.gov.uk/company/"
LR_BASE = "https://use-land-property-data.service.gov.uk/api/v1/datasets"
USER_AGENT = "Mozilla/5.0 (crown-property-finder)"  # LR API rejects requests without a browser-like UA

# Property-related SIC codes (2007 classification)
PROPERTY_SICS = {
    "68100": "Buying and selling of own real estate",
    "68201": "Renting and operating of Housing Association real estate",
    "68202": "Letting and operating of conference and exhibition centres",
    "68209": "Other letting and operating of own or leased real estate",
    "68310": "Real estate agencies",
    "68320": "Management of real estate on a fee or contract basis",
    "41100": "Development of building projects",
    "41201": "Construction of commercial buildings",
    "41202": "Construction of domestic buildings",
}

# Companies House: max 5,000 per page and nothing past result 10,000 per query
CH_PAGE_SIZE = 5000
CH_MAX_RESULTS = 10000
CH_PAUSE = 0.6  # 600 requests per 5 minutes is the published limit; stay well under

RESTORATION_YEARS = 6

csv.field_size_limit(10_000_000)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def norm_number(raw: str | None) -> str:
    """Normalise a company number: CCOD often drops leading zeros."""
    if not raw:
        return ""
    s = re.sub(r"\s+", "", str(raw)).upper()
    if not s:
        return ""
    if s.isdigit():
        return s.zfill(8)
    m = re.fullmatch(r"([A-Z]{2})(\d+)", s)
    if m:
        return m.group(1) + m.group(2).zfill(6)
    return s


_NAME_SUFFIX = re.compile(
    r"\b(LIMITED|LTD|PLC|LLP|L\.L\.P|COMPANY|CO|THE|PUBLIC LIMITED COMPANY)\b\.?"
)


def norm_name(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.upper().replace("&", " AND ")
    s = _NAME_SUFFIX.sub(" ", s)
    s = re.sub(r"[^A-Z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_date(s: str | None) -> dt.date | None:
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return dt.datetime.strptime(s.strip(), fmt).date()
        except ValueError:
            pass
    return None


def add_years(d: dt.date, years: int) -> dt.date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # 29 Feb
        return d.replace(year=d.year + years, day=28)


def crown_body(county: str, district: str) -> str:
    """Which Crown body usually deals with bona vacantia for this area.
    This is a rough guide only: Duchy boundaries follow the old county of
    Lancashire and Cornwall, so always confirm with the Bona Vacantia Division."""
    c = f"{county} {district}".upper()
    if "CORNWALL" in c or "SCILLY" in c:
        return "Duchy of Cornwall"
    lancs_hints = (
        "LANCASHIRE", "MERSEYSIDE", "GREATER MANCHESTER", "BLACKPOOL",
        "BLACKBURN", "LANCASTER", "PRESTON", "LIVERPOOL", "MANCHESTER",
        "WIGAN", "BOLTON", "BURY", "ROCHDALE", "OLDHAM", "SALFORD",
        "SEFTON", "WIRRAL", "KNOWSLEY", "ST. HELENS", "ST HELENS",
        "WARRINGTON", "FURNESS", "BARROW",
    )
    if any(h in c for h in lancs_hints):
        return "Check: possibly Duchy of Lancaster"
    return "Government Legal Department (BVD)"


# --------------------------------------------------------------------------- #
# Step 1: Companies House
# --------------------------------------------------------------------------- #
class CompaniesHouse:
    def __init__(self, api_key: str):
        token = base64.b64encode(f"{api_key}:".encode()).decode()
        self.headers = {"Authorization": f"Basic {token}", "User-Agent": USER_AGENT}

    def _get(self, path: str, params: dict) -> dict | None:
        url = f"{CH_BASE}{path}?{urllib.parse.urlencode(params, doseq=True)}"
        for attempt in range(6):
            req = urllib.request.Request(url, headers=self.headers)
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    time.sleep(CH_PAUSE)
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None  # no results for this query
                if e.code == 401:
                    sys.exit("Companies House rejected the API key (401). Check CH_API_KEY.")
                if e.code in (429, 500, 502, 503, 504):
                    wait = 30 if e.code == 429 else 5 * (attempt + 1)
                    log(f"  Companies House returned {e.code}; waiting {wait}s and retrying")
                    time.sleep(wait)
                    continue
                raise
            except urllib.error.URLError as e:
                log(f"  Network error ({e.reason}); retrying")
                time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"Companies House request kept failing: {url}")

    def _window(self, start: dt.date, end: dt.date, sics: list[str] | None) -> tuple[int, list[dict]]:
        params = {
            "company_status": "dissolved",
            "dissolved_from": start.isoformat(),
            "dissolved_to": end.isoformat(),
            "size": CH_PAGE_SIZE,
            "start_index": 0,
        }
        if sics:
            params["sic_codes"] = ",".join(sics)
        first = self._get("/advanced-search/companies", params)
        if not first:
            return 0, []
        hits = int(first.get("hits") or 0)
        items = list(first.get("items") or [])
        if hits > CH_MAX_RESULTS:
            return hits, []  # caller will split the window
        while len(items) < hits:
            params["start_index"] = len(items)
            page = self._get("/advanced-search/companies", params)
            batch = (page or {}).get("items") or []
            if not batch:
                break
            items.extend(batch)
        return hits, items

    def dissolved(self, start: dt.date, end: dt.date, sics: list[str] | None, on_company) -> int:
        """Fetch dissolved companies, splitting date windows to stay under the 10,000 cap.
        Each new company is passed to on_company(row) straight away, so memory stays low."""
        seen: set[str] = set()
        stack = [(start, end)]
        while stack:
            a, b = stack.pop()
            hits, items = self._window(a, b, sics)
            if hits > CH_MAX_RESULTS:
                if a == b:
                    log(f"  WARNING: {hits} dissolutions on {a}; only the first 10,000 can be read")
                    items = self._first_10k(a, sics)
                else:
                    mid = a + (b - a) // 2
                    stack.append((mid + dt.timedelta(days=1), b))
                    stack.append((a, mid))
                    continue
            for it in items:
                num = norm_number(it.get("company_number"))
                if num and num not in seen:
                    seen.add(num)
                    on_company(company_row(it))
            del items
            log(f"  {a} to {b}: {hits:,} companies (total so far {len(seen):,})")
        return len(seen)

    def _first_10k(self, day: dt.date, sics):
        items = []
        params = {
            "company_status": "dissolved",
            "dissolved_from": day.isoformat(),
            "dissolved_to": day.isoformat(),
            "size": CH_PAGE_SIZE,
        }
        if sics:
            params["sic_codes"] = ",".join(sics)
        for start_index in (0, CH_PAGE_SIZE):
            params["start_index"] = start_index
            page = self._get("/advanced-search/companies", params) or {}
            items.extend(page.get("items") or [])
        return items


def company_row(it: dict) -> dict:
    addr = it.get("registered_office_address") or {}
    return {
        "company_number": norm_number(it.get("company_number")),
        "company_name": it.get("company_name", ""),
        "company_status": it.get("company_status", ""),
        "date_of_creation": it.get("date_of_creation", ""),
        "date_of_cessation": it.get("date_of_cessation", ""),
        "sic_codes": ";".join(it.get("sic_codes") or []),
        "registered_office": ", ".join(
            str(addr[k]) for k in ("address_line_1", "address_line_2", "locality", "postal_code") if addr.get(k)
        ),
    }


COMPANY_FIELDS = [
    "company_number", "company_name", "company_status", "date_of_creation",
    "date_of_cessation", "sic_codes", "registered_office",
]


def save_companies(rows: list[dict], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COMPANY_FIELDS)
        w.writeheader()
        w.writerows(rows)


def load_companies(path: Path) -> dict[str, tuple]:
    """Load companies as number -> (name, date_of_cessation, sic_codes, registered_office).
    Tuples use far less memory than dicts, which matters on small servers."""
    out: dict[str, tuple] = {}
    with path.open(newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            n = norm_number(r.get("company_number"))
            if n:
                out[n] = (sys.intern(r.get("company_name") or ""), r.get("date_of_cessation") or "",
                          sys.intern(r.get("sic_codes") or ""), r.get("registered_office") or "")
    return out


# --------------------------------------------------------------------------- #
# Step 2: HM Land Registry (CCOD)
# --------------------------------------------------------------------------- #
def lr_get_json(url: str, api_key: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={"Authorization": api_key, "Accept": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            sys.exit(
                "Land Registry rejected the API key. Make sure LR_API_KEY is set and that you "
                "have accepted the licence for 'UK companies that own property' on the website."
            )
        raise


def download_ccod(api_key: str, dest_dir: Path) -> Path:
    """Ask the Land Registry API for the latest full CCOD file and download it."""
    info = lr_get_json(f"{LR_BASE}/ccod", api_key)
    result = info.get("result", info)
    resources = result.get("resources") or []
    names = [r.get("file_name") or r.get("name") for r in resources]
    full = [n for n in names if n and "FULL" in n.upper()]
    if not full:
        sys.exit(f"Could not find a full CCOD file in the Land Registry response. Files seen: {names}")
    file_name = sorted(full)[-1]
    target = dest_dir / file_name
    if target.exists() and target.stat().st_size > 0:
        log(f"Using already-downloaded {file_name}")
        return target

    link = lr_get_json(f"{LR_BASE}/ccod/{file_name}", api_key)
    url = (link.get("result") or link).get("download_url")
    if not url:
        sys.exit(f"Land Registry did not return a download link for {file_name}")

    log(f"Downloading {file_name} (this is large, a few hundred MB) ...")
    tmp = target.with_suffix(target.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=600) as r, tmp.open("wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done, last = 0, 0.0
        while chunk := r.read(1 << 20):
            f.write(chunk)
            done += len(chunk)
            if time.time() - last > 5:
                pct = f" ({done * 100 // total}%)" if total else ""
                log(f"  {done / 1e6:,.0f} MB{pct}")
                last = time.time()
    tmp.rename(target)
    return target


def open_ccod(path: Path):
    """Yield CSV rows from a CCOD .csv or .zip file without unpacking to disk."""
    if path.suffix.lower() == ".zip":
        zf = zipfile.ZipFile(path)
        inner = next(n for n in zf.namelist() if n.lower().endswith(".csv"))
        raw = zf.open(inner)
        text = io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace", newline="")
    else:
        text = path.open(encoding="utf-8-sig", errors="replace", newline="")
    yield from csv.DictReader(text)


def proprietors(row: dict) -> list[tuple[str, str, str]]:
    """Return (name, company number, address) for each proprietor on a title."""
    out = []
    for i in range(1, 5):
        name = row.get(f"Proprietor Name ({i})") or ""
        if not name.strip():
            continue
        num = row.get(f"Company Registration No. ({i})") or ""
        addr = ", ".join(
            a for a in (row.get(f"Proprietor ({i}) Address ({j})") or "" for j in range(1, 4)) if a.strip()
        )
        out.append((name.strip(), num.strip(), addr))
    return out


# --------------------------------------------------------------------------- #
# Step 3: Match
# --------------------------------------------------------------------------- #
MATCH_FIELDS = [
    "title_number", "tenure", "property_address", "postcode", "district", "county",
    "price_paid", "date_proprietor_added", "multiple_addresses",
    "company_number", "company_name", "match_type", "date_dissolved",
    "restoration_deadline", "days_until_restoration_deadline", "crown_body",
    "sic_codes", "registered_office", "companies_house_link",
    "epc_rating", "epc_date", "epc_years_old", "neglect_signals",
    "check_verdict", "check_notes", "unpaid_charges",
]


GENERIC_WORDS = {
    "HOUSING", "ASSOCIATION", "PROPERTY", "PROPERTIES", "DEVELOPMENT", "DEVELOPMENTS", "HOMES",
    "HOME", "ESTATE", "ESTATES", "INVESTMENT", "INVESTMENTS", "GROUP", "HOLDINGS", "HOLDING", "UK",
    "AND", "OF", "LAND", "LETTINGS", "MANAGEMENT", "SERVICES", "CONSTRUCTION", "BUILDERS", "TRUST",
}


def names_agree(a: str, b: str) -> bool:
    """True if the Land Registry owner name looks like the dissolved company's name.
    Generic words such as HOUSING or PROPERTIES are ignored, so 'Paragon Asra Housing
    Association' does not match 'PA Housing'."""
    A = set(norm_name(a).split()) - GENERIC_WORDS
    B = set(norm_name(b).split()) - GENERIC_WORDS
    if not A or not B:
        return norm_name(a) == norm_name(b) or not norm_name(a) or not norm_name(b)
    return len(A & B) / min(len(A), len(B)) >= 0.5


COMPANY_CATEGORIES = ("Limited Company or Public Limited Company", "Unlimited Company", "Limited Liability Partnership")


def match(ccod_path: Path, by_num: dict[str, tuple], today: dt.date) -> list[dict]:
    by_name: dict[str, str] = {}
    for num, c in by_num.items():
        n = norm_name(c[0])
        if n:
            by_name.setdefault(n, num)

    matches = []
    scanned = 0
    for row in open_ccod(ccod_path):
        scanned += 1
        if scanned % 500_000 == 0:
            log(f"  scanned {scanned:,} titles, {len(matches):,} matches so far")
        for idx, (name, num, _) in enumerate(proprietors(row), 1):
            how = ""
            n = norm_number(num)
            if n and n in by_num:
                # Land Registry numbers sometimes have typos, so check the names agree too.
                # A difference can also mean the company changed its name before dissolving.
                how = "company number" if names_agree(name, by_num[n][0]) else "number only, name differs (check!)"
                cat = row.get(f"Proprietorship Category ({idx})") or ""
                if cat and not cat.startswith(COMPANY_CATEGORIES):
                    how = "owner is not a company (check!)"
            elif not n:
                n = by_name.get(norm_name(name), "")
                how = "name only (check!)" if n else ""
            if not how:
                continue
            c_name, c_ceased, c_sics, c_office = by_num[n]
            dissolved = parse_date(c_ceased)
            added = parse_date(row.get("Date Proprietor Added"))
            if how == "company number" and added and dissolved and added > dissolved:
                # A dissolved company cannot buy land, so the number is probably wrong
                how = "registered after dissolution (check!)"
            deadline = add_years(dissolved, RESTORATION_YEARS) if dissolved else None
            matches.append({
                "title_number": row.get("Title Number", ""),
                "tenure": row.get("Tenure", ""),
                "property_address": row.get("Property Address", ""),
                "postcode": row.get("Postcode", ""),
                "district": row.get("District", ""),
                "county": row.get("County", ""),
                "price_paid": row.get("Price Paid", ""),
                "date_proprietor_added": row.get("Date Proprietor Added", ""),
                "multiple_addresses": row.get("Multiple Address Indicator", ""),
                "company_number": n,
                "company_name": c_name or name,
                "match_type": how,
                "date_dissolved": dissolved.isoformat() if dissolved else "",
                "restoration_deadline": deadline.isoformat() if deadline else "",
                "days_until_restoration_deadline": (deadline - today).days if deadline else "",
                "crown_body": crown_body(row.get("County", ""), row.get("District", "")),
                "sic_codes": c_sics,
                "registered_office": c_office,
                "companies_house_link": CH_SITE + n,
            })
            break  # one row per title
    log(f"Scanned {scanned:,} titles in total")
    return matches



# --------------------------------------------------------------------------- #
# Step 4 (optional): EPC check for signs a building is empty or neglected
# --------------------------------------------------------------------------- #
EPC_BASE = "https://api.get-energy-performance-data.communities.gov.uk/api"
NOT_A_BUILDING = re.compile(r"^(land|plot|strip|part of|a strip|parcel)|\bgarages?\b|parking|\bland\b", re.I)


def addr_key(text: str) -> str:
    """Flat and house numbers plus the first street word, for loose address matching.
    'Flat 2, 171 Laburnum Grove' -> '2 171 LABURNUM'; '167 Laburnum Grove' -> '167 LABURNUM'."""
    t = re.sub(r"\(.*?\)", " ", text or "").upper()
    t = re.sub(r"[^A-Z0-9 ]", " ", t)
    nums, street = [], ""
    for w in t.split():
        if w in ("FLAT", "APARTMENT", "UNIT", "AND", "TO"):
            continue
        if re.fullmatch(r"\d+[A-Z]?", w):
            nums.append(w)
        elif nums:
            street = w
            break
    if nums and street:
        return " ".join(nums + [street])
    return " ".join(t.split()[:2])


def addr_key_all(text: str) -> set:
    """Keys for each comma-separated part, so 'Flat 2, 171 Laburnum Grove' also yields '171 LABURNUM'."""
    keys = {addr_key(text)}
    parts = [p for p in (text or "").split(",") if p.strip()]
    for i in range(len(parts)):
        keys.add(addr_key(",".join(parts[i:])))
    return keys


def _find_list(obj):
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for k in ("data", "results", "rows", "certificates", "items"):
            if isinstance(obj.get(k), list):
                return obj[k]
        for v in obj.values():
            found = _find_list(v)
            if found:
                return found
    return []


def _flat(rec, prefix=""):
    """Flatten nested dicts so {'address': {'line1': ..}} becomes {'address_line1': ..}."""
    out = {}
    if isinstance(rec, dict):
        for k, v in rec.items():
            key = f"{prefix}_{k}" if prefix else str(k)
            if isinstance(v, dict):
                out.update(_flat(v, key))
            else:
                out[key] = v
    return out


def _address_text(rec: dict) -> str:
    """All address-like text in a record, in a stable order."""
    parts = [str(v) for k, v in sorted(rec.items()) if isinstance(v, str) and "address" in k.lower()
             and "town" not in k.lower() and "postcode" not in k.lower()]
    return ", ".join(parts)


def _pick(rec: dict, *needles):
    for k, v in rec.items():
        lk = k.lower().replace("-", "").replace("_", "")
        if all(n in lk for n in needles) and v not in (None, ""):
            return v
    return ""


class EpcRegister:
    def __init__(self, token: str):
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": USER_AGENT}
        self.cache: dict[str, list] = {}
        self.sample_logged = False

    def by_postcode(self, postcode: str) -> list[dict]:
        pc = postcode.strip().upper()
        if pc in self.cache:
            return self.cache[pc]
        records, page = [], 1
        while page <= 20:
            url = f"{EPC_BASE}/domestic/search?{urllib.parse.urlencode({'postcode': pc, 'page': page, 'pageSize': 500})}"
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=self.headers), timeout=60) as r:
                    batch = _find_list(json.loads(r.read() or b"[]"))
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    break
                if e.code in (401, 403):
                    sys.exit("The EPC register rejected the token. Check EPC_API_KEY.")
                if e.code == 429:
                    time.sleep(30)
                    continue
                log(f"  EPC lookup failed for {pc}: HTTP {e.code}")
                break
            except urllib.error.URLError as e:
                log(f"  EPC lookup failed for {pc}: {e.reason}")
                break
            if batch and not self.sample_logged:
                self.sample_logged = True
                log("  EPC sample record (for checking field names): " + json.dumps(batch[0])[:1500])
            records.extend(_flat(b) for b in batch)
            if len(batch) < 500:
                break
            page += 1
            time.sleep(0.2)
        time.sleep(0.2)
        self.cache[pc] = records
        return records


def add_epc_signals(matches: list[dict], epc: "EpcRegister | None", today: dt.date) -> None:
    """Add the latest EPC for each building, and simple signs it may be empty or neglected."""
    looked = 0
    stats = {"postcodes_with_epcs": 0, "matched": 0}
    for m in matches:
        signals = []
        try:
            years_owned = today.year - int((m.get("date_proprietor_added") or "")[-4:])
        except ValueError:
            years_owned = None
        building = not NOT_A_BUILDING.search(m["property_address"])
        if building and epc and m.get("postcode"):
            looked += 1
            if looked % 500 == 0:
                log(f"  EPC: checked {looked:,} buildings")
            key = addr_key(m["property_address"])
            best = None
            recs = epc.by_postcode(m["postcode"])
            stats["postcodes_with_epcs"] += bool(recs)
            for rec in recs:
                line = _address_text(rec)
                if addr_key(line) == key or (key and key in addr_key_all(line)):
                    d = str(_pick(rec, "registration", "date") or _pick(rec, "lodgement", "date") or _pick(rec, "inspection", "date"))[:10]
                    if not best or d > best[0]:
                        band = _pick(rec, "current", "band") or _pick(rec, "energy", "rating") or _pick(rec, "rating")
                        best = (d, str(band))
            if best:
                stats["matched"] += 1
                m["epc_date"], m["epc_rating"] = best[0], best[1].upper()[:1]
                epc_d = parse_date(best[0])
                if epc_d:
                    m["epc_years_old"] = round((today - epc_d).days / 365.25, 1)
                    if m["epc_years_old"] >= 10:
                        signals.append("EPC over 10 years old")
                if m["epc_rating"] in ("F", "G"):
                    signals.append(f"poor EPC ({m['epc_rating']})")
            else:
                signals.append("no EPC found")
        if building and years_owned is not None and years_owned >= 10:
            signals.append(f"owner unchanged {years_owned} yrs")
        m["neglect_signals"] = "; ".join(signals)
    if epc:
        log(f"EPC: checked {looked:,} buildings across {len(epc.cache):,} postcodes; "
            f"{stats['postcodes_with_epcs']:,} lookups returned certificates; {stats['matched']:,} buildings matched an EPC")


# --------------------------------------------------------------------------- #
# Step 5: free "trap" checks, learned from leads that turned out to be dead ends
# --------------------------------------------------------------------------- #
# Each check adds a plain-English reason. RED means "almost certainly not worth it",
# AMBER means "check this before spending money".
PPD_URL = "http://prod.publishing.service.gov.uk.s3.amazonaws.com/pp-{year}.csv"
PPD_FIRST_YEAR = 1995
MGMT_NAME = re.compile(
    r"MANAGEMENT (COMPANY|CO\b)|\bFREEHOLDS?\b|\bRESIDENTS?\b|\bRTM\b|\bLESSEES\b|^\s*\d.*MANAGEMENT"
    r"|\b(ROAD|STREET|COURT|HOUSE|LANE|AVENUE|CLOSE|PLACE|MEWS|GARDENS|TERRACE|DRIVE|SQUARE|LODGE|VIEW)\b.*\bMANAGEMENT\b",
    re.I)
LEFTOVER_WORDS = re.compile(r"^\s*(land|strip|part of|plot|parcel|garages?|forecourt|roadway|access|verge)|\bgarages\b|forecourt|roadway|\baccess\b", re.I)
DEVELOPER_SICS = {"41100", "41201", "41202", "68100"}
NOT_A_HOUSE = re.compile(r"\bflat\b|apartment|maisonette|\bland\b|garage|parking|\bunit\b|\bshop\b|office", re.I)


def outward(pc: str) -> str:
    return (pc or "").upper().strip().split(" ")[0]


def house_key(addr: str) -> tuple[str, str]:
    """('7', 'WILFRED') from '7 Wilfred Street, Accrington'."""
    t = re.sub(r"\(.*?\)", " ", addr or "").upper()
    m = re.match(r"\s*(\d+[A-Z]?)\s+([A-Z']+)", t)
    return (m.group(1), m.group(2)) if m else ("", "")


def distinctive_words(name: str) -> set[str]:
    stop = GENERIC_WORDS | {"LIMITED", "LTD", "PLC", "LLP", "THE", "CO", "COMPANY"}
    return {w for w in norm_name(name).split() if len(w) > 2 and w not in stop and not w.isdigit()}


def read_ppd(targets: list[dict], ppd_file: str | None, first_year: int) -> dict:
    """Stream the Land Registry Price Paid Data and keep only rows for the postcodes we care about.
    Returns {"by_pc": {postcode: [rows]}, "newbuild_by_out": {outward: [rows with new build]}}."""
    pcs = {m["postcode"].upper().strip() for m in targets if m.get("postcode")}
    outs = {outward(p) for p in pcs}
    by_pc: dict[str, list] = {}
    nb_out: dict[str, list] = {}

    def take(line_iter):
        for row in csv.reader(line_iter):
            if len(row) < 14:
                continue
            pc = row[3].upper().strip()
            rec = {"price": row[1], "date": row[2][:10], "postcode": pc, "type": row[4], "new": row[5],
                   "tenure": row[6], "paon": row[7].upper(), "saon": row[8].upper(), "street": row[9].upper()}
            if pc in pcs:
                by_pc.setdefault(pc, []).append(rec)
            if rec["new"] == "Y" and outward(pc) in outs:
                nb_out.setdefault(outward(pc), []).append(rec)

    if ppd_file:
        with open(ppd_file, encoding="utf-8", errors="replace", newline="") as f:
            take(f)
    else:
        for year in range(first_year, dt.date.today().year + 1):
            url = PPD_URL.format(year=year)
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=600) as r:
                    take(io.TextIOWrapper(r, encoding="utf-8", errors="replace", newline=""))
                log(f"  Price Paid {year}: done")
            except Exception as e:  # a missing year should not stop the run
                log(f"  Price Paid {year}: skipped ({e})")
    log(f"Price Paid: kept sales for {len(by_pc):,} postcodes and new builds in {len(nb_out):,} postcode districts")
    return {"by_pc": by_pc, "newbuild_by_out": nb_out}


def company_charges(ch: "CompaniesHouse", numbers: set[str]) -> dict[str, int]:
    """Number of outstanding charges (mortgages) for each company."""
    out = {}
    for i, n in enumerate(sorted(numbers), 1):
        d = ch._get(f"/company/{n}/charges", {"items_per_page": 100}) or {}
        out[n] = sum(1 for it in d.get("items") or [] if it.get("status") == "outstanding")
        if i % 200 == 0:
            log(f"  charges: checked {i:,} of {len(numbers):,} companies")
    return out


def add_trap_checks(matches: list[dict], all_matches: list[dict], ppd: dict | None, charges: dict | None) -> None:
    titles_per_company: dict[str, int] = {}
    for m in all_matches:
        titles_per_company[m["company_number"]] = titles_per_company.get(m["company_number"], 0) + 1
    for m in matches:
        red, amber = [], []
        addr, name = m["property_address"], m["company_name"]
        added = parse_date(m.get("date_proprietor_added"))
        sics = set((m.get("sic_codes") or "").replace(",", ";").split(";"))
        n_titles = titles_per_company.get(m["company_number"], 1)
        is_house = not NOT_A_HOUSE.search(addr) and bool(house_key(addr)[0])

        # 1. Owner is a flat-management or freehold company: the homes belong to leaseholders
        if MGMT_NAME.search(name):
            red.append("owner looks like a freehold/management company: flats probably owned by leaseholders")
        # 2. A company holding many houses usually owns only the ground rents
        if n_titles >= 5 and is_house:
            red.append(f"company held {n_titles} titles: often just ground-rent freeholds of leasehold houses")
        elif n_titles >= 5:
            amber.append(f"company held {n_titles} titles: may be estate leftovers")
        # 3. Leftover land from a development
        if LEFTOVER_WORDS.search(addr) and sics & DEVELOPER_SICS:
            amber.append("developer's land: check homes weren't already built and sold off")
        # 4. Unpaid mortgages
        if charges is not None and charges.get(m["company_number"]):
            amber.append(f"{charges[m['company_number']]} unpaid charge(s) at Companies House: a lender may have a claim")
        # 5. Price Paid Data checks
        if ppd is not None and m.get("postcode"):
            pc = m["postcode"].upper().strip()
            sales = ppd["by_pc"].get(pc, [])
            num, street = house_key(addr)
            if num and street:
                here = [s for s in sales if s["paon"] == num and s["street"].startswith(street) and not s["saon"]]
                lease = [s for s in here if s["tenure"] == "L"]
                if lease:
                    red.append(f"leasehold sale recorded here ({lease[-1]['date'][:4]}, £{int(lease[-1]['price']):,}): someone else probably owns the house")
                flats = [s for s in sales if s["paon"] == num and s["street"].startswith(street)
                         and s["saon"] and s["tenure"] == "L"]
                if flats:
                    red.append(f"{len({s['saon'] for s in flats})} flat(s) in this building sold on long leases: "
                               "the company probably only owned the freehold (ground rent)")
                later = [s for s in here if added and s["date"] > added.isoformat()]
                if later and not lease:
                    amber.append(f"this address sold again in {later[-1]['date'][:4]}: check the company still owns it")
            if added:
                nb_here = [s for s in sales if s["new"] == "Y" and s["date"] > added.isoformat()]
                if nb_here and not is_house:
                    red.append(f"{len(nb_here)} new-build home(s) sold at this postcode since the company bought it: probably already built")
                words = distinctive_words(name)
                if words:
                    nb_named = [s for s in ppd["newbuild_by_out"].get(outward(pc), [])
                                if s["date"] > added.isoformat() and words & set(s["street"].split())]
                    if nb_named:
                        red.append(f"new-build homes sold on '{nb_named[0]['street'].title()}' nearby, named like the company: it probably built there")
        if red:
            verdict = "Likely trap"
        elif amber:
            verdict = "Check first"
        else:
            verdict = "Passed free checks" if ppd is not None else "Not fully checked"
        m["check_verdict"] = verdict
        m["check_notes"] = "; ".join(red + amber)
        m["unpaid_charges"] = "" if charges is None else charges.get(m["company_number"], 0)


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def save_matches(matches: list[dict], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=MATCH_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(matches)


def write_report(matches: list[dict], companies_count: int, path: Path, settings: str) -> None:
    data = json.dumps(matches).replace("</", "<\\/")
    page = REPORT_TEMPLATE.replace("__DATA__", data)
    page = page.replace("__GENERATED__", html.escape(dt.datetime.now().strftime("%d %b %Y, %H:%M")))
    page = page.replace("__COMPANIES__", f"{companies_count:,}")
    page = page.replace("__SETTINGS__", html.escape(settings))
    path.write_text(page, encoding="utf-8")


REPORT_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en-GB"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Crown Property Finder report</title>
<style>
:root{--ink:#1d2321;--muted:#5d6763;--line:#dfe3df;--bg:#f6f5f1;--card:#fff;--accent:#1f5c4a;--warn:#a5531d;--bad:#9b2c2c}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 "Iowan Old Style",Georgia,serif;color:var(--ink);background:var(--bg)}
header{padding:32px 32px 20px;border-bottom:1px solid var(--line);background:var(--card)}
h1{margin:0 0 4px;font-size:28px;font-weight:600;letter-spacing:-.01em}
.sub{color:var(--muted);font:13px/1.4 system-ui,sans-serif}
.stats{display:flex;gap:32px;margin-top:20px;font-family:system-ui,sans-serif}
.stat b{display:block;font-size:26px;font-weight:600;color:var(--accent)}.stat span{font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.06em}
.bar{display:flex;flex-wrap:wrap;gap:10px;padding:16px 32px;font-family:system-ui,sans-serif;align-items:center}
input,select{font:inherit;font-size:14px;padding:7px 10px;border:1px solid var(--line);border-radius:6px;background:#fff}
input[type=search]{min-width:280px}
.wrap{padding:0 32px 40px;overflow-x:auto}
table{width:100%;border-collapse:collapse;background:var(--card);font:13.5px/1.4 system-ui,sans-serif;border:1px solid var(--line)}
th{position:sticky;top:0;background:#eef0ec;text-align:left;padding:9px 10px;font-weight:600;cursor:pointer;white-space:nowrap;border-bottom:1px solid var(--line)}
td{padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:top}
tr:hover td{background:#fafaf7}
a{color:var(--accent)}
.pill{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;white-space:nowrap}
.ok{background:#e3efe9;color:var(--accent)}.trap{background:#f6dddd;color:var(--bad)}.soon{background:#f8ead9;color:var(--warn)}.past{background:#f6dddd;color:var(--bad)}
.note{max-width:900px;margin:0 32px 40px;font-size:14px;color:var(--muted)}
.muted{color:var(--muted)}
</style></head><body>
<header>
<h1>Property still owned by dissolved companies</h1>
<div class="sub">Generated __GENERATED__ · __SETTINGS__</div>
<div class="stats">
<div class="stat"><b>__COMPANIES__</b><span>dissolved companies checked</span></div>
<div class="stat"><b id="nTitles">0</b><span>matching titles</span></div>
<div class="stat"><b id="nShown">0</b><span>shown</span></div>
</div>
</header>
<div class="bar">
<input type="search" id="q" placeholder="Search address, postcode, company…">
<select id="tenure"><option value="">Any tenure</option><option>Freehold</option><option>Leasehold</option></select>
<select id="body"><option value="">Any Crown body</option></select>
<select id="window"><option value="">Any restoration window</option><option value="open">Still restorable (under 6 years)</option><option value="closed">Past 6 years</option></select>
<label><input type="checkbox" id="numOnly" checked> Number matches only</label>
<label><input type="checkbox" id="neglect"> Signs of neglect only</label>
<select id="verdict"><option value="notrap">Hide likely traps</option><option value="pass">Passed free checks only</option><option value="">Show everything</option></select>
</div>
<div class="wrap"><table><thead><tr>
<th data-k="property_address">Property</th><th data-k="tenure">Tenure</th><th data-k="title_number">Title</th>
<th data-k="company_name">Owner (dissolved)</th><th data-k="date_dissolved">Dissolved</th>
<th data-k="days_until_restoration_deadline">Restoration window</th><th data-k="price_paid">Price paid</th><th data-k="epc_rating">EPC</th><th data-k="neglect_signals">Signs of neglect</th><th data-k="check_verdict">Free checks</th><th data-k="crown_body">Deal with</th>
</tr></thead><tbody id="rows"></tbody></table></div>
<p class="note"><b>Free checks</b> flag the traps found so far: houses that are really leasehold (someone else owns the house and the company only had the ground rent), owners that are flat-management companies, developers' leftover land where homes were already built and sold, titles that were sold off later, and unpaid mortgages. "Passed free checks" is not a guarantee. Still check the free title summary and, before offering, the £7 register.</p>
<p class="note">A match means the Land Registry still shows a dissolved company as owner. Before making an offer: buy the official title register (about £7) to check mortgages and charges, confirm with the Bona Vacantia Division that the property has passed to the Crown, and have a solicitor check that no one is applying to restore the company. Within six years of dissolution a company can usually be restored, which can undo a sale to you.</p>
<script>
const D=__DATA__;
const $=s=>document.querySelector(s);let sortK="days_until_restoration_deadline",dir=1;
const bodies=[...new Set(D.map(r=>r.crown_body))].sort();bodies.forEach(b=>{const o=document.createElement("option");o.textContent=b;$("#body").append(o)});
$("#nTitles").textContent=D.length.toLocaleString();
function esc(s){return String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]))}
function win(r){const d=r.days_until_restoration_deadline;if(d===""||d==null)return'<span class="muted">unknown</span>';
 if(d<0)return'<span class="pill ok" title="Six years have passed, so restoring the company is much harder">closed '+r.restoration_deadline+'</span>';
 const y=(d/365).toFixed(1);return'<span class="pill '+(d<365?"soon":"past")+'" title="The company could still be restored until '+r.restoration_deadline+'">restorable for '+y+' yrs</span>'}
function render(){const q=$("#q").value.toLowerCase(),t=$("#tenure").value,b=$("#body").value,w=$("#window").value,n=$("#numOnly").checked;
 let r=D.filter(x=>(!q||(x.property_address+" "+x.postcode+" "+x.company_name+" "+x.title_number).toLowerCase().includes(q))
  &&(!t||x.tenure===t)&&(!b||x.crown_body===b)&&(!n||x.match_type==="company number")&&(!$("#neglect").checked||x.neglect_signals)
  &&(($("#verdict").value==="")||($("#verdict").value==="notrap"?x.check_verdict!=="Likely trap":x.check_verdict==="Passed free checks"))
  &&(!w||(w==="open"?x.days_until_restoration_deadline>=0:x.days_until_restoration_deadline<0)));
 r.sort((a,c)=>{let A=a[sortK],C=c[sortK];const nA=parseFloat(A),nC=parseFloat(C);if(!isNaN(nA)&&!isNaN(nC)){A=nA;C=nC}return(A>C?1:A<C?-1:0)*dir});
 $("#nShown").textContent=r.length.toLocaleString();
 $("#rows").innerHTML=r.slice(0,3000).map(x=>`<tr>
 <td>${esc(x.property_address)}<br><span class="muted">${esc(x.district)}${x.multiple_addresses==="Y"?" · multiple addresses":""}</span></td>
 <td>${esc(x.tenure)}</td>
 <td><a href="https://search-property-information.service.gov.uk/" target="_blank" rel="noopener" title="Buy the title register">${esc(x.title_number)}</a></td>
 <td><a href="${esc(x.companies_house_link)}" target="_blank" rel="noopener">${esc(x.company_name)}</a><br><span class="muted">${esc(x.company_number)}${x.match_type!=="company number"?" · "+esc(x.match_type):""}</span></td>
 <td>${esc(x.date_dissolved)}</td><td>${win(x)}</td>
 <td>${x.price_paid?"£"+Number(x.price_paid).toLocaleString():'<span class="muted">—</span>'}</td>
 <td>${x.epc_rating?esc(x.epc_rating)+'<br><span class="muted">'+esc(x.epc_date)+'</span>':'<span class="muted">—</span>'}</td>
 <td>${x.neglect_signals?'<span class="pill soon">'+esc(x.neglect_signals).replace(/; /g,'</span> <span class="pill soon">')+'</span>':''}</td>
 <td>${x.check_verdict?'<span class="pill '+(x.check_verdict==="Likely trap"?"trap":x.check_verdict==="Check first"?"soon":"ok")+'">'+esc(x.check_verdict)+'</span>'+(x.check_notes?'<br><span class="muted">'+esc(x.check_notes).replace(/; /g,'<br>')+'</span>':''):'<span class="muted">—</span>'}</td>
 <td>${esc(x.crown_body)}</td></tr>`).join("");}
document.querySelectorAll("th").forEach(th=>th.onclick=()=>{const k=th.dataset.k;dir=sortK===k?-dir:1;sortK=k;render()});
["#q","#tenure","#body","#window","#numOnly","#neglect","#verdict"].forEach(s=>$(s).addEventListener("input",render));render();
</script></body></html>"""


# --------------------------------------------------------------------------- #
# Demo data (no API keys needed)
# --------------------------------------------------------------------------- #
def build_demo(dir_: Path) -> tuple[list[dict], Path]:
    rnd = random.Random(7)
    words = ["Oak", "Harbour", "Granite", "Meadow", "Kingsway", "Albion", "Beacon", "Willow", "Crescent", "Victoria"]
    kinds = ["Properties", "Estates", "Lettings", "Developments", "Homes", "Investments"]
    places = [
        ("LEEDS", "WEST YORKSHIRE", "LS6"), ("BRISTOL", "CITY OF BRISTOL", "BS3"),
        ("PRESTON", "LANCASHIRE", "PR1"), ("TRURO", "CORNWALL", "TR1"),
        ("CARDIFF", "CARDIFF", "CF24"), ("NOTTINGHAM", "NOTTINGHAM", "NG7"),
        ("LIVERPOOL", "MERSEYSIDE", "L15"), ("NORWICH", "NORFOLK", "NR2"),
    ]
    streets = ["Station Road", "Mill Lane", "Church Street", "Park Avenue", "High Street", "Victoria Terrace"]
    today = dt.date.today()
    companies = []
    for i in range(60):
        dissolved = today - dt.timedelta(days=rnd.randint(30, 9 * 365))
        companies.append({
            "company_number": norm_number(str(rnd.randint(4_000_000, 15_000_000))),
            "company_name": f"{rnd.choice(words)} {rnd.choice(kinds)} {rnd.choice(['Limited', 'Ltd'])}".upper(),
            "company_status": "dissolved",
            "date_of_creation": (dissolved - dt.timedelta(days=rnd.randint(400, 6000))).isoformat(),
            "date_of_cessation": dissolved.isoformat(),
            "sic_codes": rnd.choice(["68100", "68209", "68209;68320", "41100"]),
            "registered_office": f"{rnd.randint(1, 99)} {rnd.choice(streets)}, {rnd.choice(places)[0].title()}",
        })

    header = [
        "Title Number", "Tenure", "Property Address", "District", "County", "Region", "Postcode",
        "Multiple Address Indicator", "Price Paid",
    ]
    for i in range(1, 5):
        header += [f"Proprietor Name ({i})", f"Company Registration No. ({i})", f"Proprietorship Category ({i})",
                   f"Proprietor ({i}) Address (1)", f"Proprietor ({i}) Address (2)", f"Proprietor ({i}) Address (3)"]
    header += ["Date Proprietor Added", "Additional Proprietor Indicator"]

    csv_buf = io.StringIO()
    w = csv.DictWriter(csv_buf, fieldnames=header)
    w.writeheader()
    owners = companies[:25] + [None] * 400  # 25 dissolved owners hidden among live ones
    for k, c in enumerate(owners):
        town, county, pc = rnd.choice(places)
        row = {h: "" for h in header}
        row.update({
            "Title Number": f"{rnd.choice(['WYK', 'BL', 'LAN', 'CL', 'WA', 'NT', 'MS', 'NK'])}{rnd.randint(10000, 999999)}",
            "Tenure": rnd.choice(["Freehold", "Freehold", "Leasehold"]),
            "Property Address": f"{rnd.randint(1, 180)} {rnd.choice(streets)}, {town.title()} ({pc} {rnd.randint(1, 9)}{rnd.choice('ABDEFGH')}{rnd.choice('JLNPQRSTUW')})",
            "District": town, "County": county, "Region": "",
            "Postcode": f"{pc} {rnd.randint(1, 9)}{rnd.choice('ABDEFGH')}{rnd.choice('JLNPQRSTUW')}",
            "Multiple Address Indicator": "N",
            "Price Paid": str(rnd.choice([None, rnd.randint(60, 600) * 1000]) or ""),
            "Proprietorship Category (1)": "Limited Company or Public Limited Company",
            "Date Proprietor Added": (today - dt.timedelta(days=rnd.randint(400, 7000))).strftime("%d-%m-%Y"),
        })
        if c:
            row["Proprietor Name (1)"] = c["company_name"]
            # Strip leading zeros like the real file sometimes does
            row["Company Registration No. (1)"] = c["company_number"].lstrip("0")
        else:
            row["Proprietor Name (1)"] = f"LIVE COMPANY {k} LIMITED"
            row["Company Registration No. (1)"] = str(rnd.randint(1_000_000, 3_000_000))
        w.writerow(row)

    zpath = dir_ / "CCOD_FULL_DEMO.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("CCOD_FULL_DEMO.csv", csv_buf.getvalue())
    return companies, zpath


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> None:
    today = dt.date.today()
    p = argparse.ArgumentParser(
        description="Find property still registered to dissolved UK companies (England & Wales).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--from", dest="date_from", default=(today - dt.timedelta(days=365 * 12)).isoformat(),
                   help="Dissolved on or after this date (YYYY-MM-DD). Default: 12 years ago.")
    p.add_argument("--to", dest="date_to", default=today.isoformat(), help="Dissolved on or before this date. Default: today.")
    p.add_argument("--sic", default=",".join(PROPERTY_SICS),
                   help="Comma-separated SIC codes to filter on. Default: property and development codes.")
    p.add_argument("--all-sics", action="store_true", help="Don't filter by SIC code (many more companies, slower).")
    p.add_argument("--ch-key", default=os.environ.get("CH_API_KEY"), help="Companies House API key (or set CH_API_KEY).")
    p.add_argument("--lr-key", default=os.environ.get("LR_API_KEY"), help="Land Registry API key (or set LR_API_KEY).")
    p.add_argument("--ccod-file", help="Use a CCOD .zip or .csv you already downloaded instead of the Land Registry API.")
    p.add_argument("--companies-file", help="Reuse a dissolved_companies.csv from an earlier run instead of calling Companies House.")
    p.add_argument("--out", default="output", help="Folder for results. Default: ./output")
    p.add_argument("--demo", action="store_true", help="Run on made-up sample data, no keys needed.")
    p.add_argument("--epc-key", default=os.environ.get("EPC_API_KEY"),
                   help="EPC register bearer token (or set EPC_API_KEY). Adds EPC ratings and signs a building may be empty.")
    p.add_argument("--epc-all", action="store_true",
                   help="Check EPCs for every match. By default only number matches whose restoration window has closed are checked.")
    p.add_argument("--ppd-file", help="Use a Price Paid Data CSV you already have instead of downloading it.")
    p.add_argument("--ppd-from", type=int, default=PPD_FIRST_YEAR, help="First year of Price Paid Data to download.")
    p.add_argument("--no-checks", action="store_true", help="Skip the trap checks (Price Paid Data and charges).")
    a = p.parse_args()

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    sics = None if a.all_sics else [s.strip() for s in a.sic.split(",") if s.strip()]

    # ---- Step 1: dissolved companies
    if a.demo:
        log("DEMO MODE: using made-up companies and a made-up Land Registry file")
        demo_rows, ccod_path = build_demo(out)
        save_companies(demo_rows, out / "dissolved_companies.csv")
        companies = load_companies(out / "dissolved_companies.csv")
        settings = "Demo data"
    else:
        settings = f"Dissolved {a.date_from} to {a.date_to}; SIC: {'all' if not sics else ', '.join(sics)}"
        if a.companies_file:
            companies_path = Path(a.companies_file)
        else:
            if not a.ch_key:
                sys.exit("Set CH_API_KEY (or pass --ch-key). Get a free key at https://developer.company-information.service.gov.uk/")
            start, end = parse_date(a.date_from), parse_date(a.date_to)
            if not start or not end or start > end:
                sys.exit("Dates must be YYYY-MM-DD with --from before --to")
            log(f"Step 1: fetching dissolved companies from Companies House ({settings})")
            companies_path = out / "dissolved_companies.csv"
            tmp = companies_path.with_suffix(".csv.part")
            with tmp.open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=COMPANY_FIELDS)
                w.writeheader()
                n = CompaniesHouse(a.ch_key).dissolved(start, end, sics, w.writerow)
            tmp.replace(companies_path)
            log(f"Saved {n:,} companies to {companies_path}")
        companies = load_companies(companies_path)

        # ---- Step 2: Land Registry
        if a.ccod_file:
            ccod_path = Path(a.ccod_file)
        else:
            if not a.lr_key:
                sys.exit("Set LR_API_KEY (or pass --lr-key, or --ccod-file). Sign up free at https://use-land-property-data.service.gov.uk/")
            log("Step 2: getting the 'UK companies that own property' file from HM Land Registry")
            ccod_path = download_ccod(a.lr_key, out)

    # ---- Step 3: match
    log(f"Step 3: matching {len(companies):,} dissolved companies against {ccod_path.name}")
    matches = match(ccod_path, companies, today)
    matches.sort(key=lambda m: (m["days_until_restoration_deadline"] == "", m["days_until_restoration_deadline"] or 0))
    if a.epc_key and not a.demo:
        log("Step 4: checking the EPC register for signs buildings are empty or neglected")
        targets = matches if a.epc_all else [
            m for m in matches if m["match_type"] == "company number"
            and m["days_until_restoration_deadline"] != "" and m["days_until_restoration_deadline"] < 0]
        add_epc_signals(targets, EpcRegister(a.epc_key), today)
        for m in matches:
            m.setdefault("neglect_signals", "")
    else:
        add_epc_signals(matches, None, today)

    # ---- Step 5: trap checks on the leads that matter (number matches, restoration window closed)
    leads = [m for m in matches if m["match_type"] == "company number"
             and m["days_until_restoration_deadline"] != "" and m["days_until_restoration_deadline"] < 0]
    ppd = charges = None
    if not a.no_checks and not a.demo:
        log(f"Step 5: trap checks on {len(leads):,} leads (Price Paid Data and unpaid charges)")
        ppd = read_ppd(leads, a.ppd_file, a.ppd_from)
        if a.ch_key:
            charges = company_charges(CompaniesHouse(a.ch_key), {m["company_number"] for m in leads})
    add_trap_checks(leads, matches, ppd, charges)
    for m in matches:
        m.setdefault("check_verdict", "")
        m.setdefault("check_notes", "")
        m.setdefault("unpaid_charges", "")
    if ppd is not None:
        from collections import Counter
        log("Checks: " + ", ".join(f"{k}: {v:,}" for k, v in Counter(m["check_verdict"] for m in leads).items()))
    save_matches(matches, out / "matches.csv")
    write_report(matches, len(companies), out / "report.html", settings)
    log(f"Done: {len(matches):,} titles still owned by dissolved companies")
    log(f"  Spreadsheet: {out / 'matches.csv'}")
    log(f"  Report:      {out / 'report.html'}  (open in your browser)")


if __name__ == "__main__":
    main()
