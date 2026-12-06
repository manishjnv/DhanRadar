"""
DhanRadar — MF Celery tasks (Phase 5).

`parse_cas_job` is the CAS→report worker (architecture pipeline steps 3–8):
parse → upsert holdings → snapshot → score (via the engine interface) → cache the
report → done. The raw CAS file is deleted immediately after parse; a daily
`purge_cas_files` sweep is the 24h backstop (anti-pattern guard).

`nav_daily_fetch` pulls the current NAVAll.txt from AMFI, bulk-upserts
mf_nav_history and mf_funds metadata (amfi_code, scheme_name, category only —
other metadata columns such as expense_ratio/aum are not overwritten).

`nav_backfill` bootstraps multi-year historical NAV data by iterating over
<=90-day windows and upserting into mf_nav_history.  It is NOT in the beat
schedule — invoke manually.

All Celery tasks are sync; async DB/Redis/network pipelines run under asyncio.run.
Pure mapping helpers are factored out for unit testing without a worker.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import math
import os
import re
import statistics
import time
import zipfile
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import httpx
from structlog.contextvars import bind_contextvars

from dhanradar.celery_app import celery_app
from dhanradar.core.logging import get_logger, hash_user_ref
from dhanradar.mf import service
from dhanradar.mf.benchmark_mapping import map_index_fund_benchmark
from dhanradar.mf.cas import (
    CasParseError,
    ParsedHolding,
    classify_cas_failure,
    detect_and_parse,
    filter_foreign_pan_folios,
    normalize_folio,
    parser_version_for,
    resolve_blank_folios,
    split_ledger_eligible,
    suppress_placeholder_restatements,
)
from dhanradar.mf.cohort import CohortBenchmark, FundStats
from dhanradar.mf.disclosure_parsers import RISKOMETER_BANDS
from dhanradar.mf.risk import drawdown_series
from dhanradar.mf.scoring_bridge import score_fund, upsert_user_fund_score
from dhanradar.mf.signals import CategoryRelative, compute_fund_signals
from dhanradar.mf.snapshot import CashFlow, Holding, build_snapshot, xirr
from dhanradar.mf.taxonomy import (
    canonical_for,
    derive_short_name,
    infer_category_from_name,
    parse_idcw_frequency,
    parse_plan_option,
)
from dhanradar.mf.taxonomy import summarize as taxonomy_summarize

logger = logging.getLogger(__name__)
_slog = get_logger(__name__)

_UPLOAD_TTL_SECONDS = 24 * 3600

# Batch size for bulk-upsert statements — bounds memory and statement size.
_UPSERT_CHUNK = 2000

# Top-10 AMCs by AUM — SEBI monthly portfolio disclosure discovery roots.
# These are the SEBI-mandated scheme-portfolio disclosure landing pages.
# Each AMC publishes monthly disclosure XLSX/CSV under these paths.
# Format: name (for source_amc provenance) + discovery URL.
#
# B87 coverage-expansion wave (2026-07-08) — 4 AMCs already recognized by
# manual_ingest._AMC_KEYWORDS (ABSL, PPFAS, EDELWEISS, HSBC) investigated for an
# automated scraper entry. Real findings, verified live (never guessed — see
# /memories/repo/dhanradar.md on why a scraper must never be written from
# "similar AMC" assumptions):
#   - PPFAS: WORKING, added below (static_multi). Its own /downloads/portfolio-
#     disclosure/ archive page is reachable with a plain GET (the site's
#     ConfirmCitizenship.php gate only fronts the top-level nav page, NOT this
#     deep link) and needs BOTH .xlsx and .xls matched (see
#     _discover_all_urls_static) — real May-2026 file parsed 900 rows with the
#     existing _parse_sebi_xlsx, zero new parser code.
#   - ABSL: NOT added. Its own Sitecore JSON API
#     (postlogin/CustomApi/Resources/FactsheetAccordionById) is live and returns
#     a correctly-shaped AccordionList, but EVERY pdfUrl in it points at
#     abcscprod.azureedge.net — a legacy Azure CDN "classic" endpoint that no
#     longer resolves ANYWHERE (confirmed via Google's public DNS: NXDOMAIN,
#     not a local/network block). This is a live bug on ABSL's own production
#     site, not bot-protection — no scraper fix can route around a domain that
#     doesn't exist. Documented gap; revisit only if ABSL republishes with a
#     working CDN domain.
#   - EDELWEISS: NOT added to a working strategy — confirmed genuinely
#     Akamai-blocked at the edge (403 "Access Denied" / errors.edgesuite.net on
#     a plain HTTP GET), matching the HDFC/ICICI_PRU/KOTAK/AXIS pattern below.
#     A real headless-Chromium fetch DOES pass the edge (unlike curl), but the
#     Angular app's own backend call
#     (api.edelweissmf.com/.../getSingleStatutory) 500s even inside a real
#     browser session — a second, independent live bug on their side. Kept out
#     of the Playwright list for now (would burn a browser cycle every run for
#     a guaranteed 0-row result); revisit if their API is fixed.
#   - HSBC: NOT added. No monthly-portfolio-holdings disclosure link could be
#     found in the site's real rendered nav (checked via headless Chromium,
#     which DOES reach the KVM4-reachable assetmanagement.hsbc.co.in — the
#     manual_ingest.py comment's "KVM4-unreachable" note is now stale, the site
#     is reachable). The one downloadable link discovered (camsonline.com
#     COL_HSBCDownload.aspx, linked as "Daily TER") is confirmed (by content)
#     to be the TER workbook, not portfolio holdings — out of scope here and
#     already covered by B85/B86's TER work. HSBC's constituents stay
#     manual-ingest-only pending founder identification of the real disclosure
#     URL.
_AMC_DISCLOSURE_ROOTS: list[dict] = [
    # json_api_url_template: Drupal/CMS JSON API returning rows with ZIP download URLs.
    # {year} = 4-digit year.  zip_xlsx_member_pattern = filename substring to match inside the ZIP.
    {
        "name": "UTI",
        "json_api_url_template": "https://www.utimf.com/api/get-consolidate-portfolio-disclosure?year={year}",
        "zip_xlsx_member_pattern": "Sebi Exposure",
    },
    # direct_url_template: predictable static paths discovered via HTTP (no Playwright needed).
    # {month_full} = full month name (e.g. "May"), {year} = 4-digit year.
    # Remaining AMCs use Playwright discovery (requires chromium in container).
    # HDFC, ICICI_PRU, KOTAK: known bot-protection in place (Akamai/Radware); Playwright
    # attempts are kept in the schedule — future-proof for when protections change.
    {"name": "HDFC", "url": "https://www.hdfcfund.com/investor-relations/portfolio-disclosure"},
    {"name": "SBI", "url": "https://www.sbimf.com/portfolios"},
    {"name": "ICICI_PRU", "url": "https://www.icicipruamc.com/portfolio-disclosure"},
    # Nippon publishes .xls (legacy Excel 97-2004) via its download centre.
    {
        "name": "NIPPON",
        "url": "https://mf.nipponindiaim.com/investor-service/downloads/factsheet-portfolio-and-other-disclosures",
    },
    {"name": "KOTAK", "url": "https://www.kotakmf.com/portfolio-disclosure"},
    # Axis: correct path is /downloads/portfolio-disclosure (not /portfolio-disclosure which 404s).
    {"name": "AXIS", "url": "https://www.axismf.com/downloads/portfolio-disclosure"},
    # Mirae: static HTML page; one XLSX per scheme — discover all links via plain HTTP.
    {
        "name": "MIRAE",
        "url": "https://www.miraeassetmf.co.in/downloads/portfolio",
        "static_multi": True,
    },
    # PPFAS (added 2026-07-07, verified from KVM4): static page with direct
    # per-month .xls links ("Monthly-Portfolio-<month>-<year>.xls"); no WAF on
    # homepage or this page; ONE consolidated file per month — the month/year
    # filter in the static discovery picks the current one. Resolver override
    # "Parag Parikh%" required (scheme names don't carry the AMC brand).
    {
        "name": "PPFAS",
        "url": "https://amc.ppfas.com/downloads/portfolio-disclosure/",
        "static_multi": True,
    },
    # TATA (B87, added 2026-07-08, verified live): plain GET (no cookie/consent
    # gate, no bot-protection observed) returns the file links because they
    # are server-rendered into an embedded Next.js JSON payload, not real
    # <a href> anchors — _discover_all_urls_static's generalized quote-match
    # (not href=-scoped) is required for this AMC specifically. ONE
    # consolidated file per month (not per-scheme). Real May-2026 file parsed
    # 3699 rows with the existing _parse_sebi_xlsx once the "DD/MM/YY"
    # (2-digit year) as-of-date fallback was added — see _extract_sebi_row.
    # No resolver prefix override needed; scheme names start "Tata ...".
    {
        "name": "TATA",
        "url": "https://www.tatamutualfund.com/schemes-related/portfolio",
        "static_multi": True,
    },
    # QUANTUM (added 2026-07-10, verified live from KVM4): server-rendered
    # portfolio page with direct FileCDN .xlsx links — ONE consolidated
    # all-schemes workbook per month, newest first. The links are opaque
    # UUIDs (no month/"portfolio" text in the URL), so BOTH discovery
    # filters fall through to the full list — static_max_files caps the
    # fetch to the newest few (real June-2026 file parsed 337 rows with the
    # existing parser once the "Monthly Portfolio Statement of the X for
    # the period ended <date>" banner strips were generalized). Scheme
    # names start "Quantum ..." — default resolver prefix works.
    {
        "name": "QUANTUM",
        "url": "https://www.quantumamc.com/portfolio/combined/-1/1/0/0",
        "static_multi": True,
        "static_max_files": 3,
    },
    # B90 (2026-07-08) — 4 genuinely NEW AMCs (no prior recognition at all),
    # investigated real-site-first per the standing discipline. Each uses a
    # DIFFERENT resolution mechanism — no two of these AMCs share a strategy:
    #
    # MOTILAL_OSWAL: a public (no auth/nonce) Adobe-AEM JSON search API.
    # CANARA_ROBECO: a plain GET whose query string IS the month/year filter
    #   (filteryear/filtermonth) plus GET-addressable pagination — no cookie
    #   needed, and (re-confirmed B103 2026-07-12) no real JS execution
    #   either, just a browser-shaped User-Agent on the discovery GET (see
    #   _process_amc_paginated_query docstring — the site dropped the old
    #   `searchyear` param and the WAF check turned out to be UA-string-only).
    # NAVI: a WordPress REST API gated by a `wp-nonce` header whose value is
    #   embedded in plain (no-JS) page HTML — a 2-step plain-httpx flow.
    # ZERODHA: sits in the Playwright bucket (`zerodha_multi`) — its
    #   "All Schemes" download button fans out to every scheme's file via
    #   client-side JS with no discoverable static equivalent found.
    {
        "name": "MOTILAL_OSWAL",
        "aem_search_api_url": (
            "https://www.motilaloswalmf.com/content/aem-cloud-dept-backend-motilal-oswal/"
            "api/search-documents.json?year={year}&category=month%20end%20portfolio&month=&type=mf"
        ),
        "aem_base_url": "https://www.motilaloswalmf.com",
    },
    {
        "name": "CANARA_ROBECO",
        "paginated_query_url_template": (
            "https://www.canararobeco.com/documents/statutory-disclosures/scheme-dashboard/"
            "scheme-monthly-portfolio/?filteryear={year}&filtermonth={month:02d}&pagination={page}"
        ),
    },
    {
        "name": "NAVI",
        "nonce_page_url": "https://navi.com/mutual-fund/downloads/portfolio",
        "nonce_api_url": "https://navi.com/wp-json/nv/v1/documents",
        "nonce_api_category": "884",
        # manual_only (2026-07-12): NAVI's CDN (public-assets.prod.navi-tech.in)
        # 403s EVERY download from the KVM4 box IP specifically — confirmed
        # twice, all 20/20 files, even with a defensive Referer header (see the
        # NAVI referer comment on `_download_and_parse_one` below). A real dev
        # IP reaches the same URLs fine, so this is a datacenter-IP block, not
        # a broken scraper. Nightly auto-retry can never succeed and only logs
        # a failure every run; `manual_only` pulls NAVI out of the scheduled
        # dispatch loop entirely (see `_active_disclosure_roots`) so it's
        # logged as skipped, not failed. Replacement path: run
        # `scripts/fetch_navi_local.py` from a non-box machine, then ship the
        # files to the manual-ingest inbox (`incoming/NAVI/`) for the existing
        # folder-channel pipeline to pick up.
        "manual_only": True,
    },
    {
        "name": "ZERODHA",
        "url": "https://www.zerodhafundhouse.com/resources/disclosures",
        "zerodha_multi": True,
    },
    # Franklin: Angular SPA; domain corrected from franklintempletonmutualfund.com (blocked/parked).
    {
        "name": "FRANKLIN",
        "url": "https://www.franklintempletonindia.com/investor/portfolio-disclosure",
    },
    # DSP: domain moved from dspmf.com (GoDaddy) to dspim.com; disclosure page is JS-rendered.
    {"name": "DSP", "url": "https://www.dspim.com/downloads"},
    # B90 investigated-and-blocked (documented, no scraper added — code
    # comments only, not list entries, since no working strategy exists):
    #   - BANDHAN: its "Disclosure of Detailed Scheme Portfolios" UI calls
    #     `pnservices.bandhanmutual.com/.../encdec/...v1/dashboard/cms-call`
    #     — an ENCRYPTED internal API ("encdec" = encrypt/decrypt). Reverse-
    #     engineering an undocumented encryption scheme is disproportionate
    #     effort for a fragile result (breaks silently on any key/scheme
    #     rotation); genuinely blocked, not a bot-protection case.
    #   - QUANT: its "Notice of Monthly & Fortnightly Portfolio" page only
    #     hosts PDF *notices* (announcements that a disclosure was published),
    #     never the underlying SEBI holdings spreadsheet itself; no other
    #     nav path or predictable URL template found for the real file.
    #   - GROWW: "Groww Mutual Fund" (the AMC, SEBI-registered "Groww Asset
    #     Management Limited") has NO reachable dedicated investor site —
    #     `growwmf.com` is a parked GoDaddy domain (confirmed via a real
    #     browser render, not just curl), and groww.in (the broker platform)
    #     has no AMC-specific statutory-disclosure section, only a
    #     fund-comparison directory listing THIRD-PARTY AMCs' funds.
]


def parsed_to_snapshot_holdings(
    parsed: list[ParsedHolding],
    nav_map: dict[str, float] | None = None,
    category_map: dict[str, str] | None = None,
    invested_map: dict[tuple[str, str], float] | None = None,
) -> list[Holding]:
    """Map parsed CAS holdings → snapshot.Holding, applying the latest NAV when
    available (else falling back to the CAS-reported valuation). Pure + testable.

    ``category_map`` (isin → SEBI-canonical or raw AMFI category from mf_funds) fills
    each holding's category so the portfolio category-allocation is real; a holding
    whose ISIN is not in the master stays ``"uncategorized"`` (honest)."""
    nav_map = nav_map or {}
    category_map = category_map or {}
    invested_map = invested_map or {}
    out: list[Holding] = []
    for p in parsed:
        nav = nav_map.get(p.isin, p.nav)
        current_value = (p.units * nav) if (nav is not None) else (p.value or 0.0)
        # B86: one invested definition — the ledger net-invested written to the holdings table; the CAS
        # cost is the fallback only for holdings the ledger can't fully reconstruct (matches the table).
        # invested_map is keyed by the CANONICAL folio (B82 hardening) — normalize the lookup key too.
        invested = invested_map.get(
            (p.isin, normalize_folio(p.folio_number)), p.cost if p.cost is not None else 0.0
        )
        cashflows = [CashFlow(when=t.when, amount=t.amount) for t in p.txns if t.amount]
        if current_value:
            cashflows.append(CashFlow(when=p.as_of_date or date.today(), amount=current_value))
        out.append(
            Holding(
                isin=p.isin,
                units=p.units,
                invested_amount=invested,
                current_value=current_value,
                category=(category_map.get(p.isin) or "uncategorized"),
                cashflows=cashflows,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Pure mapping helpers — unit-testable without DB
# ---------------------------------------------------------------------------


def _navrows_to_nav_upserts(rows: Any) -> list[dict]:
    """
    Map a list of NavRow → list of dicts ready for mf_nav_history upsert.

    Keying strategy: prefer isin_growth; fall back to isin_reinvest.
    Rows where BOTH ISINs are None are silently skipped (cannot key the row).
    Returns dicts with keys: isin, nav_date, nav, source.

    Deduplication: the AMFI feed sometimes emits duplicate (isin, nav_date) pairs
    within a single batch, which triggers asyncpg.CardinalityViolationError on the
    ON CONFLICT DO UPDATE.  Last-seen row wins (dict keyed by (isin, nav_date)).
    """
    out: dict[tuple[str, object], dict] = {}
    for row in rows:
        isin = row.isin_growth or row.isin_reinvest
        if isin is None:
            continue
        out[(isin, row.nav_date)] = {
            "isin": isin,
            "nav_date": row.nav_date,
            "nav": row.nav,
            "source": "amfi",
        }
    return list(out.values())


async def _batch_nav_upserts(
    rows: Any, chunk_size: int = _UPSERT_CHUNK
) -> AsyncIterator[list[dict]]:
    """
    Buffer an ASYNC stream of NavRow (e.g. ``amfi.stream_nav_history``) into
    upsert-dict batches of at most ``chunk_size``, applying
    ``_navrows_to_nav_upserts`` dedup PER BATCH.

    Memory-flat backfill helper: a 90-day all-funds window is ~1.1M NAV
    lines — materializing the whole window as NavRow objects, then a second
    full list of upsert dicts, doubles peak memory past the 640MiB
    celery-batch cap. Flushing at ``chunk_size`` keeps peak memory O(batch),
    not O(window). Dedup scoped to the batch (not the whole window) is
    sufficient: it only needs to prevent a duplicate (isin, nav_date) key
    inside one multi-row INSERT (asyncpg.CardinalityViolationError on
    ON CONFLICT DO UPDATE) — that only requires no duplicates WITHIN a
    chunk, not across the whole window.
    """
    buf: list = []
    async for row in rows:
        buf.append(row)
        if len(buf) >= chunk_size:
            batch = _navrows_to_nav_upserts(buf)
            if batch:
                yield batch
            buf = []
    if buf:
        batch = _navrows_to_nav_upserts(buf)
        if batch:
            yield batch


# Side-pocket naming variants across AMCs (prod audit 2026-08-16: 358 schemes
# carry "segregated" in the name, only 170 were flagged by the old
# '"segregated portfolio" in name' substring):
#   "... - Segregated Portfolio 1"        (Franklin/Nippon side pockets)  → flag
#   "UTI - Bond Fund ( Segregated - 17022020 )"                           → flag
#   "Franklin ... (No. of segregated portfolios- 3)"    MAIN scheme note  → never
#   "Nippon ... (Existing Number of Segregated Portfolio...)" MAIN scheme → never
_SEGREGATED_PAREN_RE = re.compile(r"\(\s*segregated\s*-", re.IGNORECASE)
_SEGREGATED_COUNT_MENTION_RE = re.compile(r"(no\.|number)\s*of\s*segregated", re.IGNORECASE)


def _scheme_name_is_segregated(scheme_name: str) -> bool:
    """True only for an actual side-pocket scheme — never for a MAIN scheme whose
    name merely counts its segregated portfolios (flagging those would exclude
    real investable funds platform-wide)."""
    name_l = scheme_name.lower()
    if _SEGREGATED_PAREN_RE.search(name_l):
        return True
    return "segregated portfolio" in name_l and not _SEGREGATED_COUNT_MENTION_RE.search(name_l)


def _navrows_to_fund_upserts(rows: Any) -> list[dict]:
    """
    Map a list of NavRow → list of dicts ready for mf_funds upsert.

    Columns this feed owns: amfi_code, scheme_name, category, sebi_category,
    plan_type, option_type, fund_name_short, idcw_frequency, benchmark_index.
    isin is the PK (isin_growth preferred, else isin_reinvest).  Rows without
    a keyable ISIN are skipped.

    Deduplication: last-seen row wins for duplicate ISINs in one batch (dict keyed
    by isin), preventing ON CONFLICT DO UPDATE cardinality errors.

    benchmark_index (Block 0.7): populated ONLY for index funds with a
    high-confidence name match against a BENCHMARK_REGISTRY entry
    (map_index_fund_benchmark, gated on sebi_category — see mf/
    benchmark_mapping.py). The registry membership is re-checked here (not
    just trusted from the mapping function) so a future registry key rename
    can never silently write a dangling benchmark_index value. Every other
    fund (including all active/non-index funds) gets None — never a guessed
    peer index (architecture plan §19).
    """
    out: dict[str, dict] = {}
    for row in rows:
        isin = row.isin_growth or row.isin_reinvest
        if isin is None:
            continue
        plan_type, option_type = parse_plan_option(row.scheme_name)
        is_segregated = _scheme_name_is_segregated(row.scheme_name)
        # B66 (2026-07-10): umbrella legacy headers ("Income"/"Growth", ~5.5k
        # live rows) can't classify from the header — the scheme NAME usually
        # states the category; conservative inference fills only when the
        # header path yields nothing.
        sebi_category = canonical_for(row.category) or infer_category_from_name(row.scheme_name)
        benchmark_key = map_index_fund_benchmark(row.scheme_name, sebi_category)
        out[isin] = {
            "isin": isin,
            "amfi_code": row.amfi_code,
            "scheme_name": row.scheme_name,
            "category": row.category,
            "sebi_category": sebi_category,
            "plan_type": plan_type,
            "option_type": option_type,
            # Display-only clean name + IDCW cadence, derived from the same scheme
            # name (single source of truth: taxonomy). scheme_name stays official.
            "fund_name_short": derive_short_name(row.scheme_name, isin),
            "idcw_frequency": parse_idcw_frequency(row.scheme_name),
            "is_segregated": is_segregated,
            "launch_date": row.nav_date,
            "benchmark_index": benchmark_key if benchmark_key in BENCHMARK_REGISTRY else None,
        }
    return list(out.values())


# ---------------------------------------------------------------------------
# CAS pipeline helpers (unchanged)
# ---------------------------------------------------------------------------


@celery_app.task(name="dhanradar.tasks.mf.parse_cas_job", bind=True, max_retries=2)
def parse_cas_job(
    self,
    job_id: str,
    path: str,
    user_id: str,
    portfolio_id: str,
    request_id: str | None = None,
) -> str:
    """CAS→report worker. Always purges the raw file; marks the job failed with an
    OPAQUE code (never the raw exception, which could carry a path/PII)."""
    try:
        return asyncio.run(_run_pipeline(job_id, path, user_id, portfolio_id, request_id))
    except CasParseError as exc:
        # Log the underlying reason SERVER-SIDE for diagnosis — it is never sent
        # to the client. casparser raises short reason strings (incorrect
        # password / unsupported format / header parse error), not PII, and the
        # CAS password is never part of these messages. Without this, every CAS
        # failure is an undiagnosable opaque "parse_failed".
        logger.warning("CAS parse failed job=%s reason=%s", job_id, exc)
        # error_message is served to the client (CasJobStatus) — keep it OPAQUE: a fixed,
        # closed-enum code derived from the exception CLASS (classify_cas_failure), NEVER
        # exc / str(exc) verbatim. The FE maps the code to plain-language copy.
        code = classify_cas_failure(exc)
        asyncio.run(_mark_failed(job_id, code))
        return f"failed: {code}"
    except Exception:  # noqa: BLE001 — record opaque code + purge, never leak detail
        logger.exception("CAS pipeline error job=%s", job_id)
        asyncio.run(_mark_failed(job_id, "internal_error"))
        return "failed: internal_error"
    finally:
        _purge(path)


async def _fetch_fund_categories(db: Any, isins: list[str]) -> dict[str, str]:
    """Map isin → validated SEBI category (sebi_category preferred; falls back to raw
    AMFI category) from the mf_funds master (read-only). Fills holding categories so
    the portfolio category-allocation is real; an ISIN absent from the master (or with
    no category data) stays 'uncategorized' (honest)."""
    if not isins:
        return {}
    from sqlalchemy import select

    from dhanradar.models.mf import MfFund

    rows = (
        await db.execute(
            select(MfFund.isin, MfFund.sebi_category, MfFund.category).where(MfFund.isin.in_(isins))
        )
    ).all()
    return {i: (sc or c) for i, sc, c in rows if (sc or c)}


async def _store_or_validate_identity(user_id: str, identity: Any) -> str | None:
    """Store investor PAN + name on the user after a CAS upload; returns the user's AUTHORITATIVE
    `investor_pan` after this call (existing value if unchanged, freshly stored on a first upload,
    or the pre-existing value on a mismatch — never overwritten). The caller uses this return value
    for the per-folio ownership guard (family-merge protection, 2026-07-04): a folio-level PAN that
    disagrees with this authoritative PAN gets excluded from the upload entirely.

    First upload (investor_pan IS NULL): store both PAN and full_name.
    Subsequent uploads: validate PAN matches; log a warning if it doesn't.
    full_name is set only if still NULL (preserves any manually-set name).
    Uses a separate admin session — runs outside the RLS user session so it
    can read AND update auth.users without the MF-scope GUC interfering.
    Fails silently: a storage error must never break the CAS pipeline (returns None).
    """
    import uuid as _uuid

    from sqlalchemy import select, update

    from dhanradar.db import admin_task_session
    from dhanradar.models.auth import User

    try:
        async with admin_task_session() as db:
            uid = _uuid.UUID(user_id)
            row = (
                await db.execute(select(User.investor_pan, User.full_name).where(User.id == uid))
            ).one_or_none()
            if row is None:
                return None  # user not found — shouldn't happen, but safe fail

            existing_pan, existing_name = row

            if not identity.pan and not identity.investor_name:
                return existing_pan  # nothing new to store; existing PAN (if any) still governs

            if existing_pan and identity.pan and existing_pan != identity.pan:
                # PAN mismatch — log prominently; do NOT overwrite (the stored PAN
                # is the authoritative one from the user's own first upload).
                _slog.warning(
                    "cas.identity.pan_mismatch",
                    user_ref=hash_user_ref(user_id),
                    stored_pan_prefix=existing_pan[:5],  # first 5 chars only (DPDP log discipline)
                    new_pan_prefix=identity.pan[:5],
                )
                return (
                    existing_pan  # don't update anything on a mismatch; existing PAN still governs
                )

            update_vals: dict[str, Any] = {}
            if not existing_pan and identity.pan:
                update_vals["investor_pan"] = identity.pan
            if not existing_name and identity.investor_name:
                update_vals["full_name"] = identity.investor_name

            if update_vals:
                await db.execute(update(User).where(User.id == uid).values(**update_vals))
                await db.commit()
                _slog.info(
                    "cas.identity.stored",
                    user_ref=hash_user_ref(user_id),
                    fields=list(update_vals.keys()),
                )
            return update_vals.get("investor_pan", existing_pan)
    except Exception:  # noqa: BLE001 — identity storage must never break the CAS pipeline
        logger.exception("cas.identity: storage failed for user_id=%s (non-fatal)", user_id)
        return None


#: Cap the replay window at ~10 years — mirrors portfolio_read._MAX_VALUATION_DAYS (kept as a
#: separate local constant; tasks/mf.py does not import from the read-model module).
_MAX_REPLAY_DAYS = 3650


async def _reset_valuation_series(db: Any, user_id: str, portfolio_id: str) -> None:
    """Rebuild the daily-valuation series after a CAS (re-)upload (§39.5 — retires the old
    delete-and-reseed-today patch; a composition change is just more ledger rows, and the FULL
    replay stays continuous and TRUE across it — no more "series restarts" on every upload).

    Ledger non-empty (S2/S8/S11 — detailed CAS, superset/subset re-upload, full composition
    change): delete the stored rows, then REPLAY the whole ledger-covered window (earliest
    txn_date → today, capped at _MAX_REPLAY_DAYS) against a single batched NAV query. Ledger
    EMPTY for this portfolio (S3 — CDSL/summary CAS, no transaction section at all): keep the
    existing forward-only fallback — seed exactly today's row from the just-written holdings +
    latest NAVs (the 04:00 task idempotently re-upserts today's row later either way).

    Runs in the pipeline's owner-RLS session — mf_portfolio_daily_values carries the owner's
    user_id (0056 RLS).
    """
    from sqlalchemy import delete as sa_delete
    from sqlalchemy import select as sa_select
    from sqlalchemy import text as sa_text

    from dhanradar.mf.valuation import compute_daily_value, replay_valuation_series
    from dhanradar.models.mf import MfPortfolioDailyValue, MfPortfolioTransaction, MfUserHolding

    # S20: same per-portfolio lock the ledger-append transaction takes — this function now does a
    # real delete + bulk rebuild of mf_portfolio_daily_values, the SAME table the nightly
    # compute_portfolio_daily_valuations task writes, so it needs the same serialization.
    await db.execute(sa_text("SELECT pg_advisory_xact_lock(hashtext(:pid))"), {"pid": portfolio_id})

    await db.execute(
        sa_delete(MfPortfolioDailyValue).where(MfPortfolioDailyValue.portfolio_id == portfolio_id)
    )

    ledger_rows = (
        (
            await db.execute(
                sa_select(
                    MfPortfolioTransaction.instrument_id,
                    MfPortfolioTransaction.units,
                    MfPortfolioTransaction.amount,
                    MfPortfolioTransaction.txn_type,
                    MfPortfolioTransaction.txn_date,
                    # nav_or_price feeds the replay's synthetic price seeding (the +212% RCA fix:
                    # units are valued at their txn price until real NAV coverage begins).
                    MfPortfolioTransaction.nav_or_price,
                ).where(MfPortfolioTransaction.portfolio_id == portfolio_id)
            )
        )
        .mappings()
        .all()
    )

    if ledger_rows:
        today = date.today()
        earliest = min(r["txn_date"] for r in ledger_rows)
        from_date = max(earliest, today - timedelta(days=_MAX_REPLAY_DAYS))
        isins = sorted({r["instrument_id"] for r in ledger_rows})

        # ONE batched query for every ISIN x the whole window (never per-day, never per-ISIN).
        nav_rows = await db.execute(
            sa_text(
                "SELECT isin, nav_date, nav FROM mf.mf_nav_history"
                " WHERE isin = ANY(:isins) AND nav_date >= :from_date AND nav_date <= :to_date"
                " ORDER BY isin, nav_date"
            ),
            # Fetch NAVs from 7 days BEFORE the replay window so carry-forward is seeded at
            # from_date (the NAV in effect on day 1 was usually published a day or two earlier —
            # weekend/holiday). replay_valuation_series applies any nav_date <= d correctly.
            {"isins": isins, "from_date": from_date - timedelta(days=7), "to_date": today},
        )
        nav_by_isin: dict[str, list[tuple[date, float]]] = {}
        for r in nav_rows:
            nav_by_isin.setdefault(r.isin, []).append((r.nav_date, float(r.nav)))

        points = replay_valuation_series(ledger_rows, nav_by_isin, from_date, today)
        if points:
            # UUID-typed ids are REQUIRED here: add_all uses SQLAlchemy insertmanyvalues, whose
            # sentinel matching needs the Python value to equal the driver's returned type
            # exactly — a str portfolio_id raises "Can't match sentinel values in result set".
            from uuid import UUID as _UUID

            pid_u, uid_u = _UUID(portfolio_id), _UUID(user_id)
            db.add_all(
                [
                    MfPortfolioDailyValue(
                        portfolio_id=pid_u,
                        user_id=uid_u,
                        valuation_date=p.valuation_date,
                        total_value=p.total_value,
                        total_invested=p.total_invested,
                    )
                    for p in points
                ]
            )
    else:
        # No ledger for this portfolio (S3 — txn-less CDSL/summary CAS): forward-only fallback,
        # unchanged from the pre-replay behaviour — seed exactly today's row.
        holdings = (
            await db.execute(
                sa_select(
                    MfUserHolding.isin, MfUserHolding.units, MfUserHolding.invested_amount
                ).where(MfUserHolding.portfolio_id == portfolio_id)
            )
        ).all()
        if holdings:
            isins = [h.isin for h in holdings]
            nav_rows = await db.execute(
                sa_text(
                    "SELECT DISTINCT ON (isin) isin, nav FROM mf.mf_nav_history"
                    " WHERE isin = ANY(:isins) ORDER BY isin, nav_date DESC"
                ),
                {"isins": isins},
            )
            nav_map = {r.isin: float(r.nav) for r in nav_rows}
            point = compute_daily_value(
                [(float(h.units or 0), nav_map.get(h.isin, 0.0)) for h in holdings],
                sum(float(h.invested_amount or 0) for h in holdings),
                date.today(),
            )
            db.add(
                MfPortfolioDailyValue(
                    portfolio_id=portfolio_id,
                    user_id=user_id,
                    valuation_date=point.valuation_date,
                    total_value=point.total_value,
                    total_invested=point.total_invested,
                )
            )
    await db.commit()


async def _run_pipeline(
    job_id: str,
    path: str,
    user_id: str,
    portfolio_id: str,
    request_id: str | None = None,
) -> str:
    from sqlalchemy import select, text, update

    from dhanradar.compliance.constants import DISCLAIMER_VERSION

    # B81 PR-2: CAS writes the uploader's personal tables (cas_job/holdings/sip/scores/history/
    # snapshot), so it runs RLS WITH-CHECK enforced AS THE OWNER, not on the bypass admin engine.
    # rls_user_session re-applies the app.user_id GUC on every transaction begin, so the owner scope
    # survives the pipeline's 3+ progress commits AND the per-fund commit inside append_score_history
    # (a plain SET LOCAL would be cleared by each). user_id is the authenticated uploader (task arg),
    # never from the parsed file.
    from dhanradar.db_security import rls_user_session
    from dhanradar.models.mf import MfCasJob
    from dhanradar.redis_client import get_redis
    from dhanradar.scoring.engine import RatingEngine

    # Bind correlation context for all structured log lines in this pipeline run.
    bind_contextvars(job_id=job_id, request_id=request_id, user_ref=hash_user_ref(user_id))
    _slog.info("cas_pipeline_start", job_id=job_id)

    redis = get_redis()

    # Consume-and-delete the CAS password from its short-lived Redis key (it was
    # never put on the broker). Missing → None (an unprotected CAS still parses).
    pw_key = f"mf:cas:pw:{job_id}"
    password = await redis.get(pw_key)
    if password is not None:
        await redis.delete(pw_key)

    parsed, identity = detect_and_parse(path, password)  # routes to CAS PDF or CAMS TDS parser

    # Store investor identity on the user (first upload sets it; subsequent uploads
    # validate against it so a wrong-investor CAS is caught early). Returns the user's
    # AUTHORITATIVE PAN (post-store) for the per-folio ownership guard below.
    user_pan = await _store_or_validate_identity(user_id, identity)

    # Per-folio ownership guard (family-merge incident 2026-07-04): a consolidated statement can
    # carry a DIFFERENT investor's folios (e.g. a household member sharing one RTA email) — a
    # folio whose OWN PAN is present and disagrees with the uploader's authoritative PAN is
    # excluded ENTIRELY, before it can produce a single ledger row, holding, or checkpoint. A folio
    # with no PAN info (CAMS TDS predates this on some exports; CDSL account-level rows) is assumed
    # the owner's — status quo. No stored PAN yet (a first-ever upload whose CAS itself carried no
    # identity at all) → nothing to compare against, so nothing is excluded.
    owned_holdings, foreign_holdings = filter_foreign_pan_folios(parsed, user_pan)
    excluded_folios = len(foreign_holdings)
    if foreign_holdings:
        _slog.warning(
            "cas.ownership.folio_excluded",
            excluded_count=excluded_folios,
            folios=[normalize_folio(p.folio_number) for p in foreign_holdings],
        )
    parsed = owned_holdings

    # Resolve CAMS TDS placeholders (isin="CAMS:<product_code>") to real ISINs via the
    # B94-hardened resolver (AMC token gate + similarity floor/ambiguity margin +
    # txn-price vs NAV-history validation — see resolve_cams_isins). Unresolved holdings
    # keep the placeholder ISIN and score as insufficient_data (honest fail-safe).
    cams_placeholders = [p for p in parsed if p.isin.startswith("CAMS:")]
    if cams_placeholders:
        from dataclasses import replace as _dc_replace

        from dhanradar.db import task_session
        from dhanradar.mf.cas import resolve_cams_isins

        async with task_session() as _db:
            resolved_map = await resolve_cams_isins(_db, cams_placeholders)
        if resolved_map:
            parsed = [
                _dc_replace(p, isin=resolved_map[p.isin]) if p.isin in resolved_map else p
                for p in parsed
            ]

    # Fix 2 (2026-07-04 plan-variant double-count): rewrite any holding parsed under an AMFI
    # secondary/reinvest-plan ISIN to its primary mf_funds.isin BEFORE ledger fingerprinting, so
    # the same real position printed by two formats (e.g. a CAMS-resolved primary ISIN + a
    # consolidated PDF printing the plan's other ISIN) collides instead of becoming two holdings.
    from dhanradar.db import task_session as _alias_task_session
    from dhanradar.mf.cas import alias_secondary_isins

    async with _alias_task_session() as _db:
        alias_map = await alias_secondary_isins(_db, parsed)
    if alias_map:
        from dataclasses import replace as _dc_replace

        for secondary, primary in alias_map.items():
            _slog.info("cas.isin.aliased", from_isin=secondary, to_isin=primary)
        parsed = [
            _dc_replace(p, isin=alias_map[p.isin]) if p.isin in alias_map else p for p in parsed
        ]

    rengine = RatingEngine()

    async with rls_user_session(user_id) as db:
        # The after_begin GUC re-apply scopes every transaction below to the uploader, so the first
        # MfCasJob UPDATE matches the row (without it the policy denies it and the UPDATE no-ops) and
        # every holdings/sip/score/snapshot write is RLS WITH-CHECK enforced for this owner.
        await db.execute(
            update(MfCasJob)
            .where(MfCasJob.job_id == job_id)
            .values(
                status="parsing",
                progress_pct=40,
                stmt_from=identity.stmt_from,
                stmt_to=identity.stmt_to,
                excluded_folios=excluded_folios,
            )
        )
        await db.commit()

        # B2/B3: append the CAS transactions to the append-only ledger (the spine) FIRST, then project
        # holdings FROM the ledger. Idempotent diff-and-append (ON CONFLICT DO NOTHING). Runs under
        # rls_user_session (after_begin re-applies the owner GUC), so RLS WITH CHECK enforces the
        # uploader as owner. HARD-FAIL (B3): holdings now DERIVE from the ledger, so a dropped ledger
        # write would mean wrong holdings — let the failure propagate and fail the job (the outer
        # handler marks it failed + purges) rather than completing with stale holdings.
        from dhanradar.mf.cas import build_cas_ledger_rows
        from dhanradar.mf.ledger import append_transactions

        # S20 (§39.4): serialize every writer of THIS portfolio (double-click upload, upload racing
        # the 04:00 valuation task, a future sync) — first statement of the write transaction so a
        # concurrent racer blocks here rather than corrupting the append/project step. xact-scoped:
        # released at this transaction's commit/rollback (NullPool hands the next transaction a fresh
        # connection anyway, mirroring why rls_user_session re-applies its GUC per-transaction too) —
        # _project_and_write_holdings and the nightly compute_portfolio_daily_valuations task each
        # re-acquire the SAME lock at the start of their own write transaction.
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:pid))"), {"pid": portfolio_id}
        )

        # Fix 3 (2026-07-04 blank-folio double-count): resolve any blank-folio holding (a
        # holdings-only valuation file, or a demat/CDSL section within a consolidated CAS) against
        # real folios for the SAME isin — from THIS batch and the portfolio's already-stored
        # holdings — before it can duplicate a position that already has a folio.
        existing_folios_by_isin: dict[str, set[str]] = {}
        for p in parsed:
            fn = normalize_folio(p.folio_number)
            if fn:
                existing_folios_by_isin.setdefault(p.isin, set()).add(fn)
        blank_isins = {p.isin for p in parsed if not normalize_folio(p.folio_number)}
        if blank_isins:
            from dhanradar.models.mf import MfUserHolding

            stored_folios = (
                await db.execute(
                    select(MfUserHolding.isin, MfUserHolding.folio_number).where(
                        MfUserHolding.portfolio_id == portfolio_id,
                        MfUserHolding.isin.in_(blank_isins),
                    )
                )
            ).all()
            for isin, folio in stored_folios:
                if folio:
                    existing_folios_by_isin.setdefault(isin, set()).add(folio)

        parsed, blank_folio_skipped = resolve_blank_folios(parsed, existing_folios_by_isin)
        if blank_folio_skipped:
            _slog.warning(
                "cas.blank_folio.ambiguous",
                count=len(blank_folio_skipped),
                isins=sorted({p.isin for p in blank_folio_skipped}),
            )

        # Placeholder-restatement suppression (2026-07-04 hand-cleaned incident: 3 active + 5 closed
        # dupes on prod): a holdings-only file can print an ABBREVIATED fund name the resolver
        # correctly refuses -- the SAME position then shows up twice, once resolved and once under
        # the unresolvable "CAMS:<code>" placeholder, both carrying the identical canonical folio +
        # units. Suppress the placeholder twin when a resolved holding with that (folio, units) pair
        # exists in THIS batch or the portfolio's already-stored holdings. Only queries the DB when
        # this batch actually carries a placeholder (cheap no-op on every ordinary upload).
        if any(p.isin.startswith("CAMS:") for p in parsed):
            resolved_positions = {
                (normalize_folio(p.folio_number), p.units)
                for p in parsed
                if not p.isin.startswith("CAMS:")
            }
            from dhanradar.models.mf import MfUserHolding

            stored_rows = (
                await db.execute(
                    select(MfUserHolding.folio_number, MfUserHolding.units).where(
                        MfUserHolding.portfolio_id == portfolio_id,
                        ~MfUserHolding.isin.like("CAMS:%"),
                    )
                )
            ).all()
            resolved_positions |= {
                (normalize_folio(folio), float(units)) for folio, units in stored_rows
            }
            parsed, restatements_suppressed = suppress_placeholder_restatements(
                parsed, resolved_positions
            )
            if restatements_suppressed:
                _slog.info("cas.placeholder.restatement_suppressed", count=restatements_suppressed)

        # Fix 1 (2026-07-04 placeholder-ISIN ledger leak): a holding still keyed on an unresolved
        # CAMS:<code> placeholder must never produce a ledger row — it still gets a holdings row
        # (B3 snapshot-fallback below) + a statement checkpoint, both keyed off (isin, folio).
        ledger_input, placeholder_holdings = split_ledger_eligible(parsed)
        if placeholder_holdings:
            _slog.info("cas.placeholder.ledger_barred", count=len(placeholder_holdings))

        # Format-specific parser_version: the ledger's natural-key dedup scopes itself to
        # CROSS-format matches only (same-format rows can be legitimate same-day twins).
        ledger_rows = build_cas_ledger_rows(
            ledger_input,
            user_id=user_id,
            portfolio_id=portfolio_id,
            parser_version=parser_version_for(path),
        )
        ledger_inserted, ledger_skipped = await append_transactions(db, ledger_rows)
        await db.commit()
        _slog.info(
            "mf.ledger.appended",
            job_id=job_id,
            inserted=ledger_inserted,
            skipped=ledger_skipped,
            total=len(ledger_rows),
        )

        # B3: holdings are now a PROJECTION of the ledger (units + net-invested), not a direct copy of
        # the parsed file. B86: capture the net-invested map so the fresh report/snapshot use the SAME
        # invested as the holdings table (one invested definition everywhere).
        invested_map, projected = await _project_and_write_holdings(
            db, user_id, parsed, portfolio_id
        )

        # §39.4 — persist this upload's statement-checkpoint evidence (stated vs ledger units).
        # Never mutates the ledger (I12); a mismatch is flagged + logged, not corrected.
        await _write_statement_checkpoints(db, user_id, portfolio_id, job_id, parsed, projected)

        # Persist SIP transactions so get_sip_day() can infer the user's SIP date
        from dhanradar.models.mf import MfSipTransaction

        sip_rows = [
            MfSipTransaction(
                portfolio_id=portfolio_id,
                user_id=user_id,
                txn_date=h_txn.when,
                amount=abs(h_txn.amount),
            )
            for h in parsed
            for h_txn in h.txns
            if h_txn.is_sip
        ]
        if sip_rows:
            # replace all rows for this portfolio so re-uploads stay idempotent
            from sqlalchemy import delete

            from dhanradar.models.mf import MfSipTransaction as _Sip

            await db.execute(delete(_Sip).where(_Sip.portfolio_id == portfolio_id))
            db.add_all(sip_rows)
            await db.flush()

        await db.execute(
            update(MfCasJob)
            .where(MfCasJob.job_id == job_id)
            .values(status="scoring", progress_pct=70)
        )
        await db.commit()

        # The (re-)upload may have replaced the holdings composition — restart the daily
        # valuation series so day-change/charts never span two different portfolios
        # (RCA 2026-07-02). Non-fatal: a reset failure must never break the upload.
        try:
            await _reset_valuation_series(db, user_id, portfolio_id)
        except Exception:  # noqa: BLE001
            _slog.warning("mf.valuation_series.reset_failed", job_id=job_id, exc_info=True)

        # Resolve Plus status once — controls whether history rows are written.
        from dhanradar.deps import is_plus
        from dhanradar.mf import history as mf_history

        plus = await is_plus(user_id, db)

        # Run NAV history, peer-cohort, and category reads concurrently — all three
        # are independent reads on public MF data (no user-personal data, no RLS).
        # Each opens its own task_session so asyncio.gather can interleave them safely.
        isins_to_score = [p.isin for p in parsed]
        from dhanradar.db import task_session as _task_session

        async def _par_nav() -> tuple[dict, dict]:
            async with _task_session() as _db:
                return await _load_nav_series(_db, isins_to_score)

        async def _par_cohort() -> dict:
            async with _task_session() as _db:
                return await _compute_cohort(_db, isins_to_score)

        async def _par_cats() -> dict:
            async with _task_session() as _db:
                return await _fetch_fund_categories(_db, isins_to_score)

        (nav_series, latest_nav), cohort, category_map = await asyncio.gather(
            _par_nav(), _par_cohort(), _par_cats()
        )

        snapshot_holdings = parsed_to_snapshot_holdings(
            parsed, nav_map=latest_nav, category_map=category_map, invested_map=invested_map
        )
        snap = build_snapshot(snapshot_holdings)
        # B65 observability: an uncomputable XIRR must be visible in worker logs,
        # not discovered by eyeball in a report. Log the boolean only — a user's
        # XIRR value is personal financial data (DPDP log discipline).
        _slog.info(
            "mf.snapshot.built",
            funds=len(parsed),
            cashflows=sum(len(h.cashflows) for h in snapshot_holdings),
            xirr_computed=snap.xirr_pct is not None,
        )

        from dhanradar.compliance import service as compliance_service

        funds_payload: list[dict] = []
        today = date.today()
        # Fetch prior labels for all funds in one query before the loop writes new ones.
        # get_prior_label filters snapshot_date < today, so we can read all at once.
        prior_labels: dict[str, str | None] = {
            p.isin: await mf_history.get_prior_label(db, portfolio_id, p.isin, today)
            for p in parsed
        }
        for p in parsed:
            # Signals are computed from the fund's own NAV series (momentum/risk);
            # fundamentals-backed axes stay None → partial_coverage (≤ medium).
            # category_relative carries the peer-cohort comparison (B58).
            signals = compute_fund_signals(
                p.isin, nav_series.get(p.isin, []), category_relative=cohort.get(p.isin)
            )
            result = await score_fund(rengine, signals)
            # commit=False: accumulate all fund score + history writes; one commit at end.
            await upsert_user_fund_score(db, user_id, result, portfolio_id, commit=False)
            # Write label history for ALL users (not just Plus) so the delta feature
            # (Feature 3: ↑/↓ arrow on the report) works for free users too.
            # The full history READ endpoint stays Plus-gated (router.py).
            await mf_history.append_score_history(
                db,
                user_id=user_id,
                result=result,
                snapshot_date=today,
                source="cas_upload",
                portfolio_id=portfolio_id,
                commit=False,
            )
            # B26 — persist (label, model_used, disclaimer_version) for this served
            # label at GENERATION (once, with full provenance). Fire-and-forget: a
            # failure is logged and never breaks the report pipeline.
            await compliance_service.record_served_label(
                surface="mf_report",
                label=result.verb_label.value,
                model=rengine.model_version,
                disclaimer_version=result.disclaimer_version,
                user_id=user_id,
                identifier=p.isin,
                confidence_band=result.confidence_band.value,
                request_id=request_id,
            )
            funds_payload.append(
                {
                    "isin": p.isin,
                    "scheme_name": p.scheme_name,
                    "folio_number": p.folio_number,
                    # Display-only clean name from the CAS scheme name (same derivation
                    # as the master). scheme_name (official) is still carried + shown.
                    "fund_name_short": derive_short_name(p.scheme_name, p.isin),
                    "idcw_frequency": parse_idcw_frequency(p.scheme_name),
                    "category": category_map.get(p.isin),
                    "units": p.units,
                    "invested_amount": invested_map.get(
                        (p.isin, normalize_folio(p.folio_number)), p.cost
                    ),
                    "current_value": p.value,
                    "verb_label": result.verb_label.value,
                    "confidence_band": result.confidence_band.value,
                    "contributing_signals": result.contributing_signals,
                    "contradicting_signals": result.contradicting_signals,
                    "previous_label": prior_labels.get(p.isin),
                    "confidence_factors": dict(result.confidence_factors),
                }
            )
        # Commit all fund scores + history rows in one transaction.
        await db.commit()

        # Plus-only: persist the portfolio-level snapshot (numbers stay server-side).
        if plus:
            await mf_history.persist_portfolio_snapshot(
                db,
                user_id=user_id,
                snapshot_date=date.today(),
                snap=snap,
                portfolio_id=portfolio_id,
            )

        report_payload = {
            "job_id": job_id,
            "status": "done",
            "snapshot": {
                "total_invested": snap.total_invested,
                "current_value": snap.current_value,
                "xirr_pct": snap.xirr_pct,
                "category_allocation": snap.category_allocation,
                "overlap_matrix": snap.overlap_matrix,
            },
            "funds": funds_payload,
            "model_version": rengine.model_version,
            "generated_at": datetime.now(UTC).isoformat(),
            # Stamp the in-force disclaimer version on the served + cached report so
            # it matches the audit rows written above (B26 tie-to-version).
            "disclaimer_version": DISCLAIMER_VERSION,
        }
        # First AI consumer — governed portfolio commentary (B20/B21/B22 gated).
        # Best-effort: a commentary failure NEVER breaks the report (mirrors the
        # fire-and-forget audit pattern above).
        try:
            from dhanradar.ai_gateway.gateway import OpenRouterGateway
            from dhanradar.mf.commentary import generate_commentary, is_commentary_entitled

            if await is_commentary_entitled(user_id, db):
                # Cap AI commentary at 12 s — prevents a slow model from blocking the whole pipeline.
                report_payload["commentary"] = await asyncio.wait_for(
                    generate_commentary(
                        OpenRouterGateway(),
                        user_id=user_id,
                        db=db,
                        snapshot=snap,
                        funds=funds_payload,
                        request_id=request_id,
                    ),
                    timeout=12.0,
                )
            else:
                report_payload["commentary"] = {
                    "state": "upgrade_required",
                    "reason": "plus_feature",
                }
        except TimeoutError:
            logger.warning("AI commentary timed out after 12 s job=%s", job_id)
            report_payload["commentary"] = {"state": "unavailable", "reason": "timeout"}
        except Exception:  # noqa: BLE001 — commentary is best-effort; report still completes
            logger.exception("AI commentary failed job=%s", job_id)
            report_payload["commentary"] = {"state": "unavailable", "reason": "internal_error"}

        await redis.set(
            f"{service._REPORT_PREFIX}{job_id}", json.dumps(report_payload), ex=service._REPORT_TTL
        )
        await db.execute(
            update(MfCasJob)
            .where(MfCasJob.job_id == job_id)
            .values(status="done", progress_pct=100, completed_at=datetime.now(UTC))
        )
        # Stamp latest_job_id on the portfolio so GET /mf/portfolio/latest works
        # and the daily refresh task knows which job to rebuild. Portfolio lifecycle fix.
        import uuid as _uuid

        from dhanradar.models.mf import MfPortfolio as _MfPortfolio

        await db.execute(
            update(_MfPortfolio)
            .where(_MfPortfolio.id == _uuid.UUID(portfolio_id))
            .values(latest_job_id=_uuid.UUID(job_id))
        )
        await db.commit()
    return f"done: {len(parsed)} schemes"


async def _project_and_write_holdings(
    db: Any, user_id: str, parsed: list[ParsedHolding], portfolio_id: str
) -> tuple[dict[tuple[str, str], float], dict[tuple[str, str], dict[str, Any]]]:
    """B3 cutover: holdings are a PROJECTION of the ledger, not a direct copy of the parsed file.

    Read the portfolio's full ledger (just appended), project current holdings (units = Σ unit deltas;
    invested = Σ net capital invested, plan §13), and UPSERT each parsed holding using the projected
    values WHERE the ledger has txns for it. A holding without ledger txns (txn-less CDSL / summary CAS,
    or a KFin holdings-only source with no transaction section — S3) stays snapshot-derived: its
    `invested_amount` is the STATED basis from the statement itself (`ParsedHolding.cost`, when the
    source printed one) rather than NULL, so `portfolio.summary`'s invested/cost_value totals cover the
    WHOLE portfolio, not just its ledger-backed holdings (Fix 2a, 2026-07-04). A ledger-backed holding
    keeps the ledger's net-CASH basis (Σ purchases − Σ redemptions) instead — both are the user's own
    statement facts, just from different evidence; neither is invented. UPSERT, never truncate, so a
    partial/older CAS can't erase funds from a prior upload (§22).

    Runs under the caller's rls_user_session → RLS scopes the ledger read and WITH-CHECK scopes the
    holding write to the uploader (user_id is the uploader, never the file). avg_cost_nav stays the
    CAS-reported per-holding NAV (market context, not a ledger fact). The holding folio is written
    CANONICAL (normalize_folio, B82 hardened 2026-07-04) — matching the ledger's own normalized
    folio — so the SAME real folio printed with different spacing/case across two source formats
    always collides to ONE `uq_mf_holding` row and ONE key for XIRR/day-change joins downstream,
    closing the double-map hazard a raw-folio write used to leave open.

    SAFETY: if a holding HAS ledger txns but Σ units != the AMC close balance (an un-captured txn type
    or a deduped identical txn), the AMC close is authoritative → fall back to the parsed snapshot and
    warn, rather than ship wrong units. So the cutover can never regress units below today's behaviour;
    it only upgrades to ledger-derived values where the ledger fully reconstructs the position.

    Returns (invested_map, projected) — both keyed by (isin, CANONICAL folio); `projected` is exposed
    so the caller can persist statement checkpoints (§39.4) without re-querying the ledger again."""
    import uuid as _uuid
    from decimal import Decimal

    from sqlalchemy import func, select, text
    from sqlalchemy.dialects.postgresql import insert

    from dhanradar.mf.projection import (
        ENGINE_VERSION,
        UNITS_GAP_TOLERANCE,
        project_holdings_from_ledger,
    )
    from dhanradar.models.mf import MfPortfolioTransaction, MfUserHolding

    # S20 (§39.4): re-acquire the per-portfolio lock — this is a NEW transaction (NullPool hands out a
    # fresh connection per commit), so the lock taken before the ledger append does not carry over here.
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:pid))"), {"pid": portfolio_id})

    pid = _uuid.UUID(portfolio_id)
    ledger_rows = (
        (
            await db.execute(
                select(
                    MfPortfolioTransaction.instrument_id,
                    MfPortfolioTransaction.folio_number,
                    MfPortfolioTransaction.units,
                    MfPortfolioTransaction.amount,
                    MfPortfolioTransaction.txn_type,
                    MfPortfolioTransaction.txn_date,
                ).where(MfPortfolioTransaction.portfolio_id == pid)
            )
        )
        .mappings()
        .all()
    )
    projected = project_holdings_from_ledger(ledger_rows)

    # B86: the FINAL invested written per (isin, CANONICAL folio) — net-invested where the ledger
    # fully reconstructs the holding, else the AMC-cost fallback — returned so the fresh
    # report/snapshot use the SAME invested as the holdings table (one invested definition everywhere).
    invested_map: dict[tuple[str, str], float] = {}
    projected_n = 0
    for p in parsed:
        folio_norm = normalize_folio(p.folio_number)
        proj = projected.get((p.isin, folio_norm))
        if proj is not None and abs(proj["units"] - Decimal(str(p.units))) <= UNITS_GAP_TOLERANCE:
            # Ledger COMPLETE for this holding (Σ units == the AMC close balance) → use the projection.
            units, invested, as_of = proj["units"], proj["invested_amount"], proj["as_of"]
            projected_n += 1
        else:
            # No ledger txns (txn-less CDSL/summary) OR the ledger is INCOMPLETE (Σ units != the AMC
            # close — an un-captured txn type / a deduped identical txn). The AMC close is authoritative,
            # so fall back to the parsed snapshot rather than ship wrong units; warn on a partial gap so
            # it drives a cas.py txn-mapping extension (the B3 gap detector).
            if proj is not None:
                _slog.warning(
                    "mf.holdings.units_gap",
                    isin=p.isin,
                    folio=folio_norm,
                    projected=str(proj["units"]),
                    cas_close=p.units,
                )
            units, invested, as_of = p.units, p.cost, p.as_of_date
        stmt = (
            insert(MfUserHolding)
            .values(
                user_id=user_id,
                portfolio_id=portfolio_id,
                isin=p.isin,
                folio_number=folio_norm,
                units=units,
                avg_cost_nav=p.nav,
                invested_amount=invested,
                source="cas",
                as_of_date=as_of,
            )
            .on_conflict_do_update(
                constraint="uq_mf_holding",
                set_={
                    "units": units,
                    "invested_amount": invested,
                    "source": "cas",
                    "as_of_date": as_of,
                    "updated_at": func.now(),
                },
            )
        )
        await db.execute(stmt)
        # float for the report/snapshot; 0.0 for a None-cost holding (every reader coerces
        # invested_amount or 0 → 0.0, so the report stays consistent with the table). Never float(None).
        invested_map[(p.isin, folio_norm)] = float(invested) if invested is not None else 0.0
    _slog.info(
        "mf.holdings.projected", projected=projected_n, total=len(parsed), engine=ENGINE_VERSION
    )
    await db.commit()
    return invested_map, projected


async def _write_statement_checkpoints(
    db: Any,
    user_id: str,
    portfolio_id: str,
    upload_ref: str,
    parsed: list[ParsedHolding],
    projected: dict[tuple[str, str], dict[str, Any]],
) -> None:
    """§39.4 — persist ONE checkpoint row per parsed holding: the statement's stated units/cost vs the
    ledger's replayed units for that (instrument, folio). This is evidence, never a ledger mutation
    (I12) — a disagreement (S10) is flagged `reconciliation_status='mismatch'` and logged, nothing is
    corrected or overwritten. Also the only data source in HOLDINGS_ONLY state (S3: a txn-less CDSL /
    summary CAS has no `projected` entry at all, so every checkpoint there is trivially 'ok' — there is
    nothing in the ledger to disagree with). `folio_number` is written CANONICAL (normalize_folio,
    B82 hardened 2026-07-04) so this table's own folio key agrees with the ledger and the holdings row.

    Also the cheap post-append reconciliation tripwire: when the ledger's replayed units EXCEED what
    THIS statement states for a folio it covers (the opposite direction from a generic mismatch — the
    ledger has MORE than the RTA says it should), that specifically smells like duplicate/double-counted
    rows (the 2026-07-04 incident's symptom) rather than an under-captured txn type, so it gets its own
    `ledger.inflation_suspected` warning alongside the ordinary mismatch flag.

    Runs on the caller's rls_user_session db (same owner-scoped write as the holdings upsert); commits
    are the caller's responsibility (mirrors the sip_rows add_all pattern above)."""
    from decimal import Decimal

    from dhanradar.mf.projection import UNITS_GAP_TOLERANCE
    from dhanradar.models.mf import MfPortfolioStatementCheckpoint

    rows: list[MfPortfolioStatementCheckpoint] = []
    for p in parsed:
        folio_norm = normalize_folio(p.folio_number)
        proj = projected.get((p.isin, folio_norm))
        status = "ok"
        if proj is not None:
            gap = proj["units"] - Decimal(str(p.units))
            if abs(gap) > UNITS_GAP_TOLERANCE:
                status = "mismatch"
                _slog.warning(
                    "mf.checkpoint.reconciliation_mismatch",
                    isin=p.isin,
                    folio=folio_norm,
                    stated_units=p.units,
                    ledger_units=str(proj["units"]),
                )
            if gap > UNITS_GAP_TOLERANCE:
                # Ledger units > what THIS statement states for a folio it covers — possible
                # duplicate/double-counted rows (cross-format dedup miss), not a units gap.
                _slog.warning(
                    "ledger.inflation_suspected",
                    isin=p.isin,
                    folio=folio_norm,
                    ledger_units=str(proj["units"]),
                    stated_units=p.units,
                )
        rows.append(
            MfPortfolioStatementCheckpoint(
                user_id=user_id,
                portfolio_id=portfolio_id,
                upload_ref=upload_ref,
                instrument_id=p.isin,
                folio_number=folio_norm,
                stated_units=p.units,
                stated_cost=p.cost,
                stmt_date=p.as_of_date,
                reconciliation_status=status,
            )
        )
    if rows:
        db.add_all(rows)
        await db.flush()


async def _load_nav_series(
    db: Any, isins: list[str], lookback_days: int = 400
) -> tuple[dict[str, list[tuple[date, float]]], dict[str, float]]:
    """Load recent NAV history for the given ISINs from mf_nav_history.

    Returns (series, latest_nav) where series maps isin → [(nav_date, nav), …]
    ascending, and latest_nav maps isin → its most recent NAV.  Read-only on the
    MF module's own schema (no cross-module access).  Empty isins → ({}, {})."""
    if not isins:
        return {}, {}

    from sqlalchemy import select

    from dhanradar.models.mf import MfNavHistory

    cutoff = datetime.now(timezone.utc).date() - timedelta(days=lookback_days)  # noqa: UP017
    result = await db.execute(
        select(MfNavHistory.isin, MfNavHistory.nav_date, MfNavHistory.nav)
        .where(MfNavHistory.isin.in_(isins), MfNavHistory.nav_date >= cutoff)
        .order_by(MfNavHistory.isin, MfNavHistory.nav_date)
    )
    series: dict[str, list[tuple[date, float]]] = {}
    for isin, nav_date, nav in result.all():
        series.setdefault(isin, []).append((nav_date, float(nav)))
    latest_nav = {isin: pts[-1][1] for isin, pts in series.items()}
    return series, latest_nav


# Long-range lookback for the peer-cohort benchmark (B58): the 3Y comparison needs
# > 3 years of NAV, unlike the 400-day momentum/risk load.
_COHORT_LOOKBACK_DAYS = 1200

# Lookback for mf_metrics_refresh — needs 5Y window (vs 3Y for cohort builder).
_METRICS_LOOKBACK_DAYS = 1900

# TRI-based alpha (Phase 4c pt5, MF_MASTER_DB_IMPROVEMENT_PLAN.md "Phase 4"/B2) — the
# TRI window loaded per canonical index is much shorter than the fund NAV lookback: the
# spec gates on "≥252 tri rows in the last ~400 days" (mirrors the nav_points >= 252
# gate other 1Y stats already use). Global load, not per-chunk — see
# _metrics_refresh_pipeline's benchmark_map_by_raw/tri_series_by_key.
_METRICS_TRI_LOOKBACK_DAYS = 400

# B63: peers' NAV series are loaded in batches of this many ISINs. Loading every
# peer's 1200-day series at once OOM-killed (SIGKILL) the 640M batch worker the
# moment the NAV table became complete (5.9M rows; hundreds of peers per
# category). Peak memory is now one batch; per-peer stats are identical — the
# same long_horizon_stats runs on the same per-fund series either way.
_COHORT_PEER_CHUNK = 200

# Batch size for the nightly mf_metrics_refresh upsert (ISINs per iteration).
_METRICS_REFRESH_CHUNK = 500

# Batch size for compute_market_ranks' per-fund 400-day NAV load (RCA 2026-07-05).
# Same discipline as _METRICS_REFRESH_CHUNK/B63: peak memory is one batch, never
# all ~14k funds' series at once (22M-row NAV table post-backfill, 640MiB worker).
_RANKS_NAV_CHUNK = 500

# Minimum number of funds with a non-None value in a category before we write
# category-level percentiles (p25/p50/p75/p90) for that (category, metric_key).
# Fewer than 5 funds is too thin to produce meaningful distribution stats.
_MIN_CATEGORY_FUNDS = 5

# Peer-cohort GROUPING KEY — VERSIONED METHODOLOGY (B6/B28 two-person gate), B66-f1
# part 2. Which mf_funds column groups peers into a category cohort:
#   * "category"      — the RAW AMFI string (v1.1). Malformed variants (bare "ELSS",
#     double-space "Other  ETFs", curly-apostrophe "Children's") and pre-2017 legacy
#     umbrellas ("Income"/"Growth"/"Gilt") each form their own string-distinct cohort
#     → fragmentation + a few bogus mega-cohorts.
#   * "sebi_category" — the VALIDATED canonical SEBI leaf (taxonomy.canonical_for,
#     B66). Malformed variants collapse into the correct canonical cohort; legacy
#     umbrellas are sebi_category NULL → excluded by SQL `IN` (NULLs never match) and
#     by the `if c` target filter → those funds stay HONESTLY UNCOHORTED (on_track +
#     the COHORT_NO_CANONICAL_CATEGORY context, B71). NEVER auto-mapped.
# This is the grouping key ONLY; the raw `category` column is never mutated
# (taxonomy.py invariant). Mirrored in ranking_configs_v1.json
# labels.cohort_grouping_key — lockstep test-enforced.
#
# v1.2 ACTIVATED 2026-06-14 (B66-f1 pt2): flipped to "sebi_category" under the B6/B28
# two-person gate (founder = approved_by ≠ created_by) + founder deploy approval, per
# ADR-0034. Read-only prod backtest measured 196 funds (1.40%) changing label (within
# the 5% churn gate). Prereqs B71 + B58-f5 landed first (PR #131). To roll back: set
# this to "category" + manifest to v1.1 and redeploy (indexes stay).
_COHORT_GROUPING_KEY = "sebi_category"


def _grouping_column(grouping_key: str):
    """Resolve the methodology cohort grouping key to its mf_funds column.

    Pure mapping (no DB access); raises on an unknown key so a typo in the
    methodology manifest fails loud rather than silently regrouping cohorts."""
    from dhanradar.models.mf import MfFund

    cols = {"category": MfFund.category, "sebi_category": MfFund.sebi_category}
    if grouping_key not in cols:
        raise ValueError(f"unknown cohort grouping key: {grouping_key!r}")
    return cols[grouping_key]


@dataclass(frozen=True)
class _CohortContext:
    """Pre-built peer-cohort benchmarks + per-fund long-horizon stats (B58-f2).

    Built ONCE per task run by :func:`_build_cohort_context`; per-portfolio label
    inputs then come from :func:`_relative_from_context` as pure lookups — the
    expensive peer NAV loads never repeat inside a per-portfolio loop."""

    category_by_isin: dict[str, str]
    stats_by_isin: dict[str, FundStats]
    benchmarks: dict[str, CohortBenchmark]
    # Targets present in mf_funds but with NO usable cohort key (NULL/blank/
    # "uncategorized" grouping value) — uncohorted, but KNOWN-uncohorted, so the
    # label carries an honest "no canonical category" context (B71) rather than a
    # silent on_track. Empty under the active "category" key (no prod fund lacks a
    # raw category); populated by the legacy umbrellas under "sebi_category".
    uncategorized_isins: frozenset[str] = frozenset()


_EMPTY_COHORT_CONTEXT = _CohortContext({}, {}, {})


async def _build_cohort_context(
    db: Any,
    target_isins: list[str],
    *,
    as_of: date | None = None,
    grouping_key: str = _COHORT_GROUPING_KEY,
) -> _CohortContext:
    """Build category peer-cohort benchmarks for the given target funds (B58).

    Read-only on the mf schema (MfFund + mf_fund_metrics) — no cross-module access.
    The peer set for a category is every fund AMFI tags in that category; the fund
    itself is included (negligible self-bias on a ≥5-peer median).

    ``grouping_key`` (B66-f1 pt2) selects the mf_funds column peers are grouped by
    — "category" (raw, v1.1 active) or "sebi_category" (validated canonical leaf).
    See ``_COHORT_GROUPING_KEY``: a fund whose grouping column is NULL/blank is
    dropped at step 1 and never appears as a peer (SQL ``IN`` excludes NULL), so it
    stays uncohorted → on_track fail-safe. The raw ``category`` column is never
    mutated regardless of the key (taxonomy.py invariant).

    Step 3 reads precomputed ``mf_fund_metrics`` rows (refreshed nightly by
    ``mf_metrics_refresh``) instead of loading peer NAV series into memory (B63).
    The stats are numerically identical — ``mf_metrics_refresh`` stores exactly
    ``long_horizon_stats()`` output on the same NAV data.

    ``as_of`` is kept for caller compatibility; stats are now precomputed so the
    value is not forwarded to the DB read.
    """
    from sqlalchemy import select

    from dhanradar.mf.cohort import build_benchmark
    from dhanradar.models.mf import MfFund, MfFundMetrics

    if not target_isins:
        return _EMPTY_COHORT_CONTEXT
    # as_of retained for signature compatibility; stats are precomputed nightly.
    group_col = _grouping_column(grouping_key)

    # 1. Resolve each target's grouping value; keep only real cohort keys. A target
    #    present in mf_funds but with a NULL/blank/"uncategorized" grouping value is
    #    KNOWN-uncohorted → it carries an honest "no canonical category" context
    #    (B71), distinct from a genuine matching-category on_track.
    cat_rows = (
        await db.execute(select(MfFund.isin, group_col).where(MfFund.isin.in_(target_isins)))
    ).all()
    target_category: dict[str, str] = {i: c for i, c in cat_rows if c and c != "uncategorized"}
    uncategorized = frozenset(i for i, c in cat_rows if not (c and c != "uncategorized"))
    categories = set(target_category.values())
    if not categories:
        # No target has a cohort key — still surface the known-uncohorted ones (B71).
        return _CohortContext({}, {}, {}, uncategorized)

    # 2. All peers in those cohorts (SQL ``IN`` excludes NULL-keyed funds).
    peer_rows = (
        await db.execute(select(MfFund.isin, group_col).where(group_col.in_(categories)))
    ).all()
    peers_by_cat: dict[str, list[str]] = {}
    all_peer_isins: list[str] = []
    for i, c in peer_rows:
        peers_by_cat.setdefault(c, []).append(i)
        all_peer_isins.append(i)

    # 3. Read precomputed long-horizon stats from mf_fund_metrics (refreshed nightly
    #    after nav_daily_fetch) in bounded chunks to stay under bind-param limits.
    #    Peers with no row default to (None, None, None) — identical to the old path's
    #    long_horizon_stats([]) for a fund AMFI tags in a category but with no NAV
    #    (that mf_funds-vs-mf_nav_history asymmetry predates this change; both paths
    #    treat it the same way).
    unique_peers = sorted(set(all_peer_isins))
    stats_by_isin: dict[str, FundStats] = {}
    found_any = False
    seen_isins: set[str] = set()
    for start in range(0, len(unique_peers), _COHORT_PEER_CHUNK):
        batch = unique_peers[start : start + _COHORT_PEER_CHUNK]
        metric_rows = (
            await db.execute(
                select(
                    MfFundMetrics.isin,
                    MfFundMetrics.return_1y_pct,
                    MfFundMetrics.return_3y_pct,
                    MfFundMetrics.max_drawdown_pct,
                ).where(MfFundMetrics.isin.in_(batch))
            )
        ).all()
        if metric_rows:
            found_any = True
        row_map = {
            r.isin: (r.return_1y_pct, r.return_3y_pct, r.max_drawdown_pct) for r in metric_rows
        }
        seen_isins.update(row_map.keys())
        for i in batch:
            stats_by_isin[i] = row_map.get(i, (None, None, None))

    # Partial-miss: some peers have metrics, others don't (e.g. new funds ingested
    # today before mf_metrics_refresh ran). Absent peers default to (None, None, None)
    # and may slightly skew the category median. Log for observability.
    if found_any:
        no_row = [i for i in unique_peers if i not in seen_isins]
        if no_row:
            logger.warning(
                "_build_cohort_context: %d/%d peers have no mf_fund_metrics row "
                "(possibly new funds added since last nightly refresh). "
                "Category benchmark may be slightly skewed. Sample: %s",
                len(no_row),
                len(unique_peers),
                no_row[:5],
            )

    # Empty-table safety net: if mf_fund_metrics has NO row for ANY peer (a fresh
    # deploy before the first mf_metrics_refresh, or a wiped table), every benchmark
    # would silently withhold → on_track for everyone. Fall back to the live NAV
    # computation for THIS run (the exact pre-refactor math — equivalent, just
    # memory-heavier) and log loudly so the missed populate is observable, not silent.
    if unique_peers and not found_any:
        from dhanradar.mf.signals import long_horizon_stats

        logger.critical(
            "mf_fund_metrics empty for %d peers — falling back to live cohort "
            "computation; run mf_metrics_refresh to populate",
            len(unique_peers),
        )
        # NOTE: as_of mismatch vs precomputed path — mf_metrics_refresh computes
        # stats with as_of=date.today(); this fallback honors the caller's as_of.
        # long_horizon_stats currently ignores as_of (windows anchor on the latest
        # NAV point), so there is no live divergence. If as_of is ever made
        # window-sensitive for backtesting, reconcile both paths before enabling it.
        ref_as_of = as_of or date.today()
        stats_by_isin = {}
        for start in range(0, len(unique_peers), _COHORT_PEER_CHUNK):
            batch = unique_peers[start : start + _COHORT_PEER_CHUNK]
            series, _ = await _load_nav_series(db, batch, lookback_days=_COHORT_LOOKBACK_DAYS)
            for i in batch:
                stats_by_isin[i] = long_horizon_stats(series.get(i, []), as_of=ref_as_of)

    # 4. Per-category median benchmark — unchanged.
    benchmarks = {
        cat: build_benchmark(cat, [stats_by_isin[i] for i in cat_isins])
        for cat, cat_isins in peers_by_cat.items()
    }
    return _CohortContext(target_category, stats_by_isin, benchmarks, uncategorized)


def _relative_from_context(
    ctx: _CohortContext, target_isins: list[str]
) -> dict[str, CategoryRelative]:
    """Each target's own stats vs its category benchmark — pure lookup against a
    pre-built context.  A fund absent from the result (no category at build time,
    thin cohort, or no NAV) is scored with no category red flag → on_track, the
    honest fail-safe.  A KNOWN-uncohorted fund (its grouping value was NULL/blank —
    a legacy umbrella with no canonical SEBI category) gets an explicit
    ``COHORT_NO_CANONICAL_CATEGORY`` context (B71) so its on_track reads
    honest-not-positive rather than implying a peer comparison was made."""
    from dhanradar.mf.cohort import compare_to_cohort
    from dhanradar.scoring.engine.signal_names import SignalName, display

    out: dict[str, CategoryRelative] = {}
    for i in target_isins:
        c = ctx.category_by_isin.get(i)
        if c is None:
            if i in ctx.uncategorized_isins:
                out[i] = CategoryRelative(
                    contributing=[display(SignalName.COHORT_NO_CANONICAL_CATEGORY)]
                )
            continue
        out[i] = compare_to_cohort(
            ctx.stats_by_isin.get(i, (None, None, None)), ctx.benchmarks.get(c)
        )
    return out


async def _compute_cohort(
    db: Any,
    target_isins: list[str],
    *,
    as_of: date | None = None,
    grouping_key: str = _COHORT_GROUPING_KEY,
) -> dict[str, CategoryRelative]:
    """Build category peer-cohort benchmarks and return each target fund's
    category-relative LABEL inputs (B58) — build + lookup in one call, for the
    single-portfolio path (CAS upload).  The monthly rescore builds the context
    once and reuses it across portfolios instead (B58-f2)."""
    ctx = await _build_cohort_context(db, target_isins, as_of=as_of, grouping_key=grouping_key)
    return _relative_from_context(ctx, target_isins)


async def _mark_failed(job_id: str, message: str) -> None:
    from sqlalchemy import update

    from dhanradar.db import admin_task_session
    from dhanradar.models.mf import MfCasJob

    async with admin_task_session() as db:
        await db.execute(
            update(MfCasJob)
            .where(MfCasJob.job_id == job_id)
            .values(status="failed", error_message=message[:500])
        )
        await db.commit()


def _purge(path: str) -> None:
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# NAV ingestion tasks
# ---------------------------------------------------------------------------


@celery_app.task(name="dhanradar.tasks.mf.nav_daily_fetch")
def nav_daily_fetch() -> str:
    """AMFI NAV daily refresh: fetch NAVAll.txt → bulk-upsert mf_nav_history +
    mf_funds metadata (amfi_code, scheme_name, category only).  Real network call
    via fetch_navall_rows_with_category.  Wired to the beat schedule."""
    try:
        return asyncio.run(_nav_daily_pipeline())
    except Exception:  # noqa: BLE001
        logger.exception("nav_daily_fetch pipeline error")
        return "nav_daily_fetch: failed — see worker logs"


_NAV_SOURCE = "amfi_nav"
_NAV_TASK_NAME = "dhanradar.tasks.mf.nav_daily_fetch"


async def _nav_daily_pipeline() -> str:
    from dhanradar.tasks.ingestion_run import ingestion_run, is_source_paused

    if await is_source_paused(_NAV_SOURCE):
        return "nav_daily_fetch: skipped (paused)"

    async with ingestion_run(_NAV_TASK_NAME, _NAV_SOURCE) as (_run_id, stats):
        summary = await _nav_daily_pipeline_body(stats)

    return summary


async def _nav_daily_pipeline_body(stats) -> str:
    from sqlalchemy import func
    from sqlalchemy.dialects.postgresql import insert

    from dhanradar.db import TaskSessionLocal
    from dhanradar.market_data import amfi
    from dhanradar.models.mf import MfFund, MfNavHistory

    logger.info("nav_daily_fetch: fetching NAVAll.txt from AMFI")
    rows = await amfi.fetch_navall_rows_with_category()
    logger.info("nav_daily_fetch: fetched %d rows", len(rows))
    stats.fetched = len(rows)

    if not rows:
        # AMFI returned nothing — likely bot-blocked/unreachable, not a "success".
        stats.reachable = False
        stats.last_error = "amfi_navall_zero_rows"
        stats.status_override = "partial"
        return "nav_daily_fetch: 0 rows fetched from AMFI — see source_health"

    # Taxonomy validation — best-effort; never let logging raise and break ingestion.
    try:
        summary = taxonomy_summarize(r.category for r in rows)
        logger.info(
            "nav_daily_fetch: taxonomy counts %s",
            summary.counts,
        )
        if summary.counts.get("unknown", 0) > 0 or summary.counts.get("legacy", 0) > 0:
            logger.warning(
                "nav_daily_fetch: taxonomy drift detected — unknown_samples=%r legacy_samples=%r",
                summary.unknown_samples,
                summary.legacy_samples,
            )
    except Exception:  # noqa: BLE001
        logger.warning("nav_daily_fetch: taxonomy summarize failed (non-fatal)", exc_info=True)

    nav_dicts = _navrows_to_nav_upserts(rows)
    fund_dicts = _navrows_to_fund_upserts(rows)

    async with TaskSessionLocal() as db:
        # -- mf_nav_history bulk upsert in chunks ---------------------------------
        n_nav = 0
        for i in range(0, len(nav_dicts), _UPSERT_CHUNK):
            chunk = nav_dicts[i : i + _UPSERT_CHUNK]
            if not chunk:
                continue
            stmt = (
                insert(MfNavHistory)
                .values(chunk)
                .on_conflict_do_update(
                    constraint="uq_mf_nav_isin_date",
                    set_={
                        "nav": insert(MfNavHistory).excluded.nav,
                        "source": "amfi",
                        "ingested_at": func.now(),
                    },
                )
            )
            await db.execute(stmt)
            n_nav += len(chunk)

        # -- mf_funds upsert (only the 3 AMFI-owned columns) ---------------------
        n_funds = 0
        for i in range(0, len(fund_dicts), _UPSERT_CHUNK):
            chunk = fund_dicts[i : i + _UPSERT_CHUNK]
            if not chunk:
                continue
            stmt = (
                insert(MfFund)
                .values(chunk)
                .on_conflict_do_update(
                    index_elements=["isin"],
                    set_={
                        "amfi_code": insert(MfFund).excluded.amfi_code,
                        "category": insert(MfFund).excluded.category,
                        # Name-derived columns: the STORED value wins; this feed only
                        # fills a gap (and sets every column on a NEW fund via INSERT).
                        # Since 2026-08-19 NAVAll.txt carries the plan and option in
                        # their own columns and leaves them BLANK for ~2,700 schemes,
                        # so the scheme name no longer states them. Checked on the live
                        # file (RCA 2026-12-06): "incoming wins" would have set
                        # plan_type to NULL on ~3,300 funds, option_type on ~4,200 and
                        # idcw_frequency on ~1,200 in one night. Renames and
                        # re-categorisation stay with mf_scheme_master_refresh.
                        "scheme_name": func.coalesce(
                            MfFund.scheme_name, insert(MfFund).excluded.scheme_name
                        ),
                        "sebi_category": func.coalesce(
                            MfFund.sebi_category, insert(MfFund).excluded.sebi_category
                        ),
                        "plan_type": func.coalesce(
                            MfFund.plan_type, insert(MfFund).excluded.plan_type
                        ),
                        "option_type": func.coalesce(
                            MfFund.option_type, insert(MfFund).excluded.option_type
                        ),
                        "fund_name_short": func.coalesce(
                            MfFund.fund_name_short, insert(MfFund).excluded.fund_name_short
                        ),
                        "idcw_frequency": func.coalesce(
                            MfFund.idcw_frequency, insert(MfFund).excluded.idcw_frequency
                        ),
                        # A segregated flag is never cleared by a name that lost the marker.
                        "is_segregated": MfFund.is_segregated.is_(True)
                        | insert(MfFund).excluded.is_segregated.is_(True),
                        # Never overwrite a real benchmark_index with NULL: this feed only
                        # derives a non-null value for index funds matched against
                        # BENCHMARK_REGISTRY (see _navrows_to_fund_upserts docstring) — every
                        # other fund's incoming value is NULL by construction. Without this
                        # guard, this nightly upsert silently erased the AMFI Fund-Performance
                        # benchmark names PR #544 ingests for ALL funds (RCA 2026-07-11:
                        # 8,264 populated rows -> 301). COALESCE mirrors the isin2 guard in
                        # mf_scheme_master_refresh (mf_scheme_master.py) — incoming wins when
                        # non-null, existing survives when incoming is NULL.
                        "benchmark_index": func.coalesce(
                            insert(MfFund).excluded.benchmark_index, MfFund.benchmark_index
                        ),
                        # Keep the earliest date seen — LEAST ignores NULL so a NULL
                        # existing launch_date gets replaced by the incoming nav_date.
                        "launch_date": func.least(
                            MfFund.launch_date, insert(MfFund).excluded.launch_date
                        ),
                    },
                )
            )
            await db.execute(stmt)
            n_funds += len(chunk)

        await db.commit()

    stats.reachable = True
    stats.written = n_nav
    summary = f"nav_daily_fetch: {n_nav} navs, {n_funds} funds"
    logger.info(summary)
    return summary


@celery_app.task(name="dhanradar.tasks.mf.nav_backfill")
def nav_backfill(years: int = 3) -> str:
    """Bootstrap multi-year historical NAV from AMFI history endpoint.

    Iterates backwards in <=90-day windows from (today - years*365) to today.
    Upserts nav rows only (no mf_funds update — history feed carries no category).
    NOT in the beat schedule — invoke manually.
    """
    try:
        return asyncio.run(_nav_backfill_pipeline(years))
    except Exception:  # noqa: BLE001
        logger.exception("nav_backfill pipeline error years=%d", years)
        return f"nav_backfill: failed after error — see worker logs (years={years})"


async def _nav_backfill_pipeline(years: int) -> str:
    import asyncio as _asyncio

    from sqlalchemy import func
    from sqlalchemy.dialects.postgresql import insert

    from dhanradar.db import TaskSessionLocal
    from dhanradar.market_data import amfi
    from dhanradar.market_data.exceptions import ProviderError
    from dhanradar.models.mf import MfNavHistory

    today = datetime.now(timezone.utc).date()  # noqa: UP017 — matches pre-existing style in this file
    start = today - timedelta(days=years * 365)

    # Build list of (frmdt, todt) windows of at most 90 days each, from
    # start → today, non-overlapping.
    _WINDOW_DAYS = 90
    windows: list[tuple[date, date]] = []
    cursor = start
    while cursor < today:
        end = min(cursor + timedelta(days=_WINDOW_DAYS - 1), today)
        windows.append((cursor, end))
        cursor = end + timedelta(days=1)

    logger.info(
        "nav_backfill: years=%d, windows=%d, start=%s, end=%s",
        years,
        len(windows),
        start,
        today,
    )

    total_rows = 0
    windows_fetched = 0

    for idx, (frmdt, todt) in enumerate(windows, start=1):
        window_rows = 0
        try:
            # Streamed + batched (not one full-window list): a 90-day
            # all-funds window is ~1.1M lines — materializing it whole (plus
            # a second upsert-dict list) is what OOM-killed the celery-batch
            # worker (640MiB cap). _batch_nav_upserts yields chunk_size-sized
            # upsert-dict batches as rows arrive, so peak memory is O(batch).
            async for nav_dicts in _batch_nav_upserts(amfi.stream_nav_history(frmdt, todt)):
                async with TaskSessionLocal() as db:
                    stmt = (
                        insert(MfNavHistory)
                        .values(nav_dicts)
                        .on_conflict_do_update(
                            constraint="uq_mf_nav_isin_date",
                            set_={
                                "nav": insert(MfNavHistory).excluded.nav,
                                "source": "amfi",
                                "ingested_at": func.now(),
                            },
                        )
                    )
                    await db.execute(stmt)
                    await db.commit()
                window_rows += len(nav_dicts)
        except ProviderError as exc:
            logger.warning(
                "nav_backfill: window %d/%d (%s–%s) fetch failed: %s",
                idx,
                len(windows),
                frmdt,
                todt,
                exc,
            )
            await _asyncio.sleep(1)
            continue

        total_rows += window_rows

        windows_fetched += 1
        logger.info(
            "nav_backfill: window %d/%d (%s–%s) → %d rows (total so far: %d)",
            idx,
            len(windows),
            frmdt,
            todt,
            window_rows,
            total_rows,
        )
        await _asyncio.sleep(1)

    summary = (
        f"nav_backfill: {total_rows} rows upserted across {windows_fetched}/{len(windows)} windows"
        f" (years={years})"
    )
    logger.info(summary)
    return summary


# ---------------------------------------------------------------------------
# Category-average series (Phase 4c pt2) — materializes dhanradar.mf.cohort's
# on-the-fly median math into mf.mf_category_series. cohort.py's read path is
# UNCHANGED by this table (that switch is a later, separate change).
# ---------------------------------------------------------------------------

_CATEGORY_SERIES_TASK_NAME = "dhanradar.tasks.mf.category_series_refresh"
# Self-heal window for a normal nightly run (re-derives the last few days from the
# stored anchor before them — idempotent, cheap: a few hundred categories x a week).
_CATEGORY_SERIES_CATCHUP_DAYS = 7
# Calendar-day buffer scanned BEFORE start_date so the LAG() in _CATEGORY_SERIES_SQL
# always sees each scheme's prior NAV row even across a long weekend/holiday run.
_CATEGORY_SERIES_LAG_LOOKBACK_DAYS = 10
_CATEGORY_SERIES_UPSERT_CHUNK = 2000
# A real MF NAV never moves +/-50% in a single trading day; beyond that is a scale
# change or a data error (the 2018-05-03 Overnight-Fund 99x lesson), not a real return.
# Excluded from the median input (also protects the SQL's LN(1+r) domain — a return
# <= -100% is undefined). Mirrored as dhanradar.mf.category_series.MAX_ABS_DAILY_RETURN.
_CATEGORY_SERIES_MAX_ABS_DAILY_RETURN = 0.5

# One SQL pass: canonical scheme per category (Direct+Growth preferred — mirrors
# category_series.pick_canonical_isin) -> per-scheme day-over-day return (LAG per isin,
# so a scheme's own trading-day gaps are handled correctly) -> per-category per-day
# MEDIAN return + fund_count (percentile_cont(0.5), identical to statistics.median) ->
# chained base-100 index via the standard log-sum-exp cumulative-product window
# (EXP(SUM(LN(1+r))) OVER ... ROWS UNBOUNDED PRECEDING), continued off the last stored
# index_value before :start_date (COALESCE to 100.0 when there is none — a series'
# first-ever run). Same math as dhanradar.mf.category_series (the pure, unit-tested
# spec) — this is the SQL path because a 14k-ISIN x 10y Python loop is too slow / can
# OOM the box (founder direction, Phase 4c pt2).
_CATEGORY_SERIES_SQL = """
WITH canonical AS (
    SELECT DISTINCT ON (COALESCE(f.fund_name_short, f.isin))
        f.isin,
        f.sebi_category AS category
    FROM mf.mf_funds f
    WHERE f.sebi_category IS NOT NULL AND f.sebi_category <> 'uncategorized'
    ORDER BY
        COALESCE(f.fund_name_short, f.isin),
        CASE
            WHEN f.plan_type = 'direct' AND f.option_type = 'growth' THEN 0
            WHEN f.option_type = 'growth' THEN 1
            ELSE 2
        END,
        f.isin
),
nav_ret AS (
    SELECT
        c.category,
        n.nav_date,
        n.nav / NULLIF(LAG(n.nav) OVER (PARTITION BY n.isin ORDER BY n.nav_date), 0) - 1
            AS daily_return
    FROM mf.mf_nav_history n
    JOIN canonical c ON c.isin = n.isin
    WHERE n.nav_date >= :lookback_start AND n.nav_date <= :end_date
),
daily_agg AS (
    SELECT
        category,
        nav_date AS series_date,
        percentile_cont(0.5) WITHIN GROUP (ORDER BY daily_return) AS median_daily_return,
        COUNT(*) AS fund_count
    FROM nav_ret
    WHERE daily_return IS NOT NULL
      -- Return-sanity hardening: exclude insane daily returns from the median input
      -- (and from fund_count) before they ever reach percentile_cont — see
      -- _CATEGORY_SERIES_MAX_ABS_DAILY_RETURN's docstring.
      AND daily_return > -1
      AND ABS(daily_return) <= :max_abs_daily_return
      AND nav_date >= :start_date
    GROUP BY category, nav_date
),
anchor AS (
    SELECT DISTINCT ON (category) category, index_value AS anchor_index
    FROM mf.mf_category_series
    WHERE series_date < :start_date
    ORDER BY category, series_date DESC
)
SELECT
    da.category,
    da.series_date,
    COALESCE(a.anchor_index, 100.0) * EXP(SUM(LN(1 + da.median_daily_return)) OVER (
        PARTITION BY da.category ORDER BY da.series_date
        ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
    )) AS index_value,
    da.median_daily_return,
    da.fund_count
FROM daily_agg da
LEFT JOIN anchor a ON a.category = da.category
ORDER BY da.category, da.series_date
"""


@celery_app.task(name=_CATEGORY_SERIES_TASK_NAME)
def category_series_refresh(start_date: str | None = None, end_date: str | None = None) -> str:
    """Nightly 00:00 IST (after nav_daily_fetch 23:30, before mf_metrics_refresh 00:15):
    materialize mf.mf_category_series — a per-category chained median-return index
    (base 100), Value-Research-style "category average" line for the fund chart
    (Phase 4c pt2). Computed purely from mf_nav_history — no new data source, no
    API/DOM exposure yet. Idempotent upsert on (category, series_date).

    Default range (no args) = the last _CATEGORY_SERIES_CATCHUP_DAYS days through
    yesterday — self-heals a missed nightly run. Pass start_date (and optionally
    end_date, both YYYY-MM-DD) to rebuild a longer window; the SAME query, just a wider
    date range — this is also the one-off historical backfill entry point (see the PR
    description for the exact command; never run against prod from this task's own
    schedule — a human/Opus runs the backfill manually per docs/infra-notes.md).
    """
    try:
        return asyncio.run(_category_series_pipeline(start_date, end_date))
    except Exception:  # noqa: BLE001
        logger.exception("category_series_refresh pipeline error")
        return "category_series_refresh: failed — see worker logs"


async def _category_series_pipeline(
    start_date: str | None = None, end_date: str | None = None
) -> str:
    from sqlalchemy import func
    from sqlalchemy import text as sa_text
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from dhanradar.db import TaskSessionLocal
    from dhanradar.models.mf import MfCategorySeries

    end = date.fromisoformat(end_date) if end_date else date.today() - timedelta(days=1)
    start = (
        date.fromisoformat(start_date)
        if start_date
        else end - timedelta(days=_CATEGORY_SERIES_CATCHUP_DAYS - 1)
    )
    lookback_start = start - timedelta(days=_CATEGORY_SERIES_LAG_LOOKBACK_DAYS)
    if start > end:
        return f"category_series_refresh: skipped — start_date {start} after end_date {end}"

    async with TaskSessionLocal() as db:
        result = await db.execute(
            sa_text(_CATEGORY_SERIES_SQL),
            {
                "lookback_start": lookback_start,
                "start_date": start,
                "end_date": end,
                "max_abs_daily_return": _CATEGORY_SERIES_MAX_ABS_DAILY_RETURN,
            },
        )
        rows = result.mappings().all()
        if not rows:
            return f"category_series_refresh: 0 rows ({start}..{end})"

        upserts = [
            {
                "category": r["category"],
                "series_date": r["series_date"],
                "index_value": r["index_value"],
                "median_daily_return": r["median_daily_return"],
                "fund_count": r["fund_count"],
            }
            for r in rows
        ]
        for i in range(0, len(upserts), _CATEGORY_SERIES_UPSERT_CHUNK):
            chunk = upserts[i : i + _CATEGORY_SERIES_UPSERT_CHUNK]
            stmt = (
                pg_insert(MfCategorySeries)
                .values(chunk)
                .on_conflict_do_update(
                    index_elements=["category", "series_date"],
                    set_={
                        "index_value": pg_insert(MfCategorySeries).excluded.index_value,
                        "median_daily_return": pg_insert(
                            MfCategorySeries
                        ).excluded.median_daily_return,
                        "fund_count": pg_insert(MfCategorySeries).excluded.fund_count,
                        "computed_at": func.now(),
                    },
                )
            )
            await db.execute(stmt)
        await db.commit()

    categories = len({r["category"] for r in rows})
    summary = (
        f"category_series_refresh: upserted {len(upserts)} rows across "
        f"{categories} categories ({start}..{end})"
    )
    logger.info(summary)
    return summary


# ---------------------------------------------------------------------------
# Benchmark map seed (Phase 4c pt3) — manual-only, NOT in beat. Seeds
# mf.mf_benchmark_map from the distinct mf_funds.benchmark_index strings already
# ingested (AMFI Fund-Performance disclosure, PR #544), so the honest-fallback rule
# (never guess) runs once instead of at chart-request time.
# ---------------------------------------------------------------------------


@celery_app.task(name="dhanradar.tasks.mf.benchmark_map_seed")
def benchmark_map_seed() -> str:
    """Manual-only (NOT in beat schedule) — seed mf.mf_benchmark_map from DISTINCT,
    non-null mf_funds.benchmark_index strings. Inserts a row ONLY for a confident
    dhanradar.mf.benchmark_map.candidate_index_key() match (mapped_by='auto-seed');
    every other string is left unmapped (honest-fallback rule — no fuzzy guessing).
    Idempotent (ON CONFLICT DO NOTHING on the PK, benchmark_name_raw) — safe to re-run
    after new AMFI strings arrive; never overwrites an existing (possibly manually
    curated) mapping row.
    """
    try:
        return asyncio.run(_benchmark_map_seed_pipeline())
    except Exception:  # noqa: BLE001
        logger.exception("benchmark_map_seed pipeline error")
        return "benchmark_map_seed: failed — see worker logs"


async def _benchmark_map_seed_pipeline() -> str:
    from sqlalchemy import distinct as sa_distinct
    from sqlalchemy import select as sa_select
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from dhanradar.db import TaskSessionLocal
    from dhanradar.mf.benchmark_map import candidate_index_key
    from dhanradar.models.mf import MfBenchmarkMap, MfFund

    async with TaskSessionLocal() as db:
        raw_names = (
            (
                await db.execute(
                    sa_select(sa_distinct(MfFund.benchmark_index)).where(
                        MfFund.benchmark_index.isnot(None)
                    )
                )
            )
            .scalars()
            .all()
        )
        seen = len(raw_names)

        to_insert = [
            {"benchmark_name_raw": raw, "index_key": key, "mapped_by": "auto-seed"}
            for raw in raw_names
            if raw is not None and (key := candidate_index_key(raw)) is not None
        ]
        if to_insert:
            stmt = (
                pg_insert(MfBenchmarkMap)
                .values(to_insert)
                .on_conflict_do_nothing(index_elements=["benchmark_name_raw"])
            )
            await db.execute(stmt)
            await db.commit()

    mapped = len(to_insert)
    unmapped = seen - mapped
    summary = (
        f"benchmark_map_seed: {seen} distinct benchmark strings seen, "
        f"{mapped} mapped, {unmapped} left unmapped"
    )
    logger.info(summary)
    return summary


# ---------------------------------------------------------------------------
# Benchmark TRI daily fetch (Phase 4c pt3) — daily Total Return Index for the 4
# canonical equity indices (niftyindices.com), materializing mf.mf_benchmark_tri.
# COMPLIANCE (ADR-0033, binding): tri_value is internal-compute only — see
# tests/unit/test_mf_benchmark_tri_compliance.py's grep tripwire. This section never
# writes mf_benchmark_daily (the existing DOM-serving Nifty 50 PRICE-index table).
# ---------------------------------------------------------------------------

_BENCHMARK_TRI_TASK_NAME = "dhanradar.tasks.mf.benchmark_tri_fetch"
_BENCHMARK_TRI_UPSERT_CHUNK = 2000
# niftyindices' own historical-data UI hard-caps a single request's date span at 1 year
# (client-side check in IISLComponet.js's TotalReturnindexHistoricalData()) — a longer
# backfill range is chunked into windows of at most this many days.
_BENCHMARK_TRI_MAX_WINDOW_DAYS = 365
# A real browser User-Agent verified working from a dev machine 2026-07-12; DhanRadar's
# honest identifying UA ("DhanRadar/1.0 (research; connect@dhanradar.com)", used
# elsewhere in this file) was tried first and TIMED OUT (silently dropped, no error
# response) against this specific endpoint — niftyindices' WAF/CDN appears to gate on a
# recognizable browser UA string here. No cookies/session priming or Origin/Referer
# header were needed (verified). KVM4 (prod) reachability is UNVERIFIED — NSE itself is
# geo-blocked from the box (docs/project-state/DATA_SOURCES.md) — so
# _fetch_niftyindices_tri_window is kept as ONE isolated function: if the box can't
# reach niftyindices directly, a response body fetched elsewhere can be replayed through
# _parse_niftyindices_tri_response + the same upsert path without touching this function.
_BENCHMARK_TRI_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_BENCHMARK_TRI_FETCH_URL = "https://niftyindices.com/BackPage/getTotalReturnIndexString"

# canonical index_key -> the exact "indexName" string niftyindices' endpoint expects
# (reverse-engineered 2026-07-12; verified live for all original 4 — see PR description
# for the captured probe output). Every dhanradar.mf.benchmark_map.CANONICAL_INDEX_KEYS
# entry MUST have one of these.
#
# Phase 4c pt5 (2026-07-12, PR — benchmark-curation-alpha): 5 new keys added after
# probing this SAME endpoint from a dev machine with every plausible "indexName" for the
# founder's top-30 unmapped-benchmark-string sweep. Verified LIVE (real HTTP 200 +
# non-empty TotalReturnsIndex rows) for all 5 below. Every debt/hybrid/arbitrage/gold
# candidate probed in the same sweep ("NIFTY LOW DURATION DEBT INDEX", "NIFTY LIQUID
# INDEX", "NIFTY CORPORATE BOND INDEX", "NIFTY BANKING & PSU DEBT INDEX", "NIFTY 50
# ARBITRAGE INDEX", "NIFTY EQUITY SAVINGS INDEX", "NIFTY50 HYBRID COMPOSITE DEBT 50:50
# INDEX", "NIFTY MONEY MARKET INDEX", "NIFTY ULTRA SHORT DURATION DEBT INDEX", "NIFTY
# MEDIUM DURATION DEBT INDEX", "NIFTY SHORT DURATION DEBT INDEX", "NIFTY 1D RATE",
# "GOLD" — with and without the "INDEX"/tier-suffix variants) returned an EMPTY body
# regardless of name spelling — this endpoint genuinely serves broad-equity TRI only,
# not fixed-income/hybrid/arbitrage/commodity indices. Those stay unmapped honestly
# (never became a canonical key); see the PR body for every probe's raw output.
_TRI_NIFTYINDICES_NAME: dict[str, str] = {
    "nifty50_tri": "NIFTY 50",
    "nifty_midcap150_tri": "NIFTY MIDCAP 150",
    "nifty_smallcap250_tri": "NIFTY SMALLCAP 250",
    "nifty500_tri": "NIFTY 500",
    "nifty100_tri": "NIFTY 100",
    "nifty_largemidcap250_tri": "NIFTY LARGEMIDCAP 250",
    "nifty_india_consumption_tri": "NIFTY INDIA CONSUMPTION",
    "nifty_financial_services_tri": "NIFTY FINANCIAL SERVICES",
    "nifty500_multicap_502525_tri": "NIFTY500 MULTICAP 50:25:25",
}


def _tri_date_windows(
    start: date, end: date, max_days: int = _BENCHMARK_TRI_MAX_WINDOW_DAYS
) -> list[tuple[date, date]]:
    """Split [start, end] into non-overlapping windows of at most max_days each."""
    windows: list[tuple[date, date]] = []
    cursor = start
    while cursor <= end:
        window_end = min(cursor + timedelta(days=max_days - 1), end)
        windows.append((cursor, window_end))
        cursor = window_end + timedelta(days=1)
    return windows


def _parse_niftyindices_tri_response(data: bytes, index_key: str) -> list[tuple[str, date, Any]]:
    """Pure parser: niftyindices' getTotalReturnIndexString JSON array response ->
    (index_key, tri_date, tri_value) rows. No DB/network access — golden-set testable
    against a real captured sample (tests/fixtures/niftyindices_tri_nifty50_sample.json).

    Response shape (verified live 2026-07-12): a JSON array of
    ``{"Index Name", "Date" ("05 Jun 2026"), "TotalReturnsIndex", "NTR_Value"}``. Uses
    TotalReturnsIndex (gross TRI, dividends reinvested — SEBI's mandated MF-benchmark
    convention) — NOT NTR_Value (a net-of-tax variant only present for 3 of the 4
    indices, "-" for the rest).
    """
    from decimal import Decimal

    rows = json.loads(data)
    out: list[tuple[str, date, Any]] = []
    for row in rows:
        tri_date = datetime.strptime(row["Date"], "%d %b %Y").date()
        tri_value = Decimal(str(row["TotalReturnsIndex"]).replace(",", ""))
        out.append((index_key, tri_date, tri_value))
    return out


async def _fetch_niftyindices_tri_window(
    client: httpx.AsyncClient, index_name: str, start: date, end: date
) -> bytes:
    """One HTTP POST to niftyindices' historical-TRI endpoint for one index, one
    <=1-year window. Reverse-engineered 2026-07-12 from
    https://niftyindices.com/reports/historical-data's
    liveindexsa.niftyindices.com/assets/js/IISLComponet.js,
    TotalReturnindexHistoricalData() (line ~1664) — the client builds a single-quoted
    pseudo-JSON string, wraps it in a real JSON envelope under the key "cinfo". See
    _BENCHMARK_TRI_USER_AGENT's docstring for the UA requirement.
    """
    cinfo = (
        "{'name':'"
        + index_name
        + "','startDate':'"
        + start.strftime("%d-%b-%Y")
        + "','endDate':'"
        + end.strftime("%d-%b-%Y")
        + "','indexName':'"
        + index_name
        + "'}"
    )
    resp = await client.post(
        _BENCHMARK_TRI_FETCH_URL,
        content=json.dumps({"cinfo": cinfo}),
        headers={
            "User-Agent": _BENCHMARK_TRI_USER_AGENT,
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json, text/javascript, */*; q=0.01",
        },
        timeout=20.0,
    )
    resp.raise_for_status()
    return resp.content


@celery_app.task(name=_BENCHMARK_TRI_TASK_NAME)
def benchmark_tri_fetch(
    start_date: str | None = None,
    end_date: str | None = None,
    index_keys: list[str] | None = None,
) -> str:
    """Nightly 23:45 IST — daily Total Return Index fetch for the 4 canonical equity
    indices into mf.mf_benchmark_tri (Phase 4c pt3). COMPLIANCE (ADR-0033): tri_value
    is internal-compute only, never surfaced client-facing.

    Default range (no args) = yesterday..today for all 4 CANONICAL_INDEX_KEYS — same
    self-heal shape as category_series_refresh. Pass start_date/end_date (YYYY-MM-DD)
    and optionally index_keys to backfill a longer history — chunked into
    <=_BENCHMARK_TRI_MAX_WINDOW_DAYS-day windows automatically. One failing index
    (network error, HTTP error, malformed response) is logged and skipped — it does
    NOT abort the other indices' fetch+upsert.
    """
    try:
        return asyncio.run(_benchmark_tri_pipeline(start_date, end_date, index_keys))
    except Exception:  # noqa: BLE001
        logger.exception("benchmark_tri_fetch pipeline error")
        return "benchmark_tri_fetch: failed — see worker logs"


async def _benchmark_tri_pipeline(
    start_date: str | None,
    end_date: str | None,
    index_keys: list[str] | None,
) -> str:
    from sqlalchemy import func as sa_func
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from dhanradar.db import TaskSessionLocal
    from dhanradar.mf.benchmark_map import CANONICAL_INDEX_KEYS
    from dhanradar.models.mf import MfBenchmarkTri

    end = date.fromisoformat(end_date) if end_date else date.today()
    start = date.fromisoformat(start_date) if start_date else end - timedelta(days=1)
    keys = index_keys or list(CANONICAL_INDEX_KEYS)
    if start > end:
        return f"benchmark_tri_fetch: skipped — start_date {start} after end_date {end}"

    total_rows = 0
    failed_keys: list[str] = []
    async with httpx.AsyncClient(timeout=30.0) as client:
        for key in keys:
            index_name = _TRI_NIFTYINDICES_NAME.get(key)
            if index_name is None:
                logger.warning("benchmark_tri_fetch: unknown index_key %s, skipping", key)
                failed_keys.append(key)
                continue
            try:
                key_rows = 0
                for w_start, w_end in _tri_date_windows(start, end):
                    raw = await _fetch_niftyindices_tri_window(client, index_name, w_start, w_end)
                    parsed = _parse_niftyindices_tri_response(raw, key)
                    if not parsed:
                        continue
                    upserts = [
                        {"index_key": k, "tri_date": d, "tri_value": v, "source": "niftyindices"}
                        for k, d, v in parsed
                    ]
                    async with TaskSessionLocal() as db:
                        for i in range(0, len(upserts), _BENCHMARK_TRI_UPSERT_CHUNK):
                            chunk = upserts[i : i + _BENCHMARK_TRI_UPSERT_CHUNK]
                            stmt = (
                                pg_insert(MfBenchmarkTri)
                                .values(chunk)
                                .on_conflict_do_update(
                                    index_elements=["index_key", "tri_date"],
                                    set_={
                                        "tri_value": pg_insert(MfBenchmarkTri).excluded.tri_value,
                                        "source": pg_insert(MfBenchmarkTri).excluded.source,
                                        "ingested_at": sa_func.now(),
                                    },
                                )
                            )
                            await db.execute(stmt)
                        await db.commit()
                    key_rows += len(parsed)
                total_rows += key_rows
            except Exception as exc:  # noqa: BLE001 — one index must not kill the rest
                logger.warning("benchmark_tri_fetch: index %s failed: %s", key, exc)
                failed_keys.append(key)

    ok_count = len(keys) - len(failed_keys)
    summary = (
        f"benchmark_tri_fetch: {total_rows} rows across {ok_count}/{len(keys)} indices "
        f"({start}..{end})"
    )
    if failed_keys:
        summary += f"; failed={failed_keys}"
    logger.info(summary)
    return summary


# ---------------------------------------------------------------------------
# Phase 2 batch metrics (docs/features/leaderboard-data-backend.md §8) — SIP
# XIRR, drawdown-recovery days. PURE / DB-independent functions computed
# inside _metrics_refresh_pipeline's existing per-fund loop from the NAV
# series already loaded there (`series.get(isin, [])`, ascending
# [(date, nav), ...]) — no new query, same convention as the leaderboard
# builders above. (The since-launch multiple lives near
# _build_leaderboard_wealth_creator below — it needs the FULL mf_nav_history
# span, not this pipeline's ~5.2y-capped series.)
# ---------------------------------------------------------------------------

_SIP_INSTALLMENT = 10_000.0  # arbitrary; cancels out of the XIRR rate


def _recovery_days(points: list[tuple[date, float]]) -> int | None:
    """Days to recover from the fund's WORST drawdown episode — the identical
    episode `max_drawdown_pct` (extended_horizon_stats -> _max_drawdown_pct)
    describes, since both run the same running-peak scan over the same
    `_sorted_unique`-deduped series. Thin wrapper, not a reimplementation:
    delegates to `dhanradar.mf.risk.drawdown_series`, the exact function
    `fund_read.get_fund_analytics` (the read path) already calls — so batch
    and read-path recovery-days can never drift apart. Per that function's own
    semantics, the count is calendar days from the PEAK preceding the worst
    fall (not the trough) to the first later date the NAV closes at/above that
    peak; None if the fund hasn't recovered by its latest NAV point.
    """
    _, _, recovery = drawdown_series(points)
    return recovery


def _sip_xirr(points: list[tuple[date, float]], months: int) -> float | None:
    """Simulate a fixed ₹10,000 monthly SIP over the trailing `months` calendar
    months — anchored on the SERIES' OWN latest NAV date (not today), the same
    "anchor on the latest point" convention every other window in this
    pipeline uses — and return its XIRR as a percent.

    One purchase per calendar month, on the FIRST NAV date available that
    month (a real SIP order date, not a fixed day-of-month); units accumulate
    across installments. The final cash flow is a same-day full redemption:
    total units x the latest NAV. Reuses `dhanradar.mf.snapshot.xirr` (its
    CashFlow convention: investments negative, redemption positive) rather
    than reimplementing IRR.

    Returns None when:
      - the loaded history doesn't stretch back far enough to cover the full
        window (earliest NAV point more than 15 days after the window's
        calendar start — a partial first month would silently understate the
        SIP), or
      - any one of the `months` trailing calendar months has no NAV point at
        all (a gap the fund can't be blamed for, but the XIRR would be, so
        it's excluded rather than approximated).
    """
    pts = sorted(points)
    if len(pts) < 2:
        return None
    latest_date, latest_nav = pts[-1]

    year, month = latest_date.year, latest_date.month
    month_starts: list[date] = []
    for i in range(months - 1, -1, -1):
        m = month - i
        y = year
        while m < 1:
            m += 12
            y -= 1
        month_starts.append(date(y, m, 1))

    if (pts[0][0] - month_starts[0]).days > 15:
        return None  # partial first month — history doesn't cover the full window

    def _month_end_exclusive(d: date) -> date:
        return date(d.year + 1, 1, 1) if d.month == 12 else date(d.year, d.month + 1, 1)

    cashflows: list[CashFlow] = []
    total_units = 0.0
    pos = 0
    for m_start in month_starts:
        m_end = _month_end_exclusive(m_start)
        while pos < len(pts) and pts[pos][0] < m_start:
            pos += 1
        if pos >= len(pts) or pts[pos][0] >= m_end:
            return None  # this calendar month has no NAV point at all
        purchase_date, purchase_nav = pts[pos]
        if purchase_nav <= 0:
            return None
        total_units += _SIP_INSTALLMENT / purchase_nav
        cashflows.append(CashFlow(when=purchase_date, amount=-_SIP_INSTALLMENT))

    cashflows.append(CashFlow(when=latest_date, amount=total_units * latest_nav))
    return xirr(cashflows)


@celery_app.task(name="dhanradar.tasks.mf.mf_metrics_refresh")
def mf_metrics_refresh() -> str:
    """Nightly precompute of per-fund long-horizon stats into mf_fund_metrics.

    Runs after nav_daily_fetch so metrics reflect the day's fresh NAV.
    The cohort builder reads these rows instead of loading peer NAV series
    into worker memory (B63 memory cap).  Wired to the beat schedule.
    """
    try:
        return asyncio.run(_metrics_refresh_pipeline())
    except Exception:  # noqa: BLE001
        logger.exception("mf_metrics_refresh pipeline error")
        return "mf_metrics_refresh: failed — see worker logs"


async def _metrics_refresh_pipeline() -> str:
    from collections import defaultdict

    from sqlalchemy import func, select
    from sqlalchemy.dialects.postgresql import insert

    from dhanradar.config import settings as _s
    from dhanradar.db import TaskSessionLocal
    from dhanradar.mf.benchmark_alpha import alpha_1y_tri_pct as _compute_alpha_1y_tri_pct
    from dhanradar.mf.risk import (
        benchmark_relative_stats,
        calendar_year_returns,
        percentile,
        resolve_risk_free_rate,
        risk_adjusted_stats,
        rolling_3y_returns,
    )
    from dhanradar.mf.signals import extended_horizon_stats
    from dhanradar.models.mf import (
        MfBenchmarkDaily,
        MfBenchmarkMap,
        MfBenchmarkTri,
        MfCategoryStats,
        MfFund,
        MfFundMetrics,
        MfMacroIndicator,
        MfNavHistory,
    )

    today = date.today()
    run_id = str(uuid4())

    # Resolve the Sharpe/Sortino risk-free rate ONCE per run (tbill enrichment).
    # RBI DBIE is fragile (undocumented SPA, can silently zero-fill/stale) —
    # resolve_risk_free_rate() fails CLOSED to the existing placeholder unless
    # the latest ingested 91-day T-bill yield is fresh and sane.
    async with TaskSessionLocal() as db:
        tbill_row = (
            await db.execute(
                select(MfMacroIndicator.indicator_value, MfMacroIndicator.as_of_date)
                .where(MfMacroIndicator.indicator_key == "tbill_91d_yield_pct")
                .order_by(MfMacroIndicator.as_of_date.desc())
                .limit(1)
            )
        ).first()
    tbill_value, tbill_as_of = tbill_row if tbill_row else (None, None)

    rf_resolution = resolve_risk_free_rate(
        tbill_value_pct=float(tbill_value) if tbill_value is not None else None,
        tbill_as_of=tbill_as_of,
        today=today,
        placeholder_annual=_s.RISK_FREE_RATE_ANNUAL,
    )
    risk_free_annual = rf_resolution.rate_annual
    if rf_resolution.source == "placeholder":
        _slog.warning(
            "mf_metrics_refresh.risk_free_rate_fallback",
            reason=rf_resolution.rejected_reason,
            placeholder_annual=_s.RISK_FREE_RATE_ANNUAL,
        )
    else:
        logger.info(
            "mf_metrics_refresh: risk-free rate source=tbill@%s rate_annual=%.4f",
            rf_resolution.as_of_date,
            risk_free_annual,
        )

    async with TaskSessionLocal() as db:
        # Load all ISINs that have any NAV data.
        isin_rows = (await db.execute(select(MfNavHistory.isin).distinct())).all()
        all_isins = [r[0] for r in isin_rows]

    logger.info("mf_metrics_refresh: %d ISINs to process", len(all_isins))

    # TRI-based alpha (Phase 4c pt5) — global load, NOT per-chunk: mf_benchmark_map
    # (a few hundred rows) and the handful of canonical mf_benchmark_tri series are tiny
    # compared to a NAV chunk, so loading them once up front avoids re-querying twice
    # per chunk iteration. benchmark_map_by_raw covers ANY fund with a mapped benchmark
    # (not just index funds, unlike the price-index bench_series_cache built per chunk
    # below).
    tri_cutoff = today - timedelta(days=_METRICS_TRI_LOOKBACK_DAYS)
    async with TaskSessionLocal() as db:
        map_rows = (
            await db.execute(select(MfBenchmarkMap.benchmark_name_raw, MfBenchmarkMap.index_key))
        ).all()
        benchmark_map_by_raw: dict[str, str] = {r.benchmark_name_raw: r.index_key for r in map_rows}

        tri_rows = (
            await db.execute(
                select(MfBenchmarkTri.index_key, MfBenchmarkTri.tri_date, MfBenchmarkTri.tri_value)
                .where(MfBenchmarkTri.tri_date >= tri_cutoff)
                .order_by(MfBenchmarkTri.index_key, MfBenchmarkTri.tri_date)
            )
        ).all()
    tri_series_by_key: dict[str, list[tuple[date, float]]] = {}
    for index_key, tri_date, tri_value in tri_rows:
        tri_series_by_key.setdefault(index_key, []).append((tri_date, float(tri_value)))

    n_processed = 0
    # Per-fund calendar-year returns, accumulated across chunks for the category-stats
    # step below (W2 §10.5) — a small {year: pct} dict per ISIN, not the NAV series
    # itself, so this stays well within the B63 memory cap even at full fund count.
    cy_returns_by_isin: dict[str, dict[int, float]] = {}
    for start in range(0, len(all_isins), _METRICS_REFRESH_CHUNK):
        chunk = all_isins[start : start + _METRICS_REFRESH_CHUNK]
        if not chunk:
            continue

        async with TaskSessionLocal() as db:
            # Load long NAV series for this chunk (5Y window for extended metrics).
            series, _ = await _load_nav_series(db, chunk, lookback_days=_METRICS_LOOKBACK_DAYS)

            # Block 0.7 — benchmark_index map for this chunk (index funds only;
            # every other fund's benchmark_index is NULL, so this dict only ever
            # has entries for a subset of `chunk`). One extra read-only query per
            # chunk, scoped to the ISINs already loaded above.
            bm_rows = (
                await db.execute(
                    select(MfFund.isin, MfFund.benchmark_index).where(
                        MfFund.isin.in_(chunk), MfFund.benchmark_index.isnot(None)
                    )
                )
            ).all()
            benchmark_by_isin: dict[str, str] = {r.isin: r.benchmark_index for r in bm_rows}

            # Fetch each DISTINCT benchmark's daily-close series ONCE per chunk
            # (multiple index funds commonly share the same benchmark) — same
            # query shape as mf/router.py's _benchmark_returns (PR #483/block 0.4,
            # read-only reuse, no edits to that function/table).
            bench_series_cache: dict[str, list[tuple[date, float]]] = {}
            for registry_key in set(benchmark_by_isin.values()):
                spec = BENCHMARK_REGISTRY.get(registry_key)
                if spec is None:
                    # Registry drift guard — a stale benchmark_index value that no
                    # longer resolves to a registry entry; skip, don't crash the chunk.
                    continue
                bench_rows = (
                    await db.execute(
                        select(MfBenchmarkDaily.close_date, MfBenchmarkDaily.close_value)
                        .where(MfBenchmarkDaily.benchmark == spec.storage_key)
                        .order_by(MfBenchmarkDaily.close_date.asc())
                    )
                ).all()
                bench_series_cache[registry_key] = [
                    (r.close_date, float(r.close_value)) for r in bench_rows
                ]

            upsert_dicts: list[dict] = []
            for isin in chunk:
                # as_of is currently window-irrelevant (long_horizon_stats anchors
                # windows on the latest NAV point, not as_of). Stored for
                # forward-compatibility only. If as_of is ever wired to anchor
                # windows, the refresh must store per-fund as_of and the cohort
                # builder must filter by it to stay equivalent with the live path.
                r3m, r6m, r1, r3, r5, dd = extended_horizon_stats(series.get(isin, []))

                # Risk-adjusted metrics (Sharpe, Sortino, vol, rolling 1Y).
                rs = risk_adjusted_stats(
                    series.get(isin, []),
                    risk_free_annual=risk_free_annual,
                )
                # Rolling 3Y (migration 0065, W2 §10.5) — same algorithm as rolling
                # 1Y above, longer window; independent of risk_adjusted_stats/RiskStats
                # (which stays fund-NAV 1Y-only; also reused by the portfolio M2.3 path).
                r3y_avg, r3y_min, r3y_max, r3y_pct_pos = rolling_3y_returns(series.get(isin, []))

                # Phase 2 batch metrics (migration 0081, leaderboard-data-backend.md
                # §8) — SIP XIRR (3Y/5Y), drawdown-recovery days; both pure, from
                # the SAME series already loaded above.
                sip_xirr_3y = _sip_xirr(series.get(isin, []), months=36)
                sip_xirr_5y = _sip_xirr(series.get(isin, []), months=60)
                recovery_days = _recovery_days(series.get(isin, []))

                # Benchmark-relative stats (alpha/beta/tracking error, Block 0.7) —
                # only for index funds with a registry-valid mapped benchmark_index
                # (bench_series_cache is empty for every other fund); everyone else
                # gets all-None here, never a fabricated/guessed comparison.
                bkey = benchmark_by_isin.get(isin)
                bench_points = bench_series_cache.get(bkey) if bkey else None
                if bench_points:
                    brs = benchmark_relative_stats(
                        series.get(isin, []),
                        bench_points,
                        risk_free_annual=risk_free_annual,
                    )
                    alpha_1y, beta_1y, te_pct = brs.alpha_1y, brs.beta_1y, brs.tracking_error_pct
                else:
                    alpha_1y = beta_1y = te_pct = None

                # TRI-based alpha (Phase 4c pt5) — the fund's OWN 1Y NAV return minus
                # its OWN mapped benchmark's 1Y TRI return, for ANY fund whose
                # benchmark_index resolves via mf_benchmark_map (not just index funds
                # like alpha_1y above). Anchored on this fund's own latest NAV date, so
                # the window matches r1 exactly. All-None when unmapped, or the mapped
                # index has too little TRI history — never fabricated.
                tri_index_key = benchmark_map_by_raw.get(bkey) if bkey else None
                tri_points_for_fund = (
                    tri_series_by_key.get(tri_index_key) if tri_index_key else None
                )
                fund_points = series.get(isin, [])
                alpha_tri: float | None = None
                if tri_points_for_fund and fund_points:
                    alpha_tri = _compute_alpha_1y_tri_pct(
                        r1, tri_points_for_fund, fund_points[-1][0]
                    )
                benchmark_key_1y = tri_index_key if alpha_tri is not None else None

                # ponytail: _METRICS_LOOKBACK_DAYS (1900d, ~5.2y) can fall a little short
                # of the ~6y span calendar_year_returns wants for a full 5-year strip —
                # the oldest year(s) just come back missing, same honest-partial-data
                # pattern as every other window here. Extend _METRICS_LOOKBACK_DAYS if a
                # deeper calendar-year history is ever needed.
                cy_returns_by_isin[isin] = calendar_year_returns(series.get(isin, []), as_of=today)

                upsert_dicts.append(
                    {
                        "isin": isin,
                        "return_3m_pct": r3m,
                        "return_6m_pct": r6m,
                        "return_1y_pct": r1,
                        "return_3y_pct": r3,
                        "return_5y_pct": r5,
                        "max_drawdown_pct": dd,
                        "nav_points": len(series.get(isin, [])),
                        "as_of_date": today,
                        "source_run_id": run_id,
                        # Risk-adjusted metrics (migration 0042).
                        "sharpe_ratio": rs.sharpe_ratio,
                        "sortino_ratio": rs.sortino_ratio,
                        "volatility_pct": rs.volatility_pct,
                        "rolling_1y_avg_pct": rs.rolling_1y_avg_pct,
                        "rolling_1y_min_pct": rs.rolling_1y_min_pct,
                        "rolling_1y_max_pct": rs.rolling_1y_max_pct,
                        "rolling_1y_pct_positive": rs.rolling_1y_pct_positive,
                        # Rolling 3Y stats (migration 0065).
                        "rolling_3y_avg_pct": r3y_avg,
                        "rolling_3y_min_pct": r3y_min,
                        "rolling_3y_max_pct": r3y_max,
                        "rolling_3y_pct_positive": r3y_pct_pos,
                        # Benchmark-relative stats (migration 0071, Block 0.7).
                        "alpha_1y": alpha_1y,
                        "beta_1y": beta_1y,
                        "tracking_error_pct": te_pct,
                        # TRI-based alpha (migration 0077, Phase 4c pt5).
                        "alpha_1y_tri_pct": alpha_tri,
                        "benchmark_key_1y": benchmark_key_1y,
                        # Phase 2 batch metrics (migration 0081).
                        "sip_xirr_3y_pct": sip_xirr_3y,
                        "sip_xirr_5y_pct": sip_xirr_5y,
                        "recovery_days": recovery_days,
                    }
                )

            # Bulk upsert in sub-chunks to bound statement size.
            for i in range(0, len(upsert_dicts), _UPSERT_CHUNK):
                sub = upsert_dicts[i : i + _UPSERT_CHUNK]
                if not sub:
                    continue
                stmt = (
                    insert(MfFundMetrics)
                    .values(sub)
                    .on_conflict_do_update(
                        index_elements=["isin"],
                        set_={
                            "return_3m_pct": insert(MfFundMetrics).excluded.return_3m_pct,
                            "return_6m_pct": insert(MfFundMetrics).excluded.return_6m_pct,
                            "return_1y_pct": insert(MfFundMetrics).excluded.return_1y_pct,
                            "return_3y_pct": insert(MfFundMetrics).excluded.return_3y_pct,
                            "return_5y_pct": insert(MfFundMetrics).excluded.return_5y_pct,
                            "max_drawdown_pct": insert(MfFundMetrics).excluded.max_drawdown_pct,
                            "nav_points": insert(MfFundMetrics).excluded.nav_points,
                            "as_of_date": insert(MfFundMetrics).excluded.as_of_date,
                            "source_run_id": insert(MfFundMetrics).excluded.source_run_id,
                            "computed_at": func.now(),
                            # Risk-adjusted metrics (migration 0042).
                            "sharpe_ratio": insert(MfFundMetrics).excluded.sharpe_ratio,
                            "sortino_ratio": insert(MfFundMetrics).excluded.sortino_ratio,
                            "volatility_pct": insert(MfFundMetrics).excluded.volatility_pct,
                            "rolling_1y_avg_pct": insert(MfFundMetrics).excluded.rolling_1y_avg_pct,
                            "rolling_1y_min_pct": insert(MfFundMetrics).excluded.rolling_1y_min_pct,
                            "rolling_1y_max_pct": insert(MfFundMetrics).excluded.rolling_1y_max_pct,
                            "rolling_1y_pct_positive": insert(
                                MfFundMetrics
                            ).excluded.rolling_1y_pct_positive,
                            # Rolling 3Y stats (migration 0065).
                            "rolling_3y_avg_pct": insert(MfFundMetrics).excluded.rolling_3y_avg_pct,
                            "rolling_3y_min_pct": insert(MfFundMetrics).excluded.rolling_3y_min_pct,
                            "rolling_3y_max_pct": insert(MfFundMetrics).excluded.rolling_3y_max_pct,
                            "rolling_3y_pct_positive": insert(
                                MfFundMetrics
                            ).excluded.rolling_3y_pct_positive,
                            # Benchmark-relative stats (migration 0071, Block 0.7).
                            "alpha_1y": insert(MfFundMetrics).excluded.alpha_1y,
                            "beta_1y": insert(MfFundMetrics).excluded.beta_1y,
                            "tracking_error_pct": insert(MfFundMetrics).excluded.tracking_error_pct,
                            # TRI-based alpha (migration 0077, Phase 4c pt5).
                            "alpha_1y_tri_pct": insert(MfFundMetrics).excluded.alpha_1y_tri_pct,
                            "benchmark_key_1y": insert(MfFundMetrics).excluded.benchmark_key_1y,
                            # Phase 2 batch metrics (migration 0081).
                            "sip_xirr_3y_pct": insert(MfFundMetrics).excluded.sip_xirr_3y_pct,
                            "sip_xirr_5y_pct": insert(MfFundMetrics).excluded.sip_xirr_5y_pct,
                            "recovery_days": insert(MfFundMetrics).excluded.recovery_days,
                        },
                    )
                )
                await db.execute(stmt)
            await db.commit()
            n_processed += len(chunk)

    # ------------------------------------------------------------------
    # Category-stats step: p25/p50/p75/p90 per (sebi_category, metric_key)
    # for return_1y_pct, return_3y_pct, max_drawdown_pct.
    # ------------------------------------------------------------------
    _CATEGORY_METRIC_KEYS = ("return_1y_pct", "return_3y_pct", "max_drawdown_pct")

    async with TaskSessionLocal() as db:
        rows = (
            await db.execute(
                select(
                    MfFund.isin,
                    MfFund.fund_name_short,
                    MfFund.plan_type,
                    MfFund.option_type,
                    MfFund.sebi_category,
                    MfFundMetrics.return_1y_pct,
                    MfFundMetrics.return_3y_pct,
                    MfFundMetrics.max_drawdown_pct,
                )
                .join(MfFundMetrics, MfFund.isin == MfFundMetrics.isin)
                .where(MfFund.sebi_category.isnot(None))
            )
        ).all()

    # ONE contribution per SCHEME (Batch C, audit 2026-08-22): canonical variant
    # (Direct+Growth > Growth > lowest ISIN, mirroring category_series.py) — blending
    # plan variants skewed category medians vs the Direct funds users actually see.
    from dhanradar.mf.compare_read import variant_rank

    best_by_scheme: dict[str, tuple[tuple[int, int, str], object]] = {}
    for row in rows:
        key = row.fund_name_short or row.isin
        rank = variant_rank(row.plan_type, row.option_type, row.isin)
        cur = best_by_scheme.get(key)
        if cur is None or rank < cur[0]:
            best_by_scheme[key] = (rank, row)
    rows = [r for _, r in best_by_scheme.values()]

    # Group per-metric values by category.
    # Structure: {category: {metric_key: [values]}}
    by_cat_metric: dict[str, dict[str, list[float | None]]] = defaultdict(
        lambda: {k: [] for k in _CATEGORY_METRIC_KEYS}
    )
    # Per-calendar-year cohort (W2 §10.5 consistency strip): {category: {year: [values]}}.
    # metric_key is written as f"return_cy_{year}" below — the composite PK
    # (sebi_category, metric_key, as_of) already supports an arbitrary key, no
    # migration needed.
    by_cat_cy: dict[str, dict[int, list[float]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        cat = row.sebi_category
        by_cat_metric[cat]["return_1y_pct"].append(row.return_1y_pct)
        by_cat_metric[cat]["return_3y_pct"].append(row.return_3y_pct)
        by_cat_metric[cat]["max_drawdown_pct"].append(row.max_drawdown_pct)
        for year, ret in cy_returns_by_isin.get(row.isin, {}).items():
            by_cat_cy[cat][year].append(ret)

    cat_stat_upserts: list[dict] = []
    for cat, metric_map in by_cat_metric.items():
        for metric_key, values in metric_map.items():
            valid = sorted(v for v in values if v is not None)
            if len(valid) < _MIN_CATEGORY_FUNDS:
                # Too few funds — skip; noisy percentiles are worse than None.
                continue
            cat_stat_upserts.append(
                {
                    "sebi_category": cat,
                    "metric_key": metric_key,
                    "p25": percentile(valid, 25.0),
                    "p50": percentile(valid, 50.0),
                    "p75": percentile(valid, 75.0),
                    "p90": percentile(valid, 90.0),
                    "as_of": today,
                }
            )
    for cat, year_map in by_cat_cy.items():
        for year, cy_values in year_map.items():
            valid_cy = sorted(cy_values)
            if len(valid_cy) < _MIN_CATEGORY_FUNDS:
                continue
            cat_stat_upserts.append(
                {
                    "sebi_category": cat,
                    "metric_key": f"return_cy_{year}",
                    "p25": percentile(valid_cy, 25.0),
                    "p50": percentile(valid_cy, 50.0),
                    "p75": percentile(valid_cy, 75.0),
                    "p90": percentile(valid_cy, 90.0),
                    "as_of": today,
                }
            )

    n_cat_stats = 0
    if cat_stat_upserts:
        async with TaskSessionLocal() as db:
            for i in range(0, len(cat_stat_upserts), _UPSERT_CHUNK):
                chunk_cs = cat_stat_upserts[i : i + _UPSERT_CHUNK]
                if not chunk_cs:
                    continue
                stmt_cs = (
                    insert(MfCategoryStats)
                    .values(chunk_cs)
                    .on_conflict_do_update(
                        index_elements=["sebi_category", "metric_key", "as_of"],
                        set_={
                            "p25": insert(MfCategoryStats).excluded.p25,
                            "p50": insert(MfCategoryStats).excluded.p50,
                            "p75": insert(MfCategoryStats).excluded.p75,
                            "p90": insert(MfCategoryStats).excluded.p90,
                            "computed_at": func.now(),
                        },
                    )
                )
                await db.execute(stmt_cs)
            await db.commit()
            n_cat_stats = len(cat_stat_upserts)

    summary = (
        f"mf_metrics_refresh: {n_processed} funds, {n_cat_stats} category-stat rows, "
        f"rf_source={rf_resolution.source}"
    )
    logger.info(summary)
    return summary


@celery_app.task(name="dhanradar.tasks.mf.compute_market_ranks")
def compute_market_ranks() -> str:
    """Market-wide per-category rank computation.

    Runs nightly at 01:00 IST after mf_metrics_refresh (00:15). Reads precomputed
    mf_fund_metrics stats, builds per-sebi_category benchmarks, scores each fund
    category-relatively (no user context), and upserts ordinal ranks into
    mf_fund_ranks. unified_score is used ONLY internally for ordering — it is never
    written to mf_fund_ranks (non-neg #2). Idempotent: re-running on the same day
    upserts, never duplicates.

    W2 (§10.1, migration 0064): also persists confidence_band + confidence_factors +
    contributing/contradicting signals from the SAME `score_fund()` call — this was
    already being computed here and discarded; now every browsed (not just held)
    fund gets a band + signals. insufficient_data funds get a null band/factors
    (signals may still carry the honest reason) — never a fabricated read.
    """
    try:
        return asyncio.run(_compute_market_ranks_pipeline())
    except Exception:  # noqa: BLE001
        logger.exception("compute_market_ranks pipeline error")
        return "compute_market_ranks: failed — see worker logs"


async def _compute_market_ranks_pipeline() -> str:
    from collections import defaultdict

    from sqlalchemy import func, select
    from sqlalchemy.dialects.postgresql import insert

    from dhanradar.db import TaskSessionLocal
    from dhanradar.mf.cohort import build_benchmark, compare_to_cohort
    from dhanradar.mf.scoring_bridge import score_fund
    from dhanradar.mf.signals import compute_fund_signals
    from dhanradar.models.mf import MfFund, MfFundMetrics, MfFundRanks
    from dhanradar.scoring.engine import RatingEngine
    from dhanradar.scoring.engine.schemas import VerbLabel

    today = date.today()

    # Load all funds with a valid sebi_category + precomputed metrics in one query.
    async with TaskSessionLocal() as db:
        rows = (
            await db.execute(
                select(
                    MfFund.isin,
                    MfFund.sebi_category,
                    MfFundMetrics.return_1y_pct,
                    MfFundMetrics.return_3y_pct,
                    MfFundMetrics.max_drawdown_pct,
                )
                .join(MfFundMetrics, MfFund.isin == MfFundMetrics.isin)
                .where(MfFund.sebi_category.isnot(None))
            )
        ).all()

    if not rows:
        logger.warning(
            "compute_market_ranks: mf_fund_metrics has no rows with sebi_category "
            "— run mf_metrics_refresh first; skipping"
        )
        return "compute_market_ranks: skipped (mf_fund_metrics empty or no categorised funds)"

    # Group by sebi_category.
    by_cat: dict[str, list] = defaultdict(list)
    for row in rows:
        by_cat[row.sebi_category].append(row)

    rengine = RatingEngine()
    all_upserts: list[dict] = []

    for cat, cat_rows in by_cat.items():
        # Build the category benchmark from precomputed long-horizon stats (no NAV loads).
        stats_list = [(r.return_1y_pct, r.return_3y_pct, r.max_drawdown_pct) for r in cat_rows]
        benchmark = build_benchmark(cat, stats_list)

        # Score each fund on its OWN 400-day NAV window (same loader + default
        # window as the CAS report path) + the category-relative context.
        # RCA 2026-07-05: this used to pass an empty NAV list, which tripped
        # compute_fund_signals' _MIN_POINTS guard BEFORE category_relative was
        # applied — every market label degraded to insufficient_data since
        # 2026-06-15. NAV is loaded per _RANKS_NAV_CHUNK batch and discarded
        # after scoring, so peak memory stays one batch (B63 discipline).
        scored: list[tuple[str, int, str, str | None, dict | None, list, list]] = []
        for start in range(0, len(cat_rows), _RANKS_NAV_CHUNK):
            batch = cat_rows[start : start + _RANKS_NAV_CHUNK]
            async with TaskSessionLocal() as db:
                nav_series, _ = await _load_nav_series(db, [r.isin for r in batch])
            for r in batch:
                fund_stats = (r.return_1y_pct, r.return_3y_pct, r.max_drawdown_pct)
                cat_rel = compare_to_cohort(fund_stats, benchmark)
                signals = compute_fund_signals(
                    r.isin, nav_series.get(r.isin, []), category_relative=cat_rel
                )
                result = await score_fund(rengine, signals)
                # W2 (§10.1): persist the SAME result the label already came from —
                # never re-derive. insufficient_data has no rateable band/factors
                # (non-neg #4 fail-safe); signals may still carry the honest reason.
                refused = result.verb_label == VerbLabel.insufficient_data
                scored.append(
                    (
                        r.isin,
                        result.unified_score or 0,
                        result.verb_label.value,
                        None if refused else result.confidence_band.value,
                        None if refused else dict(result.confidence_factors),
                        list(result.contributing_signals),
                        list(result.contradicting_signals),
                    )
                )

        # Sort: highest unified_score first; isin alphabetically as deterministic tiebreaker.
        scored.sort(key=lambda x: (-x[1], x[0]))
        total = len(scored)
        for rank, (
            isin,
            _score,
            verb_label,
            band,
            factors,
            contributing,
            contradicting,
        ) in enumerate(scored, start=1):
            all_upserts.append(
                {
                    "isin": isin,
                    "sebi_category": cat,
                    "rank": rank,
                    "total_in_cat": total,
                    "verb_label": verb_label,
                    "confidence_band": band,
                    "confidence_factors": factors,
                    "contributing_signals": contributing,
                    "contradicting_signals": contradicting,
                    "as_of_date": today,
                }
            )

    # Bulk upsert — idempotent on (isin, as_of_date) PK.
    async with TaskSessionLocal() as db:
        for i in range(0, len(all_upserts), _UPSERT_CHUNK):
            chunk = all_upserts[i : i + _UPSERT_CHUNK]
            if not chunk:
                continue
            stmt = (
                insert(MfFundRanks)
                .values(chunk)
                .on_conflict_do_update(
                    index_elements=["isin", "as_of_date"],
                    set_={
                        "sebi_category": insert(MfFundRanks).excluded.sebi_category,
                        "rank": insert(MfFundRanks).excluded.rank,
                        "total_in_cat": insert(MfFundRanks).excluded.total_in_cat,
                        "verb_label": insert(MfFundRanks).excluded.verb_label,
                        "confidence_band": insert(MfFundRanks).excluded.confidence_band,
                        "confidence_factors": insert(MfFundRanks).excluded.confidence_factors,
                        "contributing_signals": insert(MfFundRanks).excluded.contributing_signals,
                        "contradicting_signals": insert(MfFundRanks).excluded.contradicting_signals,
                        "computed_at": func.now(),
                    },
                )
            )
            await db.execute(stmt)
        await db.commit()

    summary = f"compute_market_ranks: {len(all_upserts)} ranks across {len(by_cat)} categories"
    logger.info(summary)
    return summary


@celery_app.task(name="dhanradar.tasks.mf.fund_events_refresh")
def fund_events_refresh() -> str:
    """What-Changed diff engine (FUND_DETAIL_DATA_ARCHITECTURE_PLAN.md §10.6, §17 W2).

    Runs nightly at 01:15 IST, after compute_market_ranks (01:00). Diffs the two latest
    `mf_fund_ranks.as_of_date` rows (rank_change), the last two `expense_ratio_history`
    rows per isin (ter_change), and the two latest `mf_fund_constituents.as_of_month`
    snapshots (holding_change), upserting typed events into `mf_fund_events`. Idempotent:
    re-running upserts on (isin, event_type, as_of), never duplicates.
    """
    try:
        return asyncio.run(_fund_events_refresh_pipeline())
    except Exception:  # noqa: BLE001
        logger.exception("fund_events_refresh pipeline error")
        return "fund_events_refresh: failed — see worker logs"


async def _fund_events_refresh_pipeline() -> str:
    from collections import defaultdict

    from sqlalchemy import func, select
    from sqlalchemy.dialects.postgresql import insert

    from dhanradar.db import TaskSessionLocal
    from dhanradar.mf.fund_events import (
        cap_fund_events,
        detect_aum_change,
        detect_holding_change,
        detect_rank_change,
        detect_ter_change,
    )
    from dhanradar.models.mf import (
        MfAumHistory,
        MfExpenseRatioHistory,
        MfFundConstituent,
        MfFundEvent,
        MfFundRanks,
    )

    events_by_isin: dict[str, list[dict]] = defaultdict(list)

    async with TaskSessionLocal() as db:
        # --- rank_change: the two latest as_of_dates are shared across the whole
        # nightly compute_market_ranks run, so this is one pair of dates, not per-isin.
        rank_dates = (
            (
                await db.execute(
                    select(MfFundRanks.as_of_date)
                    .distinct()
                    .order_by(MfFundRanks.as_of_date.desc())
                    .limit(2)
                )
            )
            .scalars()
            .all()
        )
        if len(rank_dates) >= 2:
            new_date, old_date = rank_dates[0], rank_dates[1]
            new_ranks = (
                (await db.execute(select(MfFundRanks).where(MfFundRanks.as_of_date == new_date)))
                .scalars()
                .all()
            )
            old_ranks = {
                r.isin: r
                for r in (
                    await db.execute(select(MfFundRanks).where(MfFundRanks.as_of_date == old_date))
                )
                .scalars()
                .all()
            }
            for new_r in new_ranks:
                old_r = old_ranks.get(new_r.isin)
                if old_r is None:
                    continue
                ev = detect_rank_change(
                    old_rank=old_r.rank,
                    old_total=old_r.total_in_cat,
                    new_rank=new_r.rank,
                    new_total=new_r.total_in_cat,
                )
                if ev is not None:
                    events_by_isin[new_r.isin].append(
                        {
                            "isin": new_r.isin,
                            "event_type": "rank_change",
                            "as_of": new_date,
                            "payload": ev,
                        }
                    )

        # --- ter_change: per-isin last-two rows via a window function (one query,
        # no N+1 — design principle 1, §2).
        ter_subq = select(
            MfExpenseRatioHistory.isin,
            MfExpenseRatioHistory.ter_pct,
            MfExpenseRatioHistory.effective_date,
            func.row_number()
            .over(
                partition_by=MfExpenseRatioHistory.isin,
                order_by=MfExpenseRatioHistory.effective_date.desc(),
            )
            .label("rn"),
        ).subquery()
        ter_rows = (
            await db.execute(
                select(
                    ter_subq.c.isin, ter_subq.c.ter_pct, ter_subq.c.effective_date, ter_subq.c.rn
                )
                .where(ter_subq.c.rn <= 2)
                .order_by(ter_subq.c.isin, ter_subq.c.rn)
            )
        ).all()
        ter_by_isin: dict[str, list] = defaultdict(list)
        for row in ter_rows:
            ter_by_isin[row.isin].append(row)
        for isin, rows in ter_by_isin.items():
            if len(rows) < 2:
                continue
            newest = next(r for r in rows if r.rn == 1)
            older = next(r for r in rows if r.rn == 2)
            ev = detect_ter_change(
                old_ter=float(older.ter_pct),
                new_ter=float(newest.ter_pct),
                effective_date=newest.effective_date,
            )
            if ev is not None:
                events_by_isin[isin].append(
                    {
                        "isin": isin,
                        "event_type": "ter_change",
                        "as_of": newest.effective_date,
                        "payload": ev,
                    }
                )

        # --- aum_change: per-isin last-two rows via a window function, same pattern
        # as ter_change above, sourced from mf.aum_history instead of expense_ratio_history.
        aum_subq = select(
            MfAumHistory.isin,
            MfAumHistory.aum_crore,
            MfAumHistory.as_of_month,
            func.row_number()
            .over(
                partition_by=MfAumHistory.isin,
                order_by=MfAumHistory.as_of_month.desc(),
            )
            .label("rn"),
        ).subquery()
        aum_rows = (
            await db.execute(
                select(aum_subq.c.isin, aum_subq.c.aum_crore, aum_subq.c.as_of_month, aum_subq.c.rn)
                .where(aum_subq.c.rn <= 2)
                .order_by(aum_subq.c.isin, aum_subq.c.rn)
            )
        ).all()
        aum_by_isin: dict[str, list] = defaultdict(list)
        for row in aum_rows:
            aum_by_isin[row.isin].append(row)
        for isin, rows in aum_by_isin.items():
            if len(rows) < 2:
                continue
            newest = next(r for r in rows if r.rn == 1)
            older = next(r for r in rows if r.rn == 2)
            ev = detect_aum_change(
                old_aum_crore=float(older.aum_crore),
                new_aum_crore=float(newest.aum_crore),
                as_of_month=newest.as_of_month,
            )
            if ev is not None:
                events_by_isin[isin].append(
                    {
                        "isin": isin,
                        "event_type": "aum_change",
                        "as_of": newest.as_of_month,
                        "payload": ev,
                    }
                )

        # --- holding_change: the two latest as_of_months are shared across the whole
        # monthly disclosure ingestion run, same pattern as rank_change above.
        months = (
            (
                await db.execute(
                    select(MfFundConstituent.as_of_month)
                    .distinct()
                    .order_by(MfFundConstituent.as_of_month.desc())
                    .limit(2)
                )
            )
            .scalars()
            .all()
        )
        if len(months) >= 2:
            new_month, old_month = months[0], months[1]
            new_c_rows = (
                (
                    await db.execute(
                        select(MfFundConstituent).where(MfFundConstituent.as_of_month == new_month)
                    )
                )
                .scalars()
                .all()
            )
            old_c_rows = (
                (
                    await db.execute(
                        select(MfFundConstituent).where(MfFundConstituent.as_of_month == old_month)
                    )
                )
                .scalars()
                .all()
            )
            new_by_isin: dict[str, list[dict]] = defaultdict(list)
            for r in new_c_rows:
                new_by_isin[r.isin].append(
                    {
                        "name": r.constituent_name,
                        "weight_pct": float(r.weight_pct) if r.weight_pct is not None else None,
                    }
                )
            old_by_isin: dict[str, list[dict]] = defaultdict(list)
            for r in old_c_rows:
                old_by_isin[r.isin].append(
                    {
                        "name": r.constituent_name,
                        "weight_pct": float(r.weight_pct) if r.weight_pct is not None else None,
                    }
                )
            for isin, new_holdings in new_by_isin.items():
                old_holdings = old_by_isin.get(isin)
                if not old_holdings:
                    continue
                ev = detect_holding_change(old_holdings=old_holdings, new_holdings=new_holdings)
                if ev is not None:
                    events_by_isin[isin].append(
                        {
                            "isin": isin,
                            "event_type": "holding_change",
                            "as_of": new_month,
                            "payload": ev,
                        }
                    )

    # Cap per fund (<=3, one per type — §10.6) THEN flatten for the bulk upsert.
    all_events: list[dict] = []
    for isin, evs in events_by_isin.items():
        all_events.extend(cap_fund_events(evs))

    async with TaskSessionLocal() as db:
        for i in range(0, len(all_events), _UPSERT_CHUNK):
            chunk = all_events[i : i + _UPSERT_CHUNK]
            if not chunk:
                continue
            stmt = (
                insert(MfFundEvent)
                .values(chunk)
                .on_conflict_do_update(
                    index_elements=["isin", "event_type", "as_of"],
                    set_={"payload": insert(MfFundEvent).excluded.payload},
                )
            )
            await db.execute(stmt)
        await db.commit()

    summary = f"fund_events_refresh: {len(all_events)} events across {len(events_by_isin)} funds"
    logger.info(summary)
    return summary


# ---------------------------------------------------------------------------
# Leaderboard boards (Phase 1, docs/features/leaderboard-data-backend.md §4/§5).
#
# The `_build_leaderboard_*` functions below are PURE / DB-independent — plain
# dicts/lists in, a board's `rows` list out (mirrors this file's own convention;
# see the module docstring: "Pure mapping helpers are factored out for unit
# testing without a worker"). `_leaderboard_refresh_pipeline` is the only piece
# that touches a session: it loads the raw rows, normalizes them into plain
# JSON-safe dicts (Decimal -> float, date -> isoformat), calls the builders, and
# upserts. No score/unified_score field is ever produced here (non-neg #2);
# mf/serialization.py's leaderboard allowlist is a second, independent guard at
# the read boundary.
# ---------------------------------------------------------------------------

_LEADERBOARD_STALE_DAYS = 3
_LEADERBOARD_TOP_N = 4  # every rail board except top100 caps at 4 rows (§5 contract)

# DATA-ARTIFACT guard (2026-08-16 live review #2): a fund whose NAV series
# contains a SINGLE-STEP jump beyond these bounds within a <=7-day gap is
# corrupted, not performing — prod forensics: ICICI Overnight variants showed
# "+1217%" 5y returns off a one-day +900% re-denomination (₹100→₹1000 on
# 2022-08-17); the prod sweep flagged 606 isins (383 ranked) and every sampled
# one was an artifact class (zero-NAV rows, segregated carve-out spikes,
# unadjusted unit splits like HDFC ETF 1:10 2023-10-23). Discontinuity — not
# magnitude — defines the artifact: the NAV-verified-real 315% Taiwan and
# ~100% silver 1y figures have smooth series and stay.
_LEADERBOARD_NAV_JUMP_HI = 1.5
_LEADERBOARD_NAV_JUMP_LO = 0.5
_LEADERBOARD_NAV_JUMP_MAX_GAP_DAYS = 7

# DATA-ARTIFACT guard (2026-08-16 live review): a fund whose NAV series has STOPPED
# (wound-up scheme, discontinued plan, dead ETF feed) must not compete on any
# "current" board — its metrics are anchored to its own last NAV, however old.
# Prod examples: ICICI Overnight (last NAV 2022-09-16) topped perf_1y at "907%";
# Franklin India Short-Term (last NAV 2025-05-02, wound up, side-pocket recovery
# credits in its final year) took 3 more perf_1y slots. Prod distribution check
# 2026-08-16: 976 of 9,291 ranked funds have a last NAV >30 days old (all
# discontinued/closed names), only 8 sit in the 7-30-day band — 30 days drops
# only true zombies, never a live fund on a holiday gap.
_LEADERBOARD_MAX_NAV_AGE_DAYS = 30
_LEADERBOARD_INDEX_CATEGORY = "Other Scheme - Index Funds"  # taxonomy.py canonical bucket

# DATA-ARTIFACT / plausibility guard (data-quality hardening, 2026-08-16). Prod
# exposed real corrupted-data artifacts: sip_3y top = 'Franklin India Short-Term
# 89.25%' (a segregated-portfolio side-pocket NAV jump), sip_5y top = 'ICICI
# Overnight 53.24%'. No real 3-5y monthly-SIP XIRR exceeds 40%/yr — a value above
# this cap means the underlying NAV series is corrupted, not that the fund performed
# well. Also reused as the CAGR cap in `_since_launch_multiple` below (same "no real
# fund compounds this fast" plausibility bound, different metric).
_LEADERBOARD_MAX_SIP_XIRR_PCT = 40.0

# DATA-ARTIFACT guard: categories where a SIP/consistency/recovery board is actually
# meaningful. Cash/debt categories (Liquid, Overnight, ...) trivially top these
# boards by construction — prod examples: sip_consistency top = 'ITI Liquid 100%',
# risk_recovery top = 'TRUST Overnight 2 days'. Prefixes are the canonical
# `mf/taxonomy.py` SEBI class strings ("Equity Scheme - ...", not raw AMFI headers).
_LEADERBOARD_GROWTH_PREFIXES = ("Equity Scheme", "Hybrid Scheme", "Solution Oriented Scheme")


def _leaderboard_is_growth_category(sebi_category: str | None) -> bool:
    """True for growth-oriented sebi_category buckets: Equity/Hybrid/Solution-Oriented
    scheme classes, plus the Index-funds bucket (equity-like exposure despite living
    under the "Other Scheme" class prefix). False for Debt/cash-like categories and
    the remaining "Other Scheme" leaves (Gold ETF, FoF, Other ETFs) — see the
    plausibility-guard comment above for why those boards would otherwise be won
    vacuously by cash funds."""
    if sebi_category is None:
        return False
    if sebi_category == _LEADERBOARD_INDEX_CATEGORY:
        return True
    return sebi_category.startswith(_LEADERBOARD_GROWTH_PREFIXES)


_LEADERBOARD_RISK_RANK: dict[str, int] = {band: i for i, band in enumerate(RISKOMETER_BANDS)}
_LEADERBOARD_LABEL_RANK: dict[str, int] = {
    "out_of_form": 0,
    "off_track": 1,
    "on_track": 2,
    "in_form": 3,
}
_LEADERBOARD_FUND_FIELDS: tuple[str, ...] = (
    "isin",
    "fund_name_short",
    "scheme_name",
    "amc_name",
    "sebi_category",
    "verb_label",
    "confidence_band",
    "category_rank",
    "category_total",
    "rank_delta",
    "riskometer",
    # Phase G (2026-08-16) — full return spectrum; 1d/1m are pipeline-computed
    # from the NAV series, 3m comes from mf_fund_metrics.
    "return_1d_pct",
    "return_1m_pct",
    "return_3m_pct",
    "return_1y_pct",
    "return_3y_pct",
    "return_5y_pct",
    "expense_ratio_pct",
    "aum_crore",
    "sharpe_ratio",
    "max_drawdown_pct",
)


def _leaderboard_is_stale(latest_date: date, today: date | None = None) -> bool:
    """True when `latest_date` (mf_fund_ranks' latest as_of_date) is older than
    `_LEADERBOARD_STALE_DAYS` — the nightly refresh must skip publishing rather than
    materialize boards off a stale ranking run (design doc §4.1); the endpoint keeps
    serving the last good document. `today` is injectable for tests; defaults to the
    real current date."""
    ref = today if today is not None else date.today()
    return (ref - latest_date).days > _LEADERBOARD_STALE_DAYS


def _nav_window_return_pct(
    last: tuple[date, float] | None,
    earlier: tuple[date, float] | None,
    max_gap_days: int,
) -> float | None:
    """Phase G — % change between two (nav_date, nav) points, None when the
    window can't honestly support it: either point missing, non-positive
    earlier NAV, wrong ordering, or a date gap beyond `max_gap_days` (a 1-day
    return across a month-long data hole is not a 1-day return). Never a
    fabricated 0."""
    if last is None or earlier is None:
        return None
    (last_date, last_nav), (earlier_date, earlier_nav) = last, earlier
    if earlier_nav <= 0 or last_date <= earlier_date:
        return None
    if (last_date - earlier_date).days > max_gap_days:
        return None
    return (last_nav / earlier_nav - 1) * 100


def _fund_name_is_unclaimed(fund: dict) -> bool:
    """True for 'Unclaimed Redemption / Unclaimed IDCW Transitory' schemes —
    regulatory holding pots for investor money that was never claimed, NOT
    investable products (2026-08-16 live review #2: three ICICI Overnight
    'Unclaimed … Transitory' variants filled perf_5y at '+1205%' off a
    re-denominated series; 29 such schemes in prod). Same universe-level
    exclusion rationale as segregated side-pockets."""
    name = f"{fund.get('scheme_name') or ''} {fund.get('fund_name_short') or ''}"
    return "unclaimed" in name.lower()


def _leaderboard_nav_is_fresh(last_nav_date: date | None, as_of: date) -> bool:
    """True when the fund's latest ingested NAV is within
    `_LEADERBOARD_MAX_NAV_AGE_DAYS` of the ranking run's as_of date — the
    universe-level zombie gate (see the constant's comment for the prod
    artifacts it exists to kill). No NAV row at all → not fresh (fail-closed)."""
    return (
        last_nav_date is not None
        and (as_of - last_nav_date).days <= _LEADERBOARD_MAX_NAV_AGE_DAYS
    )


def _leaderboard_scheme_key(fund: dict) -> str:
    """SCHEME_KEY grouping (models/mf.py, founder rule 2026-07-10) — collapses a
    scheme's plan/option ISIN variants (Direct/Regular x Growth/IDCW) to one row, the
    same convention every "how many funds" figure on the platform uses, and the same
    underlying rule fund_read.get_fund_peers uses to exclude a fund's own other
    variant from its peers list. Normalized casefold/alnum-only (2026-08-16): prod
    variants of one scheme carried "Short-Term" / "SHORT TERM" / "Short Term" as
    their derived short names, so the raw string keyed three "different" schemes
    and Franklin India Short-Term filled 3 of perf_1y's 4 slots."""
    name = fund.get("fund_name_short")
    if name:
        norm = re.sub(r"[^a-z0-9]+", "", name.casefold())
        if norm:
            return norm
    return fund["isin"]


def _dedupe_leaderboard_variants(funds: list[dict], sort_key: Any) -> list[dict]:
    """Collapse scheme plan/option variants to the single best row per scheme under
    `sort_key` (ascending = better; ties keep the first-seen row) — so no leaderboard
    board ever lists the same underlying scheme twice (design doc §10)."""
    best: dict[str, dict] = {}
    for f in funds:
        key = _leaderboard_scheme_key(f)
        cur = best.get(key)
        if cur is None or sort_key(f) < sort_key(cur):
            best[key] = f
    return list(best.values())


def _leaderboard_log_hardening_exclusions(
    board_key: str,
    candidates: list[dict],
    *,
    check_growth: bool = True,
    metric_key: str | None = None,
    max_pct: float | None = None,
) -> None:
    """No-silent-caps guard-rail logging (data-quality hardening, 2026-08-16) — one
    line per hardened board, so a data regression (a new corrupted NAV row, a
    mis-flagged segregated fund) shows up in the worker log instead of quietly
    shrinking a board. `candidates` = funds that had a non-null value for the board's
    base metric BEFORE the guards ran. Each candidate is attributed to exactly one
    reason, checked in segregated -> non_growth -> implausible_xirr priority order
    (a board that doesn't apply a given guard just leaves that count at 0 —
    `check_growth=False` / no `metric_key` for wealth_creator, which only guards on
    is_segregated here)."""
    segregated = non_growth = implausible = 0
    for f in candidates:
        if f.get("is_segregated"):
            segregated += 1
        elif check_growth and not _leaderboard_is_growth_category(f.get("sebi_category")):
            non_growth += 1
        elif metric_key is not None and max_pct is not None and f.get(metric_key, 0) > max_pct:
            implausible += 1
    total = segregated + non_growth + implausible
    logger.info(
        "%s: excluded %d (segregated=%d, non_growth=%d, implausible_xirr=%d)",
        board_key,
        total,
        segregated,
        non_growth,
        implausible,
    )


# Category-context metrics (V1, 2026-08-16) — the exact set a board's own metric
# can be compared against; means are computed once per pipeline run and threaded
# into the handful of builders below that display one of these metrics.
_LEADERBOARD_CATEGORY_AVG_METRICS: tuple[str, ...] = (
    "return_1y_pct",
    "return_3y_pct",
    "return_5y_pct",
    "expense_ratio_pct",
    "sip_xirr_3y_pct",
    "sip_xirr_5y_pct",
)


def _leaderboard_category_means(funds: list[dict]) -> dict[str, dict[str, float]]:
    """Per-sebi_category arithmetic mean of each `_LEADERBOARD_CATEGORY_AVG_METRICS`
    metric, non-null values only, rounded 2dp. `is_segregated` funds are excluded
    entirely (a side-pocket NAV artifact must not skew a category's honest average —
    same discipline as the sip-rail DATA-ARTIFACT guards above). A category with
    zero non-null values for a metric simply has no key for it — never a fabricated
    0.0 or None placeholder (matches how a builder's own metric_value behaves).
    SIP-XIRR values above `_LEADERBOARD_MAX_SIP_XIRR_PCT` are excluded from the
    means too — the boards treat them as corrupted-NAV artifacts, so an honest
    category average must not include what the boards refuse to display."""
    values: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for f in funds:
        if f.get("is_segregated"):
            continue
        cat = f.get("sebi_category")
        if cat is None:
            continue
        for metric in _LEADERBOARD_CATEGORY_AVG_METRICS:
            v = f.get(metric)
            if v is None:
                continue
            if metric.startswith("sip_xirr") and v > _LEADERBOARD_MAX_SIP_XIRR_PCT:
                continue
            values[cat][metric].append(v)
    return {
        cat: {metric: round(sum(vals) / len(vals), 2) for metric, vals in metrics.items()}
        for cat, metrics in values.items()
    }


def _leaderboard_fund_row(
    fund: dict,
    *,
    metric_value: Any = None,
    metric_unit: str | None = None,
    category_avg: float | None = None,
) -> dict:
    """Shape one universe entry into the FundRow contract (§5) — exactly the
    allowlisted field set, nothing else (a score field can never enter this dict).
    `category_avg` (V1) is the mean of the SAME metric the board displays, over the
    row's own sebi_category — always present as `metric_category_avg`, None when a
    caller doesn't supply one (same optionality convention as `metric_value`)."""
    row = {k: fund.get(k) for k in _LEADERBOARD_FUND_FIELDS}
    row["metric_value"] = metric_value
    row["metric_unit"] = metric_unit
    row["metric_category_avg"] = category_avg
    return row


def _build_leaderboard_top100(funds: list[dict]) -> list[dict]:
    """top100 (§5, founder decisions D1a + D1 follow-up 2026-08-16) — the flagship
    is scoped to growth-oriented schemes (Equity/Hybrid/Solution) and excludes
    segregated portfolios: pure percentile ordering let giant passive/debt cohorts
    dominate (an index fund at rank 1/1341 took #1; overnight/liquid funds hit the
    top-10 on cohort-size artifacts, one at ₹0 Cr AUM). Ordered by within-category
    percentile (rank/total) ascending, bigger cohort breaks ties, ISIN alphabetical
    last (deterministic) — never a persisted global rank (no scoring-engine change).
    NOTE: uses the ACTIVE growth prefixes directly, not `_leaderboard_is_growth_category`
    — that helper admits the Index-funds bucket, and the 1,341-fund index cohort's
    percentile artifact taking #1 is precisely the D1 complaint (index funds keep
    their own value_index board)."""
    candidates = [
        f
        for f in funds
        if not f.get("is_segregated")
        and (f.get("sebi_category") or "").startswith(_LEADERBOARD_GROWTH_PREFIXES)
    ]
    _leaderboard_log_hardening_exclusions("top100", funds)

    def _key(f: dict) -> tuple[float, int, str]:
        return (f["category_rank"] / f["category_total"], -f["category_total"], f["isin"])

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [_leaderboard_fund_row(f) for f in deduped[:100]]


def _champion_why(winner: dict) -> str:
    """Category-champion 'why' line — the winner's OWN compliance-approved
    contributing_signals phrase (scoring/engine/signal_names.py, B58-f1), never a
    fabricated summary or a number (non-neg #1/#2)."""
    signals = winner.get("contributing_signals") or []
    category = winner.get("sebi_category") or "its category"
    if not signals:
        return f"Leads {category} this period on category-relative standing."
    return f"Leads {category}: {signals[0]}."


def _build_leaderboard_champions(
    funds: list[dict],
    category_means: dict[str, dict[str, float]] | None = None,
) -> list[dict]:
    """champions (§5) — per sebi_category, rank-1 winner + rank-2 runner-up (post
    variant-dedup); a category with a single scheme gets a winner and no runner-up
    (never fabricated) — design doc §10. Phase H (2026-08-16): the winner row
    carries its category's 3y-return mean as metric_category_avg so the card can
    show the winner's 3Y next to the honest category benchmark."""
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for f in funds:
        by_cat[f["sebi_category"]].append(f)

    def _key(f: dict) -> int:
        return f["category_rank"]

    rows = []
    for cat in sorted(by_cat):
        deduped = _dedupe_leaderboard_variants(by_cat[cat], _key)
        deduped.sort(key=_key)
        if not deduped:
            continue
        winner = deduped[0]
        runner_up = deduped[1] if len(deduped) > 1 else None
        cat_avg_3y = (category_means or {}).get(cat, {}).get("return_3y_pct")
        rows.append(
            {
                "category": cat,
                "winner": _leaderboard_fund_row(winner, category_avg=cat_avg_3y),
                "runner_up": _leaderboard_fund_row(runner_up) if runner_up else None,
                "why": _champion_why(winner),
            }
        )
    return rows


def _build_leaderboard_perf_rail(
    funds: list[dict],
    metric_key: str,
    metric_unit: str,
    category_means: dict[str, dict[str, float]] | None = None,
) -> list[dict]:
    """perf_1y / perf_3y / perf_5y (§5) — top 4 by the given return column,
    descending, "highest non-null wins". (sip_3y/sip_5y no longer reuse this
    directly — see `_build_leaderboard_sip_rail` below, which adds the DATA-ARTIFACT
    plausibility guards a raw XIRR column needs that a NAV-derived return doesn't.)
    `category_means` (V1, `_leaderboard_category_means`) attaches each row's own
    sebi_category average of THIS metric; omitted/absent → metric_category_avg=None."""
    candidates = [f for f in funds if f.get(metric_key) is not None]
    means = category_means or {}

    def _key(f: dict) -> float:
        return -f[metric_key]

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(
            f,
            metric_value=f[metric_key],
            metric_unit=metric_unit,
            category_avg=means.get(f.get("sebi_category"), {}).get(metric_key),
        )
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_sip_rail(
    funds: list[dict],
    metric_key: str,
    category_means: dict[str, dict[str, float]] | None = None,
) -> list[dict]:
    """sip_3y / sip_5y (Phase 2, §8) — top 4 by monthly-SIP XIRR (sip_xirr_3y_pct /
    sip_xirr_5y_pct), descending. Same "highest non-null wins" shape as
    `_build_leaderboard_perf_rail`, plus three DATA-ARTIFACT guards a raw XIRR
    column needs: `is_segregated` funds excluded (a side-pocket NAV credit can spike
    XIRR — prod example: Franklin India Short-Term sip_3y showed 89.25%),
    non-growth categories excluded (a SIP-XIRR board is only meaningful for
    growth-oriented schemes — prod example: ICICI Overnight sip_5y showed 53.24%),
    and any XIRR above `_LEADERBOARD_MAX_SIP_XIRR_PCT` excluded (implausible —
    signals a corrupted NAV series, not real performance). `category_means` (V1)
    attaches each row's own sebi_category average of THIS metric."""
    candidates = [
        f
        for f in funds
        if f.get(metric_key) is not None
        and not f.get("is_segregated")
        and _leaderboard_is_growth_category(f.get("sebi_category"))
        and f[metric_key] <= _LEADERBOARD_MAX_SIP_XIRR_PCT
    ]
    means = category_means or {}

    def _key(f: dict) -> float:
        return -f[metric_key]

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(
            f,
            metric_value=f[metric_key],
            metric_unit="pct_sip_xirr",
            category_avg=means.get(f.get("sebi_category"), {}).get(metric_key),
        )
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_risk_lowest(funds: list[dict]) -> list[dict]:
    """risk_lowest (§5) — ascending SEBI riskometer band (RISKOMETER_BANDS,
    mf/disclosure_parsers.py — Low ... Very High), volatility ASC tie-break."""
    candidates = [f for f in funds if f.get("riskometer") in _LEADERBOARD_RISK_RANK]

    def _key(f: dict) -> tuple[int, float]:
        vol = f.get("volatility_pct")
        return (_LEADERBOARD_RISK_RANK[f["riskometer"]], vol if vol is not None else float("inf"))

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(f, metric_value=f["riskometer"], metric_unit="riskometer_band")
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_risk_drawdown(funds: list[dict]) -> list[dict]:
    """risk_drawdown (§5) — smallest max_drawdown_pct. The column is stored as a
    POSITIVE magnitude (mf/signals.py `_max_drawdown_pct`: "as a positive
    percentage"), so ASC already means "mildest decline" — no sign flip needed.
    DATA-MEANING guard (2026-08-16 live review): growth-scoped — cash/overnight
    funds "win" a smallest-drawdown board vacuously at 0.0% by construction
    (first V2 takeaway read "smallest falls are around 0.0% — mostly Overnight
    funds", which informs nobody). `risk_lowest` stays deliberately unscoped
    (riskometer is the honest whole-universe safety answer); THIS board answers
    "which growth funds fell least", which is the question worth asking."""
    candidates = [
        f
        for f in funds
        if f.get("max_drawdown_pct") is not None
        # ACTIVE growth prefixes, not _leaderboard_is_growth_category — that
        # helper admits the Index bucket, and its DEBT index funds (target-
        # maturity bond funds) "win" at ~0.01% vacuously (2026-08-16 live
        # review: a CRISIL IBX AAA Mar-2024 index fund topped this board —
        # same trap risk_recovery documents). Equity index funds lose their
        # slot too, an accepted cost: their drawdowns mirror the active funds
        # already shown, and the top100 board uses this exact scoping.
        and (f.get("sebi_category") or "").startswith(_LEADERBOARD_GROWTH_PREFIXES)
    ]

    def _key(f: dict) -> float:
        return f["max_drawdown_pct"]

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(f, metric_value=f["max_drawdown_pct"], metric_unit="pct_max_drawdown")
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


# V3 (founder 2026-08-16) — a category must have at least this many funds with
# all three lens metrics non-null for its quartiles to mean anything.
_THREE_LENS_MIN_CATEGORY = 8


def _build_leaderboard_three_lens(funds: list[dict]) -> list[dict]:
    """three_lens (V3, founder 2026-08-16) — funds in the TOP QUARTILE of their
    own sebi_category on ALL THREE lenses at once: return_3y_pct (higher is
    better), max_drawdown_pct (lower is better), expense_ratio_pct (lower is
    better). The insight is the trade-off — strong-on-all-three is rare (prod
    check 2026-08-16: 71 growth qualifiers of ~8.3k). ACTIVE-growth scoped
    (same `_LEADERBOARD_GROWTH_PREFIXES` scoping as top100/risk_drawdown —
    cash/debt categories have near-zero drawdown/TER variance, making their
    quartiles noise). Quartile membership is a SET TEST per metric; no
    composite score exists or is stored (non-neg #2). Display order is the
    plain 3y-return metric, published as part of the rule."""
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for f in funds:
        if not (f.get("sebi_category") or "").startswith(_LEADERBOARD_GROWTH_PREFIXES):
            continue
        if (
            f.get("return_3y_pct") is None
            or f.get("max_drawdown_pct") is None
            or f.get("expense_ratio_pct") is None
        ):
            continue
        by_cat[f["sebi_category"]].append(f)

    qualifiers: list[dict] = []
    for members in by_cat.values():
        if len(members) < _THREE_LENS_MIN_CATEGORY:
            continue
        quarter = max(1, len(members) // 4)

        def _top(key: str, reverse: bool, members: list[dict] = members, quarter: int = quarter) -> set[str]:
            ordered = sorted(members, key=lambda f: f[key], reverse=reverse)
            return {f["isin"] for f in ordered[:quarter]}

        keep = (
            _top("return_3y_pct", True)
            & _top("max_drawdown_pct", False)
            & _top("expense_ratio_pct", False)
        )
        qualifiers.extend(f for f in members if f["isin"] in keep)

    deduped = _dedupe_leaderboard_variants(qualifiers, lambda f: -f["return_3y_pct"])
    deduped.sort(key=lambda f: -f["return_3y_pct"])
    return [
        _leaderboard_fund_row(f, metric_value=f["return_3y_pct"], metric_unit="pct_3y")
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_risk_sharpe(funds: list[dict]) -> list[dict]:
    """risk_sharpe (§5) — highest Sharpe ratio."""
    candidates = [f for f in funds if f.get("sharpe_ratio") is not None]

    def _key(f: dict) -> float:
        return -f["sharpe_ratio"]

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(f, metric_value=f["sharpe_ratio"], metric_unit="sharpe_ratio")
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_value_ter(
    funds: list[dict], category_means: dict[str, dict[str, float]] | None = None
) -> list[dict]:
    """value_ter (§5) — lowest expense ratio (non-null, > 0). `category_means` (V1)
    attaches each row's own sebi_category average expense_ratio_pct."""
    candidates = [f for f in funds if (f.get("expense_ratio_pct") or 0) > 0]
    means = category_means or {}

    def _key(f: dict) -> float:
        return f["expense_ratio_pct"]

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(
            f,
            metric_value=f["expense_ratio_pct"],
            metric_unit="pct_ter",
            category_avg=means.get(f.get("sebi_category"), {}).get("expense_ratio_pct"),
        )
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_value_efficiency(funds: list[dict]) -> list[dict]:
    """value_efficiency (§5) — return_3y_pct / expense_ratio_pct, highest first
    (both non-null, TER >= 0.05 so a near-zero-TER outlier can't dominate)."""
    candidates = []
    for f in funds:
        ter = f.get("expense_ratio_pct")
        ret3y = f.get("return_3y_pct")
        if ter is None or ret3y is None or ter < 0.05:
            continue
        candidates.append({**f, "_efficiency": ret3y / ter})

    def _key(f: dict) -> float:
        return -f["_efficiency"]

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(f, metric_value=round(f["_efficiency"], 2), metric_unit="return_per_ter")
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_value_index(funds: list[dict]) -> list[dict]:
    """value_index (§5) — lowest TER among index funds (sebi_category ==
    taxonomy.py's canonical "Other Scheme - Index Funds" bucket)."""
    candidates = [
        f
        for f in funds
        if f.get("sebi_category") == _LEADERBOARD_INDEX_CATEGORY
        and (f.get("expense_ratio_pct") or 0) > 0
    ]

    def _key(f: dict) -> float:
        return f["expense_ratio_pct"]

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(f, metric_value=f["expense_ratio_pct"], metric_unit="pct_ter")
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_movers(
    funds: list[dict], prev_by_isin: dict[str, dict], *, direction: str
) -> list[dict]:
    """movers_up / movers_down (§5) — rank delta between the two latest mf_fund_ranks
    dates, same category only (a category change makes the ranks incomparable)."""
    candidates = []
    for f in funds:
        prev = prev_by_isin.get(f["isin"])
        if prev is None or prev["sebi_category"] != f["sebi_category"]:
            continue
        delta = prev["rank"] - f["category_rank"]  # positive = moved up (improved)
        if (direction == "up" and delta > 0) or (direction == "down" and delta < 0):
            candidates.append({**f, "_rank_delta": delta})

    def _key(f: dict) -> int:
        return -f["_rank_delta"] if direction == "up" else f["_rank_delta"]

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(f, metric_value=f["_rank_delta"], metric_unit="rank_delta")
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_label_upgrades(funds: list[dict], prev_by_isin: dict[str, dict]) -> list[dict]:
    """label_upgrades (§5) — verb_label improved between the two latest dates, ranked
    in_form > on_track > off_track > out_of_form; insufficient_data is ignored on
    either side (non-neg #4 — no rateable band to compare)."""
    candidates = []
    for f in funds:
        prev = prev_by_isin.get(f["isin"])
        if prev is None:
            continue
        old_label, new_label = prev.get("verb_label"), f["verb_label"]
        if old_label not in _LEADERBOARD_LABEL_RANK or new_label not in _LEADERBOARD_LABEL_RANK:
            continue
        improvement = _LEADERBOARD_LABEL_RANK[new_label] - _LEADERBOARD_LABEL_RANK[old_label]
        if improvement > 0:
            candidates.append(
                {**f, "_label_from": old_label, "_label_to": new_label, "_improvement": improvement}
            )

    def _key(f: dict) -> tuple[int, str]:
        return (-f["_improvement"], f["isin"])

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    rows = []
    for f in deduped[:_LEADERBOARD_TOP_N]:
        row = _leaderboard_fund_row(f)
        row["label_from"] = f["_label_from"]
        row["label_to"] = f["_label_to"]
        rows.append(row)
    return rows


def _build_leaderboard_top10_entries(funds: list[dict], prev_by_isin: dict[str, dict]) -> list[dict]:
    """top10_entries (§5) — category rank <= 10 now, was > 10 or absent previously."""
    candidates = []
    for f in funds:
        if f["category_rank"] > 10:
            continue
        prev = prev_by_isin.get(f["isin"])
        prev_rank = (
            prev["rank"] if prev is not None and prev["sebi_category"] == f["sebi_category"] else None
        )
        if prev_rank is not None and prev_rank <= 10:
            continue
        candidates.append(f)

    def _key(f: dict) -> tuple[int, str]:
        return (f["category_rank"], f["isin"])

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [_leaderboard_fund_row(f) for f in deduped[:_LEADERBOARD_TOP_N]]


def _build_leaderboard_aum_growth(
    funds_by_isin: dict[str, dict], aum_pairs: dict[str, tuple[float, float]]
) -> list[dict]:
    """aum_growth (§5) — month-over-month % growth from aum_history's two latest
    as_of_month rows per isin; the base (older) AUM must be >= 100 Cr so a tiny-base
    fund can't dominate the board on noise."""
    candidates = []
    for isin, (latest, prev) in aum_pairs.items():
        f = funds_by_isin.get(isin)
        if f is None or prev < 100.0:
            continue
        candidates.append({**f, "_growth_pct": (latest - prev) / prev * 100.0})

    def _key(f: dict) -> float:
        return -f["_growth_pct"]

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(f, metric_value=round(f["_growth_pct"], 2), metric_unit="pct_mom_aum")
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_category_inflows(flow_rows: list[dict]) -> list[dict]:
    """category_inflows (§5, design doc D3 reframe) — latest AMFI period_month,
    Open-ended schemes only, top 4 by net_flow_cr. Category-level ONLY — fund-level
    flows don't exist by design (models/mf.py MfCategoryFlows docstring)."""
    candidates = [r for r in flow_rows if r.get("net_flow_cr") is not None]
    candidates.sort(key=lambda r: -r["net_flow_cr"])
    return [
        {
            "category": r["scheme_category"],
            "net_flow_cr": r["net_flow_cr"],
            "period_month": r["period_month"],
        }
        for r in candidates[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_amc_facts(funds: list[dict]) -> list[dict]:
    """amc_facts (§5) — factual per-AMC aggregate (no composite AMC score, no
    stars). fund_count/top_quartile_count/index_fund_count are scheme-deduped
    (SCHEME_KEY, founder rule) so a Direct/Regular pair isn't counted twice;
    aum_crore SUMS every plan/option variant's OWN AUM (real money, not a duplicate —
    each variant is a genuinely separate pool of assets)."""
    by_amc: dict[str, list[dict]] = defaultdict(list)
    for f in funds:
        if f.get("amc_name"):
            by_amc[f["amc_name"]].append(f)

    rows = []
    for amc, amc_funds in by_amc.items():
        aum_values = [f["aum_crore"] for f in amc_funds if f.get("aum_crore") is not None]
        launches = [f["launch_date"] for f in amc_funds if f.get("launch_date") is not None]
        deduped = _dedupe_leaderboard_variants(amc_funds, lambda f: f["category_rank"])
        top_quartile_count = sum(
            1 for f in deduped if f["category_rank"] <= math.ceil(f["category_total"] / 4)
        )
        index_fund_count = sum(1 for f in deduped if f["sebi_category"] == _LEADERBOARD_INDEX_CATEGORY)
        rows.append(
            {
                "amc_name": amc,
                "fund_count": len(deduped),
                "top_quartile_count": top_quartile_count,
                "aum_crore": round(sum(aum_values), 2) if aum_values else None,
                "oldest_launch": min(launches).isoformat() if launches else None,
                "index_fund_count": index_fund_count,
            }
        )
    rows.sort(key=lambda r: (-r["top_quartile_count"], r["amc_name"]))
    return rows[:8]


_SINCE_LAUNCH_MIN_DAYS = 365 * 5  # 5Y guard — short histories are noise (§8)


def _since_launch_multiple(
    first_date: date, first_nav: float, last_date: date, last_nav: float
) -> float | None:
    """latest_nav / first-ever-ingested-nav — how many times ₹1 invested at our
    earliest ingested NAV point has multiplied.

    "Launch" here means OUR EARLIEST INGESTED NAV (the AMFI full-history
    backfill), not necessarily the fund's true SEBI inception date — the
    honest label for whatever history AMFI's backfill actually gave us.
    Callers pass the fund's true first/last row from the FULL mf_nav_history
    table (`_leaderboard_refresh_pipeline`, DISTINCT ON isin), not the
    ~5.2y-capped window `_metrics_refresh_pipeline` loads for its other
    windows — so this is a real since-launch figure, not a proxy that would
    quietly collapse into a monotone transform of the 5Y return. None when
    the span is under 5 years, the first NAV isn't positive, or the implied CAGR
    exceeds `_LEADERBOARD_MAX_SIP_XIRR_PCT` (DATA-ARTIFACT guard — no real fund
    compounds >40%/yr over 5+ years; a violation means the earliest ingested NAV
    row is corrupted, not that the fund is a genuine wealth creator. Prod example:
    Edelweiss Liquid Fund showed a 178.78x since-launch multiple off a bad early
    NAV row).
    """
    if (last_date - first_date).days < _SINCE_LAUNCH_MIN_DAYS:
        return None
    if first_nav <= 0:
        return None
    multiple = last_nav / first_nav
    span_years = (last_date - first_date).days / 365.25
    implied_cagr = multiple ** (1 / span_years) - 1
    if implied_cagr > _LEADERBOARD_MAX_SIP_XIRR_PCT / 100.0:
        return None
    return round(multiple, 2)


def _build_leaderboard_wealth_creator(
    funds: list[dict], multiples_by_isin: dict[str, float]
) -> list[dict]:
    """wealth_creator (Phase 2, §5) — top 4 by TRUE since-launch multiple
    (`_since_launch_multiple`, keyed by isin), highest first. A fund absent
    from `multiples_by_isin` (no NAV history at all, span under 5 years, or an
    implausible implied CAGR — see `_since_launch_multiple`'s DATA-ARTIFACT guard)
    is excluded, never zero-filled. `is_segregated` funds are excluded here too,
    defense-in-depth alongside the CAGR bound (prod example: Edelweiss Liquid
    Fund's 178.78x came off a corrupted early NAV row on a segregated scheme).
    Growth-category scoped (2nd live run: ICICI Overnight topped at "10.01x" — a
    debt fund's decades-long face-value drift is not wealth creation in this
    board's sense; the board's promise is growth-scheme compounding)."""
    candidates = [
        f
        for f in funds
        if f["isin"] in multiples_by_isin
        and not f.get("is_segregated")
        and _leaderboard_is_growth_category(f.get("sebi_category"))
    ]

    def _key(f: dict) -> float:
        return -multiples_by_isin[f["isin"]]

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(
            f, metric_value=multiples_by_isin[f["isin"]], metric_unit="x_since_launch"
        )
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_sip_consistency(funds: list[dict]) -> list[dict]:
    """sip_consistency (Phase 2, §5) — highest rolling_1y_pct_positive (share of
    trailing 12-month windows with a positive return), gated to funds with a
    non-null return_3y_pct (>= 3Y history) so a young fund can't fake
    consistency off a short, lucky window. DATA-ARTIFACT guard: also excludes
    non-growth categories (a cash fund is 100%-positive by construction — vacuous;
    prod example: ITI Liquid Fund topped this board at 100%) and `is_segregated`
    funds. Arbitrage funds excluded by name (2nd live run: ITI Arbitrage topped at
    100% — arbitrage sits in the Hybrid bucket but is cash-like by construction,
    the same vacuous-winner problem)."""
    candidates = [
        f
        for f in funds
        if f.get("rolling_1y_pct_positive") is not None
        and f.get("return_3y_pct") is not None
        and not f.get("is_segregated")
        and _leaderboard_is_growth_category(f.get("sebi_category"))
        and "Arbitrage" not in (f.get("sebi_category") or "")
    ]

    def _key(f: dict) -> float:
        return -f["rolling_1y_pct_positive"]

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(
            f, metric_value=f["rolling_1y_pct_positive"], metric_unit="pct_rolling_positive"
        )
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _leaderboard_is_beginner_category(sebi_category: str | None) -> bool:
    """D4 rule categories: Large Cap, or any Hybrid except arbitrage (cash-like by
    construction — same vacuous-winner exclusion the consistency board uses)."""
    if not sebi_category:
        return False
    if sebi_category == "Equity Scheme - Large Cap Fund":
        return True
    return sebi_category.startswith("Hybrid Scheme") and "Arbitrage" not in sebi_category


def _build_leaderboard_sip_beginner(
    funds: list[dict], category_means: dict[str, dict[str, float]] | None = None
) -> list[dict]:
    """sip_beginner (S6 4th rail, founder decision D4 signed off 2026-08-16) — a
    PUBLISHED editorial rule, education not advice (the rule is stated in the UI
    copy + FAQ): large-cap or hybrid (ex-arbitrage) schemes whose educational
    label is on_track or better, ordered steadiest-first by
    rolling_1y_pct_positive (ties → ISIN, deterministic); 3Y SIP XIRR is the
    display metric. Inherits the sip-rail DATA-ARTIFACT guards (`is_segregated`,
    implausible-XIRR bound). Prod distribution check 2026-08-16: 505
    label-qualified funds in the rule categories, 408 with both metrics — the
    rule cannot ship an empty board. `category_means` (V1) attaches each row's
    own sebi_category average sip_xirr_3y_pct."""
    candidates = [
        f
        for f in funds
        if _leaderboard_is_beginner_category(f.get("sebi_category"))
        and f.get("verb_label") in ("in_form", "on_track")
        and f.get("sip_xirr_3y_pct") is not None
        and f.get("rolling_1y_pct_positive") is not None
        and not f.get("is_segregated")
        and f["sip_xirr_3y_pct"] <= _LEADERBOARD_MAX_SIP_XIRR_PCT
    ]
    means = category_means or {}

    def _key(f: dict) -> tuple[float, str]:
        return (-f["rolling_1y_pct_positive"], f["isin"])

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(
            f,
            metric_value=f["sip_xirr_3y_pct"],
            metric_unit="pct_sip_xirr",
            category_avg=means.get(f.get("sebi_category"), {}).get("sip_xirr_3y_pct"),
        )
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_risk_recovery(funds: list[dict]) -> list[dict]:
    """risk_recovery (Phase 2, §5) — fastest recovery from the fund's worst
    drawdown (recovery_days ascending); a fund that hasn't recovered yet
    (recovery_days is None) is excluded, never treated as worst/best.
    DATA-ARTIFACT guard: also excludes non-growth categories (an overnight/liquid
    fund "recovering" in a couple of days is definitionally meaningless — prod
    example: TRUST Overnight Fund - 2 Days topped this board) and `is_segregated`
    funds. Requires a REAL fall (max_drawdown >= 5%): the Index-funds bucket mixes
    debt index funds in (2nd live run: a CRISIL IBX AAA target-maturity fund
    "recovered" in 2 days from a rounding-sized dip) — recovery is only meaningful
    from a drawdown an investor would actually feel."""
    candidates = [
        f
        for f in funds
        if f.get("recovery_days") is not None
        and not f.get("is_segregated")
        and _leaderboard_is_growth_category(f.get("sebi_category"))
        and (f.get("max_drawdown_pct") or 0) >= 5.0
    ]

    def _key(f: dict) -> int:
        return f["recovery_days"]

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(f, metric_value=f["recovery_days"], metric_unit="days_recovery")
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


# ---------------------------------------------------------------------------
# Phase 3a boards (design doc §9b, decisions locked 2026-08-16) — hidden gems,
# future leaders, momentum, portfolio quality, cross-board AI spotlight.
# ---------------------------------------------------------------------------

_LEADERBOARD_HIDDEN_GEM_PERCENTILE = 0.25  # category top-quartile rank/total (§9b)
_LEADERBOARD_FUTURE_LEADER_PERCENTILE = 0.5  # category top-half rank/total (§9b)


def _build_leaderboard_hidden_gems(funds: list[dict]) -> list[dict]:
    """hidden_gems (§9b) — category top-quartile standing (rank/total <= 0.25)
    among funds with a below-median AUM in their OWN category (median computed
    over same-category funds that have an AUM at all; a fund with no AUM is
    excluded from both the median pool and the candidate pool — never treated
    as small). `is_segregated` excluded."""
    aum_by_cat: dict[str, list[float]] = defaultdict(list)
    for f in funds:
        if f.get("aum_crore") is not None:
            aum_by_cat[f["sebi_category"]].append(f["aum_crore"])
    median_aum_by_cat = {cat: statistics.median(vals) for cat, vals in aum_by_cat.items()}

    candidates = []
    for f in funds:
        if f.get("is_segregated") or f.get("aum_crore") is None:
            continue
        median_aum = median_aum_by_cat.get(f["sebi_category"])
        if median_aum is None or f["aum_crore"] >= median_aum:
            continue
        percentile = f["category_rank"] / f["category_total"]
        if percentile > _LEADERBOARD_HIDDEN_GEM_PERCENTILE:
            continue
        candidates.append({**f, "_percentile": percentile})

    def _key(f: dict) -> float:
        return f["_percentile"]

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(f, metric_value=None, metric_unit="gem")
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_future_leaders(funds: list[dict]) -> list[dict]:
    """future_leaders (§9b) — positive rank_delta funds already standing in the
    top half of their category (rank/total <= 0.5) — rising AND already decent,
    distinct from `movers_up` which is delta-only regardless of current
    standing."""
    candidates = [
        f
        for f in funds
        if f.get("rank_delta") is not None
        and f["rank_delta"] > 0
        and f["category_rank"] / f["category_total"] <= _LEADERBOARD_FUTURE_LEADER_PERCENTILE
    ]

    def _key(f: dict) -> int:
        return -f["rank_delta"]

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(f, metric_value=f["rank_delta"], metric_unit="rank_delta")
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_momentum(funds: list[dict]) -> list[dict]:
    """momentum (§9b) — rank_delta > 0 funds whose `contributing_signals` carry
    one of the compliance-locked 1Y/3Y "ahead of category peers" phrases
    (scoring/engine/signal_names.py, B58-f1). The engine computes no per-axis
    momentum band (models/mf.py:653) — this board narrates off the fund's OWN
    approved signal phrase instead, same discipline as `_champion_why`. Ties on
    rank_delta break by return_1y_pct descending (missing 1Y return sorts
    last, never treated as a winning tie-break)."""
    from dhanradar.scoring.engine.signal_names import SignalName, display

    ahead_phrases = frozenset(
        {
            display(SignalName.COHORT_1Y_AHEAD_SHORT_TRACK),
            display(SignalName.COHORT_1Y_AHEAD),
            display(SignalName.COHORT_3Y_AHEAD),
        }
    )
    candidates = [
        f
        for f in funds
        if f.get("rank_delta") is not None
        and f["rank_delta"] > 0
        and ahead_phrases & set(f.get("contributing_signals") or [])
    ]

    def _key(f: dict) -> tuple[int, float]:
        r1y = f.get("return_1y_pct")
        return (-f["rank_delta"], -r1y if r1y is not None else float("inf"))

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(f, metric_value=f["rank_delta"], metric_unit="rank_delta")
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_quality(funds: list[dict]) -> list[dict]:
    """quality (§9b) — funds whose `confidence_factors` (the engine's own named
    confidence-quality bands, W2/migration 0064 — never a numeric) show
    consistency=="high", ordered by Sharpe ratio descending. `is_segregated`
    excluded. data_coverage was DROPPED from the gate 2026-08-16: prod query
    showed it is uniformly "low" platform-wide (0 of ~8,300 ranked funds at
    high/medium — source-coverage gaps, not fund quality), so the two-factor
    gate matched nothing and the board shipped empty. Re-add it when the band
    has actual variance."""
    candidates = [
        f
        for f in funds
        if not f.get("is_segregated")
        and f.get("sharpe_ratio") is not None
        and (f.get("confidence_factors") or {}).get("consistency") == "high"
    ]

    def _key(f: dict) -> float:
        return -f["sharpe_ratio"]

    deduped = _dedupe_leaderboard_variants(candidates, _key)
    deduped.sort(key=_key)
    return [
        _leaderboard_fund_row(f, metric_value=f["sharpe_ratio"], metric_unit="sharpe_ratio")
        for f in deduped[:_LEADERBOARD_TOP_N]
    ]


def _build_leaderboard_ai_spotlight(boards: dict[str, list[dict]]) -> list[dict]:
    """ai_spotlight (§9b D2 — the "AI Recommended" rename) — funds appearing
    across the MOST other boards materialized this run: honest cross-board
    consensus, no AI call needed. A champions row counts its winner/runner_up
    isins. Pure function over the `boards` dict already built this run (no DB
    access, called AFTER every other board so it can see them all); requires
    >= 2 distinct-board appearances; ties break by top100 standing (better
    percentile first), then isin for determinism."""
    top100_rows = boards.get("top100", [])
    top100_position = {r["isin"]: i for i, r in enumerate(top100_rows)}

    counts: dict[str, int] = defaultdict(int)
    row_by_isin: dict[str, dict] = {}
    for rows in boards.values():
        seen_this_board: set[str] = set()
        for row in rows:
            fund_rows = []
            if "winner" in row or "runner_up" in row:  # champions row shape
                if row.get("winner"):
                    fund_rows.append(row["winner"])
                if row.get("runner_up"):
                    fund_rows.append(row["runner_up"])
            elif "isin" in row:  # plain FundRow shape
                fund_rows.append(row)
            for fund_row in fund_rows:
                isin = fund_row["isin"]
                row_by_isin.setdefault(isin, fund_row)
                if isin not in seen_this_board:
                    counts[isin] += 1
                    seen_this_board.add(isin)

    eligible = [isin for isin, n in counts.items() if n >= 2]

    def _key(isin: str) -> tuple[int, int, str]:
        return (-counts[isin], top100_position.get(isin, len(top100_rows) + 1), isin)

    eligible.sort(key=_key)
    return [
        _leaderboard_fund_row(row_by_isin[isin], metric_value=counts[isin], metric_unit="boards")
        for isin in eligible[:_LEADERBOARD_TOP_N]
    ]


# ---------------------------------------------------------------------------
# Phase 3b — manager_facts (§9b) — a NEW row shape (`leaderboard.manager_row`,
# never a plain FundRow): factual per-manager aggregates over
# fund_manager_history, current managers only (end_date IS NULL).
# ---------------------------------------------------------------------------

_LEADERBOARD_MANAGER_MIN_FUNDS = 2  # a 1-fund "manager" aggregate isn't meaningful
_LEADERBOARD_MANAGER_TOP_N = 6


def _manager_percentile_word(avg_percentile: float) -> str:
    """§9b — word-only aggregate quality (never the raw percentile number,
    non-neg #2): Strong = category top-quartile average standing, Good = top
    half, Fair = everything else."""
    if avg_percentile <= 0.25:
        return "Strong"
    if avg_percentile <= 0.5:
        return "Good"
    return "Fair"


def _build_leaderboard_manager_facts(manager_rows: list[dict], as_of_date: date) -> list[dict]:
    """manager_facts (§9b) — factual per-manager aggregate joined on
    `fund_manager_history.scheme_uid == mf_fund_ranks.isin` (current managers
    only, latest as_of).

    Name-string identity limitation (documented per §9b, not a bug in this
    builder): a manager is identified ONLY by exact `manager_name` text — two
    different people who share a name are merged, and the same person spelled
    two different ways across AMCs is split. No manager-entity resolution
    exists yet; coverage is ~13.5% of schemes (disclosed in the UI copy).

    `tenure_years` is computed relative to `as_of_date` (the leaderboard run's
    own as_of, not wall-clock "today" — keeps the builder pure/deterministic
    and testable, same convention as `_leaderboard_is_stale`'s injectable
    `today`). Requires >= `_LEADERBOARD_MANAGER_MIN_FUNDS` SCHEME_KEY-deduped
    funds under management. Output is the `leaderboard.manager_row` shape ONLY
    — manager_name/amc_name/funds_count/tenure_years/percentile_word/
    top_fund_name — no score, no success %, no stars, no raw percentile
    number (mf/serialization.py's allowlist enforces this a second time)."""

    def _percentile(r: dict) -> float:
        return r["category_rank"] / r["category_total"]

    by_manager: dict[str, list[dict]] = defaultdict(list)
    for r in manager_rows:
        by_manager[r["manager_name"]].append(r)

    scored: list[tuple[float, dict]] = []
    for name, rows in by_manager.items():
        deduped = _dedupe_leaderboard_variants(rows, _percentile)
        if len(deduped) < _LEADERBOARD_MANAGER_MIN_FUNDS:
            continue
        avg_percentile = sum(_percentile(r) for r in deduped) / len(deduped)
        deduped.sort(key=_percentile)
        top_fund = deduped[0]
        earliest_start = min(r["start_date"] for r in rows)
        tenure_years = round((as_of_date - earliest_start).days / 365.25, 1)
        amc_counts = Counter(r["amc_name"] for r in deduped if r.get("amc_name"))
        row = {
            "manager_name": name,
            "amc_name": amc_counts.most_common(1)[0][0] if amc_counts else None,
            "funds_count": len(deduped),
            "tenure_years": tenure_years,
            "percentile_word": _manager_percentile_word(avg_percentile),
            "top_fund_name": top_fund.get("fund_name_short") or top_fund.get("scheme_name"),
        }
        scored.append((avg_percentile, row))

    scored.sort(key=lambda pair: pair[0])
    return [row for _, row in scored[:_LEADERBOARD_MANAGER_TOP_N]]


def _build_leaderboard_hero(
    funds: list[dict],
    prev_by_isin: dict[str, dict],
    top100_rows: list[dict],
    live_board_count: int,
) -> dict:
    """hero (§5) — the 4 headline KPIs. funds_ranked/categories are scheme-deduped
    counts (SCHEME_KEY, founder rule — "every user/admin-facing fund count")."""
    funds_ranked = len({_leaderboard_scheme_key(f) for f in funds})
    categories = len({f["sebi_category"] for f in funds if f.get("sebi_category")})
    top_fund = top100_rows[0] if top100_rows else None

    deltas_by_cat: dict[str, list[int]] = defaultdict(list)
    for f in funds:
        prev = prev_by_isin.get(f["isin"])
        if prev is None or prev["sebi_category"] != f["sebi_category"]:
            continue
        delta = prev["rank"] - f["category_rank"]
        if delta > 0:
            deltas_by_cat[f["sebi_category"]].append(delta)
    trending_category = (
        max(deltas_by_cat, key=lambda c: sum(deltas_by_cat[c]) / len(deltas_by_cat[c]))
        if deltas_by_cat
        else None
    )

    return {
        "funds_ranked": funds_ranked,
        "categories": categories,
        "top_fund": top_fund,
        "trending_category": trending_category,
        "live_board_count": live_board_count,
    }


# ---------------------------------------------------------------------------
# V2 — deterministic takeaway sentences (2026-08-16). Pure template strings off a
# board's OWN already-materialized rows — no LLM call, nothing invented. The
# pipeline runs each sentence through the AI gateway's canonical advisory-verb
# screen (`_ADVISORY_RE`) before persisting, same defense-in-depth discipline as
# `screen_insights` for the S17 AI cards, even though this text is template-only.
# ---------------------------------------------------------------------------

# metric field each supported board reads its min/max headline number from.
_LEADERBOARD_TAKEAWAY_METRIC: dict[str, str] = {
    "perf_3y": "return_3y_pct",
    "sip_3y": "metric_value",  # sip_xirr_3y_pct isn't a FundRow field — only metric_value carries it
    "risk_drawdown": "max_drawdown_pct",
    "value_ter": "expense_ratio_pct",
}


def _leaderboard_dominant_category(rows: list[dict]) -> str | None:
    """Most common sebi_category among rows, with the canonical "X Scheme - "
    prefix (mf/taxonomy.py) stripped for plain-English display — e.g. "Equity
    Scheme - Large Cap Fund" -> "Large Cap" (the trailing " Fund" is stripped too,
    because every template appends the word "funds" — first live run printed
    "Overnight Fund funds"). None if no row carries a category."""
    cats = [r["sebi_category"] for r in rows if r.get("sebi_category")]
    if not cats:
        return None
    winner = Counter(cats).most_common(1)[0][0]
    display = winner.split(" Scheme - ", 1)[-1]
    return display.removesuffix(" Fund").removesuffix(" Funds")


def _leaderboard_takeaway(board_key: str, rows: list[dict]) -> str | None:
    """One plain-English educational takeaway sentence for a board, built purely
    from that board's own materialized `rows` — None for every unsupported
    board_key and for empty rows (never a fabricated sentence off no data)."""
    if not rows or board_key not in {*_LEADERBOARD_TAKEAWAY_METRIC, "momentum", "category_inflows"}:
        return None

    if board_key == "category_inflows":
        top = rows[0]
        if top.get("category") is None or top.get("net_flow_cr") is None:
            return None
        return (
            f"Investor money moved most into {top['category']} last month "
            f"(₹{top['net_flow_cr']:,.1f} crore net)."
        )

    dominant = _leaderboard_dominant_category(rows)
    if dominant is None:
        return None

    if board_key == "momentum":
        return f"{dominant} funds are climbing the rankings fastest this period."

    metric_field = _LEADERBOARD_TAKEAWAY_METRIC[board_key]
    values = [r[metric_field] for r in rows if r.get(metric_field) is not None]
    if not values:
        return None

    if board_key == "perf_3y":
        # "total returns" — the column is CUMULATIVE 3-year return, and live values
        # can be legitimately huge (Nippon Taiwan +319%, NAV-verified 2026-08-16);
        # the period words keep a big number honest instead of reading as annual.
        return (
            f"Most of the strongest 3-year performers right now are {dominant} funds, "
            f"with top 3-year total returns around {max(values):.1f}%."
        )
    if board_key == "sip_3y":
        return f"{dominant} funds lead the 3-year SIP boards, with top XIRRs around {max(values):.1f}%."
    if board_key == "risk_drawdown":
        return (
            f"The smallest recent falls among growth funds are around {min(values):.1f}% "
            f"— mostly {dominant} funds."
        )
    # value_ter — index dominance only claimed when strictly over half the rows are Index.
    # TER formatted 2dp: the cheapest funds charge 0.02%, which 1dp rounds to a
    # misleading "0.0%" (first live run).
    index_heavy = sum(1 for r in rows if "Index" in (r.get("sebi_category") or "")) > len(rows) / 2
    tail = "index funds dominate this board." if index_heavy else f"mostly {dominant} funds."
    return f"The lowest-cost funds charge about {min(values):.2f}% a year — {tail}"


@celery_app.task(name="dhanradar.tasks.mf.leaderboard_refresh")
def leaderboard_refresh() -> str:
    """Materializes ~18 public leaderboard boards + a hero summary row into
    mf_leaderboard_boards (Phase 1, docs/features/leaderboard-data-backend.md §4).
    Runs nightly 01:20 IST, after fund_events_refresh (01:15). Pure SELECTs over
    mf_fund_ranks/mf_funds/mf_fund_metrics/aum_history/mf_category_flows — never
    writes to any scoring/load-bearing table. Idempotent: upserts on
    (board_key, as_of_date).
    """
    try:
        return asyncio.run(_leaderboard_refresh_pipeline())
    except Exception:  # noqa: BLE001
        logger.exception("leaderboard_refresh pipeline error")
        return "leaderboard_refresh: failed — see worker logs"


async def _leaderboard_refresh_pipeline() -> str:
    from sqlalchemy import delete as sa_delete
    from sqlalchemy import func, select
    from sqlalchemy.dialects.postgresql import insert

    from dhanradar.db import TaskSessionLocal
    from dhanradar.models.mf import (
        MfAumHistory,
        MfCategoryFlows,
        MfFund,
        MfFundManagerHistory,
        MfFundMetrics,
        MfFundRanks,
        MfLeaderboardBoard,
        MfNavHistory,
    )

    run_id = str(uuid4())

    async with TaskSessionLocal() as db:
        latest_date = (
            await db.execute(select(func.max(MfFundRanks.as_of_date)))
        ).scalar_one_or_none()

    if latest_date is None:
        logger.warning("leaderboard_refresh: mf_fund_ranks is empty — skipping")
        return "leaderboard_refresh: skipped (mf_fund_ranks empty)"

    # STALENESS GUARD (design doc §4.1) — never publish off a stale ranking run; the
    # endpoint keeps serving the last good document (as_of surfaces the age).
    if _leaderboard_is_stale(latest_date):
        logger.warning(
            "leaderboard_refresh: latest mf_fund_ranks as_of_date %s is stale "
            "(> %d days old) — skipping publish",
            latest_date,
            _LEADERBOARD_STALE_DAYS,
        )
        return f"leaderboard_refresh: skipped (stale as_of_date={latest_date})"

    async with TaskSessionLocal() as db:
        prev_date = (
            await db.execute(
                select(MfFundRanks.as_of_date)
                .distinct()
                .where(MfFundRanks.as_of_date < latest_date)
                .order_by(MfFundRanks.as_of_date.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

        current_rows = (
            await db.execute(
                select(
                    MfFundRanks.isin,
                    MfFundRanks.sebi_category,
                    MfFundRanks.rank,
                    MfFundRanks.total_in_cat,
                    MfFundRanks.verb_label,
                    MfFundRanks.confidence_band,
                    MfFundRanks.contributing_signals,
                    # W2 (migration 0064) — quality board (§9b) gate: named confidence
                    # bands (consistency/data_coverage/...), never the numeric confidence.
                    MfFundRanks.confidence_factors,
                    MfFund.fund_name_short,
                    MfFund.scheme_name,
                    MfFund.amc_name,
                    MfFund.risk_o_meter,
                    MfFund.expense_ratio_pct,
                    MfFund.aum_crore,
                    MfFund.launch_date,
                    # DATA-ARTIFACT guard (data-quality hardening, 2026-08-16) — feeds
                    # _leaderboard_is_growth_category + the sip/consistency/recovery/
                    # wealth_creator board scoping below.
                    MfFund.is_segregated,
                    # Phase G — 3m is stored; 1d/1m are computed from the NAV maps below.
                    MfFundMetrics.return_3m_pct,
                    MfFundMetrics.return_1y_pct,
                    MfFundMetrics.return_3y_pct,
                    MfFundMetrics.return_5y_pct,
                    MfFundMetrics.sharpe_ratio,
                    MfFundMetrics.max_drawdown_pct,
                    MfFundMetrics.volatility_pct,
                    # Phase 2 batch metrics (migration 0081) — feed the 5 new boards.
                    # (since_launch_multiple is NOT a column here — computed below
                    # from the full mf_nav_history span, see multiples_by_isin.)
                    MfFundMetrics.rolling_1y_pct_positive,
                    MfFundMetrics.sip_xirr_3y_pct,
                    MfFundMetrics.sip_xirr_5y_pct,
                    MfFundMetrics.recovery_days,
                )
                .join(MfFund, MfFund.isin == MfFundRanks.isin)
                .outerjoin(MfFundMetrics, MfFundMetrics.isin == MfFundRanks.isin)
                .where(MfFundRanks.as_of_date == latest_date)
            )
        ).all()

        prev_rows: Sequence[Any] = []
        if prev_date is not None:
            prev_rows = (
                await db.execute(
                    select(
                        MfFundRanks.isin, MfFundRanks.sebi_category, MfFundRanks.rank, MfFundRanks.verb_label
                    ).where(MfFundRanks.as_of_date == prev_date)
                )
            ).all()

        # aum_history — two latest as_of_month rows per isin (window function, same
        # shape as _fund_events_refresh_pipeline's ter_change/aum_change diff above).
        aum_subq = select(
            MfAumHistory.isin,
            MfAumHistory.aum_crore,
            func.row_number()
            .over(partition_by=MfAumHistory.isin, order_by=MfAumHistory.as_of_month.desc())
            .label("rn"),
        ).subquery()
        aum_rows = (
            await db.execute(
                select(aum_subq.c.isin, aum_subq.c.aum_crore, aum_subq.c.rn).where(aum_subq.c.rn <= 2)
            )
        ).all()

        latest_flow_month = (
            await db.execute(select(func.max(MfCategoryFlows.period_month)))
        ).scalar_one_or_none()
        flow_rows_raw: Sequence[Any] = []
        if latest_flow_month is not None:
            flow_rows_raw = (
                await db.execute(
                    select(
                        MfCategoryFlows.scheme_category,
                        MfCategoryFlows.net_flow_cr,
                        MfCategoryFlows.period_month,
                    ).where(
                        MfCategoryFlows.period_month == latest_flow_month,
                        MfCategoryFlows.scheme_type == "Open ended Schemes",
                    )
                )
            ).all()

        # wealth_creator's TRUE since-launch span (design correction, §8) — first
        # and last ingested NAV row per isin over the FULL mf_nav_history table
        # (not the ~1900d-capped window _metrics_refresh_pipeline loads). Each
        # query is a single indexed scan of the (isin, nav_date) PK via DISTINCT
        # ON isin — cheap regardless of table size.
        # NAV-DISCONTINUITY scan (E-1, 2026-08-16 live review #2 — see the
        # _LEADERBOARD_NAV_JUMP_* constants' comment for the forensics). Full
        # mf_nav_history window scan — ~55 s measured in prod, acceptable once
        # nightly; the alternative (persisting a per-isin flag) is a schema
        # change this gate doesn't need yet.
        from sqlalchemy import text as sa_text

        discontinuity_rows = (
            await db.execute(
                sa_text(
                    """
                    WITH j AS (
                      SELECT isin, nav_date, nav,
                             lag(nav) OVER (PARTITION BY isin ORDER BY nav_date) AS pnav,
                             lag(nav_date) OVER (PARTITION BY isin ORDER BY nav_date) AS pdate
                      FROM mf.mf_nav_history)
                    SELECT DISTINCT isin FROM j
                    WHERE pnav > 0
                      AND nav_date - pdate <= :max_gap
                      AND (nav / pnav > :hi OR nav / pnav < :lo)
                    """
                ),
                {
                    "max_gap": _LEADERBOARD_NAV_JUMP_MAX_GAP_DAYS,
                    "hi": _LEADERBOARD_NAV_JUMP_HI,
                    "lo": _LEADERBOARD_NAV_JUMP_LO,
                },
            )
        ).all()

        first_nav_rows = (
            await db.execute(
                select(MfNavHistory.isin, MfNavHistory.nav_date, MfNavHistory.nav)
                .distinct(MfNavHistory.isin)
                .order_by(MfNavHistory.isin, MfNavHistory.nav_date.asc())
            )
        ).all()
        # Phase G — last TWO rows per isin (rn=1 feeds the freshness gate +
        # wealth_creator as before; rn=2 gives the 1-day return), plus the
        # newest row at/before as_of-30d for the 1-month return.
        last2_subq = select(
            MfNavHistory.isin,
            MfNavHistory.nav_date,
            MfNavHistory.nav,
            func.row_number()
            .over(partition_by=MfNavHistory.isin, order_by=MfNavHistory.nav_date.desc())
            .label("rn"),
        ).subquery()
        last2_nav_rows = (
            await db.execute(
                select(last2_subq.c.isin, last2_subq.c.nav_date, last2_subq.c.nav, last2_subq.c.rn).where(
                    last2_subq.c.rn <= 2
                )
            )
        ).all()
        month_ago_nav_rows = (
            await db.execute(
                select(MfNavHistory.isin, MfNavHistory.nav_date, MfNavHistory.nav)
                .where(MfNavHistory.nav_date <= latest_date - timedelta(days=30))
                .distinct(MfNavHistory.isin)
                .order_by(MfNavHistory.isin, MfNavHistory.nav_date.desc())
            )
        ).all()

        # manager_facts (Phase 3b, §9b) — current managers only (end_date IS
        # NULL), joined on scheme_uid == isin against THIS run's latest
        # mf_fund_ranks (same latest_date every other board reads).
        manager_rows_raw = (
            await db.execute(
                select(
                    MfFundManagerHistory.manager_name,
                    MfFundManagerHistory.start_date,
                    MfFundRanks.isin,
                    MfFundRanks.rank,
                    MfFundRanks.total_in_cat,
                    MfFund.fund_name_short,
                    MfFund.scheme_name,
                    MfFund.amc_name,
                )
                .join(MfFundRanks, MfFundRanks.isin == MfFundManagerHistory.scheme_uid)
                .join(MfFund, MfFund.isin == MfFundRanks.isin)
                .where(
                    MfFundManagerHistory.end_date.is_(None),
                    MfFundRanks.as_of_date == latest_date,
                )
            )
        ).all()

    # --- normalize into plain, JSON-safe dicts (Decimal -> float, date -> isoformat)
    # -- everything below this line is PURE / DB-independent (unit-testable as such).
    prev_by_isin = {
        r.isin: {"rank": r.rank, "sebi_category": r.sebi_category, "verb_label": r.verb_label}
        for r in prev_rows
    }

    funds: list[dict] = []
    for r in current_rows:
        prev = prev_by_isin.get(r.isin)
        rank_delta = (
            prev["rank"] - r.rank
            if prev is not None and prev["sebi_category"] == r.sebi_category
            else None
        )
        funds.append(
            {
                "isin": r.isin,
                "fund_name_short": r.fund_name_short,
                "scheme_name": r.scheme_name,
                "amc_name": r.amc_name,
                "sebi_category": r.sebi_category,
                "verb_label": r.verb_label,
                "confidence_band": r.confidence_band,
                "category_rank": r.rank,
                "category_total": r.total_in_cat,
                "rank_delta": rank_delta,
                "riskometer": r.risk_o_meter,
                # Phase G — 1d/1m filled from the NAV maps after this loop.
                "return_1d_pct": None,
                "return_1m_pct": None,
                "return_3m_pct": float(r.return_3m_pct) if r.return_3m_pct is not None else None,
                "return_1y_pct": r.return_1y_pct,
                "return_3y_pct": r.return_3y_pct,
                "return_5y_pct": float(r.return_5y_pct) if r.return_5y_pct is not None else None,
                "expense_ratio_pct": float(r.expense_ratio_pct)
                if r.expense_ratio_pct is not None
                else None,
                "aum_crore": float(r.aum_crore) if r.aum_crore is not None else None,
                "sharpe_ratio": r.sharpe_ratio,
                "max_drawdown_pct": r.max_drawdown_pct,
                "volatility_pct": r.volatility_pct,
                "launch_date": r.launch_date,
                "contributing_signals": r.contributing_signals or [],
                # quality board (§9b) filter key only — not in
                # _LEADERBOARD_FUND_FIELDS, never reaches the client.
                "confidence_factors": r.confidence_factors or {},
                # Phase 2 batch metrics (migration 0081) — not in
                # _LEADERBOARD_FUND_FIELDS (board value travels via metric_value
                # only); used purely as sort/filter keys by the builders below.
                "rolling_1y_pct_positive": r.rolling_1y_pct_positive,
                "sip_xirr_3y_pct": r.sip_xirr_3y_pct,
                "sip_xirr_5y_pct": r.sip_xirr_5y_pct,
                "recovery_days": r.recovery_days,
                # Data-quality hardening (2026-08-16) — not in _LEADERBOARD_FUND_FIELDS
                # (internal filter key only, never reaches the client).
                "is_segregated": bool(r.is_segregated),
            }
        )
    # UNIVERSE-LEVEL segregated exclusion (2026-08-16 live review, root-cause fix):
    # a side-pocket's flat NAV makes it a vacuous "winner" on any board it can
    # reach (a Segregated Portfolio 1 topped risk_drawdown at 0.0% after the
    # growth-scope fix). Side pockets are not investable schemes — no board,
    # count, or takeaway should ever include one. The per-builder is_segregated
    # guards stay as belt-and-braces. The NAME check backs up the DB flag: the
    # flag derivation missed AMC naming variants (UTI "( Segregated - date )")
    # until 2026-08-16 and stored flags lag until the next nav_daily_fetch
    # re-derives them.
    funds = [
        f
        for f in funds
        if not f["is_segregated"]
        and not _scheme_name_is_segregated(f.get("scheme_name") or "")
        # E-2 (2026-08-16 live review #2) — unclaimed transitory pots are not
        # investable products; same universe-level rationale as side pockets.
        and not _fund_name_is_unclaimed(f)
    ]
    # E-1 — NAV-series discontinuity gate (see the scan query above): a series
    # with a >±50% single-step jump produces garbage returns no matter which
    # board reads it; excluded at the universe level like freshness below.
    discontinuity_isins = {r.isin for r in discontinuity_rows}
    pre_discontinuity_count = len(funds)
    funds = [f for f in funds if f["isin"] not in discontinuity_isins]
    logger.info(
        "leaderboard universe: %d of %d funds dropped by NAV-discontinuity gate",
        pre_discontinuity_count - len(funds),
        pre_discontinuity_count,
    )
    # UNIVERSE-LEVEL NAV-freshness gate (2026-08-16 live review, root-cause fix):
    # dead NAV series (wound-up schemes, discontinued plans) carry metrics anchored
    # to their own last NAV — however old — and top "current" boards with numbers
    # no investor can act on (see _LEADERBOARD_MAX_NAV_AGE_DAYS). last_nav_by_isin
    # is built here (it already existed for wealth_creator's multiples below).
    last_nav_by_isin = {r.isin: (r.nav_date, float(r.nav)) for r in last2_nav_rows if r.rn == 1}
    prev_nav_by_isin = {r.isin: (r.nav_date, float(r.nav)) for r in last2_nav_rows if r.rn == 2}
    month_ago_nav_by_isin = {r.isin: (r.nav_date, float(r.nav)) for r in month_ago_nav_rows}
    pre_freshness_count = len(funds)
    funds = [
        f
        for f in funds
        if _leaderboard_nav_is_fresh(last_nav_by_isin.get(f["isin"], (None, 0.0))[0], latest_date)
    ]
    logger.info(
        "leaderboard universe: %d of %d funds dropped by NAV-freshness gate (> %d days)",
        pre_freshness_count - len(funds),
        pre_freshness_count,
        _LEADERBOARD_MAX_NAV_AGE_DAYS,
    )
    # Phase G — 1d/1m returns from the NAV maps (gap-guarded, None when the
    # series can't honestly support the window; see _nav_window_return_pct).
    for f in funds:
        last = last_nav_by_isin.get(f["isin"])
        f["return_1d_pct"] = _nav_window_return_pct(last, prev_nav_by_isin.get(f["isin"]), max_gap_days=7)
        f["return_1m_pct"] = _nav_window_return_pct(last, month_ago_nav_by_isin.get(f["isin"]), max_gap_days=45)
    funds_by_isin = {f["isin"]: f for f in funds}

    # wealth_creator's TRUE since-launch multiples (design correction, §8) —
    # first/last ingested NAV row per isin from the FULL mf_nav_history query
    # above, run through the pure `_since_launch_multiple` helper.
    first_nav_by_isin = {r.isin: (r.nav_date, float(r.nav)) for r in first_nav_rows}
    multiples_by_isin: dict[str, float] = {}
    for isin, (first_date, first_nav) in first_nav_by_isin.items():
        last = last_nav_by_isin.get(isin)
        if last is None:
            continue
        last_date, last_nav = last
        multiple = _since_launch_multiple(first_date, first_nav, last_date, last_nav)
        if multiple is not None:
            multiples_by_isin[isin] = multiple

    aum_by_isin: dict[str, dict[int, float]] = defaultdict(dict)
    for r in aum_rows:
        aum_by_isin[r.isin][r.rn] = float(r.aum_crore)
    aum_pairs = {
        isin: (vals[1], vals[2]) for isin, vals in aum_by_isin.items() if 1 in vals and 2 in vals
    }

    flow_rows = [
        {
            "scheme_category": r.scheme_category,
            "net_flow_cr": float(r.net_flow_cr) if r.net_flow_cr is not None else None,
            "period_month": r.period_month.isoformat(),
        }
        for r in flow_rows_raw
    ]

    manager_rows = [
        {
            "manager_name": r.manager_name,
            "start_date": r.start_date,
            "isin": r.isin,
            "category_rank": r.rank,
            "category_total": r.total_in_cat,
            "fund_name_short": r.fund_name_short,
            "scheme_name": r.scheme_name,
            "amc_name": r.amc_name,
        }
        for r in manager_rows_raw
    ]

    # No-silent-caps logging (data-quality hardening, 2026-08-16, §4 of this change)
    # — one line per hardened board BEFORE the guards run, so a regression (a spike
    # in segregated/non-growth/implausible candidates) is visible in the worker log.
    _leaderboard_log_hardening_exclusions(
        "sip_3y",
        [f for f in funds if f.get("sip_xirr_3y_pct") is not None],
        metric_key="sip_xirr_3y_pct",
        max_pct=_LEADERBOARD_MAX_SIP_XIRR_PCT,
    )
    _leaderboard_log_hardening_exclusions(
        "sip_5y",
        [f for f in funds if f.get("sip_xirr_5y_pct") is not None],
        metric_key="sip_xirr_5y_pct",
        max_pct=_LEADERBOARD_MAX_SIP_XIRR_PCT,
    )
    _leaderboard_log_hardening_exclusions(
        "sip_consistency",
        [
            f
            for f in funds
            if f.get("rolling_1y_pct_positive") is not None and f.get("return_3y_pct") is not None
        ],
    )
    _leaderboard_log_hardening_exclusions(
        "risk_recovery", [f for f in funds if f.get("recovery_days") is not None]
    )
    _leaderboard_log_hardening_exclusions(
        "wealth_creator",
        [f for f in funds if f["isin"] in multiples_by_isin],
        check_growth=False,
    )

    top100_rows = _build_leaderboard_top100(funds)
    # V1 category-context (2026-08-16) — computed once, threaded into the 4
    # builders whose rows display one of `_LEADERBOARD_CATEGORY_AVG_METRICS`.
    category_means = _leaderboard_category_means(funds)
    boards: dict[str, list[dict]] = {
        "top100": top100_rows,
        "champions": _build_leaderboard_champions(funds, category_means),
        "perf_1y": _build_leaderboard_perf_rail(funds, "return_1y_pct", "pct_1y", category_means),
        "perf_3y": _build_leaderboard_perf_rail(funds, "return_3y_pct", "pct_3y", category_means),
        "perf_5y": _build_leaderboard_perf_rail(funds, "return_5y_pct", "pct_5y", category_means),
        "risk_lowest": _build_leaderboard_risk_lowest(funds),
        "risk_drawdown": _build_leaderboard_risk_drawdown(funds),
        "risk_sharpe": _build_leaderboard_risk_sharpe(funds),
        "value_ter": _build_leaderboard_value_ter(funds, category_means),
        "value_efficiency": _build_leaderboard_value_efficiency(funds),
        "value_index": _build_leaderboard_value_index(funds),
        "movers_up": _build_leaderboard_movers(funds, prev_by_isin, direction="up"),
        "movers_down": _build_leaderboard_movers(funds, prev_by_isin, direction="down"),
        "label_upgrades": _build_leaderboard_label_upgrades(funds, prev_by_isin),
        "top10_entries": _build_leaderboard_top10_entries(funds, prev_by_isin),
        "aum_growth": _build_leaderboard_aum_growth(funds_by_isin, aum_pairs),
        "category_inflows": _build_leaderboard_category_inflows(flow_rows),
        "amc_facts": _build_leaderboard_amc_facts(funds),
        # Phase 2 (migration 0081, leaderboard-data-backend.md §8) — 5 new boards.
        "wealth_creator": _build_leaderboard_wealth_creator(funds, multiples_by_isin),
        "sip_3y": _build_leaderboard_sip_rail(funds, "sip_xirr_3y_pct", category_means),
        "sip_5y": _build_leaderboard_sip_rail(funds, "sip_xirr_5y_pct", category_means),
        "sip_consistency": _build_leaderboard_sip_consistency(funds),
        # sip_beginner (D4, 2026-08-16) — published-rule educational rail, S6 4th slot.
        "sip_beginner": _build_leaderboard_sip_beginner(funds, category_means),
        "risk_recovery": _build_leaderboard_risk_recovery(funds),
        # Phase 3a (design doc §9b) — 4 new boards.
        "hidden_gems": _build_leaderboard_hidden_gems(funds),
        "future_leaders": _build_leaderboard_future_leaders(funds),
        "momentum": _build_leaderboard_momentum(funds),
        "quality": _build_leaderboard_quality(funds),
        # V3 (founder 2026-08-16) — ADDITIVE three-lenses view; the perf/risk/
        # value rails it complements stay untouched.
        "three_lens": _build_leaderboard_three_lens(funds),
    }
    # ai_spotlight (§9b D2) is built LAST — it counts appearances across every
    # board already in `boards` above (never counts itself).
    boards["ai_spotlight"] = _build_leaderboard_ai_spotlight(boards)
    # manager_facts (Phase 3b, §9b) — a distinct row shape (no isin key at the
    # top level of a manager row), fed by its own query above, not `funds`.
    boards["manager_facts"] = _build_leaderboard_manager_facts(manager_rows, latest_date)

    # ai_insights (S17, Phase 3c, §9b) — governed AI-gateway consumer, best-effort:
    # a gateway/model failure NEVER blocks the other boards. Capped with wait_for
    # (report-commentary pattern); `screen_insights` is the second advisory-verb
    # screen BEFORE persist (defense in depth, non-neg #1, mirrors mood/service).
    # The board row is written only on success — an absent board keeps the
    # frontend Preview sample.
    try:
        from dhanradar.ai_gateway.gateway import OpenRouterGateway
        from dhanradar.mf.leaderboard_insights import (
            generate_leaderboard_insights,
            link_insights,
            screen_insights,
        )

        # 60 s (not the report-commentary 12 s): nightly batch, no user waiting.
        # Free-tier latency is spiky — 2026-08-16 live runs saw one success at
        # ~20 s then two straight >30 s stalls (slow model + 429 fallback
        # retries), so the cap leaves room for one stall plus a pool fallback.
        _insights_cap_s = 60.0
        insight_texts = screen_insights(
            await asyncio.wait_for(
                generate_leaderboard_insights(
                    OpenRouterGateway(), boards=boards, as_of=latest_date
                ),
                timeout=_insights_cap_s,
            )
        )
        if insight_texts:
            # Entity links (2026-08-16) — deterministic post-hoc matching against
            # the exact names the prompt carried; the model never emits a link.
            boards["ai_insights"] = link_insights(insight_texts, boards)
    except TimeoutError:
        logger.warning(
            "leaderboard_refresh: ai_insights timed out after %.0f s — board skipped",
            _insights_cap_s,
        )
    except Exception:  # noqa: BLE001 — insights are best-effort spillover
        logger.exception("leaderboard_refresh: ai_insights failed — board skipped")

    hero = _build_leaderboard_hero(funds, prev_by_isin, top100_rows, live_board_count=len(boards))

    # V2 takeaway sentences (2026-08-16) — pure template, screened through the
    # gateway's canonical advisory-verb regex before persist (defense in depth,
    # non-neg #1 — same discipline as `screen_insights` for the S17 AI cards even
    # though no LLM is involved here). A hit drops the sentence and logs, never
    # blocks the board's rows.
    from dhanradar.ai_gateway.quality import _ADVISORY_RE

    payload_rows = []
    for key, rows in boards.items():
        board_payload: dict[str, Any] = {"rows": rows}
        takeaway = _leaderboard_takeaway(key, rows)
        if takeaway is not None and _ADVISORY_RE.search(takeaway):
            logger.error("leaderboard_refresh: advisory verb in %s takeaway — dropped", key)
            takeaway = None
        if takeaway is not None:
            board_payload["takeaway"] = takeaway
        payload_rows.append(
            {"board_key": key, "as_of_date": latest_date, "payload": board_payload, "source_run_id": run_id}
        )
    payload_rows.append(
        {"board_key": "hero", "as_of_date": latest_date, "payload": hero, "source_run_id": run_id}
    )

    # Bulk upsert — idempotent on (board_key, as_of_date) PK, same convention as the
    # mf_fund_ranks upsert in _compute_market_ranks_pipeline above.
    async with TaskSessionLocal() as db:
        stmt = (
            insert(MfLeaderboardBoard)
            .values(payload_rows)
            .on_conflict_do_update(
                index_elements=["board_key", "as_of_date"],
                set_={
                    "payload": insert(MfLeaderboardBoard).excluded.payload,
                    "source_run_id": insert(MfLeaderboardBoard).excluded.source_run_id,
                    "computed_at": func.now(),
                },
            )
        )
        await db.execute(stmt)
        # Retention ships with the writer (RCA 2026-08-04 manual-ingest disk blowup):
        # keep 90 days of board history, prune the rest in the same transaction.
        await db.execute(
            sa_delete(MfLeaderboardBoard).where(
                MfLeaderboardBoard.as_of_date < latest_date - timedelta(days=90)
            )
        )
        await db.commit()

    summary = f"leaderboard_refresh: {len(payload_rows)} boards written for as_of_date={latest_date}"
    logger.info(summary)
    return summary


@celery_app.task(name="dhanradar.tasks.mf.monthly_rescore_plus_users")
def monthly_rescore_plus_users() -> str:
    """Re-score every Plus user's current holdings from the latest NAV without
    requiring a re-upload.  Writes label history + portfolio snapshot (Plus only).
    Free users are skipped — no history rows, no snapshot.  Wired to the beat
    schedule (1st of month, 03:00 IST).
    """
    try:
        return asyncio.run(_monthly_rescore())
    except Exception:  # noqa: BLE001
        logger.exception("monthly_rescore_plus_users pipeline error")
        return "monthly_rescore: failed — see worker logs"


async def _monthly_rescore() -> str:
    from sqlalchemy import select

    from dhanradar.compliance.constants import DISCLAIMER_VERSION
    from dhanradar.db import admin_task_session
    from dhanradar.deps import is_plus
    from dhanradar.mf import history as mf_history
    from dhanradar.mf.snapshot import CashFlow as _CashFlow
    from dhanradar.mf.snapshot import Holding as _Holding
    from dhanradar.models.mf import MfFund, MfPortfolio, MfUserHolding
    from dhanradar.notifications import service as notif_service
    from dhanradar.redis_client import get_redis
    from dhanradar.scoring.engine import RatingEngine

    rengine = RatingEngine()
    today = date.today()
    redis = get_redis()

    async with admin_task_session() as db:
        # All distinct (portfolio, isin) pairs that currently have holdings.
        pid_isin_rows = (
            await db.execute(select(MfUserHolding.portfolio_id, MfUserHolding.isin).distinct())
        ).all()
        isins_by_pid: dict[str, set[str]] = {}
        raw_pids: list[Any] = []  # native UUIDs for the owner query — no str round-trip
        for pid_raw, isin_raw in pid_isin_rows:
            key = str(pid_raw)
            if key not in isins_by_pid:
                raw_pids.append(pid_raw)
            isins_by_pid.setdefault(key, set()).add(isin_raw)
        portfolio_ids = list(isins_by_pid)

        # B58-f2: build the peer-cohort context ONCE per run, over the union of
        # Plus portfolios' holdings — not per portfolio inside the loop (the
        # build re-fetched the same category peer NAV sets for every portfolio).
        # Peer loads stay chunked (B63).  A portfolio that turns Plus mid-run is
        # absent from the union and scores without category flags this month —
        # the same honest fail-safe as an uncategorized fund.
        owner_rows = (
            await db.execute(
                select(MfPortfolio.id, MfPortfolio.user_id).where(MfPortfolio.id.in_(raw_pids))
            )
        ).all()
        uid_by_pid = {str(r[0]): str(r[1]) for r in owner_rows}
        plus_by_uid: dict[str, bool] = {}
        for uid in set(uid_by_pid.values()):
            plus_by_uid[uid] = await is_plus(uid, db)
        plus_isins: set[str] = set()
        for pid, uid in uid_by_pid.items():
            if plus_by_uid.get(uid):
                plus_isins |= isins_by_pid[pid]
        cohort_ctx = (
            await _build_cohort_context(db, sorted(plus_isins), as_of=today)
            if plus_isins
            else _EMPTY_COHORT_CONTEXT
        )

    rescored = 0

    for pid in portfolio_ids:
        try:
            async with admin_task_session() as db:
                # Resolve the owning user_id + portfolio name for this portfolio.
                port_row = (
                    await db.execute(
                        select(MfPortfolio.user_id, MfPortfolio.name).where(
                            MfPortfolio.id == pid  # type: ignore[arg-type]
                        )
                    )
                ).first()
                if port_row is None:
                    continue
                uid = str(port_row[0])
                portfolio_name: str = port_row[1] or ""

                if not await is_plus(uid, db):
                    continue  # Free users — no history/snapshot written.

                # Load holding rows for this portfolio.
                holding_rows = (
                    (
                        await db.execute(
                            select(MfUserHolding).where(
                                MfUserHolding.portfolio_id == pid  # type: ignore[arg-type]
                            )
                        )
                    )
                    .scalars()
                    .all()
                )

                if not holding_rows:
                    continue

                isins = [h.isin for h in holding_rows]
                nav_series, latest_nav = await _load_nav_series(db, isins)
                # Category-relative label inputs — pure lookup against the
                # run-level cohort context built before the loop (B58-f2).
                cohort = _relative_from_context(cohort_ctx, isins)

                # Batch-fetch scheme names for alert copy (never scores or numerics).
                scheme_rows = await db.execute(
                    select(MfFund.isin, MfFund.scheme_name).where(MfFund.isin.in_(isins))
                )
                scheme_by_isin: dict[str, str] = {i: n for i, n in scheme_rows.all()}

                # Score each fund via the bridge (never recompute the engine directly).
                for h_row in holding_rows:
                    isin = h_row.isin
                    signals = compute_fund_signals(
                        isin, nav_series.get(isin, []), category_relative=cohort.get(isin)
                    )
                    result = await score_fund(rengine, signals)
                    await upsert_user_fund_score(db, uid, result, pid)

                    new_label = result.verb_label.value
                    prior_label = await mf_history.get_prior_label(db, pid, isin, today)

                    inserted = await mf_history.append_score_history(
                        db,
                        user_id=uid,
                        result=result,
                        snapshot_date=today,
                        source="monthly_rescore",
                        portfolio_id=pid,
                    )

                    # Enqueue educational label-change alert (best-effort).
                    # Guard: inserted=True (real new row) + prior exists + label changed.
                    # The inserted guard makes alerts idempotent: a beat re-run on the
                    # same day returns inserted=False and skips the enqueue entirely.
                    if inserted and prior_label is not None and prior_label != new_label:
                        payload = {
                            "scheme_name": scheme_by_isin.get(isin, "A fund in your portfolio"),
                            "portfolio_name": portfolio_name,
                            "prior_label": prior_label,
                            "new_label": new_label,
                            "isin": isin,
                            "confidence_band": result.confidence_band.value,
                            # Stamp the in-force disclaimer version at GENERATION so the
                            # B26 deliver-seam audit ties to what was served, not the live
                            # constant at drain time (Tier-B audit-integrity fix).
                            "disclaimer_version": DISCLAIMER_VERSION,
                        }
                        for ch in ("telegram", "email"):
                            try:
                                await notif_service.publish_notification(
                                    redis, uid, ch, "mf_label_change", payload
                                )
                            except Exception:  # noqa: BLE001 — alert is best-effort; never abort rescore
                                # user_ref is hashed (never the raw uid in logs).
                                _slog.warning(
                                    "label_change_alert_enqueue_failed",
                                    user_ref=hash_user_ref(str(uid)),
                                    isin=isin,
                                    ch=ch,
                                )

                # Build snapshot from current holdings + latest NAV.
                holdings: list[_Holding] = []
                for h_row in holding_rows:
                    nav = latest_nav.get(h_row.isin)
                    current_value = float(h_row.units) * nav if nav is not None else 0.0
                    invested = (
                        float(h_row.invested_amount) if h_row.invested_amount is not None else 0.0
                    )
                    holdings.append(
                        _Holding(
                            isin=h_row.isin,
                            units=float(h_row.units),
                            invested_amount=invested,
                            current_value=current_value,
                            category="uncategorized",
                            cashflows=[_CashFlow(when=today, amount=current_value)],
                        )
                    )

                snap = build_snapshot(holdings)

                # The rescore builds Holdings with a single cashflow
                # (current_value as of today).  xirr() requires ≥2 cashflows, so
                # snap.xirr_pct is always None here — the transaction ledger that
                # would supply the purchase/SIP flows is not yet built.
                # PRESERVE the most recently-computed xirr_pct from the DB rather
                # than writing NULL and clobbering the value computed at CAS-upload
                # time.  This is the correct carry-forward until the transaction
                # ledger exists (Path-B / ADR-0037).
                if snap.xirr_pct is None:
                    from dataclasses import replace as _dc_replace

                    from sqlalchemy import select as _select

                    from dhanradar.models.mf import MfPortfolioSnapshot as _MfSnap

                    prior_xirr_row = (
                        await db.execute(
                            _select(_MfSnap.xirr_pct)
                            .where(_MfSnap.portfolio_id == pid)  # type: ignore[arg-type]
                            .order_by(_MfSnap.snapshot_date.desc())
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if prior_xirr_row is not None:
                        snap = _dc_replace(snap, xirr_pct=float(prior_xirr_row))

                await mf_history.persist_portfolio_snapshot(
                    db,
                    user_id=uid,
                    snapshot_date=today,
                    snap=snap,
                    portfolio_id=pid,
                )
                rescored += 1

        except Exception:  # noqa: BLE001 — one bad portfolio never aborts the beat
            logger.exception("monthly_rescore: failed for portfolio_id=%s", pid)
            continue

    summary = f"monthly_rescore: rescored {rescored} Plus users"
    logger.info(summary)
    return summary


@celery_app.task(name="dhanradar.tasks.mf.reap_stuck_cas_jobs")
def reap_stuck_cas_jobs() -> str:
    """Beat task: mark CAS jobs that have been in a non-terminal status for more
    than 10 minutes as failed with the opaque code 'stuck_timeout'.

    Safe to run every few minutes — idempotent (WHERE completed_at IS NULL guards
    against re-touching already-terminal rows).  Also clears each reaped job's Redis
    dedup key so a clean re-upload reprocesses (uses the existing service.dedup_clear
    helper, which expects (user_id, portfolio_id, source_hash) — all present on the
    MfCasJob row).
    """
    try:
        return asyncio.run(_reap_stuck_cas_jobs())
    except Exception:  # noqa: BLE001
        logger.exception("reap_stuck_cas_jobs pipeline error")
        return "reap_stuck_cas_jobs: failed — see worker logs"


async def _reap_stuck_cas_jobs() -> str:
    from sqlalchemy import select, update

    from dhanradar.db import admin_task_session
    from dhanradar.models.mf import MfCasJob
    from dhanradar.redis_client import get_redis

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=10)  # noqa: UP017 — matches pre-existing style

    async with admin_task_session() as db:
        # SELECT the rows we are about to reap so we can clear their dedup keys.
        result = await db.execute(
            select(
                MfCasJob.job_id, MfCasJob.user_id, MfCasJob.portfolio_id, MfCasJob.source_hash
            ).where(
                MfCasJob.status.in_(["queued", "parsing", "scoring"]),
                MfCasJob.created_at < cutoff,
                MfCasJob.completed_at.is_(None),
            )
        )
        rows = result.all()

        if not rows:
            _slog.debug("reap_stuck_cas_jobs: nothing to reap")
            return "reaped 0 stuck jobs"

        job_ids = [str(r.job_id) for r in rows]

        # Bulk UPDATE to 'failed' / 'stuck_timeout' in one statement.
        await db.execute(
            update(MfCasJob)
            .where(MfCasJob.job_id.in_(job_ids))  # type: ignore[arg-type]
            .values(status="failed", error_message="stuck_timeout")
        )
        await db.commit()

    # Best-effort: clear Redis dedup keys so re-upload reprocesses cleanly.
    # Runs OUTSIDE the DB session (Redis is independent; a failure here is non-fatal).
    try:
        redis = get_redis()
        for r in rows:
            if r.portfolio_id is not None:
                await service.dedup_clear(
                    redis,
                    str(r.user_id),
                    str(r.portfolio_id),
                    r.source_hash,
                )
    except Exception:  # noqa: BLE001 — dedup clear is best-effort; reaper result is already committed
        logger.warning("reap_stuck_cas_jobs: Redis dedup_clear failed (non-fatal)", exc_info=True)

    n = len(rows)
    _slog.info("reap_stuck_cas_jobs: reaped", count=n, job_ids=job_ids)
    return f"reaped {n} stuck jobs"


@celery_app.task(name="dhanradar.tasks.mf.daily_portfolio_refresh")
def daily_portfolio_refresh() -> str:
    """Rebuild cached reports for every portfolio that has been uploaded at least once.

    Runs at 01:30 IST — after nav_daily_fetch (23:30) and mf_metrics_refresh (00:15)
    so current_value reflects today's NAV. Users who log in after this task has run
    see a fresh portfolio without re-uploading their CAS statement.
    """
    try:
        return asyncio.run(_daily_portfolio_refresh_pipeline())
    except Exception:
        logger.exception("daily_portfolio_refresh pipeline error")
        return "daily_portfolio_refresh: failed — see worker logs"


async def _daily_portfolio_refresh_pipeline() -> str:
    from sqlalchemy import select

    from dhanradar.db import admin_task_session
    from dhanradar.models.mf import MfPortfolio
    from dhanradar.redis_client import get_redis

    redis = get_redis()
    refreshed = 0
    failed = 0

    async with admin_task_session() as db:
        portfolios = (
            (await db.execute(select(MfPortfolio).where(MfPortfolio.latest_job_id.isnot(None))))
            .scalars()
            .all()
        )

        for portfolio in portfolios:
            try:
                job_id = str(portfolio.latest_job_id)
                portfolio_id = str(portfolio.id)
                # Invalidate the stale cache so rebuild_report_from_db writes fresh data.
                await redis.delete(f"{service._REPORT_PREFIX}{job_id}")
                await service.rebuild_report_from_db(
                    job_id=job_id, portfolio_id=portfolio_id, redis=redis, db=db
                )
                refreshed += 1
            except Exception:
                logger.exception(
                    "daily_portfolio_refresh: failed for portfolio_id=%s", portfolio.id
                )
                failed += 1

    return f"daily_portfolio_refresh: refreshed={refreshed} failed={failed}"


@celery_app.task(name="dhanradar.tasks.mf.purge_cas_files")
def purge_cas_files() -> str:
    """24h backstop: delete any raw CAS file older than the TTL (anti-pattern guard)."""
    import tempfile

    d = os.path.join(tempfile.gettempdir(), "dhanradar_cas")
    if not os.path.isdir(d):
        return "purge: no dir"
    now = time.time()
    removed = 0
    for name in os.listdir(d):
        fp = os.path.join(d, name)
        try:
            if os.path.isfile(fp) and (now - os.path.getmtime(fp)) > _UPLOAD_TTL_SECONDS:
                os.remove(fp)
                removed += 1
        except OSError:
            pass
    return f"purge: removed {removed}"


@celery_app.task(name="dhanradar.tasks.mf.mf_fund_metadata_backfill")
def mf_fund_metadata_backfill() -> str:
    """One-shot backfill: stamp plan_type, option_type, is_segregated, launch_date on all MfFund rows.

    NOT in the beat schedule — invoke manually via Celery CLI or admin panel.
    """
    try:
        return asyncio.run(_mf_fund_metadata_backfill_pipeline())
    except Exception:  # noqa: BLE001
        logger.exception("mf_fund_metadata_backfill pipeline error")
        return "mf_fund_metadata_backfill: failed — see worker logs"


async def _mf_fund_metadata_backfill_pipeline() -> str:
    from sqlalchemy import func as sa_func
    from sqlalchemy import select, text

    from dhanradar.db import TaskSessionLocal
    from dhanradar.models.mf import MfFund, MfNavHistory

    _CHUNK = 500

    # Core-level text() UPDATE avoids the "ORM Bulk UPDATE by Primary Key" path
    # that SQLAlchemy takes for update(Model) + list-of-params, which would require
    # the PK column name in every params dict instead of the bindparam alias.
    update_stmt = text(
        "UPDATE mf.mf_funds"
        " SET plan_type = :b_plan_type, option_type = :b_option_type,"
        " fund_name_short = :b_fund_name_short, idcw_frequency = :b_idcw_frequency,"
        " is_segregated = :b_is_segregated, launch_date = :b_launch_date"
        " WHERE isin = :b_isin"
    )

    async with TaskSessionLocal() as db:
        min_date_rows = (
            await db.execute(
                select(
                    MfNavHistory.isin, sa_func.min(MfNavHistory.nav_date).label("min_date")
                ).group_by(MfNavHistory.isin)
            )
        ).all()
        min_date_map: dict[str, Any] = {r.isin: r.min_date for r in min_date_rows}

        # Select only scalar columns — avoids loading ORM instances into the identity map,
        # which would conflict with the subsequent bulk update.
        fund_rows = (await db.execute(select(MfFund.isin, MfFund.scheme_name))).all()
        n = 0

        for i in range(0, len(fund_rows), _CHUNK):
            chunk = fund_rows[i : i + _CHUNK]
            params = []
            for fund in chunk:
                plan_type, option_type = parse_plan_option(fund.scheme_name)
                name = (fund.scheme_name or "").lower()
                params.append(
                    {
                        "b_isin": fund.isin,
                        "b_plan_type": plan_type,
                        "b_option_type": option_type,
                        "b_fund_name_short": derive_short_name(fund.scheme_name, fund.isin),
                        "b_idcw_frequency": parse_idcw_frequency(fund.scheme_name),
                        "b_is_segregated": "segregated portfolio" in name,
                        "b_launch_date": min_date_map.get(fund.isin),
                    }
                )
            await db.execute(update_stmt, params, execution_options={"synchronize_session": False})
            n += len(chunk)
        await db.commit()

    return f"mf_fund_metadata_backfill: updated {n} funds"


# ---------------------------------------------------------------------------
# mf_constituents_fetch — ADR-0033(a) SEBI Monthly Portfolio Disclosure Scraper
# ---------------------------------------------------------------------------
# Manual-only task (NOT in beat schedule).  Fetches SEBI-format monthly
# portfolio disclosure files from top-10 AMCs, upserts constituent rows into
# mf.mf_fund_constituents, and updates mf_funds.aum_crore from the net-assets
# column.  Coverage: top-10 AMCs (~75-80% market AUM); remainder is a logged
# gap (§8.4 — never imputed from AMC aggregate).
# ---------------------------------------------------------------------------


@celery_app.task(name="dhanradar.tasks.mf.mf_constituents_fetch")
def mf_constituents_fetch() -> str:
    try:
        return asyncio.run(_mf_constituents_pipeline())
    except Exception:  # noqa: BLE001
        logger.exception("mf_constituents_fetch pipeline error")
        return "mf_constituents_fetch: failed — see worker logs"


_CONSTITUENTS_SOURCE = "amc_constituents"
_CONSTITUENTS_TASK_NAME = "dhanradar.tasks.mf.mf_constituents_fetch"


async def _mf_constituents_pipeline() -> str:
    from dhanradar.tasks.ingestion_run import ingestion_run, is_source_paused

    if await is_source_paused(_CONSTITUENTS_SOURCE):
        return "mf_constituents_fetch: skipped (paused)"

    async with ingestion_run(_CONSTITUENTS_TASK_NAME, _CONSTITUENTS_SOURCE) as (_run_id, stats):
        summary, total_rows, _aum_updates = await _mf_constituents_pipeline_body()
        stats.written = total_rows
        stats.fetched = total_rows
        stats.reachable = total_rows > 0

    return summary


def _active_disclosure_roots(roots: list[dict]) -> tuple[list[dict], list[str]]:
    """Split scraper configs into (active, manual_only_skipped_names) — pure.

    `manual_only` AMCs (currently: NAVI — its CDN 403s every download from
    the KVM4 box IP specifically, confirmed twice; see the NAVI dict entry's
    comment) never enter the scheduled dispatch buckets below. They're
    logged as SKIPPED, never attempted, so they never hit the per-AMC
    `except Exception: logger.exception("...failed...")` path either — a
    manual_only AMC must read as skipped-not-failed to whatever surface
    watches these logs, not as a nightly failure to chase.
    """
    active = [a for a in roots if not a.get("manual_only")]
    skipped = [a["name"] for a in roots if a.get("manual_only")]
    return active, skipped


async def _mf_constituents_pipeline_body() -> tuple[str, int, int]:
    """Fetch SEBI monthly disclosures for top-10 AMCs, upsert constituents.

    Returns (summary, total_rows, aum_updates) so the caller can stamp
    ingestion_run stats without relying on module-global state.
    """
    total_rows = 0
    aum_updates = 0

    active_roots, manual_only_skipped = _active_disclosure_roots(_AMC_DISCLOSURE_ROOTS)
    if manual_only_skipped:
        logger.info("mf_constituents_fetch manual_only_skipped amcs=%s", manual_only_skipped)

    # Separate AMCs by resolution strategy.
    template_amcs = [a for a in active_roots if a.get("direct_url_template")]
    json_api_amcs = [a for a in active_roots if a.get("json_api_url_template")]
    static_multi_amcs = [a for a in active_roots if a.get("static_multi")]
    aem_json_amcs = [a for a in active_roots if a.get("aem_search_api_url")]
    paginated_query_amcs = [a for a in active_roots if a.get("paginated_query_url_template")]
    nonce_api_amcs = [a for a in active_roots if a.get("nonce_api_url")]
    zerodha_multi_amcs = [a for a in active_roots if a.get("zerodha_multi")]
    playwright_amcs = [
        a
        for a in active_roots
        if not a.get("direct_url_template")
        and not a.get("json_api_url_template")
        and not a.get("static_multi")
        and not a.get("aem_search_api_url")
        and not a.get("paginated_query_url_template")
        and not a.get("nonce_api_url")
        and not a.get("zerodha_multi")
    ]

    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
        # --- Direct-URL AMCs (no browser needed) ---
        for amc in template_amcs:
            amc_name: str = amc["name"]
            try:
                rows, aum_cnt = await _process_amc_direct(
                    client, amc_name, amc["direct_url_template"]
                )
                total_rows += rows
                aum_updates += aum_cnt
                logger.info(
                    "mf_constituents_fetch amc=%s rows=%d aum_updates=%d", amc_name, rows, aum_cnt
                )
            except Exception:  # noqa: BLE001
                logger.exception("mf_constituents_fetch amc=%s failed — skipping", amc_name)

        # --- JSON-API AMCs (Drupal/CMS API returns ZIP URL, no browser needed) ---
        for amc in json_api_amcs:
            amc_name = amc["name"]
            try:
                rows, aum_cnt = await _process_amc_json_api(
                    client,
                    amc_name,
                    amc["json_api_url_template"],
                    amc.get("zip_xlsx_member_pattern", ""),
                )
                total_rows += rows
                aum_updates += aum_cnt
                logger.info(
                    "mf_constituents_fetch amc=%s rows=%d aum_updates=%d", amc_name, rows, aum_cnt
                )
            except Exception:  # noqa: BLE001
                logger.exception("mf_constituents_fetch amc=%s failed — skipping", amc_name)

        # --- AEM JSON-search-API AMCs (B90: MOTILAL_OSWAL — public, no auth) ---
        for amc in aem_json_amcs:
            amc_name = amc["name"]
            try:
                rows, aum_cnt = await _process_amc_aem_json_api(
                    client, amc_name, amc["aem_search_api_url"], amc["aem_base_url"]
                )
                total_rows += rows
                aum_updates += aum_cnt
                logger.info(
                    "mf_constituents_fetch amc=%s rows=%d aum_updates=%d", amc_name, rows, aum_cnt
                )
            except Exception:  # noqa: BLE001
                logger.exception("mf_constituents_fetch amc=%s failed — skipping", amc_name)

        # --- wp-nonce API AMCs (B90: NAVI — WordPress REST API, nonce from plain HTML) ---
        for amc in nonce_api_amcs:
            amc_name = amc["name"]
            try:
                rows, aum_cnt = await _process_amc_nonce_api(
                    client,
                    amc_name,
                    amc["nonce_page_url"],
                    amc["nonce_api_url"],
                    amc["nonce_api_category"],
                )
                total_rows += rows
                aum_updates += aum_cnt
                logger.info(
                    "mf_constituents_fetch amc=%s rows=%d aum_updates=%d", amc_name, rows, aum_cnt
                )
            except Exception:  # noqa: BLE001
                logger.exception("mf_constituents_fetch amc=%s failed — skipping", amc_name)

        # --- Static-multi AMCs (plain HTML page, one XLSX per scheme, no JS rendering) ---
        for amc in static_multi_amcs:
            amc_name = amc["name"]
            try:
                rows, aum_cnt = await _process_amc_static_multi(
                    client, amc_name, amc["url"], max_files=amc.get("static_max_files")
                )
                total_rows += rows
                aum_updates += aum_cnt
                logger.info(
                    "mf_constituents_fetch amc=%s rows=%d aum_updates=%d", amc_name, rows, aum_cnt
                )
            except Exception:  # noqa: BLE001
                logger.exception("mf_constituents_fetch amc=%s failed — skipping", amc_name)

        # --- Paginated-query AMCs (B103 2026-07-12: CANARA_ROBECO — WAF
        # blocks the honest UA on the discovery GET but needs no real JS
        # execution, so this stays plain httpx with a browser-shaped UA; NOT
        # in the Playwright bucket below — see _process_amc_paginated_query) ---
        for amc in paginated_query_amcs:
            amc_name = amc["name"]
            try:
                rows, aum_cnt = await _process_amc_paginated_query(
                    client, amc_name, amc["paginated_query_url_template"]
                )
                total_rows += rows
                aum_updates += aum_cnt
                logger.info(
                    "mf_constituents_fetch amc=%s rows=%d aum_updates=%d", amc_name, rows, aum_cnt
                )
            except Exception:  # noqa: BLE001
                logger.exception("mf_constituents_fetch amc=%s failed — skipping", amc_name)

        # --- Playwright AMCs (JS SPA discovery) ---
        if playwright_amcs or zerodha_multi_amcs:
            import tracemalloc

            tracemalloc.start()
            try:
                from playwright.async_api import async_playwright

                async with async_playwright() as p:
                    browser = await p.chromium.launch(
                        headless=True,
                        args=[
                            "--no-sandbox",
                            "--disable-dev-shm-usage",
                            "--disable-gpu",
                            "--memory-pressure-off",
                            "--disable-extensions",
                        ],
                    )
                    try:
                        first_amc = True
                        for amc in playwright_amcs:
                            amc_name = amc["name"]
                            if not first_amc:
                                await asyncio.sleep(10)
                            first_amc = False
                            try:
                                rows, aum_cnt = await _process_amc(
                                    client, browser, amc_name, amc["url"]
                                )
                                total_rows += rows
                                aum_updates += aum_cnt
                                logger.info(
                                    "mf_constituents_fetch amc=%s rows=%d aum_updates=%d",
                                    amc_name,
                                    rows,
                                    aum_cnt,
                                )
                            except Exception:  # noqa: BLE001
                                logger.exception(
                                    "mf_constituents_fetch amc=%s failed — skipping", amc_name
                                )
                        # --- ZERODHA (B90): dedicated Playwright interaction —
                        # "All Schemes" + "Download Report" fans out to every
                        # scheme's file via client-side JS; no discoverable
                        # static equivalent (see _AMC_DISCLOSURE_ROOTS comment).
                        for amc in zerodha_multi_amcs:
                            amc_name = amc["name"]
                            if not first_amc:
                                await asyncio.sleep(10)
                            first_amc = False
                            try:
                                rows, aum_cnt = await _process_amc_zerodha(
                                    client, browser, amc_name, amc["url"]
                                )
                                total_rows += rows
                                aum_updates += aum_cnt
                                logger.info(
                                    "mf_constituents_fetch amc=%s rows=%d aum_updates=%d",
                                    amc_name,
                                    rows,
                                    aum_cnt,
                                )
                            except Exception:  # noqa: BLE001
                                logger.exception(
                                    "mf_constituents_fetch amc=%s failed — skipping", amc_name
                                )
                    finally:
                        await browser.close()
            except Exception as e:  # noqa: BLE001
                _all_pw_amcs = playwright_amcs + zerodha_multi_amcs
                logger.warning(
                    "mf_constituents_fetch playwright unavailable (%s: %s) — skipping %d JS-SPA AMCs: %s",
                    type(e).__name__,
                    e,
                    len(_all_pw_amcs),
                    [a["name"] for a in _all_pw_amcs],
                )
            finally:
                _, peak = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                logger.info(
                    "mf_constituents_fetch playwright_memory_peak peak_mb=%.1f",
                    peak / 1_048_576,
                )
                if peak > 500 * 1_048_576:
                    logger.warning(
                        "mf_constituents_fetch playwright_memory_ceiling_risk peak_mb=%.1f"
                        " — approaching 640MB celery-batch ceiling",
                        peak / 1_048_576,
                    )

    summary = (
        f"mf_constituents_fetch done: "
        f"total_rows={total_rows} aum_updates={aum_updates} "
        f"amcs={len(active_roots)} manual_only_skipped={len(manual_only_skipped)}"
    )
    return summary, total_rows, aum_updates


async def _process_amc_direct(
    client: httpx.AsyncClient, amc_name: str, url_template: str
) -> tuple[int, int]:
    """Download and parse a disclosure file whose URL is known via a predictable template.

    Tries the previous month first, then 2 months back (handles the 10-day publication lag).
    """
    now = datetime.now(UTC)
    for months_back in (1, 2):
        # Subtract months_back months.
        target = (now.replace(day=1) - timedelta(days=months_back * 28)).replace(day=1)
        file_url = url_template.format(month_full=target.strftime("%B"), year=target.strftime("%Y"))
        try:
            resp = await client.get(
                file_url,
                headers={"User-Agent": "DhanRadar/1.0 (research; connect@dhanradar.com)"},
            )
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
        except httpx.HTTPStatusError:
            continue

        logger.info("mf_constituents_fetch amc=%s url=%s", amc_name, file_url)
        file_bytes = resp.content
        content_type = resp.headers.get("content-type", "")
        if "html" in content_type:
            logger.warning(
                "mf_constituents_fetch amc=%s url=%s returned text/html — CDN 404 or file not published yet",
                amc_name,
                file_url,
            )
            continue
        if "spreadsheetml" in content_type or file_url.lower().endswith(".xlsx"):
            parsed = _parse_sebi_xlsx(file_bytes, amc_name)
        else:
            parsed = _parse_sebi_csv(file_bytes.decode("utf-8", errors="replace"), amc_name)

        if not parsed:
            logger.warning("mf_constituents_fetch amc=%s parsed 0 rows from %s", amc_name, file_url)
            return 0, 0

        return await _upsert_constituents(parsed, amc_name)

    logger.warning(
        "mf_constituents_fetch amc=%s no disclosure file found (tried template)", amc_name
    )
    return 0, 0


async def _process_amc_json_api(
    client: httpx.AsyncClient,
    amc_name: str,
    api_url_template: str,
    zip_member_pattern: str,
) -> tuple[int, int]:
    """Fetch the SEBI disclosure for AMCs that publish a JSON API returning ZIP URLs.

    Strategy (confirmed for UTI Drupal CMS):
      1. GET ``api_url_template.format(year=YYYY)`` — returns a JSON array of rows,
         each row has a ``file`` field containing a CloudFront/CDN ZIP URL.
      2. Match the row whose ``month`` field equals the target month name.
      3. Download the ZIP; extract the member whose filename contains
         ``zip_member_pattern`` (e.g. "Sebi Exposure").
      4. Parse the extracted XLSX with ``_parse_sebi_xlsx()``.

    Tries 1 month back first, then 2 months back (handles publication lag).
    """
    now = datetime.now(UTC)
    for months_back in (1, 2):
        target = (now.replace(day=1) - timedelta(days=months_back * 28)).replace(day=1)
        target_month = target.strftime("%B")  # e.g. "May"
        target_year = target.strftime("%Y")  # e.g. "2026"

        api_url = api_url_template.format(year=target_year)
        try:
            resp = await client.get(
                api_url,
                headers={"User-Agent": "DhanRadar/1.0 (research; connect@dhanradar.com)"},
            )
            resp.raise_for_status()
        except Exception:  # noqa: BLE001
            logger.debug(
                "mf_constituents_fetch amc=%s json-api call failed url=%s",
                amc_name,
                api_url,
                exc_info=True,
            )
            continue

        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            logger.warning(
                "mf_constituents_fetch amc=%s json-api response is not JSON url=%s",
                amc_name,
                api_url,
            )
            continue

        # UTI (and possibly others) wrap the rows list under a top-level key.
        if isinstance(data, dict):
            data = data.get("rows", data.get("data", []))

        if not isinstance(data, list):
            logger.warning(
                "mf_constituents_fetch amc=%s json-api returned non-list type=%s",
                amc_name,
                type(data),
            )
            continue

        rows_json: list[dict] = data

        # Find the row for the target month (case-insensitive).
        zip_url: str | None = None
        for row in rows_json:
            row_month = str(row.get("month", row.get("Month", ""))).strip()
            if row_month.lower() == target_month.lower():
                zip_url = str(row.get("file", row.get("File", row.get("url", ""))))
                break

        if not zip_url:
            logger.debug(
                "mf_constituents_fetch amc=%s json-api: no row for month=%s year=%s (rows=%d)",
                amc_name,
                target_month,
                target_year,
                len(rows_json),
            )
            continue

        # Download the ZIP.
        logger.info("mf_constituents_fetch amc=%s downloading zip=%s", amc_name, zip_url)
        try:
            zip_resp = await client.get(
                zip_url,
                headers={"User-Agent": "DhanRadar/1.0 (research; connect@dhanradar.com)"},
            )
            zip_resp.raise_for_status()
        except Exception:  # noqa: BLE001
            logger.warning(
                "mf_constituents_fetch amc=%s zip download failed url=%s",
                amc_name,
                zip_url,
                exc_info=True,
            )
            continue

        # Extract the target XLSX member from the ZIP.
        try:
            with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
                member_names = zf.namelist()
                target_member: str | None = None
                for name in member_names:
                    if zip_member_pattern.lower() in name.lower() and name.lower().endswith(
                        (".xlsx", ".xls")
                    ):
                        target_member = name
                        break
                if target_member is None:
                    # Fall back to first XLSX in archive.
                    for name in member_names:
                        if name.lower().endswith((".xlsx", ".xls")):
                            target_member = name
                            break
                if target_member is None:
                    logger.warning(
                        "mf_constituents_fetch amc=%s zip has no xlsx member (members=%s)",
                        amc_name,
                        member_names,
                    )
                    continue
                file_bytes = zf.read(target_member)
        except zipfile.BadZipFile:
            logger.warning(
                "mf_constituents_fetch amc=%s zip response is not a valid ZIP url=%s",
                amc_name,
                zip_url,
            )
            continue

        parsed = _parse_sebi_xlsx(file_bytes, amc_name)
        if not parsed:
            logger.warning(
                "mf_constituents_fetch amc=%s parsed 0 rows from zip member=%s",
                amc_name,
                target_member,
            )
            return 0, 0

        return await _upsert_constituents(parsed, amc_name)

    logger.warning(
        "mf_constituents_fetch amc=%s no disclosure file found (tried json-api)", amc_name
    )
    return 0, 0


async def _process_amc(
    client: httpx.AsyncClient, browser: Any, amc_name: str, discovery_url: str
) -> tuple[int, int]:
    """Discover and parse the latest monthly disclosure file for one AMC.

    Returns (rows_upserted, aum_updates).
    """
    # Step 1: Discover the latest disclosure file URL via Playwright.
    file_url = await _discover_url_playwright(browser, discovery_url, amc_name)
    if file_url is None:
        logger.warning("mf_constituents_fetch amc=%s no disclosure file found", amc_name)
        return 0, 0

    # Step 2: Download the file bytes.
    logger.info("mf_constituents_fetch amc=%s fetching %s", amc_name, file_url)
    resp = await client.get(
        file_url,
        headers={"User-Agent": "DhanRadar/1.0 (research; connect@dhanradar.com)"},
    )
    resp.raise_for_status()

    content_type = resp.headers.get("content-type", "")
    file_bytes = resp.content

    # Step 3: Parse the file into constituent rows.
    if "spreadsheetml" in content_type or file_url.lower().endswith((".xlsx", ".xls")):
        parsed = _parse_sebi_xlsx(file_bytes, amc_name)
    elif "csv" in content_type or file_url.lower().endswith(".csv"):
        parsed = _parse_sebi_csv(file_bytes.decode("utf-8", errors="replace"), amc_name)
    else:
        # Try XLSX first, fall back to CSV.
        try:
            parsed = _parse_sebi_xlsx(file_bytes, amc_name)
        except Exception:  # noqa: BLE001
            parsed = _parse_sebi_csv(file_bytes.decode("utf-8", errors="replace"), amc_name)

    if not parsed:
        logger.warning("mf_constituents_fetch amc=%s parsed 0 rows", amc_name)
        return 0, 0

    # Step 4: Resolve scheme names → ISINs and upsert.
    return await _upsert_constituents(parsed, amc_name)


async def _discover_url_playwright(browser: Any, discovery_url: str, amc_name: str) -> str | None:
    """Render the AMC disclosure SPA with Playwright and extract the latest XLSX/CSV URL.

    Caches the discovered URL in Redis for 25 days (key mf:disclosure_url:{amc}:{YYYY-MM})
    so Playwright runs once per month per AMC on cache miss only.
    """
    from dhanradar.redis_client import get_redis

    now = datetime.now(UTC)
    cache_key = f"mf:disclosure_url:{amc_name}:{now.strftime('%Y-%m')}"

    redis = get_redis()
    cached = await redis.get(cache_key)
    if cached:
        return cached.decode() if isinstance(cached, bytes) else str(cached)

    page = await browser.new_page()
    try:
        await page.goto(discovery_url, wait_until="networkidle", timeout=60_000)
        hrefs: list[str] = await page.evaluate(
            "() => Array.from(document.querySelectorAll('a[href]')).map(a => a.href)"
        )
        # Prefer links labelled portfolio/disclosure; fall back to any xlsx/xls/csv.
        candidates = [
            h
            for h in hrefs
            if h.lower().endswith((".xlsx", ".xls", ".csv"))
            and ("portfolio" in h.lower() or "disclosure" in h.lower())
        ]
        if not candidates:
            candidates = [h for h in hrefs if h.lower().endswith((".xlsx", ".xls", ".csv"))]
        if not candidates:
            logger.warning(
                "mf_constituents_fetch amc=%s playwright found no xlsx/xls/csv links at %s",
                amc_name,
                discovery_url,
            )
            return None
        url = candidates[0]
        await redis.set(cache_key, url, ex=25 * 86400)
        return url
    except Exception:  # noqa: BLE001
        logger.debug(
            "mf_constituents_fetch amc=%s playwright discovery failed url=%s",
            amc_name,
            discovery_url,
            exc_info=True,
        )
        return None
    finally:
        await page.close()


async def _discover_all_urls_playwright(
    browser: Any, discovery_url: str, amc_name: str
) -> list[str]:
    """Like _discover_url_playwright but returns ALL matching file URLs.

    Used for AMCs like MIRAE that publish one XLSX per scheme on a single SPA page.
    Caches the full list as a JSON string in Redis for 25 days.
    """
    import json

    from dhanradar.redis_client import get_redis

    now = datetime.now(UTC)
    cache_key = f"mf:disclosure_urls:{amc_name}:{now.strftime('%Y-%m')}"

    redis = get_redis()
    cached = await redis.get(cache_key)
    if cached:
        raw = cached.decode() if isinstance(cached, bytes) else str(cached)
        try:
            return json.loads(raw)
        except Exception:  # noqa: BLE001
            return [raw] if raw else []

    page = await browser.new_page()
    try:
        await page.goto(discovery_url, wait_until="networkidle", timeout=60_000)
        hrefs: list[str] = await page.evaluate(
            "() => Array.from(document.querySelectorAll('a[href]')).map(a => a.href)"
        )
        candidates = [
            h
            for h in hrefs
            if h.lower().endswith((".xlsx", ".xls", ".csv"))
            and ("portfolio" in h.lower() or "disclosure" in h.lower())
        ]
        if not candidates:
            candidates = [h for h in hrefs if h.lower().endswith((".xlsx", ".xls", ".csv"))]
        # Deduplicate while preserving order.
        candidates = list(dict.fromkeys(candidates))
        if not candidates:
            logger.warning(
                "mf_constituents_fetch amc=%s playwright found no xlsx/xls/csv links at %s",
                amc_name,
                discovery_url,
            )
            return []
        logger.info(
            "mf_constituents_fetch amc=%s playwright found %d file links", amc_name, len(candidates)
        )
        await redis.set(cache_key, json.dumps(candidates), ex=25 * 86400)
        return candidates
    except Exception:  # noqa: BLE001
        logger.debug(
            "mf_constituents_fetch amc=%s playwright multi-url discovery failed url=%s",
            amc_name,
            discovery_url,
            exc_info=True,
        )
        return []
    finally:
        await page.close()


async def _process_amc_multi(
    client: httpx.AsyncClient, browser: Any, amc_name: str, discovery_url: str
) -> tuple[int, int]:
    """Like _process_amc but processes ALL discovered files (for AMCs like MIRAE).

    Returns (total_rows_upserted, total_aum_updates).
    """
    file_urls = await _discover_all_urls_playwright(browser, discovery_url, amc_name)
    if not file_urls:
        logger.warning("mf_constituents_fetch amc=%s no files found (multi)", amc_name)
        return 0, 0

    total_rows = 0
    total_aum = 0
    for file_url in file_urls:
        logger.info("mf_constituents_fetch amc=%s multi fetching %s", amc_name, file_url)
        try:
            resp = await client.get(
                file_url,
                headers={"User-Agent": "DhanRadar/1.0 (research; connect@dhanradar.com)"},
            )
            resp.raise_for_status()
        except Exception:  # noqa: BLE001
            logger.warning(
                "mf_constituents_fetch amc=%s failed to fetch %s", amc_name, file_url, exc_info=True
            )
            continue

        content_type = resp.headers.get("content-type", "")
        file_bytes = resp.content

        if "spreadsheetml" in content_type or file_url.lower().endswith((".xlsx", ".xls")):
            parsed = _parse_sebi_xlsx(file_bytes, amc_name)
        elif "csv" in content_type or file_url.lower().endswith(".csv"):
            parsed = _parse_sebi_csv(file_bytes.decode("utf-8", errors="replace"), amc_name)
        else:
            try:
                parsed = _parse_sebi_xlsx(file_bytes, amc_name)
            except Exception:  # noqa: BLE001
                parsed = _parse_sebi_csv(file_bytes.decode("utf-8", errors="replace"), amc_name)

        if not parsed:
            logger.debug("mf_constituents_fetch amc=%s parsed 0 rows from %s", amc_name, file_url)
            continue

        rows, aum_cnt = await _upsert_constituents(parsed, amc_name)
        total_rows += rows
        total_aum += aum_cnt

    return total_rows, total_aum


def _normalize_col(name: str) -> str:
    """Lowercase + collapse ALL whitespace for loose matching. AMCs wrap
       header cells with embedded newlines ("% to Net
    Assets" — AXIS
       fortnightly, confirmed 2026-07-10; also NIPPON/HDFC market-value
       headers), which silently broke every substring key that spans the
       wrap point — 3,126 AXIS rows carried weight_pct NULL because of one
       newline."""
    return " ".join(name.split()).lower()


def _max_disclosure_month() -> date:
    """Latest plausible as-of month for a disclosure: next month's first day.

    A disclosure always describes a past (or the current) month. Target-maturity
    scheme names/banners embed their MATURITY month ("Nifty SDL Sep 2027 Index
    Fund") — without this bound the date detection stamped that future month
    onto every holding (244 future-dated constituent rows in prod, 2026-07-10).
    """
    today = date.today()
    return date(today.year + (today.month // 12), (today.month % 12) + 1, 1)


async def _discover_all_urls_static(
    client: httpx.AsyncClient,
    url: str,
    amc_name: str,
    target_month: date | None = None,
) -> list[str]:
    """Discover all XLSX/XLS download links from a plain HTML disclosure page.

    Used for AMCs like MIRAE whose landing page renders static HTML (no JS).
    If target_month is provided, links are filtered to those whose URL contains
    the abbreviated month name and year (e.g. "may" + "2026").

    Matches BOTH .xlsx and .xls — PPFAS (B87) mixes both extensions across
    months/schemes within the SAME disclosure-archive page (e.g. a scheme's
    May-2026 file is .xlsx while its February-2026 file is .xls); a
    .xlsx-only match silently drops the .xls half with zero error.

    Matches ANY quoted string, not just ``href="..."`` attributes — TATA (B87)
    is a Next.js SSR page whose file links are NOT real ``<a href>`` anchors at
    all; they live only inside a `__NEXT_DATA__`-style embedded JSON payload
    (`"field_media_document":"https://.../Monthly...xlsx"`) that a plain GET
    (no JS execution) still returns as literal text in the response body. An
    `href=`-anchored regex silently finds zero links here (verified live
    2026-07-08) even though the URLs are present. The embedded JSON is itself
    HTML-escaped (`\"..\"`), so a captured URL can pick up one trailing
    backslash from the closing `\"` — stripped below before use.
    """
    import re
    from urllib.parse import urljoin

    try:
        resp = await client.get(
            url,
            headers={"User-Agent": "DhanRadar/1.0 (research; connect@dhanradar.com)"},
        )
        resp.raise_for_status()
    except Exception:  # noqa: BLE001
        logger.warning(
            "mf_constituents_fetch amc=%s static discovery failed url=%s",
            amc_name,
            url,
            exc_info=True,
        )
        return []

    raw_hrefs = re.findall(r'["\']([^"\']+\.xlsx?[^"\']*)["\']', resp.text, re.IGNORECASE)
    raw_hrefs = [h.rstrip("\\") for h in raw_hrefs]
    links: list[str] = list(dict.fromkeys(urljoin(url, h) for h in raw_hrefs))

    # Restrict to links whose URL/filename actually says "portfolio" BEFORE the
    # month/year filter below — required once the match is generalized beyond
    # href= anchors (TATA, B87): a single "Forms & Downloads" page's embedded
    # JSON can carry OTHER document categories too (AAUM annexures, a "Debt
    # Index Replication Factor" note, TER tables) that are dated for the SAME
    # month/year as the real portfolio file. Verified live 2026-07-08: TATA's
    # July-2026-dated "Debt Index Replication Factor...xlsx" false-matched the
    # June-2026 target-month filter below (both "jun" and "2026" appear in its
    # URL) and was fetched INSTEAD of the real portfolio file, silently writing
    # zero rows (that file isn't a SEBI holdings disclosure at all). Every
    # AMC's genuine portfolio file (TATA/PPFAS/MIRAE) has "portfolio" in its
    # own filename, so this narrows the false-positive surface without
    # dropping anyone's real files.
    portfolio_links = [lnk for lnk in links if "portfolio" in lnk.lower()]
    if portfolio_links:
        links = portfolio_links

    if target_month and links:
        month_abbr = target_month.strftime("%b").lower()  # e.g. "may"
        year_str = target_month.strftime("%Y")  # e.g. "2026"
        filtered = [lnk for lnk in links if month_abbr in lnk.lower() and year_str in lnk]
        if filtered:
            links = filtered

    logger.info(
        "mf_constituents_fetch amc=%s static discovery found %d links url=%s",
        amc_name,
        len(links),
        url,
    )
    return links


async def _process_amc_static_multi(
    client: httpx.AsyncClient, amc_name: str, discovery_url: str, max_files: int | None = None
) -> tuple[int, int]:
    """Download and parse all disclosure files for an AMC with a plain HTML index page.

    Tries the previous month first, then 2 months back (SEBI publication lag).
    Used for MIRAE, which publishes one XLSX per scheme on a static page.

    `max_files` (root-config `static_max_files`): cap on how many discovered
    links are fetched, for AMCs whose link URLs carry no month text so the
    month filter falls through to the FULL history list (QUANTUM: opaque
    FileCDN UUIDs, ~40 links newest-first — without the cap every monthly
    beat would re-download years of history).
    """
    now = datetime.now(UTC)
    for months_back in (1, 2):
        target = (now.replace(day=1) - timedelta(days=months_back * 28)).replace(day=1)
        file_urls = await _discover_all_urls_static(
            client, discovery_url, amc_name, target_month=target.date()
        )
        if max_files and len(file_urls) > max_files:
            logger.info(
                "mf_constituents_fetch amc=%s static multi: capping %d links to newest %d",
                amc_name,
                len(file_urls),
                max_files,
            )
            file_urls = file_urls[:max_files]
        if not file_urls:
            logger.debug(
                "mf_constituents_fetch amc=%s static multi: no links for month=%s",
                amc_name,
                target.strftime("%B %Y"),
            )
            continue

        logger.info(
            "mf_constituents_fetch amc=%s static multi: %d scheme files for %s",
            amc_name,
            len(file_urls),
            target.strftime("%B %Y"),
        )
        total_rows = 0
        total_aum = 0
        parsed_files = 0

        for file_url in file_urls:
            try:
                resp = await client.get(
                    file_url,
                    headers={"User-Agent": "DhanRadar/1.0 (research; connect@dhanradar.com)"},
                )
                resp.raise_for_status()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "mf_constituents_fetch amc=%s failed to fetch %s",
                    amc_name,
                    file_url,
                    exc_info=True,
                )
                continue

            content_type = resp.headers.get("content-type", "")
            file_bytes = resp.content

            if "spreadsheetml" in content_type or file_url.lower().endswith((".xlsx", ".xls")):
                parsed = _parse_sebi_xlsx(file_bytes, amc_name)
            elif "csv" in content_type or file_url.lower().endswith(".csv"):
                parsed = _parse_sebi_csv(file_bytes.decode("utf-8", errors="replace"), amc_name)
            else:
                try:
                    parsed = _parse_sebi_xlsx(file_bytes, amc_name)
                except Exception:  # noqa: BLE001
                    parsed = _parse_sebi_csv(file_bytes.decode("utf-8", errors="replace"), amc_name)

            if not parsed:
                logger.debug(
                    "mf_constituents_fetch amc=%s parsed 0 rows from %s", amc_name, file_url
                )
                continue

            rows, aum_cnt = await _upsert_constituents(parsed, amc_name)
            total_rows += rows
            total_aum += aum_cnt
            parsed_files += 1

        logger.info(
            "mf_constituents_fetch amc=%s static multi: parsed %d/%d files rows=%d",
            amc_name,
            parsed_files,
            len(file_urls),
            total_rows,
        )
        return total_rows, total_aum

    logger.warning("mf_constituents_fetch amc=%s static multi: no disclosure files found", amc_name)
    return 0, 0


async def _fetch_parse_upsert_files(
    client: httpx.AsyncClient,
    amc_name: str,
    file_urls: list[str],
    *,
    referer: str | None = None,
) -> tuple[int, int]:
    """Shared fetch→parse→upsert loop for a list of already-discovered file URLs.

    Every AMC-specific discovery strategy (B90: MOTILAL_OSWAL/CANARA_ROBECO/
    NAVI) converges on this ONE download+parse+upsert loop — never a second
    copy of it — matching the "reuse the existing parser" discipline already
    enforced for `_parse_sebi_xlsx` itself. A single bad file (network error,
    unparseable content) is logged and skipped; it never aborts the batch.

    `referer` (B103 2026-07-12, NAVI): optional, per-AMC — when set, sent as
    a `Referer` header on every download in this batch. Added defensively
    for NAVI after its CDN (`public-assets.prod.navi-tech.in`) was reported
    403ing downloads in production 2026-07-10; a same-session local repro
    could NOT reproduce the 403 (every header combination tried, including
    the pre-existing honest-UA-only shape, returned 200 with valid content —
    see the PR body's probe matrix), so this is NOT a proven fix — it is the
    standing hypothesis from that diagnosis, added because it is zero-risk
    (confirmed not to break the already-working shape) and costs nothing for
    every other AMC (default None => unchanged behaviour). Left unset for
    MOTILAL_OSWAL/CANARA_ROBECO — no evidence either needs it.
    """
    total_rows = 0
    total_aum = 0
    parsed_files = 0

    headers = {"User-Agent": "DhanRadar/1.0 (research; connect@dhanradar.com)"}
    if referer:
        headers["Referer"] = referer

    for file_url in file_urls:
        try:
            resp = await client.get(file_url, headers=headers)
            resp.raise_for_status()
        except Exception:  # noqa: BLE001
            logger.warning(
                "mf_constituents_fetch amc=%s failed to fetch %s", amc_name, file_url, exc_info=True
            )
            continue

        content_type = resp.headers.get("content-type", "")
        file_bytes = resp.content

        if "spreadsheetml" in content_type or file_url.lower().endswith((".xlsx", ".xls")):
            parsed = _parse_sebi_xlsx(file_bytes, amc_name)
        elif "csv" in content_type or file_url.lower().endswith(".csv"):
            parsed = _parse_sebi_csv(file_bytes.decode("utf-8", errors="replace"), amc_name)
        else:
            try:
                parsed = _parse_sebi_xlsx(file_bytes, amc_name)
            except Exception:  # noqa: BLE001
                parsed = _parse_sebi_csv(file_bytes.decode("utf-8", errors="replace"), amc_name)

        if not parsed:
            logger.debug("mf_constituents_fetch amc=%s parsed 0 rows from %s", amc_name, file_url)
            continue

        rows, aum_cnt = await _upsert_constituents(parsed, amc_name)
        if rows == 0:
            # This is the ZERODHA/B103 failure shape: _parse_sebi_xlsx extracted
            # real holdings rows (`parsed` is non-empty — the `if not parsed`
            # branch above didn't fire) but every one was silently dropped
            # downstream in _upsert_constituents (no as_of_month, or the scheme
            # name never resolved to an ISIN) -- a file that "parsed
            # successfully" yet wrote 0 rows, indistinguishable in the existing
            # logs from a genuinely-empty file. WARNING (not debug) + a
            # distinct, greppable outcome string so this class of bug shows up
            # in log-based monitoring instead of hiding as a 0-yield AMC.
            logger.warning(
                "mf_constituents_fetch amc=%s outcome=parsed_zero_written url=%s "
                "extracted %d raw rows but wrote 0 (as_of_month undetected or "
                "scheme name unresolved)",
                amc_name,
                file_url,
                len(parsed),
            )
        total_rows += rows
        total_aum += aum_cnt
        parsed_files += 1

    logger.info(
        "mf_constituents_fetch amc=%s fetch_parse_upsert: parsed %d/%d files rows=%d",
        amc_name,
        parsed_files,
        len(file_urls),
        total_rows,
    )
    return total_rows, total_aum


async def _process_amc_aem_json_api(
    client: httpx.AsyncClient, amc_name: str, search_api_url_template: str, base_url: str
) -> tuple[int, int]:
    """MOTILAL_OSWAL (B90): a public Adobe-AEM JSON search API — GET, no auth.

    `search_api_url_template` already scopes `category=month end portfolio`
    (server-side); the API returns ALL years mixed together in one call (a
    `year=` param exists but empirically does not filter — confirmed live
    2026-07-08), so this filters client-side by `title` prefix "Scheme
    Portfolio Details" (the AMC's own consistent naming for the FULL monthly
    holdings file — distinct from "Fortnightly Portfolio Report", a
    different, partial disclosure the same API also returns) and takes the
    single most-recently-published match.
    """
    import re as _re_mo
    from urllib.parse import quote

    now = datetime.now(UTC)
    url = search_api_url_template.format(year=now.year)
    try:
        resp = await client.get(
            url, headers={"User-Agent": "DhanRadar/1.0 (research; connect@dhanradar.com)"}
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception:  # noqa: BLE001
        logger.warning(
            "mf_constituents_fetch amc=%s aem-json-api call failed", amc_name, exc_info=True
        )
        return 0, 0

    results = data.get("results", []) if isinstance(data, dict) else []
    candidates = [
        r
        for r in results
        if isinstance(r, dict)
        and str(r.get("title", "")).strip().lower().startswith("scheme portfolio details")
    ]
    if not candidates:
        logger.warning(
            "mf_constituents_fetch amc=%s aem-json-api: no 'Scheme Portfolio Details' entries in %d results",
            amc_name,
            len(results),
        )
        return 0, 0

    def _publish_key(r: dict) -> tuple:
        # publishDate is "DD-MM-YYYY" — sort lexicographically by (YYYY, MM, DD).
        m = _re_mo.match(r"(\d{2})-(\d{2})-(\d{4})", str(r.get("publishDate", "")))
        return (m.group(3), m.group(2), m.group(1)) if m else ("0000", "00", "00")

    latest = max(candidates, key=_publish_key)
    path = latest.get("path", "")
    if not path:
        return 0, 0
    file_url = base_url + "/".join(quote(seg) for seg in path.split("/"))

    return await _fetch_parse_upsert_files(client, amc_name, [file_url])


# A real browser User-Agent — same role as _BENCHMARK_TRI_USER_AGENT (niftyindices):
# CANARA_ROBECO's WAF returns 403 to DhanRadar's honest identifying UA on the
# discovery GET (confirmed live 2026-07-12) but lets a browser-shaped UA string
# through with NO real JS execution needed — see _process_amc_paginated_query.
_CANARA_ROBECO_DISCOVERY_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


async def _process_amc_paginated_query(
    client: httpx.AsyncClient, amc_name: str, url_template: str
) -> tuple[int, int]:
    """CANARA_ROBECO (B90, re-fixed B103 2026-07-12): the discovery page's
    query string IS the month/year filter, plus GET-addressable pagination
    (`&pagination=N`). Two things had changed since the original #523 build,
    both confirmed by reading the LIVE page 2026-07-12:

    1. Param shape — the site's own filter-button JS
       (`customSearchBtn` click handler) sets only `filteryear` (plain
       4-digit calendar year) + `filtermonth` (2-digit month) and reloads
       this SAME page; it never sends a `searchyear` (fiscal-year, e.g.
       "2026-27") param for THIS listing — that param belongs to a
       DIFFERENT disclosure page sharing the same WordPress theme. The old
       scraper sent `searchyear` anyway; the extra/wrong-format param made
       the listing return zero documents (exactly the B103 "finds nothing"
       symptom) even though `filteryear`/`filtermonth` alone work.
    2. No Playwright needed — the WAF still 403s a plain httpx GET carrying
       DhanRadar's honest UA (confirmed live), but a plain httpx GET with a
       browser-shaped User-Agent (`_CANARA_ROBECO_DISCOVERY_UA`) succeeds
       (200) with every `.xlsx` link already present in the server-rendered
       HTML — no JS execution required (verified real content on pages 1
       AND 2, 10 distinct links each, zero overlap). The original build
       reached for a full Playwright browser when a header swap sufficed;
       this drops CANARA_ROBECO out of the Playwright bucket entirely.

    The actual `.xlsx` files under `wp-content/uploads/` are NOT behind that
    WAF rule (confirmed live: 200 via plain httpx with the HONEST UA) — so
    only this discovery GET uses the browser UA; downloads still go through
    the shared `_fetch_parse_upsert_files` (honest UA, unchanged).

    Tries the previous month first, then 2 months back (SEBI publication
    lag). Paginates until a page returns no NEW links or a hard cap (20
    pages — a real safety bound, not a tight one; the AMC's real per-month
    scheme count is under 60, so even 10 files/page never approaches this).
    """
    now = datetime.now(UTC)
    for months_back in (1, 2):
        target = (now.replace(day=1) - timedelta(days=months_back * 28)).replace(day=1)

        seen: set[str] = set()
        for page_num in range(1, 21):
            url = url_template.format(year=target.year, month=target.month, page=page_num)
            try:
                resp = await client.get(url, headers={"User-Agent": _CANARA_ROBECO_DISCOVERY_UA})
                resp.raise_for_status()
            except Exception:  # noqa: BLE001
                logger.debug(
                    "mf_constituents_fetch amc=%s paginated-query page=%d fetch failed",
                    amc_name,
                    page_num,
                    exc_info=True,
                )
                break

            page_links = set(re.findall(r'href="([^"]+\.xlsx?[^"]*)"', resp.text, re.IGNORECASE))
            new_links = page_links - seen
            if not new_links:
                break
            seen |= new_links

        if not seen:
            logger.debug(
                "mf_constituents_fetch amc=%s paginated-query: no links for %s",
                amc_name,
                target.strftime("%B %Y"),
            )
            continue

        logger.info(
            "mf_constituents_fetch amc=%s paginated-query: %d files for %s",
            amc_name,
            len(seen),
            target.strftime("%B %Y"),
        )
        return await _fetch_parse_upsert_files(client, amc_name, sorted(seen))

    logger.warning(
        "mf_constituents_fetch amc=%s paginated-query: no disclosure files found", amc_name
    )
    return 0, 0


async def _process_amc_nonce_api(
    client: httpx.AsyncClient,
    amc_name: str,
    nonce_page_url: str,
    nonce_api_url: str,
    category: str,
) -> tuple[int, int]:
    """NAVI (B90): WordPress REST API gated by a `wp-nonce` header — the
    nonce value is embedded in the PLAIN (no-JS) page HTML
    (`var navi_property = {...,"nonce":"<value>",...}`), so this is a
    2-step plain-httpx flow: (1) GET the page, extract the nonce; (2) POST
    the real query to the API with that nonce as a header. Verified live
    2026-07-08 — no Playwright/browser session needed at all.

    Tries the previous month first, then 2 months back (SEBI publication lag).

    B103 (2026-07-12): production logs reported the discovery step above
    still works (nonce + file list both returned) but the CDN
    (`public-assets.prod.navi-tech.in`) 403s the actual downloads. A
    same-session local repro of the download step — every header
    combination tried (current honest-UA-only shape, +Referer, browser UA,
    browser UA +Referer, +Origin, no headers at all) — returned 200 with a
    genuine, parseable xlsx, so the 403 did NOT reproduce here (see PR body
    probe matrix). Passing `referer=nonce_page_url` below is a zero-risk
    defensive addition (the standing BLOCKERS.md hypothesis), not a
    locally-proven fix — post-merge, verify via a real trigger + log check.
    """
    try:
        page_resp = await client.get(
            nonce_page_url,
            headers={"User-Agent": "DhanRadar/1.0 (research; connect@dhanradar.com)"},
        )
        page_resp.raise_for_status()
    except Exception:  # noqa: BLE001
        logger.warning(
            "mf_constituents_fetch amc=%s nonce-page fetch failed", amc_name, exc_info=True
        )
        return 0, 0

    nonce_m = re.search(r'"nonce"\s*:\s*"([a-f0-9]+)"', page_resp.text)
    if not nonce_m:
        logger.warning(
            "mf_constituents_fetch amc=%s could not find wp-nonce in page HTML", amc_name
        )
        return 0, 0
    nonce = nonce_m.group(1)

    now = datetime.now(UTC)
    for months_back in (1, 2):
        target = (now.replace(day=1) - timedelta(days=months_back * 28)).replace(day=1)
        financial_year = (
            f"{target.year}-{target.year + 1}"
            if target.month >= 4
            else f"{target.year - 1}-{target.year}"
        )
        try:
            api_resp = await client.post(
                nonce_api_url,
                data={
                    "financial_year": financial_year,
                    "value": target.strftime("%B"),
                    "category": category,
                    "type": "Monthly",
                    "order": "DESC",
                },
                headers={
                    "User-Agent": "DhanRadar/1.0 (research; connect@dhanradar.com)",
                    "wp-nonce": nonce,
                    "X-Requested-With": "XMLHttpRequest",
                },
            )
            api_resp.raise_for_status()
            payload = api_resp.json()
        except Exception:  # noqa: BLE001
            logger.debug(
                "mf_constituents_fetch amc=%s nonce-api call failed month=%s",
                amc_name,
                target.strftime("%B %Y"),
                exc_info=True,
            )
            continue

        if not payload.get("success"):
            continue
        file_urls = [d["url"] for d in payload.get("data", []) if d.get("url")]
        if not file_urls:
            logger.debug(
                "mf_constituents_fetch amc=%s nonce-api: no files for %s",
                amc_name,
                target.strftime("%B %Y"),
            )
            continue

        logger.info(
            "mf_constituents_fetch amc=%s nonce-api: %d files for %s",
            amc_name,
            len(file_urls),
            target.strftime("%B %Y"),
        )
        return await _fetch_parse_upsert_files(client, amc_name, file_urls, referer=nonce_page_url)

    logger.warning("mf_constituents_fetch amc=%s nonce-api: no disclosure files found", amc_name)
    return 0, 0


async def _process_amc_zerodha(
    client: httpx.AsyncClient, browser: Any, amc_name: str, discovery_url: str
) -> tuple[int, int]:
    """ZERODHA (B90): the site's "Portfolio Disclosures" widget has no
    discoverable static/JSON equivalent — its "All Schemes" + "Download
    Report" action fans out to every scheme's file via client-side JS
    (confirmed live 2026-07-08: clicking it fires one GET per scheme,
    matching a real per-scheme URL, but no dynamic scheme-code list is
    exposed anywhere else on the site to reconstruct those URLs without the
    click). Reuses the SAME Playwright browser instance as the other
    JS-SPA AMCs (no second `chromium.launch()`).
    """
    page = await browser.new_page()
    file_urls: list[str] = []
    try:

        def _on_request(req: Any) -> None:
            u = req.url
            if "/statutory-reports/portfolio-disclosures/" in u and u.lower().endswith(
                (".xlsx", ".xls")
            ):
                file_urls.append(u)

        page.on("request", _on_request)
        await page.goto(discovery_url, wait_until="networkidle", timeout=60_000)
        await page.evaluate(
            """() => {
                const items = Array.from(document.querySelectorAll('*'))
                    .filter(e => e.children.length === 0 && e.textContent.trim() === 'Portfolio Disclosures');
                if (items.length) items[0].click();
            }"""
        )
        await page.wait_for_timeout(1500)
        await page.evaluate(
            """() => {
                const btns = Array.from(document.querySelectorAll('button'))
                    .filter(b => b.textContent.trim() === 'Download Report');
                if (btns.length) btns[0].click();
            }"""
        )
        await page.wait_for_timeout(3000)
    except Exception:  # noqa: BLE001
        logger.warning(
            "mf_constituents_fetch amc=%s zerodha interaction failed", amc_name, exc_info=True
        )
    finally:
        await page.close()

    file_urls = list(dict.fromkeys(file_urls))
    if not file_urls:
        logger.warning("mf_constituents_fetch amc=%s zerodha: no file requests captured", amc_name)
        return 0, 0

    logger.info(
        "mf_constituents_fetch amc=%s zerodha: %d scheme files captured", amc_name, len(file_urls)
    )
    return await _fetch_parse_upsert_files(client, amc_name, file_urls)


class _XlrdSheetShim:
    """Wraps one xlrd `Sheet` to expose the single openpyxl worksheet method
    `_parse_sebi_xlsx` actually calls — `iter_rows(values_only=True)` — so the
    SAME row-parsing loop below runs unchanged for legacy binary .xls files.
    xlrd already returns "" (not None) for a blank cell and raw numbers as
    floats (not formatted strings); both convert identically through the
    loop's own `str(c).strip() if c is not None else ""` either way.
    """

    def __init__(self, sheet: Any) -> None:
        self._sheet = sheet

    def iter_rows(self, values_only: bool = True) -> Any:
        for r in range(self._sheet.nrows):
            yield tuple(self._sheet.row_values(r))


class _XlrdWorkbookShim:
    """Wraps an xlrd `Book` to expose the two openpyxl workbook surfaces
    `_parse_sebi_xlsx` actually uses — `.sheetnames` and `wb[name]` — so the
    xlrd (legacy binary .xls) and openpyxl (.xlsx) code paths share one parser."""

    def __init__(self, book: Any) -> None:
        self._book = book
        self.sheetnames = book.sheet_names()

    def __getitem__(self, name: str) -> _XlrdSheetShim:
        return _XlrdSheetShim(self._book.sheet_by_name(name))


def _parse_sebi_xlsx(file_bytes: bytes, amc_name: str) -> list[dict]:
    """Parse a SEBI-format monthly portfolio disclosure XLSX.

    SEBI circular SEBI/HO/IMD/IMD-II DOF3/P/CIR/2021/024 mandates a standard
    format. Column names vary slightly per AMC; we match loosely.

    Returns list of dicts with keys:
        scheme_name, constituent_name, constituent_isin,
        sector, rating, weight_pct, market_value_cr, as_of_month
    """
    import openpyxl  # lazily imported — not installed everywhere

    try:
        wb: Any = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    except zipfile.BadZipFile:
        # openpyxl only reads the zip-based .xlsx container. A genuine legacy
        # binary .xls (OLE2/CFBF magic `D0 CF 11 E0` — e.g. ABSL's ~107-sheet
        # monthly portfolio, confirmed 2026-07-08) raises BadZipFile here.
        # Fall back to xlrd via the shim above so this SAME parsing loop runs
        # unchanged for both formats — never a second parser. A file that is
        # NEITHER real format (confirmed 2026-07-08: ~52 SBI files are an AMC
        # website "Fund Details" HTML page mislabeled ".xls", not a
        # spreadsheet at all — a DIFFERENT data source, tracked separately,
        # not a portfolio disclosure) fails xlrd too and re-raises, so the
        # caller marks the file failed with an honest parse error instead of
        # silently extracting zero rows.
        import xlrd

        book = xlrd.open_workbook(file_contents=file_bytes)
        wb = _XlrdWorkbookShim(book)

    result: list[dict] = []

    current_scheme: str | None = None
    as_of_month: date | None = None

    # NIPPON May-2026+ multi-sheet format: "Index" sheet maps 2-letter codes → scheme names.
    nippon_code_map: dict[str, str] = {}
    if amc_name == "NIPPON":
        for sn in wb.sheetnames:
            if sn.lower() == "index":
                import re as _re

                for irow in wb[sn].iter_rows(values_only=True):
                    cells = [str(c).strip() if c is not None else "" for c in irow]
                    non_empty = [c for c in cells if c and c.lower() not in ("none", "")]
                    if len(non_empty) >= 2 and _re.fullmatch(r"[A-Za-z]{2,5}", non_empty[0]):
                        nippon_code_map[non_empty[0].upper()] = non_empty[1]
                break
        if nippon_code_map:
            logger.info("mf_constituents_fetch NIPPON index map: %d entries", len(nippon_code_map))

    for sheet in wb.sheetnames:
        # Skip NIPPON's "Index" sheet — it's a code→name lookup, not portfolio data.
        if amc_name == "NIPPON" and sheet.lower() == "index":
            continue
        ws = wb[sheet]
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            continue

        col_map: dict[str, int] = {}
        rows_since_header = 0  # holdings extracted since col_map was (re)built
        current_scheme: str | None = None  # Reset per sheet for per-scheme files.
        # Item 5 (2026-07-12): a blank row after >=1 holding used to reset
        # col_map UNCONDITIONALLY (see the reset block below) — correct for a
        # true new-scheme boundary in a multi-scheme-per-sheet consolidated
        # file, wrong for EDELWEISS's PER-SCHEME sheets, which pad the SAME
        # scheme's own asset-class sub-tables (Equity, then blank, Debt
        # Instruments/Government Securities, then blank, Derivatives, Money
        # Market Instruments, TREPS/Reverse Repo, Accrued Interest, Net
        # Receivables — real May-2026 file, sheet "EEDGEF") with blank-row
        # separators too. The eager reset cleared col_map at the FIRST such
        # gap and it was NEVER re-established (no second "Name of the
        # Instrument" header ever appears in a per-scheme sheet), silently
        # dropping every asset-class sub-table after the first — confirmed:
        # sheet "EDBE30" (BHARAT Bond ETF - April 2030) captured only its
        # Listed-debt sub-table (weight_pct sum 88.86%), losing Government
        # Securities (~8%) and TREPS/accrued/net-receivables (~3%) entirely,
        # even though the file's own GRAND TOTAL row proves 100%. Fix: defer
        # the reset — a blank row after >=1 holding only ARMS a check; col_map
        # is cleared only if the row(s) that follow actually start a NEW
        # scheme (a real banner/name row, via the exact same candidate
        # detection + cleanup used at sheet-start below). A same-scheme
        # section label ("Government Securities", "Derivatives", "Money
        # Market Instruments", "TREPS / Reverse Repo") never satisfies that
        # detection, so col_map survives and every later sub-table keeps
        # extracting under the sheet's one true header.
        pending_scheme_check = False

        # For per-scheme files (e.g. MIRAE), infer scheme name from sheet name
        # if the sheet name looks like a scheme (contains "fund", "plan", etc.).
        # Also accept "Portfolio" which is common in MIRAE files.
        sheet_scheme: str | None = None
        # NIPPON multi-sheet: map 2-letter abbreviation to full scheme name via index.
        if amc_name == "NIPPON" and nippon_code_map.get(sheet.upper()):
            sheet_scheme = nippon_code_map[sheet.upper()]
        elif sheet and any(
            kw in sheet.lower()
            for kw in (
                "fund",
                "scheme",
                "plan",
                "etf",
                "index",
                "growth",
                "idcw",
                "direct",
                "regular",
                "portfolio",
                "fmp",
                "fof",
            )
        ):
            sheet_scheme = sheet

        for idx, row in enumerate(rows):  # noqa: B007
            row_strs = [str(c).strip() if c is not None else "" for c in row]

            # Detect as_of_month from header rows (e.g. "Portfolio as on 31-May-2025"
            # or "AS OF 31/05/2026").
            joined = " ".join(row_strs).lower()
            if as_of_month is None and (
                "portfolio as on" in joined
                or "as at" in joined
                or "month end" in joined
                or "as of" in joined
                or "as on" in joined
                # ZERODHA (2026-07-12, B103): its SEBI banner reads "MONTHLY
                # PORTFOLIO STATEMENT OF <scheme> FOR JUNE 2026" — confirmed
                # against all 19 real scheme files fetched live from
                # assets.zerodhafundhouse.com. It contains none of the "as
                # on"/"as of" phrases above, so the gate never fired and
                # as_of_month stayed None for the whole file; every row was
                # then silently dropped by _upsert_constituents's `if
                # row.get("as_of_month") is None: continue` — 0 rows written
                # despite `_parse_sebi_xlsx` extracting every ISIN/name/weight
                # correctly. "portfolio statement" is the standard SEBI
                # Regulation 59A banner phrase (present in every AMC's own
                # banner row, never in a holdings row), so it's a safe generic
                # trigger; the actual date is only set below if the new
                # "for <Month> <YYYY>" fallback regex also matches.
                or "portfolio statement" in joined
            ):
                import re

                # Raw-datetime banner cell (SBI, confirmed 2026-07-12): "PORTFOLIO
                # STATEMENT AS ON :" pairs with a genuine openpyxl datetime.datetime
                # cell, not text — real June-2026 file, sheet SMEEF ("SBI ESG
                # Exclusionary Strategy Fund"), banner cell holds
                # datetime.datetime(2026, 6, 30, 0, 0). str()-ing it for the text
                # regexes below produces "2026-06-30 00:00:00", which none of them
                # match (no month NAME, no "/" separator) — as_of_month stayed None
                # for the whole sheet until an unrelated footer note further down
                # the SAME sheet ("...month ending June 30, 2026...") happened to
                # match by accident. Every holdings row extracted before that
                # footer — all 48 ESG Exclusionary Strategy Fund rows, because
                # SMEEF is the FIRST scheme sheet in this file's order (no earlier
                # sheet's as_of_month to inherit) — got as_of_month=None and was
                # silently dropped by `_upsert_constituents`'s `if
                # row.get("as_of_month") is None: continue`. Checking the raw cell
                # type directly is strictly more reliable than any text regex and
                # fixes every AMC/scheme using this cell shape generically, not
                # just SBI's ESG fund.
                for _cell in row:
                    if isinstance(_cell, datetime):
                        as_of_month = _cell.date().replace(day=1)
                        break
                    if isinstance(_cell, date):
                        as_of_month = _cell.replace(day=1)
                        break

                # Try "DD-Mon-YYYY" or "DD Mon YYYY" format first.
                date_m = re.search(
                    r"(\d{1,2})[- ](\w+)[- ](\d{4})",
                    " ".join(row_strs),
                    re.IGNORECASE,
                )
                if as_of_month is None and date_m:
                    try:
                        from datetime import datetime as _dt

                        as_of_month = (
                            _dt.strptime(f"01-{date_m.group(2)[:3]}-{date_m.group(3)}", "%d-%b-%Y")
                            .date()
                            .replace(day=1)
                        )
                    except ValueError:
                        pass
                # Fallback: "DD/MM/YYYY" format (UTI style). TATA's own banner
                # ("Portfolio as on 31/05/26", confirmed 2026-07-08 — every
                # per-scheme sheet in the real May-2026 file) uses a 2-DIGIT
                # year instead; the strict `(\d{4})` silently never matched it
                # (no error, just as_of_month staying None forever), and
                # _upsert_constituents drops every row with no as_of_month —
                # a zero-rows-written failure with a scheme name that resolves
                # fine, the same failure shape as the ICICI comma-format bug
                # above. `(\d{2,4})` accepts both; a 2-digit year is widened to
                # the 2000s (the only era any live disclosure file can be in).
                if as_of_month is None:
                    slash_m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", " ".join(row_strs))
                    if slash_m:
                        try:
                            from datetime import date as _date

                            yr_raw = int(slash_m.group(3))
                            yr = yr_raw if yr_raw >= 100 else 2000 + yr_raw
                            as_of_month = _date(yr, int(slash_m.group(2)), 1)
                        except ValueError:
                            pass
                # Fallback: "Month DD, YYYY" format (MIRAE style: "May 31, 2026").
                # ICICI_PRU's own banners omit the space after the comma
                # ("Portfolio as on May 31,2026" / "Figures as on Mar 31,2026" —
                # confirmed 2026-07-07 across every sampled ICICI per-scheme
                # file), which the strict `,?\s+` used to reject outright —
                # every row in the file then kept `as_of_month=None` and
                # `_upsert_constituents` silently drops any row with no
                # as_of_month, producing zero_rows_upserted_scheme_unresolved
                # even though the scheme name resolves fine. `,?\s*` accepts
                # both the spaced (MIRAE) and unspaced (ICICI) comma form.
                if as_of_month is None:
                    month_m = re.search(r"([A-Za-z]+)\s+(\d{1,2}),?\s*(\d{4})", " ".join(row_strs))
                    if month_m:
                        try:
                            from datetime import datetime as _dt

                            as_of_month = (
                                _dt.strptime(
                                    f"01-{month_m.group(1)[:3]}-{month_m.group(3)}", "%d-%b-%Y"
                                )
                                .date()
                                .replace(day=1)
                            )
                        except ValueError:
                            pass
                # Fallback: bare "(for) <Month> <YYYY>" at the END of the row
                # (no day at all) — ZERODHA (2026-07-12, B103) banner:
                # "MONTHLY PORTFOLIO STATEMENT OF ZERODHA NIFTY 100 ETF FOR
                # JUNE 2026" (18/19 real scheme files). None of the three
                # day-anchored formats above can ever match it (there is no
                # day-of-month anywhere in the banner), so without this
                # fallback as_of_month stays None forever — same
                # zero-rows-written failure as the TATA/ICICI cases documented
                # above. Defaults to day=1 like every other format here.
                # "for" is OPTIONAL: ZEN50's own file (confirmed 2026-07-12,
                # the 19th real file) drops it entirely -- "...NIFTY 50 ETF
                # JUNE 2026". The whole match is anchored to the END of the
                # row (`$` after `.strip()`) rather than searched anywhere, so
                # a target-maturity scheme name that embeds its OWN
                # word+4-digit-year earlier in the SAME banner (e.g. "Nifty
                # SDL Sep 2027 Index Fund ..."; see _max_disclosure_month's
                # docstring for the real incident this class of bug caused)
                # can never be picked up instead of the true trailing
                # disclosure date -- SEBI's own mandated banner wording always
                # puts the period last.
                if as_of_month is None:
                    for_m = re.search(
                        r"\b(?:for\s+)?([A-Za-z]+)\s+(\d{4})\s*$",
                        " ".join(row_strs).strip(),
                        re.IGNORECASE,
                    )
                    if for_m:
                        try:
                            from datetime import datetime as _dt

                            as_of_month = (
                                _dt.strptime(
                                    f"01-{for_m.group(1)[:3]}-{for_m.group(2)}", "%d-%b-%Y"
                                )
                                .date()
                                .replace(day=1)
                            )
                        except ValueError:
                            pass
                # Fail-closed future guard (see _max_disclosure_month): reject
                # and keep scanning later rows for a plausible as-of instead.
                if as_of_month is not None and as_of_month > _max_disclosure_month():
                    logger.info(
                        "mf_constituents_fetch amc=%s rejecting implausible future "
                        "as-of %s (row %d)",
                        amc_name,
                        as_of_month,
                        idx,
                    )
                    as_of_month = None

            # Detect scheme name rows (usually bold / standalone text rows).
            # HDFC's per-scheme disclosure files (manual-ingest inbox, ~88 files) title
            # each sheet with a scheme-name banner MERGED across MOST (not necessarily
            # all) columns — e.g. cols 0-9 all literally read "HDFC Liquid Fund (An Open
            # ended Liquid scheme)" while cols 10-11 hold unrelated trailing metadata
            # ("Income", "Hybrid"). openpyxl's read_only=True mode returns the SAME value
            # for every cell in a merge instead of None-padding it, so `non_empty` here
            # has the banner text repeated N times PLUS a couple of unrelated trailing
            # values — not the single entry the original AMCs' banner rows produce.
            # Using the row's MOST COMMON value (appearing >= 2x, or the sole value when
            # there's exactly one) as the candidate accepts this shape without weakening
            # the check for anyone else: a genuine holdings row never has any value
            # repeated across 2+ of its columns (name/ISIN/quantity/value/etc. are all
            # distinct), so this can't misfire on real data.
            non_empty = [s for s in row_strs if s and s.lower() not in ("none", "")]
            # Item 5: also run candidate detection when col_map is still SET
            # but a blank-row gap armed `pending_scheme_check` — see its
            # docstring above. Sheet-start behavior (`not col_map`) is
            # unchanged; this only widens the check for the deferred-reset
            # case.
            if non_empty and (not col_map or pending_scheme_check):
                _val_counts = Counter(non_empty)
                _top_val, _top_count = _val_counts.most_common(1)[0]
                if _top_count >= 2 or len(non_empty) == 1:
                    candidate = _top_val
                else:
                    candidate = ""
                    # SBI's per-scheme "Portfolio Details" sheets (manual-ingest
                    # inbox, confirmed 2026-07-07 — 461 files) put the scheme
                    # name in a SEPARATE cell from its "SCHEME NAME :" label
                    # (e.g. row = ['', '', 'SCHEME NAME :', 'SBI-ETF Nifty 50',
                    # ...]) rather than UTI's single-cell "SCHEME:<name>" form
                    # already handled above — a genuine 2-distinct-value row,
                    # so the merged-banner heuristic above correctly rejects it
                    # (candidate stays ""). Recover it explicitly: find the
                    # label cell and take the next non-empty cell in the row.
                    import re as _re_schemename  # local import — `re` is shadowed as a
                    # function-local name elsewhere in this function (other branches
                    # do `import re` inline), so the module-level import can't be
                    # relied on here; alias avoids re-triggering that shadowing.

                    for _ci, _cell in enumerate(row_strs):
                        if _re_schemename.fullmatch(
                            r"scheme\s*name\s*:?", _cell.strip(), _re_schemename.IGNORECASE
                        ):
                            for _nv in row_strs[_ci + 1 :]:
                                if _nv and _nv.lower() not in ("none", ""):
                                    candidate = _nv.strip()
                                    break
                            break
                    # ABSL's Index-sheet-style per-scheme banner (confirmed
                    # 2026-07-08, ~103 schemes): a genuine 2-distinct-value row
                    # pairing a short fund CODE with the real scheme name
                    # (e.g. ['ABBSEIIF', 'ADITYA BIRLA SUN LIFE BSE INDIA
                    # INFRASTRUCTURE INDEX FUND', ...]) — a fund code never
                    # contains a scheme-name keyword, so when exactly ONE of
                    # the two values does, that one is unambiguously the name.
                    if not candidate and len(non_empty) == 2:
                        _scheme_kws = (
                            "fund",
                            "scheme",
                            "plan",
                            "etf",
                            "index",
                            "growth",
                            "idcw",
                            "direct",
                            "regular",
                            "fmp",
                            "fof",
                        )
                        _kw_hits = [
                            v for v in non_empty if any(kw in v.lower() for kw in _scheme_kws)
                        ]
                        # ICICI's per-scheme files pair a "Figures as on <date>"
                        # cell with a "Fund Size Rs. <n> in Lakhs" cell (confirmed
                        # 2026-07-09, 134 files) — "Fund Size" contains the same
                        # "fund" keyword a real scheme name would, so it wins the
                        # single-keyword-hit check below and overwrites the
                        # correctly-detected current_scheme from an earlier row.
                        # It is never itself a scheme name, so exclude it before
                        # the keyword-hit disambiguation runs. Same treatment for
                        # MOTILAL_OSWAL's "Back To Index" nav-link label (see
                        # _BACK_TO_INDEX_RE docstring above).
                        _kw_hits = [
                            v
                            for v in _kw_hits
                            if not _FUND_SIZE_BANNER_RE.match(v)
                            and not _BACK_TO_INDEX_RE.match(v.strip())
                        ]
                        if len(_kw_hits) == 1:
                            candidate = _kw_hits[0]
                        else:
                            # Ambiguous (0 or both matched) — e.g. a fund CODE
                            # can coincidentally contain "ETF"/"FUND" as a bare
                            # substring ("C10YGETF" ends in "ETF"). Fall back
                            # to whitespace: a fund code is always a single
                            # space-free token; a real AMFI/SEBI scheme name
                            # always has spaces.
                            _spaced = [
                                v
                                for v in non_empty
                                if " " in v.strip()
                                and not _FUND_SIZE_BANNER_RE.match(v)
                                and not _BACK_TO_INDEX_RE.match(v.strip())
                            ]
                            if len(_spaced) == 1:
                                candidate = _spaced[0]
            else:
                candidate = ""
            # Reject a candidate that is itself a SEBI section-header /
            # subtotal marker ("a) Listed/awaiting listing...", "Sub Total",
            # etc. — same _SECTION_HEADER_RE already used to keep these out of
            # constituent rows below). Without this, a genuine section header
            # inside a multi-asset-class SBI file (e.g. "a) Mutual Fund Units /
            # Exchange Traded Funds") satisfies the single-value + keyword
            # ("fund") checks below and silently OVERWRITES the real
            # current_scheme mid-file (confirmed 2026-07-07, SBI Multi Asset
            # Allocation Fund.xlsx).
            if candidate and _SECTION_HEADER_RE.search(candidate):
                candidate = ""
            # Reject a bare scheme-TYPE description row (see
            # _SCHEME_TYPE_DESCRIPTION_RE docstring) — confirmed 2026-07-08 in
            # ABSL's legacy .xls files, same overwrite-current_scheme failure
            # mode as the section-header case just above.
            if candidate and _SCHEME_TYPE_DESCRIPTION_RE.search(candidate):
                candidate = ""
            if candidate:
                # Strip "SCHEME:" prefix used by UTI and some other AMCs.
                if candidate.upper().startswith("SCHEME:"):
                    candidate = candidate[7:].strip()
                # Strip "Portfolio of ..." / "Portfolio statement of ..." banner
                # prefixes (KOTAK/EDELWEISS sheet titles, 2026-07-07) so the
                # pg_trgm scheme-name resolution matches the bare scheme name.
                # QUANTUM (2026-07-10) prefixes a frequency word and a "the"
                # ("Monthly Portfolio Statement of the Quantum X Fund ...") —
                # generalized from the fixed KOTAK/EDELWEISS prefix pair.
                import re as _re_banner  # local alias — `re` is function-shadowed here

                candidate = _re_banner.sub(
                    r"^(?:(?:monthly|fortnightly|half[- ]?yearly|annual)\s+)?"
                    r"portfolio(?:\s+statement)?\s+of\s+(?:the\s+)?",
                    "",
                    candidate,
                    flags=_re_banner.IGNORECASE,
                ).strip()
                # Strip a trailing "as on <date>" clause from the same banners
                # ("Kotak X Fund as on 31-May-2026" / "EDELWEISS Y AS ON MAY 31,
                # 2026") — the date is period metadata, not part of the scheme
                # name the pg_trgm ISIN resolution should match.
                import re as _re_ason

                candidate = _re_ason.sub(
                    r"\s+as\s+on\s+.+$", "", candidate, flags=_re_ason.IGNORECASE
                ).strip()
                # "... for the period ended June 30, 2026" (QUANTUM) — same
                # period-metadata class as the "as on" clause above.
                candidate = _re_ason.sub(
                    r"\s+for\s+the\s+period\s+ended\s+.+$",
                    "",
                    candidate,
                    flags=_re_ason.IGNORECASE,
                ).strip()
                # Reject noise rows like "SCHEME CODE002STARTS" that aren't real names.
                if any(kw in candidate.upper() for kw in ("CODE002", "STARTS", "ENDS")):
                    candidate = ""
                # Reject AMC HOUSE banners ("SBI MUTUAL FUND", "ICICI Prudential
                # Mutual Fund") — a letterhead row, never a scheme. It contains
                # "fund" so it passes the keyword gate below and then enters
                # fuzzy ISIN resolution as a garbage query (confirmed 2026-07-10:
                # SBI Tax Advantage Series files resolved banner "SBI MUTUAL
                # FUND", top master similarity 0.263 — one master rename away
                # from a wrong-fund write). No real master scheme name ends in
                # the bare words "mutual fund".
                import re as _re_house  # local alias — `re` is shadowed as a
                # function-local name elsewhere in this function (other
                # branches do `import re` inline), same workaround as
                # _re_ason/_re_local below.

                if candidate and _re_house.fullmatch(
                    r"[\w&.\- ]*mutual\s+fund\s*", candidate, flags=_re_house.IGNORECASE
                ):
                    candidate = ""
                # Reject rows starting with parentheses or other indicators of descriptions (e.g. MIRAE).
                if candidate and not candidate[0].isalnum():
                    candidate = ""
                # HDFC appends a boilerplate SEBI scheme-TYPE disclaimer in parens, e.g.
                # "(An Open ended Liquid scheme)" / "(An open ended Scheme replicating/
                # tracking NIFTY 1D Rate Index TRI)" — never a Direct/Regular/Growth
                # disambiguator (unlike some other AMCs' legitimate "(Direct Plan)"
                # qualifiers, which this deliberately does NOT touch), so stripping it
                # only improves the pg_trgm scheme-name match in _resolve_scheme_isins,
                # never loses information needed to pick the right ISIN.
                if candidate:
                    import re as _re_local  # local import — `re` is shadowed as a

                    # function-local name elsewhere in this function (other branches
                    # do `import re` inline), so the module-level import can't be
                    # relied on here; alias avoids re-triggering that shadowing.
                    # Close-ended schemes are correctly written "(A Close
                    # Ended...)" not "(An Close Ended...)" per English grammar
                    # (a/an depends on the following word's sound) — confirmed
                    # 2026-07-09 in HDFC's FMP and "Charity Fund for Cancer
                    # Cure" close-ended disclosures, where the literal "an"
                    # requirement left the whole tenure/risk disclaimer
                    # attached and broke pg_trgm scheme-name resolution.
                    # ICICI's Fund-of-Funds disclaimers wrap onto a second
                    # line inside the SAME cell (confirmed 2026-07-09, e.g.
                    # "...investing predominantly in Units of passive domestic
                    # sector/multi sector based \nEquity Oriented Exchange
                    # Traded Funds (ETFs)") — `.` never matches `\n` without
                    # DOTALL, so `.*$` silently failed to match past the
                    # embedded newline and the sub() did nothing at all,
                    # leaving the ENTIRE multi-line disclaimer attached (worse
                    # than a partial strip — pg_trgm similarity against the
                    # bare fund name in mf_funds dropped to near zero).
                    # ICICI's "Fund of Funds" scheme banners sometimes state
                    # the disclaimer WITHOUT wrapping it in its own parens at
                    # all (confirmed 2026-07-09, e.g. "... Fund (FOF)  An open
                    # ended fund of funds scheme investing ..." -- the "(FOF)"
                    # paren belongs to the real name, and "An open ended..."
                    # simply follows with no parens of its own). The leading
                    # `\(` is therefore optional, not mandatory.
                    candidate = _re_local.sub(
                        r"\s*\(?(?:a|an)\s+(open|close)[\s-]*ended.*$",
                        "",
                        candidate,
                        flags=_re_local.IGNORECASE | _re_local.DOTALL,
                    ).strip()
                # Scheme rows often start with scheme-type keywords. "fof"
                # (Fund of Funds) is its own SEBI category abbreviation, e.g.
                # "ICICI Prudential Multi Sector Passive FOF" -- it never
                # spells out "fund" once its own disclaimer clause (which DID
                # contain "fund", via "Fund of Funds") is correctly stripped
                # above, so it needs its own keyword entry here (confirmed
                # 2026-07-09 -- without it, a correctly-stripped FOF name
                # failed this gate and silently fell back to whatever
                # current_scheme an EARLIER row had set, e.g. the AMC's own
                # "ICICI Prudential Mutual Fund" banner). Same problem for
                # "FMP" (Fixed Maturity Plan) -- e.g. "HDFC FMP 1269D March
                # 2023" -- confirmed 2026-07-09: 10 HDFC FMP files sat in
                # status='unsupported' (0 rows extracted at all, a stricter
                # failure than the zero_rows_upserted_scheme_unresolved B83
                # fixed) because "fmp" alone matches none of the other
                # keywords either.
                _is_scheme_candidate = candidate and any(
                    kw in candidate.lower()
                    for kw in (
                        "fund",
                        "scheme",
                        "plan",
                        "etf",
                        "index",
                        "growth",
                        "idcw",
                        "direct",
                        "regular",
                        "fof",
                        "fmp",
                    )
                )
                if pending_scheme_check:
                    # Item 5: a deferred blank-row-gap check (see the reset
                    # block below) only earns a col_map reset when this row
                    # is a genuinely NEW, DIFFERENT scheme — the exact same
                    # keyword gate a same-scheme section label ("Government
                    # Securities", "Derivatives", "Money Market Instruments",
                    # "TREPS / Reverse Repo") already fails today, so this
                    # never fires for those. Real multi-scheme-per-sheet
                    # files (the reset's original purpose) still reset here,
                    # unchanged.
                    if _is_scheme_candidate and candidate != current_scheme:
                        current_scheme = candidate
                        col_map = {}
                        rows_since_header = 0
                    pending_scheme_check = False
                elif _is_scheme_candidate:
                    current_scheme = candidate

            # Fallback for per-scheme files (e.g. MIRAE): use sheet name as scheme if no scheme detected yet.
            # For MIRAE, also use sheet name if header was detected but no explicit scheme row was found.
            if not current_scheme and sheet_scheme and col_map:
                current_scheme = sheet_scheme
                if amc_name == "MIRAE":
                    logger.info(
                        "mf_constituents_fetch MIRAE using sheet_scheme: '%s'", current_scheme
                    )
            # For MIRAE specifically, if we have a header but still no scheme name,
            # and the sheet looks like a scheme name, use the sheet name directly.
            if not current_scheme and amc_name == "MIRAE" and sheet and col_map:
                current_scheme = sheet
                logger.info(
                    "mf_constituents_fetch MIRAE fallback using sheet name directly: '%s'", sheet
                )

            # Detect header row (contains "Name of Instrument" or similar).
            # Item 5 (2026-07-12): no longer gated on `not col_map` — SBI's
            # real multi-asset-allocation files (see
            # test_parse_sebi_xlsx_rejects_section_header_as_scheme_name_midfile)
            # genuinely REPEAT this exact header row before each asset-class
            # sub-table, and since col_map now survives ordinary blank-row
            # gaps (it no longer resets col_map itself — see the
            # pending_scheme_check block below), the old `not col_map` gate
            # would leave the STALE first-table col_map in place and read the
            # repeated header row's own literal cell text ("Name of the
            # Instrument / Issuer", "ISIN", ...) as if it were a holding.
            # A genuine header row always REPLACES col_map with the freshest
            # layout, which is safe even when nothing changed (identical
            # dict rebuild) and correct on the rare AMC where a later
            # sub-table's columns differ from the first.
            #
            # `len(s) <= 60` (2026-07-12): SBI's ESG-scored schemes add two
            # BRSR-disclosure hyperlink columns per holding (confirmed real
            # June-2026 file, sheet SMEEF / SBI ESG Exclusionary Strategy
            # Fund) — one older BSE URL shape is
            # "https://www.bseindia.com/stockinfo/AnnPdfOpen.aspx?Pname=..."
            # (row 21, Ultratech Cement Ltd.), which coincidentally contains
            # BOTH "name" (inside "Pname=") and "stock" (inside "stockinfo")
            # as bare substrings — an ordinary holding row was misdetected as
            # a NEW header row, wiping col_map and rebuilding it from that
            # row's own garbage cell values (numbers/URLs), silently
            # dropping every real holding for the rest of the sheet (only
            # 11 of 42 equity rows survived, weight_pct sum 51.64% instead
            # of ~100%). Every genuine SEBI header cell seen across every
            # real AMC file so far is a short column-label phrase (longest:
            # "Name of the Instrument / Issuer", 32 chars) — a URL or a
            # boilerplate disclosure sentence is always far longer, so
            # capping the cell length this heuristic considers can only
            # ever REJECT a false match, never a real header.
            if any(
                len(s) <= 60
                and "name" in s.lower()
                and ("instrument" in s.lower() or "security" in s.lower() or "stock" in s.lower())
                for s in row_strs
            ):
                col_map = {}
                for ci, cell in enumerate(row_strs):
                    col_map[_normalize_col(cell)] = ci
                rows_since_header = 0
                pending_scheme_check = False
                continue

            # Data rows — only after header detected.
            if col_map and current_scheme:
                row_dict = _extract_sebi_row(
                    row_strs, col_map, current_scheme, amc_name, as_of_month
                )
                if row_dict:
                    result.append(row_dict)
                    rows_since_header += 1
                    # Item 5 (2026-07-12): a "grand total"/"net assets"/
                    # "portfolio total" row (is_total_row) is the file's OWN
                    # declaration that the holdings table just ended. Because
                    # col_map now survives ordinary blank-row gaps (above), a
                    # sheet's FOOTER (NAV-per-plan-option table, numbered
                    # SEBI disclosure notes, a repeated "Scheme Name / Risk-
                    # O-Meter" mini-table) would otherwise keep matching the
                    # stale holdings col_map and get mis-extracted as fake
                    # constituent rows — confirmed real: 1,298 such rows
                    # across the May-2026 file before this guard (e.g.
                    # "Direct Plan Growth Option" paired with a NAV number
                    # landing in the ISIN column). Clearing col_map here is
                    # exactly the pre-item-5 blank-row reset's job, just
                    # triggered on a stronger, unambiguous signal instead of
                    # merely on blank. A genuinely NEW scheme after this in a
                    # multi-scheme-per-sheet file still works — the
                    # pending_scheme_check candidate detection below fires
                    # unchanged (col_map is empty by then, same as before).
                    if row_dict.get("is_total_row"):
                        col_map = {}
                        rows_since_header = 0

                # A blank row after >=1 holding MIGHT be a new-scheme
                # boundary (multi-scheme-per-sheet consolidated files) — but
                # only arm the check here; do NOT clear col_map yet. Item 5
                # (2026-07-12): the earlier unconditional `col_map = {}` here
                # was correct for a genuine new scheme but silently dropped
                # every later same-scheme asset-class sub-table (EDELWEISS
                # pads a blank row between EVERY section: Equity, Debt,
                # Government Securities, Derivatives, Money Market
                # Instruments, TREPS/Reverse Repo, ...) because no second
                # header row ever reappears in a per-scheme sheet to
                # re-populate col_map. The candidate-detection block above
                # (see `pending_scheme_check`) now does the actual reset,
                # and only for a confirmed, DIFFERENT scheme name — a
                # same-scheme section label leaves col_map (and therefore
                # extraction) untouched. EDELWEISS (2026-07-07) pads 1-2
                # blank rows between the header and the first holding too;
                # the `rows_since_header` guard (unchanged) still prevents
                # arming before any data row was ever read.
                if not any(s for s in row_strs if s and s.lower() not in ("none", "")):
                    if rows_since_header:
                        pending_scheme_check = True

    return result


def _parse_sebi_csv(csv_text: str, amc_name: str) -> list[dict]:
    """Parse a SEBI-format monthly portfolio disclosure CSV.

    Same column-matching logic as the XLSX parser.
    """
    result: list[dict] = []
    current_scheme: str | None = None
    as_of_month: date | None = None
    col_map: dict[str, int] = {}

    reader = csv.reader(io.StringIO(csv_text))
    for row in reader:
        row_strs = [c.strip() for c in row]

        joined = " ".join(row_strs).lower()
        if as_of_month is None and (
            "portfolio as on" in joined
            or "as at" in joined
            or "as of" in joined
            or "as on" in joined
            or "month end" in joined
        ):
            import re

            date_m = re.search(r"(\d{1,2})[- ](\w+)[- ](\d{4})", " ".join(row_strs), re.IGNORECASE)
            if date_m:
                try:
                    from datetime import datetime as _dt

                    as_of_month = (
                        _dt.strptime(f"01-{date_m.group(2)[:3]}-{date_m.group(3)}", "%d-%b-%Y")
                        .date()
                        .replace(day=1)
                    )
                except ValueError:
                    pass
            # Fail-closed future guard (see _max_disclosure_month) — same
            # target-maturity-name trap as the XLSX path, mirrored here.
            if as_of_month is not None and as_of_month > _max_disclosure_month():
                as_of_month = None
            # Fallback: "Month DD, YYYY" format (MIRAE style: "May 31, 2026").
            # `,?\s*` (not `,?\s+`) so an unspaced comma form (ICICI_PRU's own
            # banners: "Portfolio as on May 31,2026") still matches — see the
            # matching comment in _parse_sebi_xlsx above, same fix mirrored here
            # for CSV-format disclosures.
            if as_of_month is None:
                month_m = re.search(r"([A-Za-z]+)\s+(\d{1,2}),?\s*(\d{4})", " ".join(row_strs))
                if month_m:
                    try:
                        from datetime import datetime as _dt

                        as_of_month = (
                            _dt.strptime(
                                f"01-{month_m.group(1)[:3]}-{month_m.group(3)}", "%d-%b-%Y"
                            )
                            .date()
                            .replace(day=1)
                        )
                    except ValueError:
                        pass
            if as_of_month is not None and as_of_month > _max_disclosure_month():
                as_of_month = None

        non_empty = [s for s in row_strs if s]
        if len(non_empty) == 1 and not col_map:
            candidate = non_empty[0]
            if any(
                kw in candidate.lower()
                for kw in (
                    "fund",
                    "scheme",
                    "plan",
                    "etf",
                    "index",
                    "growth",
                    "idcw",
                    "direct",
                    "regular",
                    "fmp",
                    "fof",
                )
            ):
                current_scheme = candidate

        if not col_map and any(
            "name" in s.lower() and ("instrument" in s.lower() or "security" in s.lower())
            for s in row_strs
        ):
            for ci, cell in enumerate(row_strs):
                col_map[_normalize_col(cell)] = ci
            continue

        if col_map and current_scheme:
            row_dict = _extract_sebi_row(row_strs, col_map, current_scheme, amc_name, as_of_month)
            if row_dict:
                result.append(row_dict)

            if not any(s for s in row_strs if s):
                col_map = {}

    return result


# Section-header / subtotal / grand-total rows that some AMC disclosure sheets
# interleave among actual holding rows — e.g. "(a)  Listed/awaiting listing on
# Stock Exchanges", "(b) Unlisted", "Sub Total". Name-pattern backstop for the
# 2026-07 INF789F01WY2 incident (docs/rca/README.md) — structural detection in
# _extract_sebi_row (missing ISIN + no numbers) is the primary guard; this
# catches header rows that DO carry a subtotal weight/value of their own.
# TATA (B87/B88, 2026-07-08) labels EVERY asset-class subtotal as a TRAILING
# "... TOTAL" suffix instead ("EQUITY & EQUITY RELATED TOTAL") — the opposite
# shape of UTI's "TOTAL: ..." prefix already matched above; without this,
# every TATA scheme's asset-class subtotals were silently counted as real
# holdings (weight_pct_sum inflated to 280-400%, tripping
# `_drop_over_covered_funds`'s >105% guard for 66/67 real schemes in the real
# May-2026 file). "... total$" also catches "PORTFOLIO TOTAL" — handled by
# the is_total_row keyword list above so it's kept (not dropped) when it
# carries a market_value_cr.
# EDELWEISS (item 5, 2026-07-12): "Investment in Mutual fund" / "Investment in
# Exchange Traded Fund" are the AMC's own asset-class sub-section labels for a
# scheme's holdings of OTHER funds/ETFs (confirmed real May-2026 file, sheets
# EEARBF/EEESSF/EEMAAF/EEMOFF) — genuinely contain "fund"/"etf", so once the
# blank-row-gap `pending_scheme_check` (see _parse_sebi_xlsx) started treating
# ANY keyword-matching single-value row as a candidate new scheme, these two
# labels wrongly won that check and clobbered `current_scheme` mid-sheet,
# dropping every real holding after them (confirmed: Arbitrage Fund's
# weight_pct sum fell to 28.62% without this exclusion, 100.00% with it — the
# 4 real "invested into Edelweiss's own Liquid/Money-Market/Low-Duration
# funds" rows right after the label were the first casualty). No real scheme
# name is ever phrased "Investment in ...", so this can't reject one.
#
# SBI (2026-07-12): the SAME EDELWEISS-class bug, SBI's own wording for the
# same two SEBI-standard "OTHERS"/EQUITY sub-category labels — "Alternative
# Investment Funds" (every debt-ish scheme's mandatory CDMDF line) and
# "Foreign Securities and /or overseas ETF" — confirmed real June-2026 file:
# whenever a scheme genuinely HOLDS something in that sub-category, the label
# row prints with NO trailing "NIL NIL" padding (unlike every scheme that
# doesn't), so it's a BARE single-cell row exactly like EDELWEISS's case —
# `len(non_empty) == 1` wins the candidate check unconditionally, and both
# labels contain "fund"/"etf". Confirmed damage: 26 rows of REAL "SBI
# Floating Rate Debt Fund"/"SBI Multicap Fund"/etc interest-rate-swap
# holdings (e.g. sheet SFRDF, "Deutsche Bank AG 09-06-2031") got attributed
# to a fake scheme literally named "Alternative Investment Funds" instead —
# and every row between the label and the next real header (including the
# scheme's own genuine CDMDF/TREPS/GRAND TOTAL rows) was silently dropped
# because the label's col_map reset was never re-populated until the
# DERIVATIVES section's own header appeared, sheets later. No real SBI
# scheme name is ever phrased this way (confirmed against the file's own
# 125-row "Index" sheet), so this can't reject a real one.
_SECTION_HEADER_RE = re.compile(
    r"^\s*\(?[a-z]\)|^\s*(sub\s*)?total|listed/awaiting|^unlisted$|total\s*$"
    r"|^investment\s+in\s+(mutual\s+fund|exchange\s+traded\s+fund)\b"
    r"|^alternative\s+investment\s+funds\s*$"
    r"|^foreign\s+securities\s+and\s*/?\s*or\s+overseas\s+etf\s*$",
    re.IGNORECASE,
)

# A bare SEBI scheme-TYPE description row — e.g. ABSL's "An open ended Index
# Fund replicating the BSE India Infrastructure Total Return Index" (its own
# row, no scheme name attached) or SBI's "An Open Ended Exchange Traded
# Scheme" — every SEBI-format scheme-type description starts with this exact
# "An open/close ended ..." phrasing per the mandated circular wording; a real
# scheme name never starts this way (it starts with the AMC's own brand name).
# Confirmed 2026-07-08: this row satisfies the single-value candidate check
# below AND contains "fund"/"scheme", so without this rejection it silently
# overwrites the real (correctly-detected, earlier-row) current_scheme with
# the scheme's TYPE description instead of its NAME.
_SCHEME_TYPE_DESCRIPTION_RE = re.compile(r"^\s*an?\s+(open|close)[\s-]*ended\b", re.IGNORECASE)

# ICICI's per-scheme portfolio sheets always pair an "as on <date>" cell with a
# "Fund Size Rs. <amount> in Lakhs" / "AUM of the Scheme as on <date> ..." cell
# in the same 2-value row (confirmed 2026-07-09, 134 files) — this is AUM
# metadata, never a scheme name, but contains the same "fund" keyword the
# 2-value scheme-name-vs-fund-code disambiguation (see ABSL comment below)
# looks for, so it must be excluded before that check runs.
_FUND_SIZE_BANNER_RE = re.compile(r"^(fund\s+size|aum\s+of\s+the\s+scheme)\b", re.IGNORECASE)

# MOTILAL_OSWAL's per-scheme sheets pair a "Back To Index" navigation-link
# label with the real scheme name in the SAME 2-value banner row (confirmed
# 2026-07-08, e.g. ['Back To Index', 'Motilal Oswal Nifty 50 ETF']) — "Back To
# INDEX" itself contains the "index" scheme-type keyword (a real scheme name
# can legitimately be "... Index Fund"), so both values satisfied the
# keyword-hit disambiguation below and the row stayed ambiguous — every
# per-scheme sheet in the real file extracted ZERO rows (col_map/current_scheme
# never got set) despite each sheet's data being otherwise perfectly
# SEBI-standard. Never a scheme name; exclude before the keyword-hit check.
_BACK_TO_INDEX_RE = re.compile(r"^back\s+to\s+index$", re.IGNORECASE)

# SEBI sheets sometimes prefix "Name of Instrument" with a short instrument-type
# code, e.g. UTI writes "EQ - ABB INDIA LTD.". 2-4 caps + " - " is never how a
# real company name starts, so this can't over-strip a genuine holding name.
_INSTRUMENT_PREFIX_RE = re.compile(r"^[A-Z]{2,4}\s*-\s*")


def _extract_sebi_row(
    row_strs: list[str],
    col_map: dict[str, int],
    scheme_name: str,
    amc_name: str,
    as_of_month: date | None,
) -> dict | None:
    """Extract one constituent row from a parsed SEBI row using loose column matching.

    Returns None if the row has no constituent name, or is a section-header /
    subtotal / grand-total row rather than an actual holding — see
    docs/rca/README.md (INF789F01WY2, 2026-05, weight_pct sum ~200%).
    §8.4: market_value_cr and weight_pct are taken directly from the file — never computed
    from AMC-level totals.
    """

    # amc_name is carried through for source provenance on the returned dict.
    def _get(keys: list[str]) -> str:
        for key in keys:
            for col_name, ci in col_map.items():
                if key in col_name and ci < len(row_strs):
                    val = row_strs[ci]
                    if val and val.lower() not in ("none", "n/a", "-", ""):
                        return val
        return ""

    constituent_name = _get(
        [
            "name of instrument",
            "name of security",
            "name of stock",
            "name of the instrument",
        ]
    )
    if not constituent_name:
        # KOTAK (2026-07-07): the name header sits in a merged block whose LABEL
        # lands in col 0 while every VALUE lands 2 cols right (openpyxl read-only
        # gives the label to the first merged cell only). Generic recovery: when
        # the mapped name column is empty but the row carries a plausible ISIN,
        # the holding's name is the nearest non-empty cell LEFT of the ISIN cell
        # (the SEBI format always places the name immediately before the ISIN).
        isin_ci = next((ci for col_name, ci in col_map.items() if "isin" in col_name), None)
        if isin_ci is not None and isin_ci < len(row_strs):
            isin_val = row_strs[isin_ci].strip().upper()
            if len(isin_val) == 12 and isin_val[:2].isalpha():
                for ci in range(isin_ci - 1, -1, -1):
                    cell = row_strs[ci].strip()
                    if cell and cell.lower() not in ("none", "n/a", "-"):
                        constituent_name = cell
                        break
    if not constituent_name:
        return None

    # Strip display-only instrument-type prefix (confirmed on UTI's "EQ - " rows).
    constituent_name = _INSTRUMENT_PREFIX_RE.sub("", constituent_name).strip() or constituent_name

    # Skip total/sub-total rows AS HOLDINGS -- but keep them in the returned dict
    # (flagged is_total_row) when they carry a market_value_cr, so the caller can
    # find the scheme's overall AUM. Root-cause fix 2026-07-05: total-labeled rows
    # were previously dropped here unconditionally, silently discarding the very
    # rows that carry AUM -- the real reason `mf_funds.aum_crore` stayed 100% NULL
    # in prod despite `_upsert_constituents` already having AUM-detection code.
    # Deliberately NARROW: only "grand total" / "net assets" -- a bare "total"
    # match is unsafe, since several AMCs (UTI) label EVERY asset-class subtotal
    # "TOTAL:(a) Listed..." / "TOTAL: EQUITY AND EQUITY RELATED" / "TOTAL: MONEY
    # MARKET INSTRUMENTS" etc. within the SAME table shape as real holdings --
    # broadening this to bare "total" was tried and reverted 2026-07-05 after it
    # caused a sub-category subtotal (not the scheme's true AUM) to be written as
    # if it were the grand total for UTI schemes (verified against a real UTI
    # file: the scheme's actual "Total Net Assets" row lives in a differently
    # shaped summary block that isn't captured by this row-level parse at all,
    # so UTI schemes correctly get no aum_map entry from this source rather than
    # a wrong one). NIPPON's literal "GRAND TOTAL" row IS in the same table shape
    # as real holdings and is captured correctly by this narrower match.
    #
    # B87/B88 (2026-07-08): TATA's own per-scheme sheets literally spell the
    # scheme's true grand total "PORTFOLIO TOTAL" (a real, high-confidence
    # marker equivalent to NIPPON's "GRAND TOTAL" above) -- add it alongside.
    # TATA's OTHER, ambiguous asset-class subtotals ("EQUITY & EQUITY RELATED
    # TOTAL", "CASH / NET CURRENT ASSET", ...) are handled separately below by
    # widening `_SECTION_HEADER_RE` to also catch a trailing "... TOTAL"
    # suffix (TATA's shape) alongside the existing "TOTAL ..." prefix shape
    # (UTI's) -- those get dropped ENTIRELY (never held, never counted toward
    # AUM), not promoted into this AUM-eligible category, matching how a bare
    # "Sub Total" already behaves.
    is_total_row = any(
        kw in constituent_name.lower() for kw in ("grand total", "net assets", "portfolio total")
    )

    isin_col = _get(["isin", "isin code"])

    # MOTILAL_OSWAL's header reads "% to Net Asset" (singular "Asset", every
    # other AMC's header says "Assets" plural or "NAV") — add the singular
    # form explicitly rather than a substring match that could accidentally
    # widen to unrelated headers. SBI's per-scheme "Portfolio Details" sheets
    # header it "% to AUM" (confirmed 2026-07-10 — the reason every SBI
    # constituent row carried weight_pct NULL).
    weight_pct_raw = _get(
        [
            "% to nav",
            "% of net assets",
            "% to net assets",
            "% to net asset",
            "% to aum",
            # HSBC spells it out with no % symbol ("Percentage to Net
            # Assets", confirmed 2026-07-10 — all 45 HSBC funds carried
            # weight_pct NULL).
            "percentage to net assets",
            "weight",
            "% of nav",
        ]
    )
    weight_pct: float | None = None
    if weight_pct_raw:
        try:
            weight_pct = float(weight_pct_raw.replace(",", "").replace("%", "").strip())
            # REMOVED 2026-07-12 (B103-class, item 4c): a blind `*= 100` used to
            # live here for MOTILAL_OSWAL, on the claim that its "% to Net
            # Asset" column stores an Excel percentage-format FRACTION. Real
            # files fetched live 2026-07-12 (May-2026 AND June-2026, both
            # straight from motilaloswalmf.com's own AEM API) disprove that for
            # the CURRENT format: row 12 of sheet "YO01" reads
            # `(1, 'HDFC Bank Limited', 'INE040A01034', 'Banks', 108786, 868.06,
            # 11.14, ...)` — col 6 ("% to Net Assets") is already a plain
            # percentage number (11.14), not a <1 fraction. The blind multiply
            # turned every row's weight_pct 100x too large (11.14 -> 1114.0),
            # so every one of the June file's 86 schemes summed to exactly
            # 10000.00% and `_drop_over_covered_funds`'s >105% guard (below,
            # in `_upsert_constituents`) discarded all 6,369 extracted rows —
            # the true cause of the parsed_zero_written WARNING, not an
            # as_of_month problem (as_of_month parsed correctly as 2026-06-01
            # for every row from the "MONTHLY PORTFOLIO STATEMENT AS ON JUNE
            # 30, 2026" banner). weight_pct is now left as the file states it;
            # `_normalize_fraction_weight_groups` (group-sum-based, already the
            # shared mechanism for ABSL/EDELWEISS/ICICI_PRU/MIRAE/NIPPON) is the
            # one place semantics get corrected, so a future MOTILAL_OSWAL
            # format flip back to fraction-scale self-heals the same way those
            # AMCs already do, instead of a second AMC-specific guess here.
        except ValueError:
            pass

    market_value_raw = _get(
        [
            "market value",
            "market val",
            "value (rs. in lakhs)",
            "value (lakhs)",
            "mkt value",
            # NIPPON debt-scheme disclosures header this column "Market/Fair Value
            # ( Rs. in Lacs)" (embedded newline, "/fair" breaks the "market value"
            # substring match above) -- found 2026-07-05 fixing the grand-total AUM
            # extraction; without this the column never resolves for ANY row in
            # this file, not only the grand-total one.
            "market/fair value",
            # HDFC's per-scheme manual-ingest files header this column "Market/
            # Fair Value (Rs. in Lacs.)" — WITH a space after the slash (unlike
            # NIPPON's no-space "Market/Fair Value" above), which breaks that
            # exact substring match too. Found 2026-07-06 fixing HDFC per-scheme
            # AUM extraction (manual-ingest inbox).
            "market/ fair value",
            # UTI hyphenates: "MARKET-VALUE" (found 2026-07-05, same fix).
            "market-value",
        ]
    )
    market_value_cr: float | None = None
    if market_value_raw:
        try:
            # SEBI files report in Lakhs; convert to Crores (÷100).
            market_value_cr = float(market_value_raw.replace(",", "").strip()) / 100.0
        except ValueError:
            pass

    # Skip section-header rows. Structural signal first: a genuine holding
    # always carries an ISIN; a label-only row with no ISIN and no number is
    # pure section text, not a holding. Name-pattern backstop second, for
    # headers that DO carry the section's own subtotal weight/value (the
    # INF789F01WY2 case — see _SECTION_HEADER_RE docstring above). A total-labeled
    # row that DOES carry a market_value_cr is deliberately let through here (not
    # a real holding, but needed downstream for the AUM max-value heuristic above).
    if not isin_col and weight_pct is None and market_value_cr is None:
        return None
    if _SECTION_HEADER_RE.search(constituent_name) and not (
        is_total_row and market_value_cr is not None
    ):
        return None

    sector = _get(["sector", "industry", "industry/sector"])
    rating = _get(["rating", "credit rating", "instrument rating"])

    # Use first-of-month date if as_of_month was parsed, else None (never fabricated).
    effective_month = as_of_month

    return {
        "scheme_name": scheme_name,
        "constituent_name": constituent_name,
        "constituent_isin": isin_col or None,
        "sector": sector or None,
        "rating": rating or None,
        "weight_pct": weight_pct,
        "market_value_cr": market_value_cr,
        "as_of_month": effective_month,
        "source_amc": amc_name,
        "is_total_row": is_total_row,
    }


def _normalize_fraction_weight_groups(constituent_batch: list[dict], amc_name: str) -> list[dict]:
    """Make `weight_pct` PERCENT-semantics for every written row — pure.

    Several AMCs publish "% to NAV" as a FRACTION (0.153 = 15.3%): measured
    live 2026-07-10, ABSL/EDELWEISS/ICICI_PRU/MIRAE/NIPPON portfolios all sum
    to ~1.0 while HDFC/KOTAK/TATA/UTI sum to ~100 — the fund pages rendered
    the fraction AMCs' weights 100× too small. Decide per (isin, as_of_month)
    GROUP by its summed weight: a real full portfolio can only sum near 1
    under fraction semantics, so ×100 the whole group. Deliberately NOT a
    per-row `< 1` check — a genuinely tiny plainly-typed <1% holding inside a
    percent-semantics portfolio must never be multiplied (same trap the
    MOTILAL_OSWAL percentage-number-format special case in _extract_sebi_row
    documents). Guards: ≥5 weighted rows (partial/garbage groups left alone)
    and 0.2 ≤ sum ≤ 1.5 (percent portfolios sum ~95–105, far outside).
    """
    sums: dict[tuple, tuple[float, int]] = {}
    for r in constituent_batch:
        if r["weight_pct"] is not None:
            key = (r["isin"], r["as_of_month"])
            s, n = sums.get(key, (0.0, 0))
            sums[key] = (s + r["weight_pct"], n + 1)

    fraction_groups = {k for k, (s, n) in sums.items() if n >= 5 and 0.2 <= s <= 1.5}
    if not fraction_groups:
        return constituent_batch
    for k in fraction_groups:
        logger.info(
            "mf_constituents_fetch amc=%s isin=%s month=%s: fraction-semantics weights "
            "(sum=%.3f over %d rows) normalized ×100 to percent",
            amc_name,
            k[0],
            k[1],
            sums[k][0],
            sums[k][1],
        )
    for r in constituent_batch:
        if r["weight_pct"] is not None and (r["isin"], r["as_of_month"]) in fraction_groups:
            # round: the FE renders this raw — 0.153*100 must land 15.3, not
            # 15.299999999999999 (binary float artifact).
            r["weight_pct"] = round(r["weight_pct"] * 100, 4)
    return constituent_batch


def _drop_over_covered_funds(constituent_batch: list[dict], amc_name: str) -> list[dict]:
    """Fail-closed fund-level sanity check (ADR-0039).

    Sums weight_pct per isin; a fund whose holdings sum past 105% almost
    certainly still has a section-header/subtotal row leaking through (see
    docs/rca/README.md, INF789F01WY2 2026-05 — 107 rows summed to ~199.66%).
    Rather than write a fund we know is wrong, drop its rows entirely and log
    a structured warning — null-over-wrong-number.
    """
    weight_by_isin: dict[str, float] = {}
    for r in constituent_batch:
        if r["weight_pct"] is not None:
            weight_by_isin[r["isin"]] = weight_by_isin.get(r["isin"], 0.0) + r["weight_pct"]

    bad_isins = {isin for isin, total in weight_by_isin.items() if total > 105}
    for isin in bad_isins:
        logger.warning(
            "mf_constituents_fetch amc=%s isin=%s weight_pct_sum=%.2f exceeds 105%% "
            "— skipping fund, suspected header/subtotal row leak",
            amc_name,
            isin,
            weight_by_isin[isin],
        )
    if not bad_isins:
        return constituent_batch
    return [r for r in constituent_batch if r["isin"] not in bad_isins]


# Scheme RENAMES — historical disclosure files carry a scheme's OLD name while
# `mf_funds` (AMFI master) carries only the CURRENT name, so pg_trgm similarity
# can never bridge them (measured 2026-07-10: "SBI Blue Chip Fund" vs its
# renamed master rows tops out at 0.233). Keys are casefolded old names as they
# appear in real disclosure banners; values are the current master name, each
# VERIFIED against live `mf_funds.scheme_name` on 2026-07-10. Extend only with
# pairs verified the same way — a wrong alias writes another fund's holdings,
# which is worse than none. NOTE the trap this map exists to avoid: master has
# BOTH "SBI Flexicap Fund" (= renamed Magnum Multicap) AND "SBI Multicap Fund"
# (a different fund, 2022 NFO) — fuzzy matching the old name would risk the
# wrong one.
_SCHEME_RENAME_ALIASES: dict[str, str] = {
    "sbi blue chip fund": "SBI Large Cap Fund",
    "sbi bluechip fund": "SBI Large Cap Fund",
    "sbi magnum global fund": "SBI MNC Fund",
    "sbi magnum income fund": "SBI Medium to Long Duration Fund",
    "sbi magnum low duration fund": "SBI Low Duration Fund",
    "sbi long term equity fund": "SBI ELSS Tax Saver Fund",
    "sbi magnum taxgain scheme": "SBI ELSS Tax Saver Fund",
    "sbi magnum equity esg fund": "SBI ESG Exclusionary Strategy Fund",
    "sbi magnum multicap fund": "SBI Flexicap Fund",
    "sbi magnum children's benefit fund": "SBI Children's Fund - Savings Plan",
    "sbi magnum children's benefit plan": "SBI Children's Fund - Savings Plan",
    # HSBC rename-alias pass (2026-07-11): the founder's ranked action assumed
    # HSBC's ~50% AMFI-field gap was legacy L&T-era scheme names (HSBC
    # absorbed L&T MF in 2022). VERIFIED FALSE — scanned all 47 relevant HSBC
    # disclosure/AMFI files on prod for "L&T": the only hit is "L&T Finance
    # Limited" as a PORTFOLIO HOLDING (investee bond issuer) inside HSBC
    # Liquid Fund, never a scheme banner. No L&T scheme name exists anywhere
    # in current HSBC data — every scheme is already stored under its current
    # HSBC name in both mf_funds and AMFI's own files. The real gap (2 of 88
    # HSBC scheme families) is a SPACING/PLURALIZATION mismatch between
    # AMFI's Fund-Performance file and mf_funds.scheme_name — not a rename —
    # reusing this same map since the transform mechanics are identical.
    "hsbc large & midcap fund": "HSBC Large & Mid Cap Fund",
    "hsbc mid cap fund": "HSBC Midcap Fund",
}

# "<Current Name> (formerly known as <Old Name>)" / "<Current> [earlier known
# as <Old>]" — AMCs document their own renames inline in scheme banners
# (real evidence 2026-07-10: "SBI Flexicap Fund [earlier known as SBI Magnum
# Multicap Fund]"). The clause dilutes trigram similarity below threshold.
_FORMERLY_KNOWN_RE = re.compile(
    r"[(\[]\s*(?:formerly|earlier|previously)\s+known\s+as\s+([^)\]]+)[)\]]", re.IGNORECASE
)


def _resolution_candidates(sname: str) -> list[str]:
    """Ordered pg_trgm query candidates for one disclosure scheme name — pure.

    1. When a "(formerly/earlier known as X)" clause is present: the bare
       current name (clause stripped), then the old name X — each redirected
       through `_SCHEME_RENAME_ALIASES` when listed there.
    2. The name itself (alias-redirected when listed).
    3. The raw string last, preserving pre-2026-07-10 behavior for any name
       none of the above transformed.
    Every candidate still goes through the SAME similarity threshold — this
    widens what is TRIED, never what is ACCEPTED.
    """
    out: list[str] = []

    def _add(name: str) -> None:
        name = " ".join(name.split())
        if not name:
            return
        name = _SCHEME_RENAME_ALIASES.get(name.casefold(), name)
        if name not in out:
            out.append(name)

    m = _FORMERLY_KNOWN_RE.search(sname)
    if m:
        _add(_FORMERLY_KNOWN_RE.sub(" ", sname))
        _add(m.group(1))
    _add(sname)
    raw = " ".join(sname.split())
    if raw and raw not in out:
        out.append(raw)  # un-aliased raw form last — fallback if an alias goes stale
    return out


# AMC → master scheme-name ILIKE prefixes. Most AMCs' scheme names start with
# the AMC's short name (the `split("_")[0] + "%"` default below); the entries
# here are the verified exceptions. ICICI_PRU additionally owns "BHARAT 22 ETF"
# (INF109KB15Y7) — a CPSE scheme named without any "ICICI" prefix. EDELWEISS
# additionally owns the 25 "BHARAT Bond ..." target-maturity ETF/FOF schemes
# (a real, sponsor-shared product line, verified 2026-07-12 against
# mf.mf_funds — every one carries amc_name=EDELWEISS but a scheme_name with
# no "Edelweiss" prefix at all) — same class of gap as BHARAT 22 -> ICICI_PRU
# above, fixed the same way: extend this AMC's prefix list, never touch the
# resolver logic itself. The "BHARAT ..." prefixes are QUERY-GATED (see
# `_prefixes_for_query` below) — the row-restriction WHERE clause alone is
# NOT enough to keep the two BHARAT product lines apart, because pg_trgm
# similarity between "BHARAT 22 ETF" and "BHARAT Bond ETF - <maturity>"
# clears the resolver's 0.35 threshold (shared "BHARAT"/"ETF" trigrams —
# proven by the CI integration MUST-NOT test on the first attempt, which
# shipped the row restriction alone and leaked a BHARAT 22 query onto the
# BHARAT Bond master row).
_AMC_PREFIX_OVERRIDES: dict[str, list[str]] = {
    "MIRAE": ["Mirae Asset%"],
    "PPFAS": ["Parag Parikh%"],
    "ABSL": ["Aditya Birla%"],
    "ICICI_PRU": ["ICICI%", "BHARAT 22%"],
    "EDELWEISS": ["Edelweiss%", "BHARAT Bond%"],
    # QUANT (2026-07-12): the split("_")[0] default below would build
    # "QUANT%" — an ILIKE prefix that ALSO matches every "Quantum ..."
    # master row (mf_funds confirmed: "Quant Small Cap Fund" next to
    # "QUANTUM SMALL CAP FUND" — "Quant" is a literal prefix of "Quantum"),
    # silently cross-resolving quant MF's disclosure rows onto Quantum
    # Asset Management's schemes. Every real quant MF master name has a
    # space right after the brand word (verified against mf_funds — no
    # "Quant<word>" run-together form exists), so the explicit trailing
    # space is the disambiguator, same word-boundary role the multi-word
    # MIRAE/PPFAS/ABSL prefixes above play for free.
    "QUANT": ["Quant %"],
    # ILFS (2026-07-12): mf_funds spells the brand "IL&FS" (ampersand) —
    # the default "ILFS%" (from amc_name.split("_")[0]) would never match
    # any real IL&FS master row (confirmed: "IL&FS Infrastructure Debt Fund
    # Series 1A" etc.), silently resolving 0 rows forever.
    "ILFS": ["IL&FS%"],
}

# Shared brand-less product-line prefixes (CPSE "BHARAT 22" under ICICI_PRU,
# target-maturity "BHARAT Bond" under EDELWEISS). These are admitted into the
# row-restriction WHERE only when the QUERY name itself carries the same
# prefix — gating the cross-product path BEFORE any similarity scoring, in
# BOTH directions (a "BHARAT Bond ..." query under ICICI_PRU is equally
# blocked from the "BHARAT 22%" rows). Brand prefixes are never gated: fuzzy
# matching exists precisely because file spellings drift, but the drift is
# never at the very first token (the AMC brand), while these shared prefixes
# ARE the first tokens of their product lines by definition.
_QUERY_GATED_PREFIXES = frozenset({"BHARAT 22%", "BHARAT Bond%"})


def _amc_scheme_prefixes(amc_name: str) -> list[str]:
    """Master scheme-name prefixes for one AMC — pure. "ICICI_PRU" → ICICI%."""
    return _AMC_PREFIX_OVERRIDES.get(amc_name) or [amc_name.split("_")[0] + "%"]


def _prefixes_for_query(prefixes: list[str], query_name: str) -> list[str]:
    """The subset of an AMC's row-restriction prefixes applicable to ONE
    query name — pure. Brand prefixes always apply; a shared product-line
    prefix (`_QUERY_GATED_PREFIXES`) applies only when the query itself
    starts with it (case-insensitive, mirroring ILIKE). Root cause this
    exists for (CI-caught 2026-07-12): with "BHARAT Bond%" unconditionally
    in EDELWEISS's WHERE, a "BHARAT 22 ETF" query (ICICI's product)
    fuzzy-matched the BHARAT Bond master row above the 0.35 pg_trgm
    threshold and resolved to the WRONG fund. Never empty by construction —
    every AMC's own brand prefix is un-gated."""
    q = query_name.casefold()
    return [
        p for p in prefixes if p not in _QUERY_GATED_PREFIXES or q.startswith(p[:-1].casefold())
    ]


def _prefix_where_clause(prefixes: list[str]) -> tuple[str, dict[str, str]]:
    """('(scheme_name ILIKE :p0 OR ...)', {'p0': ...}) — explicit per-prefix
    binds rather than an array ANY() so plain sa_text() needs no array typing."""
    parts = " OR ".join(f"scheme_name ILIKE :p{i}" for i in range(len(prefixes)))
    return f"({parts})", {f"p{i}": p for i, p in enumerate(prefixes)}


def _pick_canonical_plan_isin(rows: Sequence[Any], tie_margin: float) -> str:
    """Pick the canonical ISIN among pg_trgm candidate rows `(isin, scheme_name, sim)`
    ordered by similarity DESC. Among rows within `tie_margin` of the top score
    (same-scheme plan/option variants — see `_resolve_scheme_isins` docstring),
    prefer Direct Plan + Growth, then any Growth, else the raw top match."""
    top_sim = rows[0][2]
    tied = [r for r in rows if top_sim - r[2] <= tie_margin]
    for r in tied:
        name_lower = r[1].lower()
        if "direct" in name_lower and "growth" in name_lower:
            return r[0]
    for r in tied:
        if "growth" in r[1].lower():
            return r[0]
    return rows[0][0]


async def _resolve_scheme_isins_by_plan(
    scheme_name: str, amc_name: str | None
) -> tuple[list[str], list[str]]:
    """Resolve a BARE scheme name to ALL its option-variant ISINs, split by
    plan: (regular_isins, direct_isins). Used for TER (Total Expense Ratio)
    writes — TER is a PLAN-level fee (identical across Growth/IDCW/Bonus/etc.
    options of the same plan), so it must be written to every option-variant
    ISIN under a plan, never a single top-1 fuzzy match like
    `_resolve_scheme_isins`.

    A real AMFI/SEBI plan variant's `scheme_name` always literally starts
    with its bare base name followed by a separator ("<bare> - Growth",
    "<bare> Plan A - Growth", or the bare name alone) — confirmed across
    every AMC sampled this session — so an ILIKE prefix match is precise and
    safe here, unlike fuzzy pg_trgm similarity (which risks pulling in a
    different-but-similar scheme when fetching MULTIPLE rows instead of a
    single best match). Falls back to a stricter similarity threshold (0.6,
    above `_resolve_scheme_isins`'s 0.35) only if the prefix match finds
    nothing, to tolerate minor AMC spelling drift between the TER file's own
    name and `mf_funds.scheme_name`.

    The bare prefix is tried through `_resolution_candidates` (2026-07-11) —
    same alias/rename map `_resolve_scheme_isins` uses — so a multi-AMC
    source (amc_name=None, no 0.6-similarity fallback available) isn't
    stuck with the raw name alone when it's a known spacing/rename variant
    (e.g. HSBC's "Large & Midcap" vs master's "Large & Mid Cap").
    """
    from sqlalchemy import text as sa_text

    from dhanradar.db import TaskSessionLocal

    if amc_name is None:
        # Multi-AMC source (AMFI's consolidated TER workbook, 2026-07-10):
        # there is no AMC to scope by, but the file's names are full bare
        # names that inherently start with the AMC's own brand, so the bare
        # ILIKE prefix alone stays precise against the whole master.
        prefix_sql, prefix_binds = "TRUE", {}
    else:
        # Same query gate as _resolve_scheme_isins: a shared product-line
        # prefix joins the row WHERE only when this scheme_name carries it —
        # matters for the 0.6-similarity fallback below, which would
        # otherwise score the query against the other BHARAT product line.
        prefix_sql, prefix_binds = _prefix_where_clause(
            _prefixes_for_query(_amc_scheme_prefixes(amc_name), scheme_name)
        )

    async with TaskSessionLocal() as db:
        rows: Sequence[Any] = []
        for candidate in _resolution_candidates(scheme_name):
            result = await db.execute(
                sa_text(
                    "SELECT isin, scheme_name FROM mf.mf_funds "
                    f"WHERE {prefix_sql} AND scheme_name ILIKE :bare_prefix"
                ),
                {"bare_prefix": f"{candidate}%", **prefix_binds},
            )
            rows = result.fetchall()
            if rows:
                break
        if not rows and amc_name is not None:
            # The looser 0.6-similarity fallback stays AMC-scoped only — with
            # no AMC filter it could cross-match a different AMC's similar
            # scheme, so a multi-AMC source fails closed on a prefix miss.
            result = await db.execute(
                sa_text(
                    "SELECT isin, scheme_name FROM mf.mf_funds "
                    f"WHERE {prefix_sql} AND similarity(scheme_name, :sname) > 0.6"
                ),
                {"sname": scheme_name, **prefix_binds},
            )
            rows = result.fetchall()

    regular_isins: list[str] = []
    direct_isins: list[str] = []
    for isin, matched_name in rows:
        if "direct" in matched_name.lower():
            direct_isins.append(isin)
        else:
            regular_isins.append(isin)
    return regular_isins, direct_isins


async def _resolve_scheme_isins(scheme_names: set[str], amc_name: str) -> dict[str, str]:
    """Resolve a set of scheme NAMES → ISINs via pg_trgm fuzzy match, restricted
    to the same AMC's funds (by name prefix) to avoid cross-AMC false positives
    (e.g. "UTI - Liquid Fund" vs "HSBC Liquid Fund").

    Extracted out of `_upsert_constituents` (Phase 6 fund-manager rebuild,
    2026-07) so the SAME fuzzy matcher is shared by the constituents pipeline
    and any other scheme-name-keyed source (currently: the UTI JSON-API and
    NIPPON factsheet-PDF fund-manager fetchers in tasks/mf_fund_manager.py) —
    never a second matcher. Behavior is unchanged from the original inline loop.

    Returns {scheme_name: isin} for names that matched with similarity > 0.35
    (or > 0.25 for MIRAE's shorter extracted names); unmatched names are simply
    absent from the returned dict (never guessed).

    A single-scheme portfolio disclosure never states which plan/option ISIN
    its holdings belong to (holdings are identical across all Direct/Regular x
    Growth/IDCW/Bonus variants of the same base scheme — only NAV/expense
    ratio differ per plan), so when several variants of the SAME scheme tie
    within a small margin of the top raw trigram score, picking whichever one
    happens to score marginally highest is arbitrary (e.g. a rarely-used
    "Bonus" or "Quarterly IDCW" plan can outscore "Growth" purely because its
    suffix is shorter and closer in length to the bare query — confirmed
    2026-07-09 against real ICICI residual-failure funds). Prefer the
    Direct-Plan-Growth variant as the canonical ISIN among near-tied
    candidates — it's the representative variant AMCs/investors reference by
    default — falling back to any Growth variant, then the raw top match.
    """
    from sqlalchemy import text as sa_text

    from dhanradar.db import TaskSessionLocal

    if not scheme_names:
        return {}

    scheme_isin_map: dict[str, str] = {}
    prefixes = _amc_scheme_prefixes(amc_name)
    # Margin within which two candidates are considered a genuine tie (not one
    # correct match beating an unrelated fund) — same-scheme plan-variant rows
    # cluster within a few hundredths of each other in practice (e.g. 0.925 vs
    # 0.841 for Bonus vs Growth of the same scheme); an unrelated DIFFERENT
    # scheme is never this close to the true top match.
    _TIE_MARGIN = 0.10
    threshold = 0.25 if amc_name == "MIRAE" else 0.35  # MIRAE: shorter extracted names
    async with TaskSessionLocal() as db:
        for sname in scheme_names:
            # Each candidate (rename alias / "(formerly known as)" split — see
            # _resolution_candidates) is tried through the SAME pg_trgm
            # similarity + threshold, restricted to same-AMC funds to prevent
            # false positives across AMC name overlap. LIMIT 10 (not 3) so
            # same-scheme plan/option variants (Direct, Regular, Growth, IDCW,
            # Bonus, ...) are all visible for the canonical-plan tie-break,
            # not just the top 3 by raw score.
            for query_name in _resolution_candidates(sname):
                # Per-query WHERE: shared product-line prefixes ("BHARAT
                # Bond%"/"BHARAT 22%") drop out unless the query carries
                # them — the gate that keeps a BHARAT 22 query from ever
                # similarity-scoring against a BHARAT Bond row (and vice
                # versa). See _prefixes_for_query for the CI-caught leak.
                prefix_sql, prefix_binds = _prefix_where_clause(
                    _prefixes_for_query(prefixes, query_name)
                )
                result = await db.execute(
                    sa_text(
                        "SELECT isin, scheme_name, similarity(scheme_name, :sname) as sim "
                        f"FROM mf.mf_funds WHERE {prefix_sql} "
                        "ORDER BY similarity(scheme_name, :sname) DESC "
                        "LIMIT 10"
                    ),
                    {"sname": query_name, **prefix_binds},
                )
                rows = result.fetchall()
                if amc_name == "MIRAE" and rows:
                    logger.info(
                        "mf_constituents_fetch amc=MIRAE scheme='%s' matches: %s",
                        sname,
                        [(r[1], f"{r[2]:.2f}") for r in rows],
                    )
                if rows and rows[0][2] > threshold:
                    scheme_isin_map[sname] = _pick_canonical_plan_isin(rows, _TIE_MARGIN)
                    if query_name != sname:
                        logger.info(
                            "mf_constituents_fetch amc=%s scheme '%s' resolved via "
                            "candidate '%s' (sim=%.2f)",
                            amc_name,
                            sname,
                            query_name,
                            rows[0][2],
                        )
                    break
            else:
                logger.debug(
                    "mf_constituents_fetch amc=%s scheme '%s' unresolved (prefixes %s)",
                    amc_name,
                    sname,
                    prefixes,
                )
    return scheme_isin_map


async def _upsert_constituents(
    parsed_rows: list[dict], amc_name: str, run_id: int | None = None
) -> tuple[int, int]:
    """Resolve scheme names → ISINs via pg_trgm, upsert constituent rows.

    Returns (rows_upserted, aum_updates).
    §8.4: aum_crore is written from the file's per-scheme net-assets row only;
    never derived from AMC-level totals.
    `run_id`: optional `mf.ingestion_runs.run_id` to stamp onto `mf.aum_history` rows.
    None for all current callers (none of them open an `ingestion_run()` context yet) —
    the column is nullable specifically to allow this.
    """
    from sqlalchemy import func
    from sqlalchemy import text as sa_text
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from dhanradar.db import TaskSessionLocal
    from dhanradar.models.mf import MfAumHistory, MfFundConstituent

    # Group rows by scheme_name to resolve ISINs in bulk.
    scheme_names: set[str] = {r["scheme_name"] for r in parsed_rows if r.get("scheme_name")}
    if not scheme_names:
        return 0, 0

    # amc_name may be "UTI", "NIPPON", etc.; fund names in mf_funds start with
    # the AMC's short prefix. Shared matcher — see `_resolve_scheme_isins`.
    scheme_isin_map = await _resolve_scheme_isins(scheme_names, amc_name)

    # Resolve ISINs and split into constituent rows vs aum updates.
    constituent_batch: list[dict] = []
    # Map isin -> (net_assets_cr, as_of_month) for aum updates. Takes the MAX
    # market_value_cr among all is_total_row rows per scheme (narrowed to
    # "grand total" / "net assets" only -- see _extract_sebi_row's is_total_row
    # docstring); as_of_month is carried through so aum_as_of reflects the
    # disclosure file's own month, never the ingestion run time (§8.4).
    aum_map: dict[str, tuple[float, date | None]] = {}

    for row in parsed_rows:
        sname = row.get("scheme_name")
        isin = scheme_isin_map.get(sname or "")
        if not isin:
            continue

        if row.get("is_total_row"):
            mv = row.get("market_value_cr")
            if mv is not None and mv > aum_map.get(isin, (-1.0, None))[0]:
                aum_map[isin] = (mv, row.get("as_of_month"))
            continue

        if row.get("as_of_month") is None:
            continue

        constituent_batch.append(
            {
                "isin": isin,
                "constituent_name": row.get("constituent_name", ""),
                "as_of_month": row["as_of_month"],
                "constituent_isin": row.get("constituent_isin"),
                "sector": row.get("sector"),
                "rating": row.get("rating"),
                "weight_pct": row.get("weight_pct"),
                "market_value_cr": row.get("market_value_cr"),
                "source_amc": amc_name,
            }
        )

    # Fraction→percent weight normalization — see _normalize_fraction_weight_groups.
    constituent_batch = _normalize_fraction_weight_groups(constituent_batch, amc_name)

    # Deduplicate by ON CONFLICT key — some AMC files (e.g. NIPPON) have duplicate
    # rows for the same (isin, constituent_name, as_of_month); a single upsert
    # statement cannot update the same row twice (CardinalityViolationError).
    seen_keys: set[tuple] = set()
    deduped: list[dict] = []
    for r in constituent_batch:
        key = (r["isin"], r["constituent_name"], r["as_of_month"])
        if key not in seen_keys:
            seen_keys.add(key)
            deduped.append(r)
    constituent_batch = deduped

    # Fail-closed fund-level sanity check (ADR-0039, docs/rca/README.md
    # INF789F01WY2 incident): if a fund's weight_pct rows still sum past 105%
    # — an AMC quirk the row filter above doesn't catch — drop that fund's
    # rows entirely rather than write a partially-garbage portfolio. A missing
    # constituents row beats a wrong one.
    constituent_batch = _drop_over_covered_funds(constituent_batch, amc_name)

    rows_upserted = 0
    aum_updates = 0

    async with TaskSessionLocal() as db:
        # Upsert constituent rows in chunks.
        for i in range(0, len(constituent_batch), _UPSERT_CHUNK):
            chunk = constituent_batch[i : i + _UPSERT_CHUNK]
            if not chunk:
                continue
            stmt = (
                pg_insert(MfFundConstituent)
                .values(chunk)
                .on_conflict_do_update(
                    index_elements=["isin", "constituent_name", "as_of_month"],
                    set_={
                        "constituent_isin": pg_insert(MfFundConstituent).excluded.constituent_isin,
                        "sector": pg_insert(MfFundConstituent).excluded.sector,
                        "rating": pg_insert(MfFundConstituent).excluded.rating,
                        "weight_pct": pg_insert(MfFundConstituent).excluded.weight_pct,
                        "market_value_cr": pg_insert(MfFundConstituent).excluded.market_value_cr,
                        "source_amc": pg_insert(MfFundConstituent).excluded.source_amc,
                        "ingested_at": func.now(),
                    },
                )
            )
            await db.execute(stmt)
            rows_upserted += len(chunk)
        await db.commit()

        # Update aum_crore from per-scheme net-assets (§8.4 — genuine scheme-level data only).
        for isin, (net_assets_cr, as_of_month) in aum_map.items():
            await db.execute(
                sa_text(
                    "UPDATE mf.mf_funds SET aum_crore = :v, aum_as_of = :as_of WHERE isin = :isin"
                ),
                {"v": net_assets_cr, "as_of": as_of_month, "isin": isin},
            )
            aum_updates += 1
            # Also preserve the month-over-month history (mf.aum_history) so the
            # aum_change What-Changed event can diff the latest two rows — same
            # transaction, no second query pass. as_of_month is required (NOT NULL)
            # on this table; a row with no disclosure month can't be dated, so it's
            # skipped here (mf_funds.aum_crore above is still updated regardless).
            if as_of_month is not None:
                stmt = (
                    pg_insert(MfAumHistory)
                    .values(
                        isin=isin,
                        aum_crore=net_assets_cr,
                        as_of_month=as_of_month,
                        source=amc_name,
                        run_id=run_id,
                    )
                    .on_conflict_do_update(
                        index_elements=["isin", "as_of_month"],
                        set_={
                            "aum_crore": pg_insert(MfAumHistory).excluded.aum_crore,
                            "source": pg_insert(MfAumHistory).excluded.source,
                            "run_id": pg_insert(MfAumHistory).excluded.run_id,
                            "ingested_at": func.now(),
                        },
                    )
                )
                await db.execute(stmt)
        if aum_map:
            await db.commit()

    return rows_upserted, aum_updates


# ---------------------------------------------------------------------------
# Kite Connect MF instrument enrichment (ADR-0033 extension)
# ---------------------------------------------------------------------------
# Redis keys for the daily Kite access_token cache + refresh lock.
# Token lifetime: Kite invalidates all tokens at 06:00 IST each morning.
_KITE_TOKEN_KEY = "kite:mf:access_token"
_KITE_LOCK_KEY = "kite:mf:token_lock"


async def _kite_login_and_get_token() -> str:
    """TOTP-automated Zerodha login → fresh Kite Connect access_token.

    Flow: POST /api/login → POST /api/twofa (TOTP) → follow redirects to
    extract request_token from callback URL → generate_session.
    """
    from urllib.parse import parse_qs, urlparse

    import pyotp
    from kiteconnect import KiteConnect

    from dhanradar.config import settings as _s

    kite = KiteConnect(api_key=_s.KITE_API_KEY)
    base = "https://kite.zerodha.com"

    async with httpx.AsyncClient(follow_redirects=False, timeout=30.0) as client:
        # 1. POST credentials
        r1 = await client.post(
            f"{base}/api/login",
            data={"user_id": _s.KITE_USER_ID, "password": _s.KITE_USER_PASSWORD},
        )
        r1.raise_for_status()
        d1 = r1.json()
        if d1.get("status") != "success":
            raise RuntimeError(f"Kite login failed: {d1.get('message')}")
        request_id = d1["data"]["request_id"]

        # 2. POST TOTP 2FA
        totp_code = pyotp.TOTP(_s.KITE_TOTP_SECRET).now()
        r2 = await client.post(
            f"{base}/api/twofa",
            data={
                "request_id": request_id,
                "twofa_value": totp_code,
                "twofa_type": "app_code",
                "user_id": _s.KITE_USER_ID,
            },
        )
        r2.raise_for_status()
        d2 = r2.json()
        if d2.get("status") != "success":
            raise RuntimeError(f"Kite 2FA failed: {d2.get('message')}")

        # 3. Follow redirect chain from connect/login (with active session cookies)
        #    until the callback URL carries ?request_token=...
        location: str | None = f"{base}/connect/login?api_key={_s.KITE_API_KEY}&v=3"
        request_token: str | None = None
        for _ in range(8):
            if not location:
                break
            qs = parse_qs(urlparse(location).query)
            if "request_token" in qs:
                request_token = qs["request_token"][0]
                break
            rn = await client.get(location)
            location = rn.headers.get("location")

        if request_token is None:
            raise RuntimeError("Kite TOTP login: request_token not found in redirect chain")

        # 4. Exchange for access_token (synchronous SDK call is fine here)
        session = kite.generate_session(request_token, api_secret=_s.KITE_API_SECRET)
        return str(session["access_token"])


async def _kite_get_access_token() -> str:
    """Return a valid Kite access_token from Redis cache; refresh via TOTP if absent.

    TTL is computed to 06:00 IST next morning (Kite's daily invalidation boundary).
    TOCTOU guard: one worker holds a 60-second NX lock; others wait then re-read.
    """
    from dhanradar.redis_client import get_redis

    redis = get_redis()

    cached = await redis.get(_KITE_TOKEN_KEY)
    if cached:
        return cached.decode() if isinstance(cached, bytes) else cached

    # Acquire refresh lock so only one worker calls Zerodha at a time.
    lock_id = os.urandom(8).hex()
    acquired = await redis.set(_KITE_LOCK_KEY, lock_id, nx=True, ex=60)
    if not acquired:
        await asyncio.sleep(6)
        val = await redis.get(_KITE_TOKEN_KEY)
        if val:
            return val.decode() if isinstance(val, bytes) else val
        raise RuntimeError("Kite token refresh lock held too long; retry later")

    try:
        token = await _kite_login_and_get_token()
        # TTL: seconds until next 06:00 IST (minimum 5 min for safety).
        now_ist = datetime.now(tz=timezone(timedelta(hours=5, minutes=30)))
        next_reset = now_ist.replace(hour=6, minute=0, second=0, microsecond=0)
        if now_ist.hour >= 6:
            next_reset += timedelta(days=1)
        ttl = max(int((next_reset - now_ist).total_seconds()), 300)
        await redis.set(_KITE_TOKEN_KEY, token, ex=ttl)
        return token
    finally:
        val = await redis.get(_KITE_LOCK_KEY)
        if val and (val.decode() if isinstance(val, bytes) else val) == lock_id:
            await redis.delete(_KITE_LOCK_KEY)


def _kite_norm_name(name: str) -> str:
    """Lowercase + collapse whitespace for scheme-name matching."""
    import re

    return re.sub(r"\s+", " ", name.lower().strip())


@celery_app.task(name="dhanradar.tasks.mf.mf_kite_enrich")
def mf_kite_enrich() -> str:
    """Enrich mf_funds.plan_type / option_type via Kite MF instruments for NULL rows.

    Access token is refreshed automatically via TOTP when expired (cached in Redis).
    No-op when KITE_* credentials are not configured.
    """
    try:
        return asyncio.run(_mf_kite_enrich_pipeline())
    except Exception:  # noqa: BLE001
        logger.exception("mf_kite_enrich pipeline error")
        return "mf_kite_enrich: failed — see worker logs"


async def _mf_kite_enrich_pipeline() -> str:
    from sqlalchemy import text as sa_text

    from dhanradar.config import settings as _s
    from dhanradar.db import TaskSessionLocal

    if not all(
        [
            _s.KITE_API_KEY,
            _s.KITE_API_SECRET,
            _s.KITE_TOTP_SECRET,
            _s.KITE_USER_ID,
            _s.KITE_USER_PASSWORD,
        ]
    ):
        logger.info("mf_kite_enrich: Kite credentials not configured, skipping")
        return "mf_kite_enrich: skipped (credentials not configured)"

    # Fetch MF instruments from Kite (blocking SDK call; only one coroutine running).
    from kiteconnect import KiteConnect

    access_token = await _kite_get_access_token()
    kite = KiteConnect(api_key=_s.KITE_API_KEY)
    kite.set_access_token(access_token)
    instruments: list[dict] = kite.mf_instruments()  # type: ignore[assignment]

    # Build normalised-name → {plan_type, option_type} lookup from Kite data.
    kite_lookup: dict[str, dict] = {}
    for inst in instruments:
        name = (inst.get("name") or "").strip()
        if not name:
            continue
        scheme_type = str(inst.get("scheme_type") or "").lower()
        div_type = str(inst.get("dividend_type") or "").lower()
        plan_type = "direct" if "direct" in scheme_type else "regular"
        option_type = "growth" if "growth" in div_type else "idcw"
        kite_lookup[_kite_norm_name(name)] = {
            "plan_type": plan_type,
            "option_type": option_type,
        }

    if not kite_lookup:
        return "mf_kite_enrich: no instruments returned from Kite"

    # Load mf_funds rows with any NULL plan/option field.
    async with TaskSessionLocal() as db:
        result = await db.execute(
            sa_text(
                "SELECT isin, scheme_name FROM mf.mf_funds"
                " WHERE plan_type IS NULL OR option_type IS NULL"
            )
        )
        null_rows: list[tuple[str, str]] = result.fetchall()

    if not null_rows:
        return "mf_kite_enrich: no NULL rows to enrich"

    # Match by normalised scheme name; only enrich where we have a confident hit.
    updates: list[dict] = []
    for isin, scheme_name in null_rows:
        match = kite_lookup.get(_kite_norm_name(scheme_name))
        if match:
            updates.append({"isin": isin, **match})

    if updates:
        async with TaskSessionLocal() as db:
            for chunk in [updates[i : i + 500] for i in range(0, len(updates), 500)]:
                for row in chunk:
                    await db.execute(
                        sa_text(
                            "UPDATE mf.mf_funds"
                            " SET plan_type = :plan_type, option_type = :option_type"
                            " WHERE isin = :isin"
                            "   AND (plan_type IS NULL OR option_type IS NULL)"
                        ),
                        row,
                    )
            await db.commit()

    logger.info(
        "mf_kite_enrich complete",
        null_rows=len(null_rows),
        kite_instruments=len(kite_lookup),
        enriched=len(updates),
    )
    return (
        f"mf_kite_enrich: enriched {len(updates)}/{len(null_rows)} NULL rows"
        f" ({len(kite_lookup)} Kite instruments)"
    )


# ---------------------------------------------------------------------------
# M2.2 — daily portfolio valuation series
# ---------------------------------------------------------------------------


@celery_app.task(
    name="dhanradar.tasks.mf.compute_portfolio_daily_valuations",
    bind=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    max_retries=2,
)
def compute_portfolio_daily_valuations(self: Any) -> str:  # type: ignore[override]
    """Nightly task (04:00 IST) — write one `mf_portfolio_daily_values` row per portfolio.

    For each portfolio that has holdings, fetch the latest available NAV for each
    ISIN from `mf_nav_history` (the most recent row, which after the 23:30 NAV
    fetch is today's date), compute total market value, and upsert.

    Idempotent: ON CONFLICT (portfolio_id, valuation_date) DO UPDATE refreshes
    total_value and total_invested, so a re-run on the same day is safe.

    Runs AFTER:
      - mf-nav-daily-fetch    (23:30 IST) — fresh NAV available
      - mf-daily-portfolio-refresh (01:30 IST) — cached reports rebuilt

    DPDP: only portfolio_id + aggregate ₹ totals are written.  No ISIN-level
    values leave this task.  Log messages use portfolio_id only (not user_id,
    which is a personal identifier).
    """
    return asyncio.run(_compute_portfolio_daily_valuations_async())


async def _compute_portfolio_daily_valuations_async() -> str:
    from sqlalchemy import select, text
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from dhanradar.db import admin_task_session
    from dhanradar.mf.valuation import compute_daily_value
    from dhanradar.models.mf import MfPortfolio, MfPortfolioDailyValue, MfUserHolding

    today = date.today()
    upserted = 0
    skipped = 0
    errors = 0

    async with admin_task_session() as db:
        # Fetch all portfolio ids (BYPASSRLS — spans all users).
        portfolio_rows = (await db.execute(select(MfPortfolio.id, MfPortfolio.user_id))).all()

    for portfolio_id, user_id in portfolio_rows:
        try:
            async with admin_task_session() as db:
                # S20 (§39.4): same per-portfolio lock the CAS pipeline takes before its write
                # transaction — serializes this nightly upsert against a concurrent upload.
                await db.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:pid))"), {"pid": str(portfolio_id)}
                )

                # Holdings for this portfolio.
                holdings = (
                    await db.execute(
                        select(
                            MfUserHolding.isin, MfUserHolding.units, MfUserHolding.invested_amount
                        ).where(MfUserHolding.portfolio_id == portfolio_id)
                    )
                ).all()

                if not holdings:
                    skipped += 1
                    continue

                isins = [h.isin for h in holdings]

                # Latest NAV for each ISIN.
                nav_rows = await db.execute(
                    text(
                        "SELECT DISTINCT ON (isin) isin, nav"
                        " FROM mf.mf_nav_history"
                        " WHERE isin = ANY(:isins)"
                        " ORDER BY isin, nav_date DESC"
                    ),
                    {"isins": isins},
                )
                nav_map: dict[str, float] = {r.isin: float(r.nav) for r in nav_rows}

                total_invested = sum(float(h.invested_amount or 0) for h in holdings)
                units_nav_pairs = [
                    (float(h.units or 0), nav_map.get(h.isin, 0.0)) for h in holdings
                ]

                point = compute_daily_value(units_nav_pairs, total_invested, today)

                # Upsert: update value + invested if a row for today already exists.
                stmt = (
                    pg_insert(MfPortfolioDailyValue)
                    .values(
                        portfolio_id=portfolio_id,
                        user_id=user_id,
                        valuation_date=point.valuation_date,
                        total_value=point.total_value,
                        total_invested=point.total_invested,
                    )
                    .on_conflict_do_update(
                        constraint="uq_mf_portfolio_daily_value",
                        set_={
                            "total_value": point.total_value,
                            "total_invested": point.total_invested,
                            "computed_at": text("now()"),
                        },
                    )
                )
                await db.execute(stmt)
                await db.commit()
                upserted += 1

        except Exception:
            errors += 1
            logger.exception(
                "compute_portfolio_daily_valuations: error for portfolio %s", portfolio_id
            )

    logger.info(
        "compute_portfolio_daily_valuations complete",
        date=today.isoformat(),
        upserted=upserted,
        skipped=skipped,
        errors=errors,
    )
    return (
        f"compute_portfolio_daily_valuations {today}: "
        f"upserted={upserted} skipped={skipped} errors={errors}"
    )


# ---------------------------------------------------------------------------
# Benchmark price-index daily-close series (ADR-0037 — benchmark for chart;
# generalized to a category-benchmark registry, item 3 2026-07)
# ---------------------------------------------------------------------------

#: Benchmark key stored in mf_benchmark_daily.benchmark (ADR-0037 part b).
BENCHMARK_KEY_NIFTY50 = "nifty50_price"

#: Yahoo Finance ticker for the Nifty 50 price index.
_NIFTY50_TICKER = "^NSEI"


@dataclass(frozen=True)
class BenchmarkSpec:
    """One benchmark index's Yahoo source + public metadata.

    ``storage_key`` is the value written to ``mf_benchmark_daily.benchmark`` —
    nifty50 keeps its legacy ``BENCHMARK_KEY_NIFTY50`` value ("nifty50_price",
    ADR-0037) so existing rows stay valid; every other benchmark uses its own
    registry key as the storage key (no legacy rows to reconcile).
    """

    yahoo_symbol: str
    display_name: str
    storage_key: str


#: Category-benchmark registry (item 3, 2026-07). Each Yahoo symbol was
#: live-verified against query1.finance.yahoo.com/v8/finance/chart/<symbol>
#: (real historical daily closes, not just a same-day snapshot) before being
#: added here. Nifty Smallcap 250 has NO working historical-series symbol on
#: Yahoo — every candidate (NIFTYSMLCAP250.NS, NIFTYSMCAP250.NS, ^CNXSC
#: [= Smallcap 100, wrong index], NIFTY_SMLCAP_250.NS) returns either 404 or a
#: single-point stub (validRanges=['1d','5d'], firstTradeDate=null) — so it was
#: DROPPED; the frontend category map falls back to nifty50 for Small Cap funds.
BENCHMARK_REGISTRY: dict[str, BenchmarkSpec] = {
    "nifty50": BenchmarkSpec("^NSEI", "Nifty 50", BENCHMARK_KEY_NIFTY50),
    "nifty100": BenchmarkSpec("^CNX100", "Nifty 100", "nifty100"),
    "nifty500": BenchmarkSpec("^CRSLDX", "Nifty 500", "nifty500"),
    "nifty_midcap_150": BenchmarkSpec("NIFTYMIDCAP150.NS", "Nifty Midcap 150", "nifty_midcap_150"),
}


def _fetch_index_closes(
    symbol: str,
    start: date,
    end: date,
) -> list[tuple[date, float]]:
    """Synchronous yfinance fetch of `symbol`'s daily closes in [start, end].

    Generalized core shared by every BENCHMARK_REGISTRY entry (and the
    back-compat ^NSEI-only `_fetch_nifty_closes` wrapper below).
    Returns a list of (close_date, close_value) pairs with NaN rows dropped.
    Raises on import failure; returns [] on empty data (weekend / holiday range).
    Kept as a module-level helper so tests can monkeypatch it without touching
    the Celery task boundary.
    """
    import yfinance as yf  # lazy — not loaded at worker startup

    raw = yf.download(
        symbol,
        start=start.isoformat(),
        end=(end + timedelta(days=1)).isoformat(),  # yfinance end is exclusive
        progress=False,
        auto_adjust=False,  # price index; no dividend adjustment needed or wanted
    )
    if raw.empty:
        return []
    close_col = raw["Close"]
    # Recent yfinance returns MultiIndex columns even for a single ticker, so raw["Close"]
    # is a 1-column DataFrame (not a Series) and float(val) below would get a Series.
    # Collapse to the ticker column so each val is a scalar.
    if hasattr(close_col, "columns"):
        close_col = close_col.iloc[:, 0]
    rows: list[tuple[date, float]] = []
    for ts, val in close_col.items():
        fval = float(val)
        if math.isnan(fval):
            continue
        # yfinance index is a pandas Timestamp; .date() gives a stdlib date.
        rows.append((ts.date(), fval))  # type: ignore[union-attr]
    return rows


def _fetch_nifty_closes(
    start: date,
    end: date,
) -> list[tuple[date, float]]:
    """Back-compat wrapper — ^NSEI only. Existing tests import this name directly
    and monkeypatch the `yfinance` module, which still works unchanged since this
    just delegates to `_fetch_index_closes`."""
    return _fetch_index_closes(_NIFTY50_TICKER, start, end)


async def _upsert_benchmark_rows(
    rows: list[tuple[date, float]],
    benchmark: str = BENCHMARK_KEY_NIFTY50,
) -> int:
    """Bulk-upsert (close_date, close_value) rows into mf_benchmark_daily.

    Returns the number of rows upserted.  Idempotent: ON CONFLICT DO UPDATE
    refreshes close_value so a re-run is safe.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from dhanradar.db import task_session
    from dhanradar.models.mf import MfBenchmarkDaily

    if not rows:
        return 0

    async with task_session() as db:
        stmt = (
            pg_insert(MfBenchmarkDaily)
            .values([{"benchmark": benchmark, "close_date": d, "close_value": v} for d, v in rows])
            .on_conflict_do_update(
                constraint="uq_mf_benchmark_daily",
                set_={"close_value": pg_insert(MfBenchmarkDaily).excluded.close_value},
            )
        )
        await db.execute(stmt)
        await db.commit()
    return len(rows)


async def _daily_close_upsert_async(key: str) -> str:
    """Fetch + upsert one BENCHMARK_REGISTRY benchmark's latest close (5-day
    catch-up lookback across weekends/holidays, keep most-recent row only —
    idempotent). Shared core for the nifty50 back-compat entry point and the
    registry-wide daily task; network/parse failures are caught so one bad
    symbol doesn't block the rest of the registry.

    The nifty50 label is kept literally "nifty_close_daily" (not the registry
    key) so its return string — and every existing test asserting on it — is
    byte-identical to the pre-registry single-benchmark implementation.
    """
    spec = BENCHMARK_REGISTRY[key]
    label = "nifty_close_daily" if key == "nifty50" else key
    today = date.today()
    start = today - timedelta(days=5)  # catch up across weekends / holidays
    try:
        rows = _fetch_index_closes(spec.yahoo_symbol, start, today)
    except Exception:
        logger.exception("%s: yfinance fetch failed", label)
        return f"{label}: fetch_failed"

    if not rows:
        logger.warning("%s: no closes returned from yfinance for %s", label, today)
        return f"{label}: no_data as_of={today}"

    # Keep only the most-recent close (we re-run daily so yesterday's row
    # is already stored from the previous run).
    latest_date, latest_value = max(rows, key=lambda r: r[0])
    upserted = await _upsert_benchmark_rows(
        [(latest_date, latest_value)], benchmark=spec.storage_key
    )
    logger.info(
        "%s: close_date=%s close_value=%.2f upserted=%d",
        label,
        latest_date,
        latest_value,
        upserted,
    )
    return f"{label}: close_date={latest_date} close_value={latest_value}"


async def _nifty_close_daily_async() -> str:
    """Back-compat nifty50-only entry point — kept for existing direct-import
    tests / external callers. Production now runs through
    `_all_benchmarks_daily_close_async` (below), which processes nifty50 via
    this exact same `_daily_close_upsert_async` helper.

    Runs on the 640 MB batch queue — do NOT call from celery-mood (192 MB).
    """
    return await _daily_close_upsert_async("nifty50")


async def _all_benchmarks_daily_close_async() -> str:
    """Async core for the nifty_close_daily Celery task — iterates every
    BENCHMARK_REGISTRY key (one Yahoo call each, same upsert). Per-benchmark
    failures don't block the rest (mirrors the ticker/indices per-symbol
    tolerance pattern).
    """
    results = [await _daily_close_upsert_async(key) for key in BENCHMARK_REGISTRY]
    return "; ".join(results)


@celery_app.task(
    name="dhanradar.tasks.mf.nifty_close_daily",
    bind=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    max_retries=2,
)
def nifty_close_daily(self: Any) -> str:  # type: ignore[override]
    """EOD task (23:45 IST) — fetch each registered benchmark's latest
    price-index close and upsert (ADR-0037; generalized to the registry,
    item 3 2026-07). Task name/beat schedule unchanged.

    Sync Celery wrapper; the async core lives in
    ``_all_benchmarks_daily_close_async`` (mirrors the M2.2
    compute_portfolio_daily_valuations pattern) so tests can await the async
    core without hitting the asyncio.run-inside-running-loop error.
    """
    return asyncio.run(_all_benchmarks_daily_close_async())


async def _backfill_benchmark_async(key: str, years: int = 10) -> str:
    """Bulk-backfill one BENCHMARK_REGISTRY benchmark's daily closes for the
    last `years` years. Idempotent; safe to re-run. Shared core for the
    nifty50 back-compat entry point and the registry-wide 'all' backfill.

    The nifty50 label is kept literally "backfill_nifty_close_series" (not the
    registry key) for byte-identical return strings vs the pre-registry
    implementation.
    """
    spec = BENCHMARK_REGISTRY[key]
    label = "backfill_nifty_close_series" if key == "nifty50" else key
    today = date.today()
    start = today - timedelta(days=years * 365)
    logger.info("%s: start=%s end=%s", label, start, today)
    try:
        rows = _fetch_index_closes(spec.yahoo_symbol, start, today)
    except Exception:
        logger.exception("%s: yfinance fetch failed", label)
        return f"{label}: fetch_failed"

    if not rows:
        return f"{label}: no_data"

    upserted = await _upsert_benchmark_rows(rows, benchmark=spec.storage_key)
    logger.info(
        "%s: upserted=%d range=%s..%s",
        label,
        upserted,
        start,
        today,
    )
    return f"{label}: upserted={upserted} range={start}..{today}"


async def _backfill_nifty_close_series_async(years: int = 10) -> str:
    """Back-compat nifty50-only entry point — kept for existing direct-import
    tests / external callers. Delegates to the generalized per-benchmark
    backfill core."""
    return await _backfill_benchmark_async("nifty50", years)


async def _backfill_all_benchmarks_async(years: int = 10) -> str:
    """Backfill every BENCHMARK_REGISTRY key. Per-benchmark failures don't
    block the rest (mirrors the daily task's tolerance)."""
    results = [await _backfill_benchmark_async(key, years) for key in BENCHMARK_REGISTRY]
    return "; ".join(results)


def backfill_nifty_close_series(benchmark: str = "all", years: int = 10) -> str:
    """One-time backfill of benchmark daily closes.  Sync wrapper — calls the
    async core.

    `benchmark`: a BENCHMARK_REGISTRY key (e.g. "nifty50", "nifty100"), or the
    default "all" to backfill every registered benchmark.

    Example (KVM4 shell):
        python -c "from dhanradar.tasks.mf import backfill_nifty_close_series; print(backfill_nifty_close_series('nifty50'))"
    Or via Celery:
        celery -A dhanradar.celery_app call dhanradar.tasks.mf.backfill_nifty_close_series_task
    """
    if benchmark == "all":
        return asyncio.run(_backfill_all_benchmarks_async(years))
    if benchmark not in BENCHMARK_REGISTRY:
        return f"backfill_nifty_close_series: unknown_benchmark={benchmark}"
    return asyncio.run(_backfill_benchmark_async(benchmark, years))


@celery_app.task(
    name="dhanradar.tasks.mf.backfill_nifty_close_series_task",
    bind=False,
)
def backfill_nifty_close_series_task(benchmark: str = "all", years: int = 10) -> str:
    """Celery-triggerable wrapper around backfill_nifty_close_series.

    Invoke via the admin ops console or directly:
        celery -A dhanradar.celery_app call dhanradar.tasks.mf.backfill_nifty_close_series_task
    """
    return backfill_nifty_close_series(benchmark=benchmark, years=years)
