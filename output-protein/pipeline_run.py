"""Reproducible search/filter/validate run for the animal vs plant protein review.

Runs with no paid API keys: PubMed (keyless E-utilities) + OpenAlex for search,
OpenAlex for journal quartiles, CrossRef + doi.org handle API for DOI checks.

Usage:  python output-protein/pipeline_run.py
Writes: output-protein/data/{candidates,screened}.json and prisma.json
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import httpx

from litreview.clients.pubmed import PubMedClient
from litreview.models import ArticleMetadata, DatabaseSource
from litreview.pipeline.journal_quality import assess_journal_quality
from litreview.utils.crossref import batch_verify_crossref
from litreview.utils.doi_validator import batch_validate_dois

OUT = Path(__file__).parent / "data"
OUT.mkdir(exist_ok=True)

PROT = ('("plant protein"[tiab] OR "plant-based protein"[tiab] OR "vegetable protein"[tiab] '
        'OR "Plant Proteins, Dietary"[mh])')
ANIM = '("animal protein"[tiab] OR "Animal Proteins, Dietary"[mh])'
OUTC = ('(mortality[tiab] OR cardiovascular[tiab] OR diabetes[tiab] OR cancer[tiab] OR kidney[tiab] '
        'OR "blood pressure"[tiab] OR cholesterol[tiab] OR bone[tiab] OR muscle[tiab] OR sarcopenia[tiab] '
        'OR frailty[tiab] OR "body weight"[tiab])')
LIM = "humans[mh] AND english[la]"
PUBMED_QUERIES = {
    "core": f"{PROT} AND {ANIM} AND {OUTC} AND {LIM}",
    "substitution": f"{PROT} AND (substitut*[tiab] OR replac*[tiab]) AND {OUTC} AND {LIM}",
}
OPENALEX_QUERY = "plant protein animal protein intake mortality cardiovascular diabetes"
YEAR_FROM, YEAR_TO = 2016, 2026


async def search_pubmed() -> tuple[list[ArticleMetadata], dict[str, int]]:
    arts, counts = [], {}
    async with PubMedClient("") as c:
        for name, q in PUBMED_QUERIES.items():
            r = await c.search_and_fetch(q, 600, date_from=YEAR_FROM, date_to=YEAR_TO)
            counts[f"pubmed_{name}"] = len(r)
            arts.extend(r)
            await asyncio.sleep(1)
    return arts, counts


def _abstract(inv: dict | None) -> str:
    if not inv:
        return ""
    pos = sorted((p, w) for w, ps in inv.items() for p in ps)
    return " ".join(w for _, w in pos)


async def search_openalex(n: int = 300) -> list[ArticleMetadata]:
    arts: list[ArticleMetadata] = []
    flt = f"from_publication_date:{YEAR_FROM}-01-01,to_publication_date:{YEAR_TO}-12-31,type:article|review,language:en"
    async with httpx.AsyncClient(base_url="https://api.openalex.org", timeout=30) as c:
        page = 1
        while len(arts) < n:
            r = await c.get("/works", params={"search": OPENALEX_QUERY, "filter": flt,
                                              "per_page": 100, "page": page})
            r.raise_for_status()
            res = r.json().get("results", [])
            if not res:
                break
            for w in res:
                src = (w.get("primary_location") or {}).get("source") or {}
                b = w.get("biblio") or {}
                doi = (w.get("doi") or "").replace("https://doi.org/", "") or None
                arts.append(ArticleMetadata(
                    title=w.get("title") or "",
                    authors=[a["author"]["display_name"] for a in w.get("authorships", [])[:20]],
                    abstract=_abstract(w.get("abstract_inverted_index")),
                    doi=doi, year=w.get("publication_year"),
                    journal=src.get("display_name") or "", issn=src.get("issn_l"),
                    volume=b.get("volume"), issue=b.get("issue"),
                    pages=f"{b.get('first_page')}-{b.get('last_page')}" if b.get("first_page") else None,
                    citation_count=w.get("cited_by_count", 0),
                    source_db=DatabaseSource.SCOPUS,  # placeholder enum slot; tagged below
                ))
            page += 1
    for a in arts:
        a.scopus_id = "openalex"  # provenance marker
    return arts[:n]


def norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]", "", t.lower())


def dedupe(arts: list[ArticleMetadata]) -> list[ArticleMetadata]:
    by_key: dict[str, ArticleMetadata] = {}
    for a in arts:
        k = (a.doi or "").lower().strip() or norm_title(a.title)
        tk = norm_title(a.title)
        hit = by_key.get(k) or next((v for v in by_key.values() if norm_title(v.title) == tk), None)
        if hit is None:
            by_key[k] = a
        else:
            # merge: keep richer abstract / pubmed ids / citation counts
            if len(a.abstract) > len(hit.abstract):
                hit.abstract = a.abstract
            hit.pmid = hit.pmid or a.pmid
            hit.issn = hit.issn or a.issn
            hit.citation_count = max(hit.citation_count, a.citation_count)
    return list(by_key.values())


PLANT_RE = re.compile(r"plant[- ](based )?protein|vegetable protein|legume|soy", re.I)
ANIMAL_RE = re.compile(r"animal[- ]protein|red meat|processed meat|dairy|meat", re.I)
HEALTH_RE = re.compile(r"mortality|death|cardiovascular|coronary|stroke|diabet|insulin|glyc|cancer|"
                       r"kidney|renal|blood pressure|hypertens|cholesterol|LDL|lipid|bone|fracture|"
                       r"muscle|lean mass|sarcopen|frailty|weight|obes|adipos|frail", re.I)
NONHUMAN_RE = re.compile(r"\b(rats?|mice|murine|broiler|pigs?|piglets?|cattle|fish feed|in vitro|"
                         r"aquaculture|dogs?|cats?|poultry|hens?|weaned)\b", re.I)


def screen(a: ArticleMetadata) -> str | None:
    """Return exclusion reason or None if included at title/abstract stage."""
    text = f"{a.title} {a.abstract}"
    if not a.abstract or len(a.abstract) < 200:
        return "no_abstract"
    if not a.doi:
        return "no_doi"
    if not (a.year and YEAR_FROM <= a.year <= YEAR_TO):
        return "out_of_date_range"
    if NONHUMAN_RE.search(text):
        return "non_human"
    if not (PLANT_RE.search(text) and ANIMAL_RE.search(text)):
        return "no_plant_vs_animal_comparison"
    if not HEALTH_RE.search(text):
        return "no_health_outcome"
    return None


async def main() -> None:
    pm, counts = await search_pubmed()
    oa = await search_openalex()
    counts["openalex"] = len(oa)
    identified = pm + oa
    deduped = dedupe(identified)
    print(f"identified={len(identified)} deduped={len(deduped)} {counts}")

    reasons: dict[str, int] = {}
    screened = []
    for a in deduped:
        r = screen(a)
        if r:
            reasons[r] = reasons.get(r, 0) + 1
        else:
            screened.append(a)
    print(f"after screening={len(screened)} excluded={reasons}")

    # Journal quality gate (OpenAlex percentile quartile; strict drops Unknown)
    quality = await assess_journal_quality(screened, min_quartile="Q2", strict=True)
    print(f"after Q1/Q2 gate={len(quality)}")

    # DOI existence: CrossRef + doi.org handle API
    verified = await batch_verify_crossref(quality)
    handles = await batch_validate_dois([a.doi for a in verified if a.doi])
    for a in verified:
        a.doi_validated = bool(handles.get(a.doi))
    final = [a for a in verified if a.crossref_verified and a.doi_validated]
    print(f"crossref+handle verified={len(final)}")

    prisma = {
        "searches": counts, "identified": len(identified), "deduplicated": len(deduped),
        "duplicates_removed": len(identified) - len(deduped),
        "screen_excluded": reasons, "screened_in": len(screened),
        "quality_excluded": len(screened) - len(quality),
        "doi_excluded": len(quality) - len(final), "eligible": len(final),
        "pubmed_queries": PUBMED_QUERIES, "openalex_query": OPENALEX_QUERY,
        "date_range": [YEAR_FROM, YEAR_TO],
    }
    (OUT / "prisma.json").write_text(json.dumps(prisma, indent=2))
    (OUT / "eligible.json").write_text(json.dumps([a.model_dump(mode="json") for a in final], indent=1))


if __name__ == "__main__":
    asyncio.run(main())
