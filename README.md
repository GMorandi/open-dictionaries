# Polaris Open Dictionaries

Public, offline, commercial-friendly reference dictionaries compiled for the **Polaris** Customer Physical Site Entity Resolution engine.

## Why Uncompressed Plain Text (`.tsv` / `.txt`)?
All 12 dictionaries under `dict/` are stored as deterministic, sorted, uncompressed UTF-8 plain text rather than `.gz` archives:
- **Optimal Git packfile compression**: Git natively applies zlib + delta compression across revisions, whereas pre-compressed `.gz` blobs break delta chains and bloat `.git/objects` on updates.
- **Diffable & auditable**: Dictionary changes can be reviewed directly via `git diff`.
- **Direct Polaris support**: `GeoNamesResolver` and `DecisionBundle` natively read plain `geonames_cities.tsv` with zero decompression overhead at startup, and every file stays well under GitHub's 50 MB single-file warning threshold.

## Contents
- `dict/geonames_cities.tsv` — 217,323 global cities (`population >= 500` + major seats, excluding zero-pop `PPLA4` townships and state/county duplicates) + `JP`/`KR` urban wards, sub-city parent hierarchy, curated multilingual aliases, and postal patterns (GeoNames `CC-BY 4.0`, ~12.2 MB plain UTF-8).
- `dict/legal_forms.tsv` — 642 global legal forms mapped to Polaris ELF compatibility groups (GLEIF ISO 20275 `CC0` + OpenSanctions `rigour` `MIT`).
- `dict/jp_machi_seed.tsv` — 57,681 Japanese Kanji/Kana locality & town names with `CHOME` flags (GeoNames JP `CC-BY 4.0`, ~0.73 MB plain UTF-8).
- `dict/jp_kanji_variants.tsv` — 366 Japanese Kyujitai-to-Shinjitai variant mappings (Unicode Unihan `kJapaneseNewVariant`, `Unicode-3.0`).
- Remaining 8 static rule dictionaries (`road_suffixes.tsv`, `country_aliases.tsv`, `branch_qualifiers.tsv`, `industry_generics.txt`, `care_of_markers.tsv`, `cjk_city_prefixes.txt`, `legacy_del_repairs.tsv`, `legacy_seam_lexicon.tsv`) completing the 12-file `DecisionBundle` dictionary contract.
- `SOURCES.json` — Exact upstream download URLs, HTTP `ETag`/`Last-Modified`, licenses, and SHA-256 checksums for every input and compiled output.
- `seeds/` — Self-contained public baseline seeds (~15 KB) so compilation runs standalone without external repo access.
- `scripts/fetch_upstream.py` — Zero-dependency upstream `HEAD` change detector (with automatic GLEIF ELF latest CSV discovery) and verified downloader.
- `scripts/build_dictionaries.py` — Zero-dependency Python 3 compiler to reproduce all 12 files cleanly.
- `scripts/validate_dictionaries.py` — Automated schema, anti-collapse, hierarchy, and disambiguation/ambiguity release gate.

## Automated Weekly Updates (GitHub Actions)
- `.github/workflows/update-dictionaries.yml` runs every Monday at `03:00 UTC` (and supports manual `workflow_dispatch`):
  1. Probes all 10 upstream datasets via lightweight HTTP `HEAD` (`url`, `ETag`, `Content-Length`) against `SOURCES.json` — exits immediately with zero downloads when unchanged.
  2. When upstream changes, downloads, verifies ZIP integrity, and recompiles `dict/*`.
  3. Checks `git diff --quiet -- dict/` — skips committing if compiled plain-text outputs are byte-for-byte identical.
  4. Runs `scripts/validate_dictionaries.py` (12-file schema, `< 40 MiB` cap, max 5% row-drop anti-collapse check, cycle-free `<= 4`-hop hierarchy, and disambiguation/ambiguity invariants).
  5. Only when every gate passes, commits and pushes directly to `main`. Downstream Polaris repositories stay pinned to their Git submodule commit SHA until explicitly upgraded (`git submodule update --remote`).

## Usage in Polaris
When mounted as a Git submodule at `data/open-dictionaries`:
```properties
polaris.dict.geonames-cities-path=data/open-dictionaries/dict/geonames_cities.tsv
polaris.dict.legal-forms-path=data/open-dictionaries/dict/legal_forms.tsv
polaris.dict.jp-machi-path=data/open-dictionaries/dict/jp_machi_seed.tsv
polaris.dict.jp-kanji-variants-path=data/open-dictionaries/dict/jp_kanji_variants.tsv
```
