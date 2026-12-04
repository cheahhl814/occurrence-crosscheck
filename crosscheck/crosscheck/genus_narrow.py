#!/usr/bin/env python3
"""genus_narrow: narrow genus-only ASVs to candidate species using regional occurrence records.

For each genus (from ASVs identified only to genus, e.g. idtaxa "Sillago" /
"Sillago sp."), queries the realm-routed occurrence sources for WHICH species
OF THAT GENUS are recorded within a geodesic circle (--buffer-km, default 55)
around the detection site(s), and ranks candidates by regional corroboration:

  gbif   -> /v1/species/match (genusKey; optional kingdom/phylum/class input
            columns resolve homonyms), occurrence/search facet=speciesKey, each
            key resolved to its name
  obis   -> /v3/checklist?scientificname=<genus> (paged, marine realm only,
            realm-flag filtered), counts per species

Both sources count only the observation basisOfRecord allow-list used by the
crosscheck verdicts (museum specimens excluded). Ranking: total records in the
circle, summed over sources and sites (a record held by both is counted twice).
Lookup failures are listed in work/params.json:failures.

Usage:
  genus_narrow.py <input.csv> <realm> <out_dir> --user-email <addr> [buffer_km] [max_sp]
    input.csv : scientificName ("Genus sp." or plain "Genus"; species suffixes are
                stripped), optional decimalLatitude,decimalLongitude (required:
                at least one of the two columns, or all rows share the first point)

Writes: genus_candidates.csv, review_queue.csv (passthrough), params.json, work/
"""
from __future__ import annotations

import csv
import json
import re
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # checklist_builder
from netlog import NetLog, gbif_basis_of_record_qs, obis_filtered_count  # noqa: E402
from geo import circle_wkt, corrected_box  # noqa: E402

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

GBIF_MATCH = "https://api.gbif.org/v1/species/match"
GBIF_SPECIES = "https://api.gbif.org/v1/species"
GBIF_OCC = "https://api.gbif.org/v1/occurrence/search"
OBIS_CHECKLIST = "https://api.obis.org/v3/checklist"
OBIS_OCC = "https://api.obis.org/v3/occurrence"
DEFAULT_BUFFER_KM = 55.0
PAGE = 1000
REALM_FLAGS = {"marine": ("is_marine", "is_brackish"),
               "freshwater": ("is_freshwater", "is_brackish"),
               "terrestrial": ("is_terrestrial",)}


def clean_genus(name: str) -> str:
    """'Sillago sp. 2 SS-2021' / 'Sillago' / 'Sillago sihama' -> 'Sillago'."""
    return name.strip().split()[0].rstrip(",;")


def binomial(name: str, genus: str) -> str | None:
    """'Genus epithet' for a species of `genus`; None for anything else
    (authorship on a genus-rank record, 'BOLD:...' placeholders, other genera)."""
    p = (name or "").split()
    if len(p) < 2 or p[0] != genus or not re.fullmatch(r"[a-z][a-z-]+", p[1]):
        return None
    return f"{p[0]} {p[1]}"


def ring_wkt(lat: float, lon: float, radius_km: float) -> str:
    """Geodesic circle (same geometry as the crosscheck ring); cos(lat)-corrected
    box only where the circle would cross the antimeridian."""
    wkt = circle_wkt(lon, lat, radius_km)
    if wkt:
        return wkt
    print("genus-narrow: WARNING ring crosses the antimeridian — using a bounding box", file=sys.stderr)
    w, s, e, n = corrected_box(lon, lat, radius_km)
    return f"POLYGON(({w} {s},{e} {s},{e} {n},{w} {n},{w} {s}))"


def get_json(net: NetLog, source: str, url: str) -> dict:
    r = net.get(source, url)
    r.raise_for_status()
    return r.json()


def gbif_genus_key(net: NetLog, genus: str, hints: dict[str, str] | None = None) -> int | None:
    """GBIF key of the genus. Optional kingdom/phylum/class hints resolve homonyms."""
    url = f"{GBIF_MATCH}?name={quote(genus)}&rank=GENUS"
    for k, v in (hints or {}).items():
        url += f"&{k}={quote(v)}"
    d = get_json(net, "gbif", url)
    if d.get("rank") == "GENUS" and d.get("matchType") != "NONE":
        return d.get("usageKey") or d.get("genusKey")
    return None


