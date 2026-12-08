#!/usr/bin/env python3
"""
Checks and downloads official commercial-friendly upstream datasets for
Polaris Open Dictionaries using Python 3 stdlib only.

Change detection works in two stages:
  1. Zero-download HTTP HEAD probe comparing (url, etag, content-length) against
     SOURCES.json (plus dynamic discovery of the latest GLEIF ISO 20275 ELF CSV).
  2. When any upstream changed (or --force is set), downloads all files with
     retries and ZIP integrity verification, emitting metadata JSON for
     build_dictionaries.py.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

USER_AGENT = "Polaris-Open-Dictionaries-Updater/1.0 (+https://github.com/GMorandi/open-dictionaries)"
GLEIF_INDEX_URL = "https://www.gleif.org/en/about-lei/code-lists/iso-20275-entity-legal-forms-code-list"
DEFAULT_GLEIF_CSV_URL = (
    "https://www.gleif.org/lei-data/code-lists/"
    "iso-20275-entity-legal-forms-code-list/2026-02-19-elf-code-list-v1.6.csv"
)

UPSTREAM_SPECS: List[dict] = [
    {
        "key": "geonames_cities500",
        "name": "GeoNames cities500",
        "url": "https://download.geonames.org/export/dump/cities500.zip",
        "file": "cities500.zip",
        "min_bytes": 5_000_000,
    },
    {
        "key": "geonames_admin1",
        "name": "GeoNames admin1CodesASCII",
        "url": "https://download.geonames.org/export/dump/admin1CodesASCII.txt",
        "file": "admin1CodesASCII.txt",
        "min_bytes": 50_000,
    },
    {
        "key": "geonames_admin2",
        "name": "GeoNames admin2Codes",
        "url": "https://download.geonames.org/export/dump/admin2Codes.txt",
        "file": "admin2Codes.txt",
        "min_bytes": 500_000,
    },
    {
        "key": "geonames_hierarchy",
        "name": "GeoNames hierarchy",
        "url": "https://download.geonames.org/export/dump/hierarchy.zip",
        "file": "hierarchy.zip",
        "min_bytes": 500_000,
    },
    {
        "key": "geonames_alternate_names",
        "name": "GeoNames alternateNamesV2",
        "url": "https://download.geonames.org/export/dump/alternateNamesV2.zip",
        "file": "alternateNamesV2.zip",
        "min_bytes": 80_000_000,
    },
    {
        "key": "geonames_postal",
        "name": "GeoNames postal allCountries",
        "url": "https://download.geonames.org/export/zip/allCountries.zip",
        "file": "postal_allCountries.zip",
        "min_bytes": 5_000_000,
    },
    {
        "key": "geonames_jp",
        "name": "GeoNames JP localities",
        "url": "https://download.geonames.org/export/dump/JP.zip",
        "file": "JP_geonames.zip",
        "min_bytes": 1_000_000,
    },
    {
        "key": "gleif_elf",
        "name": "GLEIF ISO 20275 Entity Legal Forms",
        "url": DEFAULT_GLEIF_CSV_URL,
        "file": "gleif_elf.csv",
        "min_bytes": 200_000,
        "dynamic_gleif": True,
        "versioned_url": True,
    },
    {
        "key": "rigour_org_types",
        "name": "OpenSanctions rigour org_types",
        "url": "https://raw.githubusercontent.com/opensanctions/rigour/main/resources/names/org_types.yml",
        "file": "rigour_org_types.yml",
        "min_bytes": 30_000,
    },
    {
        "key": "unicode_unihan",
        "name": "Unicode Unihan Database",
        "url": "https://www.unicode.org/Public/UCD/latest/ucd/Unihan.zip",
        "file": "Unihan.zip",
        "min_bytes": 3_000_000,
    },
]


def http_open(url: str, method: str = "GET", timeout: int = 30, retries: int = 3):
    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT})
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"HTTP {method} failed after {retries} attempts for {url}: {last_err}")


def discover_gleif_csv_url(fallback_url: str) -> str:
    try:
        with http_open(GLEIF_INDEX_URL, method="GET", timeout=20, retries=2) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
        matches = sorted(
            set(
                re.findall(
                    r"(?:https://www\.gleif\.org)?/lei-data/code-lists/"
                    r"iso-20275-entity-legal-forms-code-list/[^\"'<> ]+\.csv",
                    html,
                )
            )
        )
        if matches:
            latest = matches[-1]
            if latest.startswith("/"):
                latest = "https://www.gleif.org" + latest
            return latest
    except Exception as exc:
        print(f"[warn] GLEIF dynamic URL discovery failed ({exc}); using fallback: {fallback_url}", file=sys.stderr)
    return fallback_url


def head_probe(url: str) -> Tuple[Optional[str], Optional[str], Optional[int]]:
    with http_open(url, method="HEAD", timeout=20, retries=3) as resp:
        headers = {k.lower(): v for k, v in resp.headers.items()}
        etag = headers.get("etag")
        last_modified = headers.get("last-modified")
        cl_raw = headers.get("content-length")
        content_length = int(cl_raw) if cl_raw and cl_raw.isdigit() else None
        return etag, last_modified, content_length


def load_previous_sources(sources_json: Optional[Path]) -> Dict[str, dict]:
    prev: Dict[str, dict] = {}
    if sources_json is None or not sources_json.is_file():
        return prev
    doc = json.loads(sources_json.read_text(encoding="utf-8"))
    for item in doc.get("upstreamSources", []):
        key = item.get("key")
        if key:
            prev[key] = item
        if item.get("url"):
            prev[item["url"]] = item
    return prev


def download_file(url: str, dst: Path, min_bytes: int) -> int:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    last_err: Optional[Exception] = None
    for attempt in range(1, 4):
        try:
            with http_open(url, method="GET", timeout=120, retries=1) as resp:
                with tmp.open("wb") as out:
                    shutil.copyfileobj(resp, out, length=1 << 18)
            size = tmp.stat().st_size
            if size < min_bytes:
                raise RuntimeError(f"Downloaded {dst.name} too small: {size} < {min_bytes} bytes")
            if dst.suffix == ".zip":
                with zipfile.ZipFile(tmp, "r") as zf:
                    bad = zf.testzip()
                    if bad is not None:
                        raise RuntimeError(f"Corrupted zip member {bad} in {dst.name}")
            tmp.replace(dst)
            return size
        except Exception as exc:
            last_err = exc
            if tmp.exists():
                tmp.unlink()
            if attempt < 3:
                time.sleep(3 * attempt)
    raise RuntimeError(f"Failed downloading {url} -> {dst}: {last_err}")


def write_github_output(path: Optional[Path], values: Dict[str, str]) -> None:
    if path is None:
        return
    with path.open("a", encoding="utf-8") as f:
        for k, v in values.items():
            f.write(f"{k}={v}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe and fetch Polaris upstream open datasets.")
    parser.add_argument("--sources-json", type=Path, default=None, help="Existing SOURCES.json for change comparison")
    parser.add_argument("--raw-dir", type=Path, default=None, help="Target directory for downloaded files")
    parser.add_argument("--meta-json", type=Path, default=None, help="Output JSON capturing probed URL/ETag/Last-Modified")
    parser.add_argument("--check-only", action="store_true", help="Only run HTTP HEAD change detection (zero downloads)")
    parser.add_argument("--download", action="store_true", help="Download all upstream datasets into --raw-dir")
    parser.add_argument("--force", action="store_true", help="Force changed=true even if HEAD headers match")
    parser.add_argument("--github-output", type=Path, default=None, help="Optional $GITHUB_OUTPUT file path")
    args = parser.parse_args()

    prev = load_previous_sources(args.sources_json)
    gleif_fallback = prev.get("gleif_elf", {}).get("url") or DEFAULT_GLEIF_CSV_URL
    gleif_url = discover_gleif_csv_url(gleif_fallback)

    probed: List[dict] = []
    changed_keys: List[str] = []

    for spec in UPSTREAM_SPECS:
        url = gleif_url if spec.get("dynamic_gleif") else spec["url"]
        etag, last_mod, content_len = head_probe(url)

        prev_item = prev.get(spec["key"]) or prev.get(url) or {}
        prev_url = prev_item.get("url")
        prev_etag = prev_item.get("etag")
        prev_bytes = prev_item.get("bytes")

        is_changed = False
        reasons: List[str] = []
        if not prev_item:
            is_changed = True
            reasons.append("new-source")
        else:
            if prev_url and prev_url != url:
                is_changed = True
                reasons.append("url-changed")
            if not spec.get("versioned_url"):
                if prev_etag:
                    if etag != prev_etag:
                        is_changed = True
                        reasons.append("etag-changed")
                else:
                    if content_len is not None and prev_bytes is not None and content_len != prev_bytes:
                        is_changed = True
                        reasons.append("size-changed")
                    elif prev_etag is None:
                        is_changed = True
                        reasons.append("missing-prev-etag")
            if content_len is not None and prev_bytes is not None and content_len != prev_bytes and "size-changed" not in reasons:
                is_changed = True
                reasons.append("size-changed")

        if is_changed:
            changed_keys.append(spec["key"])

        status = "CHANGED(" + ",".join(reasons) + ")" if is_changed else "UNCHANGED"
        print(f"{spec['key']:26s} {status:28s} len={str(content_len):>10s}  etag={etag}")
        probed.append(
            {
                "key": spec["key"],
                "name": spec["name"],
                "url": url,
                "file": spec["file"],
                "min_bytes": spec["min_bytes"],
                "etag": etag,
                "lastModified": last_mod,
                "contentLength": content_len,
                "changed": is_changed,
            }
        )

    any_changed = bool(changed_keys) or args.force
    if args.meta_json is not None:
        args.meta_json.parent.mkdir(parents=True, exist_ok=True)
        args.meta_json.write_text(
            json.dumps({"anyChanged": any_changed, "changedKeys": changed_keys, "sources": probed}, indent=2) + "\n",
            encoding="utf-8",
        )

    gh_out = args.github_output or (Path(os.environ["GITHUB_OUTPUT"]) if os.environ.get("GITHUB_OUTPUT") else None)
    write_github_output(
        gh_out,
        {
            "upstream_changed": "true" if any_changed else "false",
            "changed_count": str(len(changed_keys)),
            "changed_keys": ",".join(changed_keys),
        },
    )

    if args.check_only and not args.download:
        print(f"Summary: upstream_changed={any_changed} ({len(changed_keys)}/{len(probed)} changed)")
        return

    if args.download:
        if args.raw_dir is None:
            parser.error("--raw-dir is required with --download")
        if not any_changed:
            print("All upstream sources unchanged; skipping downloads.")
            return
        for item in probed:
            dst = args.raw_dir / item["file"]
            print(f"Downloading {item['key']} -> {dst.name} ...")
            sz = download_file(item["url"], dst, item["min_bytes"])
            print(f"  OK ({sz:,} bytes)")


if __name__ == "__main__":
    main()
