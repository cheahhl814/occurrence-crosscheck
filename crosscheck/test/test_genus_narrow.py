#!/usr/bin/env python3
"""Offline tests for genus_narrow (fake network). Run: python3 test/test_genus_narrow.py"""
import sys
from pathlib import Path
from urllib.parse import unquote
ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "crosscheck"), str(ROOT / "lib")]
import genus_narrow as g  # noqa: E402
from geo import haversine_km  # noqa: E402


class R:
    def __init__(self, d): self.d = d
    def raise_for_status(self): pass
    def json(self): return self.d


class Net:
    urls: list = []
    def get(self, source, url):
        self.urls.append(url)
        if "/species/match" in url:
            return R({"rank": "GENUS", "matchType": "EXACT", "usageKey": 1})
        if "/species/11" in url: return R({"canonicalName": "Rhodeus ocellatus"})
        if "/species/22" in url: return R({"canonicalName": "Rhodeus spinalis"})
        if "api.gbif.org/v1/occurrence" in url:
            return R({"facets": [{"counts": [{"name": "11", "count": 414}, {"name": "22", "count": 21}]}]})
        if "/checklist" in url:
            skip = int(url.split("skip=")[1])
            rows = [{"scientificName": "Rhodeus ocellatus", "taxonRank": "Species", "is_brackish": True},
                    {"scientificName": "Rhodeus", "taxonRank": "Genus", "is_marine": True}]
            return R({"total": 2, "results": rows[skip:skip + 1]})
        if "size=0" in url: return R({"total": 3})
        return R({"results": [{"basisOfRecord": "HumanObservation"}, {"basisOfRecord": "PreservedSpecimen"},
                              {"basisOfRecord": "Occurrence"}]})


fails = 0
def check(name, cond):
    global fails
    print(("PASS " if cond else "FAIL ") + name); fails += not cond

net = Net()
wkt = g.ring_wkt(2.98, 101.25, 2000)
pts = [tuple(map(float, p.split())) for p in wkt[len("POLYGON(("):-2].split(",")]
check("search area is a geodesic circle", len(pts) > 30 and all(abs(haversine_km(101.25, 2.98, x, y) - 2000) < 1 for x, y in pts))
got = g.gbif_species_in_genus(net, "Rhodeus", 1, wkt)
check("GBIF counts stay with their own species key", got == {"Rhodeus ocellatus": 414, "Rhodeus spinalis": 21})
check("GBIF query applies the basisOfRecord allow-list", any("basisOfRecord=HUMAN_OBSERVATION" in u and "facet=speciesKey" in u for u in net.urls))
got = g.obis_species_in_genus(net, "Rhodeus", wkt, "marine")
check("OBIS checklist is genus-scoped and paged", sum("scientificname=Rhodeus&" in u and "/checklist" in u for u in net.urls) == 2)
check("OBIS counts drop museum specimens", got == {"Rhodeus ocellatus": 2})
check("placeholders and genus-rank names rejected", g.binomial("BOLD:AAE3668", "Rhodeus") is None and g.binomial("Rhodeus Agassiz, 1832", "Rhodeus") is None)
sys.exit(1 if fails else 0)