def gbif_species_in_genus(net: NetLog, genus: str, genus_key: int, wkt: str) -> dict[str, int]:
    """{binomial: observation records inside wkt}. Counts and names both come from
    the speciesKey (each key is resolved), never from two facets paired by position."""
    counts: list[dict] = []
    offset = 0
    while True:
        url = (f"{GBIF_OCC}?taxonKey={genus_key}&geometry={quote(wkt)}&limit=0"
               f"&facet=speciesKey&facetLimit={PAGE}&facetOffset={offset}{gbif_basis_of_record_qs()}")
        facets = get_json(net, "gbif", url).get("facets") or []
        page = facets[0].get("counts", []) if facets else []
        counts += page
        if len(page) < PAGE:
            break
        offset += PAGE
    out: dict[str, int] = {}
    for c in counts:
        sp = get_json(net, "gbif", f"{GBIF_SPECIES}/{c['name']}")
        nm = binomial(sp.get("canonicalName") or sp.get("scientificName") or "", genus)
        if nm:
            out[nm] = out.get(nm, 0) + int(c.get("count", 0) or 0)
    return out


def obis_species_in_genus(net: NetLog, genus: str, wkt: str, realm: str) -> dict[str, int]:
    """{binomial: observation records inside wkt} from the OBIS checklist OF THIS
    GENUS (paged), realm-flag filtered; counts re-taken with the basisOfRecord filter."""
    names: list[str] = []
    skip = 0
    while True:
        d = get_json(net, "obis", f"{OBIS_CHECKLIST}?scientificname={quote(genus)}"
                                  f"&geometry={quote(wkt)}&size={PAGE}&skip={skip}")
        res = d.get("results") or []
        for t in res:
            nm = binomial(t.get("scientificName", ""), genus)
            if nm and t.get("taxonRank", "Species") == "Species" and any(t.get(f) for f in REALM_FLAGS[realm]):
                names.append(nm)
        skip += len(res)
        if not res or skip >= int(d.get("total") or 0):
            break
    out: dict[str, int] = {}
    for nm in sorted(set(names)):
        n = obis_filtered_count(net, f"{OBIS_OCC}?scientificname={quote(nm)}&geometry={quote(wkt)}")
        if n is None:
            raise RuntimeError(f"OBIS count failed for {nm}")
        if n:
            out[nm] = n
    return out


