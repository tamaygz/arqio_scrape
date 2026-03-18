#!/usr/bin/env python3
"""
Madrid Municipalities Urban Planning Index Builder
===================================================
Builds a JSON index of {name, visor_url, pgou_pdf, ordinances} for all
~179 Madrid municipalities using a local Firecrawl instance.

Usage:
  python madrid_indexer.py            # full run
  python madrid_indexer.py --test     # first 5 municipalities only
  python madrid_indexer.py --reset    # clear cached progress and restart
"""

import os
import re
import json
import time
import unicodedata
import logging
import argparse
from dataclasses import dataclass, field, asdict
from typing import List, Optional

import requests
from dotenv import load_dotenv

# Load .env from repo root (one level up from this script)
load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

FIRECRAWL_URL = os.getenv("FIRECRAWL_API_URL", "http://localhost:3002").rstrip("/")
API_KEY = os.getenv("FIRECRAWL_API_KEY", "")
HEADERS = {"Content-Type": "application/json", "Authorization": f"Bearer {API_KEY}"}

# Patterns for identifying urban planning content
VISOR_RE = re.compile(r"\bvisor\b|geoportal|webgis|arcgis|\bsig\b|mapa\s+interactivo|cartograf", re.I)
PGOU_RE = re.compile(
    r"pgou|pgo\b|poum|plan\s+general|planeamiento|aprobaci[oó]n.definitiva|"
    r"normas.urban|memoria.descriptiva|texto.refundido|plan.parcial|plan.especial",
    re.I,
)
ORD_RE = re.compile(r"ordenanza|licencias.urban|edificaci[oó]n|disciplina.urban", re.I)

PLANNING_HINT_RE = re.compile(
    r"urbanismo|planeamiento|pgou|pgo\b|poum|plan\s+general|normas\s+subsidiarias|"
    r"plan\s+parcial|plan\s+especial|texto\s+refundido|cat[aá]logo|ordenaci[oó]n",
    re.I,
)
DOCUMENT_EXT_RE = re.compile(r"\.(pdf|doc|docx)(\?|$)", re.I)

WIKIPEDIA_URL        = "https://es.wikipedia.org/wiki/Anexo:Municipios_de_la_Comunidad_de_Madrid"
TODOSLOS_BASE        = "https://www.todoslosayuntamientos.es/comunidad-de-madrid/madrid"
MUNICIPALITIES_CACHE = os.path.join(os.path.dirname(__file__), "municipalities.json")
PROGRESS_FILE        = os.path.join(os.path.dirname(__file__), "progress.json")
OUTPUT_FILE          = os.path.join(os.path.dirname(__file__), "madrid_urban_visors.json")


@dataclass
class MunicipioRecord:
    name: str
    base_url: str
    visor_url: str = ""
    pgou_pdf: str = ""
    ordinances: List[str] = field(default_factory=list)
    planning_doc_url: str = ""
    planning_doc_confidence: str = ""
    fallback_summary: str = ""
    has_viewer: bool = False
    error: str = ""


# ── Firecrawl helpers ─────────────────────────────────────────────────────────

def scrape(url: str, formats=("markdown", "links")) -> dict:
    """Scrape a single URL and return the data payload."""
    resp = requests.post(
        f"{FIRECRAWL_URL}/v1/scrape",
        headers=HEADERS,
        json={"url": url, "formats": list(formats)},
        timeout=90,
    )
    resp.raise_for_status()
    return resp.json().get("data", {})


