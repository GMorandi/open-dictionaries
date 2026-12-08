#!/usr/bin/env python3
"""
Automated release quality gate for Polaris Open Dictionaries.

Verifies schema contracts, file integrity, GitHub size safety (< 40 MiB),
anti-collapse row-count bounds, hierarchy acyclicity (<= 4 hops), and core
GeoNames/LegalForm/Japanese disambiguation invariants before allowing an
automated update commit to land on main.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REQUIRED_FILES: List[str] = [
    "geonames_cities.tsv",
    "legal_forms.tsv",
    "jp_machi_seed.tsv",
    "jp_kanji_variants.tsv",
    "road_suffixes.tsv",
    "country_aliases.tsv",
    "branch_qualifiers.tsv",
    "industry_generics.txt",
    "care_of_markers.tsv",
    "cjk_city_prefixes.txt",
    "legacy_del_repairs.tsv",
    "legacy_seam_lexicon.tsv",
]

MAX_SINGLE_FILE_BYTES = 40 * 1024 * 1024  # 40 MiB safety margin below GitHub's 50 MiB warning
MAX_ROW_DROP_RATIO = 0.05  # Fail if any large dictionary unexpectedly drops > 5% rows

FORBIDDEN_LEGAL_PATTERNS = {
    "storage", "services", "service", "trading", "logistics", "express",
    "shipping", "solutions", "systems", "technology", "technologies",
    "motors", "energy", "chemical", "chemicals", "steel", "hotel", "bank",
}


def fail(msg: str) -> None:
    print(f"[FAIL] {msg}", file=sys.stderr)
    sys.exit(1)


def check_text_hygiene(path: Path) -> List[str]:
    raw = path.read_bytes()
    if len(raw) == 0:
        fail(f"{path.name} is empty")
    if len(raw) > MAX_SINGLE_FILE_BYTES:
        fail(f"{path.name} exceeds 40 MiB limit: {len(raw):,} bytes")
    if b"\x00" in raw:
        fail(f"{path.name} contains NUL byte")
    if b"\r" in raw:
        fail(f"{path.name} contains CR (\\r); expected LF-only UTF-8")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        fail(f"{path.name} is not valid UTF-8: {exc}")
    return text.splitlines()


def validate_geonames(path: Path) -> int:
    lines = check_text_hygiene(path)
    prev_gid = -1
    rows = 0
    by_id: Dict[int, Tuple[str, str, Optional[int]]] = {}
    name_index: Dict[str, List[Tuple[int, str, str, Optional[int]]]] = collections.defaultdict(list)

    for lineno, line in enumerate(lines, start=1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) != 8:
            fail(f"geonames_cities.tsv:{lineno}: expected 8 columns, got {len(cols)}")
        try:
            gid = int(cols[0])
            pop = int(cols[5])
        except ValueError as exc:
            fail(f"geonames_cities.tsv:{lineno}: invalid integer: {exc}")
        if gid <= prev_gid:
            fail(f"geonames_cities.tsv:{lineno}: geoname_id not strictly sorted ({gid} <= {prev_gid})")
        prev_gid = gid
        if pop < 0:
            fail(f"geonames_cities.tsv:{lineno}: negative population {pop}")
        cc = cols[1]
        if not re.fullmatch(r"[A-Z]{2}", cc):
            fail(f"geonames_cities.tsv:{lineno}: invalid ISO2 country code '{cc}'")
        name = cols[3]
        if not name:
            fail(f"geonames_cities.tsv:{lineno}: empty canonical_name")
        parent = int(cols[6]) if cols[6] else None
        by_id[gid] = (cc, name, parent)
        entry = (gid, cc, cols[2], parent)
        keys = {name.casefold()}
        if cols[4]:
            for alias in cols[4].split("|"):
                if alias:
                    keys.add(alias.casefold())
        for k in keys:
            name_index[k].append(entry)
        rows += 1

    if rows < 180_000:
        fail(f"geonames_cities.tsv row count too low: {rows} < 180,000")

    # Verify parent_geoname_id referential integrity & cycle-free <= 4 hops
    for gid, (cc, _, parent) in by_id.items():
        cur = parent
        seen = {gid}
        hops = 0
        while cur is not None:
            hops += 1
            if hops > 4:
                fail(f"geonames_cities.tsv: parent chain exceeds 4 hops starting at {gid}")
            if cur in seen:
                fail(f"geonames_cities.tsv: cycle detected at {gid} -> {cur}")
            if cur not in by_id:
                fail(f"geonames_cities.tsv: dangling parent_geoname_id {cur} on {gid}")
            seen.add(cur)
            cur = by_id[cur][2]

    # Disambiguation probes: must resolve to exactly 1 candidate
    unique_probes = [
        ("new york", "US", 5128581),
        ("shanghai", "CN", 1796236),
        ("pudong", "CN", 1798508),
        ("浦东新区", None, 1798508),
        ("shenzhen", None, 1795565),
        ("深圳", None, 1795565),
        ("tokyo", "JP", 1850147),
        ("東京", None, 1850147),
        ("shibuya", "JP", 1852490),
        ("渋谷区", None, 1852490),
        ("chiyoda", "JP", 1864529),
        ("千代田区", None, 1864529),
        ("osaka", "JP", 1853909),
        ("munich", "DE", 2867714),
        ("singapore", None, 1880252),
        ("seoul", "KR", 1835848),
        ("london", "GB", 2643743),
        ("paris", "FR", 2988507),
        ("berlin", "DE", 2950159),
    ]
    for term, cc_hint, expected_gid in unique_probes:
        hits = [h for h in name_index.get(term.casefold(), []) if cc_hint is None or h[1] == cc_hint]
        if len(hits) != 1 or hits[0][0] != expected_gid:
            fail(
                f"geonames disambiguation failed for ({term!r}, cc={cc_hint}): "
                f"expected unique {expected_gid}, got {hits[:5]}"
            )

    # Ambiguity preservation probes: must keep > 1 candidate when unqualified
    for term, cc_hint in [("springfield", "US"), ("中央区", "JP")]:
        hits = [h for h in name_index.get(term.casefold(), []) if cc_hint is None or h[1] == cc_hint]
        if len(hits) < 2:
            fail(f"geonames ambiguity regression for ({term!r}, cc={cc_hint}): expected >=2 hits, got {hits}")

    # District-to-city parent containment checks
    for child, expected_parent in [
        (1798508, 1796236),  # Pudong -> Shanghai
        (1852490, 1850147),  # Shibuya -> Tokyo
        (1864529, 1850147),  # Chiyoda -> Tokyo
        (1864420, 1850147),  # Chuo -> Tokyo
        (1864421, 1853909),  # Chuo -> Osaka
        (8355038, 1853909),  # Yodogawa-ku -> Osaka
    ]:
        if by_id.get(child, (None, None, None))[2] != expected_parent:
            fail(f"geonames parent mismatch: expected {child} -> {expected_parent}, got {by_id.get(child)}")

    return rows


def validate_legal_forms(path: Path) -> int:
    lines = check_text_hygiene(path)
    seen = set()
    rows = 0
    by_pat: Dict[str, str] = {}
    for lineno, line in enumerate(lines, start=1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) != 4:
            fail(f"legal_forms.tsv:{lineno}: expected 4 columns, got {len(cols)}")
        pat, grp, hint, glued = cols
        if not pat or not grp:
            fail(f"legal_forms.tsv:{lineno}: empty pattern or group")
        if "#" in pat:
            fail(f"legal_forms.tsv:{lineno}: unstripped comment in pattern '{pat}'")
        if pat in seen:
            fail(f"legal_forms.tsv:{lineno}: duplicate pattern '{pat}'")
        if pat.lower() in FORBIDDEN_LEGAL_PATTERNS:
            fail(f"legal_forms.tsv:{lineno}: forbidden generic brand token '{pat}'")
        if hint and not re.fullmatch(r"[A-Z]{2}", hint):
            fail(f"legal_forms.tsv:{lineno}: invalid country_hint '{hint}'")
        if glued not in ("true", "false"):
            fail(f"legal_forms.tsv:{lineno}: invalid allow_glued '{glued}'")
        seen.add(pat)
        by_pat[pat] = grp
        rows += 1

    if rows < 200:
        fail(f"legal_forms.tsv row count too low: {rows} < 200")
    for expected_pat, expected_grp in [
        ("gmbh", "CORP_LTD"),
        ("ag", "DE_AG"),
        ("株式会社", "CORP_LTD"),
        ("有限公司", "CORP_LTD"),
    ]:
        if by_pat.get(expected_pat) != expected_grp:
            fail(f"legal_forms.tsv baseline missing/changed: {expected_pat} -> {by_pat.get(expected_pat)}")
    if "有限合伙企业" in by_pat and by_pat["有限合伙企业"] != "PARTNERSHIP":
        fail(f"legal_forms.tsv misclassified 有限合伙企业 as {by_pat['有限合伙企业']}")
    return rows


def validate_jp_machi(path: Path) -> int:
    lines = check_text_hygiene(path)
    prev = ""
    rows = 0
    chome_entries = set()
    for lineno, line in enumerate(lines, start=1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) not in (1, 2):
            fail(f"jp_machi_seed.tsv:{lineno}: expected 1 or 2 columns, got {len(cols)}")
        town = cols[0]
        if not town:
            fail(f"jp_machi_seed.tsv:{lineno}: empty town name")
        if len(cols) == 2:
            if cols[1] != "CHOME":
                fail(f"jp_machi_seed.tsv:{lineno}: second column must be 'CHOME', got '{cols[1]}'")
            chome_entries.add(town)
        if town <= prev:
            fail(f"jp_machi_seed.tsv:{lineno}: not strictly sorted ({town!r} <= {prev!r})")
        prev = town
        rows += 1

    if rows < 30_000:
        fail(f"jp_machi_seed.tsv row count too low: {rows} < 30,000")
    for required_chome in ("丸の内", "大手町", "霞が関", "西中島", "大崎"):
        if required_chome not in chome_entries:
            fail(f"jp_machi_seed.tsv missing required CHOME town: {required_chome}")
    return rows


def validate_jp_kanji(path: Path) -> int:
    lines = check_text_hygiene(path)
    rows = 0
    mapping: Dict[str, str] = {}
    for lineno, line in enumerate(lines, start=1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) != 2 or len(cols[0]) != 1 or not cols[1]:
            fail(f"jp_kanji_variants.tsv:{lineno}: expected single-char old kanji + modern form")
        mapping[cols[0]] = cols[1]
        rows += 1

    if rows < 300:
        fail(f"jp_kanji_variants.tsv row count too low: {rows} < 300")
    for old_ch, new_ch in [("髙", "高"), ("﨑", "崎")]:
        if mapping.get(old_ch) != new_ch:
            fail(f"jp_kanji_variants.tsv baseline mismatch: {old_ch} -> {mapping.get(old_ch)}")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate compiled Polaris open dictionaries.")
    parser.add_argument("--repo-dir", type=Path, required=True, help="Path to open-dictionaries repository root")
    parser.add_argument("--baseline-sources", type=Path, default=None, help="Previous SOURCES.json for anti-collapse check")
    parser.add_argument("--summary-md", type=Path, default=None, help="Optional Markdown summary output (or $GITHUB_STEP_SUMMARY)")
    args = parser.parse_args()

    dict_dir = args.repo_dir / "dict"
    for fname in REQUIRED_FILES:
        if not (dict_dir / fname).is_file():
            fail(f"Missing required dictionary file: dict/{fname}")

    counts: Dict[str, int] = {}
    counts["dict/geonames_cities.tsv"] = validate_geonames(dict_dir / "geonames_cities.tsv")
    counts["dict/legal_forms.tsv"] = validate_legal_forms(dict_dir / "legal_forms.tsv")
    counts["dict/jp_machi_seed.tsv"] = validate_jp_machi(dict_dir / "jp_machi_seed.tsv")
    counts["dict/jp_kanji_variants.tsv"] = validate_jp_kanji(dict_dir / "jp_kanji_variants.tsv")

    for fname in REQUIRED_FILES[4:]:
        lines = check_text_hygiene(dict_dir / fname)
        data_rows = sum(1 for ln in lines if ln.strip() and not ln.lstrip().startswith("#"))
        if data_rows <= 0:
            fail(f"dict/{fname} has zero data rows")
        counts[f"dict/{fname}"] = data_rows

    # Anti-collapse comparison against baseline SOURCES.json
    baseline_artifacts: Dict[str, dict] = {}
    if args.baseline_sources is not None and args.baseline_sources.is_file():
        doc = json.loads(args.baseline_sources.read_text(encoding="utf-8"))
        baseline_artifacts = doc.get("compiledArtifacts", {})

    for rel, new_rows in counts.items():
        prev_rows = baseline_artifacts.get(rel, {}).get("rows")
        if prev_rows and prev_rows >= 100:
            min_allowed = int(prev_rows * (1.0 - MAX_ROW_DROP_RATIO))
            if new_rows < min_allowed:
                fail(
                    f"Anti-collapse gate triggered on {rel}: "
                    f"{new_rows:,} rows < {min_allowed:,} (baseline {prev_rows:,}, max drop 5%)"
                )

    print("ALL DICTIONARY VALIDATION GATES PASSED:")
    summary_lines = [
        "### Polaris Open Dictionaries Validation Report",
        "",
        "| File | Rows | Delta | Size |",
        "| --- | ---: | ---: | ---: |",
    ]
    for fname in REQUIRED_FILES:
        rel = f"dict/{fname}"
        rows = counts[rel]
        size_mb = (dict_dir / fname).stat().st_size / (1024 * 1024)
        prev_rows = baseline_artifacts.get(rel, {}).get("rows")
        delta = f"{rows - prev_rows:+d}" if isinstance(prev_rows, int) else "n/a"
        print(f"  {rel:35s} rows={rows:8d} ({delta:>7s})  size={size_mb:6.2f} MB")
        summary_lines.append(f"| `{rel}` | {rows:,} | {delta} | {size_mb:.2f} MB |")

    summary_target = args.summary_md or (
        Path(os.environ["GITHUB_STEP_SUMMARY"]) if os.environ.get("GITHUB_STEP_SUMMARY") else None
    )
    if summary_target is not None:
        with summary_target.open("a", encoding="utf-8") as f:
            f.write("\n".join(summary_lines) + "\n\n")


if __name__ == "__main__":
    main()
