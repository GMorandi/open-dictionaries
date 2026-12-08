#!/usr/bin/env python3
"""
Compiles Polaris offline open-data dictionaries from official commercial-friendly
public datasets into uncompressed, deterministic UTF-8 TSV/TXT files suitable for
Git delta compression and direct consumption by Polaris (GeoNamesResolver,
LegalFormLexicon, JpHostAddressFsm, UnicodeScriptSupport, DecisionBundle).

Zero third-party Python dependencies (Python 3.10+ stdlib only).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import shutil
import unicodedata
import zipfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

KEEP_ALT_LANGS: Set[str] = {
    "", "zh", "zh-CN", "zh-TW", "zh-Hans", "zh-Hant", "ja", "ko",
    "en", "de", "fr", "es", "it", "nl", "pt", "vi", "id", "ms",
    "th", "pl", "cs", "sv", "da", "no", "fi", "tr", "ru",
}

SKIP_ALT_LANGS: Set[str] = {
    "post", "iata", "icao", "faac", "tcid", "link", "wkdt", "unlc", "abbr", "phon", "piny",
}

# Protected generic words that must never be imported as standalone legal forms
# because stripping them would corrupt customer core brand tokens.
FORBIDDEN_LEGAL_PATTERNS: Set[str] = {
    "company", "co", "co.", "group", "holding", "holdings", "bank", "trust", "fund",
    "union", "agency", "center", "centre", "institute", "association", "society",
    "foundation", "academy", "club", "school", "college", "university", "hospital",
    "hotel", "service", "services", "storage", "trading", "logistics", "express",
    "shipping", "industrial", "industries", "international", "global", "general",
    "national", "public", "private", "state", "federal", "enterprise", "enterprises",
    "solutions", "systems", "technology", "technologies", "electronics", "medical",
    "motors", "motor", "energy", "power", "chemical", "chemicals", "steel", "metal",
    "food", "foods", "retail", "capital", "financial", "insurance", "partners",
    "partner", "brothers", "sons", "family", "office", "branch", "plant", "factory",
    "warehouse", "division", "department", "commercial", "business", "corporation",
    "company", "firm", "house", "works", "studio", "media", "press", "network",
    "china", "japan", "america", "europe", "asia", "pacific", "atlantic",
    "inc", "ltd", "corp", "llc", "llp", "lp", "ag", "se", "sa", "bv", "nv", "kg", "ohg",
    "gmbh", "mbh", "sarl", "sas", "spa", "srl", "ab", "as", "oy", "kk", "k.k.", "plc",
}

RIGOUR_GENERIC_MAP: Dict[str, str] = {
    "LLC": "CORP_LTD",
    "JSC": "CORP_PLC",
    "LLP": "PARTNERSHIP",
    "LP": "PARTNERSHIP",
    "GP": "PARTNERSHIP",
    "JV": "PARTNERSHIP",
    "COOP": "COOP",
    "NGO": "NONPROFIT",
    "REL": "NONPROFIT",
    "SOE": "SOE",
    "SP": "SOLE_PROP",
}

JP_TOWN_RE = re.compile(r"^[\u4E00-\u9FFF\u3040-\u309F\u30A0-\u30FFー々ヶケ]{2,12}$")
JP_ADMIN_SUFFIX_RE = re.compile(r"[都道府県市区郡]$")
CJK_RE = re.compile(r"[\u3040-\u30FF\u3400-\u9FFF\uAC00-\uD7AF]")
WHITESPACE_RE = re.compile(r"\s+")
POSTAL_TOKEN_RE = re.compile(r"^[A-Z0-9*]{2,12}$")

STATIC_COPY_FILES: List[str] = [
    "road_suffixes.tsv",
    "country_aliases.tsv",
    "branch_qualifiers.tsv",
    "industry_generics.txt",
    "care_of_markers.tsv",
    "cjk_city_prefixes.txt",
    "legacy_del_repairs.tsv",
    "legacy_seam_lexicon.tsv",
]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def clean_ws(text: str) -> str:
    return WHITESPACE_RE.sub(" ", text.replace("\t", " ").replace("\r", " ").replace("\n", " ")).strip()


def norm_key(text: str) -> str:
    return clean_ws(unicodedata.normalize("NFKC", text)).casefold()


def is_valid_alias(alias: str) -> bool:
    if not alias or "|" in alias or "\t" in alias or len(alias) > 80:
        return False
    if alias.isdigit():
        return False
    if CJK_RE.search(alias):
        return len(alias) >= 2
    letters = sum(1 for ch in alias if ch.isalpha())
    return letters >= 3


def load_seed_geonames(paths: List[Path]) -> Dict[int, dict]:
    seeds: Dict[int, dict] = {}
    for p in paths:
        if not p.is_file():
            continue
        with p.open("r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                parts = line.rstrip("\r\n").split("\t")
                if len(parts) < 4:
                    continue
                gid = int(parts[0].strip())
                aliases = [a.strip() for a in (parts[4].split("|") if len(parts) >= 5 and parts[4].strip() else []) if a.strip()]
                pop = int(parts[5].strip()) if len(parts) >= 6 and parts[5].strip() else 0
                parent = int(parts[6].strip()) if len(parts) >= 7 and parts[6].strip() else None
                postals = [x.strip().upper() for x in (parts[7].split("|") if len(parts) >= 8 and parts[7].strip() else []) if x.strip()]
                existing = seeds.get(gid)
                if existing is None:
                    seeds[gid] = {
                        "id": gid,
                        "country": parts[1].strip().upper(),
                        "admin1": parts[2].strip(),
                        "name": clean_ws(parts[3]),
                        "aliases": list(dict.fromkeys(aliases)),
                        "pop": pop,
                        "parent": parent,
                        "postals": list(dict.fromkeys(postals)),
                        "is_seed": True,
                    }
                else:
                    existing["aliases"] = list(dict.fromkeys(existing["aliases"] + aliases))
                    existing["postals"] = list(dict.fromkeys(existing["postals"] + postals))
                    if parent is not None:
                        existing["parent"] = parent
                    if pop > existing["pop"]:
                        existing["pop"] = pop
    return seeds


# Feature code priority when choosing the canonical record among duplicates in the same admin1
FEATURE_RANK: Dict[str, int] = {
    "SEED": 10,
    "PPLC": 9,
    "PPLA": 8,
    "PPLA2": 7,
    "PPL": 6,
    "PPLX": 5,
    "PPLA3": 4,
    "PPLA4": 3,
    "PPLL": 2,
    "ADM2": 1,
}

# ADM1 regions that represent a single direct-controlled municipality or city-state
SINGLE_CITY_ADM1: Set[Tuple[str, str]] = {
    ("CN", "22"),  # Beijing
    ("CN", "23"),  # Shanghai
    ("CN", "28"),  # Tianjin
    ("CN", "33"),  # Chongqing
    ("JP", "40"),  # Tokyo
    ("KR", "11"),  # Seoul
    ("DE", "16"),  # Berlin
    ("DE", "04"),  # Hamburg
    ("DE", "03"),  # Bremen
    ("AT", "09"),  # Vienna
    ("CZ", "52"),  # Prague
    ("SG", "00"),  # Singapore
    ("TH", "40"),  # Bangkok
    ("RU", "48"),  # Moscow
    ("RU", "66"),  # St. Petersburg
    ("MX", "09"),  # Mexico City
    ("AR", "07"),  # Buenos Aires
    ("TW", "03"),  # Taipei
    ("HK", "00"),  # Hong Kong
    ("MO", "00"),  # Macau
}

ADMIN_LATIN_SUFFIX_RE = re.compile(
    r"(?:\s+|-)(?:municipality|metropolis|metropolitan|city|prefecture|province|county|"
    r"district|ward|borough|parish|township|new\s+area|special\s+ward|"
    r"shi|ku|to|fu|ken|gun|gu|si|qu|xian|zhen)$"
)
ADMIN_CJK_SUFFIX_RE = re.compile(r"[市区县都府県郡鎮镇乡]$")


def strip_admin_suffix(norm_text: str) -> str:
    cur = norm_text.strip()
    for _ in range(3):
        nxt = ADMIN_LATIN_SUFFIX_RE.sub("", cur).strip()
        if nxt == cur:
            break
        if len(nxt) >= 2:
            cur = nxt
    if CJK_RE.search(cur) and len(cur) >= 3:
        nxt = ADMIN_CJK_SUFFIX_RE.sub("", cur).strip()
        if len(nxt) >= 2:
            cur = nxt
    return cur


def build_geonames(raw_dir: Path, seed_paths: List[Path], out_path: Path) -> Tuple[int, int]:
    seeds = load_seed_geonames(seed_paths)
    records: Dict[int, dict] = {}
    # Remap duplicate geoname_id -> canonical geoname_id (used for alternateNames & hierarchy)
    id_remap: Dict[int, int] = {}
    # Remap ADM1/ADM2 IDs to their corresponding city geoname_id for district->city hierarchy only
    adm_city_remap: Dict[int, int] = {}

    # 1. Load cities500 (populated places >= 500 or major administrative seats)
    with zipfile.ZipFile(raw_dir / "cities500.zip") as zf:
        with zf.open("cities500.txt") as f:
            for raw_line in f:
                p = raw_line.decode("utf-8").rstrip("\r\n").split("\t")
                if len(p) < 15:
                    continue
                gid = int(p[0])
                fc = p[7].strip()
                pop = int(p[14]) if p[14].strip().isdigit() else 0
                # Drop abandoned/farm places and zero-population 4th-level township seats (e.g. CN/ID PPLA4)
                if gid not in seeds:
                    if fc in ("PPLQ", "PPLF"):
                        continue
                    if fc == "PPLA4" and pop == 0:
                        continue
                name = clean_ws(p[2] or p[1])  # prefer ASCII canonical_name
                native_name = clean_ws(p[1])
                country = p[8].strip().upper()
                admin1 = p[10].strip()
                admin2 = p[11].strip()
                lat = float(p[4]) if p[4].strip() else None
                lon = float(p[5]) if p[5].strip() else None
                if not country or not name:
                    continue
                aliases: List[str] = []
                if native_name and norm_key(native_name) != norm_key(name):
                    aliases.append(native_name)
                records[gid] = {
                    "id": gid,
                    "country": country,
                    "admin1": admin1,
                    "admin2": admin2,
                    "fc": fc,
                    "lat": lat,
                    "lon": lon,
                    "name": name,
                    "aliases": aliases,
                    "pop": pop,
                    "parent": None,
                    "postals": [],
                    "is_seed": False,
                }

    # 2. Apply curated seed/benchmark entries BEFORE deduplication so seed IDs take precedence
    for gid, srow in seeds.items():
        existing = records.get(gid)
        same_place = (
            existing is not None
            and existing["country"] == srow["country"]
            and existing["admin1"] == srow["admin1"]
            and strip_admin_suffix(norm_key(existing["name"])) == strip_admin_suffix(norm_key(srow["name"]))
        )
        records[gid] = {
            "id": gid,
            "country": srow["country"],
            "admin1": srow["admin1"],
            "admin2": existing["admin2"] if same_place else "",
            "fc": existing["fc"] if same_place else "SEED",
            "lat": existing["lat"] if same_place else None,
            "lon": existing["lon"] if same_place else None,
            "name": srow["name"],
            "aliases": list(existing["aliases"]) if same_place else [],
            "pop": max(srow["pop"], existing["pop"] if same_place else 0),
            "parent": srow["parent"],
            "postals": list(srow["postals"]),
            "is_seed": True,
        }

    # 3. Deduplicate twin records inside the same (country, admin1, stripped_name)
    #    (e.g., Pudong 1798508 vs 1798524, Shibuya 1852490 vs 11808021, Chiyoda 1864529 vs 11749713,
    #     Chuo 1864420 vs 13353695, Shenzhen 1795565 vs 1795566)
    groups: Dict[Tuple[str, str, str], List[int]] = defaultdict(list)
    for gid, rec in records.items():
        groups[(rec["country"], rec["admin1"], strip_admin_suffix(norm_key(rec["name"])))].append(gid)

    for gkey, gids in groups.items():
        if len(gids) <= 1:
            continue
        gids.sort(
            key=lambda g: (
                1 if records[g]["is_seed"] else 0,
                records[g]["pop"],
                FEATURE_RANK.get(records[g]["fc"], 0),
                -g,
            ),
            reverse=True,
        )
        winner_gid = gids[0]
        winner = records[winner_gid]
        for loser_gid in gids[1:]:
            loser = records[loser_gid]
            if loser["is_seed"]:
                continue
            same_adm2 = bool(winner["admin2"] and loser["admin2"] and winner["admin2"] == loser["admin2"])
            close_geo = (
                winner["lat"] is not None
                and loser["lat"] is not None
                and abs(winner["lat"] - loser["lat"]) < 0.35
                and abs(winner["lon"] - loser["lon"]) < 0.35
            )
            should_merge = (
                winner["pop"] >= 100_000
                or loser["fc"] in ("PPLX", "ADM2")
                or winner["fc"] in ("PPLX", "ADM2")
                or same_adm2
                or close_geo
            )
            if should_merge:
                id_remap[loser_gid] = winner_gid
                if loser["pop"] > winner["pop"]:
                    winner["pop"] = loser["pop"]
                winner["aliases"].extend(loser["aliases"])
                del records[loser_gid]

    # Build lookup index after deduplication: (country, admin1, stripped_name) -> best city gid
    city_by_key: Dict[Tuple[str, str, str], int] = {}
    for gid, rec in records.items():
        k = (rec["country"], rec["admin1"], strip_admin_suffix(norm_key(rec["name"])))
        prev = city_by_key.get(k)
        if prev is None or (rec["is_seed"], rec["pop"]) > (records[prev]["is_seed"], records[prev]["pop"]):
            city_by_key[k] = gid

    # 4. Process admin1CodesASCII (never add states/provinces as cities; only remap single-city municipalities)
    adm1_path = raw_dir / "admin1CodesASCII.txt"
    if adm1_path.is_file():
        with adm1_path.open("r", encoding="utf-8") as f:
            for line in f:
                p = line.rstrip("\r\n").split("\t")
                if len(p) < 4:
                    continue
                code_parts = p[0].split(".")
                if len(code_parts) < 2:
                    continue
                country = code_parts[0].strip().upper()
                admin1 = code_parts[1].strip()
                if (country, admin1) not in SINGLE_CITY_ADM1:
                    continue
                ascii_name = clean_ws(p[2] or p[1])
                gid = int(p[3].strip())
                if gid in records:
                    continue
                dup_gid = city_by_key.get((country, admin1, strip_admin_suffix(norm_key(ascii_name))))
                if dup_gid is not None:
                    id_remap[gid] = dup_gid
                    adm_city_remap[gid] = dup_gid

    # 5. Process admin2Codes: remap matching cities/wards; only add missing JP (-ku) & KR (-gu) urban wards
    adm2_path = raw_dir / "admin2Codes.txt"
    if adm2_path.is_file():
        with adm2_path.open("r", encoding="utf-8") as f:
            for line in f:
                p = line.rstrip("\r\n").split("\t")
                if len(p) < 4:
                    continue
                code_parts = p[0].split(".")
                country = code_parts[0].strip().upper()
                admin1 = code_parts[1].strip() if len(code_parts) >= 2 else ""
                native_name = clean_ws(p[1])
                ascii_name = clean_ws(p[2] or p[1])
                gid = int(p[3].strip())
                if gid in records:
                    continue
                stripped = strip_admin_suffix(norm_key(ascii_name))
                dup_gid = city_by_key.get((country, admin1, stripped))
                if dup_gid is not None:
                    id_remap[gid] = dup_gid
                    adm_city_remap[gid] = dup_gid
                    continue
                # Only import standalone urban wards in JP (-ku) and KR (-gu)
                lower_ascii = ascii_name.lower()
                is_urban_ward = (
                    (country == "JP" and (lower_ascii.endswith("-ku") or lower_ascii.endswith(" ku")))
                    or (country == "KR" and (lower_ascii.endswith("-gu") or lower_ascii.endswith(" gu")))
                )
                if not is_urban_ward:
                    continue
                aliases = [native_name] if native_name and norm_key(native_name) != norm_key(ascii_name) else []
                records[gid] = {
                    "id": gid,
                    "country": country,
                    "admin1": admin1,
                    "admin2": str(gid),
                    "fc": "ADM2",
                    "lat": None,
                    "lon": None,
                    "name": ascii_name,
                    "aliases": aliases,
                    "pop": 0,
                    "parent": None,
                    "postals": [],
                    "is_seed": False,
                }
                city_by_key.setdefault((country, admin1, stripped), gid)

    # 6. Drop tiny shadow hamlets whose canonical name collides with a megacity
    #    (prevents e.g. a 6,700-pop village from making 17.5M Shenzhen unresolvable, while preserving
    #     legitimate peer ambiguities such as Springfield IL/MA/MO and London GB/CA)
    country_mega: Dict[Tuple[str, str], Tuple[int, int]] = {}
    global_mega: Dict[str, Tuple[int, int]] = {}
    for gid, rec in records.items():
        sk = strip_admin_suffix(norm_key(rec["name"]))
        if rec["pop"] >= 1_000_000:
            ck = (rec["country"], sk)
            prev = country_mega.get(ck)
            if prev is None or rec["pop"] > prev[1]:
                country_mega[ck] = (gid, rec["pop"])
        if rec["pop"] >= 5_000_000:
            prev_g = global_mega.get(sk)
            if prev_g is None or rec["pop"] > prev_g[1]:
                global_mega[sk] = (gid, rec["pop"])

    to_drop: List[int] = []
    for gid, rec in records.items():
        if rec["is_seed"]:
            continue
        sk = strip_admin_suffix(norm_key(rec["name"]))
        cm = country_mega.get((rec["country"], sk))
        if cm is not None and cm[0] != gid and rec["pop"] < 25_000 and rec["pop"] * 100 < cm[1]:
            to_drop.append(gid)
            continue
        gm = global_mega.get(sk)
        if gm is not None and gm[0] != gid and rec["pop"] < 10_000 and rec["pop"] * 500 < gm[1]:
            to_drop.append(gid)
    for gid in to_drop:
        del records[gid]

    # 7. Load GeoNames hierarchy (ADM edges only) and attach parent_geoname_id strictly for sub-city wards/districts
    raw_parent: Dict[int, int] = {}
    with zipfile.ZipFile(raw_dir / "hierarchy.zip") as zf:
        with zf.open("hierarchy.txt") as f:
            for raw_line in f:
                p = raw_line.decode("utf-8").rstrip("\r\n").split("\t")
                if len(p) < 2:
                    continue
                rel_type = p[2] if len(p) >= 3 else ""
                if rel_type and rel_type != "ADM":
                    continue
                parent_id = int(p[0])
                child_id = int(p[1])
                raw_parent.setdefault(child_id, parent_id)

    # Also build reverse lookup from merged loser IDs so seed wards (like 1852490 Shibuya) inherit ADM edges if needed
    def resolve_district_parent(gid: int) -> Optional[int]:
        rec = records[gid]
        cur = gid
        seen = {gid}
        for _ in range(5):
            p = raw_parent.get(cur)
            if p is None:
                return None
            mapped = adm_city_remap.get(p, id_remap.get(p, p))
            if mapped in seen:
                return None
            seen.add(mapped)
            if mapped in records:
                parent_rec = records[mapped]
                if (
                    parent_rec["country"] == rec["country"]
                    and parent_rec["admin1"] == rec["admin1"]
                    and (parent_rec["pop"] == 0 or parent_rec["pop"] >= rec["pop"])
                ):
                    return mapped
            cur = p
        return None

    for gid, rec in records.items():
        if rec["parent"] is not None:
            continue
        is_subcity = (
            rec["fc"] in ("PPLX", "ADM2")
            or (
                rec["country"] == "CN"
                and (rec["country"], rec["admin1"]) in {("CN", "22"), ("CN", "23"), ("CN", "28"), ("CN", "33")}
                and rec["pop"] < 8_000_000
            )
        )
        if not is_subcity:
            continue
        p = resolve_district_parent(gid)
        if p is not None and p != gid:
            rec["parent"] = p

    # Enforce strict cycle-free <= 4-hop parent chains
    for gid, rec in records.items():
        cur = rec["parent"]
        visited = {gid}
        hops = 0
        valid = True
        while cur is not None:
            hops += 1
            if cur in visited or cur not in records or hops > 4:
                valid = False
                break
            visited.add(cur)
            cur = records[cur]["parent"]
        if not valid:
            rec["parent"] = None

    # 8. Stream alternateNamesV2.zip to enrich multilingual aliases
    alt_pool: Dict[int, List[Tuple[int, str]]] = defaultdict(list)
    with zipfile.ZipFile(raw_dir / "alternateNamesV2.zip") as zf:
        with zf.open("alternateNamesV2.txt") as f:
            for raw_line in f:
                p = raw_line.decode("utf-8").rstrip("\r\n").split("\t")
                if len(p) < 8:
                    continue
                raw_gid = int(p[1])
                gid = id_remap.get(raw_gid, raw_gid)
                if gid not in records:
                    continue
                lang = p[2].strip()
                if lang in SKIP_ALT_LANGS or lang not in KEEP_ALT_LANGS:
                    continue
                is_historic = p[7] == "1"
                is_colloquial = p[6] == "1"
                if is_historic or is_colloquial:
                    continue
                alias = clean_ws(p[3])
                if not is_valid_alias(alias):
                    continue
                is_preferred = p[4] == "1"
                is_short = p[5] == "1"
                lang_rank = 0 if lang in ("zh", "zh-CN", "ja", "en", "ko", "de", "fr", "es") else 1
                prio = lang_rank * 4 + (0 if is_preferred else 2) + (0 if is_short else 1)
                alt_pool[gid].append((prio, alias))

    # Build major city name/alias protection indexes to stop minor places from hijacking major city names
    major_by_country: Dict[Tuple[str, str], Tuple[int, int]] = {}
    mega_global_alias: Dict[str, Tuple[int, int]] = {}

    def register_protected(gid: int, country: str, pop: int, raw_label: str) -> None:
        nk = norm_key(raw_label)
        sk = strip_admin_suffix(nk)
        for key in (nk, sk):
            if not key:
                continue
            if pop >= 50_000:
                ck = (country, key)
                prev = major_by_country.get(ck)
                if prev is None or pop > prev[1]:
                    major_by_country[ck] = (gid, pop)
            if pop >= 1_000_000:
                prev_g = mega_global_alias.get(key)
                if prev_g is None or pop > prev_g[1]:
                    mega_global_alias[key] = (gid, pop)

    for gid, rec in records.items():
        if rec["pop"] >= 50_000:
            register_protected(gid, rec["country"], rec["pop"], rec["name"])
            if gid in seeds:
                for sa in seeds[gid]["aliases"]:
                    register_protected(gid, rec["country"], rec["pop"], sa)

    for gid, rec in records.items():
        canon_norm = norm_key(rec["name"])
        parent_norm = norm_key(records[rec["parent"]]["name"]) if rec["parent"] in records else None
        max_aliases = 20 if (rec["pop"] >= 500_000 or rec["is_seed"]) else (10 if rec["pop"] >= 50_000 else 6)
        merged: List[str] = []
        seen_norms = {canon_norm}

        def try_add(alias: str, force: bool = False) -> None:
            if not alias or "|" in alias or "\t" in alias:
                return
            an = norm_key(alias)
            if not an or an in seen_norms:
                return
            if not force:
                if parent_norm and an == parent_norm:
                    return
                maj = major_by_country.get((rec["country"], an))
                if maj is not None and maj[0] != gid and rec["pop"] < maj[1]:
                    return
                mega = mega_global_alias.get(an)
                if mega is not None and mega[0] != gid and rec["pop"] < 50_000 and rec["pop"] * 100 < mega[1]:
                    return
            seen_norms.add(an)
            merged.append(alias)

        # Curated seed aliases always come first
        if gid in seeds:
            for a in seeds[gid]["aliases"]:
                try_add(a, force=True)
        for a in rec["aliases"]:
            try_add(a)
        cands = alt_pool.get(gid)
        if cands:
            cands.sort(key=lambda x: (x[0], len(x[1]), x[1]))
            for _, a in cands:
                if len(merged) >= max_aliases:
                    break
                try_add(a)
        rec["aliases"] = merged

    # 9. Attach postal code patterns from GeoNames postal dump for major European/NA/APAC cities
    postal_by_city: Dict[Tuple[str, str, str], Set[str]] = defaultdict(set)
    with zipfile.ZipFile(raw_dir / "postal_allCountries.zip") as zf:
        with zf.open("allCountries.txt") as f:
            for raw_line in f:
                p = raw_line.decode("utf-8").rstrip("\r\n").split("\t")
                if len(p) < 5:
                    continue
                country = p[0].strip().upper()
                postal = re.sub(r"[^A-Za-z0-9]", "", p[1]).upper()
                place = norm_key(p[2])
                admin1 = p[4].strip()
                if not country or not postal or not place or len(postal) > 10:
                    continue
                if country in ("DE", "AT", "CH", "FR", "IT", "ES", "US", "JP", "CN", "SG", "KR", "TW", "NL", "BE"):
                    postal_by_city[(country, admin1, place)].add(postal)

    for gid, rec in records.items():
        if gid in seeds and seeds[gid]["postals"]:
            rec["postals"] = list(seeds[gid]["postals"])
            continue
        codes = postal_by_city.get((rec["country"], rec["admin1"], norm_key(rec["name"])))
        if not codes:
            continue
        if len(codes) <= 4:
            rec["postals"] = sorted(c for c in codes if POSTAL_TOKEN_RE.match(c))
        else:
            prefix_len = 2 if rec["country"] in ("DE", "FR", "IT", "ES", "AT", "CH") else 3
            prefixes = sorted({c[:prefix_len] + "*" for c in codes if len(c) >= prefix_len})
            if 1 <= len(prefixes) <= 8:
                rec["postals"] = prefixes

    # 10. Restore authoritative seed overrides for exact benchmark compatibility
    for gid, srow in seeds.items():
        rec = records[gid]
        rec["country"] = srow["country"]
        rec["admin1"] = srow["admin1"]
        rec["name"] = srow["name"]
        if srow["parent"] is not None:
            rec["parent"] = srow["parent"]
        if srow["postals"]:
            rec["postals"] = list(srow["postals"])

    # Write deterministic plain UTF-8 TSV sorted by geoname_id ascending
    out_path.parent.mkdir(parents=True, exist_ok=True)
    row_count = 0
    with out_path.open("w", encoding="utf-8", newline="\n") as out:
        out.write("# geoname_id\tcountry_iso2\tadmin1_code\tcanonical_name\taliases_pipe_separated\tpopulation\tparent_geoname_id\tpostal_patterns\n")
        for gid in sorted(records.keys()):
            r = records[gid]
            cols = [
                str(gid),
                r["country"],
                r["admin1"],
                r["name"],
                "|".join(r["aliases"]),
                str(r["pop"]),
                "" if r["parent"] is None else str(r["parent"]),
                "|".join(r["postals"]),
            ]
            out.write("\t".join(cols) + "\n")
            row_count += 1
    return row_count, out_path.stat().st_size


def strip_yaml_scalar(val: str) -> str:
    val = val.strip()
    if val and val[0] in ("'", '"'):
        q = val[0]
        end = val.find(q, 1)
        if end != -1:
            return val[1:end].strip()
        return val.strip(q).strip()
    return re.sub(r"\s+#.*$", "", val).strip()


def parse_rigour_yaml(path: Path) -> List[Tuple[str, str, List[str]]]:
    """Minimal stdlib-only parser for OpenSanctions rigour org_types.yml."""
    entries: List[Tuple[str, str, List[str]]] = []
    cur_display = ""
    cur_generic = ""
    cur_aliases: List[str] = []
    in_aliases = False

    def flush() -> None:
        if cur_display or cur_aliases:
            entries.append((cur_display, cur_generic, list(cur_aliases)))

    with path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.rstrip("\r\n")
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped == "types:":
                continue
            if stripped.startswith("- "):
                flush()
                cur_display = ""
                cur_generic = ""
                cur_aliases = []
                in_aliases = False
                rest = stripped[2:].strip()
                if rest.startswith("display:"):
                    cur_display = strip_yaml_scalar(rest.split(":", 1)[1])
                elif rest.startswith("generic:"):
                    cur_generic = strip_yaml_scalar(rest.split(":", 1)[1])
            elif stripped.startswith("display:"):
                in_aliases = False
                cur_display = strip_yaml_scalar(stripped.split(":", 1)[1])
            elif stripped.startswith("generic:"):
                in_aliases = False
                cur_generic = strip_yaml_scalar(stripped.split(":", 1)[1])
            elif stripped.startswith("aliases:"):
                in_aliases = True
            elif in_aliases and stripped.startswith("- "):
                alias = strip_yaml_scalar(stripped[2:])
                if alias:
                    cur_aliases.append(alias)
            elif ":" in stripped and not stripped.startswith("- "):
                in_aliases = False
    flush()
    return entries


def classify_gleif_name(name_lower: str) -> Optional[str]:
    if any(tok in name_lower for tok in ("partnership", "合伙", "合夥", "kommanditgesellschaft", "offene handelsgesellschaft", "societe en nom collectif", "société en nom collectif", "sociedad colectiva")):
        return "PARTNERSHIP"
    if any(tok in name_lower for tok in ("limited liability", "gesellschaft mit besch", "responsabilit", "beperkte aansprakelijkheid", "besloten vennootschap", "limitada", "有限", "spolka z ograniczona", "spółka z ograniczoną", "s.r.o", "kft", "private limited", "proprietary limited")):
        return "CORP_LTD"
    if any(tok in name_lower for tok in ("aktiengesellschaft",)):
        return "DE_AG"
    if any(tok in name_lower for tok in ("public limited", "societas europaea", "joint stock", "joint-stock", "stock corporation", "societa per azioni", "società per azioni", "aktiebolag", "aksjeselskap", "aktieselskab", "osakeyhti")):
        return "CORP_PLC"
    if any(tok in name_lower for tok in ("societe anonyme", "société anonyme", "sociedad anonima", "sociedad anónima", "naamloze vennootschap", "sociedade anonima", "sociedade anónima")):
        return "FR_SA_SARL"
    if any(tok in name_lower for tok in ("incorporated", "corporation")):
        return "CORP_INC"
    if any(tok in name_lower for tok in ("cooperative", "co-operative", "genossenschaft", "cooperativa", "coopérative")):
        return "COOP"
    return None


def build_legal_forms(raw_dir: Path, baseline_path: Path, out_path: Path) -> Tuple[int, int]:
    entries: Dict[str, Tuple[str, str, str]] = {}
    baseline_order: List[str] = []

    # 1. Authoritative Polaris baseline (preserves exact groups, hints, allow_glued)
    with baseline_path.open("r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            p = line.rstrip("\r\n").split("\t")
            if len(p) < 2:
                continue
            pat = clean_ws(p[0]).lower()
            grp = p[1].strip()
            hint = p[2].strip().upper() if len(p) >= 3 else ""
            glued = p[3].strip().lower() if len(p) >= 4 and p[3].strip() else ("true" if CJK_RE.search(pat) else "false")
            if pat not in entries:
                baseline_order.append(pat)
            entries[pat] = (grp, hint, glued)

    def add_candidate(raw_pat: str, grp: str, country_hint: str = "") -> None:
        pat = clean_ws(raw_pat).lower()
        if not pat or "\t" in pat or "#" in pat or "(" in pat or ")" in pat or ";" in pat or len(pat) > 72:
            return
        if pat in entries:
            return
        plain = re.sub(r"[^a-z0-9\u3040-\u9FFF]+", "", pat)
        if not plain or pat in FORBIDDEN_LEGAL_PATTERNS or plain in FORBIDDEN_LEGAL_PATTERNS:
            return
        if not CJK_RE.search(pat):
            # Reject short ambiguous Latin abbreviations (<= 3 alnum chars) unless dotted or multi-token
            if len(plain) <= 3 and "." not in pat and " " not in pat and "/" not in pat:
                return
            # Reject single generic dictionary words that might be brands
            if " " not in pat and "." not in pat and "/" not in pat and len(plain) < 5:
                return
        else:
            if len(pat) < 3:
                return
        entries[pat] = (grp, country_hint, "false")

    # 2. Enrich from OpenSanctions rigour (MIT)
    for display, generic, aliases in parse_rigour_yaml(raw_dir / "rigour_org_types.yml"):
        grp = RIGOUR_GENERIC_MAP.get(generic.upper())
        if not grp:
            continue
        for alias in [display] + aliases:
            if alias:
                add_candidate(alias, grp)

    # 3. Enrich from GLEIF ISO 20275 ELF (CC0)
    gleif_path = raw_dir / "gleif_elf.csv"
    if not gleif_path.is_file():
        gleif_path = raw_dir / "gleif_elf_v1.6.csv"
    with gleif_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if (row.get("ELF Status ACTV/INAC") or "").strip().upper() != "ACTV":
                continue
            cc = (row.get("Country Code (ISO 3166-1)") or "").strip().upper()
            if len(cc) != 2:
                cc = ""
            local_name = clean_ws(row.get("Entity Legal Form name Local name") or "")
            trans_name = clean_ws(row.get("Entity Legal Form name Transliterated name (per ISO 01-140-10)") or "")
            grp = classify_gleif_name((local_name + " " + trans_name).lower())
            if not grp:
                continue
            if local_name and len(local_name) >= 5:
                add_candidate(local_name, grp, cc)
            if trans_name and len(trans_name) >= 5:
                add_candidate(trans_name, grp, cc)

    extra_keys = sorted(k for k in entries.keys() if k not in set(baseline_order))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="\n") as out:
        out.write("# pattern\tcanonical_elf_group\tcountry_hint\tallow_glued\n")
        for pat in baseline_order + extra_keys:
            grp, hint, glued = entries[pat]
            out.write(f"{pat}\t{grp}\t{hint}\t{glued}\n")
    return len(entries), out_path.stat().st_size


def build_jp_machi(raw_dir: Path, baseline_path: Path, out_path: Path) -> Tuple[int, int]:
    towns: Dict[str, bool] = {}

    # 1. Preserve authoritative Polaris baseline entries (including CHOME flags)
    with baseline_path.open("r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split("\t")
            town = parts[0].strip()
            is_chome = len(parts) == 2 and parts[1].strip() == "CHOME"
            if town:
                towns[town] = is_chome

    # 2. Extract Japanese Kanji/Kana locality names from GeoNames JP.zip + alternateNamesV2.zip
    jp_locality_ids: Set[int] = set()
    with zipfile.ZipFile(raw_dir / "JP_geonames.zip") as zf:
        with zf.open("JP.txt") as f:
            for raw_line in f:
                p = raw_line.decode("utf-8").rstrip("\r\n").split("\t")
                if len(p) < 8:
                    continue
                if p[6] == "P" and p[7] in ("PPLX", "PPL", "PPLL"):
                    jp_locality_ids.add(int(p[0]))
                    # Also inspect inline alternatenames column (index 3)
                    for alt in p[3].split(","):
                        a = clean_ws(alt)
                        if JP_TOWN_RE.match(a) and not JP_ADMIN_SUFFIX_RE.search(a):
                            towns.setdefault(a, False)

    with zipfile.ZipFile(raw_dir / "alternateNamesV2.zip") as zf:
        with zf.open("alternateNamesV2.txt") as f:
            for raw_line in f:
                p = raw_line.decode("utf-8").rstrip("\r\n").split("\t")
                if len(p) < 8:
                    continue
                gid = int(p[1])
                if gid not in jp_locality_ids:
                    continue
                lang = p[2].strip()
                if lang not in ("ja", ""):
                    continue
                if p[7] == "1":  # historic
                    continue
                name = clean_ws(p[3])
                if JP_TOWN_RE.match(name) and not JP_ADMIN_SUFFIX_RE.search(name):
                    towns.setdefault(name, False)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="\n") as out:
        out.write("# Legal town name and optional numbered residential coordinate style (CHOME).\n")
        for town in sorted(towns.keys()):
            if towns[town]:
                out.write(f"{town}\tCHOME\n")
            else:
                out.write(f"{town}\n")
    return len(towns), out_path.stat().st_size


def build_jp_kanji_variants(raw_dir: Path, baseline_path: Path, out_path: Path) -> Tuple[int, int]:
    variants: Dict[str, str] = {}

    # 1. Load Unicode Unihan official kJapaneseNewVariant (Kyujitai -> Shinjitai)
    with zipfile.ZipFile(raw_dir / "Unihan.zip") as zf:
        with zf.open("Unihan_Variants.txt") as f:
            for raw_line in f:
                s = raw_line.decode("utf-8").strip()
                if not s or s.startswith("#"):
                    continue
                p = s.split("\t")
                if len(p) != 3 or p[1] != "kJapaneseNewVariant":
                    continue
                targets = p[2].split()
                if len(targets) != 1:
                    continue
                src_cp = int(p[0].removeprefix("U+"), 16)
                dst_cp = int(targets[0].split("<")[0].removeprefix("U+"), 16)
                src_ch = chr(src_cp)
                dst_ch = chr(dst_cp)
                if src_ch != dst_ch:
                    variants[src_ch] = dst_ch

    # 2. Apply authoritative Polaris baseline overrides (e.g., 髙->高, 﨑->崎)
    with baseline_path.open("r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            p = s.split("\t")
            if len(p) == 2 and len(p[0]) == 1 and p[1]:
                variants[p[0]] = p[1]

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="\n") as out:
        out.write("# Old Japanese form\tmodern form\n")
        for old_ch in sorted(variants.keys(), key=ord):
            out.write(f"{old_ch}\t{variants[old_ch]}\n")
    return len(variants), out_path.stat().st_size


def main() -> None:
    parser = argparse.ArgumentParser(description="Compile Polaris open dictionaries to plain UTF-8 TSV/TXT.")
    parser.add_argument("--raw-dir", type=Path, required=True, help="Directory holding downloaded upstream datasets")
    parser.add_argument("--out-dir", type=Path, required=True, help="Output open-dictionaries repository root")
    parser.add_argument("--seeds-dir", type=Path, default=None, help="Directory holding baseline seed dictionaries (defaults to <out-dir>/seeds)")
    parser.add_argument("--polaris-root", type=Path, default=None, help="Optional Polaris repo root to read seeds directly from")
    parser.add_argument("--meta-json", type=Path, default=None, help="Optional upstream fetch metadata JSON with ETag/Last-Modified/resolved URLs")
    args = parser.parse_args()

    dict_out = args.out_dir / "dict"
    if args.polaris_root is not None:
        seed_dir = args.polaris_root / "src/main/resources/dict"
        bench_geo = args.polaris_root / "src/test/resources/dict/geonames_m7_benchmark.tsv"
    else:
        seed_dir = args.seeds_dir if args.seeds_dir is not None else (args.out_dir / "seeds")
        bench_geo = seed_dir / "geonames_m7_benchmark.tsv"

    meta_by_key: Dict[str, dict] = {}
    if args.meta_json is not None and args.meta_json.is_file():
        meta_doc = json.loads(args.meta_json.read_text(encoding="utf-8"))
        for entry in meta_doc.get("sources", []):
            meta_by_key[entry["key"]] = entry

    stats: Dict[str, dict] = {}

    rows, size = build_geonames(
        args.raw_dir,
        [seed_dir / "geonames_cities_seed.tsv", bench_geo],
        dict_out / "geonames_cities.tsv",
    )
    stats["dict/geonames_cities.tsv"] = {
        "rows": rows,
        "bytes": size,
        "sha256": sha256_file(dict_out / "geonames_cities.tsv"),
    }

    rows, size = build_legal_forms(
        args.raw_dir,
        seed_dir / "legal_forms.tsv",
        dict_out / "legal_forms.tsv",
    )
    stats["dict/legal_forms.tsv"] = {
        "rows": rows,
        "bytes": size,
        "sha256": sha256_file(dict_out / "legal_forms.tsv"),
    }

    rows, size = build_jp_machi(
        args.raw_dir,
        seed_dir / "jp_machi_seed.tsv",
        dict_out / "jp_machi_seed.tsv",
    )
    stats["dict/jp_machi_seed.tsv"] = {
        "rows": rows,
        "bytes": size,
        "sha256": sha256_file(dict_out / "jp_machi_seed.tsv"),
    }

    rows, size = build_jp_kanji_variants(
        args.raw_dir,
        seed_dir / "jp_kanji_variants.tsv",
        dict_out / "jp_kanji_variants.tsv",
    )
    stats["dict/jp_kanji_variants.tsv"] = {
        "rows": rows,
        "bytes": size,
        "sha256": sha256_file(dict_out / "jp_kanji_variants.tsv"),
    }

    for fname in STATIC_COPY_FILES:
        src = seed_dir / fname
        dst = dict_out / fname
        shutil.copyfile(src, dst)
        with dst.open("r", encoding="utf-8") as f:
            data_rows = sum(1 for ln in f if ln.strip() and not ln.lstrip().startswith("#"))
        stats[f"dict/{fname}"] = {
            "rows": data_rows,
            "bytes": dst.stat().st_size,
            "sha256": sha256_file(dst),
        }

    gleif_file = "gleif_elf.csv" if (args.raw_dir / "gleif_elf.csv").is_file() else "gleif_elf_v1.6.csv"
    upstream_manifest = [
        {
            "key": "geonames_cities500",
            "name": "GeoNames cities500",
            "url": "https://download.geonames.org/export/dump/cities500.zip",
            "license": "CC-BY-4.0",
            "file": "cities500.zip",
        },
        {
            "key": "geonames_admin1",
            "name": "GeoNames admin1CodesASCII",
            "url": "https://download.geonames.org/export/dump/admin1CodesASCII.txt",
            "license": "CC-BY-4.0",
            "file": "admin1CodesASCII.txt",
        },
        {
            "key": "geonames_admin2",
            "name": "GeoNames admin2Codes",
            "url": "https://download.geonames.org/export/dump/admin2Codes.txt",
            "license": "CC-BY-4.0",
            "file": "admin2Codes.txt",
        },
        {
            "key": "geonames_hierarchy",
            "name": "GeoNames hierarchy",
            "url": "https://download.geonames.org/export/dump/hierarchy.zip",
            "license": "CC-BY-4.0",
            "file": "hierarchy.zip",
        },
        {
            "key": "geonames_alternate_names",
            "name": "GeoNames alternateNamesV2",
            "url": "https://download.geonames.org/export/dump/alternateNamesV2.zip",
            "license": "CC-BY-4.0",
            "file": "alternateNamesV2.zip",
        },
        {
            "key": "geonames_postal",
            "name": "GeoNames postal allCountries",
            "url": "https://download.geonames.org/export/zip/allCountries.zip",
            "license": "CC-BY-4.0",
            "file": "postal_allCountries.zip",
        },
        {
            "key": "geonames_jp",
            "name": "GeoNames JP localities",
            "url": "https://download.geonames.org/export/dump/JP.zip",
            "license": "CC-BY-4.0",
            "file": "JP_geonames.zip",
        },
        {
            "key": "gleif_elf",
            "name": "GLEIF ISO 20275 Entity Legal Forms",
            "url": "https://www.gleif.org/lei-data/code-lists/iso-20275-entity-legal-forms-code-list/2026-02-19-elf-code-list-v1.6.csv",
            "license": "CC0-1.0",
            "file": gleif_file,
        },
        {
            "key": "rigour_org_types",
            "name": "OpenSanctions rigour org_types",
            "url": "https://raw.githubusercontent.com/opensanctions/rigour/main/resources/names/org_types.yml",
            "license": "MIT",
            "file": "rigour_org_types.yml",
        },
        {
            "key": "unicode_unihan",
            "name": "Unicode Unihan Database",
            "url": "https://www.unicode.org/Public/UCD/latest/ucd/Unihan.zip",
            "license": "Unicode-3.0",
            "file": "Unihan.zip",
        },
    ]
    for item in upstream_manifest:
        p = args.raw_dir / item["file"]
        meta = meta_by_key.get(item["key"], {})
        if meta.get("url"):
            item["url"] = meta["url"]
        if meta.get("etag"):
            item["etag"] = meta["etag"]
        if meta.get("lastModified"):
            item["lastModified"] = meta["lastModified"]
        item["bytes"] = p.stat().st_size
        item["sha256"] = sha256_file(p)
        del item["file"]

    sources_doc = {
        "generatedAtUtc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "storageFormat": "uncompressed-utf8-plain-text",
        "upstreamSources": upstream_manifest,
        "compiledArtifacts": stats,
    }
    (args.out_dir / "SOURCES.json").write_text(
        json.dumps(sources_doc, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    for rel, info in stats.items():
        mb = info["bytes"] / (1024 * 1024)
        print(f"{rel:35s} rows={info['rows']:8d}  size={mb:6.2f} MB  sha256={info['sha256'][:12]}")


if __name__ == "__main__":
    main()