def crawl(url: str, max_depth: int = 2, limit: int = 40,
          include_pattern: str = "") -> List[dict]:
    """
    Start an async crawl, poll until done, return list of page dicts.
    Each dict has keys: url, markdown, links.
    """
    payload = {
        "url": url,
        "limit": limit,
        "maxDepth": max_depth,
        "scrapeOptions": {"formats": ["markdown", "links"]},
        "excludePaths": [
            "noticias", "eventos", "agenda", "blog", "actualidad",
            "empleo", "transparencia/contrat", "sede-electronica",
            "padron", "tributos", "cultura", "deportes",
        ],
    }
    if include_pattern:
        payload["includePaths"] = [include_pattern]

    resp = requests.post(
        f"{FIRECRAWL_URL}/v1/crawl", headers=HEADERS, json=payload, timeout=60
    )
    resp.raise_for_status()
    job_id = resp.json()["id"]

    # Poll (max 5 minutes)
    for attempt in range(60):
        time.sleep(5)
        s = requests.get(
            f"{FIRECRAWL_URL}/v1/crawl/{job_id}", headers=HEADERS, timeout=30
        )
        s.raise_for_status()
        data = s.json()
        status = data.get("status", "")
        log.debug("  crawl %s attempt %d: %s (%d pages so far)",
                  job_id, attempt + 1, status, len(data.get("data", [])))
        if status in ("completed", "failed"):
            return data.get("data", [])

    log.warning("Crawl timed out for %s (job %s)", url, job_id)
    return []


def _extract_links(raw_links) -> List[str]:
    """Firecrawl returns links as strings or {url, text} dicts — normalise."""
    out = []
    for lnk in (raw_links or []):
        if isinstance(lnk, str):
            out.append(lnk)
        elif isinstance(lnk, dict):
            out.append(lnk.get("url", "") or lnk.get("href", ""))
    return [u for u in out if u.startswith("http")]


def _dedupe_pages(pages: List[dict]) -> List[dict]:
    seen = set()
    unique = []
    for page in pages:
        page_url = page.get("url", "")
        if not page_url or page_url in seen:
            continue
        seen.add(page_url)
        unique.append(page)
    return unique


def _extract_anchor_map(markdown: str) -> dict:
    anchor_map = {}
    for m in re.finditer(r"\[([^\]]+)\]\((https?://[^)]+)\)", markdown or ""):
        text, url = m.group(1).strip(), m.group(2).strip()
        anchor_map.setdefault(url, []).append(text)
    return anchor_map


def _score_planning_doc(url: str, anchor_texts: List[str], page_url: str, page_text: str) -> int:
    score = 0
    if DOCUMENT_EXT_RE.search(url):
        score += 2
    if PGOU_RE.search(url):
        score += 7
    if PLANNING_HINT_RE.search(url):
        score += 4

    joined_anchor = " ".join(anchor_texts or [])
    if PGOU_RE.search(joined_anchor):
        score += 7
    elif PLANNING_HINT_RE.search(joined_anchor):
        score += 4

    if PLANNING_HINT_RE.search(page_url):
        score += 1

    snippet = (page_text or "")[:5000]
    if PGOU_RE.search(snippet):
        score += 2
    elif PLANNING_HINT_RE.search(snippet):
        score += 1

    return score


def _find_planning_doc_candidates(pages: List[dict]) -> List[dict]:
    candidates = []
    for page in pages:
        page_url = page.get("url", "")
        page_md = page.get("markdown", "") or ""
        links = _extract_links(page.get("links", []))
        anchor_map = _extract_anchor_map(page_md)

        for link in links:
            if not DOCUMENT_EXT_RE.search(link):
                continue
            anchors = anchor_map.get(link, [])
            score = _score_planning_doc(link, anchors, page_url, page_md)
            if score <= 0:
                continue
            candidates.append(
                {
                    "url": link,
                    "score": score,
                    "source_page": page_url,
                    "anchors": anchors,
                }
            )

    by_url = {}
    for candidate in candidates:
        existing = by_url.get(candidate["url"])
        if not existing or candidate["score"] > existing["score"]:
            by_url[candidate["url"]] = candidate

    return sorted(by_url.values(), key=lambda x: x["score"], reverse=True)