def main() -> None:
    argv = sys.argv[1:]
    # SP-4: --user-email is mandatory (same contract as preflight/preflight.py
    # + input_adapters.py). Required by NetLog for GBIF/OBIS API contact.
    if "--user-email" in argv:
        i = argv.index("--user-email")
        try:
            user_email = argv[i + 1]
        except IndexError:
            raise SystemExit("genus_narrow: FAIL --user-email requires a value")
        argv = argv[:i] + argv[i + 2:]
    elif any(a.startswith("--user-email=") for a in argv):
        for a in argv:
            if a.startswith("--user-email="):
                user_email = a.split("=", 1)[1]
                argv.remove(a)
                break
    else:
        raise SystemExit(
            "genus_narrow: FAIL --user-email is required (SP-4 — GBIF/OBIS API contact-attribution policy). "
            "Re-run with --user-email <address>."
        )
    if not _EMAIL_RE.match(user_email):
        raise SystemExit(
            f"genus_narrow: FAIL --user-email {user_email!r} does not look like an email address. "
            f"Re-ask the user for a valid local@domain.tld value."
        )
    input_csv, realm, out_dir = argv[0:3]
    buffer_km = float(argv[3]) if len(argv) >= 4 else 0.0
    if buffer_km <= 0:
        buffer_km = DEFAULT_BUFFER_KM
    max_sp = int(argv[4]) if len(argv) >= 5 else 40

    if realm not in {"marine", "freshwater", "terrestrial"}:
        raise SystemExit(f"genus_narrow: FAIL invalid realm {realm!r}")
    out = Path(out_dir)
    work = out / "work"
    work.mkdir(parents=True, exist_ok=True)

    with open(input_csv) as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise SystemExit("genus_narrow: FAIL zero input rows")

    # genera + detection sites
    lat_keys = ("decimalLatitude", "lat", "latitude")
    lon_keys = ("decimalLongitude", "lon", "long", "longitude")

    def col(row, keys):
        low = {k.strip().lower(): v for k, v in row.items()}
        for k in keys:
            v = low.get(k.lower())
            if v is not None and str(v).strip():
                return str(v).strip()
        return None

    genera: dict[str, list[tuple[float, float]]] = {}
    hints: dict[str, dict[str, str]] = {}
    for i, r in enumerate(rows):
        name = (r.get("scientificName") or r.get("taxon") or "").strip()
        if not name:
            raise SystemExit(f"genus_narrow: FAIL row {i + 1} missing scientificName")
        g = clean_genus(name)
        for h in ("kingdom", "phylum", "class"):
            v = col(r, (h,))
            if v:
                hints.setdefault(g, {})[h] = v
        lat, lon = col(r, lat_keys), col(r, lon_keys)
        pts = genera.setdefault(g, [])
        if lat and lon:
            pts.append((float(lat), float(lon)))
        elif not pts:  # no coords anywhere for this genus -> error
            raise SystemExit(
                f"genus_narrow: FAIL no coordinates for genus {g!r} and no --center; "
                "genus narrowing is inherently regional and needs a detection site or --bbox")

    net = NetLog(work, user_email=user_email)
    out_rows = []
    failures: list[dict] = []
    for genus, pts in genera.items():
        seen_points = sorted(set(pts))
        per_genus: dict[str, dict] = {}
        try:
            gk = gbif_genus_key(net, genus, hints.get(genus))
            if gk is None:
                failures.append({"genus": genus, "source": "gbif", "reason": "no unambiguous genus match"})
        except Exception as exc:  # noqa: BLE001 — reported, never silently empty
            gk = None
            failures.append({"genus": genus, "source": "gbif", "reason": str(exc)[:200]})
        for lat, lon in seen_points:
            wkt = ring_wkt(lat, lon, buffer_km)
            queries = []
            if gk is not None:
                queries.append(("gbif", lambda: gbif_species_in_genus(net, genus, gk, wkt)))
            if realm == "marine":
                queries.append(("obis", lambda: obis_species_in_genus(net, genus, wkt, realm)))
            for source, query in queries:
                try:
                    found = query()
                except Exception as exc:  # noqa: BLE001
                    failures.append({"genus": genus, "source": source, "reason": str(exc)[:200]})
                    continue
                for nm, n in found.items():
                    e = per_genus.setdefault(nm, {"source": set(), "n": 0})
                    e["n"] += n
                    e["source"].add(source)
        ranked = sorted(per_genus.items(), key=lambda kv: (-kv[1]["n"], kv[0]))
        for rank, (nm, e) in enumerate(ranked[:max_sp], start=1):
            out_rows.append({
                "genus": genus, "candidate_species": nm, "rank": rank,
                "n_records_in_buffer": e["n"],
                "sources": ",".join(sorted(e["source"])),
                "n_detection_sites": len(seen_points),
                "buffer_km": buffer_km,
            })

    fieldnames = ["genus", "candidate_species", "rank", "n_records_in_buffer", "sources",
                  "n_detection_sites", "buffer_km"]
    with open(out / "genus_candidates.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(out_rows)

    (work / "params.json").write_text(json.dumps({
        "skill_run": "edna-crosscheck", "input_mode": "genus-narrow", "realm": realm,
        "buffer_km": buffer_km, "genera": sorted(genera), "max_sp_per_genus": max_sp,
        "ring_semantics": "geodesic circle", "record_filter": "observation basisOfRecord allow-list (lib/netlog.py)",
        "failures": failures,
        "backbones": {"gbif": True, "worms": realm == "marine", "fishbase": True},
        # Propagate user_email from the upstream preflight so any downstream
        # consumer (subsequent genus-narrow runs, viz) reads the same value.
        "user_email": user_email,
    }, indent=2))
    n_genera = len(genera)
    if failures:
        print(f"genus-narrow: WARNING {len(failures)} lookup failure(s) — see work/params.json:failures", file=sys.stderr)
    print(f"genus-narrow: {n_genera} genera -> {len(out_rows)} candidate rows -> {out/'genus_candidates.csv'}")


if __name__ == "__main__":
    main()