def _attempt_planning_fallback(base_url: str, seed_pages: List[dict]) -> dict:
    """
    Aggressive fallback for municipalities with no visor:
    - Run two targeted crawls with planning-heavy include patterns
    - Score candidate planning regulation documents (PGOU/POUM/etc.)
    - Return best candidate + discovery evidence for summary/failure analysis
    """
    patterns = [
        "urban|planeamiento|pgou|pgo|poum|plan-general|normas|ordenacion",
        "aprobacion|texto-refundido|plan-parcial|plan-especial|catalogo|memoria",
    ]

    all_pages = list(seed_pages)
    failed_attempts = []

    for pattern in patterns:
        try:
            targeted_pages = crawl(base_url, max_depth=3, limit=90, include_pattern=pattern)
            all_pages.extend(targeted_pages)
        except Exception as e:
            failed_attempts.append(f"include={pattern}: {e}")

    all_pages = _dedupe_pages(all_pages)
    candidates = _find_planning_doc_candidates(all_pages)

    planning_pages = []
    ordinance_docs = set()
    doc_links = set()

    for page in all_pages:
        page_url = page.get("url", "")
        page_md = page.get("markdown", "") or ""
        links = _extract_links(page.get("links", []))

        if PLANNING_HINT_RE.search(page_url) or PLANNING_HINT_RE.search(page_md[:5000]):
            planning_pages.append(page_url)

        for link in links:
            if DOCUMENT_EXT_RE.search(link):
                doc_links.add(link)
                if ORD_RE.search(link):
                    ordinance_docs.add(link)

    top_candidate = candidates[0] if candidates else None
    return {
        "pages": all_pages,
        "top_candidate": top_candidate,
        "candidates": candidates[:10],
        "planning_pages": planning_pages[:10],
        "ordinance_docs": sorted(list(ordinance_docs))[:15],
        "doc_links_count": len(doc_links),
        "failed_attempts": failed_attempts,
    }


def _build_failure_summary(
    municipality: str,
    base_url: str,
    pages_scanned: int,
    planning_pages: List[str],
    ordinances: List[str],
    candidates: List[dict],
    doc_links_count: int,
    failed_attempts: List[str],
) -> str:
    summary_parts = [
        f"No governing urban-planning document identified for {municipality}.",
        f"Scanned {pages_scanned} pages under {base_url}.",
        f"Found {doc_links_count} document links and {len(ordinances)} ordinance-like documents.",
    ]

    if planning_pages:
        summary_parts.append(
            "Planning-related pages found: " + ", ".join(planning_pages[:3])
        )
    else:
        summary_parts.append(
            "No clearly planning-related section pages were detected during crawl."
        )

    if candidates:
        best = candidates[0]
        summary_parts.append(
            f"Best candidate was {best['url']} (score={best['score']}), but confidence was not high enough for automatic selection."
        )
    else:
        summary_parts.append(
            "No PDF/DOC candidate matched PGOU/POUM/plan-general signals strongly enough."
        )

    if failed_attempts:
        summary_parts.append(
            "Some targeted fallback crawls failed: " + "; ".join(failed_attempts[:2])
        )

    return " ".join(summary_parts)


# ── Slug + Wikipedia + todoslosayuntamientos helpers ──────────────────────────

def to_slug(name: str) -> str:
    """Convert a Spanish municipality name to a URL slug."""
    nfkd = unicodedata.normalize("NFKD", name)
    base = "".join(c for c in nfkd if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")


def parse_wikipedia_names(markdown: str) -> List[str]:
    """Extract all 179 municipality names from the Wikipedia table."""
    names = []
    for m in re.finditer(
        r'\|\s*\[([^\]]+)\]\(https://es\.wikipedia\.org/wiki/[^)]+\)\s*\|', markdown
    ):
        name = m.group(1).strip()
        if name and name not in ("Nombre", "Municipio") and len(name) > 1:
            names.append(name)
    return names


def get_official_url(name: str) -> Optional[str]:
    """Scrape todoslosayuntamientos.es to get a municipality's official website."""
    url = f"{TODOSLOS_BASE}/{to_slug(name)}"
    try:
        data  = scrape(url, formats=("links",))
        links = _extract_links(data.get("links", []))
        for lnk in links:
            if any(skip in lnk for skip in [
                "todoslosayuntamientos", "google", "maps", "tel:",
                "sede", "eadministracion", "sedelectronica", "wikipedia", "#",
            ]):
                continue
            if re.search(r"\.(es|org|gob\.es|net)(\/|$)", lnk, re.I):
                return lnk.rstrip("/")
    except Exception as e:
        log.debug("  todoslosayuntamientos lookup failed for %s: %s", name, e)
    return None


# ── Municipality discovery ────────────────────────────────────────────────────

def get_municipalities(force: bool = False) -> List[dict]:
    if not force and os.path.exists(MUNICIPALITIES_CACHE):
        log.info("Using cached municipalities list")
        with open(MUNICIPALITIES_CACHE) as f:
            return json.load(f)

    log.info("Step 1/2: Scraping Wikipedia for all 179 municipality names …")
    wiki_data = scrape(WIKIPEDIA_URL, formats=("markdown",))
    names = parse_wikipedia_names(wiki_data.get("markdown", ""))
    log.info("  Parsed %d names from Wikipedia", len(names))

    log.info("Step 2/2: Resolving official website URLs from todoslosayuntamientos.es …")
    municipalities = []
    for i, name in enumerate(names):
        log.info("  [%d/%d] %s", i + 1, len(names), name)
        url = get_official_url(name)
        log.info("    -> %s", url or "not found")
        municipalities.append({"name": name, "url": url or ""})
        time.sleep(0.5)

    with open(MUNICIPALITIES_CACHE, "w") as f:
        json.dump(municipalities, f, indent=2, ensure_ascii=False)

    found = sum(1 for m in municipalities if m["url"])
    log.info("URLs resolved: %d / %d", found, len(municipalities))
    return municipalities


# ── Per-municipality processing ───────────────────────────────────────────────

def process_municipio(muni: dict) -> MunicipioRecord:
    name, base_url = muni["name"], muni["url"]
    record = MunicipioRecord(name=name, base_url=base_url)

    if not base_url:
        record.error = "no website URL found"
        return record

    try:
        log.info("  Crawling %s …", base_url)
        pages = crawl(base_url, max_depth=2, limit=40)

        visors, pdfs, ords = set(), set(), set()

        for page in pages:
            page_url = page.get("url", "")
            content = page.get("markdown", "") or ""
            page_links = _extract_links(page.get("links", []))
            anchor_map = _extract_anchor_map(content)

            # The page URL itself might be a visor
            if VISOR_RE.search(page_url):
                visors.add(page_url)

            # Inspect all outgoing links
            for lnk in page_links:
                if DOCUMENT_EXT_RE.search(lnk):
                    anchor_texts = anchor_map.get(lnk, [])
                    planning_score = _score_planning_doc(
                        lnk,
                        anchor_texts,
                        page_url,
                        content,
                    )
                    if planning_score >= 8:
                        pdfs.add(lnk)
                    elif ORD_RE.search(lnk) or ORD_RE.search(" ".join(anchor_texts)):
                        ords.add(lnk)
                elif VISOR_RE.search(lnk):
                    visors.add(lnk)

            # Also check anchor text in markdown for visor mentions
            for m in re.finditer(r"\[([^\]]+)\]\((https?://[^)]+)\)", content):
                anchor_text, linked_url = m.group(1), m.group(2)
                if VISOR_RE.search(anchor_text):
                    visors.add(linked_url)
                elif PGOU_RE.search(anchor_text) and DOCUMENT_EXT_RE.search(linked_url):
                    pdfs.add(linked_url)

        record.visor_url  = next(iter(visors), "")
        record.pgou_pdf   = next(iter(pdfs), "")
        record.ordinances = list(ords)[:10]
        record.has_viewer = bool(visors)

        if record.pgou_pdf:
            record.planning_doc_url = record.pgou_pdf
            record.planning_doc_confidence = "high"

        if not record.has_viewer:
            log.info("  No visor found for %s, triggering aggressive planning-doc fallback …", name)
            fallback = _attempt_planning_fallback(base_url, pages)

            for ord_doc in fallback["ordinance_docs"]:
                ords.add(ord_doc)
            record.ordinances = list(ords)[:10]

            top_candidate = fallback["top_candidate"]
            if top_candidate and top_candidate["score"] >= 8:
                selected = top_candidate["url"]
                record.planning_doc_url = selected
                if not record.pgou_pdf:
                    record.pgou_pdf = selected
                record.planning_doc_confidence = (
                    "high" if top_candidate["score"] >= 12 else "medium"
                )
            else:
                record.fallback_summary = _build_failure_summary(
                    municipality=name,
                    base_url=base_url,
                    pages_scanned=len(fallback["pages"]),
                    planning_pages=fallback["planning_pages"],
                    ordinances=record.ordinances,
                    candidates=fallback["candidates"],
                    doc_links_count=fallback["doc_links_count"],
                    failed_attempts=fallback["failed_attempts"],
                )

    except Exception as e:
        record.error = str(e)
        log.error("  ✗ %s: %s", name, e)

    status = "✓" if record.has_viewer else ("✗" if record.error else "–")
    log.info("  [%s] %s  visor=%s  pgou=%s  planning_doc=%s  ordinances=%d",
             status, name,
             record.visor_url or "none",
             record.pgou_pdf or "none",
             record.planning_doc_url or "none",
             len(record.ordinances))

    if record.fallback_summary:
        log.info("  Fallback summary: %s", record.fallback_summary)
    return record


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Build Madrid urban planning index")
    parser.add_argument("--test",  action="store_true", help="Process first 5 municipalities only")
    parser.add_argument("--reset", action="store_true", help="Ignore cached progress and restart")
    args = parser.parse_args()

    if args.reset:
        for f in [PROGRESS_FILE, MUNICIPALITIES_CACHE]:
            if os.path.exists(f):
                os.remove(f)
                log.info("Removed %s", f)

    # Load progress
    done: dict = {}
    if os.path.exists(PROGRESS_FILE) and not args.reset:
        with open(PROGRESS_FILE) as f:
            done = {r["name"]: r for r in json.load(f)}
        log.info("Resuming from progress: %d already done", len(done))

    municipalities = get_municipalities(force=args.reset)
    if args.test:
        municipalities = municipalities[:5]
        log.info("Test mode: processing first %d municipalities", len(municipalities))

    results = list(done.values())

    for i, muni in enumerate(municipalities):
        if muni["name"] in done:
            log.info("[%d/%d] Skipping (cached): %s", i + 1, len(municipalities), muni["name"])
            continue

        log.info("[%d/%d] %s", i + 1, len(municipalities), muni["name"])
        record = process_municipio(muni)
        results.append(asdict(record))

        # Persist progress after each municipality
        with open(PROGRESS_FILE, "w") as f:
            json.dump(results, f, indent=2, ensure_ascii=False)

        time.sleep(2)  # polite rate limiting

    # Write final output
    with open(OUTPUT_FILE, "w") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)

    # Summary stats
    n_viewer = sum(1 for r in results if r.get("has_viewer"))
    n_pgou   = sum(1 for r in results if r.get("pgou_pdf"))
    n_ords   = sum(1 for r in results if r.get("ordinances"))
    n_err    = sum(1 for r in results if r.get("error"))

    log.info("─" * 60)
    log.info("Done!  %d municipalities indexed → %s", len(results), OUTPUT_FILE)
    log.info("  With visor:         %d", n_viewer)
    log.info("  With PGOU PDF:      %d", n_pgou)
    log.info("  With ordinances:    %d", n_ords)
    log.info("  Errors:             %d", n_err)


if __name__ == "__main__":
    main()
