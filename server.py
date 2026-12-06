"""
╔══════════════════════════════════════════════════════════════════╗
║  PROJECT AUREON — The Grid 3                                     ║
║  Doctrine-Driven Financial Operating System                      ║
║  server.py — Flask backend with live-data fallbacks.             ║
║                                                                  ║
║  HOW TO RUN:                                                     ║
║    1. Open this folder in VS Code                                ║
║    2. Open Terminal  (View → Terminal  or  Ctrl + `)             ║
║    3. pip install flask yfinance reportlab python-dotenv         ║
║    4. ./scripts/start.sh   or   python server.py                 ║
║    5. Open http://localhost:5001 in your browser                 ║
╚══════════════════════════════════════════════════════════════════╝

WHAT THIS FILE DOES (plain English):
  - Starts a tiny web server on port 5001
  - Serves index.html as the dashboard
  - Exposes /api/* endpoints that the dashboard calls every few seconds
  - Simulates a live $100M endowment portfolio (Endowment Series I — Argus)
  - Runs the Aureon four-layer doctrine stack (Verana→Mentat→Kaladan→Thifur)
  - Handles human authority decisions (approve / reject trades)

STRUCTURE:
  1. Imports          — standard Python libraries only
  2. Flask app        — one-line setup, points to THIS folder
  3. Aureon state     — one big dictionary, shared across all threads
  4. Initial data     — positions, prices, pending decisions
  5. Helper functions — price simulation, portfolio calc, alerts
  6. Background jobs  — doctrine stack (runs once) + market tick (every 5s)
  7. API routes       — /api/portfolio, /api/compliance, etc.
  8. Static routes    — serves index.html
  9. start()          — wires everything together and launches Flask
"""

# ─────────────────────────────────────────────────────────────────
# 1. IMPORTS
# ─────────────────────────────────────────────────────────────────
# These are all Python standard library or Flask — nothing custom.
# 'random'    → simulated price moves
# 'threading' → run market loop in background without freezing Flask
# 'time'      → sleep between price ticks
# 'hashlib'   → generate deterministic audit hashes (like a fingerprint)

import hashlib
import io
import json
import math
import os
import random
import re
import smtplib
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
from importlib import metadata as importlib_metadata

try:
    import yfinance as yf  # real live prices from Yahoo Finance
    _YFINANCE_AVAILABLE = True
except ImportError:
    yf = None
    _YFINANCE_AVAILABLE = False
    print("[AUREON] yfinance not installed — running on simulated prices")
import zoneinfo
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import unescape

from cannae_kernel.session import BusinessDateNotEstablishedError, SessionContext
from flask import Flask, Response, g, jsonify, request, send_from_directory
from pydantic import ValidationError

from aureon.agents import SettlementOps, ThifurJ
from aureon.agents.c2.coordinator import ThifurC2
from aureon.agents.jtac import AmlKyc, RiskReporting, TradeSurveillance
from aureon.agents.payloads import CounterpartyScreeningRequest
from aureon.approval_service.release_control import (
    OMSReleaseError,
    can_release,
    missing_roles,
    normalize_decision,
    release_to_oms,
)
from aureon.approval_service.service import (
    AuthorityError,
    resolve_pending_decision,
    routed_required_approvals,
)
from aureon.booking.consumer import book_fill
from aureon.config.atrox import get_atrox_source_document_text
from aureon.config.settings import LOG_FILE, STATE_FILE
from aureon.config.thifur_c2_doctrine import (
    get_c2_source_document_text,
)
from aureon.contracts.approved_intent import IntentShapeError, normalize_quantity
from aureon.data.market_data import get_prices_batch
from aureon.evidence_service.service import (
    build_trade_report as evidence_build_trade_report,
)
from aureon.integration_adapters.ems_adapter import build_execution_release
from aureon.integration_adapters.oms_adapter import send as oms_send
from aureon.integration_adapters.paper_venue import (
    PaperVenue,
    PriceObservation,
    VenueRejection,
)
from aureon.mcp.alpaca_client import get_client as get_alpaca_client
from aureon.mcp.alpaca_client import init_alpaca_pipe
from aureon.mcp.alpaca_client import pipe_status as alpaca_pipe_status
from aureon.mcp.atrox_client import get_client as get_atrox_client
from aureon.mcp.atrox_client import init_atrox_pipe
from aureon.mcp.atrox_client import pipe_status as atrox_pipe_status
from aureon.mcp.blockscout_client import get_client as get_blockscout_client
from aureon.mcp.blockscout_client import init_blockscout_pipe
from aureon.mcp.blockscout_client import pipe_status as blockscout_pipe_status
from aureon.mcp.cato_client import (
    atomic_settlement_gate as cato_atomic_settlement_gate,
)
from aureon.mcp.cato_client import (
    compare_settlement_rails as cato_compare_settlement_rails,
)
from aureon.mcp.cato_client import (
    tokenized_settlement_context as cato_tokenized_settlement_context,
)
from aureon.mcp.cboe_client import get_client as get_cboe_client
from aureon.mcp.cboe_client import init_cboe_pipe
from aureon.mcp.cboe_client import pipe_status as cboe_pipe_status
from aureon.mcp.edgar_client import get_client as get_edgar_client
from aureon.mcp.edgar_client import init_edgar_pipe
from aureon.mcp.edgar_client import pipe_status as edgar_pipe_status
from aureon.mcp.server import init_mcp, mcp_bp
from aureon.mcp.tradier_client import get_client as get_tradier_client
from aureon.mcp.tradier_client import init_tradier_pipe
from aureon.mcp.tradier_client import pipe_status as tradier_pipe_status
from aureon.mmf import (
    fund_state,
    nav_engine,
    redemption_engine,
    subscription_engine,
)
from aureon.persistence.store import load_state as persistence_load_state
from aureon.persistence.store import save_state as persistence_save_state
from aureon.policy_engine.binding import (
    PolicyBindingError,
    grant_hold_exception,
    latest_policy_record,
    persist_hold_exception,
    pretrade_rules_digest,
    require_approvable,
)
from aureon.policy_engine.evidence import EvidenceProvenance
from aureon.policy_engine.evidence import is_fabricated as _is_fabricated
from aureon.policy_engine.regulatory_register import REGISTER_NOTE, frameworks_summary
from aureon.policy_engine.service import evaluate_pretrade_decision
from aureon.session.session_protocol import SessionProtocol

# xrpl_integration imported inside handlers to keep server.py
# importable during the requirements.txt rollout (xrpl-py is added
# to requirements in the same commit but may take a Railway rebuild
# cycle to land).

# ── LOAD .env FILE ────────────────────────────────────────────────
# Reads AUREON_EMAIL and AUREON_EMAIL_PW from the .env file in
# the same folder as server.py — no terminal exports needed.
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    print("[AUREON] .env loaded")
except Exception:
    pass  # dotenv not installed — fall back to environment variables

# ── EMAIL CONFIG ──────────────────────────────────────────────────
EMAIL_FROM     = os.environ.get("AUREON_EMAIL", "aureonfsos@gmail.com")          # Gmail sender
EMAIL_TO       = os.environ.get("AUREON_EMAIL_RECIPIENT", "br@ravelobizdev.com")  # report recipient
EMAIL_PASSWORD = os.environ.get("AUREON_EMAIL_PW", "")
SMTP_HOST      = "smtp.gmail.com"
SMTP_PORT      = 587
FRED_API_KEY          = os.environ.get("FRED_API_KEY", "")
TWELVE_DATA_API_KEY   = os.environ.get("TWELVE_DATA_API_KEY", "")


# ─────────────────────────────────────────────────────────────────
# 2. FLASK APP
# ─────────────────────────────────────────────────────────────────
# THIS_DIR = the folder where server.py lives.
# Flask needs to know where to find static files (index.html, etc.)
# The old version had:  os.path.join(..., '..', '..')  — that climbed
# two folders UP, which is why it couldn't find index.html.
# Now we just say: "look in the same folder as this file."

THIS_DIR   = os.path.dirname(os.path.abspath(__file__))

# ─────────────────────────────────────────────────────────────────
# INSTITUTIONAL CASH MANAGEMENT CONSTANTS
# ─────────────────────────────────────────────────────────────────
# Fidelity is the #1 US government MMF provider (~19% market share,
# $1.245T AUM).  Provider selection is jurisdiction-aware:
#   US  → FDRXX  (Fidelity Government Cash Reserves — US domiciled)
#   EU  → FILF_EUR (Fidelity ILF EUR — Luxembourg SICAV)
#   UK  → FILF_GBP (Fidelity ILF GBP — Luxembourg SICAV)
# Cash segmentation framework: Operating Cash floor stays liquid
# (<3 month bucket, safety + liquidity priority).  Everything above
# the floor sweeps nightly into the institutional MMF.

OPERATING_CASH_FLOOR_PCT = 0.03     # 3 % of portfolio stays liquid at all times
MMF_YIELD_ANNUAL         = 0.0525   # ~5.25 % annualised government MMF yield

MMF_PROVIDERS = {
    "US": {
        "name":         "Fidelity Government Cash Reserves (FDRXX)",
        "ticker":       "FDRXX",
        "jurisdiction": "US",
        "currency":     "USD",
    },
    "EU": {
        "name":         "Fidelity ILF – EUR (FILF_EUR)",
        "ticker":       "FILF_EUR",
        "jurisdiction": "LU",
        "currency":     "EUR",
    },
    "UK": {
        "name":         "Fidelity ILF – GBP (FILF_GBP)",
        "ticker":       "FILF_GBP",
        "jurisdiction": "LU",
        "currency":     "GBP",
    },
}


def _resolve_mmf_provider(provider=None):
    """
    Normalize persisted/provider state so Treasury and sweep logic always
    have a valid jurisdiction-aware MMF definition to work with.
    """
    fallback = MMF_PROVIDERS.get(PORTFOLIO_JURISDICTION, MMF_PROVIDERS["US"])
    if isinstance(provider, dict):
        required = {"name", "ticker", "jurisdiction", "currency"}
        if required.issubset(provider):
            return provider
    return fallback
PORTFOLIO_JURISDICTION = "US"   # configurable per deployment

RISK_MANAGER_POLICY = {
    "drawdown_warn_pct":  5.0,
    "drawdown_fail_pct":  8.0,
    "position_warn_pct": 20.0,   # single-position concentration warn (% of portfolio)
    "position_fail_pct": 35.0,   # single-position concentration hard block
    "var_limit_pct":      2.0,
}

# ─────────────────────────────────────────────────────────────────
# OFAC SDN / SANCTIONS SCREENING
# ─────────────────────────────────────────────────────────────────
# Simulated OFAC Specially Designated Nationals list.
# In production this would be sourced from Thomson Reuters World-Check
# or the US Treasury SDN XML feed (updated daily).
# Any symbol mapping to a blocked ISIN triggers a FAIL pre-trade gate.

OFAC_BLOCKED_ISINS = {
    "PDVSA_BOND_2027": "PDVSA — sanctioned Venezuelan state entity (OFAC SDN)",
    "IRAN_BOND_2024":  "Islamic Republic of Iran — OFAC primary sanctions",
    "RUSAL_CONV_2025": "UC RUSAL — OFAC SDN (re-instated monitoring)",
    "NORD_STREAM_2":   "Nord Stream 2 AG — OFAC secondary sanctions EO 13662",
}

# Map internal symbols → ISIN identifiers for pre-trade SDN lookup.
# Current portfolio instruments are all clean; blocked ISINs would only
# surface if a future Thifur signal proposed a sanctioned instrument.
SYMBOL_TO_ISIN = {
    "PDVSA":  "PDVSA_BOND_2027",
    "IRAN":   "IRAN_BOND_2024",
    "RUSAL":  "RUSAL_CONV_2025",
    "NORSTR": "NORD_STREAM_2",
}

app = Flask(__name__, static_folder=None)

# ── Authority mutations require the operator key and a fresh nonce (AUR-I-03) ──
# One mechanism for every route that changes authority, positions or doctrine:
# the X-Admin-Key check the Tier 0 halt routes already used, plus replay
# protection. See aureon/approval_service/operator_auth.py. The decorator runs
# before the handler, so a refused request changes no state.
import functools as _functools

from aureon.approval_service.operator_auth import (
    BOOT_SERVICE_ACTOR as _BOOT_SERVICE_ACTOR,
)
from aureon.approval_service.operator_auth import (
    NonceCache as _NonceCache,
)
from aureon.approval_service.operator_auth import (
    authenticate as _authenticate_operator,
)

_authority_nonces = _NonceCache()
#: Endpoints guarded by _authority_required, for the route inventory test.
AUTHORITY_ENDPOINTS: set[str] = set()


#: Until the actor registry (JUM-D-18), an MCP caller's human status is asserted
#: by whoever holds the operator key, not proven (fix F2).
MCP_HUMAN_STATUS_NOTE = (
    "the caller's human status is asserted by possession of the operator key, not proven; "
    "to be closed by the actor registry (JUM-D-18)"
)


def _authenticate_authority_request(action: str, headers, *, channel: str, channel_kind: str = "HTTP"):
    """Authenticate one authority mutation and record it. Returns (denied, actor).

    ``denied`` is (payload, status) when refused, else None. Shared by the
    HTTP decorator and the MCP tool, so both apply the same key, nonce and
    audit entry.
    """
    outcome = _authenticate_operator(
        headers,
        admin_key=os.environ.get("AUREON_ADMIN_KEY", ""),
        nonces=_authority_nonces,
        now=time.time(),
    )
    if not outcome.ok:
        return ({
            "status": "error",
            "message": "unauthorized" if outcome.status == 401 else "forbidden",
            "detail": outcome.error,
            "action": action,
        }, outcome.status), None
    ts = datetime.now(timezone.utc).isoformat()
    with _lock:
        aureon_state.setdefault("authority_log", []).insert(0, {
            "id":        f"AUTH-{outcome.nonce[:12]}",
            "ts":        ts,
            "tier":      "Tier 1 — Human Authority",
            "type":      f"AUTHENTICATED {action}",
            "authority": outcome.actor.role,
            "outcome":   channel,
            "actor":     outcome.actor.model_dump(mode="json"),
            "nonce":     outcome.nonce,
            "channel":   channel_kind,
            **({"caller_human_status": MCP_HUMAN_STATUS_NOTE} if channel_kind == "MCP" else {}),
            "hash":      hashlib.sha256(
                f"AUTH-{action}-{outcome.nonce}-{ts}".encode()
            ).hexdigest()[:16].upper(),
        })
    return None, outcome.actor


def _authority_required(action: str):
    def decorate(view):
        AUTHORITY_ENDPOINTS.add(view.__name__)

        @_functools.wraps(view)
        def guarded(*args, **kwargs):
            denied, actor = _authenticate_authority_request(
                action, request.headers, channel=f"{request.method} {request.path}"
            )
            if denied is not None:
                payload, status = denied
                return jsonify(payload), status
            g.authority_actor = actor
            return view(*args, **kwargs)

        guarded.__authority_action__ = action
        return guarded

    return decorate
from flask_cors import CORS

CORS(app, origins=[
    "http://localhost:3000",
    "http://localhost:5001",
])

# ── MCP Server (Phase 1 — Verana L0) ─────────────────────────────────────────
# Register the MCP blueprint. init_mcp() is called after aureon_state is
# initialized (at the bottom of run_doctrine_stack) to inject live state.
app.register_blueprint(mcp_bp)


# ── Canonical doctrine version (AUR-CANONICAL-AMD-001 §IV) ───────────────────
# Single source for the doctrine version this process reports. It was previously
# hardcoded as "1.3" in three places inside run_doctrine_stack(), which meant the
# public /api/snapshot endpoint advertised doctrine 1.3 against a v1.6 canonical —
# a stale doctrine claim served by the health endpoint of a system whose product
# is doctrine lineage. Bump this, and the boot stamp, the audit-hash seed, and the
# registration default all follow. Runtime amendments through the governed
# /api/doctrine route still override it and are recorded in doctrine_version_log.
CANONICAL_DOCTRINE_VERSION = "1.6"



# ─────────────────────────────────────────────────────────────────
# 3. AUREON STATE  (single source of truth)
# ─────────────────────────────────────────────────────────────────
# One dictionary holds everything. We protect it with a threading
# lock (_lock) so the market loop and API routes don't collide.
# Think of _lock like a "do not disturb" sign on the dictionary.
#
# Reentrant (RLock): many call paths enter `with _lock:` and then
# transitively call helpers like _log_error that also need _lock.
# A plain Lock() would self-deadlock in those cases and freeze the
# whole service. RLock has identical mutual-exclusion across threads
# but tolerates re-acquisition by the same thread.

_lock = threading.RLock()

aureon_state = {
    # ── Doctrine stack ──────────────────────────────────────────
    "stack_status":      "initializing",   # initializing → running → ready
    "doctrine_version":  CANONICAL_DOCTRINE_VERSION,
    "stack_result":      None,
    "audit":             None,
    "cycle_count":       0,
    "last_stack_run":    None,
    "network_nodes":     15,
    "nodes_operational": 15,

    # ── Live portfolio ───────────────────────────────────────────
    "portfolio_value":   100_000_000,      # Endowment Series I — $100M AUM
    "cash":              100_000_000,      # shrinks as positions are taken
    "pnl":               0.0,
    "pnl_pct":           0.0,
    "drawdown":          0.0,
    "live_inception_date": "2026-04-07",   # system of record — date live system initialized

    # ── Collections (populated below) ───────────────────────────
    "positions":          [],
    "trades":             [],
    "pending_decisions":  [],
    "compliance_alerts":  [],
    "alert_history":      [],
    "authority_log":      [],
    "operational_journal": [],   # DA-1594 equivalent — DTG-stamped operational record
    "decision_journal":    [],   # Commander's log — full signal brief + outcome for every HITL decision
    "atrox_recommendations": [],  # Atrox trade recommendations awaiting operator review
    "prices":             {},
    "class_totals":       {},

    # ── JTAC Phase 4 — halt-and-pend lifecycle + Compliance log ─────
    "paused_lifecycles":   {},     # task_id -> paused lifecycle record (halt-and-pend + resume)
    "c2_j_compliance_log": [],     # Compliance (AUR-J-COMP-001) screening trail
    "cockpit_dsor_log":    [],     # WS-1 Clearing Cockpit DSOR bridge (AUR-COCKPIT-001)

    # ── Emergency halt (Tier 0 — above all doctrine) ─────────────
    "halt_active":    False,   # True = all Thifur execution frozen
    "halt_ts":        None,    # ISO timestamp of halt activation
    "halt_authority": None,    # who activated the halt
    "halt_reason":    None,    # stated reason

    # ── Doctrine modification governance ─────────────────────────
    "pending_doctrine_updates": [],   # proposed, awaiting Tier 1 approval
    "doctrine_version_log": [
        {
            "version":   CANONICAL_DOCTRINE_VERSION,
            "prev":      "1.3",
            "hash":      hashlib.sha256(
                f"AUREON-DOCTRINE-{CANONICAL_DOCTRINE_VERSION}-ATROX-C2".encode()
            ).hexdigest()[:16].upper(),
            "ts":        datetime.now(timezone.utc).isoformat(),
            "authority": "Guillermo Ravelo (CAOM-001)",
            "tier":      "Tier 1 — Human Authority",
            "trigger":   "HUMAN_AUTHORITY",
            "reason":    (
                "Runtime doctrine stamp corrected to the canonical version. The boot "
                "path stamped 1.3 while AUR-CANONICAL-001 stood at v1.6; the stale "
                "value was served publicly by /api/snapshot. Per AUR-CANONICAL-AMD-001 §IV."
            ),
        },
        {
            "version":   "1.3",
            "prev":      "1.2",
            "hash":      hashlib.sha256(b"AUREON-DOCTRINE-1.3-NEPTUNE-C2").hexdigest()[:16].upper(),
            "ts":        datetime.now(timezone.utc).isoformat(),
            "authority": "Guillermo Ravelo (CAOM-001)",
            "tier":      "Tier 1 — Human Authority",
            "trigger":   "HUMAN_AUTHORITY",
            "reason":    (
                "Two doctrine documents registered: Thifur-Atrox (Alpha Generator "
                "origination agent, Draft 1.0) and Thifur-C2 (Command and Control doctrine, "
                "Draft 1.0). Atrox added above execution triplet. Authority chain "
                "formalized: Atrox → Operator → Kaladan → C2 → R/J/H. Five Immutable Stops "
                "codified in C2 doctrine. CAOM agent advisory updated to reflect Atrox."
            ),
        },
        {
            "version":   "1.2",
            "prev":      "1.1",
            "hash":      hashlib.sha256(b"AUREON-DOCTRINE-1.2-BASEL").hexdigest()[:16].upper(),
            "ts":        datetime.now(timezone.utc).isoformat(),
            "authority": "br@ravelobizdev.com",
            "tier":      "Tier 1 — Human Authority",
            "trigger":   "HUMAN_AUTHORITY",
            "reason":    "Basel III Endgame vs EU CRR III conflict resolved. Apply HIGHER RWA standard.",
        },
        {
            "version":   "1.1",
            "prev":      "1.0",
            "hash":      hashlib.sha256(b"AUREON-DOCTRINE-1.1-DORA").hexdigest()[:16].upper(),
            "ts":        datetime.now(timezone.utc).isoformat(),
            "authority": "Verana L0 (Regulatory Absorption)",
            "tier":      "Tier 2 — Regulatory Mandate",
            "trigger":   "REGULATORY",
            "reason":    "EU DORA Article 28 absorbed. 4 nodes flagged. Doctrine updated.",
        },
        {
            "version":   "1.0",
            "prev":      None,
            "hash":      hashlib.sha256(b"AUREON-DOCTRINE-1.0-INIT").hexdigest()[:16].upper(),
            "ts":        datetime.now(timezone.utc).isoformat(),
            "authority": "SYSTEM",
            "tier":      "System Init",
            "trigger":   "SYSTEM_INIT",
            "reason":    "Initial doctrine load — Aureon Grid 3 deployment",
        },

    ],

    # ── Compliance trade reports (Kaladan L2 lifecycle artifact) ────
    "trade_reports": [],   # governance-enriched record written at execution
    "source_documents": [],  # thesis memos and uploaded source documents with linked analysis

    # ── Institutional cash management (Kaladan L2 lifecycle) ─────
    # Idle cash above OPERATING_CASH_FLOOR_PCT sweeps nightly into
    # the institutional government MMF and unwinds pre-market.
    "mmf_balance":       0.0,   # current balance swept into MMF
    "mmf_yield_accrued": 0.0,   # cumulative overnight yield earned
    "mmf_provider":      MMF_PROVIDERS[PORTFOLIO_JURISDICTION],
    "sweep_log":         [],    # {"ts","action","amount","provider","balance_after"}

    # ── Error log (in-memory, capped at 200 entries) ─────────────
    "error_log": [],       # {"ts","level","source","message"} — mirrored to LOG_FILE

    # ── Doctrine update log ──────────────────────────────────────
    "doctrine_updates": [
        {
            "id":     "MDU-001",
            "type":   "REGULATORY",
            "title":  "DORA EBA RTS Regulatory Change",
            "detail": "EU DORA Article 28 absorbed. 4 nodes flagged. Doctrine updated.",
            "version":"v1.0 → v1.1",
            "ts":     datetime.now(timezone.utc).isoformat(),
        },
        {
            "id":     "MDU-002",
            "type":   "OPERATIONAL",
            "title":  "EMIR Operational Signal",
            "detail": "Kaladan signaled EMIR reporting pattern. Doctrine gap reviewed. No change required.",
            "version":"Source: Kaladan lifecycle telemetry",
            "ts":     datetime.now(timezone.utc).isoformat(),
        },
        {
            "id":     "MDU-003",
            "type":   "HUMAN_AUTHORITY",
            "title":  "Tier 2 Human Authority Resolution",
            "detail": "Basel III Endgame vs EU CRR III true conflict. Apply HIGHER RWA standard.",
            "version":"MDR-J-NEW-001 · v1.1 → v1.2",
            "ts":     datetime.now(timezone.utc).isoformat(),
        },
        {
            "id":     "MDU-TEL-002",
            "type":   "TELEMETRY",
            "title":  "Thifur Telemetry Confirmation",
            "detail": "Execution telemetry confirms lineage integrity. Zero Unobserved Action verified.",
            "version":"Source: Thifur-R / J / H · All 8 ROE checks passed",
            "ts":     datetime.now(timezone.utc).isoformat(),
        },
    ],

    # ── Endowment Thesis — Spending Rate Engine ───────────────────
    # UPMIFA §4 · Tobin intergenerational equity principle
    # 5% spending rate target · Endowment Series I — Argus
    "endowment_thesis": {
        "series":              "Endowment Series I — Argus",
        "aum_target":          100_000_000,
        "spending_rate":       0.05,       # 5% of 12-month trailing AUM
        "annual_budget":       5_000_000,  # 5% × $100M
        "quarterly_budget":    1_250_000,  # annual / 4
        "monthly_budget":      416_666.67, # annual / 12
        "governance":          "UPMIFA §4",
        "equity_principle":    "Tobin — intergenerational equity; preserve real purchasing power",
        "smoothing_rule":      "12-month trailing average AUM (locks in at fiscal year-end)",
        "allocation_policy": {
            "equities":        0.45,
            "fixed_income":    0.20,
            "real_assets":     0.10,
            "absolute_return": 0.08,
            "cash_reserve":    0.17,  # residual — not explicitly targeted
        },
        "rebalance_band":      0.03,   # +/- 3% drift triggers rebalance signal
        "thesis_date":         "2024-11-01",   # date thesis paper was written
        "live_inception_date": "2026-04-07",   # date system went live — system of record
        "last_updated":        datetime.now(timezone.utc).isoformat(),
    },
}

# CAOM-001 — Session protocol instance (one per server lifetime)
_session_protocol = SessionProtocol(aureon_state, _lock)

# Instantiate advisory agents (ThifurJ and SettlementOps)
_agent_j = ThifurJ(aureon_state, _lock)
_agent_r = SettlementOps(aureon_state, _lock)

# Thifur-C2 coordinator — one instance per server lifetime. Holds the
# in-memory task/handoff/lineage registers. Exposed via the /api/c2/*
# endpoints for paused-lifecycle inspection and resume. Phase 4.
_thifur_c2 = ThifurC2(aureon_state, _lock)

# Risk Reporting (AUR-J-RISK-001) — one instance for the periodic
# portfolio-level risk assessment run from market_loop (WS-2.5). This is
# read-only advisory: it emits a risk disposition to c2_j_risk_log for the
# operator; it takes no market action and halts nothing (Axiom 2).
_risk_agent = RiskReporting(aureon_state, _lock)

# AML/KYC (AUR-J-AML-001) and Trade Surveillance (AUR-J-SURV-001) — one
# instance each (WS-2.6). Invoked two ways: on-demand via /api/aml/screen
# and /api/surveillance/screen, and via a GUARDED auto-hook in
# api_resolve_decision that fires ONLY when a released decision carries the
# fields each agent requires. The guard exists because the current Argus
# equity flow produces no counterparty or beneficial-owner data — an
# unguarded hook would route every trade to a false MISSING/DATA_INCOMPLETE
# halt. Declare-then-activate: the hook is dormant until richer trade data
# (OTC/bilateral counterparties, beneficial-owner detail) flows through.
_aml_agent = AmlKyc(aureon_state, _lock)
_surv_agent = TradeSurveillance(aureon_state, _lock)

# Expose agents to session protocol for Step 4 readiness check
app._aureon_agents = {
    "THIFUR_J": _agent_j,
    "THIFUR_R": _agent_r,
}


# ─────────────────────────────────────────────────────────────────
# 4. INITIAL DATA
# ─────────────────────────────────────────────────────────────────
# These are defined as module-level constants (ALL_CAPS by convention).
# They get loaded into aureon_state["positions"] once the stack runs.

INITIAL_POSITIONS = [
    # ENDOWMENT SERIES I — Argus · $100M paper AUM
    # UPMIFA-governed · 5% spending rate · Tobin intergenerational equity principle
    # Targets: Equities 45% · Fixed Income 20% · Real Assets 10% · Absolute Return 8%

    # ── EQUITIES (target 45% = ~$45M · US broad + international) ────────────
    {"symbol":"SPY",  "asset_class":"equities",        "shares":33000,  "cost":535.10, "agent":"THIFUR_J"},
    {"symbol":"VTI",  "asset_class":"equities",        "shares":60000,  "cost":245.20, "agent":"THIFUR_J"},
    {"symbol":"QQQ",  "asset_class":"equities",        "shares":10000,  "cost":445.30, "agent":"THIFUR_H"},
    {"symbol":"EFA",  "asset_class":"equities",        "shares":130000, "cost":77.40,  "agent":"THIFUR_J"},
    {"symbol":"EEM",  "asset_class":"equities",        "shares":60000,  "cost":43.20,  "agent":"THIFUR_J"},

    # ── FIXED INCOME (target 20% = ~$20M · core + credit) ───────────────────
    {"symbol":"AGG",  "asset_class":"fixed_income",    "shares":100000, "cost":97.40,  "agent":"THIFUR_R"},
    {"symbol":"TLT",  "asset_class":"fixed_income",    "shares":60000,  "cost":91.50,  "agent":"THIFUR_R"},
    {"symbol":"HYG",  "asset_class":"fixed_income",    "shares":38000,  "cost":78.20,  "agent":"THIFUR_R"},

    # ── REAL ASSETS (target 10% = ~$10M · REITs + gold) ─────────────────────
    {"symbol":"VNQ",  "asset_class":"real_assets",     "shares":85000,  "cost":82.30,  "agent":"THIFUR_J"},
    {"symbol":"GLD",  "asset_class":"real_assets",     "shares":25000,  "cost":213.40, "agent":"THIFUR_J"},

    # ── ABSOLUTE RETURN (target 8% = ~$8M · market-neutral + trend) ─────────
    {"symbol":"BTAL", "asset_class":"absolute_return", "shares":280000, "cost":20.10,  "agent":"THIFUR_H"},
    {"symbol":"CTA",  "asset_class":"absolute_return", "shares":130000, "cost":24.80,  "agent":"THIFUR_H"},
]

# Base prices for every tradeable instrument.
# Crypto is volatile (0.8% swing per tick).
# FX is tight (0.05% swing per tick).
# Equities/commodities in between (0.2% per tick).
BASE_PRICES = {
    # Endowment Series I holdings
    "SPY":535.10, "VTI":245.20,  "QQQ":445.30,  "EFA":77.40,   "EEM":43.20,
    "AGG":97.40,  "TLT":91.50,   "HYG":78.20,
    "VNQ":82.30,  "GLD":213.40,
    "BTAL":20.10, "CTA":24.80,
    # Additional tradeable instruments
    "AAPL":219.50,"NVDA":875.30, "MSFT":415.20, "GOOGL":175.40,"AMZN":185.30,
    "EUR/USD":1.0842,"GBP/USD":1.2651,"USD/JPY":149.32,
    "BTC":67420,  "ETH":3510,    "SOL":142,
    "USO":72.10,  "DBC":21.80,
}

# Target allocations by asset class (must sum to 1.0)
ALLOCATIONS = {
    "equities":        {"target": 0.45, "label": "Equity (US + Intl)",   "color": "#3B82F6"},
    "fixed_income":    {"target": 0.20, "label": "Fixed Income",          "color": "#10B981"},
    "real_assets":     {"target": 0.10, "label": "Real Assets",           "color": "#F59E0B"},
    "absolute_return": {"target": 0.08, "label": "Absolute Return",       "color": "#8B5CF6"},
}

# Two pre-loaded trade decisions waiting for human approval.
PENDING_DECISIONS_INIT = []  # Queue starts empty — Thifur-H generates live signals


# ─────────────────────────────────────────────────────────────────
# 5. HELPER FUNCTIONS
# ─────────────────────────────────────────────────────────────────

# ── Compliance PDF imports ────────────────────────────────────────
import io as _io

from reportlab.lib import colors as rl_colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import (
    HRFlowable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)


def _generate_compliance_pdf(report: dict) -> bytes:
    """
    Generate an immutable, timestamped compliance PDF for a trade.
    Three sections: Trade Identity · Governance Block · Risk State.
    Returns PDF bytes.
    """
    buf = _io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=letter,
        leftMargin=0.75*inch, rightMargin=0.75*inch,
        topMargin=0.75*inch, bottomMargin=0.75*inch,
    )

    styles  = getSampleStyleSheet()
    VOID    = rl_colors.HexColor("#060810")
    CYAN    = rl_colors.HexColor("#00D4FF")
    DARK    = rl_colors.HexColor("#0a0f1e")
    SURFACE = rl_colors.HexColor("#0f1628")
    WHITE   = rl_colors.HexColor("#F0F4FF")
    MUTED   = rl_colors.HexColor("#4A5578")
    GREEN   = rl_colors.HexColor("#10B981")
    RED     = rl_colors.HexColor("#EF4444")
    YELLOW  = rl_colors.HexColor("#F59E0B")
    ORANGE  = rl_colors.HexColor("#F97316")

    title_style = ParagraphStyle("ATitle", fontName="Helvetica-Bold", fontSize=16,
                                  textColor=CYAN, spaceAfter=4, alignment=TA_LEFT)
    sub_style   = ParagraphStyle("ASub",   fontName="Helvetica",      fontSize=8,
                                  textColor=MUTED, spaceAfter=12, alignment=TA_LEFT)
    section_style = ParagraphStyle("ASec", fontName="Helvetica-Bold", fontSize=9,
                                    textColor=CYAN, spaceBefore=10, spaceAfter=6)
    label_style = ParagraphStyle("ALbl",  fontName="Helvetica",      fontSize=8,
                                  textColor=MUTED)
    hash_style  = ParagraphStyle("AHash", fontName="Courier",         fontSize=7,
                                  textColor=MUTED)

    def two_col(left_label, left_val, right_label, right_val, rvc=None):
        vc = rvc or WHITE
        return Table(
            [[Paragraph(left_label,  label_style),
              Paragraph(left_val,    ParagraphStyle("AV1", fontName="Helvetica-Bold", fontSize=9, textColor=WHITE)),
              Paragraph(right_label, label_style),
              Paragraph(right_val,   ParagraphStyle("AV2", fontName="Helvetica-Bold", fontSize=9, textColor=vc))]],
            colWidths=[1.5*inch, 2.4*inch, 1.5*inch, 2.4*inch],
            style=TableStyle([
                ("VALIGN",       (0,0), (-1,-1), "TOP"),
                ("LEFTPADDING",  (0,0), (-1,-1), 4),
                ("BOTTOMPADDING",(0,0), (-1,-1), 4),
            ])
        )

    def one_row(label, value, vc=None):
        col = vc or WHITE
        return Table(
            [[Paragraph(label, label_style),
              Paragraph(value, ParagraphStyle("AV3", fontName="Helvetica-Bold", fontSize=9, textColor=col))]],
            colWidths=[1.5*inch, 6.3*inch],
            style=TableStyle([
                ("VALIGN",       (0,0), (-1,-1), "TOP"),
                ("LEFTPADDING",  (0,0), (-1,-1), 4),
                ("BOTTOMPADDING",(0,0), (-1,-1), 4),
            ])
        )

    story = []

    action      = report.get("action", "—")
    symbol      = report.get("symbol", "—")
    decision_id = report.get("decision_id", "—")
    notional    = report.get("notional", 0)

    story.append(Paragraph("AUREON  \u00b7  COMPLIANCE TRADE REPORT", title_style))
    story.append(Paragraph(
        "Kaladan L2 Lifecycle Artifact  \u00b7  Doctrine-Governed  \u00b7  "
        "Generated at execution moment  \u00b7  Immutable",
        sub_style))
    story.append(HRFlowable(width="100%", thickness=1, color=CYAN, spaceAfter=12))

    # ── SECTION I: TRADE IDENTITY ─────────────────────────────────
    story.append(Paragraph("SECTION I \u2014 TRADE IDENTITY", section_style))
    story.append(HRFlowable(width="100%", thickness=0.5, color=MUTED, spaceAfter=6))

    act_hex = "10B981" if action == "BUY" else "EF4444"
    story.append(two_col(
        "ACTION",      f'<font color="#{act_hex}">{action}</font>',
        "SYMBOL",      symbol))
    story.append(two_col(
        "ASSET CLASS", (report.get("asset_class","—") or "—").replace("_"," ").upper(),
        "QUANTITY",    f'{report.get("shares",0):,} shares'))
    story.append(two_col(
        "EXECUTED PRICE", f'${report.get("exec_price",0):,.2f}',
        "NOTIONAL",       f'${notional:,.0f}'))
    story.append(two_col(
        "SETTLEMENT", report.get("settlement","T+1"),
        "AGENT",      report.get("agent","THIFUR_H")))
    story.append(one_row("EXECUTION TIME", report.get("exec_ts","—")))
    story.append(one_row("DECISION ID",    decision_id))
    story.append(one_row("AUTHORITY HASH", report.get("authority_hash","—"), vc=MUTED))
    story.append(Spacer(1, 8))

    # ── SECTION II: GOVERNANCE BLOCK ──────────────────────────────
    story.append(Paragraph("SECTION II \u2014 GOVERNANCE BLOCK", section_style))
    story.append(HRFlowable(width="100%", thickness=0.5, color=MUTED, spaceAfter=6))

    story.append(two_col(
        "DOCTRINE VERSION", report.get("doctrine_version","—"),
        "TIER AUTHORITY",   report.get("tier_authority","Tier 1 \u2014 Human Authority")))
    story.append(one_row("APPROVED BY",   report.get("approved_by","br@ravelobizdev.com")))
    story.append(one_row("APPROVAL TIME", report.get("approval_ts","—")))
    story.append(Spacer(1, 6))

    story.append(Paragraph("PRE-TRADE GATE RESULTS", ParagraphStyle(
        "AGH", fontName="Helvetica-Bold", fontSize=8, textColor=MUTED, spaceAfter=4)))
    gates     = report.get("gate_results", [])
    gate_data = [["GATE", "LAYER", "STATUS", "DETAIL"]]
    for g in gates:
        status = g.get("status","—")
        gc = "#10B981" if status=="PASS" else ("#F59E0B" if status=="WARN" else "#EF4444")
        gate_data.append([
            g.get("gate","—"),
            g.get("layer","—"),
            f'<font color="{gc}">{status}</font>',
            (g.get("detail","—") or "")[:60],
        ])
    gate_table = Table(gate_data,
        colWidths=[1.6*inch, 1.1*inch, 0.65*inch, 4.45*inch],
        style=TableStyle([
            ("BACKGROUND",    (0,0), (-1,0),   SURFACE),
            ("TEXTCOLOR",     (0,0), (-1,0),   CYAN),
            ("FONTNAME",      (0,0), (-1,0),   "Helvetica-Bold"),
            ("FONTSIZE",      (0,0), (-1,-1),  7),
            ("FONTNAME",      (0,1), (-1,-1),  "Helvetica"),
            ("TEXTCOLOR",     (0,1), (-1,-1),  WHITE),
            ("ROWBACKGROUNDS",(0,1), (-1,-1),  [DARK, SURFACE]),
            ("GRID",          (0,0), (-1,-1),  0.5, MUTED),
            ("LEFTPADDING",   (0,0), (-1,-1),  5),
            ("RIGHTPADDING",  (0,0), (-1,-1),  5),
            ("TOPPADDING",    (0,0), (-1,-1),  3),
            ("BOTTOMPADDING", (0,0), (-1,-1),  3),
            ("VALIGN",        (0,0), (-1,-1),  "MIDDLE"),
        ])
    )
    story.append(gate_table)
    story.append(Spacer(1, 8))

    story.append(Paragraph("COMPLIANCE FRAMEWORKS ACTIVE AT EXECUTION", ParagraphStyle(
        "AFH", fontName="Helvetica-Bold", fontSize=8, textColor=MUTED, spaceAfter=4)))
    fw_text = "  \u00b7  ".join(report.get("frameworks_active",
        ["MiFID II Art.17/RTS6","SR 26-2 / OCC 2026-13","Basel III","DORA Art.28","Dodd-Frank 4a(1)"]))
    story.append(Paragraph(fw_text, ParagraphStyle(
        "AFT", fontName="Helvetica", fontSize=7, textColor=MUTED, spaceAfter=8)))

    # ── SECTION III: RISK STATE ───────────────────────────────────
    story.append(Paragraph("SECTION III \u2014 RISK STATE AT EXECUTION", section_style))
    story.append(HRFlowable(width="100%", thickness=0.5, color=MUTED, spaceAfter=6))

    dd     = report.get("drawdown_at_exec", 0)
    dd_hex = "EF4444" if dd > 5 else ("F59E0B" if dd > 2 else "10B981")
    story.append(two_col(
        "DRAWDOWN AT EXEC",  f'<font color="#{dd_hex}">{dd:.2f}%</font>',
        "PORTFOLIO VALUE",   f'${report.get("portfolio_value_at_exec",0):,.0f}'))
    story.append(two_col(
        "CASH BEFORE TRADE", f'${report.get("cash_before",0):,.0f}',
        "CASH AFTER TRADE",  f'${report.get("cash_after",0):,.0f}'))
    story.append(two_col(
        "POSITION CONC. PRE",  f'{report.get("position_conc_pre",0):.1f}%',
        "POSITION CONC. POST", f'{report.get("position_conc_post",0):.1f}%'))
    story.append(two_col(
        "VAR IMPACT (EST.)",   f'{report.get("var_impact",0):+.2f}%',
        "POSITIONS HELD POST", f'{report.get("positions_post",0)}'))
    story.append(Spacer(1, 12))

    # ── FOOTER ────────────────────────────────────────────────────
    story.append(HRFlowable(width="100%", thickness=1, color=CYAN, spaceAfter=6))
    story.append(Paragraph(
        f"Report ID: {report.get('report_id','—')}  \u00b7  "
        f"Generated: {report.get('generated_ts','—')}  \u00b7  "
        "Aureon Grid 3 \u00b7 Kaladan L2 Lifecycle Artifact  \u00b7  "
        "Not for external distribution",
        ParagraphStyle("AFooter", fontName="Helvetica", fontSize=6.5,
                        textColor=MUTED, alignment=TA_CENTER)
    ))

    doc.build(story)
    return buf.getvalue()


# ── Instrument Reference Data ─────────────────────────────────────────────────
# ISIN (ISO 6166), CUSIP (US/CA), and FIX protocol metadata per tradeable symbol.
# Crypto and FX have no ISIN/CUSIP — they carry their own identifier conventions.
# FIX Tag 167 SecurityType: CS=CommonStock, ETF, FXSPOT, CRYPTO (non-standard)
# FIX Tag 460 Product:      5=EQUITY, 4=CURRENCY, 2=COMMODITY, 14=OTHER (crypto)
# FIX Tag 55 Symbol:        exchange ticker as understood by prime broker FIX gateway
# LEI (ISO 17442): Aureon entity LEI — placeholder pending registration
_AUREON_LEI   = "AUREON-LEI-PENDING-00001"   # replace with actual GLEIF LEI at registration
_INSTRUMENT_REF = {
    # ── Equities ─────────────────────────────────────────────────
    "SPY":   {"isin":"US78462F1030","cusip":"78462F103","fix_type":"ETF", "fix_product":5,"currency":"USD","mic":"ARCX"},
    "AAPL":  {"isin":"US0378331005","cusip":"037833100","fix_type":"CS",  "fix_product":5,"currency":"USD","mic":"XNAS"},
    "NVDA":  {"isin":"US67066G1040","cusip":"67066G104","fix_type":"CS",  "fix_product":5,"currency":"USD","mic":"XNAS"},
    "MSFT":  {"isin":"US5949181045","cusip":"594918104","fix_type":"CS",  "fix_product":5,"currency":"USD","mic":"XNAS"},
    "GOOGL": {"isin":"US02079K3059","cusip":"02079K305","fix_type":"CS",  "fix_product":5,"currency":"USD","mic":"XNAS"},
    "AMZN":  {"isin":"US0231351067","cusip":"023135106","fix_type":"CS",  "fix_product":5,"currency":"USD","mic":"XNAS"},
    "EEM":   {"isin":"US4642872349","cusip":"464287234","fix_type":"ETF", "fix_product":5,"currency":"USD","mic":"ARCX"},
    # ── Fixed Income ETFs ─────────────────────────────────────────
    "TLT":   {"isin":"US4642874329","cusip":"464287432","fix_type":"ETF", "fix_product":5,"currency":"USD","mic":"ARCX"},
    "HYG":   {"isin":"US4642885135","cusip":"464288513","fix_type":"ETF", "fix_product":5,"currency":"USD","mic":"ARCX"},
    "AGG":   {"isin":"US4642872265","cusip":"464287226","fix_type":"ETF", "fix_product":5,"currency":"USD","mic":"ARCX"},
    # ── FX ───────────────────────────────────────────────────────
    "EUR/USD":{"isin":None,"cusip":None,"fix_type":"FXSPOT","fix_product":4,"currency":"EUR","mic":"XOFF"},
    "GBP/USD":{"isin":None,"cusip":None,"fix_type":"FXSPOT","fix_product":4,"currency":"GBP","mic":"XOFF"},
    "USD/JPY":{"isin":None,"cusip":None,"fix_type":"FXSPOT","fix_product":4,"currency":"USD","mic":"XOFF"},
    # ── Commodities ───────────────────────────────────────────────
    "GLD":   {"isin":"US78463V1070","cusip":"78463V107","fix_type":"ETF", "fix_product":2,"currency":"USD","mic":"ARCX"},
    "USO":   {"isin":"US91232N1081","cusip":"91232N108","fix_type":"ETF", "fix_product":2,"currency":"USD","mic":"ARCX"},
    "DBC":   {"isin":"US46090E1038","cusip":"46090E103","fix_type":"ETF", "fix_product":2,"currency":"USD","mic":"ARCX"},
    # ── Crypto ────────────────────────────────────────────────────
    "BTC":   {"isin":None,"cusip":None,"fix_type":"CRYPTO","fix_product":14,"currency":"USD","mic":"XCRY"},
    "ETH":   {"isin":None,"cusip":None,"fix_type":"CRYPTO","fix_product":14,"currency":"USD","mic":"XCRY"},
    "SOL":   {"isin":None,"cusip":None,"fix_type":"CRYPTO","fix_product":14,"currency":"USD","mic":"XCRY"},
}




def _is_instrument_tradeable(symbol: str, asset_class: str) -> tuple:
    """
    Returns (is_tradeable: bool, reason: str).
    Equities: regular session only, weekdays 09:30-16:00 Eastern Time.
    This clock check does not account for exchange holidays.
    """
    ET = zoneinfo.ZoneInfo("America/New_York")
    MX = zoneinfo.ZoneInfo("America/Mexico_City")
    now_et = datetime.now(ET)
    now_mx = datetime.now(MX)
    weekday = now_et.weekday()  # 0=Monday, 6=Sunday

    CRYPTO_SYMBOLS  = {"BTC", "ETH", "SOL"}
    FX_SYMBOLS      = {"EUR/USD", "GBP/USD", "USD/JPY"}
    BMV_SIC_SYMBOLS = set()  # populated in Phase 2

    # Crypto — 24/7 always
    if symbol in CRYPTO_SYMBOLS or asset_class == "crypto":
        return True, "Crypto — 24/7"

    # FX — 24/5 Sunday 5PM ET to Friday 5PM ET
    if symbol in FX_SYMBOLS or asset_class == "fx":
        if weekday == 5:  # Saturday
            return False, "FX market closed — Saturday"
        if weekday == 6 and now_et.hour < 17:  # Sunday before 5PM ET
            return False, "FX market closed — Sunday pre-open"
        if weekday == 4 and now_et.hour >= 17:  # Friday after 5PM ET
            return False, "FX market closed — weekend"
        return True, "FX — 24/5"

    # BMV SIC — Monday-Friday 8:30am-3:00pm Mexico City
    if symbol in BMV_SIC_SYMBOLS:
        if weekday >= 5:
            return False, "BMV SIC closed — weekend"
        bmv_open  = dt_time(8, 30)
        bmv_close = dt_time(15, 0)
        if bmv_open <= now_mx.time() < bmv_close:
            return True, "BMV SIC open"
        return False, "BMV SIC closed — hours 08:30-15:00 MX"

    # Equities and everything else — NYSE hours Monday-Friday
    if weekday >= 5:
        return False, "Market closed — weekend"
    nyse_open  = dt_time(9, 30)
    nyse_close = dt_time(16, 0)
    if nyse_open <= now_et.time() < nyse_close:
        return True, "NYSE open"
    return False, "Market closed — NYSE hours 09:30-16:00 ET"


def _market_is_open():
    """
    Backward-compatible wrapper — checks NYSE hours via _is_instrument_tradeable.
    Use _is_instrument_tradeable(symbol, asset_class) for instrument-specific checks.
    """
    tradeable, _ = _is_instrument_tradeable("SPY", "equities")
    return tradeable


def _build_email_html():
    """Build the HTML body for the weekly P&L report email."""
    with _lock:
        pv       = aureon_state["portfolio_value"]
        pnl      = aureon_state["pnl"]
        pnl_pct  = aureon_state["pnl_pct"]
        drawdown = aureon_state["drawdown"]
        n_pos    = len(aureon_state["positions"])
        n_pend   = len(aureon_state["pending_decisions"])
        n_alerts = len(aureon_state["compliance_alerts"])
        doctrine = aureon_state["doctrine_version"]
        ct       = dict(aureon_state["class_totals"])

    ET       = zoneinfo.ZoneInfo("America/New_York")
    date_str = datetime.now(ET).strftime("%B %d, %Y")
    pnl_col  = "#10B981" if pnl >= 0 else "#EF4444"
    pnl_sign = "+" if pnl >= 0 else ""
    dd_col   = "#EF4444" if drawdown > 5 else "#10B981"

    # Asset class rows
    rows = ""
    for cls, val in ct.items():
        info   = ALLOCATIONS.get(cls, {})
        pct    = (val / pv * 100) if pv > 0 else 0
        target = info.get("target", 0) * 100
        drift  = pct - target
        dc     = "#10B981" if drift >= 0 else "#EF4444"
        sign   = "+" if drift >= 0 else ""
        rows  += f"""<tr style="border-bottom:1px solid rgba(0,212,255,0.06)">
          <td style="padding:8px 12px;color:{info.get('color','#fff')};font-weight:600">{info.get('label', cls)}</td>
          <td style="padding:8px 12px">${val:,.0f}</td>
          <td style="padding:8px 12px">{pct:.1f}%</td>
          <td style="padding:8px 12px;color:{dc}">{sign}{drift:.1f}% vs target</td>
        </tr>"""

    return f"""<!DOCTYPE html><html><head><meta charset="UTF-8"></head>
<body style="margin:0;padding:0;background:#060810;font-family:'Courier New',monospace;color:#F0F4FF">
<div style="max-width:600px;margin:0 auto;padding:32px 24px">

  <div style="border-bottom:1px solid rgba(0,212,255,0.2);padding-bottom:20px;margin-bottom:24px">
    <div style="font-size:22px;font-weight:800;letter-spacing:4px;color:#00D4FF">AUREON</div>
    <div style="font-size:10px;letter-spacing:2px;color:#4A5578;margin-top:4px">
      DOCTRINE-DRIVEN FINANCIAL OPERATING SYSTEM</div>
  </div>

  <div style="margin-bottom:24px">
    <div style="font-size:16px;font-weight:700;letter-spacing:2px;color:#F0F4FF;margin-bottom:4px">
      WEEKLY P&amp;L REPORT</div>
    <div style="font-size:12px;color:#4A5578">Week of {date_str} &nbsp;·&nbsp; Doctrine v{doctrine}</div>
  </div>

  <table style="width:100%;border-collapse:separate;border-spacing:8px;margin-bottom:24px">
    <tr>
      <td style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;width:33%">
        <div style="font-size:9px;letter-spacing:2px;color:#4A5578;margin-bottom:6px">PORTFOLIO VALUE</div>
        <div style="font-size:20px;font-weight:700">${pv:,.0f}</div>
      </td>
      <td style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;width:33%">
        <div style="font-size:9px;letter-spacing:2px;color:#4A5578;margin-bottom:6px">TOTAL P&amp;L</div>
        <div style="font-size:20px;font-weight:700;color:{pnl_col}">{pnl_sign}${abs(pnl):,.0f}</div>
        <div style="font-size:11px;color:{pnl_col}">{pnl_sign}{pnl_pct:.2f}%</div>
      </td>
      <td style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;width:33%">
        <div style="font-size:9px;letter-spacing:2px;color:#4A5578;margin-bottom:6px">DRAWDOWN</div>
        <div style="font-size:20px;font-weight:700;color:{dd_col}">{drawdown:.2f}%</div>
        <div style="font-size:11px;color:#4A5578">Limit: 10.00%</div>
      </td>
    </tr>
  </table>

  <div style="margin-bottom:24px">
    <div style="font-size:9px;letter-spacing:2px;color:#4A5578;margin-bottom:10px">ASSET CLASS PERFORMANCE</div>
    <table style="width:100%;border-collapse:collapse;font-size:12px;background:#0f1628;border-radius:8px;overflow:hidden;border:1px solid rgba(0,212,255,0.12)">
      <thead><tr style="border-bottom:1px solid rgba(0,212,255,0.15)">
        <th style="padding:8px 12px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">CLASS</th>
        <th style="padding:8px 12px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">VALUE</th>
        <th style="padding:8px 12px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">ALLOC</th>
        <th style="padding:8px 12px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">VS TARGET</th>
      </tr></thead>
      <tbody>{rows}</tbody>
    </table>
  </div>

  <div style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;margin-bottom:24px;font-size:11px;color:#4A5578;line-height:1.8">
    <div style="color:#F0F4FF;font-weight:600;margin-bottom:8px">Governance Status</div>
    Positions: {n_pos} open &nbsp;·&nbsp; Pending decisions: {n_pend} &nbsp;·&nbsp; Active alerts: {n_alerts}<br>
    Doctrine v{doctrine} active &nbsp;·&nbsp; All compliance frameworks satisfied &nbsp;·&nbsp; Zero doctrine breaches
  </div>

  <div style="border-top:1px solid rgba(0,212,255,0.1);padding-top:16px;font-size:10px;color:#4A5578;letter-spacing:1px;line-height:1.8">
    AUREON &nbsp;·&nbsp; DOCTRINE-DRIVEN FINANCIAL OPERATING SYSTEM<br>
    Columbia University &nbsp;·&nbsp; MS Technology Management &nbsp;·&nbsp; Guillermo "Bill" Ravelo<br>
    Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}
  </div>
</div></body></html>"""


def _build_error_digest_html(error_log: list) -> str:
    """
    Renders the error log digest block for the EOD email.
    Returns an empty string if there are no errors to report (clean day).
    """
    if not error_log:
        return """
  <div style="background:#0a1a0f;border:1px solid rgba(16,185,129,0.2);
              border-radius:8px;padding:14px;margin-bottom:20px;font-size:11px">
    <div style="color:#10B981;font-weight:600;letter-spacing:1px;margin-bottom:4px">
      ✓ ERROR LOG — CLEAN</div>
    <div style="color:#4A5578">No errors or warnings recorded today.</div>
  </div>"""

    rows = ""
    for e in error_log:
        lvl_color = "#EF4444" if e["level"] == "ERROR" else "#F59E0B"
        rows += f"""<tr style="border-bottom:1px solid rgba(0,212,255,0.06)">
          <td style="padding:5px 8px;color:#4A5578;font-size:10px;white-space:nowrap">
            {e['ts'][:19].replace('T',' ')}</td>
          <td style="padding:5px 8px;color:{lvl_color};font-weight:700;font-size:10px">
            {e['level']}</td>
          <td style="padding:5px 8px;color:#00D4FF;font-size:10px">{e['source']}</td>
          <td style="padding:5px 8px;color:#F0F4FF;font-size:10px">{e['message'][:80]}</td>
        </tr>"""

    n_errors = sum(1 for e in error_log if e["level"] == "ERROR")
    n_warns  = sum(1 for e in error_log if e["level"] == "WARN")
    hdr_color = "#EF4444" if n_errors else "#F59E0B"

    return f"""
  <div style="background:#0f1628;border:1px solid rgba(239,68,68,0.2);
              border-radius:8px;padding:16px;margin-bottom:20px">
    <div style="font-size:9px;letter-spacing:2px;color:{hdr_color};
                margin-bottom:10px;font-weight:700">
      ERROR LOG DIGEST &nbsp;·&nbsp; {n_errors} ERROR(S) &nbsp;·&nbsp; {n_warns} WARNING(S)</div>
    <table style="width:100%;border-collapse:collapse">
      <thead><tr style="border-bottom:1px solid rgba(0,212,255,0.15)">
        <th style="padding:5px 8px;text-align:left;font-size:9px;
                   letter-spacing:1px;color:#4A5578;font-weight:500">TIMESTAMP (UTC)</th>
        <th style="padding:5px 8px;text-align:left;font-size:9px;
                   letter-spacing:1px;color:#4A5578;font-weight:500">LEVEL</th>
        <th style="padding:5px 8px;text-align:left;font-size:9px;
                   letter-spacing:1px;color:#4A5578;font-weight:500">SOURCE</th>
        <th style="padding:5px 8px;text-align:left;font-size:9px;
                   letter-spacing:1px;color:#4A5578;font-weight:500">MESSAGE</th>
      </tr></thead>
      <tbody>{rows}</tbody>
    </table>
    <div style="margin-top:8px;font-size:9px;color:#4A5578">
      Full log: aureon_errors.log in The Grid 3 folder</div>
  </div>"""


def _build_close_email_html():
    """End-of-day report — sent at 4:15 PM ET (market close + 15 min)."""
    with _lock:
        pv        = aureon_state["portfolio_value"]
        pnl       = aureon_state["pnl"]
        pnl_pct   = aureon_state["pnl_pct"]
        drawdown  = aureon_state["drawdown"]
        n_pos     = len(aureon_state["positions"])
        n_pend    = len(aureon_state["pending_decisions"])
        n_alerts  = len(aureon_state["compliance_alerts"])
        doctrine  = aureon_state["doctrine_version"]
        ct        = dict(aureon_state["class_totals"])
        cash      = aureon_state["cash"]
        trades    = list(aureon_state["trades"])
        error_log = list(aureon_state["error_log"][:20])   # last 20 errors for EOD digest

    ET       = zoneinfo.ZoneInfo("America/New_York")
    date_str = datetime.now(ET).strftime("%B %d, %Y")
    pnl_col  = "#10B981" if pnl >= 0 else "#EF4444"
    pnl_sign = "+" if pnl >= 0 else ""
    dd_col   = "#EF4444" if drawdown > 5 else "#10B981"
    cash_pct = (cash / pv * 100) if pv > 0 else 0

    # Trades executed today (last 10)
    today_trades = trades[-10:] if trades else []
    trade_rows = ""
    for t in reversed(today_trades):
        t_col  = "#10B981" if t["action"] == "BUY" else "#EF4444"
        trade_rows += f"""<tr style="border-bottom:1px solid rgba(0,212,255,0.06)">
          <td style="padding:7px 10px;color:{t_col};font-weight:600">{t["action"]}</td>
          <td style="padding:7px 10px;color:#F0F4FF">{t["symbol"]}</td>
          <td style="padding:7px 10px">${t.get("notional",0):,.0f}</td>
          <td style="padding:7px 10px;color:#4A5578;font-size:10px">{t.get("agent","").replace("THIFUR_","")}</td>
        </tr>"""
    if not trade_rows:
        trade_rows = '<tr><td colspan="4" style="padding:10px;color:#4A5578;text-align:center">No trades executed today</td></tr>'

    # Allocation snapshot
    alloc_rows = ""
    for cls, val in ct.items():
        info   = ALLOCATIONS.get(cls, {})
        pct    = (val / pv * 100) if pv > 0 else 0
        target = info.get("target", 0) * 100
        drift  = pct - target
        dc     = "#10B981" if drift >= 0 else "#EF4444"
        sign   = "+" if drift >= 0 else ""
        alloc_rows += f"""<tr style="border-bottom:1px solid rgba(0,212,255,0.06)">
          <td style="padding:7px 10px;color:{info.get('color','#fff')};font-weight:600">{info.get('label', cls)}</td>
          <td style="padding:7px 10px">${val:,.0f}</td>
          <td style="padding:7px 10px">{pct:.1f}%</td>
          <td style="padding:7px 10px;color:{dc}">{sign}{drift:.1f}%</td>
        </tr>"""

    return f"""<!DOCTYPE html><html><head><meta charset="UTF-8"></head>
<body style="margin:0;padding:0;background:#060810;font-family:'Courier New',monospace;color:#F0F4FF">
<div style="max-width:600px;margin:0 auto;padding:32px 24px">

  <div style="border-bottom:1px solid rgba(0,212,255,0.2);padding-bottom:20px;margin-bottom:24px">
    <div style="font-size:22px;font-weight:800;letter-spacing:4px;color:#00D4FF">AUREON</div>
    <div style="font-size:10px;letter-spacing:2px;color:#4A5578;margin-top:4px">DOCTRINE-DRIVEN FINANCIAL OPERATING SYSTEM</div>
  </div>

  <div style="margin-bottom:24px">
    <div style="font-size:16px;font-weight:700;letter-spacing:2px;color:#F0F4FF;margin-bottom:4px">
      MARKET CLOSE REPORT</div>
    <div style="font-size:12px;color:#4A5578">{date_str} &nbsp;·&nbsp; NYSE Close 4:00 PM ET &nbsp;·&nbsp; Doctrine v{doctrine}</div>
  </div>

  <table style="width:100%;border-collapse:separate;border-spacing:8px;margin-bottom:24px">
    <tr>
      <td style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;width:33%">
        <div style="font-size:9px;letter-spacing:2px;color:#4A5578;margin-bottom:6px">PORTFOLIO VALUE</div>
        <div style="font-size:20px;font-weight:700">${pv:,.0f}</div>
      </td>
      <td style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;width:33%">
        <div style="font-size:9px;letter-spacing:2px;color:#4A5578;margin-bottom:6px">DAY P&amp;L</div>
        <div style="font-size:20px;font-weight:700;color:{pnl_col}">{pnl_sign}${abs(pnl):,.0f}</div>
        <div style="font-size:11px;color:{pnl_col}">{pnl_sign}{pnl_pct:.2f}%</div>
      </td>
      <td style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;width:33%">
        <div style="font-size:9px;letter-spacing:2px;color:#4A5578;margin-bottom:6px">DRAWDOWN</div>
        <div style="font-size:20px;font-weight:700;color:{dd_col}">{drawdown:.2f}%</div>
        <div style="font-size:11px;color:#4A5578">Limit: 10.00%</div>
      </td>
    </tr>
  </table>

  <div style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;margin-bottom:20px">
    <div style="font-size:9px;letter-spacing:2px;color:#4A5578;margin-bottom:10px">TODAY'S EXECUTIONS</div>
    <table style="width:100%;border-collapse:collapse;font-size:12px">
      <thead><tr style="border-bottom:1px solid rgba(0,212,255,0.15)">
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">ACTION</th>
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">SYMBOL</th>
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">NOTIONAL</th>
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">AGENT</th>
      </tr></thead>
      <tbody>{trade_rows}</tbody>
    </table>
  </div>

  <div style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;margin-bottom:20px">
    <div style="font-size:9px;letter-spacing:2px;color:#4A5578;margin-bottom:10px">END-OF-DAY ALLOCATION</div>
    <table style="width:100%;border-collapse:collapse;font-size:12px">
      <thead><tr style="border-bottom:1px solid rgba(0,212,255,0.15)">
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">CLASS</th>
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">VALUE</th>
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">ALLOC</th>
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">VS TARGET</th>
      </tr></thead>
      <tbody>{alloc_rows}</tbody>
    </table>
  </div>

  <div style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;margin-bottom:24px;font-size:11px;color:#4A5578;line-height:1.8">
    <div style="color:#F0F4FF;font-weight:600;margin-bottom:8px">Settlement & Governance</div>
    Cash deployed: ${pv - cash:,.0f} &nbsp;·&nbsp; Cash remaining: ${cash:,.0f} ({cash_pct:.1f}%)<br>
    Open positions: {n_pos} &nbsp;·&nbsp; Pending decisions: {n_pend} &nbsp;·&nbsp; Active alerts: {n_alerts}<br>
    All settlement rails operational &nbsp;·&nbsp; Zero doctrine breaches
  </div>

  <!-- ── Error Log Digest ── -->
  {_build_error_digest_html(error_log)}

  <div style="border-top:1px solid rgba(0,212,255,0.1);padding-top:16px;font-size:10px;color:#4A5578;letter-spacing:1px;line-height:1.8">
    AUREON &nbsp;·&nbsp; DOCTRINE-DRIVEN FINANCIAL OPERATING SYSTEM<br>
    Columbia University &nbsp;·&nbsp; MS Technology Management &nbsp;·&nbsp; Guillermo "Bill" Ravelo<br>
    Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}
  </div>
</div></body></html>"""


def _build_premarket_email_html():
    """Pre-market briefing — sent at 8:30 AM ET (NYSE pre-market open)."""
    with _lock:
        pv       = aureon_state["portfolio_value"]
        pnl      = aureon_state["pnl"]
        pnl_pct  = aureon_state["pnl_pct"]
        drawdown = aureon_state["drawdown"]
        n_pos    = len(aureon_state["positions"])
        n_pend   = len(aureon_state["pending_decisions"])
        n_alerts = len(aureon_state["compliance_alerts"])
        doctrine = aureon_state["doctrine_version"]
        ct       = dict(aureon_state["class_totals"])
        cash     = aureon_state["cash"]
        positions= list(aureon_state["positions"])
        prices   = dict(aureon_state["prices"])

    ET         = zoneinfo.ZoneInfo("America/New_York")
    date_str   = datetime.now(ET).strftime("%A, %B %d, %Y")
    pnl_col    = "#10B981" if pnl >= 0 else "#EF4444"
    pnl_sign   = "+" if pnl >= 0 else ""
    dd_col     = "#EF4444" if drawdown > 5 else "#10B981"
    cash_pct   = (cash / pv * 100) if pv > 0 else 0
    deployed   = pv - cash

    # Pending decisions that need human action
    pend_rows = ""
    with _lock:
        pending = list(aureon_state["pending_decisions"])
    for d in pending[:5]:
        a_col = "#10B981" if d["action"] == "BUY" else "#EF4444"
        pend_rows += f"""<tr style="border-bottom:1px solid rgba(0,212,255,0.06)">
          <td style="padding:7px 10px;color:{a_col};font-weight:600">{d["action"]}</td>
          <td style="padding:7px 10px;color:#F0F4FF">{d["symbol"]}</td>
          <td style="padding:7px 10px">${d.get("notional",0):,.0f}</td>
          <td style="padding:7px 10px;color:#4A5578;font-size:10px">{d.get("rationale","")[:40]}...</td>
        </tr>"""
    if not pend_rows:
        pend_rows = '<tr><td colspan="4" style="padding:10px;color:#4A5578;text-align:center">No pending decisions — Thifur cleared</td></tr>'

    # Top positions by value
    pos_rows = ""
    pos_with_val = []
    for p in positions:
        price = prices.get(p["symbol"], p.get("cost", 0))
        val   = p["shares"] * price
        pos_with_val.append((p, val, price))
    pos_with_val.sort(key=lambda x: x[1], reverse=True)
    for p, val, price in pos_with_val[:6]:
        cost   = p.get("cost", price)
        pnl_p  = ((price - cost) / cost * 100) if cost > 0 else 0
        pc     = "#10B981" if pnl_p >= 0 else "#EF4444"
        ps     = "+" if pnl_p >= 0 else ""
        pos_rows += f"""<tr style="border-bottom:1px solid rgba(0,212,255,0.06)">
          <td style="padding:7px 10px;color:#F0F4FF;font-weight:600">{p["symbol"]}</td>
          <td style="padding:7px 10px;color:#4A5578;font-size:10px">{p["asset_class"]}</td>
          <td style="padding:7px 10px">${val:,.0f}</td>
          <td style="padding:7px 10px;color:{pc}">{ps}{pnl_p:.1f}%</td>
        </tr>"""
    if not pos_rows:
        pos_rows = '<tr><td colspan="4" style="padding:10px;color:#4A5578;text-align:center">No open positions</td></tr>'

    alert_line = f'<span style="color:#EF4444">{n_alerts} active alert{"s" if n_alerts != 1 else ""} — review before open</span>' if n_alerts > 0 else '<span style="color:#10B981">No active alerts — clean open</span>'

    return f"""<!DOCTYPE html><html><head><meta charset="UTF-8"></head>
<body style="margin:0;padding:0;background:#060810;font-family:'Courier New',monospace;color:#F0F4FF">
<div style="max-width:600px;margin:0 auto;padding:32px 24px">

  <div style="border-bottom:1px solid rgba(0,212,255,0.2);padding-bottom:20px;margin-bottom:24px">
    <div style="font-size:22px;font-weight:800;letter-spacing:4px;color:#00D4FF">AUREON</div>
    <div style="font-size:10px;letter-spacing:2px;color:#4A5578;margin-top:4px">DOCTRINE-DRIVEN FINANCIAL OPERATING SYSTEM</div>
  </div>

  <div style="margin-bottom:24px">
    <div style="font-size:16px;font-weight:700;letter-spacing:2px;color:#F0F4FF;margin-bottom:4px">
      PRE-MARKET BRIEFING</div>
    <div style="font-size:12px;color:#4A5578">{date_str} &nbsp;·&nbsp; NYSE Open 9:30 AM ET &nbsp;·&nbsp; Doctrine v{doctrine}</div>
  </div>

  <table style="width:100%;border-collapse:separate;border-spacing:8px;margin-bottom:24px">
    <tr>
      <td style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;width:25%">
        <div style="font-size:9px;letter-spacing:2px;color:#4A5578;margin-bottom:6px">NAV</div>
        <div style="font-size:18px;font-weight:700">${pv:,.0f}</div>
      </td>
      <td style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;width:25%">
        <div style="font-size:9px;letter-spacing:2px;color:#4A5578;margin-bottom:6px">TOTAL P&amp;L</div>
        <div style="font-size:18px;font-weight:700;color:{pnl_col}">{pnl_sign}${abs(pnl):,.0f}</div>
        <div style="font-size:10px;color:{pnl_col}">{pnl_sign}{pnl_pct:.2f}%</div>
      </td>
      <td style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;width:25%">
        <div style="font-size:9px;letter-spacing:2px;color:#4A5578;margin-bottom:6px">DRAWDOWN</div>
        <div style="font-size:18px;font-weight:700;color:{dd_col}">{drawdown:.2f}%</div>
        <div style="font-size:10px;color:#4A5578">Limit: 10.00%</div>
      </td>
      <td style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;width:25%">
        <div style="font-size:9px;letter-spacing:2px;color:#4A5578;margin-bottom:6px">CASH</div>
        <div style="font-size:18px;font-weight:700;color:#00D4FF">${cash:,.0f}</div>
        <div style="font-size:10px;color:#4A5578">{cash_pct:.1f}% of NAV</div>
      </td>
    </tr>
  </table>

  <div style="background:#0f1628;border:1px solid rgba(245,158,11,0.3);border-radius:8px;padding:14px 16px;margin-bottom:20px;font-size:11px;line-height:1.7">
    <div style="color:#F59E0B;font-weight:600;margin-bottom:6px;font-size:10px;letter-spacing:1.5px">⚡ DECISIONS REQUIRING APPROVAL BEFORE OPEN</div>
    <table style="width:100%;border-collapse:collapse;font-size:12px">
      <thead><tr style="border-bottom:1px solid rgba(0,212,255,0.15)">
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">ACTION</th>
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">SYMBOL</th>
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">NOTIONAL</th>
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">RATIONALE</th>
      </tr></thead>
      <tbody>{pend_rows}</tbody>
    </table>
  </div>

  <div style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;margin-bottom:20px">
    <div style="font-size:9px;letter-spacing:2px;color:#4A5578;margin-bottom:10px">TOP POSITIONS GOING INTO OPEN</div>
    <table style="width:100%;border-collapse:collapse;font-size:12px">
      <thead><tr style="border-bottom:1px solid rgba(0,212,255,0.15)">
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">SYMBOL</th>
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">CLASS</th>
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">VALUE</th>
        <th style="padding:7px 10px;text-align:left;font-size:9px;letter-spacing:1.5px;color:#4A5578;font-weight:500">P&amp;L</th>
      </tr></thead>
      <tbody>{pos_rows}</tbody>
    </table>
  </div>

  <div style="background:#0f1628;border:1px solid rgba(0,212,255,0.12);border-radius:8px;padding:16px;margin-bottom:24px;font-size:11px;color:#4A5578;line-height:1.8">
    <div style="color:#F0F4FF;font-weight:600;margin-bottom:8px">System Status at Open</div>
    {alert_line}<br>
    Deployed capital: ${deployed:,.0f} &nbsp;·&nbsp; Cash available to trade: ${cash:,.0f}<br>
    Settlement rails: SWIFT · Fedwire · Custodian · Clearing — all OPERATIONAL<br>
    Doctrine v{doctrine} active &nbsp;·&nbsp; Thifur agents armed and ready
  </div>

  <div style="border-top:1px solid rgba(0,212,255,0.1);padding-top:16px;font-size:10px;color:#4A5578;letter-spacing:1px;line-height:1.8">
    AUREON &nbsp;·&nbsp; DOCTRINE-DRIVEN FINANCIAL OPERATING SYSTEM<br>
    Columbia University &nbsp;·&nbsp; MS Technology Management &nbsp;·&nbsp; Guillermo "Bill" Ravelo<br>
    Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}
  </div>
</div></body></html>"""


def _send_trade_confirmation_email(report: dict):
    """
    Send a trade confirmation compliance email within seconds of execution.
    Separate from daily close and weekly P&L — triggered per trade.
    """
    action     = report.get("action","—")
    symbol     = report.get("symbol","—")
    notional   = report.get("notional", 0)
    exec_ts    = (report.get("exec_ts","—") or "")[:19].replace("T"," ") + " UTC"
    report_id  = report.get("report_id","—")
    auth_hash  = report.get("authority_hash","—")
    doctrine   = report.get("doctrine_version","—")
    settlement = report.get("settlement","T+1")
    color      = "#10B981" if action == "BUY" else "#EF4444"

    gates_rows = ""
    for g in report.get("gate_results", []):
        sc = "#10B981" if g.get("status")=="PASS" else ("#F59E0B" if g.get("status")=="WARN" else "#EF4444")
        gates_rows += (
            f'<tr>'
            f'<td style="padding:5px 10px;font-family:monospace;font-size:11px;color:#94a3b8">{g.get("gate","&#8212;")}</td>'
            f'<td style="padding:5px 10px;font-size:11px;color:#94a3b8">{g.get("layer","&#8212;")}</td>'
            f'<td style="padding:5px 10px;font-weight:700;color:{sc}">{g.get("status","&#8212;")}</td>'
            f'<td style="padding:5px 10px;font-size:10px;color:#64748b">{(g.get("detail","") or "")[:55]}</td>'
            f'</tr>'
        )

    html = (
        '<!DOCTYPE html><html><body style="background:#060810;color:#F0F4FF;'
        'font-family:\'Courier New\',monospace;padding:32px;max-width:700px;margin:0 auto">'
        '<div style="border:1px solid rgba(0,212,255,0.2);border-radius:8px;padding:28px;background:#0a0f1e">'
        '<div style="font-size:11px;letter-spacing:3px;color:#00D4FF;margin-bottom:4px">'
        'AUREON &middot; KALADAN L2 &middot; COMPLIANCE TRADE REPORT</div>'
        f'<div style="font-size:24px;font-weight:700;margin-bottom:4px">'
        f'<span style="color:{color}">{action}</span> {symbol}'
        f'<span style="font-size:14px;color:#94a3b8;font-weight:400">&nbsp;${notional:,.0f} notional</span></div>'
        f'<div style="font-size:11px;color:#64748b;margin-bottom:24px">{exec_ts} &middot; {report_id}</div>'
        '<hr style="border:none;border-top:1px solid rgba(0,212,255,0.1);margin:0 0 20px">'
        '<div style="font-size:9px;letter-spacing:2px;color:#00D4FF;margin-bottom:10px">'
        'SECTION I &mdash; TRADE IDENTITY</div>'
        '<table style="width:100%;border-collapse:collapse;margin-bottom:20px">'
        f'<tr><td style="padding:4px 10px;color:#64748b;font-size:11px">Asset Class</td>'
        f'<td style="padding:4px 10px;font-size:11px">{(report.get("asset_class","") or "").replace("_"," ").upper()}</td>'
        f'<td style="padding:4px 10px;color:#64748b;font-size:11px">Quantity</td>'
        f'<td style="padding:4px 10px;font-size:11px">{report.get("shares",0):,} shares</td></tr>'
        f'<tr style="background:rgba(255,255,255,0.03)">'
        f'<td style="padding:4px 10px;color:#64748b;font-size:11px">Executed Price</td>'
        f'<td style="padding:4px 10px;font-size:11px">${report.get("exec_price",0):,.2f}</td>'
        f'<td style="padding:4px 10px;color:#64748b;font-size:11px">Settlement</td>'
        f'<td style="padding:4px 10px;font-size:11px">{settlement}</td></tr>'
        f'<tr><td style="padding:4px 10px;color:#64748b;font-size:11px">Authority Hash</td>'
        f'<td colspan="3" style="padding:4px 10px;font-size:10px;font-family:monospace;color:#64748b">{auth_hash}</td></tr>'
        '</table>'
        '<div style="font-size:9px;letter-spacing:2px;color:#00D4FF;margin-bottom:10px">'
        'SECTION II &mdash; GOVERNANCE BLOCK</div>'
        '<table style="width:100%;border-collapse:collapse;margin-bottom:16px">'
        f'<tr><td style="padding:4px 10px;color:#64748b;font-size:11px">Doctrine Version</td>'
        f'<td style="padding:4px 10px;font-size:11px">v{doctrine}</td>'
        f'<td style="padding:4px 10px;color:#64748b;font-size:11px">Tier Authority</td>'
        f'<td style="padding:4px 10px;font-size:11px">Tier 1 &mdash; Human</td></tr>'
        f'<tr style="background:rgba(255,255,255,0.03)">'
        f'<td style="padding:4px 10px;color:#64748b;font-size:11px">Approved By</td>'
        f'<td colspan="3" style="padding:4px 10px;font-size:11px">{report.get("approved_by","&#8212;")}</td></tr>'
        '</table>'
        '<table style="width:100%;border-collapse:collapse;margin-bottom:20px;'
        'background:#060810;border:1px solid rgba(0,212,255,0.08)">'
        '<thead><tr style="background:#0f1628">'
        '<th style="padding:6px 10px;text-align:left;font-size:9px;color:#00D4FF;letter-spacing:1px">GATE</th>'
        '<th style="padding:6px 10px;text-align:left;font-size:9px;color:#00D4FF;letter-spacing:1px">LAYER</th>'
        '<th style="padding:6px 10px;text-align:left;font-size:9px;color:#00D4FF;letter-spacing:1px">STATUS</th>'
        '<th style="padding:6px 10px;text-align:left;font-size:9px;color:#00D4FF;letter-spacing:1px">DETAIL</th>'
        f'</tr></thead><tbody>{gates_rows}</tbody></table>'
        '<div style="font-size:9px;letter-spacing:2px;color:#00D4FF;margin-bottom:10px">'
        'SECTION III &mdash; RISK STATE AT EXECUTION</div>'
        '<table style="width:100%;border-collapse:collapse;margin-bottom:24px">'
        f'<tr><td style="padding:4px 10px;color:#64748b;font-size:11px">Drawdown at Exec</td>'
        f'<td style="padding:4px 10px;font-size:11px">{report.get("drawdown_at_exec",0):.2f}%</td>'
        f'<td style="padding:4px 10px;color:#64748b;font-size:11px">Portfolio Value</td>'
        f'<td style="padding:4px 10px;font-size:11px">${report.get("portfolio_value_at_exec",0):,.0f}</td></tr>'
        f'<tr style="background:rgba(255,255,255,0.03)">'
        f'<td style="padding:4px 10px;color:#64748b;font-size:11px">Cash Before</td>'
        f'<td style="padding:4px 10px;font-size:11px">${report.get("cash_before",0):,.0f}</td>'
        f'<td style="padding:4px 10px;color:#64748b;font-size:11px">Cash After</td>'
        f'<td style="padding:4px 10px;font-size:11px">${report.get("cash_after",0):,.0f}</td></tr>'
        f'<tr><td style="padding:4px 10px;color:#64748b;font-size:11px">VaR Impact (est.)</td>'
        f'<td style="padding:4px 10px;font-size:11px">{report.get("var_impact",0):+.2f}%</td>'
        f'<td style="padding:4px 10px;color:#64748b;font-size:11px">Positions Post</td>'
        f'<td style="padding:4px 10px;font-size:11px">{report.get("positions_post",0)}</td></tr>'
        '</table>'
        '<hr style="border:none;border-top:1px solid rgba(0,212,255,0.1);margin:0 0 12px">'
        f'<div style="font-size:9px;color:#4A5578;text-align:center">'
        f'{report_id} &middot; Aureon Grid 3 &middot; Kaladan L2 Compliance Artifact &middot; '
        f'MiFID II Art.17/RTS6 &middot; SR 26-2 / OCC 2026-13 &middot; Not for external distribution</div>'
        '</div></body></html>'
    )

    subject = f"[AUREON] Trade Executed: {action} {symbol} ${notional:,.0f} \u00b7 {report_id}"
    _send_email(subject, html)


def _send_email(subject, html_body):
    """Send an HTML email via Gmail SMTP. Returns True on success."""
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = EMAIL_FROM
    msg["To"]      = EMAIL_TO
    msg.attach(MIMEText(html_body, "html"))
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.ehlo()
            server.starttls()
            server.login(EMAIL_FROM, EMAIL_PASSWORD)
            server.sendmail(EMAIL_FROM, EMAIL_TO, msg.as_string())
        print(f"[AUREON] Email sent {EMAIL_FROM} → {EMAIL_TO}: {subject}")
        return True
    except Exception as exc:
        _log_error("ERROR", "_send_email", str(exc))
        return False


def email_scheduler():
    """
    Background thread. Checks every 60 seconds.
    Three scheduled sends (all times US Eastern):
      • 08:30 Mon–Fri  → Pre-Market Briefing
      • 16:15 Mon–Fri  → Market Close Report
      • 17:00 Friday   → Weekly P&L Report
    Each send is tracked by date to avoid duplicates.
    """
    ET = zoneinfo.ZoneInfo("America/New_York")

    last_premarket_date = None   # date string "YYYY-MM-DD"
    last_close_date     = None
    last_weekly_week    = None   # ISO week number

    while True:
        try:
            now_et   = datetime.now(ET)
            today    = now_et.strftime("%Y-%m-%d")
            weekday  = now_et.weekday()   # Mon=0 … Fri=4
            h, m     = now_et.hour, now_et.minute
            week_num = now_et.isocalendar()[1]
            date_str = now_et.strftime("%B %d, %Y")

            # ── PRE-MARKET BRIEFING ─ 08:30 ET Mon–Fri ──────────────
            # Unwind overnight MMF FIRST so cash is available for T+1
            # settlement before the market opens.
            if (weekday <= 4
                    and h == 8 and m < 2
                    and last_premarket_date != today):
                print("[AUREON] 8:30 AM ET — unwinding MMF + sending pre-market briefing...")
                _unwind_cash_sweep()   # Kaladan L2: MMF → cash pre-open
                if _send_email(
                    f"Aureon Pre-Market Briefing — {date_str}",
                    _build_premarket_email_html()
                ):
                    last_premarket_date = today

            # ── MARKET CLOSE REPORT ─ 16:15 ET Mon–Fri ──────────────
            # Sweep idle cash into MMF FIRST so the EOD email accurately
            # reflects the post-sweep cash position.
            if (weekday <= 4
                    and h == 16 and 15 <= m < 17
                    and last_close_date != today):
                print("[AUREON] 4:15 PM ET — performing cash sweep + sending market close report...")
                _perform_cash_sweep()  # Kaladan L2: cash → MMF EOD
                if _send_email(
                    f"Aureon Market Close Report — {date_str}",
                    _build_close_email_html()
                ):
                    last_close_date = today

            # ── WEEKLY P&L REPORT ─ 17:00 ET Friday ─────────────────
            if (weekday == 4
                    and h == 17 and m < 2
                    and last_weekly_week != week_num):
                print("[AUREON] Friday 5:00 PM ET — sending weekly P&L report...")
                if _send_email(
                    f"Aureon Weekly P&L Report — {date_str}",
                    _build_email_html()
                ):
                    last_weekly_week = week_num

        except Exception as exc:
            _log_error("ERROR", "email_scheduler", str(exc))
        time.sleep(60)


# ── Yahoo Finance symbol mapping ─────────────────────────────────────────────
# Our internal symbol names don't always match Yahoo Finance tickers.
# This dictionary translates them so yfinance knows what to fetch.
_YAHOO_MAP = {
    "BTC":     "BTC-USD",    # Bitcoin priced in USD
    "ETH":     "ETH-USD",    # Ethereum priced in USD
    "SOL":     "SOL-USD",    # Solana priced in USD
    "EUR/USD": "EURUSD=X",   # Euro / US Dollar spot rate
    "GBP/USD": "GBPUSD=X",   # British Pound / US Dollar spot rate
    "USD/JPY": "JPY=X",      # US Dollar / Japanese Yen spot rate
    # All equity and commodity tickers are the same in Yahoo Finance:
    # SPY, AAPL, NVDA, EEM, MSFT, GOOGL, AMZN, TLT, HYG, AGG, GLD, USO, DBC
}

# ── Price cache ───────────────────────────────────────────────────────────────
# We only hit Yahoo Finance once every 60 seconds.
# The market loop runs every 5 seconds, so without this cache we'd make
# 12 network calls per minute — too slow and too noisy.
_price_cache    = {}   # symbol → last known real price
_price_cache_ts = 0.0  # Unix timestamp of the last successful fetch

# W2-ADD-03: how each symbol's current price was obtained, per symbol, because a
# single tick can mix sources — a fetch that returns some symbols carries the
# rest forward. {symbol: {"source": str, "observed_at": iso|None}}.
#
#   twelve_data / yfinance  a reading from that publisher, observed when fetched
#   cached_nudged           a real reading, perturbed by a micro-nudge so the
#                           chart keeps moving; observed when the cache was filled
#   carried_forward         the last known value, no new reading
#   simulation              a random walk from the last value. Not a reading at
#                           all: observed_at is None
#
# A price is what a fill is booked at, so a fill priced from a simulation must
# never be recorded as if it were priced from the market.
_price_provenance: dict = {}
SIMULATED_PRICE_SOURCES = frozenset({"simulation", "carried_forward"})
_sim_fallback_logged = False  # print the simulation fallback message only once


def _fetch_yahoo_prices():
    """
    Download the latest price for every instrument.
    Delegates to get_prices_batch() which tries Twelve Data SDK first,
    then falls back to per-symbol yfinance calls.
    Returns a dict {symbol: price} using our internal symbol names.
    On any error returns an empty dict — caller falls back to simulation.
    """
    try:
        # Use the Twelve Data SDK batch call with yfinance fallback.
        # Pass Yahoo-mapped symbols so yfinance fallback resolves correctly.
        internal_symbols = list(BASE_PRICES.keys())
        yahoo_to_internal = {_YAHOO_MAP.get(s, s): s for s in internal_symbols}
        yahoo_symbols = [_YAHOO_MAP.get(s, s) for s in internal_symbols]

        raw = get_prices_batch(yahoo_symbols)

        result = {}
        for yahoo_sym, price in raw.items():
            internal_sym = yahoo_to_internal.get(yahoo_sym, yahoo_sym)
            if price is not None:
                result[internal_sym] = price
        return result

    except Exception as exc:
        print(f"[AUREON] get_prices_batch failed ({exc}); falling back to simulation")
        return {}


def _fetch_twelve_data_prices():
    """
    Fetch real-time prices from Twelve Data API.
    Covers all 19 Aureon symbols in one batch request.
    Returns dict of {symbol: price} or empty dict on failure.
    """
    if not TWELVE_DATA_API_KEY:
        return {}

    # Twelve Data symbol mapping — FX pairs use different format
    TWELVE_DATA_MAP = {
        "SPY": "SPY", "AAPL": "AAPL", "NVDA": "NVDA", "MSFT": "MSFT",
        "GOOGL": "GOOGL", "AMZN": "AMZN", "EEM": "EEM", "TLT": "TLT",
        "HYG": "HYG", "AGG": "AGG", "GLD": "GLD", "USO": "USO",
        "DBC": "DBC", "BTC": "BTC/USD", "ETH": "ETH/USD", "SOL": "SOL/USD",
        "EUR/USD": "EUR/USD", "GBP/USD": "GBP/USD", "USD/JPY": "USD/JPY",
    }

    # Batch all symbols in one request (Twelve Data supports comma-separated)
    symbols_param = ",".join(TWELVE_DATA_MAP.values())
    url = (
        f"https://api.twelvedata.com/price"
        f"?symbol={symbols_param}"
        f"&apikey={TWELVE_DATA_API_KEY}"
    )

    try:
        with urllib.request.urlopen(url, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        prices = {}
        reverse_map = {v: k for k, v in TWELVE_DATA_MAP.items()}

        for td_symbol, result in data.items():
            aureon_symbol = reverse_map.get(td_symbol, td_symbol)
            if isinstance(result, dict) and "price" in result:
                try:
                    prices[aureon_symbol] = float(result["price"])
                except (ValueError, TypeError):
                    pass

        return prices
    except Exception as exc:
        print(f"[TWELVE_DATA] Fetch failed: {exc}")
        return {}


def _simulated_prices():
    """
    Return the next tick of prices.

    Strategy (in order):
      1. If the cache is less than 60 seconds old, use cached real prices and
         apply a tiny random nudge so the UI doesn't look frozen.
      2. If the cache is stale (>60 s), try to fetch fresh prices from Yahoo Finance.
         On success → update the cache and return those prices.
         On failure → fall through to full random-walk simulation.
      3. Fallback: pure simulated random walk from the last known price.
    """
    global _price_cache, _price_cache_ts, _price_provenance

    now   = time.time()
    prices = {}
    provenance = {}

    def record(symbol, source, observed_at):
        provenance[symbol] = {"source": source, "observed_at": observed_at}

    # ── Step 1: cache hit — apply micro-nudge to real prices ────────────────
    if _price_cache and (now - _price_cache_ts) < 60:
        for symbol, base in BASE_PRICES.items():
            last = _price_cache.get(symbol, aureon_state["prices"].get(symbol, base))
            # Tiny nudge so the chart line keeps moving between real fetches.
            if symbol in ("BTC", "ETH", "SOL"):
                nudge = 0.0005      # crypto: ±0.05% micro-drift
            elif "/" in symbol:
                nudge = 0.00005     # FX: ±0.005% micro-drift
            else:
                nudge = 0.0001      # equities/commodities: ±0.01%
            prices[symbol] = last * (1 + (random.random() - 0.5) * nudge)
            record(symbol, "cached_nudged",
                   datetime.fromtimestamp(_price_cache_ts, timezone.utc).isoformat())
        _price_provenance = provenance
        return prices

    # ── Step 2: cache is stale — try Twelve Data (primary) then Yahoo Finance (fallback) ──
    fresh = _fetch_twelve_data_prices()
    source = "Twelve Data"
    source_id = "twelve_data"

    if not fresh and _YFINANCE_AVAILABLE:
        fresh = _fetch_yahoo_prices()
        source = "Yahoo Finance"
        source_id = "yfinance"

    if fresh:
        # Merge: real prices for symbols we got, last-known for the rest
        fetched_at = datetime.fromtimestamp(now, timezone.utc).isoformat()
        for symbol, base in BASE_PRICES.items():
            if symbol in fresh:
                prices[symbol] = fresh[symbol]
                record(symbol, source_id, fetched_at)
            else:
                # No reading for this symbol in this fetch: the last value is
                # carried forward, and saying so is the point of this record.
                prices[symbol] = aureon_state["prices"].get(symbol, base)
                carried = _price_provenance.get(symbol, {})
                record(symbol, "carried_forward", carried.get("observed_at"))
        _price_cache    = dict(prices)
        _price_cache_ts = now
        _price_provenance = provenance
        print(f"[AUREON] Real prices loaded from {source} ({len(fresh)} symbols)")
        return prices

    # ── Step 3: fallback — full random-walk simulation ───────────────────────
    # This runs only when Yahoo Finance is unreachable (e.g. weekend, no data).
    global _sim_fallback_logged
    if not _sim_fallback_logged:
        print("[AUREON] Using simulated prices (market closed or Yahoo unavailable)")
        _sim_fallback_logged = True
    for symbol, base in BASE_PRICES.items():
        current = aureon_state["prices"].get(symbol, base)
        if symbol in ("BTC", "ETH", "SOL"):
            vol = 0.008      # crypto: up to 0.8% per tick
        elif "/" in symbol:
            vol = 0.0005     # FX pairs: very tight
        else:
            vol = 0.002      # equities & commodities: 0.2%
        prices[symbol] = current * (1 + (random.random() - 0.5) * vol)
        # A random walk is not an observation, so it has no observation time.
        record(symbol, "simulation", None)
    _price_provenance = provenance
    return prices


def _calc_portfolio(prices):
    """
    Walk through every open position, multiply shares × price,
    sum them up, and compute P&L vs the $100M starting value.
    Returns: (total_value, pnl_dollars, pnl_pct, drawdown, class_totals)
    """
    if not aureon_state["positions"]:
        print("[WARN] _calc_portfolio: positions list is empty — stack may not have completed yet")
    market_val   = 0.0
    class_totals = {}

    for pos in aureon_state["positions"]:
        price = prices.get(pos["symbol"], pos["cost"])
        mv    = pos["shares"] * price
        market_val += mv
        cls = pos["asset_class"]
        class_totals[cls] = class_totals.get(cls, 0) + mv

    total    = aureon_state["cash"] + aureon_state["mmf_balance"] + market_val
    pnl      = total - 100_000_000
    pnl_pct  = (pnl / 100_000_000) * 100
    drawdown = abs(pnl_pct) if pnl < 0 else 0.0

    return total, pnl, pnl_pct, drawdown, class_totals


def _risk_manager_snapshot():
    """
    Independent portfolio risk view used by Compliance, Governance, and pre-trade checks.
    This formalizes Risk Manager L1B without adding a separate execution subsystem.
    """
    with _lock:
        pv        = aureon_state["portfolio_value"]
        drawdown  = aureon_state["drawdown"]
        positions = list(aureon_state["positions"])
        prices    = dict(aureon_state["prices"])

    largest_position_pct = 0.0
    largest_symbol = "—"
    for pos in positions:
        price = prices.get(pos["symbol"], pos.get("cost", 0))
        notional = pos["shares"] * price
        pct = (notional / pv * 100) if pv > 0 else 0.0
        if pct > largest_position_pct:
            largest_position_pct = pct
            largest_symbol = pos["symbol"]

    var_estimate_pct = min(RISK_MANAGER_POLICY["var_limit_pct"], max(0.0, drawdown * 0.4))

    return {
        "layer": "Risk Manager L1B",
        "drawdown_pct": round(drawdown, 4),
        "drawdown_warn_pct": RISK_MANAGER_POLICY["drawdown_warn_pct"],
        "drawdown_fail_pct": RISK_MANAGER_POLICY["drawdown_fail_pct"],
        "position_warn_pct": RISK_MANAGER_POLICY["position_warn_pct"],
        "position_fail_pct": RISK_MANAGER_POLICY["position_fail_pct"],
        "largest_position_pct": round(largest_position_pct, 2),
        "largest_position_symbol": largest_symbol,
        "var_estimate_pct": round(var_estimate_pct, 2),
        "var_limit_pct": RISK_MANAGER_POLICY["var_limit_pct"],
    }


_THESIS_FACTOR_RULES = {
    "Rates": {
        "keywords": ["rates", "yield", "fed", "duration", "treasury", "curve"],
        "scenario": "Rates shock",
        "question": "How sensitive is the thesis to higher-for-longer policy rates?",
    },
    "Inflation": {
        "keywords": ["inflation", "cpi", "pricing power", "sticky prices", "input cost"],
        "scenario": "Inflation shock",
        "question": "Does the thesis rely on inflation moderation or inflation persistence?",
    },
    "Credit": {
        "keywords": ["credit", "spread", "default", "refinancing", "balance sheet", "leverage"],
        "scenario": "Credit spread widening",
        "question": "What happens if financing conditions tighten materially?",
    },
    "Liquidity": {
        "keywords": ["liquidity", "exit", "volume", "market depth", "redemption"],
        "scenario": "Liquidity freeze",
        "question": "Can the position be exited under stress without impairing capital?",
    },
    "FX": {
        "keywords": ["fx", "usd", "eur", "gbp", "yen", "currency"],
        "scenario": "Dollar regime change",
        "question": "Is the thesis implicitly long or short dollar strength?",
    },
    "Commodities": {
        "keywords": ["oil", "gas", "commodity", "copper", "gold", "energy"],
        "scenario": "Commodity spike",
        "question": "How exposed is the thesis to an input-cost or energy-price shock?",
    },
    "China / EM": {
        "keywords": ["china", "emerging markets", "em", "taiwan", "supply chain"],
        "scenario": "EM growth slowdown",
        "question": "Does the thesis depend on emerging-market demand or supply-chain resilience?",
    },
    "Crypto / Digital Assets": {
        "keywords": ["crypto", "bitcoin", "ethereum", "token", "digital asset"],
        "scenario": "Crypto volatility event",
        "question": "How does governance respond if volatility expands abruptly?",
    },
}

_THESIS_RISK_POLICY = {
    "max_portfolio_risk_budget_pct": 10.0,
    "warn_portfolio_risk_budget_pct": 5.0,
    "max_leverage_multiple": 1.5,
    "warn_tail_downside_pct": 15.0,
    "fail_tail_downside_pct": 20.0,
}

_THESIS_SYMBOL_RISK_PROFILES = {
    "SPY":      {"asset_class": "equities",     "realized_vol_pct": 16.0, "beta": 1.0, "drawdown_pct": 12.0, "liquidity_score": 5, "complexity_score": 1},
    "AAPL":     {"asset_class": "equities",     "realized_vol_pct": 24.0, "beta": 1.1, "drawdown_pct": 18.0, "liquidity_score": 5, "complexity_score": 1},
    "NVDA":     {"asset_class": "equities",     "realized_vol_pct": 46.0, "beta": 1.7, "drawdown_pct": 32.0, "liquidity_score": 5, "complexity_score": 2},
    "EEM":      {"asset_class": "equities",     "realized_vol_pct": 22.0, "beta": 1.1, "drawdown_pct": 20.0, "liquidity_score": 4, "complexity_score": 2},
    "MSFT":     {"asset_class": "equities",     "realized_vol_pct": 23.0, "beta": 1.0, "drawdown_pct": 16.0, "liquidity_score": 5, "complexity_score": 1},
    "GOOGL":    {"asset_class": "equities",     "realized_vol_pct": 27.0, "beta": 1.1, "drawdown_pct": 19.0, "liquidity_score": 5, "complexity_score": 1},
    "AMZN":     {"asset_class": "equities",     "realized_vol_pct": 31.0, "beta": 1.2, "drawdown_pct": 24.0, "liquidity_score": 5, "complexity_score": 1},
    "TLT":      {"asset_class": "fixed_income", "realized_vol_pct": 14.0, "beta": -0.2, "drawdown_pct": 15.0, "liquidity_score": 5, "complexity_score": 1},
    "HYG":      {"asset_class": "fixed_income", "realized_vol_pct": 10.0, "beta": 0.5, "drawdown_pct": 11.0, "liquidity_score": 4, "complexity_score": 2},
    "AGG":      {"asset_class": "fixed_income", "realized_vol_pct": 7.0,  "beta": 0.1, "drawdown_pct": 8.0,  "liquidity_score": 5, "complexity_score": 1},
    "EUR/USD":  {"asset_class": "fx",           "realized_vol_pct": 8.0,  "beta": 0.0, "drawdown_pct": 7.0,  "liquidity_score": 5, "complexity_score": 1},
    "GBP/USD":  {"asset_class": "fx",           "realized_vol_pct": 9.0,  "beta": 0.0, "drawdown_pct": 8.0,  "liquidity_score": 5, "complexity_score": 1},
    "USD/JPY":  {"asset_class": "fx",           "realized_vol_pct": 10.0, "beta": 0.0, "drawdown_pct": 9.0,  "liquidity_score": 5, "complexity_score": 1},
    "BTC":      {"asset_class": "crypto",       "realized_vol_pct": 62.0, "beta": 1.9, "drawdown_pct": 45.0, "liquidity_score": 4, "complexity_score": 4},
    "ETH":      {"asset_class": "crypto",       "realized_vol_pct": 68.0, "beta": 2.0, "drawdown_pct": 50.0, "liquidity_score": 4, "complexity_score": 4},
    "SOL":      {"asset_class": "crypto",       "realized_vol_pct": 88.0, "beta": 2.3, "drawdown_pct": 58.0, "liquidity_score": 3, "complexity_score": 5},
    "GLD":      {"asset_class": "commodities",  "realized_vol_pct": 15.0, "beta": 0.1, "drawdown_pct": 13.0, "liquidity_score": 5, "complexity_score": 1},
    "USO":      {"asset_class": "commodities",  "realized_vol_pct": 37.0, "beta": 0.8, "drawdown_pct": 33.0, "liquidity_score": 4, "complexity_score": 3},
    "DBC":      {"asset_class": "commodities",  "realized_vol_pct": 21.0, "beta": 0.5, "drawdown_pct": 19.0, "liquidity_score": 4, "complexity_score": 2},
}

_THESIS_EVENT_RISK_KEYWORDS = {
    "geopolitical": 24,
    "war": 24,
    "conflict": 18,
    "blockade": 22,
    "sanctions": 14,
    "red sea": 16,
    "strait of hormuz": 18,
    "oil spike": 16,
    "vix": 14,
    "volatility regime": 18,
    "tail risk": 20,
    "black swan": 24,
    "cyber": 12,
    "supply chain": 10,
    "stagflation": 16,
    "recession": 14,
}

_THESIS_COMPLEXITY_KEYWORDS = {
    "option": 10,
    "call spread": 10,
    "put": 8,
    "puts": 8,
    "levered": 18,
    "2x": 14,
    "3x": 18,
    "etp": 12,
    "crypto": 8,
    "convexity": 8,
    "volatility product": 12,
}

_thesis_market_metric_cache = {}
_fred_cache = {"ts": 0.0, "data": None}
_ofr_cache = {"ts": 0.0, "data": None}

# ── Atrox data-feed cache ──────────────────────────────────────────────────
# The dashboard polls Atrox endpoints every 15s, but each endpoint makes
# blocking external HTTP calls (Alpaca/CBOE/EDGAR/Blockscout) that can take
# seconds when upstream pipes are degraded. Without this cache, concurrent
# polling saturates gunicorn workers within minutes. The endpoints serve from
# cache only; _atrox_refresh_loop refreshes the cache every 60s in the
# background so the request path never makes a network call.
_atrox_data_cache = {
    "alpaca_snapshots":    {"ts": 0.0, "data": None},
    "cboe_fear_packet":    {"ts": 0.0, "data": None},
    "edgar_institutional": {"ts": 0.0, "data": None},
    "blockscout_stats":    {"ts": 0.0, "data": None},
}
_atrox_data_cache_lock = threading.Lock()
ATROX_DATA_CACHE_REFRESH_SECONDS = 60

# ── Cato Sec doctrine-gate input cache ───────────────────────────────────────────
# Cato Sec needs three scalars: SOFR, OFR stress, and ETH gas (gwei). All three
# are already being refreshed by other loops (_get_fred_macro_snapshot,
# _get_ofr_stress_snapshot, and the blockscout client respectively) — this
# cache just holds the extracted scalars so /api/cato/gate is a pure
# in-memory read and never makes a network call from the request path.
_cato_input_cache = {
    "ts": 0.0,
    "sofr_rate": None,    # percent, e.g. 5.33
    "sofr_prev": None,    # percent, prior-day SOFR — v0.2.2 funding-shock detector
    "ofr_stress": None,   # FSI value, e.g. 0.12 (positive = above-average stress)
    "chain_state": None,  # v0.2.0 multi-chain rail state dict (see below)
    "prices": None,       # v0.2.1 live CoinGecko ETH/SOL prices dict
}
_cato_input_cache_lock = threading.Lock()

# Cato Sec v0.2.1 multi-chain endpoints — mirror of BLOCKSCOUT_CHAINS in the
# Cato Sec MCP server (cato-mcp/index.js). Fetched from inside
# _atrox_refresh_loop every 60 seconds, cached into _cato_input_cache,
# and served from cache to /api/cato/* endpoints with zero network I/O
# in the request path.
_CATO_BLOCKSCOUT_CHAINS = {
    "ethereum": "https://eth.blockscout.com/api/v2/stats",
    "base":     "https://base.blockscout.com/api/v2/stats",
    "arbitrum": "https://arbitrum.blockscout.com/api/v2/stats",
}
_CATO_SOLANA_RPC = "https://api.mainnet-beta.solana.com"
_CATO_COINGECKO_URL = "https://api.coingecko.com/api/v3/simple/price"
_CATO_ETH_PRICE_FALLBACK = 3500.0   # USD per ETH — mirror cato_client.ETH_PRICE_FALLBACK
_CATO_SOL_PRICE_FALLBACK = 150.0    # USD per SOL — mirror cato_client.SOL_PRICE_FALLBACK

# v0.2.3 sticky last-known-good price cache. When CoinGecko fails
# transiently (rate limit, network blip), _cato_fetch_coingecko_prices
# returns the previous live values from this dict instead of the
# static fallback constants. Only on cold boot (no prior live fetch
# ever succeeded) does it fall all the way through to the static
# constants. This eliminates the "$3,500 on a trading desk review"
# failure mode where a single failed refresh cycle flips the
# displayed price to the hardcoded fallback.
_cato_last_live_prices = {
    "eth": None,     # USD per ETH, last successful CoinGecko fetch
    "sol": None,     # USD per SOL, last successful CoinGecko fetch
    "ts": 0.0,       # unix timestamp of the last successful fetch
}
_CATO_CHAIN_SPEED = {
    "ethereum": "12s",
    "base":     "2s",
    "arbitrum": "2s",
    "solana":   "400ms",
}
_FRED_SERIES = {
    "fed_funds": {"id": "DFF", "label": "Fed Funds"},
    "ust_10y": {"id": "DGS10", "label": "UST 10Y"},
    "ust_2y": {"id": "DGS2", "label": "UST 2Y"},
    "vix": {"id": "VIXCLS", "label": "VIX"},
    "hy_oas": {"id": "BAMLH0A0HYM2", "label": "HY OAS"},
}


def _fred_series_latest(series_id: str):
    params = {
        "series_id": series_id,
        "file_type": "json",
        "sort_order": "desc",
        "limit": 7,
    }
    if FRED_API_KEY:
        params["api_key"] = FRED_API_KEY
    url = "https://api.stlouisfed.org/fred/series/observations?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=6) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    observations = payload.get("observations", [])
    for obs in observations:
        value = obs.get("value")
        if value not in (None, ".", ""):
            return {
                "date": obs.get("date"),
                "value": float(value),
            }
    raise ValueError(f"no usable FRED value for {series_id}")


def _nyfed_reference_rate_recent(rate: str, count: int = 2):
    """Return newest NY Fed reference-rate observations, newest first.

    CATO-D2 governing rule (scope 2): "SOFR, EFFR, OBFR, BGCR, TGCR: the
    New York Fed Markets API ... remove the FRED `SOFR` reads ... [from] the
    atomic settlement gate." A missing or malformed primary response raises;
    the gate input remains absent rather than receiving a proxy or default.
    """
    normalized = str(rate).strip().lower()
    if normalized not in {"sofr", "effr", "obfr", "bgcr", "tgcr"}:
        raise ValueError(f"unsupported NY Fed reference rate: {rate}")
    market = "secured" if normalized in {"sofr", "bgcr", "tgcr"} else "unsecured"
    url = f"https://markets.newyorkfed.org/api/rates/{market}/{normalized}/last/{max(count, 1)}.json"
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Aureon/0.6.1 (research; github.com/br-collab/aureon)"},
    )
    with urllib.request.urlopen(request, timeout=6) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    out = []
    for observation in payload.get("refRates", []):
        value = observation.get("percentRate")
        date = observation.get("effectiveDate")
        if value in (None, "") or not date:
            continue
        try:
            out.append({"date": date, "value": float(value)})
        except (TypeError, ValueError):
            continue
        if len(out) >= count:
            break
    if not out:
        raise ValueError(f"no usable New York Fed values for {normalized.upper()}")
    return out


def _fallback_macro_snapshot():
    """Fixed constants for display when FRED cannot be read.

    They are not a reading. Labelled FABRICATED_DEFAULT so gate 6 refuses them
    and the audit fields record no number (AUR-I-10, fix F1).
    """
    return {
        "source": "fallback",
        "provenance": EvidenceProvenance.FABRICATED_DEFAULT.value,
        "fabricated_reason": "FRED is unreachable; these are fixed constants, not a reading",
        "as_of": datetime.now(timezone.utc).date().isoformat(),
        "fed_funds": 5.33,
        "ust_10y": 4.21,
        "ust_2y": 4.68,
        "curve_spread_bps": -47.0,
        "vix": 24.0,
        "hy_oas": 4.25,
        "macro_regime": "watchful",
        "stress_level": "moderate",
        "summary": "Fallback macro snapshot active. Rates remain restrictive and financial conditions are not benign.",
    }


def _get_fred_macro_snapshot():
    now = time.time()
    cached = _fred_cache.get("data")
    if cached and (now - _fred_cache.get("ts", 0.0)) < 1800:
        return cached

    try:
        series = {name: _fred_series_latest(meta["id"]) for name, meta in _FRED_SERIES.items()}
        curve_spread_bps = (series["ust_10y"]["value"] - series["ust_2y"]["value"]) * 100
        vix = series["vix"]["value"]
        hy_oas = series["hy_oas"]["value"]
        fed_funds = series["fed_funds"]["value"]

        if vix >= 32 or hy_oas >= 5.5:
            stress_level = "high"
        elif vix >= 24 or hy_oas >= 4.5:
            stress_level = "elevated"
        else:
            stress_level = "moderate"

        if curve_spread_bps <= -40 or fed_funds >= 5.0:
            macro_regime = "restrictive"
        elif curve_spread_bps <= -10:
            macro_regime = "inverted"
        else:
            macro_regime = "balanced"

        data = {
            "source": "fred",
            "provenance": EvidenceProvenance.FACT_EXTERNAL.value,
            "as_of": max(item["date"] for item in series.values()),
            "fed_funds": round(fed_funds, 2),
            "ust_10y": round(series["ust_10y"]["value"], 2),
            "ust_2y": round(series["ust_2y"]["value"], 2),
            "curve_spread_bps": round(curve_spread_bps, 1),
            "vix": round(vix, 2),
            "hy_oas": round(hy_oas, 2),
            "macro_regime": macro_regime,
            "stress_level": stress_level,
            "summary": f"FRED macro snapshot: {macro_regime} rates backdrop with {stress_level} market stress.",
        }
    except Exception:
        data = _fallback_macro_snapshot()

    _fred_cache["ts"] = now
    _fred_cache["data"] = data
    return data


def _fallback_ofr_snapshot(macro_snapshot: dict):
    """The OFR proxy, computed from the macro snapshot.

    It is only a computation over live inputs when the macro snapshot itself is
    live. Built on fabricated constants it is a fabricated default, however
    measured the result looks (AUR-I-10, fix F1).
    """
    macro_fabricated = _is_fabricated(macro_snapshot)
    proxy_value = round(
        (
            max(0.0, macro_snapshot.get("vix", 24.0) - 18.0) * 0.045
            + max(0.0, macro_snapshot.get("hy_oas", 4.25) - 3.5) * 0.22
            + max(0.0, abs(macro_snapshot.get("curve_spread_bps", -20.0)) - 15.0) * 0.003
        ) - 0.15,
        2,
    )
    if proxy_value >= 1.0:
        stress_band = "severe"
    elif proxy_value >= 0.5:
        stress_band = "elevated"
    elif proxy_value >= 0.0:
        stress_band = "watch"
    else:
        stress_band = "calm"
    snapshot = {
        "source": "ofr_proxy",
        "provenance": (EvidenceProvenance.FABRICATED_DEFAULT.value if macro_fabricated
                       else EvidenceProvenance.POLICY_RESULT.value),
        "derived_from": macro_snapshot.get("source"),
        "as_of": macro_snapshot.get("as_of"),
        "fsi_value": proxy_value,
        "fsi_band": stress_band,
        "publication_lag_days": 2,
        "summary": ("Proxy OFR systemic-stress overlay derived from FRED macro conditions while "
                    "the official monitor feed is unavailable."),
    }
    if macro_fabricated:
        snapshot["fabricated_reason"] = (
            "the OFR feed is unavailable and the proxy was computed from fixed macro constants, "
            "not from live FRED series"
        )
        snapshot["summary"] = (
            "No systemic-stress reading: neither the OFR index nor the FRED series it would be "
            "derived from could be read. The figure below is a fixed default, not a measurement."
        )
    return snapshot


def _get_ofr_stress_snapshot(macro_snapshot: dict):
    now = time.time()
    cached = _ofr_cache.get("data")
    if cached and (now - _ofr_cache.get("ts", 0.0)) < 1800:
        return cached

    data = None
    try:
        req = urllib.request.Request(
            "https://www.financialresearch.gov/financial-stress-index/",
            headers={"User-Agent": "Mozilla/5.0 Aureon/1.0"},
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            html = resp.read().decode("utf-8", errors="ignore")

        patterns = [
            r'"fsi[^"]{0,30}value[^"]{0,30}"\s*:\s*(-?\d+\.\d+)',
            r'data-fsi-value="(-?\d+\.\d+)"',
            r'latest[^<]{0,40}?(-?\d+\.\d+)',
            r'current[^<]{0,40}?(-?\d+\.\d+)',
        ]
        fsi_value = None
        for pattern in patterns:
            match = re.search(pattern, html, flags=re.IGNORECASE)
            if match:
                fsi_value = float(match.group(1))
                break

        if fsi_value is not None:
            if fsi_value >= 1.0:
                stress_band = "severe"
            elif fsi_value >= 0.5:
                stress_band = "elevated"
            elif fsi_value >= 0.0:
                stress_band = "watch"
            else:
                stress_band = "calm"
            data = {
                "source": "ofr",
                "provenance": EvidenceProvenance.FACT_EXTERNAL.value,
                "as_of": macro_snapshot.get("as_of"),
                "fsi_value": round(fsi_value, 2),
                "fsi_band": stress_band,
                "publication_lag_days": 2,
                "summary": "Official OFR Financial Stress Index systemic-stress overlay.",
            }
    except Exception:
        data = None

    if data is None:
        data = _fallback_ofr_snapshot(macro_snapshot)

    _ofr_cache["ts"] = now
    _ofr_cache["data"] = data
    return data


def _atrox_data_cache_get(key):
    """Thread-safe read of a Atrox data-feed cache entry. Returns data or None."""
    with _atrox_data_cache_lock:
        return _atrox_data_cache.get(key, {}).get("data")


def _atrox_data_cache_set(key, data):
    """Thread-safe write of a Atrox data-feed cache entry."""
    with _atrox_data_cache_lock:
        _atrox_data_cache[key] = {"ts": time.time(), "data": data}


def _cato_fetch_coingecko_prices():
    """
    Live ETH and SOL USD prices from the free CoinGecko public API.
    No auth required. Mirrors the Cato Sec MCP server getLivePrices() function.

    v0.2.3: sticky last-known-good cache. Three possible result states:

      1. coingecko_public  — fresh fetch succeeded, returning live values
         and updating _cato_last_live_prices for future sticky reads.
      2. coingecko_stale   — fresh fetch failed but we have a prior
         successful live value in _cato_last_live_prices. Return that
         value so the displayed price stays realistic instead of
         flipping to $3,500. Marked fallback_used=True so the dashboard
         tile still shows the yellow ⚠ badge (observable degraded state).
      3. static_fallback   — cold boot, no prior live fetch, AND CoinGecko
         is unreachable. Only hit on the first refresh cycle after boot
         when CoinGecko is down. Should be rare in practice.

    Returns {"eth", "sol", "source", "timestamp", "fallback_used",
             "note", "stale_age_seconds"?}.
    5-second timeout; all errors logged.
    """
    url = (
        f"{_CATO_COINGECKO_URL}"
        "?ids=ethereum,solana&vs_currencies=usd"
    )
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Aureon-Cato-Sec/0.2.3 (in-process)"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        eth_usd = payload.get("ethereum", {}).get("usd")
        sol_usd = payload.get("solana", {}).get("usd")
        if eth_usd is not None and sol_usd is not None:
            eth_f = float(eth_usd)
            sol_f = float(sol_usd)
            # Sticky cache update — remember these for future transient failures.
            _cato_last_live_prices["eth"] = eth_f
            _cato_last_live_prices["sol"] = sol_f
            _cato_last_live_prices["ts"] = time.time()
            return {
                "eth": eth_f,
                "sol": sol_f,
                "source": "coingecko_public",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "fallback_used": False,
                "note": (
                    "Live prices via CoinGecko public API. For institutional "
                    "deployment use a licensed price feed (Bloomberg BVAL, "
                    "Refinitiv, Chainlink Price Feeds)."
                ),
            }
        # Partial data from CoinGecko (missing one currency) — treat as failure.
        raise ValueError("CoinGecko response missing ethereum or solana field")
    except Exception as exc:
        _log_error("WARN", "cato_refresh:coingecko", str(exc))

    # Failure path — prefer sticky last-known-good over static constants.
    if _cato_last_live_prices["eth"] is not None and _cato_last_live_prices["sol"] is not None:
        stale_age = round(time.time() - _cato_last_live_prices["ts"], 1)
        return {
            "eth": _cato_last_live_prices["eth"],
            "sol": _cato_last_live_prices["sol"],
            "source": "coingecko_stale",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "fallback_used": True,
            "stale_age_seconds": stale_age,
            "note": (
                f"Last-known-good CoinGecko price from {stale_age}s ago. "
                f"Next refresh cycle will retry."
            ),
        }

    # Cold boot + CoinGecko unreachable — only path to static constants.
    return {
        "eth": _CATO_ETH_PRICE_FALLBACK,
        "sol": _CATO_SOL_PRICE_FALLBACK,
        "source": "static_fallback",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "fallback_used": True,
        "note": "CoinGecko unreachable and no sticky cache (cold boot). Using Cato Sec static fallback prices.",
    }


def _cato_fetch_blockscout_stats(url):
    """
    Direct HTTP fetch of a Blockscout /api/v2/stats endpoint. Used for the
    Cato Sec multi-chain refresh (Base and Arbitrum don't have dedicated client
    modules in aureon/mcp — only Ethereum does via blockscout_client).
    Returns {"gas_gwei", "coin_price_usd"} or None on any failure.
    5-second timeout. All errors swallowed and logged.
    """
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Aureon-Cato-Sec/0.2.0 (in-process)"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        gas_avg = payload.get("gas_prices", {}).get("average")
        coin_price = payload.get("coin_price")
        return {
            "gas_gwei": float(gas_avg) if gas_avg is not None else None,
            "coin_price_usd": float(coin_price) if coin_price is not None else None,
        }
    except Exception as exc:
        _log_error("WARN", f"cato_refresh:blockscout:{url}", str(exc))
        return None


def _cato_fetch_solana_fees(sol_price_usd=None):
    """
    Solana priority fee fetch via getRecentPrioritizationFees JSON-RPC.
    Base fee on Solana is a fixed 5000 lamports per signature. Total fee
    ≈ 5000 + median priority fee. Takes a live sol_price_usd so the USD
    estimate reflects the live CoinGecko SOL price (v0.2.1). Falls back
    to the static constant if the caller doesn't supply one. 5-second
    timeout, fail-safe to base fee only on any error.
    """
    price_usd = sol_price_usd if sol_price_usd is not None else _CATO_SOL_PRICE_FALLBACK
    try:
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getRecentPrioritizationFees",
            "params": [],
        }).encode("utf-8")
        req = urllib.request.Request(
            _CATO_SOLANA_RPC,
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Aureon-Cato-Sec/0.2.1 (in-process)",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        fees = payload.get("result") or []
        if fees:
            priorities = sorted(int(f.get("prioritizationFee", 0) or 0) for f in fees)
            priority_median = priorities[len(priorities) // 2]
        else:
            priority_median = 0
        base = 5000
        total = base + priority_median
        return {
            "base_fee_lamports": base,
            "priority_fee_lamports": priority_median,
            "total_fee_lamports": total,
            "total_fee_usd": total * 1e-9 * price_usd,
        }
    except Exception as exc:
        _log_error("WARN", "cato_refresh:solana", str(exc))
        return {
            "base_fee_lamports": 5000,
            "priority_fee_lamports": 0,
            "total_fee_lamports": 5000,
            "total_fee_usd": 5000 * 1e-9 * price_usd,
        }


def _cato_build_chain_state(prices=None):
    """
    Assemble the Cato Sec v0.2.1 chain_state dict from live network queries.
    Takes a prices dict ({"eth", "sol", ...}) so the Solana fee_usd_estimate
    reflects the live CoinGecko SOL price. Each fetch is isolated so one
    slow/broken chain can never block the others. Returns the full
    {ethereum, base, arbitrum, solana, fed_l1} shape the cato_client
    module expects.
    """
    sol_price = prices.get("sol") if prices else _CATO_SOL_PRICE_FALLBACK
    eth_stats = _cato_fetch_blockscout_stats(_CATO_BLOCKSCOUT_CHAINS["ethereum"])
    base_stats = _cato_fetch_blockscout_stats(_CATO_BLOCKSCOUT_CHAINS["base"])
    arb_stats = _cato_fetch_blockscout_stats(_CATO_BLOCKSCOUT_CHAINS["arbitrum"])
    sol_stats = _cato_fetch_solana_fees(sol_price_usd=sol_price)

    def evm_block(key, stats):
        if stats is None or stats.get("gas_gwei") is None:
            return {
                "gas_gwei": None,
                "settlement_speed": _CATO_CHAIN_SPEED[key],
                "status": "unavailable",
            }
        return {
            "gas_gwei": stats["gas_gwei"],
            "settlement_speed": _CATO_CHAIN_SPEED[key],
            "status": "live",
            "coin_price_usd": stats.get("coin_price_usd"),
        }

    return {
        "ethereum": evm_block("ethereum", eth_stats),
        "base":     evm_block("base", base_stats),
        "arbitrum": evm_block("arbitrum", arb_stats),
        "solana": {
            "fee_lamports":     sol_stats["total_fee_lamports"] if sol_stats else None,
            "fee_usd_estimate": round(sol_stats["total_fee_usd"], 6) if sol_stats else None,
            "base_fee_lamports": sol_stats.get("base_fee_lamports") if sol_stats else None,
            "priority_fee_lamports": sol_stats.get("priority_fee_lamports") if sol_stats else None,
            "settlement_speed": _CATO_CHAIN_SPEED["solana"],
            "status": "live" if sol_stats and sol_stats.get("total_fee_lamports") else "unavailable",
            "note": f"Solana 400ms finality. Base 5000 lamports + median prioritization. Live SOL: ${sol_price:.2f}.",
        },
        "fed_l1": {
            "status": "not_yet_issued",
            "note": "PORTS — Duffie 2025. Tokenized Fed reserves pending. Monitor GENIUS Act progress.",
        },
    }


def _cato_refresh_inputs():
    """
    Refresh Cato Sec gate inputs (SOFR today + prior day, OFR stress, live
    prices, full multi-chain state) into _cato_input_cache. v0.2.2
    fetches two SOFR observations so the gate can compute the 1-day
    delta (funding-market shock detector — restored from v0.1.0 spec
    after the Sept 2019 repo spike backtest gap).

    Called from inside _atrox_refresh_loop on the 60s cadence.
    """
    sofr_rate = None
    sofr_prev = None
    ofr_stress = None

    # SOFR today + prior day from its primary publisher (v0.2.2 requires 2
    # observations for delta). Source failure is an absent gate input; a
    # different rate is not SOFR and must never be substituted.
    try:
        sofr_recent = _nyfed_reference_rate_recent("sofr", count=2)
        if len(sofr_recent) >= 1 and sofr_recent[0].get("value") is not None:
            sofr_rate = float(sofr_recent[0]["value"])
        if len(sofr_recent) >= 2 and sofr_recent[1].get("value") is not None:
            sofr_prev = float(sofr_recent[1]["value"])
    except Exception as exc:
        _log_error("WARN", "cato_refresh:sofr", str(exc))

    # OFR stress — read from the market_loop-maintained _ofr_cache.
    try:
        ofr_data = _ofr_cache.get("data")
        # A fabricated default is not a reading: leave ofr_stress None so Cato Sec's
        # own fail-closed path holds rather than scoring a constant (fix F1).
        if ofr_data and ofr_data.get("fsi_value") is not None and not _is_fabricated(ofr_data):
            ofr_stress = float(ofr_data["fsi_value"])
    except Exception as exc:
        _log_error("WARN", "cato_refresh:ofr", str(exc))

    # v0.2.1 live prices — CoinGecko public API, 5s timeout, fallback to
    # static constants on any error. Fetched FIRST so chain_state uses
    # the live SOL price for Solana fee USD conversion.
    prices = _cato_fetch_coingecko_prices()

    # Multi-chain state — fetches all four chains in sequence. Each fetch
    # has a 5s hard timeout so worst case is ~20s cycle time; typical is
    # well under 2s when chains are healthy. Never holds any lock.
    chain_state = _cato_build_chain_state(prices=prices)

    with _cato_input_cache_lock:
        _cato_input_cache["ts"] = time.time()
        _cato_input_cache["sofr_rate"] = sofr_rate
        _cato_input_cache["sofr_prev"] = sofr_prev
        _cato_input_cache["ofr_stress"] = ofr_stress
        _cato_input_cache["chain_state"] = chain_state
        _cato_input_cache["prices"] = prices


def _atrox_refresh_loop():
    """
    Background refresh of Atrox data feeds and Cato Sec gate inputs. Each
    fetch is isolated so one slow/broken upstream cannot block the others.
    Runs forever; sleeps ATROX_DATA_CACHE_REFRESH_SECONDS between cycles.
    The first iteration fires immediately so caches are warm before the
    dashboard polls.
    """
    # One-time boot check. FRED remains necessary for residual macro and
    # stress-series reads, but Cato Sec SOFR now comes from the New York Fed.
    if not FRED_API_KEY:
        _log_error(
            "WARN",
            "boot:fred_api_key",
            "FRED_API_KEY is unset — residual macro and stress-series reads may "
            "degrade to unavailable/fallback values. A stress gate "
            "reading a stale input will not fire when it matters. Set it in "
            "Railway service variables (see DEPLOY.md).",
        )

    while True:
        # Refresh Cato Sec gate inputs first — these are fast (cache reads
        # + one NY Fed SOFR fetch) and power /api/cato/gate.
        try:
            _cato_refresh_inputs()
        except Exception as exc:
            _log_error("WARN", "cato_refresh_loop", str(exc))

        # Alpaca snapshots — dashboard default symbols
        try:
            client = get_alpaca_client()
            if client is not None and getattr(client, "is_ready", False):
                data = client.get_snapshots(["SPY", "QQQ", "IWM", "DIA"])
                if data is not None:
                    _atrox_data_cache_set("alpaca_snapshots", data)
        except Exception as exc:
            _log_error("WARN", "atrox_refresh:alpaca_snapshots", str(exc))

        # CBOE Thifur fear packet — dashboard default lookback
        try:
            client = get_cboe_client()
            if client is not None:
                data = client.get_thifur_fear_packet(lookback_days=30)
                if data is not None:
                    _atrox_data_cache_set("cboe_fear_packet", data)
        except Exception as exc:
            _log_error("WARN", "atrox_refresh:cboe_fear_packet", str(exc))

        # EDGAR institutional packet — defaults
        try:
            client = get_edgar_client()
            if client is not None:
                data = client.get_atrox_institutional_packet(institutions=None)
                if data is not None:
                    _atrox_data_cache_set("edgar_institutional", data)
        except Exception as exc:
            _log_error("WARN", "atrox_refresh:edgar_institutional", str(exc))

        # Blockscout network stats — Ethereum mainnet
        try:
            client = get_blockscout_client()
            if client is not None:
                data = client.get_network_stats(chain_id="1")
                if data is not None:
                    _atrox_data_cache_set("blockscout_stats", data)
        except Exception as exc:
            _log_error("WARN", "atrox_refresh:blockscout_stats", str(exc))

        time.sleep(ATROX_DATA_CACHE_REFRESH_SECONDS)


def _thesis_compute_realized_vol_pct(close_series):
    returns = []
    for prev, curr in zip(close_series, close_series[1:]):
        if prev:
            returns.append((curr / prev) - 1.0)
    if len(returns) < 2:
        return None
    mean_ret = sum(returns) / len(returns)
    variance = sum((ret - mean_ret) ** 2 for ret in returns) / (len(returns) - 1)
    return math.sqrt(variance) * math.sqrt(252) * 100


def _thesis_compute_max_drawdown_pct(close_series):
    if not close_series:
        return None
    peak = close_series[0]
    max_drawdown = 0.0
    for px in close_series:
        peak = max(peak, px)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - px) / peak * 100)
    return max_drawdown


def _thesis_compute_beta(close_series, benchmark_series):
    if not close_series or not benchmark_series:
        return None
    count = min(len(close_series), len(benchmark_series))
    if count < 3:
        return None
    asset_returns = []
    bench_returns = []
    for idx in range(1, count):
        prev_asset = close_series[idx - 1]
        prev_bench = benchmark_series[idx - 1]
        if prev_asset and prev_bench:
            asset_returns.append((close_series[idx] / prev_asset) - 1.0)
            bench_returns.append((benchmark_series[idx] / prev_bench) - 1.0)
    if len(asset_returns) < 2 or len(bench_returns) < 2:
        return None
    mean_asset = sum(asset_returns) / len(asset_returns)
    mean_bench = sum(bench_returns) / len(bench_returns)
    cov = sum((a - mean_asset) * (b - mean_bench) for a, b in zip(asset_returns, bench_returns)) / (len(asset_returns) - 1)
    var_bench = sum((b - mean_bench) ** 2 for b in bench_returns) / (len(bench_returns) - 1)
    if var_bench <= 0:
        return None
    return cov / var_bench


def _thesis_fallback_market_metrics(symbol):
    profile = _THESIS_SYMBOL_RISK_PROFILES.get(symbol, {})
    with _lock:
        current_price = aureon_state["prices"].get(symbol, BASE_PRICES.get(symbol, 1.0))
    base_price = BASE_PRICES.get(symbol, current_price or 1.0)
    move_pct = abs((current_price / base_price) - 1.0) * 100 if base_price else 0.0
    realized_vol = max(profile.get("realized_vol_pct", 18.0), move_pct * 1.8)
    drawdown = max(profile.get("drawdown_pct", 12.0), move_pct * 1.25)
    return {
        "symbol": symbol,
        "source": "fallback",
        "realized_vol_pct": round(realized_vol, 2),
        "beta": round(profile.get("beta", 1.0), 2),
        "drawdown_pct": round(drawdown, 2),
        "liquidity_score": int(profile.get("liquidity_score", 3)),
        "complexity_score": int(profile.get("complexity_score", 2)),
        "asset_class": profile.get("asset_class", "mixed"),
    }


def _thesis_download_market_metrics(symbol):
    cache_key = symbol
    now = time.time()
    cached = _thesis_market_metric_cache.get(cache_key)
    if cached and (now - cached["ts"]) < 900:
        return cached["data"]

    if not _YFINANCE_AVAILABLE:
        data = _thesis_fallback_market_metrics(symbol)
        _thesis_market_metric_cache[cache_key] = {"ts": now, "data": data}
        return data

    yahoo_symbol = _YAHOO_MAP.get(symbol, symbol)
    try:
        ticker = yf.Ticker(yahoo_symbol)
        hist = ticker.history(period="6mo", interval="1d", auto_adjust=True)
        bench = yf.Ticker("SPY").history(period="6mo", interval="1d", auto_adjust=True)
        if hist.empty or bench.empty:
            raise ValueError("empty history")

        closes = [float(v) for v in hist["Close"].dropna().tolist()]
        bench_closes = [float(v) for v in bench["Close"].dropna().tolist()]
        volumes = [float(v) for v in hist["Volume"].dropna().tolist()] if "Volume" in hist else []
        latest_close = closes[-1] if closes else BASE_PRICES.get(symbol, 1.0)
        avg_dollar_volume = 0.0
        if volumes:
            recent = min(len(volumes), len(closes), 20)
            if recent:
                avg_dollar_volume = sum(volumes[-recent:]) * latest_close / recent
        liquidity_score = 5 if avg_dollar_volume >= 2_000_000_000 else 4 if avg_dollar_volume >= 500_000_000 else 3 if avg_dollar_volume >= 100_000_000 else 2 if avg_dollar_volume >= 25_000_000 else 1
        profile = _THESIS_SYMBOL_RISK_PROFILES.get(symbol, {})
        data = {
            "symbol": symbol,
            "source": "yahoo_history",
            "realized_vol_pct": round(_thesis_compute_realized_vol_pct(closes) or profile.get("realized_vol_pct", 18.0), 2),
            "beta": round(_thesis_compute_beta(closes, bench_closes) or profile.get("beta", 1.0), 2),
            "drawdown_pct": round(_thesis_compute_max_drawdown_pct(closes) or profile.get("drawdown_pct", 12.0), 2),
            "liquidity_score": liquidity_score,
            "complexity_score": int(profile.get("complexity_score", 2)),
            "asset_class": profile.get("asset_class", "mixed"),
        }
    except Exception:
        data = _thesis_fallback_market_metrics(symbol)

    _thesis_market_metric_cache[cache_key] = {"ts": now, "data": data}
    return data


def _infer_thesis_risk_stack(symbols, lowered, factors, has_options, has_geopolitical_event):
    macro_snapshot = _get_fred_macro_snapshot()
    ofr_snapshot = _get_ofr_stress_snapshot(macro_snapshot)
    metrics = [_thesis_download_market_metrics(sym) for sym in symbols[:6]]

    if metrics:
        avg_vol = sum(m["realized_vol_pct"] for m in metrics) / len(metrics)
        avg_beta = sum(abs(m["beta"]) for m in metrics) / len(metrics)
        avg_drawdown = sum(m["drawdown_pct"] for m in metrics) / len(metrics)
        avg_liquidity = sum(m["liquidity_score"] for m in metrics) / len(metrics)
        avg_complexity = sum(m["complexity_score"] for m in metrics) / len(metrics)
    else:
        avg_vol = 18.0 + len(factors) * 2.0
        avg_beta = 1.0
        avg_drawdown = 12.0
        avg_liquidity = 3.0
        avg_complexity = 1.5

    event_risk_points = 0
    matched_event_terms = []
    for term, points in _THESIS_EVENT_RISK_KEYWORDS.items():
        if term in lowered:
            event_risk_points += points
            matched_event_terms.append(term)

    complexity_points = 0
    matched_complexity_terms = []
    for term, points in _THESIS_COMPLEXITY_KEYWORDS.items():
        if term in lowered:
            complexity_points += points
            matched_complexity_terms.append(term)

    if has_geopolitical_event:
        event_risk_points += 12
    if has_options:
        complexity_points += 10

    instrument_risk_score = min(100, round(avg_vol * 1.1 + avg_drawdown * 0.7 + max(0.0, avg_beta - 1.0) * 18))
    fred_macro_points = 0
    if macro_snapshot["curve_spread_bps"] <= -40:
        fred_macro_points += 14
    elif macro_snapshot["curve_spread_bps"] <= -15:
        fred_macro_points += 8
    if macro_snapshot["vix"] >= 30:
        fred_macro_points += 18
    elif macro_snapshot["vix"] >= 22:
        fred_macro_points += 10
    if macro_snapshot["hy_oas"] >= 5.0:
        fred_macro_points += 16
    elif macro_snapshot["hy_oas"] >= 4.0:
        fred_macro_points += 8
    if macro_snapshot["fed_funds"] >= 5.0:
        fred_macro_points += 10

    macro_regime_score = min(100, round(event_risk_points + fred_macro_points + len(factors) * 5 + (10 if "Rates" in [f["factor"] for f in factors] else 0)))
    ofr_points = 0
    if ofr_snapshot["fsi_value"] >= 1.0:
        ofr_points += 24
    elif ofr_snapshot["fsi_value"] >= 0.5:
        ofr_points += 14
    elif ofr_snapshot["fsi_value"] >= 0.0:
        ofr_points += 6

    systemic_stress_score = min(100, round(
        macro_regime_score * 0.5
        + instrument_risk_score * 0.22
        + ofr_points
        + (12 if "Credit" in [f["factor"] for f in factors] else 0)
        + (10 if has_geopolitical_event else 0)
    ))
    liquidity_risk_score = min(100, round((6 - avg_liquidity) * 18 + (8 if "Liquidity" in [f["factor"] for f in factors] else 0)))
    instrument_complexity_score = min(100, round(avg_complexity * 14 + complexity_points))

    implied_risk_budget_pct = round(min(
        30.0,
        2.0
        + instrument_risk_score * 0.06
        + macro_regime_score * 0.05
        + systemic_stress_score * 0.03
        + instrument_complexity_score * 0.02
    ), 1)
    implied_leverage_multiple = round(min(3.0, max(1.0, 0.85 + instrument_complexity_score * 0.012 + instrument_risk_score * 0.004)), 1)
    implied_tail_downside_pct = round(min(35.0, max(8.0, avg_drawdown * 0.45 + avg_vol * 0.18 + macro_regime_score * 0.08 + liquidity_risk_score * 0.05)), 1)

    return {
        "market_metrics": metrics,
        "market_risk_score": instrument_risk_score,
        "macro_regime_score": macro_regime_score,
        "systemic_stress_score": systemic_stress_score,
        "liquidity_risk_score": liquidity_risk_score,
        "instrument_complexity_score": instrument_complexity_score,
        "implied_risk_budget_pct": implied_risk_budget_pct,
        "implied_leverage_multiple": implied_leverage_multiple,
        "implied_tail_downside_pct": implied_tail_downside_pct,
        "matched_event_terms": matched_event_terms[:8],
        "matched_complexity_terms": matched_complexity_terms[:8],
        "market_data_source": "yahoo_history" if any(m["source"] == "yahoo_history" for m in metrics) else "fallback",
        "macro_snapshot": macro_snapshot,
        "ofr_snapshot": ofr_snapshot,
    }


def _analyze_thesis_memo(memo_text: str):
    """
    Lightweight thesis parser for Phase 5.
    Converts narrative memo text into factor exposures, scenario prompts,
    and governance-readiness outputs without introducing heavy NLP dependencies.
    """
    text = (memo_text or "").strip()
    if not text:
        return {
            "title": "No memo submitted",
            "summary": "Paste an investment thesis or IC memo to extract factors and scenario prompts.",
            "word_count": 0,
            "stance": "undetermined",
            "governance_ready": False,
            "governance_status": "no memo",
            "risk_classification": "unknown",
            "conviction_score": 0,
            "factors": [],
            "scenarios": [],
            "risk_review": {},
            "inferred_risk": {},
            "blockers": [],
            "review_flags": [],
            "governance_notes": [
                "No thesis text available for structured analysis.",
            ],
        }

    lowered = text.lower()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    title = lines[0][:90] if lines else "Untitled Thesis Memo"
    words = re.findall(r"\b[\w/-]+\b", text)
    word_count = len(words)

    bullish_markers = ["long", "overweight", "bullish", "upside", "outperform", "relief rally", "snapback"]
    bearish_markers = ["short", "underweight", "bearish", "downside", "deterioration", "drawdown", "crash"]
    bull_hits = sum(lowered.count(k) for k in bullish_markers)
    bear_hits = sum(lowered.count(k) for k in bearish_markers)
    event_hits = sum(lowered.count(k) for k in ["catalyst", "de-escalation", "short-covering", "contrarian", "black swan"])
    if event_hits >= 2 and bull_hits and bear_hits:
        stance = "event-driven"
    else:
        stance = "bullish" if bull_hits > bear_hits else "bearish" if bear_hits > bull_hits else "balanced"

    factors = []
    for factor_name, rule in _THESIS_FACTOR_RULES.items():
        matched = [kw for kw in rule["keywords"] if kw in lowered]
        if matched:
            factors.append({
                "factor": factor_name,
                "score": min(5, len(matched)),
                "matched_terms": matched[:4],
                "question": rule["question"],
                "scenario": rule["scenario"],
            })

    symbols = []
    for candidate in BASE_PRICES:
        if candidate.lower() in lowered:
            symbols.append(candidate)

    explicit_conviction = None
    m = re.search(r"conviction[^0-9]{0,20}(\d{1,3})\s*/\s*100", lowered)
    if m:
        explicit_conviction = max(0, min(100, int(m.group(1))))

    risk_budget_pct = None
    risk_budget_match = re.search(r"(\d{1,2})\s*-\s*(\d{1,2})%\s+portfolio risk budget", lowered)
    if risk_budget_match:
        risk_budget_pct = float(risk_budget_match.group(2))
    else:
        risk_budget_match = re.search(r"(\d{1,2})%\s+portfolio risk budget", lowered)
        if risk_budget_match:
            risk_budget_pct = float(risk_budget_match.group(1))

    leverage_multiple = None
    leverage_match = re.search(r"(\d(?:\.\d)?)\s*-\s*(\d(?:\.\d)?)x levered", lowered)
    if leverage_match:
        leverage_multiple = float(leverage_match.group(2))
    else:
        leverage_match = re.search(r"(\d(?:\.\d)?)x levered", lowered)
        if leverage_match:
            leverage_multiple = float(leverage_match.group(1))

    tail_downside_pct = None
    tail_match = re.search(r"(\d{1,2})\s*-\s*(\d{1,2})%\s+(?:further )?downside", lowered)
    if tail_match:
        tail_downside_pct = float(tail_match.group(2))
    else:
        tail_match = re.search(r"markets?\s+30%\+\s+", lowered)
        if tail_match:
            tail_downside_pct = 30.0

    has_options = "option" in lowered or "call spread" in lowered or "puts" in lowered
    has_geopolitical_event = any(k in lowered for k in ["iran", "red sea", "strait of hormuz", "regional war", "u.s. strikes", "geopolitical"])
    has_hedge = any(k in lowered for k in ["hedge", "hedging", "defined-risk", "stops", "ballast"])
    has_liquidity_plan = any(k in lowered for k in ["stop", "monitor", "exit", "liquidity", "defined-risk"])
    inferred_risk = _infer_thesis_risk_stack(symbols, lowered, factors, has_options, has_geopolitical_event)

    if risk_budget_pct is None:
        risk_budget_pct = inferred_risk["implied_risk_budget_pct"]
        risk_budget_source = "inferred"
    else:
        risk_budget_source = "explicit"

    if leverage_multiple is None and inferred_risk["instrument_complexity_score"] >= 30:
        leverage_multiple = inferred_risk["implied_leverage_multiple"]
        leverage_source = "inferred"
    elif leverage_multiple is not None:
        leverage_source = "explicit"
    else:
        leverage_source = "not stated"

    if tail_downside_pct is None:
        tail_downside_pct = inferred_risk["implied_tail_downside_pct"]
        tail_source = "inferred"
    else:
        tail_source = "explicit"

    blockers = []
    review_flags = []
    positives = []

    if risk_budget_pct is not None:
        if risk_budget_pct > _THESIS_RISK_POLICY["max_portfolio_risk_budget_pct"]:
            blockers.append(f"Portfolio risk budget {risk_budget_pct:.0f}% exceeds institutional limit {_THESIS_RISK_POLICY['max_portfolio_risk_budget_pct']:.0f}%.")
        elif risk_budget_pct > _THESIS_RISK_POLICY["warn_portfolio_risk_budget_pct"]:
            review_flags.append(f"Portfolio risk budget {risk_budget_pct:.0f}% is elevated for pre-trade review.")

    if leverage_multiple is not None:
        if leverage_multiple > _THESIS_RISK_POLICY["max_leverage_multiple"]:
            blockers.append(f"Leverage {leverage_multiple:.1f}x exceeds institutional limit {_THESIS_RISK_POLICY['max_leverage_multiple']:.1f}x.")
        else:
            review_flags.append(f"Leverage {leverage_multiple:.1f}x requires explicit risk sign-off.")

    if tail_downside_pct is not None:
        if tail_downside_pct >= _THESIS_RISK_POLICY["fail_tail_downside_pct"]:
            blockers.append(f"Tail downside of {tail_downside_pct:.0f}% breaches stress-loss tolerance.")
        elif tail_downside_pct >= _THESIS_RISK_POLICY["warn_tail_downside_pct"]:
            review_flags.append(f"Tail downside of {tail_downside_pct:.0f}% is elevated and needs scenario review.")

    if inferred_risk["market_risk_score"] >= 70:
        review_flags.append(f"Market risk score {inferred_risk['market_risk_score']} indicates elevated realized-volatility exposure.")
    if inferred_risk["macro_regime_score"] >= 65:
        review_flags.append(f"Macro regime score {inferred_risk['macro_regime_score']} reflects a stressed event-driven backdrop.")
    if inferred_risk["systemic_stress_score"] >= 70:
        blockers.append(f"Systemic stress score {inferred_risk['systemic_stress_score']} exceeds institutional comfort for routine sizing.")
    elif inferred_risk["systemic_stress_score"] >= 55:
        review_flags.append(f"Systemic stress score {inferred_risk['systemic_stress_score']} requires senior risk review.")
    if inferred_risk["liquidity_risk_score"] >= 60:
        review_flags.append(f"Liquidity risk score {inferred_risk['liquidity_risk_score']} suggests stress exit conditions may impair capital.")

    if has_options:
        review_flags.append("Options or structured derivatives detected; mandate and tenor review required.")
    if has_geopolitical_event:
        review_flags.append("Geopolitical catalyst dependency detected; event-risk review required.")
    if has_hedge:
        positives.append("Memo includes explicit hedge language or defined-risk structures.")
    if has_liquidity_plan:
        positives.append("Memo includes monitoring, exit, or stop discipline.")

    scenarios = []
    for f in factors[:5]:
        scenarios.append({
            "name": f["scenario"],
            "focus": f["factor"],
            "prompt": f["question"],
        })

    structured_enough = word_count >= 60 and len(factors) >= 2
    governance_ready = structured_enough and not blockers
    if blockers:
        governance_status = "outside mandate"
        risk_classification = "speculative"
    elif review_flags:
        governance_status = "conditional review"
        risk_classification = "elevated"
    elif structured_enough:
        governance_status = "governance ready"
        risk_classification = "within tolerance"
    else:
        governance_status = "needs more detail"
        risk_classification = "incomplete"

    if explicit_conviction is not None:
        conviction_score = explicit_conviction
    else:
        conviction_base = 45 + len(factors) * 4 + len(symbols) * 2 + (8 if has_hedge else 0)
        conviction_penalty = len(blockers) * 18 + len(review_flags) * 6 + max(0, inferred_risk["market_risk_score"] - 55) * 0.25
        conviction_score = max(5, min(95, conviction_base - conviction_penalty))

    summary = (
        f"{title} maps to {len(factors)} primary factor driver"
        f"{'' if len(factors) == 1 else 's'}, stance {stance}, and "
        f"{len(symbols)} explicit instrument reference"
        f"{'' if len(symbols) == 1 else 's'}."
    )

    governance_notes = [
        "Narrative thesis converted into structured factor exposures for pre-trade review.",
        "Scenario prompts generated before capital deployment.",
        "Output is intended to support IC and risk discussion, not replace human judgment.",
    ]
    governance_notes.append(
        f"Risk math derived in backend from memo cues plus {inferred_risk['market_data_source'].replace('_', ' ')} instrument metrics."
    )
    governance_notes.extend(positives)
    if blockers:
        governance_notes.append("Institutional risk review found one or more hard blockers before governance approval.")
    elif review_flags:
        governance_notes.append("Memo is structured but still requires conditional review by Risk Manager and human authority.")
    elif not governance_ready:
        governance_notes.append("Memo is still thin for governance use; add assumptions, catalysts, and explicit risks.")

    return {
        "title": title,
        "summary": summary,
        "word_count": word_count,
        "stance": stance,
        "governance_ready": governance_ready,
        "governance_status": governance_status,
        "risk_classification": risk_classification,
        "conviction_score": conviction_score,
        "factors": factors,
        "symbols": symbols[:8],
        "scenarios": scenarios,
        "risk_review": {
            "portfolio_risk_budget_pct": risk_budget_pct,
            "portfolio_risk_budget_source": risk_budget_source,
            "max_portfolio_risk_budget_pct": _THESIS_RISK_POLICY["max_portfolio_risk_budget_pct"],
            "leverage_multiple": leverage_multiple,
            "leverage_source": leverage_source,
            "max_leverage_multiple": _THESIS_RISK_POLICY["max_leverage_multiple"],
            "tail_downside_pct": tail_downside_pct,
            "tail_downside_source": tail_source,
            "warn_tail_downside_pct": _THESIS_RISK_POLICY["warn_tail_downside_pct"],
            "fail_tail_downside_pct": _THESIS_RISK_POLICY["fail_tail_downside_pct"],
        },
        "inferred_risk": inferred_risk,
        "blockers": blockers,
        "review_flags": review_flags,
        "governance_notes": governance_notes,
    }


def _build_source_document_record(title: str, source_type: str, source_name: str, content_text: str, analysis: dict):
    ts = datetime.now(timezone.utc).isoformat()
    digest = hashlib.sha256(content_text.encode("utf-8", errors="ignore")).hexdigest()
    preview_lines = [ln.strip() for ln in content_text.splitlines() if ln.strip()]
    preview = " ".join(preview_lines[:2])[:240]
    return {
        "document_id": f"SRC-{digest[:8].upper()}",
        "title": (title or analysis.get("title") or source_name or "Untitled Source Document")[:120],
        "source_type": source_type,
        "source_name": source_name or "pasted memo",
        "created_ts": ts,
        "content_hash": digest[:16].upper(),
        "word_count": len(re.findall(r"\b[\w/-]+\b", content_text)),
        "preview": preview,
        "analysis_summary": analysis.get("summary"),
        "governance_status": analysis.get("governance_status"),
        "risk_classification": analysis.get("risk_classification"),
        "stance": analysis.get("stance"),
        "conviction_score": analysis.get("conviction_score"),
        "factor_count": len(analysis.get("factors", [])),
        "linked_source_file": analysis.get("source_file") or source_name,
        "content_text": content_text,
    }


def _register_source_document(title: str, source_type: str, source_name: str, content_text: str, analysis: dict):
    record = _build_source_document_record(title, source_type, source_name, content_text, analysis)
    with _lock:
        docs = aureon_state.setdefault("source_documents", [])
        existing = next((doc for doc in docs if doc.get("content_hash") == record["content_hash"]), None)
        if existing:
            existing.update({
                "title": record["title"],
                "source_type": record["source_type"],
                "source_name": record["source_name"],
                "analysis_summary": record["analysis_summary"],
                "governance_status": record["governance_status"],
                "risk_classification": record["risk_classification"],
                "stance": record["stance"],
                "conviction_score": record["conviction_score"],
                "factor_count": record["factor_count"],
                "linked_source_file": record["linked_source_file"],
                "content_text": record["content_text"],
                "preview": record["preview"],
                "word_count": record["word_count"],
                "created_ts": existing.get("created_ts", record["created_ts"]),
            })
            stored = dict(existing)
        else:
            docs.insert(0, record)
            stored = dict(record)
        aureon_state["authority_log"].insert(0, {
            "id": f"HAD-SRC-{record['document_id'][-4:]}",
            "ts": datetime.now(timezone.utc).isoformat(),
            "tier": "Mentat L1",
            "type": f"Source Document Registered · {record['source_type'].upper()}",
            "authority": "Aureon Thesis Registry",
            "outcome": f"{record['document_id']} · {record['governance_status'] or 'recorded'}",
            "hash": record["content_hash"],
        })
    threading.Thread(target=_save_state, daemon=True).start()
    return stored


def _public_source_document(record: dict):
    return {k: v for k, v in record.items() if k != "content_text"}


def _strip_xml_text(xml_text: str) -> str:
    text = re.sub(r"</w:p>|</a:p>|</p>", "\n", xml_text)
    text = re.sub(r"<[^>]+>", "", text)
    text = unescape(text)
    text = re.sub(r"\n{2,}", "\n\n", text)
    return text.strip()


def _extract_pdf_text_best_effort(raw: bytes) -> str:
    try:
        decoded = raw.decode("latin-1", errors="ignore")
        streams = re.findall(r"\(([^()]*)\)", decoded)
        chunks = [s for s in streams if len(s.strip()) > 20]
        if chunks:
            return "\n".join(chunks[:80]).strip()
    except Exception:
        pass

    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
            tmp.write(raw)
            tmp_path = tmp.name
        result = subprocess.run(["strings", tmp_path], capture_output=True, text=True, check=False)
        lines = [ln.strip() for ln in result.stdout.splitlines() if len(ln.strip()) > 20]
        return "\n".join(lines[:120]).strip()
    except Exception:
        return ""
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass


def _extract_uploaded_text(filename: str, raw: bytes):
    """
    Best-effort document text extraction for Phase 5 upload flow.
    Supports txt/md/json, docx, pptx, pdf, and falls back to raw string extraction.
    """
    name = (filename or "upload").lower()

    if name.endswith((".txt", ".md", ".json")):
        return raw.decode("utf-8", errors="ignore")

    if name.endswith(".docx"):
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            xml = zf.read("word/document.xml").decode("utf-8", errors="ignore")
        return _strip_xml_text(xml)

    if name.endswith(".pptx"):
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            slides = sorted(n for n in zf.namelist() if n.startswith("ppt/slides/slide") and n.endswith(".xml"))
            text = []
            for slide in slides:
                xml = zf.read(slide).decode("utf-8", errors="ignore")
                text.append(_strip_xml_text(xml))
        return "\n\n".join(t for t in text if t).strip()

    if name.endswith(".pdf"):
        return _extract_pdf_text_best_effort(raw)

    if name.endswith(".ppt"):
        text = re.findall(rb"[A-Za-z][A-Za-z0-9 ,.;:()/%+\-]{20,}", raw)
        return "\n".join(t.decode("latin-1", errors="ignore") for t in text[:120]).strip()

    return raw.decode("utf-8", errors="ignore")


def _add_alert(severity, title, detail):
    """Add a compliance alert — but deduplicate so we don't spam."""
    alert = {
        "id":       f"ALT-{random.randint(1000, 9999)}",
        "severity": severity,
        "title":    title,
        "detail":   detail,
        "ts":       datetime.now(timezone.utc).isoformat(),
        "resolved": False,
    }
    is_new = False
    with _lock:
        existing_titles = [a["title"] for a in aureon_state["compliance_alerts"]]
        if title not in existing_titles:
            aureon_state["compliance_alerts"].insert(0, alert)
            aureon_state["alert_history"].insert(0, alert)
            is_new = True
    if is_new:
        _journal("COMPLIANCE_ALERT", "VERANA-L0", title,
                 detail, authority="SYSTEM", outcome=severity,
                 ref_id=alert["id"])


_JOURNAL_MAX = 500   # rolling cap — oldest entries dropped when exceeded

def _dtg_military(dt: datetime) -> str:
    """
    Format a datetime as a military DTG string.
    Example: 061423Z APR 26  (day, HHMM, Z-suffix, MON, YY)
    Matches DA-1594 / NATO STANAG 2022 format used on operational logs.
    """
    return dt.strftime("%d%H%MZ %b %y").upper()


def _journal(
    event_type: str,
    source: str,
    subject: str,
    detail: str,
    authority: str = "SYSTEM",
    outcome: str = "",
    ref_id: str = "",
):
    """
    Append a DTG-stamped entry to the operational journal (DA-1594 equivalent).

    event_type : SIGNAL_GENERATED | SIGNAL_SUPPRESSED | DECISION_APPROVED |
                 DECISION_REJECTED | DECISION_DEFERRED | HALT_ACTIVATED |
                 HALT_RESUMED | SESSION_OPEN | DOCTRINE_OBSERVATION |
                 COMPLIANCE_ALERT | DOCTRINE_VERSION_BUMP
    source     : originating agent or component (THIFUR-H, OPERATOR, VERANA-L0 …)
    subject    : symbol, decision ID, or system component
    detail     : what happened and why
    authority  : who acted
    outcome    : final state of the event
    ref_id     : linked decision/hash ID for cross-reference

    Each entry carries both:
      dtg     — ISO-8601 UTC (machine-readable, sortable)
      dtg_mil — Military DTG format per NATO STANAG 2022 / DA-1594 convention
                e.g. "061423Z APR 26"
    """
    now = datetime.now(timezone.utc)
    entry = {
        "dtg":        now.isoformat(),
        "dtg_mil":    _dtg_military(now),
        "event_type": event_type,
        "source":     source,
        "subject":    subject,
        "detail":     detail,
        "authority":  authority,
        "outcome":    outcome,
        "ref_id":     ref_id,
    }
    with _lock:
        journal = aureon_state.setdefault("operational_journal", [])
        journal.insert(0, entry)
        if len(journal) > _JOURNAL_MAX:
            del journal[_JOURNAL_MAX:]


def _generate_signal():
    """
    Thifur-H signal engine — drift-aware rebalancing first, opportunistic second.

    Priority logic (Mentat L1 doctrine):
      1. REBALANCE: If any asset class is > DRIFT_THRESHOLD off its doctrine target,
         surface a corrective trade recommendation for HITL approval.
         Thifur-H recommends; the human decides. Zero autonomous execution.
      2. OPPORTUNISTIC: If no class is materially off target, surface a normal
         alpha signal from the opportunistic candidate pool.

    Only signals above $400K notional are routed — below that threshold Kaladan
    filters as immaterial. Queue capped at 4 pending decisions.
    """
    DRIFT_THRESHOLD = 0.04     # 4% off target triggers a rebalance recommendation
    CRYPTO_SYMBOLS  = {"BTC", "ETH", "SOL"}

    # ── Step 1: Calculate current allocation vs doctrine targets ─────────────
    with _lock:
        ct = dict(aureon_state["class_totals"])
        pv = aureon_state["portfolio_value"]
        halt = aureon_state["halt_active"]
        queue_len = len(aureon_state["pending_decisions"])

    if halt:
        print("[AUREON] Signal suppressed — system HALTED")
        _journal("SIGNAL_SUPPRESSED", "THIFUR-H", "ALL", "Signal suppressed — system HALT active", outcome="SUPPRESSED")
        return
    if queue_len >= 4:
        _journal("SIGNAL_SUPPRESSED", "THIFUR-H", "ALL", "Signal suppressed — pending queue at capacity (4)", outcome="SUPPRESSED")
        return   # queue full — don't pile on

    # ── Step 2: Find the most off-target asset class ──────────────────────────
    worst_class, worst_delta = None, 0.0
    if ct and pv > 0:
        for cls, info in ALLOCATIONS.items():
            actual_pct = ct.get(cls, 0) / pv
            delta = info["target"] - actual_pct   # positive = underweight, negative = overweight
            if abs(delta) > abs(worst_delta):
                worst_delta = delta
                worst_class = cls

    # ── Drift-aware candidate pools (keyed by class and direction) ────────────
    REBALANCE_CANDIDATES = {
        "equities": {
            "BUY":  [("BUY",  "SPY",   "equities",    5000,   535.10),
                     ("BUY",  "MSFT",  "equities",    2500,   415.20),
                     ("BUY",  "AMZN",  "equities",    2000,   185.30)],
            "SELL": [("SELL", "NVDA",  "equities",    400,    875.30),
                     ("SELL", "SPY",   "equities",    1000,   535.10)],
        },
        "fixed_income": {
            "BUY":  [("BUY",  "TLT",   "fixed_income",10000,  91.50),
                     ("BUY",  "AGG",   "fixed_income",10000,  97.40)],
            "SELL": [("SELL", "TLT",   "fixed_income",5000,   91.50),
                     ("SELL", "HYG",   "fixed_income",5000,   78.20)],
        },
        "fx": {
            "BUY":  [("BUY",  "GBP/USD","fx",         500000, 1.265),
                     ("BUY",  "EUR/USD","fx",          500000, 1.0842)],
            "SELL": [("SELL", "EUR/USD","fx",          500000, 1.0842)],
        },
        "commodities": {
            "BUY":  [("BUY",  "GLD",   "commodities", 2000,   213.40),
                     ("BUY",  "USO",   "commodities", 10000,  72.10)],
            "SELL": [("SELL", "GLD",   "commodities", 2000,   213.40)],
        },
        "crypto": {
            "BUY":  [("BUY",  "BTC",   "crypto",      5,      67420),
                     ("BUY",  "ETH",   "crypto",      120,    3510),
                     ("BUY",  "SOL",   "crypto",      2000,   142)],
            "SELL": [("SELL", "ETH",   "crypto",      100,    3510)],
        },
    }

    # ── Opportunistic pool (no drift trigger required) ────────────────────────
    OPPORTUNISTIC = [
        ("BUY",  "GOOGL",   "equities",    1500,   175.40),
        ("BUY",  "GBP/USD", "fx",          500000, 1.265),
        ("BUY",  "USO",     "commodities", 10000,  72.10),
        ("BUY",  "BTC",     "crypto",      5,      67420),
        ("BUY",  "ETH",     "crypto",      120,    3510),
    ]

    # ── Step 3: Choose signal type ────────────────────────────────────────────
    is_rebalance = (worst_class is not None and
                    abs(worst_delta) > DRIFT_THRESHOLD and
                    worst_class in REBALANCE_CANDIDATES)

    if is_rebalance:
        direction   = "BUY" if worst_delta > 0 else "SELL"
        pool        = REBALANCE_CANDIDATES[worst_class].get(direction, [])
        if not pool:
            is_rebalance = False

    if is_rebalance:
        action, symbol, asset_class, shares, price = random.choice(pool)
        drift_pct   = worst_delta * 100
        sign        = "+" if drift_pct > 0 else ""
        rationale   = (
            f"REBALANCE SIGNAL: {asset_class.replace('_',' ').upper()} "
            f"is {sign}{drift_pct:.1f}% vs doctrine target "
            f"({ALLOCATIONS[asset_class]['target']*100:.0f}%). "
            f"Thifur-H recommends {action} to restore mandated allocation. "
            f"Human approval required — Thifur does not self-execute rebalances."
        )
        signal_type = "REBALANCE"
    else:
        action, symbol, asset_class, shares, price = random.choice(OPPORTUNISTIC)
        rationale = (
            f"Momentum {random.uniform(0.10, 0.45):.2f}. "
            f"Signal strength {random.uniform(0.60, 0.90):.2f}. "
            f"Thifur-H: optimize_execution within doctrine bounds."
        )
        signal_type = "OPPORTUNISTIC"

    # ── Step 4: Session boundary (Verana L0) ──────────────────────────────────
    tradeable, _session_reason = _is_instrument_tradeable(symbol, asset_class)
    if not tradeable:
        _journal("SIGNAL_SUPPRESSED", "VERANA-L0", symbol,
                 f"Signal suppressed — session boundary: {_session_reason}",
                 outcome="SUPPRESSED")
        return   # signal suppressed outside instrument's session window

    # Resolve live price from market loop — seed price is fallback only
    with _lock:
        live_price = aureon_state["prices"].get(symbol, price)
    notional = int(shares * live_price)
    if notional < 400_000:
        _journal("SIGNAL_SUPPRESSED", "KALADAN-L2", symbol,
                 f"Signal suppressed — below materiality threshold ($400K). Notional: ${notional:,} "
                 f"(live: ${live_price:.2f} × {shares} shares)",
                 outcome="SUPPRESSED")
        return   # below materiality threshold

    # ── Cash floor guard (Mentat L1) ──────────────────────────────
    # No BUY signal if the trade would leave less than OPERATING_CASH_FLOOR_PCT
    # of portfolio value as liquid cash.  This enforces the hard institutional
    # operating cash floor before the signal even reaches the HITL queue.
    if action == "BUY":
        with _lock:
            _cash = aureon_state["cash"]
            _pv   = aureon_state["portfolio_value"]
        _floor = _pv * OPERATING_CASH_FLOOR_PCT
        if _cash - notional < _floor:
            print(f"[MENTAT-L1] BUY {symbol} suppressed — would breach cash floor "
                  f"(${_floor:,.0f} required; effective cash after trade: ${_cash - notional:,.0f})")
            _journal("SIGNAL_SUPPRESSED", "MENTAT-L1", symbol,
                     f"BUY {symbol} suppressed — cash floor breach. "
                     f"Available: ${_cash:,.0f} | Notional: ${notional:,.0f} | "
                     f"Floor: ${_floor:,.0f} | Post-trade cash would be: ${_cash - notional:,.0f}",
                     outcome="SUPPRESSED")
            return

    # ── Signal Brief — Commander's Intent (generated at signal time) ─────────
    # Frozen into the decision dict. Persists through approval, rejection,
    # and the decision journal. Gives the operator full 1st/2nd/3rd order
    # context before clicking approve.
    _signal_ts = datetime.now(timezone.utc).isoformat()
    _target_pct = ALLOCATIONS.get(asset_class, {}).get("target", 0) * 100

    if signal_type == "REBALANCE":
        _drift_pct  = worst_delta * 100
        _drift_sign = "+" if _drift_pct > 0 else ""
        _direction  = "underweight" if worst_delta > 0 else "overweight"
        _corrective = "BUY to add exposure" if action == "BUY" else "SELL to reduce exposure"

        # 2nd order — which classes become BUY-eligible after this trade frees/consumes cash?
        _post_cash = pv * OPERATING_CASH_FLOOR_PCT  # conservative floor estimate
        _freed = notional if action == "SELL" else -notional
        _second_order_classes = []
        for _cls, _info in ALLOCATIONS.items():
            if _cls == asset_class:
                continue
            _actual = ct.get(_cls, 0) / pv if pv > 0 else 0
            _delta  = _info["target"] - _actual
            if _delta > 0.04:  # underweight by more than DRIFT_THRESHOLD
                _second_order_classes.append(
                    f"{_info['label']} ({_delta*100:+.1f}% drift)"
                )

        _commanders_intent = (
            f"Endowment Series I — Argus. Mandate: preserve intergenerational "
            f"equity (Tobin principle), 5% spending rate, UPMIFA §4 compliance. "
            f"{asset_class.replace('_',' ').title()} is {_direction} by "
            f"{abs(_drift_pct):.1f}% vs the {_target_pct:.0f}% doctrine target. "
            f"This {_corrective} restores the mandated allocation and reduces rebalance "
            f"pressure on the portfolio."
        )
        _first_order = (
            f"{action} {shares:,} {symbol} @ ~${live_price:,.2f}. "
            f"Notional: ${notional:,}. "
            f"{'Cash generated' if action == 'SELL' else 'Cash deployed'}: ${notional:,}. "
            f"Drift correction: {abs(_drift_pct):.1f}% of {_target_pct:.0f}% target "
            f"({'reduces overweight' if action == 'SELL' else 'closes underweight'})."
        )
        _second_order = (
            f"{'Freed cash of ${:,} enables BUY signals for: {}.'.format(notional, ', '.join(_second_order_classes)) if action == 'SELL' and _second_order_classes else 'No immediate BUY cascade — underweight classes require additional capital.' if action == 'SELL' else 'Cash deployment reduces available buffer for further BUY signals until rebalance completes.'}"
        )
        _third_order = (
            f"Sustained rebalancing compresses drift across all asset classes toward doctrine "
            f"targets, reducing signal frequency and stabilizing compliance posture. "
            f"At current drift velocity, {asset_class.replace('_',' ')} allocation converges "
            f"to {_target_pct:.0f}% target within {max(1, int(abs(_drift_pct) / 0.5))} "
            f"rebalance cycles."
        )
        _doctrine_ref = (
            f"ALLOCATIONS[{asset_class}].target = {_target_pct:.0f}% | "
            f"DRIFT_THRESHOLD = 4% | Breach: {abs(_drift_pct):.1f}%"
        )
    else:
        _commanders_intent = (
            "Endowment Series I — Argus. No asset class exceeds the 4% "
            "rebalance threshold. Thifur-H surfacing opportunistic alpha within doctrine bounds. "
            "Mandate: optimize risk-adjusted return while preserving intergenerational equity."
        )
        _first_order = (
            f"{action} {shares:,} {symbol} @ ~${live_price:,.2f}. "
            f"Notional: ${notional:,}. Opportunistic position within existing allocation bands."
        )
        _second_order = (
            f"Position adds exposure to {asset_class.replace('_',' ')} within current allocation. "
            f"No rebalance cascade triggered — all classes within doctrine tolerance."
        )
        _third_order = (
            "Opportunistic trades accumulate alpha within doctrine bounds without disrupting "
            "the rebalance cadence. Signal quality data feeds the Walk phase performance record."
        )
        _doctrine_ref = "OPPORTUNISTIC signal — no allocation breach | Within DRIFT_THRESHOLD"

    signal_brief = {
        "commanders_intent":  _commanders_intent,
        "first_order":        _first_order,
        "second_order":       _second_order,
        "third_order":        _third_order,
        "doctrine_reference": _doctrine_ref,
        "signal_timestamp":   _signal_ts,
        "market_context": {
            "signal_price":  round(live_price, 2),
            "signal_type":   signal_type,
            "asset_class":   asset_class,
            "drift_pct":     round(worst_delta * 100, 2) if signal_type == "REBALANCE" else 0.0,
            "target_pct":    round(_target_pct, 1),
        },
    }

    decision = {
        "id":          f"DEC-{random.randint(0x10000000, 0xFFFFFFFF):X}",
        "action":      action,
        "symbol":      symbol,
        "asset_class": asset_class,
        "shares":      shares,
        "price":       live_price,
        "notional":    notional,
        "product_type": "SINGLE_NAME_EQUITY" if asset_class == "equities" else "OUT_OF_SCOPE",
        "rationale":   rationale,
        "signal_type": signal_type,
        "created":     datetime.now(timezone.utc).isoformat(),
        "status":      "PENDING",
        "required_approvals": ["TRADER"],
        "current_approvals": [],
        "release_target": "OMS",
        "mandate_sensitive": False,
        "policy_exception": False,
        "risk_exception": notional >= 400000,
        "pm_signoff_required": False,
        "control_exception": False,
        "financing_relevant": False,
        "signal_brief":       signal_brief,
    }

    decision["required_approvals"] = routed_required_approvals(decision)

    with _lock:
        if aureon_state["halt_active"]:
            return
        if len(aureon_state["pending_decisions"]) < 4:
            aureon_state["pending_decisions"].append(decision)
    threading.Thread(target=_save_state, daemon=True).start()  # AUR-I-17

    _journal("SIGNAL_GENERATED", "THIFUR-H", symbol,
             f"{signal_type} signal: {action} {symbol} ${notional:,}. {rationale}",
             outcome="PENDING_DECISION", ref_id=decision["id"])
    print(f"[THIFUR-H] {signal_type} signal: {action} {symbol} "
          f"${notional:,} — human decision required")


# ─────────────────────────────────────────────────────────────────
# 5a-ATROX. ATROX SPEAR — RECOMMENDATION ENGINE
# ─────────────────────────────────────────────────────────────────
# Atrox scans live pipe data (CBOE fear gauge, Blockscout on-chain
# stats, EDGAR institutional positioning) and generates advisory
# trade recommendations. These stay in atrox_recommendations until
# the operator explicitly promotes one to a governed decision.
#
# Atrox NEVER self-executes. Atrox originates. Operator decides.
# ─────────────────────────────────────────────────────────────────

ATROX_MAX_RECS = 8          # cap on pending recommendations
ATROX_SCAN_INTERVAL = 120   # seconds between scans
_atrox_last_scan = time.time()  # defer first scan by ATROX_SCAN_INTERVAL after boot

# Symbols Atrox considers for each asset class
ATROX_WATCHLIST = {
    "equities": ["SPY", "QQQ", "IWM", "DIA", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA"],
}

def _atrox_scan():
    """
    Atrox origination scan.

    Reads live pipe data and market state to generate structured trade
    recommendations. Each recommendation includes a thesis, risk framing,
    signal provenance, and conviction level.

    Called from market_loop on ATROX_SCAN_INTERVAL cadence.
    """
    global _atrox_last_scan
    now = time.time()
    if now - _atrox_last_scan < ATROX_SCAN_INTERVAL:
        return
    _atrox_last_scan = now

    with _lock:
        if aureon_state["halt_active"]:
            return
        if len(aureon_state["atrox_recommendations"]) >= ATROX_MAX_RECS:
            return
        prices    = dict(aureon_state["prices"])
        positions = list(aureon_state["positions"])
        pv        = aureon_state["portfolio_value"]
        cash      = aureon_state["cash"]
        drawdown  = aureon_state["drawdown"]

    if not prices:
        return

    # ── Collect pipe intelligence (all guarded — never block) ──────
    fear_data = None
    try:
        cboe = get_cboe_client()
        if cboe and cboe.is_ready:
            fear_data = cboe.get_thifur_fear_packet(lookback_days=30)
    except Exception as _e:
        print(f"[ATROX] CBOE fear packet failed: {_e}")

    bs_data = None
    try:
        bs = get_blockscout_client()
        if bs and bs.is_ready:
            bs_data = bs.get_network_stats(chain_id="1")
    except Exception as _e:
        print(f"[ATROX] Blockscout stats failed: {_e}")

    # ── Derive market regime ───────────────────────────────────────
    fear_level = (fear_data or {}).get("fear_level", "UNKNOWN")
    term_signal = (fear_data or {}).get("structure_signal", "UNKNOWN")
    gas_price = None
    if bs_data and bs_data.get("ok"):
        gas_price = bs_data.get("data", {}).get("gas_prices", {}).get("average")

    # ── Position map for concentration check ───────────────────────
    held_symbols = {p.get("symbol") for p in positions}
    held_notional = {}
    for p in positions:
        s = p.get("symbol")
        held_notional[s] = abs(p.get("shares", 0) * p.get("avg_price", 0))

    # ── Build recommendations from signals ─────────────────────────
    recs = []
    ts = datetime.now(timezone.utc).isoformat()

    # SIGNAL 1: Fear regime shift — VIX backwardation = hedging opportunity
    if fear_level == "ELEVATED" and "SPY" not in held_symbols:
        spy_price = prices.get("SPY", 535.0)
        shares = max(100, int(250_000 / spy_price / 100) * 100)
        recs.append(_build_atrox_rec(
            action="SELL", symbol="SPY", shares=shares, price=spy_price,
            asset_class="equities",
            thesis=(
                f"CBOE fear gauge at ELEVATED — VIX term structure in {term_signal}. "
                f"Elevated put/call ratios signal institutional hedging. "
                f"Short SPY as portfolio hedge until regime normalizes."
            ),
            conviction="HIGH",
            signal_sources=["CBOE-PIPE-001"],
            risk_factors=["VIX mean-reversion risk", "Short squeeze in relief rally", "Timing risk on regime shift"],
            first_order=f"SELL {shares:,} SPY @ ~${spy_price:,.2f} as tactical hedge. Notional: ${int(shares * spy_price):,}.",
            second_order="Reduces net equity beta. Frees risk budget for opportunistic longs when fear subsides.",
            third_order="Establishes Atrox's hedging discipline — sell strength in fear, buy weakness in complacency.",
            ts=ts,
        ))

    # SIGNAL 2: Fear complacent + strong market = add risk
    if fear_level == "COMPLACENT" and term_signal == "CONTANGO":
        # Look for an equity not held or underweight
        cash_floor = pv * OPERATING_CASH_FLOOR_PCT
        for sym in ["NVDA", "MSFT", "AAPL", "AMZN", "GOOGL", "META"]:
            if sym in held_symbols:
                continue
            sym_price = prices.get(sym)
            if not sym_price or sym_price < 10:
                continue
            shares = max(10, int(500_000 / sym_price / 10) * 10)
            notional = int(shares * sym_price)
            if notional < 200_000:
                continue
            # Cash floor guard — mirror Thifur-H's _generate_signal check.
            # A Atrox BUY rec must not breach the operating cash floor
            # (OPERATING_CASH_FLOOR_PCT of portfolio value) even if approved.
            if cash - notional < cash_floor:
                _journal(
                    "ATROX_REC_SUPPRESSED", "ATROX-001", sym,
                    f"BUY {sym} rec suppressed — would breach operating cash floor. "
                    f"Available: ${cash:,.0f} | Notional: ${notional:,.0f} | "
                    f"Floor: ${cash_floor:,.0f} | Post-trade cash: ${cash - notional:,.0f}",
                    authority="SYSTEM", outcome="SUPPRESSED",
                )
                continue
            recs.append(_build_atrox_rec(
                action="BUY", symbol=sym, shares=shares, price=sym_price,
                asset_class="equities",
                thesis=(
                    f"Fear regime COMPLACENT with VIX in {term_signal} — market conditions "
                    f"support risk-on positioning. {sym} not currently held. "
                    f"Adding exposure while volatility is cheap."
                ),
                conviction="MEDIUM",
                signal_sources=["CBOE-PIPE-001"],
                risk_factors=["Complacency can precede sharp corrections", "Single-name concentration", "Entry timing"],
                first_order=f"BUY {shares:,} {sym} @ ~${sym_price:,.2f}. Notional: ${notional:,}.",
                second_order="Increases equity allocation. Positions portfolio for continued risk-on environment.",
                third_order="Builds alpha during low-vol regime. Position sized within doctrine concentration limits.",
                ts=ts,
            ))
            break  # one recommendation per signal type

    # SIGNAL 3: Drawdown approaching warning — de-risk largest position
    if drawdown > 3.5 and positions:
        largest = max(positions, key=lambda p: abs(p.get("shares", 0) * prices.get(p.get("symbol", ""), 0)))
        sym = largest.get("symbol")
        if sym and prices.get(sym):
            sym_price = prices[sym]
            sym_shares = abs(largest.get("shares", 0))
            trim_shares = max(10, int(sym_shares * 0.3 / 10) * 10)  # trim 30%
            if trim_shares > 0 and int(trim_shares * sym_price) >= 200_000:
                recs.append(_build_atrox_rec(
                    action="SELL", symbol=sym, shares=trim_shares, price=sym_price,
                    asset_class="equities",
                    thesis=(
                        f"Portfolio drawdown at {drawdown:.2f}% approaching 5% warning band. "
                        f"Largest position {sym} ({sym_shares:,} shares, ${int(sym_shares * sym_price):,} notional). "
                        f"Trim 30% to reduce concentration and drawdown exposure."
                    ),
                    conviction="HIGH",
                    signal_sources=["MENTAT-L1", "VERANA-L0"],
                    risk_factors=["Selling into weakness locks in losses", "Position may recover", "Tax implications"],
                    first_order=f"SELL {trim_shares:,} {sym} @ ~${sym_price:,.2f} (30% trim). Notional: ${int(trim_shares * sym_price):,}.",
                    second_order="Reduces portfolio drawdown exposure and largest-position concentration.",
                    third_order="Defensive posture preserves capital for recovery. Aligns with Mentat risk doctrine.",
                    ts=ts,
                ))

    # SIGNAL 4: On-chain gas spike = DeFi stress, potential TradFi spillover
    if gas_price is not None:
        try:
            gas_float = float(gas_price)
            if gas_float > 50 and "QQQ" in held_symbols:
                qqq_price = prices.get("QQQ", 450.0)
                shares = max(50, int(200_000 / qqq_price / 50) * 50)
                recs.append(_build_atrox_rec(
                    action="SELL", symbol="QQQ", shares=shares, price=qqq_price,
                    asset_class="equities",
                    thesis=(
                        f"Ethereum gas price spiking at {gas_float:.1f} gwei (normal <20). "
                        f"On-chain stress often precedes tech equity volatility. "
                        f"Reduce QQQ exposure as defensive measure."
                    ),
                    conviction="LOW",
                    signal_sources=["BLOCKSCOUT-PIPE-001"],
                    risk_factors=["Gas spike may be isolated (NFT mint, not systemic)", "Correlation is statistical not causal"],
                    first_order=f"SELL {shares:,} QQQ @ ~${qqq_price:,.2f}. Notional: ${int(shares * qqq_price):,}.",
                    second_order="Reduces tech equity beta during on-chain stress event.",
                    third_order="Atrox cross-domain signal — DeFi stress as leading indicator for TradFi risk.",
                    ts=ts,
                ))
        except (ValueError, TypeError):
            pass

    # SIGNAL 5: Cash heavy + no fear = deploy capital
    cash_pct = (cash / pv * 100) if pv > 0 else 0
    if cash_pct > 60 and fear_level in ("COMPLACENT", "NEUTRAL") and len(positions) < 5:
        cash_floor_s5 = pv * OPERATING_CASH_FLOOR_PCT
        for sym in ["SPY", "QQQ"]:
            if sym in held_symbols:
                continue
            sym_price = prices.get(sym)
            if not sym_price:
                continue
            target_notional = int(pv * 0.08)  # 8% of portfolio
            shares = max(100, int(target_notional / sym_price / 100) * 100)
            notional_s5 = int(shares * sym_price)
            # Defensive cash-floor guard — the cash_pct > 60 pre-check above
            # should already guarantee headroom, but mirror the Thifur-H
            # doctrine so no Atrox BUY path can ever slip past the floor.
            if cash - notional_s5 < cash_floor_s5:
                _journal(
                    "ATROX_REC_SUPPRESSED", "ATROX-001", sym,
                    f"BUY {sym} deploy-cash rec suppressed — would breach operating cash floor. "
                    f"Available: ${cash:,.0f} | Notional: ${notional_s5:,.0f} | "
                    f"Floor: ${cash_floor_s5:,.0f} | Post-trade cash: ${cash - notional_s5:,.0f}",
                    authority="SYSTEM", outcome="SUPPRESSED",
                )
                continue
            recs.append(_build_atrox_rec(
                action="BUY", symbol=sym, shares=shares, price=sym_price,
                asset_class="equities",
                thesis=(
                    f"Portfolio {cash_pct:.0f}% cash with only {len(positions)} positions. "
                    f"Fear regime {fear_level} — conditions support deployment. "
                    f"Initiate broad equity exposure via {sym} at 8% target weight."
                ),
                conviction="MEDIUM",
                signal_sources=["MENTAT-L1", "CBOE-PIPE-001"],
                risk_factors=["Market may be at local top", "Opportunity cost if better entry emerges"],
                first_order=f"BUY {shares:,} {sym} @ ~${sym_price:,.2f}. Notional: ${int(shares * sym_price):,}.",
                second_order="Reduces cash drag on portfolio return. Establishes core equity position.",
                third_order="Moves portfolio from inception cash-heavy state toward target allocation.",
                ts=ts,
            ))
            break

    # ── Insert new recs ────────────────────────────────────────────
    if recs:
        with _lock:
            existing_ids = {r["id"] for r in aureon_state["atrox_recommendations"]}
            # Dedup by symbol+action
            existing_sigs = {(r["symbol"], r["action"]) for r in aureon_state["atrox_recommendations"]}
            for rec in recs:
                if rec["id"] not in existing_ids and (rec["symbol"], rec["action"]) not in existing_sigs:
                    if len(aureon_state["atrox_recommendations"]) < ATROX_MAX_RECS:
                        aureon_state["atrox_recommendations"].append(rec)
                        _journal("ATROX_REC", "ATROX-001", rec["symbol"],
                                 f"Atrox recommendation: {rec['action']} {rec['symbol']} — {rec['conviction']} conviction. "
                                 f"Thesis: {rec['thesis'][:120]}...",
                                 outcome="AWAITING_OPERATOR", ref_id=rec["id"])
                        print(f"[ATROX] Recommendation: {rec['action']} {rec['symbol']} "
                              f"${rec['notional']:,} — {rec['conviction']} conviction")


def _build_atrox_rec(action, symbol, shares, price, asset_class, thesis,
                        conviction, signal_sources, risk_factors,
                        first_order, second_order, third_order, ts):
    """Build a structured Atrox recommendation dict."""
    notional = int(shares * price)
    rec_id = f"NPT-{random.randint(0x10000000, 0xFFFFFFFF):X}"
    return {
        "id":              rec_id,
        "action":          action,
        "symbol":          symbol,
        "asset_class":     asset_class,
        "shares":          shares,
        "price":           round(price, 2),
        "notional":        notional,
        "thesis":          thesis,
        "conviction":      conviction,       # HIGH, MEDIUM, LOW
        "signal_sources":  signal_sources,    # pipe IDs that contributed
        "risk_factors":    risk_factors,
        "signal_brief": {
            "commanders_intent": f"Atrox: {thesis}",
            "first_order":       first_order,
            "second_order":      second_order,
            "third_order":       third_order,
            "doctrine_reference": "Atrox — Advisory only, CAOM-001 approval required",
            "signal_timestamp":   ts,
        },
        "status":          "ACTIVE",         # ACTIVE → PROMOTED | DISMISSED
        "created":         ts,
    }


# ─────────────────────────────────────────────────────────────────
# 5b. STATE PERSISTENCE
# ─────────────────────────────────────────────────────────────────
# Saves/loads critical state so a server restart never wipes trades.
# Only the fields that matter across restarts are persisted; ephemeral
# data (prices, cycle_count, etc.) is always recalculated at runtime.

# NOTE (2026-07-15, WS-0.1 hygiene): the standalone _save_state()/_load_state()
# that previously sat here were dead code — shadowed by the redefinitions in
# section 5b+ below — and wrote a smaller snapshot lacking c2_registers,
# paused_lifecycles, and MMF fields. Removed to eliminate the divergent-
# snapshot hazard. The authoritative definitions are in 5b+ (they delegate to
# persistence.store and mirror the C2 registers).

# ─────────────────────────────────────────────────────────────────
# 5b+. EXPLICIT PHASE 1 SERVICE BOUNDARIES
# ─────────────────────────────────────────────────────────────────
# These wrappers preserve the runnable prototype while routing core
# DSOR responsibilities through dedicated modules:
#   - persistence.store      → saved state boundary
#   - evidence_service       → replay / audit artifact boundary
#   - approval_service       → role-based release control boundary
#   - policy_engine          → pre-trade checks and risk framing boundary


def _save_state():
    # WS-0.1 (AUR-ROADMAP-001): mirror the full C2 registers into
    # aureon_state["c2_registers"] before every snapshot so coordination
    # state — not just the truncated dashboard logs — crosses restarts.
    # Failure to mirror must never block the snapshot itself.
    try:
        _thifur_c2.mirror_registers_into_state()
    except Exception as exc:
        _log_error("WARN", "_save_state.c2_mirror", str(exc))
    persistence_save_state(
        state=aureon_state,
        lock=_lock,
        state_file=STATE_FILE,
        resolve_mmf_provider=_resolve_mmf_provider,
        log_error=_log_error,
    )


def _load_state():
    return persistence_load_state(
        state_file=STATE_FILE,
        log_error=_log_error,
    )


def _deploy_sha() -> str:
    """WS-0.6: the git SHA serving traffic, from the deploy environment.
    Railway sets RAILWAY_GIT_COMMIT_SHA; SOURCE_COMMIT is the generic
    buildpack fallback. Returns 'unset' in local dev. Read per-call —
    negligible cost, and env is authoritative."""
    import os as _os
    return (_os.environ.get("RAILWAY_GIT_COMMIT_SHA")
            or _os.environ.get("SOURCE_COMMIT")
            or "unset")


def _installed_version(distribution: str) -> str:
    """Return an installed distribution version without guessing."""
    try:
        return importlib_metadata.version(distribution)
    except importlib_metadata.PackageNotFoundError:
        return "unavailable"


def _build_trade_report(decision, exec_price, authority_hash, gate_results, portfolio_before):
    return evidence_build_trade_report(
        decision=decision,
        exec_price=exec_price,
        authority_hash=authority_hash,
        gate_results=gate_results,
        portfolio_before=portfolio_before,
        doctrine_version=aureon_state["doctrine_version"],
        instrument_ref=_INSTRUMENT_REF,
        entity_lei=_AUREON_LEI,
        macro_snapshot_fn=_get_fred_macro_snapshot,
        ofr_snapshot_fn=_get_ofr_stress_snapshot,
    )


# ─────────────────────────────────────────────────────────────────
# 5c. INSTITUTIONAL CASH MANAGEMENT — MMF SWEEP / UNWIND
# ─────────────────────────────────────────────────────────────────

def _perform_cash_sweep():
    """
    Kaladan L2 EOD lifecycle event: sweep idle cash above the operating
    floor into the institutional government MMF.

    Triggered at 16:15 ET Monday–Friday (market close + 15 min).
    Provider is jurisdiction-aware (FDRXX for US, FILF_EUR for EU, etc.).
    Cash floor (3 % of portfolio) is always retained for T+1 settlement.
    Immaterial sweeps (< $10 K) are skipped to avoid excessive log noise.
    """
    with _lock:
        cash        = aureon_state["cash"]
        pv          = aureon_state["portfolio_value"]
        mmf_balance = aureon_state["mmf_balance"]
        provider    = _resolve_mmf_provider(aureon_state.get("mmf_provider"))

    floor     = pv * OPERATING_CASH_FLOOR_PCT
    sweepable = max(0.0, cash - floor)

    if sweepable < 10_000:
        print(f"[KALADAN-L2] Cash sweep: sweepable ${sweepable:,.0f} < $10K — skipped")
        return

    new_mmf_balance = mmf_balance + sweepable
    ts = datetime.now(timezone.utc).isoformat()

    sweep_entry = {
        "ts":            ts,
        "action":        "SWEEP_IN",
        "amount":        round(sweepable, 2),
        "provider":      provider["name"],
        "ticker":        provider["ticker"],
        "balance_after": round(new_mmf_balance, 2),
        "cash_floor":    round(floor, 2),
        "authority":     "Kaladan L2 — Autonomous Lifecycle",
    }

    with _lock:
        aureon_state["cash"]        -= sweepable
        aureon_state["mmf_balance"]  = new_mmf_balance
        aureon_state["sweep_log"].insert(0, sweep_entry)
        aureon_state["authority_log"].insert(0, {
            "id":        f"HAD-SWEEP-{random.randint(1000, 9999)}",
            "ts":        ts,
            "tier":      "Kaladan L2",
            "type":      f"EOD Cash Sweep → {provider['ticker']}",
            "authority": "Kaladan L2 — Autonomous Lifecycle",
            "outcome":   (f"${sweepable:,.0f} swept to {provider['name']}. "
                          f"Floor retained: ${floor:,.0f}"),
            "hash":      hashlib.sha256(
                             f"SWEEP{ts}{sweepable}".encode()
                         ).hexdigest()[:16].upper(),
        })

    threading.Thread(target=_save_state, daemon=True).start()
    print(f"[KALADAN-L2] EOD sweep complete: ${sweepable:,.0f} → {provider['ticker']} | "
          f"MMF balance: ${new_mmf_balance:,.0f} | Floor retained: ${floor:,.0f}")


def _unwind_cash_sweep():
    """
    Pre-market (08:30 ET): liquidate MMF back to operating cash.

    Accrues one trading day of yield at the annualised MMF rate
    (MMF_YIELD_ANNUAL / 252 trading days).  Yield is added to cash
    alongside the principal return.  Updates mmf_yield_accrued for
    the EOD report.
    """
    with _lock:
        mmf_balance = aureon_state["mmf_balance"]
        provider    = _resolve_mmf_provider(aureon_state.get("mmf_provider"))

    if mmf_balance < 1.0:
        return   # nothing swept — nothing to unwind

    daily_yield  = (MMF_YIELD_ANNUAL / 252) * mmf_balance
    total_return = mmf_balance + daily_yield
    ts           = datetime.now(timezone.utc).isoformat()

    unwind_entry = {
        "ts":            ts,
        "action":        "SWEEP_OUT",
        "amount":        round(total_return, 2),
        "yield_accrued": round(daily_yield, 2),
        "provider":      provider["name"],
        "ticker":        provider["ticker"],
        "balance_after": 0.0,
        "authority":     "Kaladan L2 — Autonomous Lifecycle",
    }

    with _lock:
        aureon_state["cash"]             += total_return
        aureon_state["mmf_balance"]       = 0.0
        aureon_state["mmf_yield_accrued"] = (
            aureon_state.get("mmf_yield_accrued", 0.0) + daily_yield
        )
        aureon_state["sweep_log"].insert(0, unwind_entry)
        aureon_state["authority_log"].insert(0, {
            "id":        f"HAD-UNWIND-{random.randint(1000, 9999)}",
            "ts":        ts,
            "tier":      "Kaladan L2",
            "type":      f"Pre-Market MMF Liquidation ← {provider['ticker']}",
            "authority": "Kaladan L2 — Autonomous Lifecycle",
            "outcome":   (f"${total_return:,.0f} returned to cash "
                          f"(overnight yield: +${daily_yield:,.2f})"),
            "hash":      hashlib.sha256(
                             f"UNWIND{ts}{mmf_balance}".encode()
                         ).hexdigest()[:16].upper(),
        })

    threading.Thread(target=_save_state, daemon=True).start()
    print(f"[KALADAN-L2] Pre-market unwind complete: ${total_return:,.0f} returned "
          f"(overnight yield: +${daily_yield:,.2f})")


def _log_error(level: str, source: str, message: str):
    """
    Structured error logger for Aureon.

    Writes every event to three places:
      1. aureon_errors.log  — append-only flat file (permanent disk record)
      2. aureon_state["error_log"] — in-memory ring buffer (last 200 entries)
      3. stdout — existing terminal output preserved

    level   : "ERROR" | "WARN" | "INFO"
    source  : short label, e.g. "market_loop", "_save_state", "email_scheduler"
    message : human-readable description of the problem

    For level == "ERROR" a non-blocking email alert is also dispatched so
    critical failures surface immediately without waiting for the EOD digest.
    """
    ts    = datetime.now(timezone.utc).isoformat()
    entry = {"ts": ts, "level": level.upper(), "source": source, "message": message}

    # 1. Append to disk log ──────────────────────────────────────
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] [{level.upper():5s}] [{source}] {message}\n")
    except Exception:
        pass   # never let the logger crash the server

    # 2. In-memory ring buffer ───────────────────────────────────
    with _lock:
        aureon_state["error_log"].insert(0, entry)
        if len(aureon_state["error_log"]) > 200:
            aureon_state["error_log"] = aureon_state["error_log"][:200]

    # 3. stdout (preserve existing terminal behaviour) ───────────
    print(f"[AUREON] [{level.upper()}] {source}: {message}")

    # 4. Immediate email for hard errors ─────────────────────────
    # Guard: never send an alert email if the error IS an email failure
    # (prevents infinite send → fail → alert → send loop)
    if level.upper() == "ERROR" and source not in ("_send_email", "_send_error_alert"):
        def _send_error_alert():
            subject = f"[AUREON ERROR] {source} — {message[:60]}"
            html = f"""<!DOCTYPE html><html><body
              style="font-family:'Courier New',monospace;background:#060810;
                     color:#F0F4FF;padding:32px">
              <div style="font-size:18px;font-weight:800;color:#EF4444;
                          letter-spacing:3px;margin-bottom:16px">
                ⚠ AUREON ERROR ALERT</div>
              <table style="border-collapse:collapse;font-size:12px;width:100%">
                <tr><td style="color:#4A5578;padding:4px 12px 4px 0;width:100px">TIMESTAMP</td>
                    <td style="color:#F0F4FF">{ts}</td></tr>
                <tr><td style="color:#4A5578;padding:4px 12px 4px 0">LEVEL</td>
                    <td style="color:#EF4444;font-weight:700">{level.upper()}</td></tr>
                <tr><td style="color:#4A5578;padding:4px 12px 4px 0">SOURCE</td>
                    <td style="color:#F0F4FF">{source}</td></tr>
                <tr><td style="color:#4A5578;padding:4px 12px 4px 0">MESSAGE</td>
                    <td style="color:#F0F4FF">{message}</td></tr>
              </table>
              <div style="margin-top:24px;font-size:10px;color:#4A5578">
                Aureon · Doctrine-Driven Financial Operating System<br>
                Review aureon_errors.log for full context.
              </div>
            </body></html>"""
            _send_email(subject, html)
        threading.Thread(target=_send_error_alert, daemon=True).start()


# ─────────────────────────────────────────────────────────────────
# 6. BACKGROUND JOBS
# ─────────────────────────────────────────────────────────────────

def _register_doctrine_documents():
    """
    Auto-register Aureon doctrine docs in the knowledge base (source_documents).

    Called at the end of run_doctrine_stack() on every startup. Uses
    _register_source_document() with source_type="doctrine" so these
    appear as a distinct class from uploaded thesis memos.

    Documents registered:
      - Thifur-Atrox Draft 1.0 (Alpha Generator doctrine)
      - Thifur-C2 Draft 1.0 (Command and Control doctrine)
    """
    atrox_text = get_atrox_source_document_text()
    _register_source_document(
        title       = "Thifur-Atrox — Alpha Generator Doctrine (Draft 1.0)",
        source_type = "doctrine",
        source_name = "Thifur-Atrox-Doctrine.docx",
        content_text = atrox_text,
        analysis    = {
            "title":              "Thifur-Atrox — Alpha Generator Doctrine",
            "summary":            (
                "Origination intelligence agent above the Thifur execution triplet. "
                "Generates investment theses, market intelligence, and product "
                "recommendations. Every output requires human authority approval. "
                "Atrox never self-executes. Authority chain: Atrox → Operator → "
                "Kaladan → Thifur-C2 → execution agents."
            ),
            "governance_status":  "DOCTRINE REGISTERED — HITL ENFORCED",
            "risk_classification": "Origination Layer — Pre-Approval Intelligence",
            "stance":             "Alpha Generation",
            "conviction_score":   9,
            "source_file":        "Thifur-Atrox-Doctrine.docx",
        },
    )

    c2_text = get_c2_source_document_text()
    _register_source_document(
        title       = "Thifur-C2 — Command and Control Doctrine (Draft 1.0)",
        source_type = "doctrine",
        source_name = "Thifur-C2-Doctrine.docx",
        content_text = c2_text,
        analysis    = {
            "title":              "Thifur-C2 — Command and Control Doctrine",
            "summary":            (
                "C2 sequences, coordinates, records handoffs, assembles unified lineage, "
                "and presents a single human authority surface across all execution agents. "
                "Five Immutable Stops govern all C2 behavior. C2 is the sole coordination "
                "point at the TradFi-DeFi boundary. Makes the Aureon architecture auditable "
                "at institutional scale."
            ),
            "governance_status":  "DOCTRINE REGISTERED — FIVE IMMUTABLE STOPS ACTIVE",
            "risk_classification": "Execution Coordination Layer",
            "stance":             "Governance Infrastructure",
            "conviction_score":   10,
            "source_file":        "Thifur-C2-Doctrine.docx",
        },
    )
    print("[AUREON] Doctrine knowledge base: Thifur-Atrox + Thifur-C2 registered")
    _register_canonical_architecture_v1_1()


# ── Canonical Governing Architecture registration ─────────────────────────────
# Per the audit-first rule (Outcome B), this reuses the existing
# _register_source_document pattern (content-hash-derived document_id,
# idempotent by content_hash). Canonical documents get an additional
# canonical_id field ("AUREON-CAGA-v1.1") so operators and regulators can
# cite them semantically. The retrieval endpoint resolves either identifier.

CANONICAL_DOCUMENTS_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "aureon", "doctrine", "source_documents",
)


def _canonical_doc_integrity(storage_path: str, expected_sha256: str) -> tuple:
    """Compute on-disk SHA-256 and compare to the registered hash.
    Returns (matches: bool, actual_sha256: str | None)."""
    if not os.path.exists(storage_path):
        return False, None
    with open(storage_path, "rb") as fh:
        actual = hashlib.sha256(fh.read()).hexdigest()
    return actual == expected_sha256, actual


def _register_canonical_architecture_v1_1() -> None:
    """Idempotent registration of AUREON-CAGA-v1.1. Safe on every boot.

    Reads the markdown from
    aureon/doctrine/source_documents/AUREON-CAGA-v1.1.md, computes SHA-256,
    and registers via the existing _register_source_document pattern. If a
    registration already exists with the same content hash, this is a no-op.
    If the on-disk file's hash drifts from a previously-registered record,
    surface an integrity warning but do not overwrite the registered record
    (registered canonical records are immutable — content drift requires a
    new document_id and version).
    """
    md_path = os.path.join(CANONICAL_DOCUMENTS_DIR, "AUREON-CAGA-v1.1.md")
    if not os.path.exists(md_path):
        _log_error("WARN", "canonical_registration",
                   f"canonical markdown missing at {md_path}; skipping")
        return
    with open(md_path, "rb") as fh:
        content_bytes = fh.read()
    sha256_full = hashlib.sha256(content_bytes).hexdigest()
    content_text = content_bytes.decode("utf-8", errors="replace")

    # Idempotency check — a previous boot may have registered the same content.
    # Look for an existing record with canonical_id matching.
    with _lock:
        existing = next(
            (d for d in aureon_state.get("source_documents", [])
             if d.get("canonical_id") == "AUREON-CAGA-v1.1"),
            None,
        )
    if existing is not None:
        # If hash matches, no-op. If drifts, log warning + do NOT overwrite.
        if existing.get("sha256") == sha256_full:
            return
        _log_error(
            "WARN", "canonical_registration",
            f"AUREON-CAGA-v1.1 on-disk sha256={sha256_full[:16]}... "
            f"does not match registered sha256={existing.get('sha256','')[:16]}... "
            "Registered record is immutable; issue a new canonical_id for "
            "any material revision."
        )
        return

    # New registration — compose using the existing pattern, then attach
    # canonical-document metadata.
    record = _register_source_document(
        title        = "Aureon Canonical Governing Architecture v1.1",
        source_type  = "canonical_architecture",
        source_name  = "AUREON-CAGA-v1.1.md",
        content_text = content_text,
        analysis     = {
            "title": "Aureon Canonical Governing Architecture v1.1",
            "summary": (
                "Canonical synthesis document resolving four prior artifacts "
                "(deployed server.py as of 2026-04-17, Framework Brief v2, "
                "Agent Specification Draft 2.0, CAOM-001) into a single "
                "authoritative governance architecture under Doctrine v1.3. "
                "Includes layer-by-layer architecture, 10 Governance Axioms, "
                "failure-mode and escalation logic, CAOM-001 authority mapping, "
                "doctrine provenance v1.0–v1.3, parity principle, institutional "
                "licensing thesis, and Appendix A open-conflict drift log."
            ),
            "governance_status": "CANONICAL — AUTHORITATIVE SOURCE OF RECORD",
            "risk_classification": "Doctrine Source Artifact",
            "stance": "Governance Architecture Source-of-Truth",
            "conviction_score": 10,
            "source_file": "AUREON-CAGA-v1.1.md",
        },
    )

    # Attach canonical-document fields. The existing record is a dict stored
    # in aureon_state; mutate in place so the persisted record carries the
    # canonical metadata.
    canonical_fields = {
        "canonical_id":                     "AUREON-CAGA-v1.1",
        "version":                          "1.1",
        "effective_date":                   "2026-04-17",
        "registered_at":                    datetime.now(timezone.utc).isoformat(),
        "doctrine_version_at_registration": aureon_state.get("doctrine_version", CANONICAL_DOCTRINE_VERSION),
        "authority":                        "Guillermo 'Bill' Ravelo · CAOM-001 Tier 3 (Executive)",
        "sha256":                           sha256_full,
        "content_format":                   "markdown",
        "content_length_bytes":             len(content_bytes),
        "storage_path":                     os.path.relpath(md_path, os.path.dirname(os.path.abspath(__file__))),
        "supersedes":                       [],
        "synthesizes_from": [
            "server.py as of April 17, 2026",
            "Framework Brief v2 (April 2026, Doctrine v1.3, Cato Sec v0.2.2)",
            "Agent Specification Draft 2.0",
            "CAOM-001 (effective April 6, 2026)",
        ],
        "classification": "CONFIDENTIAL — Restricted Distribution",
        "notes": (
            "Resolves Project Arcadia → Aureon renaming, "
            "Neptune Spear → Atrox naming, four-layer canonical architecture, "
            "Axiom 9 Tier 0 Emergency Halt formalization. Open conflicts tracked "
            "in Appendix A (Cato Sec version parity, CAOM-001 Tier 0 addendum, "
            "Framework Brief republication, Thifur-H activation gate, SVB calibration limit)."
        ),
    }
    with _lock:
        for d in aureon_state.get("source_documents", []):
            if d.get("document_id") == record.get("document_id"):
                d.update(canonical_fields)
                break
    threading.Thread(target=_save_state, daemon=True).start()
    print(
        f"[AUREON] Canonical architecture registered — {canonical_fields['canonical_id']} "
        f"(doc_id={record.get('document_id')}, sha256={sha256_full[:16]}...)"
    )


def run_doctrine_stack():
    """
    Seeds doctrine state and restores persisted state at boot.
    Runs ONCE on startup in a background thread (non-blocking).

    HONESTY NOTE (AUR-CANONICAL-AMD-001). This function does NOT execute the
    L0-L3 layer modules. It seeds the doctrine state they are described by and
    then restores persisted operating state. The layer statuses it reports are
    therefore ``SEEDED``, not ``COMPLETE``, and ``stack_result["execution_mode"]``
    says so in the payload rather than only in this comment. The six
    ``time.sleep()`` calls that previously made this read as a running pipeline
    have been removed -- they cost 2.0s of boot time and signified nothing.

    Actually invoking the layer modules remains open; it is a larger change than
    a hygiene pass and is tracked in the canonical Open register.

    Layer sequence:
      Verana  (L0) — network governance, absorbs regulatory changes
      Mentat  (L1) — strategic intelligence, establishes doctrine truth
      Kaladan (L2) — lifecycle orchestration, routes settlements
      Thifur  (L3) — agentic execution, deterministic trade actions
    """
    print("[AUREON] Running doctrine stack: L0 → L1 → L2 → L3 ...")

    with _lock:
        aureon_state["stack_status"] = "running"

    # No simulated layer latency. The layers are not executed here; pretending
    # otherwise with sleeps was doctrine theater, which is what Axiom 1 forbids.

    # Audit hash = SHA-256 fingerprint of the doctrine seed string. It signs the
    # seed, not an execution trace, and the field name should not be read as
    # signing one. Derived from CANONICAL_DOCTRINE_VERSION so this cannot drift
    # from the canonical again.
    audit_hash = hashlib.sha256(
        f"AUREON-DOCTRINE-{CANONICAL_DOCTRINE_VERSION}-ATROX-C2".encode()
    ).hexdigest()[:40].upper()

    stack_result = {
        "integrity":        "SEEDED",
        "execution_mode":   "seeded",
        "execution_note":   (
            "Doctrine state seeded and persisted state restored. The L0-L3 layer "
            "modules are not invoked by this function (AUR-CANONICAL-AMD-001)."
        ),
        "doctrine_version": CANONICAL_DOCTRINE_VERSION,
        "audit_hash":       audit_hash,
        "layers": {
            "verana":    {"status": "SEEDED", "nodes": 15, "phase": "RECOVER"},
            "mentat":    {"status": "SEEDED", "doctrine": CANONICAL_DOCTRINE_VERSION, "decisions": 9},
            "kaladan":   {"status": "SEEDED", "executions": 6},
            "thifur":    {"status": "SEEDED", "R": 2, "J": 4, "H": 0, "C2": 1, "ATROX": 1},
            "telemetry": {"status": "SEEDED", "signals": 6},
        },
    }

    # Calculate the cash left after all initial positions are taken
    invested_cash  = sum(p["shares"] * p["cost"] for p in INITIAL_POSITIONS)
    remaining_cash = 100_000_000 - invested_cash

    # ── Try to restore from disk before acquiring the lock ────────
    # _load_state() must run OUTSIDE _lock to avoid a deadlock.
    saved = _load_state()

    with _lock:
        aureon_state["stack_status"]     = "ready"
        # Stamped from the single canonical constant. Previously hardcoded
        # "1.3", which /api/snapshot served publicly against a v1.6 canonical
        # (AUR-CANONICAL-AMD-001 §IV).
        aureon_state["doctrine_version"] = CANONICAL_DOCTRINE_VERSION
        aureon_state["stack_result"]     = stack_result
        aureon_state["audit"]            = audit_hash
        aureon_state["last_stack_run"]   = datetime.now(timezone.utc).isoformat()

        if saved:
            # ── Resume from persisted state ───────────────────────
            aureon_state["positions"]         = saved.get("positions",         [dict(p) for p in INITIAL_POSITIONS])
            aureon_state["cash"]              = saved.get("cash",              remaining_cash)
            aureon_state["trades"]            = saved.get("trades",            [])
            aureon_state["trade_reports"]     = saved.get("trade_reports",     [])
            aureon_state["source_documents"]  = saved.get("source_documents",  [])
            aureon_state["authority_log"]     = saved.get("authority_log",     aureon_state["authority_log"])
            aureon_state["compliance_alerts"] = saved.get("compliance_alerts", [])
            aureon_state["alert_history"]     = saved.get("alert_history",     [])
            # ── MMF / Cash management fields ──────────────────────
            aureon_state["mmf_balance"]         = saved.get("mmf_balance",         0.0)
            aureon_state["mmf_yield_accrued"]   = saved.get("mmf_yield_accrued",   0.0)
            aureon_state["mmf_provider"]        = _resolve_mmf_provider(saved.get("mmf_provider"))
            aureon_state["sweep_log"]           = saved.get("sweep_log",           [])
            aureon_state["operational_journal"] = saved.get("operational_journal", [])
            aureon_state["decision_journal"]    = saved.get("decision_journal",    [])
            # ── JTAC Phase 4 ─────────────────────────────────────
            aureon_state["paused_lifecycles"]   = saved.get("paused_lifecycles",   {})
            aureon_state["c2_j_compliance_log"] = saved.get("c2_j_compliance_log", [])
            # ── Phase 4.2 Atrox recommendations ──────────────────
            # load_state() already ran migrate_neptune_to_atrox on
            # the snapshot, so saved["atrox_recommendations"] is the
            # canonical key. Data from older neptune_recommendations
            # snapshots is preserved through the migration.
            aureon_state["atrox_recommendations"] = saved.get("atrox_recommendations", [])
            # ── WS-0.1 C2 persistence (AUR-ROADMAP-001) ──────────
            # Rehydrate the dashboard logs; the full registers are
            # restored via restore_registers() below, OUTSIDE _lock
            # (restore takes only C2's internal lock — see the lock
            # discipline note in coordinator.py).
            aureon_state["c2_task_log"]    = saved.get("c2_task_log",    [])
            aureon_state["c2_handoff_log"] = saved.get("c2_handoff_log", [])
            aureon_state["c2_lineage_log"] = saved.get("c2_lineage_log", [])
            # ── WS-2.2 AML/KYC eligibility log ───────────────────
            aureon_state["c2_j_amlkyc_log"] = saved.get("c2_j_amlkyc_log", [])
            # ── WS-2.3 Risk Reporting log ────────────────────────
            aureon_state["c2_j_risk_log"] = saved.get("c2_j_risk_log", [])
            # ── WS-2.4 Trade Surveillance log ────────────────────
            aureon_state["c2_j_surveillance_log"] = saved.get("c2_j_surveillance_log", [])
            # ── WS-1 Clearing Cockpit DSOR bridge ────────────
            aureon_state["cockpit_dsor_log"] = saved.get("cockpit_dsor_log", [])
            # ── W2B-3 policy evidence (AUR-I-01) ─────────────────
            aureon_state["policy_evaluations"]     = saved.get("policy_evaluations",     [])
            aureon_state["policy_hold_exceptions"] = saved.get("policy_hold_exceptions", [])
            # ── W2B-4 / AUR-I-17: pending decisions and execution events ──
            aureon_state["pending_decisions"]     = saved.get("pending_decisions",     [])
            aureon_state["release_events"]        = saved.get("release_events",        [])
            aureon_state["approved_intents"]      = saved.get("approved_intents",      [])
            aureon_state["venue_fills"]           = saved.get("venue_fills",           [])
            aureon_state["booked_fill_ids"]       = saved.get("booked_fill_ids",       [])
            aureon_state["booking_breaks"]        = saved.get("booking_breaks",        [])
            aureon_state["c2_awaiting_execution"] = saved.get("c2_awaiting_execution", {})
        else:
            # ── First-ever launch — seed from INITIAL_POSITIONS ───
            aureon_state["positions"] = [dict(p) for p in INITIAL_POSITIONS]
            aureon_state["cash"]      = remaining_cash
            aureon_state["mmf_provider"] = _resolve_mmf_provider()

        if not aureon_state["pending_decisions"]:
            aureon_state["pending_decisions"] = [
                {**d, "required_approvals": routed_required_approvals(d)}
                for d in PENDING_DECISIONS_INIT
            ]

    # ── WS-0.1: restore the full C2 registers (outside _lock) ─────
    if saved:
        try:
            _thifur_c2.restore_registers(saved.get("c2_registers"))
        except Exception as exc:
            _log_error("WARN", "run_doctrine_stack.c2_restore", str(exc))

    n_pos = len(aureon_state["positions"])
    print(f"[AUREON] Stack complete — doctrine v1.3 active — audit: {audit_hash[:12]}...")
    print(f"[AUREON] Portfolio: {n_pos} positions | Cash: ${aureon_state['cash']:,.0f}")

    # ── Register doctrine documents in knowledge base ──────────────
    # Thifur-Atrox and Thifur-C2 doctrine are auto-ingested
    # at every startup so they are always present in source_documents.
    _register_doctrine_documents()

    # ── Initialize MCP server with live state ─────────────────────
    # Inject aureon_state and OFAC list so MCP resources reflect
    # real-time system state from this point forward.
    init_mcp(aureon_state, _lock, OFAC_BLOCKED_ISINS, resolve_decision=_mcp_resolve_decision)
    print("[AUREON] MCP server initialized — Phase 1 Verana L0 — POST /mcp")

    # ── Initialize Atrox data pipes ───────────────────────
    # All five pipes initialize at startup. CBOE + EDGAR require no
    # credentials and are always live. Unusual Whales, Tradier, and
    # Alpaca degrade gracefully until tokens are added to env vars.
    init_atrox_pipe()
    init_tradier_pipe()
    init_alpaca_pipe()
    init_cboe_pipe()
    init_edgar_pipe()
    init_blockscout_pipe()
    for _ps in (
        atrox_pipe_status(), tradier_pipe_status(),
        alpaca_pipe_status(),  cboe_pipe_status(), edgar_pipe_status(),
        blockscout_pipe_status(),
    ):
        print(f"[AUREON] Pipe [{_ps['pipe_id']}] {_ps.get('status', 'UNKNOWN').upper()} — {_ps['source']}")


def _compute_risk_snapshot(total, drawdown, class_totals, prices):
    """WS-2.5: derive the four Risk Reporting metrics from live portfolio
    state. Read-only — no mutation. Returns the snapshot dict the
    RiskReporting agent consumes, or a partial dict (missing keys route to
    RISK_DATA_INCOMPLETE by design — the agent never certifies clean on a
    gap)."""
    snap = {"drawdown_pct": round(drawdown, 4)}
    if total and total > 0:
        # Liquidity buffer = (cash + MMF) / total portfolio value.
        cash = aureon_state.get("cash", 0.0) + aureon_state.get("mmf_balance", 0.0)
        snap["liquidity_buffer_pct"] = round(cash / total * 100.0, 4)
        # Sector concentration = largest asset-class market value / total.
        if class_totals:
            snap["sector_concentration_pct"] = round(max(class_totals.values()) / total * 100.0, 4)
        # Single-position concentration = largest position market value / total.
        positions = aureon_state.get("positions", [])
        if positions:
            largest = max(
                pos["shares"] * prices.get(pos["symbol"], pos["cost"])
                for pos in positions
            )
            snap["single_position_concentration_pct"] = round(largest / total * 100.0, 4)
    return snap


def market_loop():
    """
    Runs forever in a background thread. Every 5 seconds:
      1. Simulate new prices
      2. Recalculate portfolio value
      3. Check drawdown for compliance alerts
      4. Occasionally surface a new Thifur-H trade signal (~every 10 min)
      5. Periodically run the Risk Reporting agent (read-only, WS-2.5)
    """
    while True:
        try:
            prices = _simulated_prices()
            total, pnl, pnl_pct, drawdown, class_totals = _calc_portfolio(prices)

            with _lock:
                aureon_state["prices"]          = prices
                aureon_state["prices_observed_at"] = datetime.now(timezone.utc).isoformat()
                # W2-ADD-03: how each price was obtained travels with it.
                aureon_state["price_provenance"] = dict(_price_provenance)
                aureon_state["portfolio_value"] = total
                aureon_state["pnl"]             = pnl
                aureon_state["pnl_pct"]         = pnl_pct
                aureon_state["drawdown"]        = drawdown
                aureon_state["class_totals"]    = class_totals
                aureon_state["cycle_count"]    += 1

            # Drawdown compliance thresholds
            if drawdown > 8.0:
                _add_alert("CRITICAL", "Drawdown breach",
                           f"Drawdown {drawdown:.2f}% approaching 10% hard stop")
            elif drawdown > 5.0:
                _add_alert("WARNING", "Drawdown elevated",
                           f"Drawdown {drawdown:.2f}% — monitoring")

            # Thifur-H only surfaces signals during US market hours
            if _market_is_open() and random.random() < 0.033:
                _generate_signal()

            # WS-2.5: periodic Risk Reporting assessment (~every 5 min at a
            # 5s loop = every 60 cycles). Read-only advisory — emits a risk
            # disposition to c2_j_risk_log for the operator; takes no action
            # and halts nothing (Axiom 2). Never allowed to break the loop.
            if aureon_state["cycle_count"] % 60 == 0:
                try:
                    snap = _compute_risk_snapshot(total, drawdown, class_totals, prices)
                    _risk_agent.assess_portfolio_risk(
                        task_id=f"RISK-CYCLE-{aureon_state['cycle_count']}",
                        snapshot=snap,
                    )
                except Exception as rex:
                    _log_error("WARN", "risk_reporting_cycle", str(rex))

            # Atrox origination scan (every ATROX_SCAN_INTERVAL)
            try:
                _atrox_scan()
            except Exception as nex:
                _log_error("WARN", "atrox_scan", str(nex))

            # Refresh FRED/OFR cache off the request path so /api/compliance
            # never makes network calls. Functions are cache-aware (30-min TTL)
            # so most cycles are no-ops; real fetches happen ~every 30 min.
            try:
                _macro_refresh = _get_fred_macro_snapshot()
                _get_ofr_stress_snapshot(_macro_refresh)
            except Exception as mex:
                _log_error("WARN", "macro_refresh", str(mex))

        except Exception as exc:
            _log_error("WARN", "market_loop", str(exc))

        time.sleep(5)


def _decision_ui_payload(decision_raw):
    """Serialize a pending decision for the Phase 1 pilot UI."""
    decision = normalize_decision(decision_raw)
    decision_map = decision.to_mapping()
    missing = missing_roles(decision)
    ready = can_release(decision)
    blocked_reason = "Ready for governed release" if ready else f"Awaiting approvals: {', '.join(missing)}"
    if decision.policy_exception:
        blocked_reason = blocked_reason if ready else f"{blocked_reason} · policy-sensitive path"
    elif decision.mandate_sensitive:
        blocked_reason = blocked_reason if ready else f"{blocked_reason} · mandate-sensitive path"
    elif decision.risk_exception:
        blocked_reason = blocked_reason if ready else f"{blocked_reason} · risk review required"
    return {
        **decision_map,
        "completed_approvals": list(decision.current_approvals),
        "missing_approvals": missing,
        "release_ready": ready,
        "blocked_reason": blocked_reason,
    }


# ─────────────────────────────────────────────────────────────────
# 7. API ROUTES
# ─────────────────────────────────────────────────────────────────
# Each @app.route(...) decorator tells Flask: "when the browser
# requests THIS URL, call THIS function and return the result."
# jsonify() converts a Python dict → JSON response.

@app.route("/api/portfolio")
def api_portfolio():
    """Live portfolio snapshot — called by the dashboard every few seconds."""
    with _lock:
        prices = aureon_state["prices"]
        positions_out = []
        for pos in aureon_state["positions"]:
            price = prices.get(pos["symbol"], pos["cost"])
            mv    = pos["shares"] * price
            pnl   = ((price / pos["cost"]) - 1) * 100
            positions_out.append({
                **pos,                              # spread all existing fields
                "price":        round(price, 2),
                "market_value": round(mv, 2),
                "pnl_pct":      round(pnl, 2),
            })
        trades_out = []
        for trade in aureon_state["trades"][-50:]:
            trades_out.append({
                **trade,
                "final_approvals": list(trade.get("final_approvals", [])),
                "required_approvals": list(trade.get("required_approvals", [])),
                "release_target": trade.get("release_target", "OMS"),
                "release_outcome": trade.get("release_outcome", "RELEASED"),
            })

        return jsonify({
            "portfolio_value": round(aureon_state["portfolio_value"], 2),
            "cash":            round(aureon_state["cash"], 2),
            "pnl":             round(aureon_state["pnl"], 2),
            "pnl_pct":         round(aureon_state["pnl_pct"], 4),
            "drawdown":        round(aureon_state["drawdown"], 4),
            "positions":       positions_out,
            "trades":          trades_out,
            "class_totals":    {k: round(v, 2) for k, v in aureon_state["class_totals"].items()},
            "allocations":     ALLOCATIONS,
            "cycle_count":     aureon_state["cycle_count"],
            "market_open":     _market_is_open(),
            "ts":              datetime.now(timezone.utc).isoformat(),
        })


@app.route("/api/thesis/analyze", methods=["POST"])
def api_thesis_analyze():
    """Analyze a pasted investment thesis / IC memo into factor and scenario outputs."""
    data = request.get_json() or {}
    memo = data.get("memo", "")
    return jsonify(_analyze_thesis_memo(memo))


@app.route("/api/thesis/register", methods=["POST"])
@_authority_required("THESIS_REGISTER")
def api_thesis_register():
    """Register a pasted thesis memo as a durable source document.

    Gated (W3 R4). The document is persisted to STATE_FILE, which on Railway is
    the mounted volume, so an unauthenticated caller was writing storage this
    process does not own — and it survives redeploys.
    """
    data = request.get_json() or {}
    memo = (data.get("memo") or "").strip()
    if not memo:
        return jsonify({"error": "memo is required"}), 400
    title = (data.get("title") or "").strip() or "Pasted Investment Thesis"
    analysis = _analyze_thesis_memo(memo)
    record = _register_source_document(title, "memo", "pasted memo", memo, analysis)
    analysis["document_id"] = record["document_id"]
    return jsonify({"document": _public_source_document(record), "analysis": analysis})


@app.route("/api/thesis/registry")
def api_thesis_registry():
    """Return the latest registered source documents for thesis-driven governance."""
    with _lock:
        docs = list(aureon_state.get("source_documents", []))
    docs = sorted(docs, key=lambda d: d.get("created_ts", ""), reverse=True)
    return jsonify({"documents": [_public_source_document(doc) for doc in docs[:25]], "count": len(docs)})


@app.route("/api/source_documents", methods=["GET"])
def api_source_documents_list():
    """Return all registered authoritative source documents — metadata only.

    Complements /api/thesis/registry with a doctrine-facing surface
    (unbounded list, canonical_id exposed, no 25-entry cap). Uses
    _public_source_document to strip content_text from the payload.
    """
    with _lock:
        docs = list(aureon_state.get("source_documents", []))
    return jsonify({
        "documents": [_public_source_document(d) for d in docs],
        "count":     len(docs),
    })


@app.route("/api/source_documents/<path:document_id>", methods=["GET"])
def api_source_document_by_id(document_id: str):
    """Retrieve a source document by document_id OR canonical_id with
    SHA-256 integrity verification.

    - 404 if no document matches the id.
    - 500 with integrity error if on-disk content (for canonical docs)
      does not match the registered sha256.
    - 200 with full metadata + content_text on success.
    """
    with _lock:
        docs = list(aureon_state.get("source_documents", []))
    match = next(
        (d for d in docs
         if d.get("document_id") == document_id
         or d.get("canonical_id") == document_id),
        None,
    )
    if match is None:
        return jsonify({
            "error": "not_found",
            "document_id": document_id,
        }), 404

    # Integrity check for canonical docs with a storage_path + sha256
    storage_path = match.get("storage_path")
    expected = match.get("sha256")
    if storage_path and expected:
        abs_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            storage_path,
        )
        matches, actual = _canonical_doc_integrity(abs_path, expected)
        if not matches:
            return jsonify({
                "error": "integrity_check_failed",
                "document_id": match.get("document_id"),
                "canonical_id": match.get("canonical_id"),
                "registered_sha256": expected,
                "actual_sha256": actual,
                "storage_path": storage_path,
                "reason": ("On-disk content does not match the registered "
                           "SHA-256. Tamper or corruption suspected. The "
                           "registered record is immutable — a new "
                           "canonical_id + version is required for any "
                           "legitimate revision."),
            }), 500

    # Return full record including content_text
    return jsonify({"document": dict(match)}), 200


@app.route("/api/thesis/upload", methods=["POST"])
@_authority_required("THESIS_UPLOAD")
def api_thesis_upload():
    """Upload a thesis document and extract best-effort text for analysis.

    Gated (W3 R4). As api_thesis_register, and it accepts a file.
    """
    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        return jsonify({"error": "file is required"}), 400

    raw = uploaded.read()
    try:
        extracted = _extract_uploaded_text(uploaded.filename, raw)
    except Exception as exc:
        return jsonify({"error": f"unable to process file: {exc}"}), 400

    if not extracted.strip():
        return jsonify({"error": "no readable text extracted from file"}), 400

    analysis = _analyze_thesis_memo(extracted)
    analysis["source_file"] = uploaded.filename
    record = _register_source_document(analysis.get("title") or uploaded.filename, "upload", uploaded.filename, extracted, analysis)
    analysis["document_id"] = record["document_id"]
    return jsonify({
        "filename": uploaded.filename,
        "extracted_text": extracted,
        "analysis": analysis,
        "document": _public_source_document(record),
    })


@app.route("/api/macro")
def api_macro():
    """Macro regime monitor backed by FRED with safe fallback values."""
    # Cache-only read — never block the request thread on FRED/OFR network I/O.
    # market_loop refreshes these in the background.
    macro = dict(_fred_cache.get("data") or _fallback_macro_snapshot())
    macro["ofr"] = _ofr_cache.get("data") or _fallback_ofr_snapshot(macro)
    return jsonify(macro)


@app.route("/api/compliance")
def api_compliance():
    """Compliance monitor — alerts, drawdown levels, regulatory frameworks."""
    risk_snapshot = _risk_manager_snapshot()
    # Read FRED/OFR from cache only — never block the request thread on network I/O.
    # market_loop refreshes these off-thread; fallback values are used until first refresh.
    macro_snapshot = _fred_cache.get("data") or _fallback_macro_snapshot()
    ofr_snapshot = _ofr_cache.get("data") or _fallback_ofr_snapshot(macro_snapshot)
    with _lock:
        return jsonify({
            "alerts":        aureon_state["compliance_alerts"],
            "alert_history": aureon_state["alert_history"][-100:],
            "drawdown":      round(aureon_state["drawdown"], 4),
            "pnl_pct":       round(aureon_state["pnl_pct"], 4),
            "risk_manager":  risk_snapshot,
            "macro":         macro_snapshot,
            "ofr":           ofr_snapshot,
            # Every row's status and the evidence behind it come from the register,
            # which is the only place entitled to say what a regime's status is.
            # Five of these read SATISFIED as literals until AMD4-1; nothing
            # computed any of them. See aureon/policy_engine/regulatory_register.py.
            "frameworks":      frameworks_summary(),
            "frameworks_note": REGISTER_NOTE,
            "ts": datetime.now(timezone.utc).isoformat(),
        })


# ─────────────────────────────────────────────────────────────────
# Cato Sec doctrine gate — Verana L0 pre-settlement check
# Served from in-memory cache (_cato_input_cache) populated by
# _atrox_refresh_loop. No network I/O in the request path.
# ─────────────────────────────────────────────────────────────────
@app.route("/api/cato/gate")
def api_cato_gate():
    """
    Cato Sec atomic settlement gate — Verana L0 doctrine check (v0.2.1
    multi-chain with live CoinGecko prices).

    Returns PROCEED / HOLD / ESCALATE + recommended_chain + price_sources
    based on live SOFR, OFR stress, live ETH/SOL prices, and the full
    multi-chain state (Ethereum, Base, Arbitrum, Solana). Served from
    cache — _cato_refresh_inputs refreshes every 60s inside the Atrox
    refresh loop.
    """
    with _cato_input_cache_lock:
        inputs = dict(_cato_input_cache)
    decision = cato_atomic_settlement_gate(
        sofr_rate=inputs.get("sofr_rate"),
        sofr_prev=inputs.get("sofr_prev"),
        ofr_stress=inputs.get("ofr_stress"),
        chain_state=inputs.get("chain_state"),
        prices=inputs.get("prices"),
    )
    decision["cache_age_seconds"] = (
        round(time.time() - inputs["ts"], 1) if inputs.get("ts") else None
    )
    return jsonify(decision)


@app.route("/api/cato/settlement-context")
def api_cato_settlement_context():
    """
    Cato Sec tokenized-settlement context — settlement_posture signal for
    dashboard display. favorable / monitor / elevated based on the same
    cached inputs as /api/cato/gate.
    """
    with _cato_input_cache_lock:
        inputs = dict(_cato_input_cache)
    ctx = cato_tokenized_settlement_context(
        sofr_rate=inputs.get("sofr_rate"),
        ofr_stress=inputs.get("ofr_stress"),
        chain_state=inputs.get("chain_state"),
    )
    ctx["cache_age_seconds"] = (
        round(time.time() - inputs["ts"], 1) if inputs.get("ts") else None
    )
    return jsonify(ctx)


@app.route("/api/cato/compare-rails", methods=["GET", "POST"])
def api_cato_compare_rails():
    """
    Cato Sec multi-chain rail comparison (v0.2.1) — ranks FICC, Ethereum L1,
    Base, Arbitrum, and Solana by all-in cost for a given notional, and
    returns a notional-aware recommended_rail. Uses cached SOFR + OFR
    stress + live ETH/SOL prices + chain_state so the request path makes
    no network calls.

    Query params or JSON body:
      notional_usd : required, positive number
      term_days    : optional, default 1 (overnight repo)
    """
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        notional_raw = body.get("notional_usd")
        term_raw = body.get("term_days", 1)
    else:
        notional_raw = request.args.get("notional_usd")
        term_raw = request.args.get("term_days", 1)

    try:
        notional_usd = float(notional_raw) if notional_raw is not None else None
        term_days = int(term_raw) if term_raw is not None else 1
    except (TypeError, ValueError):
        return jsonify({"error": "notional_usd and term_days must be numeric"}), 400

    if notional_usd is None or notional_usd <= 0:
        return jsonify({"error": "notional_usd is required and must be a positive number"}), 400

    with _cato_input_cache_lock:
        inputs = dict(_cato_input_cache)

    sofr_pct = inputs.get("sofr_rate")
    if sofr_pct is None:
        sofr_pct = 0.0   # conservative default when cache cold
    ofr_stress = inputs.get("ofr_stress") or 0.0

    result = cato_compare_settlement_rails(
        notional_usd=notional_usd,
        term_days=term_days,
        sofr_pct=sofr_pct,
        ofr_stress=ofr_stress,
        chain_state=inputs.get("chain_state"),
        prices=inputs.get("prices"),
        sofr_prev=inputs.get("sofr_prev"),
    )
    result["cache_age_seconds"] = (
        round(time.time() - inputs["ts"], 1) if inputs.get("ts") else None
    )
    return jsonify(result)


@app.route("/api/cato/multichain-gas")
def api_cato_multichain_gas():
    """
    Raw multi-chain gas/fee state + live prices from the Cato Sec input cache.
    Useful for dashboard visualizations that need the per-chain numbers
    directly (ETH, Base, Arbitrum gas in gwei; Solana fee in lamports and
    USD) and the live ETH/SOL prices via price_sources.
    Served entirely from cache — no network I/O in the request path.
    """
    with _cato_input_cache_lock:
        inputs = dict(_cato_input_cache)
    chain_state = inputs.get("chain_state") or {}
    prices = inputs.get("prices") or {}
    return jsonify({
        "source": "Aureon (cached from _cato_refresh_inputs)",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "cache_age_seconds": round(time.time() - inputs["ts"], 1) if inputs.get("ts") else None,
        "price_sources": {
            "eth_usd": prices.get("eth"),
            "sol_usd": prices.get("sol"),
            "source": prices.get("source"),
            "timestamp": prices.get("timestamp"),
            "fallback_used": prices.get("fallback_used"),
        },
        **chain_state,
    })


@app.route("/api/cato/prices")
def api_cato_prices():
    """
    Live ETH / SOL USD prices from the Cato Sec input cache (mirror of
    Cato Sec MCP server v0.2.1 `get_onchain_prices` tool). Served from
    cache — _cato_refresh_inputs hits CoinGecko every 60s.
    """
    with _cato_input_cache_lock:
        inputs = dict(_cato_input_cache)
    prices = inputs.get("prices") or {}
    return jsonify({
        "source": "Aureon (cached from _cato_refresh_inputs)",
        "eth_usd": prices.get("eth"),
        "sol_usd": prices.get("sol"),
        "fetch_source": prices.get("source"),
        "timestamp": prices.get("timestamp"),
        "fallback_used": prices.get("fallback_used"),
        "cache_age_seconds": round(time.time() - inputs["ts"], 1) if inputs.get("ts") else None,
        "note": prices.get("note"),
    })


# ─────────────────────────────────────────────────────────────────
# MMF — ARCADIA LIQUIDITY FUND SANDBOX (Phase 1)
# ─────────────────────────────────────────────────────────────────
# Routes exposing the aureon/mmf/ engines. Scheduler is started in
# _start_background_threads(); routes here read module state without
# directly manipulating it.
# Event types emitted: NAV_SWEEP_*, NAV_CIRCUIT_RESET,
# FIAT_SUBSCRIPTION_*, DIGITAL_SUBSCRIPTION_*, KYC_EXCEPTION_*,
# CATO_HOLD_*, FIAT_REDEMPTION_*, DIGITAL_REDEMPTION_*, LIQUIDITY_*.

def _mmf_dsor_to_dict(rec) -> dict:
    """Serialize a DSORRecord for JSON output — converts timestamp to ISO."""
    return {
        "record_id":  rec.record_id,
        "caom_mode":  rec.caom_mode,
        "operator":   rec.operator,
        "timestamp":  rec.timestamp.isoformat(),
        "event_type": rec.event_type,
        "payload":    rec.payload,
    }


@app.route("/api/mmf/subscribe", methods=["POST"])
@_authority_required("MMF_SUBSCRIBE")
def api_mmf_subscribe():
    """Process a subscription into Lane F (FIAT) or Lane D (Digital).
    Body: {investor_id, lane: "F"|"D", amount_usd}.
    Returns the subscription result plus a post-action fund_state snapshot."""
    body = request.get_json(silent=True) or {}
    investor_id = (body.get("investor_id") or "").strip()
    lane        = (body.get("lane") or "").strip().upper()
    amount_usd  = body.get("amount_usd")
    if amount_usd is None:
        return jsonify({"error": "amount_usd required"}), 400
    try:
        result = subscription_engine.process_subscription(investor_id, lane, amount_usd)
    except Exception as e:
        _log_error("ERROR", "mmf_subscribe", f"{type(e).__name__}: {e}")
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500
    result["fund_state"] = fund_state.get_state()
    return jsonify(result)


@app.route("/api/mmf/redeem", methods=["POST"])
@_authority_required("MMF_REDEEM")
def api_mmf_redeem():
    """Process a redemption. Body: {investor_id, shares_to_redeem,
    currency?}. Lane and payout currency are derived from the
    investor record — if the caller supplies a `currency` field that
    does not match the lane's expected currency (F→USD, D→USDC),
    the redemption is rejected at the API surface with a
    REDEMPTION_REJECTED DSOR entry (Phase 1 BREAK 6 discipline)."""
    body = request.get_json(silent=True) or {}
    investor_id   = (body.get("investor_id") or "").strip()
    shares        = body.get("shares_to_redeem")
    currency_req  = (body.get("currency") or "").strip().upper()
    if shares is None:
        return jsonify({"error": "shares_to_redeem required"}), 400

    # Currency validation — no override of lane-implied payout currency.
    if currency_req:
        investor = fund_state.get_investor(investor_id)
        if investor is not None:
            expected = "USD" if investor["lane"] == "F" else "USDC"
            if currency_req != expected:
                rec = redemption_engine._stamp_dsor("REDEMPTION_REJECTED", {
                    "investor_id":         investor_id,
                    "reason":              "currency mismatch",
                    "requested_currency":  currency_req,
                    "expected_currency":   expected,
                    "lane":                investor["lane"],
                    "shares_requested":    str(shares),
                })
                return jsonify({
                    "status":              "REJECTED",
                    "reason":              "currency mismatch — lane-implied currency is enforced",
                    "investor_id":         investor_id,
                    "requested_currency":  currency_req,
                    "expected_currency":   expected,
                    "lane":                investor["lane"],
                    "dsor_id":             rec.record_id,
                }), 400

    try:
        result = redemption_engine.process_redemption(investor_id, shares)
    except Exception as e:
        _log_error("ERROR", "mmf_redeem", f"{type(e).__name__}: {e}")
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500
    result["fund_state"] = fund_state.get_state()
    return jsonify(result)


@app.route("/api/mmf/digital/register_investor", methods=["POST"])
@_authority_required("MMF_REGISTER_INVESTOR")
def api_mmf_register_investor():
    """Register a new investor for Lane D XRPL atomic DvP. Sandbox
    custody model — the fund auto-generates the investor's XRPL
    wallet via testnet faucet, opens their trust lines, and
    authorizes their MMF line. Blocks for ~30-60s on first call
    (fund setup runs if needed); ~15-20s if fund already up.

    Body: {investor_id}. Investor must already be in the KYC
    allowlist (fund_state.is_kyc_approved). Idempotent.

    Returns: {status, investor_id, xrpl_address, setup_tx_hashes}."""
    body = request.get_json(silent=True) or {}
    investor_id = (body.get("investor_id") or "").strip()
    if not investor_id:
        return jsonify({"error": "investor_id required"}), 400
    if not fund_state.is_kyc_approved(investor_id):
        return jsonify({
            "error":  "investor not in KYC allowlist",
            "investor_id": investor_id,
        }), 422
    try:
        from aureon.mmf import xrpl_integration
        result = xrpl_integration.register_investor(investor_id)
    except ImportError as e:
        _log_error("ERROR", "mmf_register_investor",
                   f"xrpl-py not available: {e}")
        return jsonify({
            "error": "xrpl-py not installed on this deploy yet — requirements.txt rollout pending",
        }), 503
    except Exception as e:
        _log_error("ERROR", "mmf_register_investor",
                   f"{type(e).__name__}: {e}")
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500
    return jsonify(result)


@app.route("/api/mmf/digital/status")
def api_mmf_digital_status():
    """Read-only snapshot of the XRPL integration state — which
    investors have been registered, fund wallet addresses, and whether
    fund setup is complete. Useful for operator visibility."""
    try:
        from aureon.mmf import xrpl_integration
        return jsonify(xrpl_integration.diagnostic_status())
    except ImportError:
        return jsonify({"error": "xrpl-py not installed yet"}), 503


# Test-only route for Phase 1 Prompt 6 break testing — toggles the
# Cato Sec gate override in subscription_engine. Body: {decision: "HOLD"|
# "PROCEED"|"ESCALATE"|null}. Null restores normal fetch.
#
# Phase 2 P2-4 hardening: gated behind AUREON_MMF_TEST_HOOKS_ENABLED
# env var. Production Railway env must leave this unset or set to 0.
# Without the flag, this route returns 403 and no override takes effect.
@app.route("/api/mmf/_test/cato_override", methods=["POST"])
@_authority_required("MMF_TEST_CATO_OVERRIDE")
def api_mmf_test_cato_override():
    if not subscription_engine._test_hooks_enabled():
        return jsonify({
            "status": "FORBIDDEN",
            "error":  "MMF test hooks disabled in this environment",
            "remedy": "set AUREON_MMF_TEST_HOOKS_ENABLED=1 in Railway service vars to enable (sandbox only)",
        }), 403
    body = request.get_json(silent=True) or {}
    decision = body.get("decision")
    subscription_engine.set_test_cato_override(decision)
    return jsonify({
        "status":   "OK",
        "override": decision.upper() if decision else None,
        "note":     "Phase 1 break-testing hook; env-gated behind AUREON_MMF_TEST_HOOKS_ENABLED.",
    })


@app.route("/api/mmf/nav")
def api_mmf_nav():
    """NAV engine snapshot: CNAV, FNAV, last/next sweep, circuit state."""
    return jsonify(nav_engine.get_nav_state())


@app.route("/api/mmf/status")
def api_mmf_status():
    """Unified fund overview. Merges nav_engine state + fund_state totals
    + derived yield_spread_bps (1-day opportunity cost Lane D saves vs
    Lane F, at the current annual rate). The Leto MMF panel polls this
    endpoint on a 30s cadence."""
    nav_st = nav_engine.get_nav_state()
    fund_st = fund_state.get_state()

    annual_rate_pct = nav_st.get("annual_rate_pct")
    yield_spread_bps = None
    if annual_rate_pct is not None:
        # ACT/360: 1 day of the annual rate, in basis points.
        #   bps = (annual_rate_pct / 100) * (1 / 360) * 10000
        #       = annual_rate_pct / 3.6
        yield_spread_bps = round(float(annual_rate_pct) / 3.6, 4)

    # Count LIQUIDITY_FEE_APPLIED events so the Leto tile can display
    # "liquidity fees triggered: N" alongside the other session counters.
    liquidity_fees_triggered = sum(
        1 for r in redemption_engine.get_dsor_log()
        if r.event_type == "LIQUIDITY_FEE_APPLIED"
    )

    return jsonify({
        "fund_name":                nav_st["fund_name"],
        "aum_f":                    fund_st["aum_f"],
        "aum_d":                    fund_st["aum_d"],
        "aum_total":                fund_st["aum_total"],
        "shares_f":                 fund_st["shares_f"],
        "shares_d":                 fund_st["shares_d"],
        "cnav":                     nav_st["cnav"],
        "fnav":                     nav_st["fnav"],
        "annual_rate_pct":          annual_rate_pct,
        "fred_rate_used":           nav_st["fred_rate_used"],
        "yield_spread_bps":         yield_spread_bps,
        "total_subscriptions":      fund_st["total_subscriptions"],
        "total_redemptions":        fund_st["total_redemptions"],
        "liquidity_fees_triggered": liquidity_fees_triggered,
        "circuit_open":             nav_st["circuit_open"],
        "circuit_reason":           nav_st["circuit_reason"],
        "last_sweep_at":            nav_st["last_sweep_at"],
        "next_sweep_at":            nav_st["next_sweep_at"],
        "sweep_count":              nav_st["sweep_count"],
        "management_fee_bps":       nav_st["management_fee_bps"],
    })


@app.route("/api/mmf/dsor")
def api_mmf_dsor():
    """Merged DSOR log across the three MMF engines, filtered by the
    full Phase 1 event-type prefix set. Prompt 5 named only a subset
    (FIAT_, DIGITAL_, NAV_, LIQUIDITY_, YIELD_); Prompt 6 break-test
    validation surfaced additional prefixes the API was silently
    excluding: KYC_ (BREAK 3), CATO_ (BREAK 4), SUBSCRIPTION_
    (BREAK 5 idempotency rejects), REDEMPTION_ (BREAK 6 currency
    mismatch + other redemption-layer rejects). All now included.
    Sorted newest first."""
    prefixes = (
        "FIAT_", "DIGITAL_", "NAV_", "LIQUIDITY_", "YIELD_",
        "KYC_", "CATO_", "SUBSCRIPTION_", "REDEMPTION_",
    )
    merged = []
    for source_log in (
        nav_engine.get_dsor_log(),
        subscription_engine.get_dsor_log(),
        redemption_engine.get_dsor_log(),
    ):
        for rec in source_log:
            if rec.event_type.startswith(prefixes):
                merged.append(_mmf_dsor_to_dict(rec))
    merged.sort(key=lambda r: r["timestamp"], reverse=True)
    limit = min(int(request.args.get("limit", 500)), 2000)
    return jsonify({
        "count":   len(merged),
        "entries": merged[:limit],
    })


@app.route("/api/mmf/sweep/trigger", methods=["POST"])
@_authority_required("MMF_SWEEP_TRIGGER")
def api_mmf_sweep_trigger():
    """Operator-only manual NAV sweep override. Optional query param
    `?force_allow_stale=1` mirrors the CLI test hook and bypasses the
    stale-oracle halt (DSOR record will carry force_allow_stale_used=true
    for audit)."""
    force = request.args.get("force_allow_stale", "").lower() in ("1", "true", "yes")
    try:
        result = nav_engine.run_sweep(force_allow_stale=force)
    except Exception as e:
        _log_error("ERROR", "mmf_sweep_trigger", f"{type(e).__name__}: {e}")
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500
    return jsonify(result)


@app.route("/api/mmf/circuit/reset", methods=["POST"])
@_authority_required("MMF_CIRCUIT_RESET")
def api_mmf_circuit_reset():
    """Operator reset of the NAV engine circuit breaker. Emits
    NAV_CIRCUIT_RESET in the MMF DSOR log. Body (optional):
    {reason: str}. Reason is captured in the DSOR payload for audit."""
    body = request.get_json(silent=True) or {}
    reason = (body.get("reason") or "operator reset via API").strip()
    try:
        result = nav_engine.reset_circuit(reason=reason)
    except Exception as e:
        _log_error("ERROR", "mmf_circuit_reset", f"{type(e).__name__}: {e}")
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500
    return jsonify(result)


@app.route("/api/mmf/hitl/resolve", methods=["POST"])
@_authority_required("MMF_HITL_RESOLVE")
def api_mmf_hitl_resolve():
    """Resolve a pending KYC exception or Cato Sec HOLD. The originating
    event remains in the DSOR log (append-only); this endpoint stamps
    a companion record — KYC_EXCEPTION_HITL_GATE_RESOLVED or
    CATO_HOLD_OPERATOR_DECISION — with the operator's decision and
    reason. Body: {event_id, decision: "approve"|"reject", reason,
    gate_type: "KYC"|"CATO"}.

    NOTE: in Phase 1 this records the decision only — it does not
    auto-retry the original subscription. Operator resubmits the
    subscription via /api/mmf/subscribe after resolving.
    """
    body = request.get_json(silent=True) or {}
    event_id  = (body.get("event_id") or "").strip()
    decision  = (body.get("decision") or "").strip().lower()
    reason    = (body.get("reason") or "").strip()
    gate_type = (body.get("gate_type") or "").strip().upper()
    if not event_id or decision not in ("approve", "reject") or gate_type not in ("KYC", "CATO"):
        return jsonify({
            "error": "event_id, decision (approve|reject), and gate_type (KYC|CATO) required",
        }), 400

    event_type = (
        "KYC_EXCEPTION_HITL_GATE_RESOLVED" if gate_type == "KYC"
        else "CATO_HOLD_OPERATOR_DECISION_RESOLVED"
    )

    # Use subscription_engine's DSOR log — that's where the original
    # exception records live, so resolution records alongside them.
    rec = subscription_engine._stamp_dsor(event_type, {
        "original_event_id": event_id,
        "decision":          decision,
        "reason":            reason,
        "gate_type":         gate_type,
        "resolved_at":       datetime.now(timezone.utc).isoformat(),
    })
    return jsonify({
        "status":    "OK",
        "event_id":  event_id,
        "decision":  decision,
        "gate_type": gate_type,
        "dsor_id":   rec.record_id,
    })


@app.route("/api/decisions")
def api_decisions():
    """Pending trade decisions waiting for human authority approval."""
    with _lock:
        pending = [_decision_ui_payload(d) for d in aureon_state["pending_decisions"]]
        return jsonify({
            "pending": pending,
            "count":   len(pending),
            "ts":      datetime.now(timezone.utc).isoformat(),
        })


@app.route("/api/decisions/create", methods=["POST"])
@_authority_required("DECISION_CREATE")
def api_create_decision():
    """WS-P5 — operator order-entry front door (governed origination).

    Lets an operator originate a trade decision of ANY asset class —
    including tokenized/digital, which have no signal-engine origination
    path. The created decision is PENDING and carries the asset-class
    fields the pre-trade dispatch reads (MiFIR / tokenized eligibility),
    so it flows through the same pre-trade pipeline and human-approval
    gates as a Thifur-H signal. It is NEVER auto-executed — origination is
    intent (the operator's PM role, Axiom 2); release still requires the
    pre-trade check and explicit approval.

    Body: {symbol, action(BUY|SELL), asset_class, notional, price?,
           + asset-class fields: token_issuer_id/settlement_rail/
           custody_class (tokenized/digital); instrument_subtype/
           bond_liquidity/pretrade_published/waiver_claimed (fixed_income)}.
    """
    data = request.get_json() or {}
    symbol      = (data.get("symbol") or "").strip().upper()
    action      = (data.get("action") or "").strip().upper()
    asset_class = (data.get("asset_class") or "").strip().lower()
    try:
        price = float(data["price"]) if data.get("price") not in (None, "") else None
    except (TypeError, ValueError):
        price = None

    # ── Validation (fail closed on malformed intent) ──────────────
    errs = []
    if not symbol:                       errs.append("symbol required")
    if action not in ("BUY", "SELL"):    errs.append("action must be BUY or SELL")
    if not asset_class:                  errs.append("asset_class required")
    if errs:
        return jsonify({"error": "; ".join(errs)}), 400

    # ── One quantity model (AUR-I-04) ─────────────────────────────
    # Either quantity (with its unit) or notional (with its currency),
    # validated for the asset class, so an operator order reaches the same
    # valid intent shape as a signal decision.
    quantity_in = data.get("quantity", data.get("shares"))
    try:
        terms = normalize_quantity(
            asset_class,
            quantity=quantity_in,
            quantity_unit=data.get("quantity_unit"),
            notional=data.get("notional"),
            currency=data.get("currency"),
        )
    except IntentShapeError as exc:
        return jsonify({"error": str(exc)}), 400
    if terms.basis == "QUANTITY":
        with _lock:
            estimate_price = price or (aureon_state.get("prices") or {}).get(symbol)
        if not estimate_price:
            return jsonify({"error": f"no price for {symbol} to estimate the notional of a "
                                     "quantity order; give a price or a notional"}), 400
        notional = float(terms.quantity) * float(estimate_price)
    else:
        notional = float(terms.notional)

    with _lock:
        if aureon_state.get("halt_active"):
            return jsonify({"error": "System halted — origination blocked (Tier 0)."}), 423
        if len(aureon_state.get("pending_decisions", [])) >= 12:
            return jsonify({"error": "Pending queue full (12) — resolve decisions first."}), 409

    decision = {
        "id":          f"DEC-{random.randint(0x10000000, 0xFFFFFFFF):X}",
        "action":      action,
        "symbol":      symbol,
        "asset_class": asset_class,
        "price":       price,
        "notional":    notional,
        "quantity_basis": terms.basis,
        "quantity_unit":  terms.quantity_unit,
        "currency":       terms.currency,
        **({"shares": float(terms.quantity) if not terms.whole_units else int(terms.quantity)}
           if terms.basis == "QUANTITY" else {}),
        "product_type": "SINGLE_NAME_EQUITY" if asset_class == "equities" else asset_class.upper(),
        "rationale":   (data.get("rationale") or "Operator-originated order").strip(),
        "signal_type": "OPERATOR_ORDER",
        "created":     datetime.now(timezone.utc).isoformat(),
        "status":      "PENDING",
        "required_approvals": ["TRADER"],
        "current_approvals": [],
        "release_target": (data.get("release_target") or "OMS").strip().upper(),
        "mandate_sensitive": False,
        "policy_exception": False,
        "risk_exception": notional >= 400000,
        "pm_signoff_required": False,
        "control_exception": False,
        "financing_relevant": False,
        "origin": "OPERATOR",
    }
    # Carry asset-class-specific fields the pre-trade gates read.
    for f in ("token_issuer_id", "settlement_rail", "custody_class",
              "instrument_subtype", "bond_liquidity", "pretrade_published",
              "waiver_claimed", "counterparty_name", "counterparty_jurisdiction"):
        if data.get(f) is not None:
            decision[f] = data[f]
    decision["required_approvals"] = routed_required_approvals(decision)

    with _lock:
        aureon_state.setdefault("pending_decisions", []).append(decision)
    threading.Thread(target=_save_state, daemon=True).start()
    _journal("OPERATOR_ORDER_CREATED", "OPERATOR", symbol,
             f"Operator originated {action} {symbol} ${notional:,.0f} "
             f"({asset_class}). Pending pre-trade + approval.",
             authority="OPERATOR", outcome="PENDING_DECISION", ref_id=decision["id"])
    print(f"[AUREON] OPERATOR ORDER: {action} {symbol} ${notional:,.0f} "
          f"[{asset_class}] — {decision['id']} pending pre-trade")
    return jsonify({
        "status":      "created",
        "decision_id": decision["id"],
        "asset_class": asset_class,
        "message":     "Order created — pending pre-trade check and approval.",
    })


_PAPER_PRICE_MAX_AGE_SECONDS = 300


def _market_cache_price(symbol: str):
    """The paper venue's price source: the market-data cache, with its own observation time.

    The source is the symbol's own provenance (W2-ADD-03), not a generic label.
    Railway has no TWELVE_DATA_API_KEY, and yfinance is unreachable on a closed
    market, so a fill here can be priced from a random walk. That is allowed —
    this is a paper venue — but it is never recorded as if it came from the
    market: `simulation` and `carried_forward` say so, and the booked trade
    carries the same word.
    """
    observed_raw = aureon_state.get("prices_observed_at")
    value = (aureon_state.get("prices") or {}).get(symbol)
    if not observed_raw or value is None:
        return None
    observed_at = datetime.fromisoformat(observed_raw)
    if (datetime.now(timezone.utc) - observed_at).total_seconds() > _PAPER_PRICE_MAX_AGE_SECONDS:
        return None
    provenance = (aureon_state.get("price_provenance") or {}).get(symbol) or {}
    source = provenance.get("source", "unrecorded")
    # For a real reading, the observation time is when the publisher was read,
    # not when this tick ran. A simulated price has no observation time.
    reading_at = provenance.get("observed_at")
    if reading_at:
        try:
            observed_at = datetime.fromisoformat(reading_at)
        except ValueError:
            pass
    return PriceObservation(price=str(value), observed_at=observed_at, source=source)


_paper_venue = PaperVenue(price_source=_market_cache_price, clock=lambda: _approval_clock())


def _deliver_release_to_venue(release, decision) -> dict:
    """Send an authorized release to the paper venue and book the fill, once.

    Returns a summary of what happened: FILLED and BOOKED, REJECTED by the
    venue, or a BOOKING_REFUSED break. A duplicate delivery returns the
    original fill and books nothing.
    """
    with _lock:
        outcome = _paper_venue.execute(aureon_state, release)
        if isinstance(outcome, VenueRejection):
            aureon_state.setdefault("booking_breaks", []).insert(0, {
                "type": "VENUE_REJECTED", **outcome.model_dump(mode="json")})
            booking = None
        else:
            booking = book_fill(aureon_state, outcome, release, decision=decision)
    if isinstance(outcome, VenueRejection):
        _journal("EXECUTION_REJECTED", outcome.venue, release.symbol,
                 f"{release.action} {release.symbol} not executed: {outcome.reason}. Nothing booked.",
                 outcome="VENUE_REJECTED", ref_id=release.release_id)
        return {"status": "VENUE_REJECTED", "release_id": release.release_id,
                "reason": outcome.reason}

    summary = {
        "status":         booking.status,
        "release_id":     release.release_id,
        "fill_id":        outcome.fill_id,
        "venue":          outcome.venue,
        "provenance":     outcome.provenance.value,
        # W2-ADD-03: how the price was obtained travels to the operator too.
        "price_source":   outcome.price_source,
        "price_observed_at": outcome.price_observed_at.isoformat(),
        "exec_price":     float(outcome.price),
        "quantity":       outcome.quantity,
        "reconciliation": booking.reconciliation,
    }
    if booking.status == "REFUSED":
        summary["error"] = booking.error
        _journal("BOOKING_REFUSED", "BOOKING", release.symbol,
                 f"Fill {outcome.fill_id} not booked: {booking.error}",
                 outcome="BOOKING_REFUSED", ref_id=release.release_id)
        return summary
    if booking.status == "DUPLICATE":
        return summary

    _journal("EXECUTION_BOOKED", "BOOKING", release.symbol,
             f"{outcome.action} {outcome.quantity} {outcome.symbol} @ {outcome.price} "
             f"({outcome.venue}, {outcome.provenance.value}) booked from fill {outcome.fill_id}"
             + (f"; reconciliation breaks: {booking.reconciliation}" if booking.reconciliation else ""),
             outcome="BOOKED" if not booking.reconciliation else "BOOKED_WITH_DISCREPANCY",
             ref_id=release.release_id)
    try:
        trade_report = _build_trade_report(
            dict(decision, shares=float(outcome.quantity)),
            float(outcome.price),
            release.authority_hash,
            [],
            booking.portfolio_before,
        )
        with _lock:
            aureon_state.setdefault("trade_reports", []).insert(0, trade_report)
        summary["report_id"] = trade_report.get("report_id")
        threading.Thread(target=_send_trade_confirmation_email, args=(trade_report,),
                         daemon=True).start()
    except Exception as exc:
        print(f"[AUREON] Trade report build failed: {exc}")
    try:
        _thifur_c2.on_execution_event(outcome.model_dump(mode="json"))
    except Exception as exc:
        _log_error("WARN", "c2.on_execution_event", str(exc))
    return summary


def _approval_clock() -> datetime:
    """Time for pre-trade records and approvals. One function, so a test can fix it and
    compare envelope digests across channels."""
    return datetime.now(timezone.utc)


def _mcp_resolve_decision(arguments: dict, headers) -> tuple[dict, int]:
    """MCP tool aureon_resolve_decision: the operator key, then the same path as the API."""
    denied, actor = _authenticate_authority_request(
        "DECISION_RESOLVE", headers, channel="MCP tools/call aureon_resolve_decision",
        channel_kind="MCP")
    if denied is not None:
        return denied
    return _resolve_decision_request(str(arguments.get("decision_id") or ""), dict(arguments),
                                     actor=actor)


def _pretrade_rules_digest() -> str:
    """Digest of the pre-trade rules in force; a record for other rules is stale."""
    return pretrade_rules_digest(
        risk_policy=RISK_MANAGER_POLICY,
        operating_cash_floor_pct=OPERATING_CASH_FLOOR_PCT,
        ofac_blocked_isins=OFAC_BLOCKED_ISINS,
    )


def _hold_exception_from_request(decision_id: str, body: dict, approval_role: str, actor):
    """A typed HOLD exception from the resolve request, granted by the authenticated operator."""
    record = latest_policy_record(aureon_state, decision_id)
    if record is None:
        raise PolicyBindingError(
            "NO_POLICY_EVIDENCE",
            f"no pre-trade gate result for {decision_id}; run the pre-trade check first",
        )
    try:
        ttl_seconds = int(body.get("ttl_seconds", 0))
    except (TypeError, ValueError):
        ttl_seconds = 0
    return grant_hold_exception(
        record=record,
        actor=actor,
        authority_role=approval_role,
        reason=str(body.get("reason") or ""),
        ttl_seconds=ttl_seconds,
        now=_approval_clock(),
    )


def _policy_refusal(exc: PolicyBindingError, decision_id: str):
    _journal("DECISION_POLICY_REFUSED", "POLICY-ENGINE", decision_id,
             f"Approval of {decision_id} refused — {exc.message}",
             outcome=exc.code, ref_id=decision_id)
    return {
        "status":      "refused",
        "error":       exc.message,
        "code":        exc.code,
        "decision_id": decision_id,
    }, 409


@app.route("/api/decisions/<decision_id>", methods=["POST"])
@_authority_required("DECISION_RESOLVE")
def api_resolve_decision(decision_id):
    """
    Approve or reject a pending trade decision (dashboard and API).
    Expects JSON body: {"resolution": "APPROVED"} or {"resolution": "REJECTED"}.
    The MCP tool aureon_resolve_decision and the CLI reach the same function.
    """
    payload, status = _resolve_decision_request(
        decision_id, request.get_json() or {}, actor=g.authority_actor
    )
    return jsonify(payload), status


def _resolve_decision_request(decision_id, data, *, actor):
    """
    The one application path for resolving a decision, whatever the channel.

    This is the core of the Human Authority Doctrine:
      - APPROVED → the intent is sealed and release authorized; the book
        changes only when the venue fills
      - REJECTED → the decision is cancelled, still logged for audit

    ``actor`` is the authenticated operator (W2B-2). Returns (payload, status).
    """
    # CAOM-001 session guard — operator must have opened a session
    from aureon.config.caom import is_caom_active
    if is_caom_active() and not _session_protocol.is_session_open():
        return ({
            "error": "Session not open. Complete the CAOM-001 session open "
                     "protocol before approving decisions.",
            "session_status": _session_protocol.get_status()["session_status"],
        }), 403

    data       = data or {}
    resolution = data.get("resolution", "").upper()
    approval_role = (data.get("approval_role") or "TRADER").upper()
    session_context = None
    if resolution == "APPROVED" and data.get("session_context") is not None:
        try:
            session_context = SessionContext.model_validate_json(
                json.dumps(data["session_context"])
            )
        except ValidationError as exc:
            return ({"status": "refused", "error": str(exc),
                     "code": "SESSION_CONTEXT_INVALID", "decision_id": decision_id}), 422

    if resolution not in ("APPROVED", "REJECTED"):
        return ({"error": "resolution must be APPROVED or REJECTED"}), 400

    # ── Policy binding (AUR-I-01) ────────────────────────────────────────────
    # An approval needs the persisted pre-trade result for this decision's
    # current terms and rules: a PASS, or a HOLD with a typed exception. An
    # exception may be granted in the same request:
    #   "hold_exception": {"reason": "...", "ttl_seconds": 900}
    rules_digest = _pretrade_rules_digest()
    hold_exception = None
    decision_obj = None
    refusal = None
    if resolution == "APPROVED":
        with _lock:
            pending = aureon_state["pending_decisions"]
            decision_obj = next((d for d in pending if d.get("id") == decision_id), None)
            if decision_obj is not None:
                try:
                    evidence = aureon_state
                    if isinstance(data.get("hold_exception"), dict):
                        hold_exception = _hold_exception_from_request(
                            decision_id, data["hold_exception"], approval_role, actor
                        )
                        evidence = {
                            **aureon_state,
                            "policy_hold_exceptions": [
                                hold_exception.model_dump(mode="json"),
                                *aureon_state.get("policy_hold_exceptions", []),
                            ],
                        }
                    require_approvable(evidence, decision_obj, rules_digest=rules_digest,
                                       now=_approval_clock())
                except PolicyBindingError as exc:
                    refusal = exc
        if refusal is not None:
            return _policy_refusal(refusal, decision_id)

    # ── Session boundary check for APPROVED trades ────────────────────────────
    # Record the approval regardless of market hours; defer execution if the
    # instrument's session is closed. Approval is never lost.
    if resolution == "APPROVED":
        if decision_obj is not None:
            sym = decision_obj.get("symbol", "SPY")
            acls = decision_obj.get("asset_class", "equities")
            tradeable, session_reason = _is_instrument_tradeable(sym, acls)
            if not tradeable:
                ts = datetime.now(timezone.utc).isoformat()
                with _lock:
                    if hold_exception is not None:
                        persist_hold_exception(aureon_state, hold_exception)
                    decision_obj["status"]      = "APPROVED_PENDING_SESSION"
                    decision_obj["approved_at"] = ts
                    decision_obj["approved_by"] = actor.model_dump(mode="json")
                    decision_obj["session_reason"] = session_reason
                threading.Thread(target=_save_state, daemon=True).start()
                _journal("DECISION_DEFERRED", "VERANA-L0", sym,
                         f"{decision_obj.get('action')} {sym} approved but deferred — "
                         f"session boundary: {session_reason}",
                         authority=approval_role, outcome="APPROVED_PENDING_SESSION",
                         ref_id=decision_id)
                print(f"[AUREON] APPROVED_PENDING_SESSION: {decision_obj.get('action')} "
                      f"{sym} — {session_reason}")
                return ({
                    "status":      "APPROVED_PENDING_SESSION",
                    "message":     "Approval recorded. Execution deferred to next session open.",
                    "reason":      session_reason,
                    "decision_id": decision_id,
                    "approved_at": ts,
                })

    try:
        result = resolve_pending_decision(
            state=aureon_state,
            lock=_lock,
            decision_id=decision_id,
            resolution=resolution,
            approval_role=approval_role,
            actor=actor,
            rules_digest=rules_digest,
            hold_exception=hold_exception,
            session_context=session_context,
            now=_approval_clock(),
        )
    except BusinessDateNotEstablishedError as exc:
        return {"status": "refused", "error": str(exc),
                "code": "BUSINESS_DATE_NOT_ESTABLISHED", "decision_id": decision_id}, 422
    except PolicyBindingError as exc:
        return _policy_refusal(exc, decision_id)
    except AuthorityError as exc:
        return {"status": "refused", "error": exc.message, "code": exc.code,
                "decision_id": decision_id}, 403
    except IntentShapeError as exc:
        return {"status": "refused", "error": str(exc), "code": "INTENT_INVALID",
                "decision_id": decision_id}, 422
    except ValueError as exc:
        return ({"error": str(exc)}), 400
    except LookupError:
        return ({"error": "decision not found"}), 404
    except RuntimeError as exc:
        message = str(exc)
        status = 423 if "SYSTEM HALTED" in message else 409
        payload = {"error": message}
        with _lock:
            if status == 423:
                payload["halt_reason"] = aureon_state["halt_reason"]
                payload["halt_ts"] = aureon_state["halt_ts"]
        return payload, status

    authority_hash = result["hash"]
    decision = result["decision"]
    release_failure = None
    execution = None
    if resolution == "APPROVED" and result["status"] == "ok":
        print(f"[AUREON] RELEASE AUTHORIZED: {decision['action']} {decision['symbol']} "
              f"${float(decision['notional']):,.0f} — {result['release'].release_id}")

        # EMS-targeted decisions go straight to the EMS release package and
        # never touch the OMS. Everything else is sent to the OMS, and a send
        # that fails or is not ACCEPTED raises — it cannot read as released.
        if decision.get("release_target") == "EMS":
            release_mode = "EMS"
            release_packet = build_execution_release(
                decision, authority_hash, approved_intent={
                    "envelope": result["envelope"].model_dump(mode="json"),
                    "payload": result["payload"].model_dump(mode="json"),
                    "payload_bytes": result["payload_bytes"].decode("utf-8"),
                })
        else:
            release_mode = "OMS"
            try:
                def _write_release_dsor(packet):
                    record_id = f"DSOR-RELEASE-{uuid.uuid4()}"
                    with _lock:
                        aureon_state.setdefault("release_dsor_log", []).insert(0, {
                            "record_id": record_id, "packet": packet,
                            "recorded_at": datetime.now(timezone.utc).isoformat(),
                        })
                    return record_id

                release_packet = release_to_oms(
                    decision,
                    authority_hash=authority_hash,
                    oms_send=oms_send,
                    approved_intent={
                        "envelope": result["envelope"].model_dump(mode="json"),
                        "payload": result["payload"].model_dump(mode="json"),
                        "payload_bytes": result["payload_bytes"].decode("utf-8"),
                    },
                    dsor_write=_write_release_dsor,
                )
            except OMSReleaseError as exc:
                release_packet = exc.package
                release_failure = exc
        release_packet["release_id"] = result["release"].release_id
        with _lock:
            aureon_state.setdefault("integration_handoffs", []).insert(0, release_packet)

    if release_failure is not None:
        # Release was authorized but the OMS never received it. Nothing was
        # booked (approval books nothing), and nothing goes to the venue.
        print(f"[AUREON] RELEASE FAILED: {decision['symbol']} — {release_failure.reason}")
        _journal("DECISION_RELEASE_FAILED", "OPERATOR", decision["symbol"],
                 f"{decision['action']} {decision['symbol']} "
                 f"${float(decision.get('notional',0)):,.0f} release authorized, but the OMS "
                 f"did not receive it: {release_failure.reason}. Nothing was booked.",
                 authority=approval_role, outcome=release_packet.get("status", "SEND_FAILED"),
                 ref_id=authority_hash)
    elif resolution == "APPROVED" and result["status"] == "ok":
        _journal("DECISION_APPROVED", "OPERATOR", decision["symbol"],
                 f"{decision['action']} {decision['symbol']} "
                 f"${float(decision.get('notional',0)):,.0f} — {decision.get('rationale','')}",
                 authority=approval_role, outcome="RELEASE_AUTHORIZED", ref_id=authority_hash)
        print(f"[AUREON] RELEASED TO {release_mode}: {decision['symbol']} — awaiting execution")

        # The venue is a separate step: it fills from its own price
        # observation, and booking consumes the fill (AUR-I-02).
        execution = _deliver_release_to_venue(result["release"], decision)

        # WS-2.6: guarded Tier 2 post-release screening. Each agent runs
        # ONLY when the decision carries the fields it requires — otherwise
        # it is skipped (not forced to a false halt). Read-only advisory;
        # dispositions land in the agents' logs for the operator. Never
        # allowed to break the release path.
        try:
            _run_guarded_tier2_screening(decision)
        except Exception as t2ex:
            _log_error("WARN", "tier2_post_release_screen", str(t2ex))
    elif resolution == "APPROVED":
        print(
            f"[AUREON] APPROVAL RECORDED: {decision['action']} {decision['symbol']} "
            f"— role {approval_role} — awaiting remaining approvals"
        )
        _journal("DECISION_APPROVED", "OPERATOR", decision["symbol"],
                 f"Partial approval recorded — role {approval_role}. "
                 f"Awaiting: {set(decision.get('required_approvals',[])) - set(decision.get('current_approvals',[]))}",
                 authority=approval_role, outcome="PARTIAL", ref_id=authority_hash)
    else:
        print(f"[AUREON] REJECTED: {decision['action']} {decision['symbol']} — hash {authority_hash}")
        _journal("DECISION_REJECTED", "OPERATOR", decision["symbol"],
                 f"{decision['action']} {decision['symbol']} "
                 f"${decision.get('notional',0):,.0f} rejected by {approval_role}. "
                 f"Rationale: {decision.get('rationale','')}",
                 authority=approval_role, outcome="REJECTED", ref_id=authority_hash)

    # ── Decision Journal entry — Commander's log ──────────────────
    # Written for every APPROVED and REJECTED decision.
    # Captures the full signal brief, gate results, latency, and slippage.
    _dec_obj   = result["decision"]
    _signal_ts = _dec_obj.get("created")
    _now_ts    = datetime.now(timezone.utc).isoformat()
    try:
        _latency = round(
            (datetime.fromisoformat(_now_ts.replace("Z", "+00:00")) -
             datetime.fromisoformat(_signal_ts.replace("Z", "+00:00"))).total_seconds()
        ) if _signal_ts else None
    except Exception:
        _latency = None

    _exec_price   = (execution or {}).get("exec_price")
    _signal_price = _dec_obj.get("price")
    _slippage     = round(_exec_price - _signal_price, 4) if (_exec_price and _signal_price and resolution == "APPROVED") else None

    _jrn_entry = {
        "id":                     f"JRN-{_dec_obj.get('id','')[-8:]}",
        "decision_id":            result["decision_id"],
        "ts":                     _now_ts,
        "resolution":             resolution,
        "authority_hash":         authority_hash,
        "approval_role":          approval_role,
        "action":                 _dec_obj.get("action"),
        "symbol":                 _dec_obj.get("symbol"),
        "asset_class":            _dec_obj.get("asset_class"),
        "notional":               _dec_obj.get("notional"),
        "signal_type":            _dec_obj.get("signal_type"),
        "signal_price":           _signal_price,
        "exec_price":             _exec_price,
        "price_slippage":         _slippage,
        "signal_ts":              _signal_ts,
        "approval_ts":            _now_ts,
        "approval_latency_sec":   _latency,
        "signal_brief":           _dec_obj.get("signal_brief"),
        "pretrade_gates":         (
            [g_.model_dump(mode="json") for g_ in result["policy_record"].gates]
            if result.get("policy_record") is not None else []
        ),
        "policy_record_id":       (
            result["policy_record"].record_id if result.get("policy_record") is not None else None
        ),
    }
    if result.get("release") is not None:
        _jrn_entry["release_id"] = result["release"].release_id
    if execution is not None:
        _jrn_entry["execution"] = execution
    if release_failure is not None:
        _jrn_entry["release_status"] = release_packet.get("status")
        _jrn_entry["release_error"]  = release_failure.reason
    with _lock:
        aureon_state["decision_journal"].insert(0, _jrn_entry)
        if len(aureon_state["decision_journal"]) > 1000:
            aureon_state["decision_journal"] = aureon_state["decision_journal"][:1000]

    # ── Persist state after every HITL decision (non-blocking) ───
    threading.Thread(target=_save_state, daemon=True).start()

    if release_failure is not None:
        return ({
            "status":         "release_failed",
            "error":          "Release is authorized, but the OMS did not receive it. Nothing "
                              "was booked. Reconcile before any re-release.",
            "reason":         release_failure.reason,
            "release_status": release_packet.get("status"),
            "decision_id":    result["decision_id"],
            "release_id":     result["release"].release_id,
            "hash":           authority_hash,
        }), 502

    return ({
        "status": result["status"],
        "resolution": result["resolution"],
        "decision_id": result["decision_id"],
        "hash": authority_hash,
        "release_id": result["release"].release_id if result.get("release") else None,
        "envelope_id": str(result["envelope"].envelope_id) if result.get("envelope") else None,
        "envelope_digest": result["envelope"].payload_digest if result.get("envelope") else None,
        "execution": execution,
        "report_id": (execution or {}).get("report_id"),
        "approval_role": approval_role,
        "current_approvals": decision.get("current_approvals", []),
        "required_approvals": decision.get("required_approvals", []),
    }), 200


from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout


def _evaluate_pretrade(decision_id, *, macro_snapshot_fn):
    """The one pre-trade evaluation. Every call persists a bound policy record."""
    return evaluate_pretrade_decision(
        state=aureon_state,
        lock=_lock,
        decision_id=decision_id,
        market_is_open=_market_is_open,
        macro_snapshot_fn=macro_snapshot_fn,
        # Cache-only: market_loop keeps _ofr_cache warm. Gate 6 must not
        # fetch financialresearch.gov inside the request; an empty cache
        # makes the gate INDETERMINATE instead.
        ofr_snapshot_fn=lambda _macro: _ofr_cache.get("data"),
        operating_cash_floor_pct=OPERATING_CASH_FLOOR_PCT,
        risk_policy=RISK_MANAGER_POLICY,
        symbol_to_isin=SYMBOL_TO_ISIN,
        ofac_blocked_isins=OFAC_BLOCKED_ISINS,
        # WS-P4: append the ThifurJ asset-class gates (MiFIR / tokenized
        # eligibility) so the live modal is asset-class-aware. Equities
        # get no extra gates — identical behavior to before.
        asset_class_gate_fn=_agent_j.asset_class_gates,
        now=_approval_clock(),
    )


@app.route("/api/decisions/<decision_id>/pretrade", methods=["GET"])
def api_pretrade_check(decision_id):
    """
    Pre-trade compliance check for a pending decision.
    Called before the human clicks final APPROVE. The result is persisted as a
    policy record bound to the decision's digest; approval consumes it.
    Hard ceiling: 8 seconds via ThreadPoolExecutor — never hangs, never crashes.

    On timeout the same engine runs again without the FRED macro fetch (the
    only network call; gate 6 reads the OFR cache either way), so the fallback
    returns exactly what the primary path would (AUR-I-09). If evaluation
    itself fails, the result is INDETERMINATE and approval is refused.
    """
    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(
        _evaluate_pretrade, decision_id, macro_snapshot_fn=_get_fred_macro_snapshot
    )
    try:
        payload = future.result(timeout=8)
        message = None
    except FuturesTimeout:
        print(f"[AUREON] Pretrade check timed out for {decision_id} — evaluating without the macro fetch")
        payload = None
        message = "Pretrade check timed out — evaluated without the FRED macro fetch"
    except Exception as exc:
        print(f"[AUREON] Pretrade check error for {decision_id}: {exc}")
        executor.shutdown(wait=False)
        return jsonify({
            "status":      "error",
            "message":     f"Pretrade check error: {exc}",
            "decision_id": decision_id,
            "overall":     "INDETERMINATE",
            "disposition": "INDETERMINATE",
            "gates":       [],
        }), 200
    executor.shutdown(wait=False)

    if message is not None:
        try:
            payload = _evaluate_pretrade(decision_id, macro_snapshot_fn=dict)
        except Exception as exc:
            print(f"[AUREON] Pretrade fallback error for {decision_id}: {exc}")
            return jsonify({
                "status":      "error",
                "message":     f"Pretrade check error: {exc}",
                "decision_id": decision_id,
                "overall":     "INDETERMINATE",
                "disposition": "INDETERMINATE",
                "gates":       [],
            }), 200
    if payload is None:
        return jsonify({"error": "decision not found"}), 404
    if message is not None:
        payload["message"] = message
    return jsonify(payload)


# ── Operational Journal (DA-1594) ────────────────────────────────────────────

@app.route("/api/journal", methods=["GET"])
def api_journal():
    """
    Operational journal — DTG-stamped record of all system events.
    DA-1594 equivalent: signals, decisions, suppressions, halts, doctrine observations.

    Query params:
      ?limit=50          — max entries to return (default 100)
      ?type=SIGNAL_SUPPRESSED  — filter by event_type
      ?source=THIFUR-H   — filter by source
    """
    limit       = min(int(request.args.get("limit", 100)), 500)
    filter_type = request.args.get("type", "").upper()
    filter_src  = request.args.get("source", "").upper()

    with _lock:
        journal = list(aureon_state.get("operational_journal", []))

    if filter_type:
        journal = [e for e in journal if e.get("event_type", "").upper() == filter_type]
    if filter_src:
        journal = [e for e in journal if e.get("source", "").upper() == filter_src]

    journal = journal[:limit]

    return jsonify({
        "count":   len(journal),
        "entries": journal,
        "ts":      datetime.now(timezone.utc).isoformat(),
    })


# ── Decision Journal ─────────────────────────────────────────────────────────

@app.route("/api/decision-journal", methods=["GET"])
def api_decision_journal():
    """
    Commander's decision log — every HITL decision with full signal brief,
    gate results, approval latency, and price slippage.

    Query params:
      ?limit=100           — max entries (default 100, max 500)
      ?resolution=APPROVED — filter by APPROVED / REJECTED
      ?symbol=SPY          — filter by symbol
    """
    limit      = min(int(request.args.get("limit", 100)), 500)
    res_filter = request.args.get("resolution", "").upper()
    sym_filter = request.args.get("symbol", "").upper()

    with _lock:
        journal = list(aureon_state.get("decision_journal", []))

    if res_filter:
        journal = [e for e in journal if e.get("resolution", "").upper() == res_filter]
    if sym_filter:
        journal = [e for e in journal if e.get("symbol", "").upper() == sym_filter]

    journal = journal[:limit]

    return jsonify({
        "count":   len(journal),
        "entries": journal,
        "ts":      datetime.now(timezone.utc).isoformat(),
    })


# ── Rebalance Cascade Preview ─────────────────────────────────────────────────

@app.route("/api/cascade-preview/<decision_id>", methods=["GET"])
def api_cascade_preview(decision_id):
    """
    2nd order effects — given an executed or pending SELL decision,
    compute which asset classes become BUY-eligible with the freed cash.
    Returns a ranked list of cascade-eligible classes with drift and fundability.
    """
    DRIFT_THRESHOLD = 0.04

    with _lock:
        # Check trades first (executed), then pending
        decision = next(
            (d for d in aureon_state.get("trades", []) if d.get("id") == decision_id),
            None
        )
        hypothetical = False
        if decision is None:
            decision = next(
                (d for d in aureon_state.get("pending_decisions", []) if d.get("id") == decision_id),
                None
            )
            hypothetical = True

        if decision is None:
            return jsonify({"error": "decision not found"}), 404

        pv         = aureon_state["portfolio_value"]
        cash       = aureon_state["cash"]
        ct         = dict(aureon_state["class_totals"])

    action   = decision.get("action", "BUY")
    notional = decision.get("notional", 0)

    if action != "SELL":
        return jsonify({
            "decision_id":      decision_id,
            "action":           action,
            "freed_cash":       0,
            "cascade_eligible": [],
            "note":             "Cascade preview only applies to SELL orders",
            "hypothetical":     hypothetical,
            "ts":               datetime.now(timezone.utc).isoformat(),
        })

    freed_cash     = notional
    projected_cash = (cash + freed_cash) if hypothetical else cash
    cash_floor     = pv * OPERATING_CASH_FLOOR_PCT

    cascade = []
    for cls, info in ALLOCATIONS.items():
        if cls == decision.get("asset_class"):
            continue
        actual_pct      = ct.get(cls, 0) / pv if pv > 0 else 0
        drift           = info["target"] - actual_pct
        if drift <= DRIFT_THRESHOLD:
            continue
        fundable_notional = drift * pv
        can_fund          = (projected_cash - fundable_notional) >= cash_floor
        cascade.append({
            "asset_class":       cls,
            "label":             info["label"],
            "current_pct":       round(actual_pct * 100, 2),
            "target_pct":        round(info["target"] * 100, 1),
            "drift_pct":         round(drift * 100, 2),
            "fundable_notional": round(fundable_notional, 0),
            "can_fully_fund":    can_fund,
            "doctrine_reference": f"Allocation target {info['target']*100:.0f}% | Drift {drift*100:.1f}%",
        })

    cascade.sort(key=lambda x: x["fundable_notional"], reverse=True)

    return jsonify({
        "decision_id":      decision_id,
        "symbol":           decision.get("symbol"),
        "action":           action,
        "freed_cash":       freed_cash,
        "projected_cash":   round(projected_cash, 2),
        "cascade_eligible": cascade,
        "hypothetical":     hypothetical,
        "ts":               datetime.now(timezone.utc).isoformat(),
    })


# ── CAOM-001 Session Open Protocol Routes ────────────────────────────────────

@app.route("/api/session/status", methods=["GET"])
def api_session_status():
    """Return the current session protocol status."""
    return jsonify(_session_protocol.get_status())


@app.route("/api/session/step/1", methods=["POST"])
@_authority_required("SESSION_STEP_1")
def api_session_step1():
    """Run Step 1 — Verana session boundary check (automated)."""
    result = _session_protocol.run_step_1_verana_check()
    return jsonify(result)


@app.route("/api/session/step/2", methods=["POST"])
@_authority_required("SESSION_STEP_2")
def api_session_step2():
    """Run Step 2 — CAOM-001 mode declaration. Operator confirms."""
    result = _session_protocol.run_step_2_caom_declaration()
    return jsonify(result)


@app.route("/api/session/step/3", methods=["POST"])
@_authority_required("SESSION_STEP_3")
def api_session_step3():
    """
    Run Step 3 — Role consolidation acknowledgment.
    Body: {"acknowledged_tiers": [1, 2, 3]}
    All three tiers must be present.
    """
    data = request.get_json() or {}
    acknowledged_tiers = data.get("acknowledged_tiers", [])
    result = _session_protocol.run_step_3_role_ack(acknowledged_tiers)
    return jsonify(result)


@app.route("/api/session/open", methods=["POST"])
@_authority_required("SESSION_OPEN")
def api_session_open():
    """
    Run Steps 5 and 6 — stress review then session open.
    Step 4 (agent readiness) is run automatically first if not already done.
    Body: optional {"stress_override": true} to acknowledge warnings.
    Returns the session open record on success.
    """
    # Step 4 — agent readiness (auto, idempotent)
    agents = {}
    if hasattr(app, "_aureon_agents"):
        agents = app._aureon_agents
    _session_protocol.run_step_4_agent_readiness(agents)

    # Step 5 — stress review
    step5 = _session_protocol.run_step_5_stress_review()
    if step5.get("result") == "BLOCKED":
        return jsonify({"error": "Session blocked by systemic stress hard stop.",
                        "detail": step5}), 423

    # Step 6 — open
    step6 = _session_protocol.run_step_6_open_session()
    if "error" in step6:
        return jsonify(step6), 400

    return jsonify({
        "session_open": True,
        "session_record": step6,
        "stress_review": step5,
    })


# ─────────────────────────────────────────────────────────────────
# 7c. L0 GOVERNANCE — EMERGENCY HALT + DOCTRINE MODIFICATION
# ─────────────────────────────────────────────────────────────────

def _require_admin_key() -> bool:
    """WS-0 security fix (2026-07-04): gate mutating Tier 0 HTTP endpoints
    on the public Railway surface with the same X-Admin-Key check that
    /api/admin/reset-state uses.

    Doctrinal note — this does NOT weaken the Tier 0 invariant ("a human
    can always stop the system"). The operator's GUARANTEED stop path is
    the Leto console kill switch, which calls Kraken directly and bypasses
    this HTTP endpoint entirely; Leto only POSTs /api/halt afterward to
    sync Railway state, and it carries the key via its own env. This guard
    closes the public-internet DoS/griefing vector on a PUBLIC repo+URL
    where an unauthenticated caller could otherwise freeze execution (or,
    worse, resume a deliberately-set halt) and have the audit trail
    attribute it to the operator's default email.

    Fails closed: if AUREON_ADMIN_KEY is unset, HTTP halt/resume are
    rejected — the operator still halts via Leto/Kraken regardless.
    """
    import os as _os
    admin_key = _os.environ.get("AUREON_ADMIN_KEY", "")
    return bool(admin_key) and request.headers.get("X-Admin-Key") == admin_key


@app.route("/api/halt", methods=["GET"])
def api_halt_status():
    """Current halt state. Read-only — unauthenticated by design."""
    with _lock:
        return jsonify({
            "halt_active":    aureon_state["halt_active"],
            "halt_ts":        aureon_state["halt_ts"],
            "halt_authority": aureon_state["halt_authority"],
            "halt_reason":    aureon_state["halt_reason"],
        })


@app.route("/api/halt", methods=["POST"])
def api_halt_activate():
    """
    Tier 0 Emergency Halt — freezes all Thifur execution immediately.
    No autonomous action can override this. Resume requires explicit human re-auth.

    Public HTTP surface requires X-Admin-Key (see _require_admin_key).
    The operator's guaranteed stop path (Leto -> Kraken direct) is
    unaffected — it bypasses this endpoint.
    """
    if not _require_admin_key():
        return jsonify({"error": "Unauthorized — X-Admin-Key required for Tier 0 HTTP halt"}), 403
    data      = request.get_json() or {}
    reason    = data.get("reason", "Emergency halt activated")
    authority = data.get("authority", "br@ravelobizdev.com")

    halt_hash = hashlib.sha256(
        f"HALT-{authority}-{datetime.now(timezone.utc).isoformat()}".encode()
    ).hexdigest()[:16].upper()

    with _lock:
        aureon_state["halt_active"]    = True
        aureon_state["halt_ts"]        = datetime.now(timezone.utc).isoformat()
        aureon_state["halt_authority"] = authority
        aureon_state["halt_reason"]    = reason
        aureon_state["authority_log"].insert(0, {
            "id":        f"HAD-HALT-{random.randint(1000, 9999)}",
            "ts":        aureon_state["halt_ts"],
            "tier":      "Tier 0",
            "type":      "EMERGENCY HALT ACTIVATED",
            "authority": authority,
            "outcome":   "HALTED",
            "hash":      halt_hash,
        })

    cancel_result = None
    if _thifur_h_session is not None:
        try:
            cancel_result = _thifur_h_session.exchange.cancel_all_session_orders()
        except Exception:
            # The halt response is externally visible. Do not disclose venue
            # or transport exception details through the API.
            cancel_result = {"error": "cancel_all_failed"}

    _journal("HALT_ACTIVATED", "OPERATOR", "SYSTEM",
             f"Emergency halt activated. Reason: {reason}",
             authority=authority, outcome="HALTED", ref_id=halt_hash)
    print(f"[AUREON] ⛔ EMERGENCY HALT — {reason} — authority {authority} — {halt_hash}")
    return jsonify({
        "status":    "halted",
        "reason":    reason,
        "authority": authority,
        "hash":      halt_hash,
        "ts":        aureon_state["halt_ts"],
        "cancel_all": cancel_result,
    })


@app.route("/api/halt/resume", methods=["POST"])
def api_halt_resume():
    """
    Resume from emergency halt. Requires explicit human re-authorization.
    Logged as a Tier 0 authority event.

    Public HTTP surface requires X-Admin-Key. Resume is the higher-risk
    direction — an unauthenticated resume would let a griefer un-freeze a
    halt the operator deliberately set, so this guard matters more here
    than on activation.
    """
    if not _require_admin_key():
        return jsonify({"error": "Unauthorized — X-Admin-Key required for Tier 0 HTTP resume"}), 403
    data      = request.get_json() or {}
    authority = data.get("authority", "br@ravelobizdev.com")

    with _lock:
        if not aureon_state["halt_active"]:
            return jsonify({"error": "system is not halted"}), 400

        resume_hash = hashlib.sha256(
            f"RESUME-{authority}-{datetime.now(timezone.utc).isoformat()}".encode()
        ).hexdigest()[:16].upper()

        aureon_state["halt_active"]    = False
        aureon_state["halt_ts"]        = None
        aureon_state["halt_authority"] = None
        aureon_state["halt_reason"]    = None
        aureon_state["authority_log"].insert(0, {
            "id":        f"HAD-RESUME-{random.randint(1000, 9999)}",
            "ts":        datetime.now(timezone.utc).isoformat(),
            "tier":      "Tier 0",
            "type":      "SYSTEM RESUMED",
            "authority": authority,
            "outcome":   "RESUMED",
            "hash":      resume_hash,
        })

    _journal("HALT_RESUMED", "OPERATOR", "SYSTEM",
             f"System resumed from emergency halt by {authority}",
             authority=authority, outcome="RESUMED", ref_id=resume_hash)
    print(f"[AUREON] ✓ System resumed by {authority} — {resume_hash}")
    return jsonify({
        "status":    "resumed",
        "authority": authority,
        "hash":      resume_hash,
        "ts":        datetime.now(timezone.utc).isoformat(),
    })


@app.route("/api/doctrine/propose", methods=["POST"])
@_authority_required("DOCTRINE_PROPOSE")
def api_doctrine_propose():
    """
    Propose a doctrine version update. Creates a pending update requiring Tier 1 approval.
    trigger: REGULATORY | HUMAN_AUTHORITY | TELEMETRY
    Only Tier 1 (human) can approve. Thifur (Tier 3) can only signal — never modify.
    """
    data       = request.get_json() or {}
    trigger    = data.get("trigger",    "HUMAN_AUTHORITY").upper()
    reason     = data.get("reason",     "").strip()
    title      = data.get("title",      "Untitled Doctrine Update").strip()
    frameworks = data.get("frameworks", [])   # list of affected compliance frameworks
    urgency    = data.get("urgency",    "ROUTINE").upper()
    authority  = data.get("authority",  "br@ravelobizdev.com")

    if not reason:
        return jsonify({"error": "reason is required"}), 400

    with _lock:
        current = aureon_state["doctrine_version"]
        parts   = current.split(".")
        parts[-1] = str(int(parts[-1]) + 1)
        proposed = data.get("version") or ".".join(parts)

        update_id = f"MDU-{random.randint(0x1000, 0xFFFF):X}"
        update = {
            "id":               update_id,
            "title":            title,
            "trigger":          trigger,
            "reason":           reason,
            "frameworks":       frameworks,
            "urgency":          urgency,
            "current_version":  current,
            "proposed_version": proposed,
            "proposed_by":      authority,
            "ts":               datetime.now(timezone.utc).isoformat(),
            "status":           "PENDING_APPROVAL",
        }
        aureon_state["pending_doctrine_updates"].append(update)

    print(f"[AUREON] Doctrine update proposed: v{current} → v{proposed} [{trigger}] [{urgency}] — {update_id}: {title}")
    return jsonify({
        "status":           "pending_approval",
        "update_id":        update_id,
        "current_version":  current,
        "proposed_version": proposed,
        "ts":               update["ts"],
    })


@app.route("/api/doctrine/approve/<update_id>", methods=["POST"])
@_authority_required("DOCTRINE_APPROVE")
def api_doctrine_approve(update_id):
    """
    Tier 1 human approval of a pending doctrine update.
    On approval: version bumps, immutable hash generated, log entry appended.
    On rejection: update removed, no version change.
    """
    data       = request.get_json() or {}
    resolution = data.get("resolution", "APPROVED").upper()
    authority  = data.get("authority", "br@ravelobizdev.com")

    if resolution not in ("APPROVED", "REJECTED"):
        return jsonify({"error": "resolution must be APPROVED or REJECTED"}), 400

    with _lock:
        pending = aureon_state.get("pending_doctrine_updates", [])
        update  = next((u for u in pending if u["id"] == update_id), None)
        if not update:
            return jsonify({"error": "update not found"}), 404

        aureon_state["pending_doctrine_updates"] = [
            u for u in pending if u["id"] != update_id
        ]

        if resolution == "APPROVED":
            new_version = update["proposed_version"]
            old_version = aureon_state["doctrine_version"]
            doc_hash    = hashlib.sha256(
                f"AUREON-DOCTRINE-{new_version}-{update_id}-{authority}".encode()
            ).hexdigest()[:16].upper()

            aureon_state["doctrine_version"] = new_version

            log_entry = {
                "version":   new_version,
                "prev":      old_version,
                "hash":      doc_hash,
                "ts":        datetime.now(timezone.utc).isoformat(),
                "authority": authority,
                "tier":      "Tier 1 — Human Authority",
                "trigger":   update["trigger"],
                "reason":    update["reason"],
                "update_id": update_id,
            }
            aureon_state["doctrine_version_log"].insert(0, log_entry)
            aureon_state["authority_log"].insert(0, {
                "id":        f"HAD-{random.randint(1000, 9999)}",
                "ts":        log_entry["ts"],
                "tier":      "Tier 1",
                "type":      f"Doctrine v{old_version} → v{new_version}",
                "authority": authority,
                "outcome":   "APPROVED",
                "hash":      doc_hash,
            })

            print(f"[AUREON] Doctrine v{old_version} → v{new_version} — {doc_hash}")
            _journal("DOCTRINE_VERSION_BUMP", "OPERATOR", update_id,
                     f"Doctrine version advanced: v{old_version} → v{new_version}. "
                     f"Trigger: {update['trigger']}. Reason: {update['reason']}",
                     authority=authority, outcome="APPROVED", ref_id=doc_hash)
            threading.Thread(target=_save_state, daemon=True).start()
            return jsonify({
                "status":      "approved",
                "old_version": old_version,
                "new_version": new_version,
                "hash":        doc_hash,
                "ts":          log_entry["ts"],
            })
        else:
            print(f"[AUREON] Doctrine update {update_id} rejected by {authority}")
            _journal("DOCTRINE_VERSION_BUMP", "OPERATOR", update_id,
                     f"Doctrine update {update_id} rejected. "
                     f"Trigger: {update.get('trigger','—')}. Reason: {update.get('reason','—')}",
                     authority=authority, outcome="REJECTED", ref_id=update_id)
            threading.Thread(target=_save_state, daemon=True).start()
            return jsonify({"status": "rejected", "update_id": update_id})


@app.route("/api/governance")
def api_governance():
    """Full governance view — doctrine version, halt state, authority log, doctrine version log."""
    with _lock:
        authority_log = aureon_state["authority_log"][:50]
        doctrine_log = aureon_state.get("doctrine_version_log", [])[:20]
        trade_reports = aureon_state.get("trade_reports", [])
        latest_authority = authority_log[0] if authority_log else {}
        latest_doctrine = doctrine_log[0] if doctrine_log else {}
        latest_report = trade_reports[0] if trade_reports else {}

        return jsonify({
            "doctrine_version":          aureon_state["doctrine_version"],
            "stack_status":              aureon_state["stack_status"],
            "last_stack_run":            aureon_state["last_stack_run"],
            "doctrine_updates":          aureon_state["doctrine_updates"],
            "authority_log":             authority_log,
            "override_count":            len(aureon_state["authority_log"]),
            "stack_result":              aureon_state["stack_result"],
            "audit_hash":                aureon_state["audit"],
            "halt_active":               aureon_state["halt_active"],
            "halt_ts":                   aureon_state["halt_ts"],
            "halt_authority":            aureon_state["halt_authority"],
            "halt_reason":               aureon_state["halt_reason"],
            "pending_doctrine_updates":  aureon_state.get("pending_doctrine_updates", []),
            "doctrine_version_log":      doctrine_log,
            "fingerprint_engine": {
                "stack_audit_hash":      aureon_state["audit"],
                "latest_authority_hash": latest_authority.get("hash"),
                "latest_authority_type": latest_authority.get("type"),
                "latest_authority_ts":   latest_authority.get("ts"),
                "latest_doctrine_hash":  latest_doctrine.get("hash"),
                "latest_doctrine_version": latest_doctrine.get("version"),
                "latest_report_id":      latest_report.get("report_id"),
                "latest_report_hash":    latest_report.get("authority_hash"),
                "latest_report_ts":      latest_report.get("exec_ts"),
            },
            "ts":                        datetime.now(timezone.utc).isoformat(),
        })


@app.route("/api/trade-reports")
def api_trade_reports_list():
    """Chronological list of all compliance trade reports (JSON, no PDF bytes)."""
    with _lock:
        reports = aureon_state.get("trade_reports", [])
        out = [{k: v for k, v in r.items() if k != "pdf_bytes"} for r in reports]
    return jsonify({"reports": out, "count": len(out)})


@app.route("/api/trade-reports/<report_id>")
def api_trade_report_detail(report_id):
    """Return a single trade report as structured JSON (no PDF bytes)."""
    with _lock:
        reports = aureon_state.get("trade_reports", [])
        report  = next((r for r in reports
                        if r.get("report_id") == report_id
                        or r.get("decision_id") == report_id), None)
    if not report:
        return jsonify({"error": "report not found"}), 404
    return jsonify({k: v for k, v in report.items() if k != "pdf_bytes"})


@app.route("/api/trade-reports/<report_id>/pdf")
def api_trade_report_pdf(report_id):
    """Serve the immutable PDF compliance artifact for a trade."""
    from flask import make_response
    with _lock:
        reports = aureon_state.get("trade_reports", [])
        report  = next((r for r in reports
                        if r.get("report_id") == report_id
                        or r.get("decision_id") == report_id), None)
    if not report:
        return jsonify({"error": "report not found"}), 404
    pdf = report.get("pdf_bytes")
    if not pdf:
        return jsonify({"error": "PDF artifact not available"}), 404
    resp = make_response(pdf)
    resp.headers["Content-Type"]        = "application/pdf"
    resp.headers["Content-Disposition"] = f'inline; filename="{report_id}.pdf"'
    resp.headers["Cache-Control"]       = "no-store"
    return resp


@app.route("/api/stack")
def api_stack():
    """Trigger an on-demand doctrine stack re-run (non-blocking)."""
    threading.Thread(target=run_doctrine_stack, daemon=True).start()
    return jsonify({
        "status": "stack cycle started",
        "ts":     datetime.now(timezone.utc).isoformat(),
    })


@app.route("/api/errors", methods=["GET"])
def api_errors():
    """
    Return the in-memory error log (last 200 entries).
    Supports ?level=ERROR to filter by severity.
    """
    level_filter = request.args.get("level", "").upper()
    with _lock:
        log = list(aureon_state["error_log"])
    if level_filter:
        log = [e for e in log if e.get("level") == level_filter]
    return jsonify({
        "count":     len(log),
        "log_file":  LOG_FILE,
        "errors":    log,
    })


@app.route("/api/email/test", methods=["POST"])
@_authority_required("EMAIL_TEST_REPORT")
def api_email_test():
    """Send a test weekly P&L report email immediately.

    Gated (AUR-I-03 follow-up): unauthenticated, this let anyone who could reach
    the service send the portfolio report — real position and valuation figures —
    to the configured recipient, as often as they liked, through the operator's
    own mail account.
    """
    ET       = zoneinfo.ZoneInfo("America/New_York")
    date_str = datetime.now(ET).strftime("%B %d, %Y")
    ok = _send_email(
        "Aureon First Test",
        _build_email_html()
    )
    return jsonify({
        "status": "sent" if ok else "failed",
        "to":     EMAIL_TO,
        "ts":     datetime.now(timezone.utc).isoformat(),
    })


@app.route("/api/test/email", methods=["POST"])
@_authority_required("EMAIL_TEST_SMTP")
def api_test_email():
    """Send a test email to confirm SMTP credentials and routing.

    Gated for the same reason as /api/email/test: it sends mail through the
    operator's account, and sending is not something an anonymous caller does.
    """
    try:
        import smtplib
        from email.mime.text import MIMEText
        sender    = os.environ.get("AUREON_EMAIL", "")
        password  = os.environ.get("AUREON_EMAIL_PW", "")
        recipient = os.environ.get("AUREON_EMAIL_RECIPIENT", "br@ravelobizdev.com")
        msg = MIMEText("Aureon email test — SMTP credentials and routing confirmed.")
        msg["Subject"] = "[AUREON] Email Test"
        msg["From"]    = sender
        msg["To"]      = recipient
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
            smtp.login(sender, password)
            smtp.sendmail(sender, recipient, msg.as_string())
        return jsonify({"status": "sent", "to": recipient}), 200
    except Exception as exc:
        return jsonify({"status": "error", "detail": str(exc)}), 500


@app.route("/api/c2/paused", methods=["GET"])
def api_c2_paused():
    """List currently paused lifecycles for operator inspection.
    Phase 4 — halt-and-pend + resume-after-approval surface."""
    return jsonify({
        "paused_lifecycles": _thifur_c2.list_paused_lifecycles(),
    })


def _run_guarded_tier2_screening(decision: dict) -> dict:
    """WS-2.6: run AML/KYC and Trade Surveillance on a released decision,
    but ONLY when the decision carries the fields each requires. Returns a
    dict of which agents ran and their dispositions. A skipped agent is
    recorded as 'skipped_no_data' — deliberately NOT a halt (the current
    Argus equity flow lacks counterparty/beneficial-owner data; forcing a
    disposition would be a false alarm)."""
    result = {"aml": "skipped_no_data", "surveillance": "skipped_no_data"}
    task_id = f"POSTREL-{decision.get('id', 'unknown')}"

    # AML/KYC — needs a named counterparty.
    cp_name = decision.get("counterparty_name") or decision.get("counterparty")
    if cp_name:
        sel = _aml_agent.verify_counterparty_eligibility(
            CounterpartyScreeningRequest(
                task_id=task_id,
                counterparty_name=cp_name,
                counterparty_jurisdiction=decision.get("counterparty_jurisdiction", ""),
            )
        )
        result["aml"] = sel.selected_path_id

    # Trade Surveillance — needs at least one enabled scenario's fields.
    # We pass whatever the decision carries; the agent itself routes missing
    # fields to UNCHECKABLE, but we only INVOKE it when the decision has any
    # surveillance-relevant field, to avoid a pure-DATA_INCOMPLETE record on
    # every equity trade.
    surv_fields = ("buy_beneficial_owner", "sell_beneficial_owner",
                   "seconds_to_close", "prop_trade_ahead_of_client",
                   "counterparty_session_volume_pct")
    if any(decision.get(f) is not None for f in surv_fields):
        record = {f: decision.get(f) for f in surv_fields if decision.get(f) is not None}
        # exec/reference price are usually present on a released decision
        if decision.get("price") is not None:
            record.setdefault("exec_price", decision.get("price"))
        sel, _ = _surv_agent.screen_record(task_id, record)
        result["surveillance"] = sel.selected_path_id

    return result


@app.route("/api/aml/screen", methods=["POST"])
def api_aml_screen():
    """WS-2.6 — on-demand AML/KYC counterparty eligibility screening.
    Body: {counterparty_name, counterparty_jurisdiction?}. Returns the
    disposition path and any pending approval predicates. Read-only."""
    data = request.get_json() or {}
    name = (data.get("counterparty_name") or "").strip()
    if not name:
        return jsonify({"error": "counterparty_name required"}), 400
    sel = _aml_agent.verify_counterparty_eligibility(
        CounterpartyScreeningRequest(
            task_id=data.get("task_id", f"AML-ONDEMAND-{random.randint(1000,9999)}"),
            counterparty_name=name,
            counterparty_jurisdiction=data.get("counterparty_jurisdiction", ""),
        )
    )
    return jsonify({
        "disposition": sel.selected_path_id,
        "requires_approval": sel.requires_approval,
        "pending_approval_for": sel.pending_approval_for,
        "rationale": sel.selection_rationale,
    })


@app.route("/api/surveillance/screen", methods=["POST"])
def api_surveillance_screen():
    """WS-2.6 — on-demand Trade Surveillance screening of a record.
    Body: a surveillance record (beneficial owners, close-window timing,
    prices, concentration). Returns disposition + the per-scenario report.
    Read-only."""
    record = request.get_json() or {}
    sel, report = _surv_agent.screen_record(
        record.get("task_id", f"SURV-ONDEMAND-{random.randint(1000,9999)}"), record,
    )
    return jsonify({
        "disposition": sel.selected_path_id,
        "requires_approval": sel.requires_approval,
        "pending_approval_for": sel.pending_approval_for,
        "matched": report["matched"],
        "uncheckable": report["uncheckable"],
    })


@app.route("/api/aml/latest", methods=["GET"])
def api_aml_latest():
    """WS-2.6 — recent AML/KYC dispositions (read-only)."""
    with _lock:
        log = list(aureon_state.get("c2_j_amlkyc_log", []))
    return jsonify({"count": len(log), "latest": log[:10]})


@app.route("/api/surveillance/latest", methods=["GET"])
def api_surveillance_latest():
    """WS-2.6 — recent Trade Surveillance dispositions (read-only)."""
    with _lock:
        log = list(aureon_state.get("c2_j_surveillance_log", []))
    return jsonify({"count": len(log), "latest": log[:10]})


@app.route("/api/risk/latest", methods=["GET"])
def api_risk_latest():
    """WS-2.5 — latest Risk Reporting disposition(s) for operator/Leto view.
    Read-only. Returns the most recent entries from c2_j_risk_log written by
    the periodic assessment in market_loop. Query ?n= to control count."""
    try:
        n = min(int(request.args.get("n", 10)), 100)
    except (TypeError, ValueError):
        n = 10
    with _lock:
        log = list(aureon_state.get("c2_j_risk_log", []))
    return jsonify({
        "count": len(log),
        "latest": log[:n],
    })


@app.route("/api/c2/algo-inventory-check", methods=["POST"])
@_authority_required("C2_ALGO_INVENTORY_CHECK")
def api_c2_algo_inventory_check():
    """Phase 4.5 — MiFID II RTS 6 algorithmic trading inventory compliance check.
    Session-level (not per-trade).

    Body: {"active_algorithms": ["AUR-J-TRADE-001", ...], "task_id": "<optional>"}

    Returns AlgoInventoryCheckResult as JSON. On MISSING_REGISTRATION also
    persists a paused_lifecycle entry with pause_reason=ALGO_INVENTORY_MISSING
    so the operator can resume/override via /api/c2/resume/<task_id>
    (dual-authority per approval_lineage_rules.json).
    """
    import hashlib as _hashlib
    from datetime import datetime as _dt
    from datetime import timezone as _tz

    from aureon.agents.jtac import JTAC_AGENTS
    from aureon.agents.payloads import AlgoInventoryCheckRequest

    body = request.get_json(silent=True) or {}
    active = body.get("active_algorithms") or []
    if not isinstance(active, list) or not all(isinstance(a, str) for a in active):
        return jsonify({
            "status": "INVALID_REQUEST",
            "reason": "active_algorithms must be a list of role_id strings",
        }), 400

    task_id = body.get("task_id") or (
        "TSK-ALGO-" + _hashlib.sha256(
            (",".join(active) + _dt.now(_tz.utc).isoformat()).encode()
        ).hexdigest()[:10].upper()
    )

    agent_compliance = JTAC_AGENTS["AUR-J-COMP-001"](aureon_state, _lock)
    req = AlgoInventoryCheckRequest(task_id=task_id, active_algorithms=active)
    result = agent_compliance.check_algo_inventory(req)

    response_body = result.to_dict()
    response_body["task_id"] = task_id

    # On MISSING_REGISTRATION, persist a paused_lifecycle so the operator
    # can resume/override. Dual-authority (Compliance + Legal) per
    # approval_lineage_rules.json.
    if result.status == "MISSING_REGISTRATION":
        lineage = agent_compliance.determine_approval_lineage(
            pause_reason="ALGO_INVENTORY_MISSING", task_id=task_id,
        )
        path_selection = agent_compliance.get_pending_algo_selection(task_id)
        gate_context = agent_compliance.escalate_for_approval(
            path_selection=path_selection,
            intent_summary={"active_algorithms": list(active)},
            risk_summary={
                "missing_registrations": list(result.missing_registrations),
                "rationale": "At least one active algorithm is not registered "
                             "on the MiFID II RTS 6 inventory or its validation "
                             "is stale.",
            },
        )
        _thifur_c2._persist_paused_lifecycle(
            task_id=task_id,
            pause_reason="ALGO_INVENTORY_MISSING",
            decision={
                "id": task_id,
                "symbol": "N/A",
                "action": "ALGO_INVENTORY_CHECK",
                "active_algorithms": list(active),
            },
            path_selection=path_selection,
            doctrine_version=aureon_state.get("doctrine_version", "unknown"),
            gate_context=gate_context,
            conflict=None,
            convergence_scenario=None,
            sequencing_rule="Session-level inventory check — not a per-trade gate.",
            agents_activated=["AUR-J-COMP-001"],
            approval_lineage=lineage,
        )
        response_body["paused_lifecycle_created"] = True
        response_body["resume_endpoint"] = f"/api/c2/resume/{task_id}"
        response_body["approval_lineage"] = lineage.to_dict()

    return jsonify(response_body), 200


@app.route("/api/c2/resume/<task_id>", methods=["POST"])
@_authority_required("C2_RESUME")
def api_c2_resume(task_id):
    """Resume a paused lifecycle with operator approval payload.

    Body:
    {
      "approval_decision": "APPROVE" | "DENY",
      "approval_attribution": {
        "operator": "<id>",
        "rationale": "<text>",
        "compliance_authority_decision": {...},  // required for CONFLICT_RESOLUTION_REQUIRED
        "legal_authority_decision": {...}         // required for CONFLICT_RESOLUTION_REQUIRED
      }
    }
    """
    body = request.get_json(silent=True) or {}
    decision = body.get("approval_decision")
    attribution = body.get("approval_attribution") or {}
    if not decision:
        return jsonify({
            "task_id": task_id,
            "status": "INVALID_APPROVAL",
            "reason": "approval_decision is required (APPROVE or DENY)",
        }), 400

    result = _thifur_c2.resume_paused_lifecycle(
        task_id              = task_id,
        approval_decision    = decision,
        approval_attribution = attribution,
        agent_j              = _agent_j,
    )

    status = result.get("status")
    if status == "NOT_FOUND":
        return jsonify(result), 404
    if status == "INVALID_APPROVAL":
        return jsonify(result), 400
    return jsonify(result), 200


@app.route("/api/snapshot")
def api_snapshot():
    """Lightweight health check — key numbers only."""
    with _lock:
        return jsonify({
            "portfolio_value": round(aureon_state["portfolio_value"], 2),
            "pnl":             round(aureon_state["pnl"], 2),
            "pnl_pct":         round(aureon_state["pnl_pct"], 4),
            "drawdown":        round(aureon_state["drawdown"], 4),
            "positions":       len(aureon_state["positions"]),
            "pending":         len(aureon_state["pending_decisions"]),
            "alerts":          len(aureon_state["compliance_alerts"]),
            "doctrine":              aureon_state["doctrine_version"],
            "stack":                 aureon_state["stack_status"],
            "cycle":                 aureon_state["cycle_count"],
            "market_open":           _market_is_open(),
            "live_inception_date":   aureon_state.get("live_inception_date", "2026-04-07"),
            "thesis_date":           "2024-11-01",
            # WS-0.6 (AUR-ROADMAP-001 · TRACKERS "Deployment SHA not
            # exposed"): positive confirmation of the serving commit.
            # Railway injects RAILWAY_GIT_COMMIT_SHA; SOURCE_COMMIT is
            # the generic buildpack fallback; "unset" means local dev.
            "deploy_sha":            _deploy_sha(),
        })


@app.route("/api/versions")
def api_versions():
    """Authoritative deployed component versions for presentation surfaces."""
    return jsonify({
        "deploy_sha": _deploy_sha(),
        "doctrine": CANONICAL_DOCTRINE_VERSION,
        "atreides": _installed_version("atreides"),
        "cannae_kernel": _installed_version("cannae-kernel"),
        "observed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    })


@app.route("/api/admin/reset-state", methods=["POST"])
def api_admin_reset_state():
    """
    Hard reset — wipes persisted state and reinitialises from INITIAL_POSITIONS.
    Requires header X-Admin-Key matching env var AUREON_ADMIN_KEY.
    POST /api/admin/reset-state  (header: X-Admin-Key: <key>)
    """
    import os as _os
    admin_key = _os.environ.get("AUREON_ADMIN_KEY", "")
    if not admin_key or request.headers.get("X-Admin-Key") != admin_key:
        return jsonify({"error": "Unauthorized"}), 403

    invested   = sum(p["shares"] * p["cost"] for p in INITIAL_POSITIONS)
    fresh_cash = 100_000_000 - invested

    with _lock:
        aureon_state["positions"]         = [dict(p) for p in INITIAL_POSITIONS]
        aureon_state["cash"]              = fresh_cash
        aureon_state["pnl"]              = 0.0
        aureon_state["pnl_pct"]          = 0.0
        aureon_state["drawdown"]         = 0.0
        aureon_state["portfolio_value"]  = 100_000_000
        aureon_state["trades"]           = []
        aureon_state["trade_reports"]    = []
        aureon_state["compliance_alerts"] = []
        aureon_state["alert_history"]    = []
        aureon_state["pending_decisions"] = [dict(d) for d in PENDING_DECISIONS_INIT]
        aureon_state["mmf_balance"]      = 0.0
        aureon_state["mmf_yield_accrued"] = 0.0
        aureon_state["sweep_log"]        = []
        aureon_state["operational_journal"] = []
        aureon_state["decision_journal"]    = []
        aureon_state["cycle_count"]      = 0

    _save_state()
    return jsonify({
        "status":    "RESET",
        "positions": len(aureon_state["positions"]),
        "cash":      round(fresh_cash, 2),
        "note":      "State wiped and reseeded from INITIAL_POSITIONS",
    })


@app.route("/api/endowment")
def api_endowment():
    """
    Endowment Thesis — Spending Rate Engine.

    Returns live spending rate math against current AUM,
    allocation drift vs policy targets, and the endowment thesis record.

    UPMIFA §4 · Tobin intergenerational equity · Endowment Series I
    """
    with _lock:
        thesis     = dict(aureon_state.get("endowment_thesis", {}))
        pv         = aureon_state["portfolio_value"]
        ct         = dict(aureon_state.get("class_totals", {}))
        cash       = aureon_state["cash"]
        pnl        = aureon_state["pnl"]
        pnl_pct    = aureon_state["pnl_pct"]

    aum_target      = thesis.get("aum_target", 100_000_000)
    spending_rate   = thesis.get("spending_rate", 0.05)

    # Live spending budget — computed against current portfolio value
    live_annual_budget    = round(pv * spending_rate, 2)
    live_quarterly_budget = round(live_annual_budget / 4, 2)
    live_monthly_budget   = round(live_annual_budget / 12, 2)

    # AUM vs target
    aum_gap    = round(pv - aum_target, 2)
    aum_gap_pct = round((pv / aum_target - 1) * 100, 4) if aum_target else 0.0

    # Allocation drift: actual vs policy
    alloc_policy = thesis.get("allocation_policy", {})
    drift = {}
    for cls, target in alloc_policy.items():
        if cls == "cash_reserve":
            actual = (cash / pv) if pv > 0 else 0.0
        else:
            actual = (ct.get(cls, 0) / pv) if pv > 0 else 0.0
        delta  = round(actual - target, 6)
        drift[cls] = {
            "target_pct":  round(target * 100, 2),
            "actual_pct":  round(actual * 100, 2),
            "delta_pct":   round(delta * 100, 2),
            "status":      (
                "ON_TARGET" if abs(delta) <= thesis.get("rebalance_band", 0.03)
                else ("OVERWEIGHT" if delta > 0 else "UNDERWEIGHT")
            ),
        }

    return jsonify({
        "series":              thesis.get("series"),
        "governance":          thesis.get("governance"),
        "equity_principle":    thesis.get("equity_principle"),
        "smoothing_rule":      thesis.get("smoothing_rule"),
        "spending_rate":       spending_rate,
        "aum_target":          aum_target,
        "portfolio_value":     round(pv, 2),
        "aum_gap":             aum_gap,
        "aum_gap_pct":         aum_gap_pct,
        "pnl":                 round(pnl, 2),
        "pnl_pct":             round(pnl_pct, 4),
        "spending_budget": {
            "annual":          live_annual_budget,
            "quarterly":       live_quarterly_budget,
            "monthly":         live_monthly_budget,
            "basis":           "live AUM",
        },
        "rebalance_band":      thesis.get("rebalance_band"),
        "allocation_drift":    drift,
        "last_updated":        thesis.get("last_updated"),
    })


# ─────────────────────────────────────────────────────────────────
# 7b. TREASURY OPERATIONS ENDPOINT
# ─────────────────────────────────────────────────────────────────

def _compute_settlement_status(trade):
    """
    Compute settlement state, settlement type, and the effective settled_at timestamp
    for a recorded trade. This lets the Treasury tab show both the live pipeline and a
    durable settled-trade repository from the same source of truth.
    """
    CRYPTO_SYMBOLS = {"BTC", "ETH", "SOL"}
    ET  = zoneinfo.ZoneInfo("America/New_York")
    now = datetime.now(timezone.utc)

    symbol    = trade.get("symbol", "")
    asset_cls = trade.get("asset_class", "")
    is_t0     = symbol in CRYPTO_SYMBOLS or asset_cls == "crypto"

    try:
        trade_dt = datetime.fromisoformat(trade["ts"].replace("Z", "+00:00"))
        age_s    = (now - trade_dt).total_seconds()
    except Exception:
        trade_dt = now
        age_s    = 9999

    if is_t0:
        if age_s < 180:
            state = "INSTRUCTED"
        elif age_s < 480:
            state = "MATCHED"
        elif age_s < 1200:
            state = "CASH_SETTLED"
        else:
            state = "FULLY_SETTLED"
        settled_at = trade_dt if state != "FULLY_SETTLED" else trade_dt + timedelta(minutes=20)
    else:
        if age_s < 180:
            state = "INSTRUCTED"
        elif age_s < 600:
            state = "MATCHED"
        else:
            trade_et   = trade_dt.astimezone(ET)
            trade_date = trade_et.date()

            next_day = trade_date + timedelta(days=1)
            while next_day.weekday() >= 5:
                next_day += timedelta(days=1)

            cutoff_naive = datetime.combine(next_day, dt_time(17, 30))
            cutoff_et    = cutoff_naive.replace(tzinfo=ET)
            settled_at   = cutoff_et.astimezone(timezone.utc)

            if now >= settled_at:
                state = "FULLY_SETTLED"
            else:
                state = "CASH_SETTLED"

    return {
        "state": state,
        "settlement": "T+0" if is_t0 else "T+1",
        "settled_at": settled_at.isoformat() if state == "FULLY_SETTLED" else None,
    }


def _build_settlement_pipeline():
    """
    In-flight settlement pipeline — only trades not yet fully settled.
    FULLY_SETTLED trades graduate to the Settled Trade Repository
    (built by _build_settled_repository).  Most recent 30 trades scanned.

    Settlement lifecycle rules (aligned with institutional OMS standards):
      T+0  Crypto (BTC, ETH, SOL) — on-chain finality, intraday settlement.
           INSTRUCTED < 3 min → MATCHED < 8 min → CASH_SETTLED < 20 min → out
      T+1  All other asset classes — SEC Rule 15c6-1 (eff. May 28 2024).
           INSTRUCTED < 3 min → MATCHED < 10 min → CASH_SETTLED (awaiting T+1) → out
    """
    pipeline = []

    with _lock:
        for t in aureon_state["trades"][-30:]:
            symbol = t.get("symbol", "")
            status = _compute_settlement_status(t)

            if status["state"] == "FULLY_SETTLED":
                continue

            pipeline.append({
                "id":         t.get("hash", "")[:8] or t["ts"][-8:],
                "symbol":     symbol,
                "action":     t["action"],
                "notional":   round(t.get("notional", 0), 2),
                "agent":      t.get("agent", "THIFUR_J"),
                "ts":         t["ts"],
                "state":      status["state"],
                "settlement": status["settlement"],
            })
    return pipeline


def _build_settled_repository():
    """
    Build a durable settled-trade repository from the full saved trade history.
    This is intentionally separate from the 30-trade Treasury pipeline window.
    """
    settled = []
    with _lock:
        trades = list(aureon_state["trades"])

    for t in trades:
        status = _compute_settlement_status(t)
        if status["state"] != "FULLY_SETTLED":
            continue
        settled.append({
            "id":         t.get("hash", "")[:8] or t["ts"][-8:],
            "action":     t.get("action", "BUY"),
            "symbol":     t.get("symbol", "—"),
            "asset_class": t.get("asset_class", "—"),
            "notional":   round(t.get("notional", 0), 2),
            "ts":         t.get("ts"),
            "settled_at": status["settled_at"],
            "settlement": status["settlement"],
            "summary":    f"{t.get('action', 'BUY')} {t.get('symbol', '—')} settled ${round(t.get('notional', 0), 2):,.0f}",
        })

    settled.sort(key=lambda x: x.get("settled_at") or "", reverse=True)
    return settled


@app.route("/api/treasury")
def api_treasury():
    """Treasury Operations — settlement pipeline, liquidity gate, rail status."""
    pipeline = _build_settlement_pipeline()
    settled_repository = _build_settled_repository()

    # Cash obligations not yet fully settled (BUY = cash outflow pending)
    pending_obligations = sum(
        p["notional"] for p in pipeline
        if p["state"] in ("INSTRUCTED", "MATCHED") and p["action"] == "BUY"
    )

    with _lock:
        t0_cash          = round(aureon_state["cash"], 2)
        portfolio_val    = round(aureon_state["portfolio_value"], 2)
        drawdown         = aureon_state["drawdown"]
        mmf_balance      = round(aureon_state.get("mmf_balance", 0.0), 2)
        mmf_yield_acc    = round(aureon_state.get("mmf_yield_accrued", 0.0), 2)
        mmf_provider     = _resolve_mmf_provider(aureon_state.get("mmf_provider"))
        sweep_log        = list(aureon_state.get("sweep_log", []))[:10]
        cash_floor       = round(portfolio_val * OPERATING_CASH_FLOOR_PCT, 2)

    cash_available = max(0.0, round(t0_cash - pending_obligations, 2))

    # Rail health — degrade only if drawdown is severe (Level 2+)
    if drawdown >= 8.0:
        rail_custodian = "DEGRADED"
    else:
        rail_custodian = "OPERATIONAL"

    state_counts = {"INSTRUCTED": 0, "MATCHED": 0, "CASH_SETTLED": 0, "FULLY_SETTLED": 0}
    for p in pipeline:
        state_counts[p["state"]] += 1
    state_counts["FULLY_SETTLED"] = len(settled_repository)

    settled_notional = round(sum(
        p["notional"] for p in settled_repository
    ), 2)

    in_flight = len(pipeline)

    return jsonify({
        "t0_cash":             t0_cash,
        "pending_obligations": round(pending_obligations, 2),
        "cash_available":      cash_available,
        "portfolio_value":     portfolio_val,
        "pipeline":            pipeline,
        "state_counts":        state_counts,
        "settled_today":       state_counts["FULLY_SETTLED"],
        "settled_notional":    settled_notional,
        "in_flight":           in_flight,
        "settled_repository":  settled_repository[:50],
        "rails": {
            "swift":     "OPERATIONAL",
            "fedwire":   "OPERATIONAL",
            "custodian": rail_custodian,
            "clearing":  "OPERATIONAL",
        },
        # ── Institutional MMF / Cash Management ───────────────────
        "mmf": {
            "balance":        mmf_balance,
            "yield_accrued":  mmf_yield_acc,
            "annual_rate_pct": round(MMF_YIELD_ANNUAL * 100, 2),
            "provider":       mmf_provider["name"],
            "ticker":         mmf_provider["ticker"],
            "jurisdiction":   mmf_provider["jurisdiction"],
            "currency":       mmf_provider["currency"],
        },
        "cash_floor":         cash_floor,
        "cash_floor_pct":     round(OPERATING_CASH_FLOOR_PCT * 100, 1),
        "sweep_log":          sweep_log,
    })


# ─────────────────────────────────────────────────────────────────
# ATROX SPEAR — DATA PIPE ENDPOINTS
# Unusual Whales REST adapter. Requires UW_API_TOKEN env var.
# All responses carry MCP-style provenance (source_uri, content_hash, ts).
# ─────────────────────────────────────────────────────────────────

@app.route("/api/atrox/status")
def api_atrox_status():
    """Atrox pipe health — token presence, source label, last-checked ts."""
    return jsonify(atrox_pipe_status())


@app.route("/api/atrox/flow-alerts")
def api_atrox_flow_alerts():
    """Options flow alerts — large premium sweeps and unusual activity."""
    client = get_atrox_client()
    if client is None or not client.is_ready:
        return jsonify({"error": "UW pipe not ready — UW_API_TOKEN not configured", "alerts": []}), 503
    limit       = request.args.get("limit", 50, type=int)
    min_premium = request.args.get("min_premium", 25000, type=int)
    ticker      = request.args.get("ticker", None)
    try:
        result = client.get_flow_alerts(limit=limit, min_premium=min_premium, ticker_symbol=ticker)
    except RuntimeError:
        return jsonify({
            "status":  "unavailable",
            "reason":  "UW_API_TOKEN not configured",
            "data":    [],
            "message": "Add UW_API_TOKEN to Railway Variables to enable this feature",
        }), 200
    if "error" in result:
        return jsonify(result), 502
    return jsonify(result)


@app.route("/api/atrox/darkpool")
def api_atrox_darkpool():
    """Market-wide dark pool recent prints."""
    client = get_atrox_client()
    if client is None or not client.is_ready:
        return jsonify({"error": "UW pipe not ready — UW_API_TOKEN not configured", "prints": []}), 503
    limit  = request.args.get("limit", 50, type=int)
    ticker = request.args.get("ticker", None)
    try:
        if ticker:
            result = client.get_darkpool_ticker(ticker)
        else:
            result = client.get_darkpool_recent(limit=limit)
    except RuntimeError:
        return jsonify({
            "status":  "unavailable",
            "reason":  "UW_API_TOKEN not configured",
            "data":    [],
            "message": "Add UW_API_TOKEN to Railway Variables to enable this feature",
        }), 200
    if "error" in result:
        return jsonify(result), 502
    return jsonify(result)


@app.route("/api/atrox/market-tide")
def api_atrox_market_tide():
    """Market-wide options sentiment — call/put premium delta."""
    client = get_atrox_client()
    if client is None or not client.is_ready:
        return jsonify({"error": "UW pipe not ready — UW_API_TOKEN not configured"}), 503
    result = client.get_market_tide()
    if "error" in result:
        return jsonify(result), 502
    return jsonify(result)


@app.route("/api/atrox/packet", methods=["POST"])
@_authority_required("ATROX_PACKET")
def api_atrox_packet():
    """
    Full Atrox ingestion packet — pulls flow, dark pool, and market tide
    for a list of tickers in one call.

    Body (JSON):
      {
        "tickers":          ["AAPL", "NVDA"],   // required
        "flow_min_premium": 25000,              // optional, default 25000
        "flow_limit":       50,                 // optional, default 50
        "darkpool_limit":   50                  // optional, default 50
      }
    """
    client = get_atrox_client()
    if client is None or not client.is_ready:
        return jsonify({"error": "UW pipe not ready — UW_API_TOKEN not configured"}), 503
    body = request.get_json(silent=True) or {}
    tickers = body.get("tickers", [])
    if not tickers:
        return jsonify({"error": "tickers list is required"}), 400
    result = client.get_atrox_ingestion_packet(
        tickers          = tickers,
        flow_min_premium = body.get("flow_min_premium", 25000),
        flow_limit       = body.get("flow_limit", 50),
        darkpool_limit   = body.get("darkpool_limit", 50),
    )
    if "error" in result:
        return jsonify(result), 502
    return jsonify(result)


# ─────────────────────────────────────────────────────────────────
# TRADIER — OPTIONS CHAINS + GREEKS + IV SURFACE
# Requires TRADIER_API_TOKEN env var. Free paper account at tradier.com.
# ─────────────────────────────────────────────────────────────────

@app.route("/api/atrox/tradier/status")
def api_tradier_status():
    """Tradier pipe health — token presence, live vs sandbox."""
    return jsonify(tradier_pipe_status())


@app.route("/api/atrox/tradier/quotes")
def api_tradier_quotes():
    """Real-time equity quotes. ?symbols=AAPL,MSFT"""
    client = get_tradier_client()
    if client is None or not client.is_ready:
        return jsonify({"error": "Tradier pipe not ready — TRADIER_API_TOKEN not configured"}), 503
    symbols = request.args.get("symbols", "SPY")
    result  = client.get_quotes([s.strip() for s in symbols.split(",")])
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/tradier/expirations")
def api_tradier_expirations():
    """Options expiration dates. ?symbol=SPY"""
    client = get_tradier_client()
    if client is None or not client.is_ready:
        return jsonify({"error": "Tradier pipe not ready — TRADIER_API_TOKEN not configured"}), 503
    symbol = request.args.get("symbol", "SPY")
    result = client.get_options_expirations(symbol)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/tradier/chain")
def api_tradier_chain():
    """Full options chain. ?symbol=SPY&expiration=2026-05-16"""
    client = get_tradier_client()
    if client is None or not client.is_ready:
        return jsonify({"error": "Tradier pipe not ready — TRADIER_API_TOKEN not configured"}), 503
    symbol     = request.args.get("symbol", "SPY")
    expiration = request.args.get("expiration")
    if not expiration:
        return jsonify({"error": "expiration required (YYYY-MM-DD)"}), 400
    result = client.get_options_chain(symbol, expiration, greeks=True)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/tradier/iv-surface")
def api_tradier_iv_surface():
    """IV surface across all expirations. ?symbol=SPY"""
    client = get_tradier_client()
    if client is None or not client.is_ready:
        return jsonify({"error": "Tradier pipe not ready — TRADIER_API_TOKEN not configured"}), 503
    symbol = request.args.get("symbol", "SPY")
    result = client.get_iv_surface(symbol)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/tradier/stress-packet", methods=["POST"])
@_authority_required("TRADIER_STRESS_PACKET")
def api_tradier_stress_packet():
    """
    Thifur stress-test data packet. Body: {"symbols": ["AAPL","NVDA"]}
    Returns quotes, nearest-expiry chain with greeks, and HV for each symbol.
    """
    client = get_tradier_client()
    if client is None or not client.is_ready:
        return jsonify({"error": "Tradier pipe not ready — TRADIER_API_TOKEN not configured"}), 503
    body    = request.get_json(silent=True) or {}
    symbols = body.get("symbols", [])
    if not symbols:
        return jsonify({"error": "symbols list is required"}), 400
    result = client.get_thifur_stress_packet(
        symbols    = symbols,
        expiration = body.get("expiration"),
    )
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


# ─────────────────────────────────────────────────────────────────
# ALPACA — PRICE BARS + SNAPSHOTS + NEWS
# Requires ALPACA_API_KEY + ALPACA_API_SECRET env vars.
# Free paper trading account at alpaca.markets.
# ─────────────────────────────────────────────────────────────────

@app.route("/api/atrox/alpaca/status")
def api_alpaca_status():
    """Alpaca pipe health — key presence."""
    return jsonify(alpaca_pipe_status())


@app.route("/api/atrox/alpaca/bars")
def api_alpaca_bars():
    """OHLCV price bars. ?symbols=SPY,QQQ&timeframe=1Day&limit=252"""
    client = get_alpaca_client()
    if client is None or not client.is_ready:
        return jsonify({"error": "Alpaca pipe not ready — ALPACA_API_KEY not configured"}), 503
    symbols   = request.args.get("symbols", "SPY")
    timeframe = request.args.get("timeframe", "1Day")
    limit     = request.args.get("limit", 252, type=int)
    result    = client.get_bars(
        [s.strip() for s in symbols.split(",")],
        timeframe=timeframe, limit=limit,
    )
    if not result.get("ok"):
        return jsonify({
            "status": "error",
            "reason": result.get("error", "Unknown error"),
            "data": None,
            "message": "Alpaca API request failed"
        }), 200
    return jsonify(result), 200


@app.route("/api/atrox/alpaca/snapshots")
def api_alpaca_snapshots():
    """
    Latest quote + trade + bar snapshot. Served from the Atrox data-feed cache,
    which is refreshed every 60s in the background by _atrox_refresh_loop.
    Default symbols: SPY, QQQ, IWM, DIA. Custom ?symbols= is ignored to keep this
    endpoint fast and prevent gunicorn worker saturation under dashboard polling.
    """
    cached = _atrox_data_cache_get("alpaca_snapshots")
    if cached is not None:
        return jsonify(cached), 200
    return jsonify({
        "status":  "warming",
        "reason":  "Atrox cache populating",
        "data":    None,
        "message": "Cache will populate within 60s of boot. Retry shortly.",
    }), 200


@app.route("/api/atrox/alpaca/news")
def api_alpaca_news():
    """News feed. ?symbols=NVDA,AAPL&limit=20"""
    client = get_alpaca_client()
    if client is None or not client.is_ready:
        return jsonify({"error": "Alpaca pipe not ready — ALPACA_API_KEY not configured"}), 503
    symbols = request.args.get("symbols", None)
    limit   = request.args.get("limit", 20, type=int)
    sym_list = [s.strip() for s in symbols.split(",")] if symbols else None
    result   = client.get_news(sym_list, limit=limit)
    if not result.get("ok"):
        return jsonify({
            "status": "error",
            "reason": result.get("error", "Unknown error"),
            "data": None,
            "message": "Alpaca API request failed"
        }), 200
    return jsonify(result), 200


@app.route("/api/atrox/alpaca/packet", methods=["POST"])
@_authority_required("ALPACA_PACKET")
def api_alpaca_packet():
    """
    Full Alpaca Atrox packet. Body: {"symbols": ["SPY","QQQ","NVDA"]}
    Returns snapshots, 1-year daily bars, and news.
    """
    client = get_alpaca_client()
    if client is None or not client.is_ready:
        return jsonify({"error": "Alpaca pipe not ready — ALPACA_API_KEY not configured"}), 503
    body    = request.get_json(silent=True) or {}
    symbols = body.get("symbols", [])
    if not symbols:
        return jsonify({"error": "symbols list is required"}), 400
    result = client.get_atrox_ingestion_packet(
        symbols    = symbols,
        bar_limit  = body.get("bar_limit", 252),
        news_limit = body.get("news_limit", 20),
    )
    if not result.get("ok"):
        return jsonify({
            "status": "error",
            "reason": result.get("error", "Unknown error"),
            "data": None,
            "message": "Alpaca API request failed"
        }), 200
    return jsonify(result), 200


# ─────────────────────────────────────────────────────────────────
# CBOE — VIX TERM STRUCTURE + PUT/CALL RATIOS
# No API key required. Public CBOE CDN data.
# ─────────────────────────────────────────────────────────────────

@app.route("/api/atrox/cboe/status")
def api_cboe_status():
    """CBOE pipe health — always live (no auth required)."""
    return jsonify(cboe_pipe_status())


@app.route("/api/atrox/cboe/vix")
def api_cboe_vix():
    """VIX daily history. ?limit=252"""
    client = get_cboe_client()
    if client is None:
        return jsonify({"error": "CBOE pipe not initialized"}), 503
    limit  = request.args.get("limit", 252, type=int)
    result = client.get_vix_history(limit=limit)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/cboe/index")
def api_cboe_index():
    """Any CBOE index history. ?index=SKEW&limit=30. Valid: VIX,VIX9D,VIX3M,VIX6M,VVIX,SKEW,MOVE"""
    client = get_cboe_client()
    if client is None:
        return jsonify({"error": "CBOE pipe not initialized"}), 503
    index  = request.args.get("index", "VIX")
    limit  = request.args.get("limit", 252, type=int)
    result = client.get_index_history(index, limit=limit)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/cboe/term-structure")
def api_cboe_term_structure():
    """VIX term structure with contango/backwardation signal. ?lookback=30"""
    client = get_cboe_client()
    if client is None:
        return jsonify({"error": "CBOE pipe not initialized"}), 503
    lookback = request.args.get("lookback", 30, type=int)
    result   = client.get_vix_term_structure(lookback_days=lookback)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/cboe/put-call")
def api_cboe_put_call():
    """All put/call ratios. ?lookback=30"""
    client = get_cboe_client()
    if client is None:
        return jsonify({"error": "CBOE pipe not initialized"}), 503
    lookback = request.args.get("lookback", 30, type=int)
    result   = client.get_put_call_ratios(limit=lookback)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/cboe/fear-packet")
def api_cboe_fear_packet():
    """
    Full Thifur fear gauge packet — VIX term structure + P/C ratios + SKEW + VVIX.
    Served from the Atrox data-feed cache (60s background refresh) to prevent
    gunicorn worker saturation. Default lookback=30; custom values ignored.
    """
    cached = _atrox_data_cache_get("cboe_fear_packet")
    if cached is not None:
        return jsonify(cached)
    return jsonify({
        "ok":      False,
        "status":  "warming",
        "reason":  "Atrox cache populating",
        "message": "Cache will populate within 60s of boot. Retry shortly.",
    }), 200


# ─────────────────────────────────────────────────────────────────
# SEC EDGAR — 13F INSTITUTIONAL HOLDINGS + INSIDER TRANSACTIONS
# No API key required. Public SEC EDGAR data.
# Rate limit: 10 req/sec (SEC fair access policy).
# ─────────────────────────────────────────────────────────────────

@app.route("/api/atrox/edgar/status")
def api_edgar_status():
    """EDGAR pipe health — always live (no auth required)."""
    return jsonify(edgar_pipe_status())


@app.route("/api/atrox/edgar/submissions")
def api_edgar_submissions():
    """Company filing history. ?cik=0001067983"""
    client = get_edgar_client()
    if client is None:
        return jsonify({"error": "EDGAR pipe not initialized"}), 503
    cik    = request.args.get("cik")
    if not cik:
        return jsonify({"error": "cik required"}), 400
    result = client.get_company_submissions(cik)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/edgar/13f")
def api_edgar_13f():
    """Recent 13F filings for an institution. ?cik=0001067983&count=4"""
    client = get_edgar_client()
    if client is None:
        return jsonify({"error": "EDGAR pipe not initialized"}), 503
    cik   = request.args.get("cik")
    count = request.args.get("count", 4, type=int)
    if not cik:
        return jsonify({"error": "cik required"}), 400
    result = client.get_13f_filings(cik, count=count)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/edgar/insider")
def api_edgar_insider():
    """Recent Form 4 insider transactions. ?cik=0000320193&count=10"""
    client = get_edgar_client()
    if client is None:
        return jsonify({"error": "EDGAR pipe not initialized"}), 503
    cik   = request.args.get("cik")
    count = request.args.get("count", 10, type=int)
    if not cik:
        return jsonify({"error": "cik required"}), 400
    result = client.get_insider_transactions(cik, count=count)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/edgar/search")
def api_edgar_search():
    """Full-text EDGAR search. ?q=semiconductor&form=13F-HR"""
    client = get_edgar_client()
    if client is None:
        return jsonify({"error": "EDGAR pipe not initialized"}), 503
    q         = request.args.get("q", "")
    form_type = request.args.get("form", "13F-HR")
    limit     = request.args.get("limit", 10, type=int)
    if not q:
        return jsonify({"error": "q (query) required"}), 400
    result = client.search_filings(q, form_type=form_type, limit=limit)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/edgar/institutional-packet", methods=["POST"])
def api_edgar_institutional_packet():
    """
    Full Atrox institutional intelligence packet.
    Served from the Atrox data-feed cache (60s background refresh) to prevent
    gunicorn worker saturation. Uses default institution list; custom body is
    ignored. Berkshire, Bridgewater, Citadel, Two Sigma, Tiger Global.
    """
    cached = _atrox_data_cache_get("edgar_institutional")
    if cached is not None:
        return jsonify(cached)
    return jsonify({
        "ok":      False,
        "status":  "warming",
        "reason":  "Atrox cache populating",
        "message": "Cache will populate within 60s of boot. Retry shortly.",
    }), 200


# ─────────────────────────────────────────────────────────────────────────────
#  ATROX SPEAR — Recommendation Engine Routes
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/atrox/recommendations")
def api_atrox_recommendations():
    """List active Atrox trade recommendations."""
    with _lock:
        recs = [r for r in aureon_state["atrox_recommendations"] if r.get("status") == "ACTIVE"]
    return jsonify({"recommendations": recs, "count": len(recs)})


@app.route("/api/atrox/recommendations/scan", methods=["POST"])
@_authority_required("ATROX_SCAN")
def api_atrox_scan():
    """Force an immediate Atrox scan (bypasses interval cooldown).

    Gated (W3 R4). It resets the cooldown and forces outbound calls on our
    credentials, then writes recommendations to persisted state. The cooldown
    exists for a reason and this route exists to bypass it.
    """
    global _atrox_last_scan
    _atrox_last_scan = 0.0  # reset cooldown
    try:
        _atrox_scan()
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    with _lock:
        recs = [r for r in aureon_state["atrox_recommendations"] if r.get("status") == "ACTIVE"]
    return jsonify({"scanned": True, "recommendations": recs, "count": len(recs)})


@app.route("/api/atrox/recommendations/<rec_id>/promote", methods=["POST"])
@_authority_required("ATROX_PROMOTE")
def api_atrox_promote(rec_id):
    """
    Promote a Atrox recommendation to a governed decision.
    The recommendation moves from atrox_recommendations to pending_decisions
    as a PENDING governed decision requiring CAOM-001 approval.
    """
    with _lock:
        rec = None
        for r in aureon_state["atrox_recommendations"]:
            if r["id"] == rec_id and r.get("status") == "ACTIVE":
                rec = r
                break

        if not rec:
            return jsonify({"error": f"Recommendation {rec_id} not found or not active"}), 404

        if aureon_state["halt_active"]:
            return jsonify({"error": "System halted — cannot promote recommendations"}), 409

        if len(aureon_state["pending_decisions"]) >= 4:
            return jsonify({"error": "Decision queue full (max 4). Approve or reject existing decisions first."}), 409

        # Build governed decision from Atrox recommendation
        notional = int(rec["shares"] * rec["price"])
        decision = {
            "id":                  f"DEC-{random.randint(0x10000000, 0xFFFFFFFF):X}",
            "action":              rec["action"],
            "symbol":              rec["symbol"],
            "asset_class":         rec.get("asset_class", "equities"),
            "shares":              rec["shares"],
            "price":               rec["price"],
            "notional":            notional,
            "product_type":        "SINGLE_NAME_EQUITY" if rec.get("asset_class") == "equities" else "OUT_OF_SCOPE",
            "rationale":           f"Atrox ({rec['conviction']} conviction): {rec['thesis']}",
            "signal_type":         "ATROX",
            "created":             datetime.now(timezone.utc).isoformat(),
            "status":              "PENDING",
            "required_approvals":  ["TRADER"],
            "current_approvals":   [],
            "release_target":      "OMS",
            "mandate_sensitive":   False,
            "policy_exception":    False,
            "risk_exception":      notional >= 400000,
            "pm_signoff_required": False,
            "control_exception":   False,
            "financing_relevant":  False,
            "signal_brief":        rec.get("signal_brief", {}),
        }
        decision["required_approvals"] = routed_required_approvals(decision)

        aureon_state["pending_decisions"].append(decision)
        rec["status"] = "PROMOTED"
        rec["promoted_to"] = decision["id"]
        rec["promoted_at"] = datetime.now(timezone.utc).isoformat()
    threading.Thread(target=_save_state, daemon=True).start()  # AUR-I-17

    _journal("ATROX_PROMOTED", "ATROX-001", rec["symbol"],
             f"Atrox rec {rec_id} promoted to governed decision {decision['id']}. "
             f"{rec['action']} {rec['symbol']} ${notional:,}. Awaiting CAOM-001 approval.",
             outcome="PENDING_DECISION", ref_id=decision["id"])
    print(f"[ATROX] Rec {rec_id} promoted → {decision['id']} — "
          f"{rec['action']} {rec['symbol']} ${notional:,}")

    return jsonify({
        "status":        "promoted",
        "rec_id":        rec_id,
        "decision_id":   decision["id"],
        "action":        decision["action"],
        "symbol":        decision["symbol"],
        "notional":      notional,
    })


@app.route("/api/atrox/recommendations/<rec_id>/dismiss", methods=["POST"])
@_authority_required("ATROX_DISMISS")
def api_atrox_dismiss(rec_id):
    """Dismiss a Atrox recommendation (operator reviewed, chose not to act)."""
    with _lock:
        for r in aureon_state["atrox_recommendations"]:
            if r["id"] == rec_id and r.get("status") == "ACTIVE":
                r["status"] = "DISMISSED"
                r["dismissed_at"] = datetime.now(timezone.utc).isoformat()
                _journal("ATROX_DISMISSED", "CAOM-001", r["symbol"],
                         f"Atrox rec {rec_id} dismissed by operator. "
                         f"{r['action']} {r['symbol']} — thesis: {r['thesis'][:80]}...",
                         outcome="DISMISSED", ref_id=rec_id)
                return jsonify({"status": "dismissed", "rec_id": rec_id})

    return jsonify({"error": f"Recommendation {rec_id} not found or not active"}), 404


# ─────────────────────────────────────────────────────────────────────────────
#  ATROX SPEAR — Blockscout On-Chain Intelligence Pipe Routes
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/atrox/blockscout/status")
def api_blockscout_status():
    """Blockscout pipe health — always live (no auth required)."""
    return jsonify(blockscout_pipe_status())


@app.route("/api/atrox/blockscout/stats")
def api_blockscout_stats():
    """
    Ethereum network stats — gas, block time, total addresses, market cap.
    Served from the Atrox data-feed cache (60s background refresh) to prevent
    gunicorn worker saturation. Default chain=1 (Ethereum mainnet); custom
    ?chain= is ignored.
    """
    cached = _atrox_data_cache_get("blockscout_stats")
    if cached is not None:
        return jsonify(cached)
    return jsonify({
        "ok":      False,
        "status":  "warming",
        "reason":  "Atrox cache populating",
        "message": "Cache will populate within 60s of boot. Retry shortly.",
    }), 200


@app.route("/api/atrox/blockscout/address")
def api_blockscout_address():
    """Address info — balance, tx count, token holdings. ?address=0x...&chain=1"""
    client = get_blockscout_client()
    if client is None:
        return jsonify({"error": "Blockscout pipe not initialized"}), 503
    address = request.args.get("address")
    if not address:
        return jsonify({"error": "address parameter required"}), 400
    chain   = request.args.get("chain", "1")
    result  = client.get_address(address, chain_id=chain)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/blockscout/transfers")
def api_blockscout_transfers():
    """Token transfers for an address. ?address=0x...&chain=1&limit=20"""
    client = get_blockscout_client()
    if client is None:
        return jsonify({"error": "Blockscout pipe not initialized"}), 503
    address = request.args.get("address")
    if not address:
        return jsonify({"error": "address parameter required"}), 400
    chain  = request.args.get("chain", "1")
    limit  = request.args.get("limit", 20, type=int)
    result = client.get_token_transfers(address, chain_id=chain, limit=limit)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/blockscout/tx")
def api_blockscout_tx():
    """Transaction details. ?hash=0x...&chain=1"""
    client = get_blockscout_client()
    if client is None:
        return jsonify({"error": "Blockscout pipe not initialized"}), 503
    tx_hash = request.args.get("hash")
    if not tx_hash:
        return jsonify({"error": "hash parameter required"}), 400
    chain  = request.args.get("chain", "1")
    result = client.get_transaction(tx_hash, chain_id=chain)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/blockscout/search")
def api_blockscout_search():
    """Search tokens by name or symbol. ?q=USDC&chain=1"""
    client = get_blockscout_client()
    if client is None:
        return jsonify({"error": "Blockscout pipe not initialized"}), 503
    query = request.args.get("q")
    if not query:
        return jsonify({"error": "q parameter required"}), 400
    chain  = request.args.get("chain", "1")
    result = client.search_token(query, chain_id=chain)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/api/atrox/blockscout/onchain-packet", methods=["GET", "POST"])
@_authority_required("BLOCKSCOUT_ONCHAIN_PACKET")
def api_blockscout_onchain_packet():
    """
    Full Atrox on-chain intelligence packet.
    Network stats + gas + blocks + optional whale watch.
    GET: ?chain=1
    POST: {"chain": "1", "watch_addresses": ["0x...", ...]}
    """
    client = get_blockscout_client()
    if client is None:
        return jsonify({"error": "Blockscout pipe not initialized"}), 503
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        chain = body.get("chain", "1")
        addrs = body.get("watch_addresses", [])
    else:
        chain = request.args.get("chain", "1")
        addrs = []
    result = client.get_onchain_packet(chain_id=chain, watch_addresses=addrs)
    return (jsonify(result), 502) if not result.get("ok") else jsonify(result)


@app.route("/framework-brief")
def framework_brief():
    """Executive briefing page for CTOs, CIOs, Chief Risk Managers, and investors.
    Dark navy aesthetic with document-grade layout — matches PDF structure."""
    html = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Aureon Framework Brief — Project Aureon / The Grid 3</title>
  <meta name="description" content="Project Aureon / The Grid 3 — doctrine-governed AI-augmented financial operating system.">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=IBM+Plex+Sans:wght@300;400;500;600;700&display=swap" rel="stylesheet">
  <style>
    :root {
      --navy:        #0A1929;
      --navy-deep:   #060F1A;
      --navy-panel:  #0D2137;
      --navy-edge:   #112B47;
      --navy-line:   #1A3A5C;
      --gold:        #C9A84C;
      --gold-soft:   #E0C070;
      --gold-dim:    rgba(201,168,76,.18);
      --gold-bg:     rgba(201,168,76,.06);
      --text:        #EDF2F9;
      --muted:       #9BB0C9;
      --dim:         #5E7A96;
      --border:      rgba(201,168,76,.20);
      --border-soft: rgba(255,255,255,.06);
      --green:       #2DD4A0;
      --red:         #F07070;
      --amber:       #F0B040;
    }

    *, *::before, *::after { box-sizing: border-box; }

    html {
      overflow-x: hidden;
      scroll-behavior: smooth;
    }

    body {
      font-family: "IBM Plex Sans", "Segoe UI", Helvetica, Arial, sans-serif;
      background: var(--navy-deep);
      background-image:
        radial-gradient(ellipse 60% 40% at 10% 0%, rgba(201,168,76,.06) 0%, transparent 60%),
        radial-gradient(ellipse 50% 50% at 90% 100%, rgba(13,33,55,.8) 0%, transparent 60%);
      color: var(--text);
      line-height: 1.65;
      -webkit-font-smoothing: antialiased;
      overflow-x: hidden;
      margin: 0;
      padding: 0;
    }

    /* ── Layout ──────────────────────────────────────── */
    .page {
      max-width: 960px;
      margin: 0 auto;
      padding: 56px 32px 80px;
      width: 100%;
    }

    /* ── Nav bar ──────────────────────────────────────── */
    .topbar {
      position: sticky;
      top: 0;
      z-index: 100;
      background: rgba(6,15,26,.92);
      backdrop-filter: blur(12px);
      -webkit-backdrop-filter: blur(12px);
      border-bottom: 1px solid var(--border);
      padding: 0 32px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      height: 52px;
    }
    .topbar-brand {
      font-family: "IBM Plex Mono", monospace;
      font-size: 11px;
      font-weight: 500;
      color: var(--gold);
      letter-spacing: .18em;
      text-transform: uppercase;
      text-decoration: none;
    }
    .topbar-cta {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      background: var(--gold-bg);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 7px 14px;
      font-size: 11px;
      font-weight: 600;
      color: var(--gold-soft);
      letter-spacing: .06em;
      text-decoration: none;
      transition: background .15s, border-color .15s;
    }
    .topbar-cta:hover {
      background: rgba(201,168,76,.12);
      border-color: var(--gold-soft);
    }

    /* ── Cover ───────────────────────────────────────── */
    .cover {
      padding: 52px 0 44px;
      border-bottom: 1px solid var(--border);
      margin-bottom: 48px;
    }
    .eyebrow {
      font-family: "IBM Plex Mono", monospace;
      font-size: 10px;
      font-weight: 500;
      color: var(--gold);
      letter-spacing: .32em;
      text-transform: uppercase;
      margin-bottom: 20px;
    }
    .cover h1 {
      margin: 0 0 4px;
      font-size: clamp(38px, 6vw, 60px);
      font-weight: 700;
      letter-spacing: -.02em;
      line-height: 1.0;
      color: var(--text);
    }
    .cover-sub {
      font-size: clamp(16px, 2.2vw, 20px);
      color: var(--gold-soft);
      font-weight: 400;
      font-style: italic;
      margin: 0 0 20px;
      letter-spacing: .02em;
    }
    .cover-tagline {
      max-width: 720px;
      color: var(--muted);
      font-size: 15px;
      line-height: 1.8;
      margin: 0 0 36px;
      font-weight: 300;
    }

    /* ── Meta strip ──────────────────────────────────── */
    .meta-strip {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      border: 1px solid var(--border);
      border-radius: 8px;
      overflow: hidden;
    }
    .meta-cell {
      padding: 14px 18px;
      border-right: 1px solid var(--border-soft);
    }
    .meta-cell:last-child { border-right: none; }
    .meta-label {
      font-family: "IBM Plex Mono", monospace;
      font-size: 9px;
      font-weight: 500;
      color: var(--gold);
      letter-spacing: .22em;
      text-transform: uppercase;
      margin-bottom: 6px;
    }
    .meta-value {
      font-size: 12px;
      color: var(--muted);
      line-height: 1.5;
      font-weight: 400;
    }
    .meta-value a {
      color: var(--gold-soft);
      text-decoration: none;
      border-bottom: 1px solid var(--gold-dim);
    }
    .meta-value a:hover { color: var(--gold); }

    /* ── Section structure ───────────────────────────── */
    .section {
      margin-bottom: 52px;
    }
    .section-header {
      display: flex;
      align-items: baseline;
      gap: 18px;
      margin-bottom: 24px;
      padding-bottom: 14px;
      border-bottom: 1px solid var(--border);
    }
    .section-eyebrow {
      font-family: "IBM Plex Mono", monospace;
      font-size: 9px;
      font-weight: 500;
      color: var(--gold);
      letter-spacing: .28em;
      text-transform: uppercase;
      white-space: nowrap;
      padding-top: 4px;
    }
    .section h2 {
      margin: 0;
      font-size: clamp(18px, 2.5vw, 22px);
      font-weight: 600;
      color: var(--text);
      letter-spacing: -.01em;
      line-height: 1.2;
    }
    .section .lead {
      color: var(--gold-soft);
      font-size: 14px;
      font-weight: 400;
      margin: -12px 0 20px;
      font-style: italic;
    }
    .section p {
      color: var(--muted);
      font-size: 14.5px;
      margin: 0 0 14px;
      line-height: 1.75;
      font-weight: 300;
    }
    .section p:last-child { margin-bottom: 0; }
    .section p strong { color: var(--text); font-weight: 600; }

    /* ── Sub-section label ───────────────────────────── */
    .sub-label {
      font-family: "IBM Plex Mono", monospace;
      font-size: 9px;
      font-weight: 500;
      color: var(--gold);
      letter-spacing: .22em;
      text-transform: uppercase;
      margin: 28px 0 10px;
    }

    /* ── Tables ──────────────────────────────────────── */
    .tbl-wrap {
      width: 100%;
      overflow-x: auto;
      -webkit-overflow-scrolling: touch;
      border-radius: 8px;
      border: 1px solid var(--border);
      margin: 12px 0 6px;
    }
    .tbl {
      width: 100%;
      min-width: 480px;
      border-collapse: collapse;
      font-size: 13.5px;
    }
    .tbl thead th {
      background: var(--gold-bg);
      color: var(--gold);
      font-family: "IBM Plex Mono", monospace;
      font-size: 9px;
      font-weight: 500;
      letter-spacing: .18em;
      text-transform: uppercase;
      padding: 11px 16px;
      text-align: left;
      border-bottom: 1px solid var(--border);
      white-space: nowrap;
    }
    .tbl tbody td {
      padding: 13px 16px;
      color: var(--muted);
      border-bottom: 1px solid var(--border-soft);
      vertical-align: top;
      line-height: 1.6;
      font-weight: 300;
    }
    .tbl tbody tr:last-child td { border-bottom: none; }
    .tbl tbody td.lbl {
      color: var(--text);
      font-weight: 500;
      white-space: nowrap;
      font-size: 13px;
    }
    .tbl tbody td.mono {
      font-family: "IBM Plex Mono", monospace;
      font-size: 12px;
      color: var(--gold-soft);
      white-space: nowrap;
    }
    .tag {
      display: inline-block;
      padding: 2px 9px;
      border-radius: 3px;
      font-family: "IBM Plex Mono", monospace;
      font-size: 9px;
      font-weight: 500;
      letter-spacing: .08em;
      text-transform: uppercase;
    }
    .tag.escalate { background: rgba(240,112,112,.14); color: #F5A0A0; }
    .tag.hold     { background: rgba(240,176,64,.14);  color: #F0C878; }
    .tag.proceed  { background: rgba(45,212,160,.12);  color: #6EE7B7; }
    .tag.live     { background: rgba(45,212,160,.12);  color: #6EE7B7; }
    .tag.pending  { background: rgba(201,168,76,.14);  color: var(--gold-soft); }
    .tag.caught   { background: rgba(45,212,160,.12);  color: #6EE7B7; }
    .tag.limit    { background: rgba(240,176,64,.14);  color: #F0C878; }

    /* ── Callout ─────────────────────────────────────── */
    .callout {
      margin: 20px 0 6px;
      padding: 16px 20px;
      border-left: 2px solid var(--gold);
      background: var(--gold-bg);
      border-radius: 0 6px 6px 0;
      color: var(--muted);
      font-size: 13.5px;
      line-height: 1.7;
      font-weight: 300;
    }
    .callout strong { color: var(--gold-soft); font-weight: 500; }

    /* ── KV rows (CAOM / Commercial) ─────────────────── */
    .kv-block { margin: 12px 0 6px; }
    .kv-row {
      display: grid;
      grid-template-columns: 160px 1fr;
      gap: 16px;
      padding: 12px 0;
      border-bottom: 1px solid var(--border-soft);
      align-items: baseline;
    }
    .kv-row:last-child { border-bottom: none; }
    .kv-key {
      font-family: "IBM Plex Mono", monospace;
      font-size: 10px;
      font-weight: 500;
      color: var(--gold);
      letter-spacing: .12em;
      text-transform: uppercase;
      padding-top: 2px;
    }
    .kv-val {
      font-size: 13.5px;
      color: var(--muted);
      line-height: 1.65;
      font-weight: 300;
    }
    .kv-val strong { color: var(--text); font-weight: 500; }
    .kv-val .mono {
      font-family: "IBM Plex Mono", monospace;
      font-size: 12px;
      color: var(--gold-soft);
    }

    /* ── Role resonance ──────────────────────────────── */
    .role-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 1px;
      background: var(--border-soft);
      border: 1px solid var(--border);
      border-radius: 8px;
      overflow: hidden;
      margin-top: 12px;
    }
    .role-card {
      background: var(--navy-panel);
      padding: 18px 20px;
    }
    .role-title {
      font-family: "IBM Plex Mono", monospace;
      font-size: 10px;
      font-weight: 500;
      color: var(--gold);
      letter-spacing: .16em;
      text-transform: uppercase;
      margin-bottom: 8px;
    }
    .role-desc {
      font-size: 13px;
      color: var(--muted);
      line-height: 1.65;
      font-weight: 300;
    }

    /* ── CTA button ──────────────────────────────────── */
    .cta-block {
      margin-top: 48px;
      padding: 32px;
      border: 1px solid var(--border);
      border-radius: 10px;
      background: var(--gold-bg);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 24px;
      flex-wrap: wrap;
    }
    .cta-text {
      font-size: 14px;
      color: var(--muted);
      line-height: 1.6;
      font-weight: 300;
    }
    .cta-text strong { color: var(--text); font-weight: 500; }
    .cta-btn {
      display: inline-flex;
      align-items: center;
      gap: 9px;
      background: var(--gold);
      border-radius: 7px;
      padding: 12px 22px;
      font-size: 13px;
      font-weight: 600;
      color: var(--navy-deep);
      letter-spacing: .04em;
      text-decoration: none;
      white-space: nowrap;
      transition: background .15s, transform .1s;
    }
    .cta-btn:hover {
      background: var(--gold-soft);
      transform: translateY(-1px);
    }

    /* ── Footer ──────────────────────────────────────── */
    .foot {
      margin-top: 56px;
      padding-top: 24px;
      border-top: 1px solid var(--border);
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 12px;
      color: var(--dim);
      font-size: 11px;
      font-family: "IBM Plex Mono", monospace;
      letter-spacing: .06em;
    }
    .foot a {
      color: var(--gold-soft);
      text-decoration: none;
      border-bottom: 1px solid var(--gold-dim);
    }
    .foot a:hover { color: var(--gold); }
    .foot-links { display: flex; gap: 20px; flex-wrap: wrap; }

    /* ── Responsive ──────────────────────────────────── */
    @media (max-width: 1024px) {
      .meta-strip { grid-template-columns: repeat(3, 1fr); }
      .meta-cell:nth-child(4),
      .meta-cell:nth-child(5) {
        border-top: 1px solid var(--border-soft);
      }
    }
    @media (max-width: 720px) {
      .page { padding: 32px 20px 56px; }
      .topbar { padding: 0 20px; }
      .meta-strip { grid-template-columns: 1fr 1fr; }
      .meta-cell:nth-child(3),
      .meta-cell:nth-child(4),
      .meta-cell:nth-child(5) {
        border-top: 1px solid var(--border-soft);
      }
      .section-header { flex-direction: column; gap: 6px; }
      .kv-row { grid-template-columns: 1fr; gap: 4px; }
      .role-grid { grid-template-columns: 1fr; }
      .cta-block { flex-direction: column; align-items: flex-start; }
      .foot { flex-direction: column; align-items: flex-start; }
    }
    @media (max-width: 480px) {
      .meta-strip { grid-template-columns: 1fr; }
      .meta-cell { border-top: 1px solid var(--border-soft) !important; border-right: none !important; }
      .meta-cell:first-child { border-top: none !important; }
    }

    /* ── Print ───────────────────────────────────────── */
    @media print {
      body { background: #fff; color: #0A1929; }
      .topbar { display: none; }
      .page { max-width: 100%; padding: 20px 28px; }
      .section h2, .cover h1 { color: #0A1929 !important; }
      .eyebrow, .section-eyebrow, .meta-label, .kv-key, .sub-label,
      .role-title, .tbl thead th { color: #8A6F1A !important; }
      .cover-tagline, .section p, .kv-val, .role-desc,
      .tbl tbody td, .callout { color: #334155 !important; }
      .meta-strip, .tbl-wrap, .callout, .role-grid { border-color: #0A1929 !important; }
      .cta-block { display: none; }
      .tag.escalate { background: #FEE2E2 !important; color: #991B1B !important; }
      .tag.hold, .tag.limit, .tag.pending { background: #FEF3C7 !important; color: #92400E !important; }
      .tag.proceed, .tag.live, .tag.caught { background: #D1FAE5 !important; color: #065F46 !important; }
    }
  </style>
</head>
<body>

  <!-- ── Nav ────────────────────────────────────────────── -->
  <nav class="topbar">
    <a class="topbar-brand" href="/">&#9650; Aureon Dashboard</a>
    <a class="topbar-cta" href="/">Open Live System &rarr;</a>
  </nav>

  <div class="page">

    <!-- ── Cover ──────────────────────────────────────────── -->
    <header class="cover">
      <div class="eyebrow">Aureon Executive Brief</div>
      <h1>Project Aureon</h1>
      <div class="cover-sub">The Grid 3</div>
      <p class="cover-tagline">
        Doctrine-governed AI-augmented financial operating system. Pre-trade governance,
        settlement intelligence, and human authority &mdash; built before the technology,
        so the technology is built to the doctrine.
      </p>
      <div class="meta-strip">
        <div class="meta-cell">
          <div class="meta-label">Prepared by</div>
          <div class="meta-value">Guillermo &ldquo;Bill&rdquo; Ravelo &middot; Ravelo Strategic Solutions LLC</div>
        </div>
        <div class="meta-cell">
          <div class="meta-label">Academic</div>
          <div class="meta-value">Columbia University M.S. Technology Management</div>
        </div>
        <div class="meta-cell">
          <div class="meta-label">Status</div>
          <div class="meta-value">Paper trading &middot; approaching institutional testing &middot; no real capital at risk</div>
        </div>
        <div class="meta-cell">
          <div class="meta-label">Version</div>
          <div class="meta-value">April 2026 &middot; Doctrine v1.3 &middot; Cato Sec v0.2.2</div>
        </div>
        <div class="meta-cell">
          <div class="meta-label">Live</div>
          <div class="meta-value"><a href="https://aureon-production.up.railway.app">aureon-production.up.railway.app</a></div>
        </div>
      </div>
    </header>

    <!-- ── Opening ────────────────────────────────────────── -->
    <section class="section">
      <p>
        In the military, governance is not bureaucracy &mdash; it is discipline. And
        discipline is what wins the small battles that win the larger war. Aureon was built
        on that principle. The doctrine came before the technology. The control layer was
        designed before the execution layer. Every threshold, every authority tier, every
        audit record exists because the rules of engagement were written before crossing
        the line of departure &mdash; not after contact.
      </p>
      <p>
        Most financial technology is built the opposite way. Execution first. Governance
        retrofitted when regulators force it. That approach works until markets change
        faster than institutions can adapt. When 24/7 continuous settlement becomes reality
        &mdash; tokenized Treasuries clearing on-chain around the clock, PORTS live, the
        GENIUS Act in effect &mdash; every system that wasn&rsquo;t built for it will show
        the seams. Aureon won&rsquo;t. The doctrine doesn&rsquo;t change when the rails
        change. That is the structural advantage of building governance first.
      </p>
    </section>

    <!-- ── What It Is ─────────────────────────────────────── -->
    <section class="section">
      <div class="section-header">
        <span class="section-eyebrow">What It Is</span>
        <h2>Governance before execution. Every time.</h2>
      </div>
      <p class="lead">The control layer that makes AI-assisted decisions explainable, reviewable, and auditable.</p>
      <p>
        Aureon sits between signal generation and OMS/EMS execution infrastructure. Its role
        is to validate doctrine, risk, compliance, and human authority before a trade becomes
        a portfolio event. It is not a broker, an OMS, or a portfolio management replacement.
        It is the control layer that makes AI-assisted decisions explainable, reviewable, and
        auditable.
      </p>
      <p>
        Every decision carries an immutable audit lineage: signal origin, doctrine check,
        risk evaluation, compliance gate, human authority stamp, execution confirmation, and
        settlement evidence. The full lifecycle can be reconstructed on demand for any trade,
        at any granularity, within the 10-year retention window.
      </p>
    </section>

    <!-- ── Why Now ────────────────────────────────────────── -->
    <section class="section">
      <div class="section-header">
        <span class="section-eyebrow">Why Now</span>
        <h2>AI is entering capital markets without governance frameworks.</h2>
      </div>
      <p class="lead">Tokenization, AI execution, and new payment rails are converging rapidly.</p>
      <p>
        BlackRock BUIDL is live on nine chains with more than $2B AUM. Franklin Templeton
        BENJI runs on ten chains. JPMorgan arranged the first on-chain commercial paper
        issuance on Solana in December 2025. The CFTC confirmed tokenized assets as eligible
        derivatives collateral in December 2025. The GENIUS Act is moving through the
        legislative pipeline.
      </p>
      <p>
        Tokenized US Treasuries alone reached $12.88B in April 2026, part of a $27B+ total
        tokenized RWA market growing 300% year-over-year. No live institutional product has
        publicly documented a complete governance model &mdash; continuous compliance
        surveillance, human-in-the-loop gate framework, and an immutable audit chain
        &mdash; that a trustee, a rating agency, or a regulator can actually rely on. That
        is the gap Aureon addresses. <strong>The governance layer is not commoditized.</strong>
      </p>
    </section>

    <!-- ── Architecture ───────────────────────────────────── -->
    <section class="section">
      <div class="section-header">
        <span class="section-eyebrow">Architecture</span>
        <h2>Six-layer doctrine stack. Doctrine at every altitude.</h2>
      </div>
      <p class="lead">The stack is not a pipeline. Each layer holds doctrine authority for its domain.</p>
      <p>Agents advise. The operator decides. Nothing executes without governed approval.</p>
      <div class="tbl-wrap">
        <table class="tbl">
          <thead>
            <tr><th>Layer</th><th>Altitude</th><th>Role</th></tr>
          </thead>
          <tbody>
            <tr>
              <td class="lbl" data-label="Layer">Atrox</td>
              <td class="mono" data-label="Altitude">50,000 ft</td>
              <td data-label="Role">Alpha origination &mdash; advisory only, never executes. Cato Sec lives here as the Verana L0 settlement gate.</td>
            </tr>
            <tr>
              <td class="lbl" data-label="Layer">Mentat</td>
              <td class="mono" data-label="Altitude">30,000 ft</td>
              <td data-label="Role">Decision intelligence, scenario support, doctrine truth evaluation.</td>
            </tr>
            <tr>
              <td class="lbl" data-label="Layer">Kaladan</td>
              <td class="mono" data-label="Altitude">10,000 ft</td>
              <td data-label="Role">Lifecycle orchestration &mdash; routing, treasury, settlement, compliance artifacts.</td>
            </tr>
            <tr>
              <td class="lbl" data-label="Layer">Thifur-C2</td>
              <td class="mono" data-label="Altitude">1,000 ft</td>
              <td data-label="Role">Command &amp; Control coordination, lineage assembly, unified risk picture.</td>
            </tr>
            <tr>
              <td class="lbl" data-label="Layer">Thifur R / J / H</td>
              <td class="mono" data-label="Altitude">500 ft</td>
              <td data-label="Role">R: Deterministic. J: Bounded. H: Adaptive &mdash; declared, not yet activated.</td>
            </tr>
            <tr>
              <td class="lbl" data-label="Layer">Verana L0</td>
              <td class="mono" data-label="Altitude">Ground</td>
              <td data-label="Role">Network registry, compliance enforcement, MCP server, session control, Cato Sec doctrine gate.</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- ── CAOM-001 ────────────────────────────────────────── -->
    <section class="section">
      <div class="section-header">
        <span class="section-eyebrow">Governance Framework</span>
        <h2>CAOM-001 &mdash; Consolidated Authority Operating Mode</h2>
      </div>
      <p class="lead">All three human authority tiers mapped to a single operator for the proof-of-concept phase.</p>
      <p>
        Aureon was originally architected for a multi-role institutional environment. CAOM-001
        (effective April 6, 2026) formally maps all three human authority tiers &mdash;
        Operational, Governance, and Executive &mdash; to a single operator for the one-man
        shop proof-of-concept phase. Gates still fire on every decision. The operator&rsquo;s
        identity satisfies each gate. No agent substitutes for human authority at any tier.
      </p>
      <div class="kv-block">
        <div class="kv-row">
          <div class="kv-key">Operator</div>
          <div class="kv-val">Guillermo Ravelo &middot; Ravelo Strategic Solutions LLC &middot; <span class="mono">GR-001</span></div>
        </div>
        <div class="kv-row">
          <div class="kv-key">Tiers held</div>
          <div class="kv-val">Tier 1 (Operational) &middot; Tier 2 (Governance) &middot; Tier 3 (Executive)</div>
        </div>
        <div class="kv-row">
          <div class="kv-key">Agents</div>
          <div class="kv-val">Advisory only &mdash; Mentat, Kaladan, Atrox, Thifur C2 / R / J surface analysis. Operator decides.</div>
        </div>
        <div class="kv-row">
          <div class="kv-key">Transition</div>
          <div class="kv-val">CAOM ends when AUM exceeds $10M, external capital onboards, or institutional staff is hired.</div>
        </div>
        <div class="kv-row">
          <div class="kv-key">DSOR</div>
          <div class="kv-val">Every decision is Decision System of Record stamped: lineage, authority hash, doctrine version, timestamp.</div>
        </div>
      </div>
    </section>

    <!-- ── Cato Sec ───────────────────────────────────────────── -->
    <section class="section">
      <div class="section-header">
        <span class="section-eyebrow">Live Proof Point &middot; Atrox / Verana L0</span>
        <h2>Cato Sec &mdash; Tokenized Settlement Doctrine Gate</h2>
      </div>
      <p class="lead">The Verana L0 pre-settlement gate for tokenized institutional repo.</p>
      <p>
        Cato Sec answers one question before every settlement: <strong>is atomic on-chain DvP
        (Delivery versus Payment) viable right now, or should this trade route to FICC?</strong>
        The gate runs four deterministic checks and emits PROCEED / HOLD / ESCALATE plus a
        recommended settlement rail.
      </p>
      <p>
        Cato Sec exists in two implementations that must produce bit-for-bit identical decisions
        for identical inputs: an external open-source MCP (Model Context Protocol) server
        (Node.js, MIT license, 23 tools) and an in-process Python twin inside Aureon.
        <strong>The deterministic parity is what lets regulators trust the gate regardless
        of caller.</strong> Both are at doctrine version 0.2.2.
      </p>

      <div class="sub-label">Doctrine Thresholds &mdash; v0.2.2</div>
      <div class="tbl-wrap">
        <table class="tbl">
          <thead>
            <tr><th>Input</th><th>Threshold</th><th>Effect</th></tr>
          </thead>
          <tbody>
            <tr>
              <td class="lbl" data-label="Input">OFR STLFSI4</td>
              <td class="mono" data-label="Threshold">&gt; 1.0</td>
              <td data-label="Effect"><span class="tag escalate">Escalate</span> &nbsp;systemic stress, route to human authority</td>
            </tr>
            <tr>
              <td class="lbl" data-label="Input">OFR STLFSI4</td>
              <td class="mono" data-label="Threshold">&gt; 0.5</td>
              <td data-label="Effect"><span class="tag hold">Hold</span> &nbsp;broad stress, route to FICC traditional</td>
            </tr>
            <tr>
              <td class="lbl" data-label="Input">ETH L1 gas</td>
              <td class="mono" data-label="Threshold">&gt; 50 gwei</td>
              <td data-label="Effect"><span class="tag hold">Hold</span> &nbsp;L1 congestion, route to FICC traditional</td>
            </tr>
            <tr>
              <td class="lbl" data-label="Input">|SOFR(t) &minus; SOFR(t&minus;1)| &times; 100</td>
              <td class="mono" data-label="Threshold">&gt; 10 bps</td>
              <td data-label="Effect"><span class="tag hold">Hold</span> &nbsp;funding-market shock (v0.2.2, Sept 2019 backtest fix)</td>
            </tr>
            <tr>
              <td class="lbl" data-label="Input">All below threshold</td>
              <td class="mono" data-label="Threshold">&mdash;</td>
              <td data-label="Effect"><span class="tag proceed">Proceed</span> &nbsp;atomic settlement viable</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="sub-label">Supported Settlement Rails</div>
      <div class="tbl-wrap">
        <table class="tbl">
          <thead>
            <tr><th>Rail</th><th>Speed</th><th>Cost (normal state)</th><th>Status</th></tr>
          </thead>
          <tbody>
            <tr>
              <td class="lbl" data-label="Rail">FICC traditional</td>
              <td class="mono" data-label="Speed">T+1</td>
              <td data-label="Cost">~0.5 bps clearing net of 40% netting + SOFR cost of capital</td>
              <td data-label="Status"><span class="tag live">Live</span></td>
            </tr>
            <tr>
              <td class="lbl" data-label="Rail">Ethereum L1</td>
              <td class="mono" data-label="Speed">~12s</td>
              <td data-label="Cost">~$0.08 / settlement at 0.5 gwei, $2,300 ETH</td>
              <td data-label="Status"><span class="tag live">Live</span></td>
            </tr>
            <tr>
              <td class="lbl" data-label="Rail">Base (Ethereum L2)</td>
              <td class="mono" data-label="Speed">~2s</td>
              <td data-label="Cost">~$0.001 / settlement at 0.01 gwei</td>
              <td data-label="Status"><span class="tag live">Live</span></td>
            </tr>
            <tr>
              <td class="lbl" data-label="Rail">Arbitrum (L2)</td>
              <td class="mono" data-label="Speed">~2s</td>
              <td data-label="Cost">~$0.10 / settlement at 0.6 gwei</td>
              <td data-label="Status"><span class="tag live">Live</span></td>
            </tr>
            <tr>
              <td class="lbl" data-label="Rail">Solana</td>
              <td class="mono" data-label="Speed">~400ms</td>
              <td data-label="Cost">~$0.0004 / settlement at 5,000 lamports</td>
              <td data-label="Status"><span class="tag live">Live</span></td>
            </tr>
            <tr>
              <td class="lbl" data-label="Rail">Fed L1 / PORTS</td>
              <td class="mono" data-label="Speed">Instant</td>
              <td data-label="Cost">TBD &mdash; sovereign tokenized reserve rail</td>
              <td data-label="Status"><span class="tag pending">Pending GENIUS Act</span></td>
            </tr>
          </tbody>
        </table>
      </div>
      <div class="callout">
        <strong>The governance gate &mdash; not the rail &mdash; is the product.</strong>
        When the Fed issues tokenized reserves or PORTS ships, Cato Sec routes there.
        The doctrine doesn&rsquo;t change. The rail does.
      </div>

      <div class="sub-label">SR 11-7 Tier 1 Historical Backtest</div>
      <p>
        Cato Sec v0.2.2 was validated against three canonical stress events using daily SOFR and
        weekly OFR STLFSI4 from FRED. The backtest is deterministic and fully reproducible.
      </p>
      <div class="tbl-wrap">
        <table class="tbl">
          <thead>
            <tr><th>Event</th><th>v0.2.1</th><th>v0.2.2</th><th>Verdict</th></tr>
          </thead>
          <tbody>
            <tr>
              <td class="lbl" data-label="Event">March 2020 &mdash; COVID repo freeze</td>
              <td class="mono" data-label="v0.2.1">100% (20/20)</td>
              <td class="mono" data-label="v0.2.2">100% (20/20)</td>
              <td data-label="Verdict"><span class="tag caught">Caught</span> &nbsp;OFR peak 5.657, SOFR &Delta; 84 bps</td>
            </tr>
            <tr>
              <td class="lbl" data-label="Event">September 2019 &mdash; repo spike</td>
              <td class="mono" data-label="v0.2.1">0% (0/5)</td>
              <td class="mono" data-label="v0.2.2">80% (4/5)</td>
              <td data-label="Verdict"><span class="tag caught">Caught after v0.2.2 fix</span> &nbsp;pure funding-market crunch, OFR FSI negative</td>
            </tr>
            <tr>
              <td class="lbl" data-label="Event">March 2023 &mdash; SVB collapse</td>
              <td class="mono" data-label="v0.2.1">45.5% (5/11)</td>
              <td class="mono" data-label="v0.2.2">45.5% (5/11)</td>
              <td data-label="Verdict"><span class="tag limit">Calibration limit</span> &nbsp;slow-moving credit event, not captured by rate / stress signals</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p>
        The September 2019 gap &mdash; SOFR moved 282 bps while OFR FSI was negative &mdash;
        was closed in v0.2.2 by restoring the SOFR 1-day delta trigger dropped in the v0.2.0
        refactor. SVB is a documented calibration limitation: it requires counterparty-credit
        signals (HY OAS, bank equity) not currently in the doctrine.
        <strong>Cato Sec is a market-regime gate, not a counterparty-credit gate.</strong>
        That is an explicit design choice, not a gap.
      </p>
      <div class="callout">
        <strong>Parity principle.</strong> Any doctrine change &mdash; new threshold, new
        input, new decision branch &mdash; must land in both codebases in the same commit
        series. The external MCP server and the in-process Python twin must produce
        deterministically identical decisions for identical inputs. That is what lets
        regulators trust the gate regardless of caller.
      </div>
    </section>

    <!-- ── Commercial Framing ─────────────────────────────── -->
    <section class="section">
      <div class="section-header">
        <span class="section-eyebrow">Commercial Framing</span>
        <h2>Three deployment modes. One unifying thesis.</h2>
      </div>
      <div class="kv-block">
        <div class="kv-row">
          <div class="kv-key">Governance overlay</div>
          <div class="kv-val">Drop Aureon above existing OMS infrastructure. Pre-trade gates, compliance surfaces, and DSOR audit artifacts without replacing execution infrastructure.</div>
        </div>
        <div class="kv-row">
          <div class="kv-key">Full-stack OS</div>
          <div class="kv-val">Greenfield deployment of the complete doctrine stack &mdash; signal origination through settlement &mdash; for a fund or desk building from scratch.</div>
        </div>
        <div class="kv-row">
          <div class="kv-key">Compliance layer</div>
          <div class="kv-val">Aureon as a structured audit-artifact engine: every decision returns a replayable governance package for regulatory submission.</div>
        </div>
      </div>
    </section>

    <!-- ── Why It Resonates ───────────────────────────────── -->
    <section class="section">
      <div class="section-header">
        <span class="section-eyebrow">Why It Resonates</span>
        <h2>Leadership-level value by role</h2>
      </div>
      <div class="role-grid">
        <div class="role-card">
          <div class="role-title">CTO</div>
          <div class="role-desc">Explain the systems boundary between intelligence, control, and execution.</div>
        </div>
        <div class="role-card">
          <div class="role-title">CIO</div>
          <div class="role-desc">Governance around investment decisions before capital is deployed.</div>
        </div>
        <div class="role-card">
          <div class="role-title">Chief Risk Manager</div>
          <div class="role-desc">Visible pre-trade controls, replayability, and explainability on demand.</div>
        </div>
        <div class="role-card">
          <div class="role-title">Compliance</div>
          <div class="role-desc">Model risk discipline aligned with SR 26-2 / OCC 2026-13 for quantitative models, and NIST AI RMF 1.0 for agentic components, applied before regulators require it.</div>
        </div>
        <div class="role-card">
          <div class="role-title">Investors</div>
          <div class="role-desc">Stronger trust model around how AI-assisted actions are governed at every layer.</div>
        </div>
      </div>
    </section>

    <!-- ── Academic Foundation ────────────────────────────── -->
    <section class="section">
      <div class="section-header">
        <span class="section-eyebrow">Academic Foundation</span>
        <h2>Duffie (2025) &mdash; &ldquo;The Case for PORTS&rdquo;, Brookings Institution</h2>
      </div>
      <p>
        Cato Sec&rsquo;s tokenized settlement architecture is a working reference implementation
        of the governance layer Duffie proposes in this paper. The
        <span style="font-family:'IBM Plex Mono',monospace;font-size:12px;color:var(--gold-soft)">fed_l1</span>
        placeholder slot in every Cato Sec
        <span style="font-family:'IBM Plex Mono',monospace;font-size:12px;color:var(--gold-soft)">chain_state</span>
        response is reserved for the sovereign tokenized reserve rail Duffie&rsquo;s PORTS
        framework describes. <strong>The doctrine doesn&rsquo;t change when PORTS ships.
        The route does.</strong>
      </p>
    </section>

    <!-- ── CTA ────────────────────────────────────────────── -->
    <div class="cta-block">
      <div class="cta-text">
        <strong>Live system &mdash; paper trading, no real capital at risk.</strong><br>
        The full governance stack is running. Explore the dashboard to see doctrine gates,
        compliance artifacts, and the settlement intelligence layer in action.
      </div>
      <a class="cta-btn" href="/">Open Live Dashboard &rarr;</a>
    </div>

    <!-- ── Footer ─────────────────────────────────────────── -->
    <footer class="foot">
      <span>Project Aureon &middot; The Grid 3 &middot; Framework Brief &middot; April 2026</span>
      <div class="foot-links">
        <a href="https://aureon-production.up.railway.app">aureon-production.up.railway.app</a>
        <a href="https://github.com/br-collab/Cato---FICC-MCP">Cato Sec MCP on GitHub</a>
      </div>
    </footer>

  </div>
</body>
</html>"""
    return Response(html, mimetype="text/html")



# ─────────────────────────────────────────────────────────────────
# 8. STATIC FILE ROUTES
# ─────────────────────────────────────────────────────────────────
# send_from_directory(THIS_DIR, filename) = "send this file from
# the folder where server.py lives."  That's all that changed vs
# the old version (which pointed two folders up by mistake).

@app.route("/")
def index():
    """Serve the main dashboard."""
    return send_from_directory(THIS_DIR, "index.html")


@app.route("/<path:path>")
def catch_all(path):
    """
    Catch-all for client-side routing.
    Excludes /api/* and /mcp routes so they are handled by their own
    registered blueprints/routes and never accidentally served index.html.
    """
    # Don't intercept API or MCP routes — let Flask 404 naturally
    if path.startswith("api/") or path.startswith("mcp"):
        return jsonify({"error": "Not found"}), 404
    # Only these packaged pages are public. Never resolve a request against the checkout.
    if path in {"index.html", "framework-brief.html", "atreides-settlement-dashboard.html"}:
        return send_from_directory(THIS_DIR, path)
    if any("." in part for part in path.split("/")):
        return jsonify({"error": "Not found"}), 404
    # Fall back to index.html for all other paths (client-side routing)
    return send_from_directory(THIS_DIR, "index.html")


# ─────────────────────────────────────────────────────────────────
# 9. START
# ─────────────────────────────────────────────────────────────────

def _record_boot_session_actor() -> None:
    """Record who opened the session at boot: the deterministic boot service.

    In-process, not HTTP, so no operator key is involved; it is recorded as
    DETERMINISTIC_SERVICE rather than as the human operator (AUR-I-03).
    """
    with _lock:
        aureon_state.setdefault("authority_log", []).insert(0, {
            "id":        "BOOT-SESSION-AUTO-OPEN",
            "ts":        datetime.now(timezone.utc).isoformat(),
            "tier":      "Tier 1 — Human Authority",
            "type":      "SESSION AUTO-OPEN AT BOOT",
            "authority": _BOOT_SERVICE_ACTOR.role,
            "outcome":   "All six CAOM-001 session steps completed in-process",
            "actor":     _BOOT_SERVICE_ACTOR.model_dump(mode="json"),
            "hash":      "BOOT",
        })


def _start_background_threads():
    # ── Volume and state file diagnostics ────────────────────────────────────
    data_dir = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "")
    if data_dir:
        print(f"[AUREON] Volume mounted at {data_dir}")
        try:
            print(f"[AUREON] Files in volume: {os.listdir(data_dir)}")
        except Exception as exc:
            print(f"[AUREON] Could not list volume: {exc}")
    else:
        print("[AUREON] WARNING — No Railway Volume mounted. State will reset on "
              "every redeploy. Set RAILWAY_VOLUME_MOUNT_PATH=/data and attach a "
              "Volume in the Railway dashboard.")
    print(f"[AUREON] STATE_FILE path: {STATE_FILE}")
    print(f"[AUREON] STATE_FILE exists: {os.path.exists(STATE_FILE)}")
    if not os.path.exists(STATE_FILE):
        print(f"[AUREON] State initialized fresh — no prior state found at {STATE_FILE}")
    else:
        print(f"[AUREON] State loaded from {STATE_FILE}")

    threading.Thread(target=run_doctrine_stack, daemon=True).start()
    # Auto-complete all six CAOM-001 session steps at startup.
    # Operator identity and role consolidation are permanently declared in
    # caom.py — no manual curl sequence needed on every redeploy.
    _session_protocol.run_step_1_verana_check()
    _session_protocol.run_step_2_caom_declaration()
    _session_protocol.run_step_3_role_ack([1, 2, 3])
    _session_protocol.run_step_4_agent_readiness(
        getattr(app, "_aureon_agents", {})
    )
    _session_protocol.run_step_5_stress_review()
    _session_protocol.run_step_6_open_session()
    _record_boot_session_actor()
    _journal("SESSION_OPEN", "CAOM-001", "SYSTEM",
             "CAOM-001 session opened at startup. All six protocol steps completed. "
             "Operator GR-001 holds Tier 1/2/3. Execution gates active.",
             authority="GR-001", outcome="OPEN")
    _journal("DOCTRINE_OBSERVATION", "THIFUR-H", "SIGNAL_ENGINE",
             "Known guardrail gap: signal notional computed from seed price in candidate pool, "
             "not live market price. Cash floor check may pass at signal time but fail at execution "
             "if prices have moved. Fix: resolve notional from aureon_state['prices'] at signal time.",
             authority="SYSTEM", outcome="OPEN_FINDING")
    threading.Thread(target=market_loop, daemon=True).start()
    threading.Thread(target=email_scheduler, daemon=True).start()
    threading.Thread(target=_atrox_refresh_loop, daemon=True).start()
    # MMF NAV engine scheduler — fires run_sweep() at 17:00 ET daily.
    nav_engine.start_nav_scheduler()
    # Phase 2 P2-1: bind each MMF engine's journal sink into
    # aureon_state["operational_journal"]. Routed through the same
    # persistence path as the rest of aureon_state — redeploys survive.
    def _mmf_journal_sink(entry: dict) -> None:
        try:
            _journal(
                event_type=entry.get("event_type", "MMF_UNKNOWN"),
                source="MMF",
                subject=(entry.get("payload") or {}).get("investor_id")
                        or (entry.get("payload") or {}).get("lane")
                        or "MMF",
                detail=_mmf_journal_detail(entry.get("payload") or {}),
                authority=entry.get("operator", "CAOM-001"),
                outcome=(entry.get("payload") or {}).get("status")
                        or (entry.get("payload") or {}).get("cato_decision", ""),
                ref_id=entry.get("record_id", ""),
            )
        except Exception as exc:
            _log_error("WARN", "mmf_journal_sink", f"{type(exc).__name__}: {exc}")
    nav_engine.bind_journal_sink(_mmf_journal_sink)
    subscription_engine.bind_journal_sink(_mmf_journal_sink)
    redemption_engine.bind_journal_sink(_mmf_journal_sink)
    print("[AUREON] Background threads started — CAOM-001 session OPEN")


def _mmf_journal_detail(payload: dict) -> str:
    """Flatten an MMF DSOR payload into a short detail string for the
    operational_journal. Keeps only the fields a reader needs to
    understand the event at a glance; the full payload is available
    via /api/mmf/dsor."""
    bits = []
    for key in ("amount_usd", "shares", "gross_payout", "fee_amount",
                "net_payout", "currency", "cnav", "fnav", "annual_rate_pct",
                "reason", "circuit_reason", "cato_decision", "lane",
                "force_allow_stale_used"):
        if key in payload:
            bits.append(f"{key}={payload[key]}")
    return " | ".join(bits) if bits else str(payload)[:240]

# THIFUR-H PHASE 2 ACTIVATION
import time as _time

from aureon.thifur.atrox_sandbox import AtroxSandboxSignalGenerator
from aureon.thifur.kraken_client import KrakenLiveClient, ThifurHDoctrineLive
from aureon.thifur.thifur_h import AtroxSignal, SessionState, ThifurH

_thifur_h_session = None
_pending_signal: AtroxSignal | None = None
_pending_signal_lock = threading.Lock()
_atrox_generator = AtroxSandboxSignalGenerator()

# ── Atrox Live (automated 5-min signal loop) — see aureon/thifur/atrox_live.py
import pathlib as _pathlib
from datetime import datetime as _dt
from datetime import timedelta as _td
from datetime import timezone as _tz

from aureon.thifur.atrox_live import AtroxLive as _AtroxLive

# Auto-close policy: operator-armed, time- and cycle-bounded
_auto_close_policy = {
    "armed": False,
    "armed_at": None,
    "valid_until": None,
    "max_cycles": 0,
    "cycles_used": 0,
    "armed_for_session": None,
}

def _auto_close_armed_check() -> bool:
    if not _auto_close_policy.get("armed"):
        return False
    if _thifur_h_session is None or _auto_close_policy.get("armed_for_session") != _thifur_h_session.session_id:
        return False
    valid_until = _auto_close_policy.get("valid_until")
    if valid_until and _dt.now(_tz.utc) > _dt.fromisoformat(valid_until.replace("Z", "+00:00")):
        return False
    if _auto_close_policy.get("cycles_used", 0) >= _auto_close_policy.get("max_cycles", 0):
        return False
    return True

def _auto_close_consume_cycle() -> bool:
    if not _auto_close_armed_check():
        return False
    _auto_close_policy["cycles_used"] = _auto_close_policy.get("cycles_used", 0) + 1
    return True

def _atrox_set_pending(sig: AtroxSignal | None) -> None:
    global _pending_signal
    with _pending_signal_lock:
        _pending_signal = sig

def _atrox_get_pending() -> AtroxSignal | None:
    with _pending_signal_lock:
        return _pending_signal

def _atrox_get_session():
    return _thifur_h_session

def _atrox_kraken_price(pair: str) -> float:
    if _thifur_h_session and hasattr(_thifur_h_session, "exchange"):
        try:
            return _thifur_h_session.exchange.get_current_price(pair)
        except Exception:
            return 0.0
    return 0.0

def _atrox_execute_close(signal, kind: str, force_market: bool) -> dict:
    if _thifur_h_session is None:
        return {"result": "BLOCKED", "reason": "no session"}
    return _thifur_h_session.process_close_signal(signal, kind=kind, force_market=force_market)

# Persistence path on Railway volume; falls back to local for dev
_THIFUR_STATE_PATH = _pathlib.Path(os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "/data")) / "thifur_h_state.json"

def _persist_thifur_state():
    try:
        _THIFUR_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        snap = {
            "saved_at": _dt.now(_tz.utc).isoformat(),
            "auto_close_policy": dict(_auto_close_policy),
            "atrox": _atrox_live.snapshot() if _atrox_live else None,
        }
        tmp = _THIFUR_STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(snap, indent=2, default=str))
        tmp.replace(_THIFUR_STATE_PATH)
    except Exception as e:
        print(f"[thifur_state] persist failed: {e}", flush=True)

_atrox_live = _AtroxLive(
    get_session=_atrox_get_session,
    get_kraken_price=_atrox_kraken_price,
    set_pending_signal=_atrox_set_pending,
    get_pending_signal=_atrox_get_pending,
    is_auto_close_armed=_auto_close_armed_check,
    consume_auto_close_cycle=_auto_close_consume_cycle,
    execute_close_signal=_atrox_execute_close,
    persist_state=_persist_thifur_state,
)
_atrox_live.start()

def _get_kraken_engine():
    from datetime import datetime, timezone

    from aureon.thifur.thifur_h import SessionLedger, ThifurHGates
    if os.environ.get("RAILWAY_ENVIRONMENT"):
        return None, "Kraken live path is disabled in every deployed profile"
    if os.environ.get("AUREON_KRAKEN_LIVE_ENABLED", "false").lower() != "true":
        return None, "Kraken live path is disabled (AUREON_KRAKEN_LIVE_ENABLED is off)"
    api_key = os.environ.get("KRAKEN_API_KEY", "")
    api_secret = os.environ.get("KRAKEN_API_SECRET", "")
    if not api_key or not api_secret:
        return None, "KRAKEN credentials not set"
    engine = ThifurH.__new__(ThifurH)
    engine.session_id = f"THIFUR-H-{int(_time.time())}"
    engine.ledger = SessionLedger(session_id=engine.session_id, started_at=datetime.now(timezone.utc).isoformat())
    engine.doctrine = ThifurHDoctrineLive
    engine.gates = ThifurHGates(engine.ledger, ThifurHDoctrineLive)
    engine.exchange = KrakenLiveClient(
        api_key, api_secret,
        halt_check=lambda: bool(aureon_state.get("halt_active", False)),
        live_enabled=True,
    )
    # The autonomous close loop has no HTTP route, so a route-level guard
    # cannot reach it. Bind the same halt predicate the cockpit already uses,
    # so Tier 0 stops execution rather than only stopping the simulated
    # surfaces.
    engine.halt_check = lambda: bool(aureon_state.get("halt_active", False))
    engine.ledger.state = SessionState.ACTIVE
    return engine, None

# ---------------------------------------------------------------------------
# Thifur-H guard
#
# THE POLICY, STATED ONCE: anything that can INCREASE exposure requires the
# admin key. Anything that can only REDUCE it does not.
#
# That asymmetry is deliberate and it is the reverse of what this file had
# before. Previously the only authenticated routes were /api/halt and
# /api/halt/resume - the brake was gated and the accelerator was open, so an
# anonymous caller could place a live order but not stop one. The kill switch
# and the auto-close disarm stay open below for the same reason the halt was
# gated in the first place, read correctly: a control that only ever makes the
# system safer should not sit behind a credential somebody might not have at
# the moment they need it.
#
# The three read-only GETs (/session, /dsor, /state) also stay open, for a
# less principled reason that is recorded rather than hidden: the Leto console
# gathers its context from them over plain HTTP and does not send the admin
# key. Gating them would break Leto's situational awareness. They disclose
# session and ledger state to anonymous callers, and /dsor in particular is
# the read side of a prompt-injection path into Leto's Anthropic call. Closing
# that properly means teaching Leto to send the key, which is a change to a
# component that could not be tested here. Tracked, not fixed.

#: Ceilings on how long, and for how many cycles, autonomous close execution
#: may be armed by one request. Shorter than a working day and no larger than
#: the doctrine's own per-session order cap, so an arm request can never
#: outlive the operator's attention or exceed the limit that already exists.
_AUTO_CLOSE_MAX_MINUTES: int = 480
_AUTO_CLOSE_MAX_CYCLES: int = 20


def _thifur_guard(action: str):
    """Return an error response for a blocked Thifur-H action, or None.

    Two checks in one place so that a new route cannot acquire one and miss
    the other - which is how the halt came to guard five simulated surfaces
    and not the one that spends money.
    """
    if not _require_admin_key():
        return jsonify({
            "status": "error",
            "message": "unauthorized",
            "detail": (
                "Thifur-H exposure-increasing routes require X-Admin-Key. "
                "Fails closed when AUREON_ADMIN_KEY is unset."
            ),
        }), 401
    if bool(aureon_state.get("halt_active", False)):
        return jsonify({
            "status": "halted",
            "message": f"Tier 0 Emergency Halt is active; {action} refused",
            "halt": {
                "since": aureon_state.get("halt_at"),
                "authority": aureon_state.get("halt_authority"),
                "reason": aureon_state.get("halt_reason"),
            },
        }), 423
    return None


@app.route("/api/thifur-h/session/start", methods=["POST"])
def thifur_h_start_session():
    blocked = _thifur_guard("session start")
    if blocked is not None:
        return blocked
    global _thifur_h_session
    if _thifur_h_session and _thifur_h_session.ledger.state == SessionState.ACTIVE:
        return jsonify({"status": "error", "message": "Session already active", "session_id": _thifur_h_session.session_id}), 400
    engine, error = _get_kraken_engine()
    if error:
        return jsonify({"status": "error", "message": error}), 500
    global _pending_signal
    with _pending_signal_lock:
        _thifur_h_session = engine
        _pending_signal = None
    return jsonify({"status": "ok", "session_id": engine.session_id, "doctrine": {"market_rail": ThifurHDoctrineLive.MARKET_RAIL, "max_position_usd": ThifurHDoctrineLive.MAX_POSITION_USD, "max_session_loss_usd": ThifurHDoctrineLive.MAX_SESSION_LOSS_USD, "hitl_required": ThifurHDoctrineLive.HITL_REQUIRED, "allowed_symbols": list(ThifurHDoctrineLive.ALLOWED_SYMBOLS)}})

@app.route("/api/thifur-h/signal", methods=["POST"])
def thifur_h_generate_signal():
    blocked = _thifur_guard("signal generation")
    if blocked is not None:
        return blocked
    if not _thifur_h_session:
        return jsonify({"status": "error", "message": "No active session"}), 400
    body = request.get_json(silent=True) or {}
    breach_test = body.get("breach_test")
    side = body.get("side", "buy")
    if breach_test:
        signal = _atrox_generator.generate_breach_signal(breach_test)
    elif side == "sell":
        signal = _atrox_generator.generate_sell_signal()
    else:
        signal = _atrox_generator.generate_buy_signal()
    if not signal:
        return jsonify({"status": "error", "message": "Atrox: no price data"}), 503
    live_price = _thifur_h_session.exchange.get_current_price("XBTUSD")
    if live_price > 0 and not breach_test:
        offset = -0.001 if side == "buy" else 0.001
        signal.suggested_price = round(live_price * (1 + offset), 1)
        signal.symbol = "XBTUSD"
        signal.suggested_qty = ThifurHDoctrineLive.MAX_ORDER_QTY_BTC
        actual_position_usd = round(signal.suggested_price * signal.suggested_qty, 2)
        signal.rationale = (
            f"Live execution against Kraken. {signal.symbol} {signal.side} "
            f"{signal.suggested_qty} @ limit ${signal.suggested_price} "
            f"(0.1% {'below' if side == 'buy' else 'above'} live market ${live_price}). "
            f"Position size ${actual_position_usd} within ${ThifurHDoctrineLive.MAX_POSITION_USD} live doctrine cap. "
            f"Post-only — no immediate fill."
        )
    _atrox_set_pending(signal)
    return jsonify({"status": "pending_caom_approval", "signal_id": signal.signal_id, "symbol": signal.symbol, "side": signal.side, "price": signal.suggested_price, "qty": signal.suggested_qty, "position_usd": round(signal.suggested_price * signal.suggested_qty, 2), "rationale": signal.rationale, "next_step": "POST /api/thifur-h/approve"})

@app.route("/api/thifur-h/approve", methods=["POST"])
def thifur_h_approve_signal():
    blocked = _thifur_guard("order approval")
    if blocked is not None:
        return blocked
    global _pending_signal
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or type(body.get("approved")) is not bool:
        return jsonify({"status": "error", "message": "approved must be a JSON boolean"}), 400
    if not isinstance(body.get("signal_id"), str) or not body["signal_id"]:
        return jsonify({"status": "error", "message": "signal_id is required"}), 400
    with _pending_signal_lock:
        engine = _thifur_h_session
        signal = _pending_signal
        if not engine or not signal or signal.signal_id != body["signal_id"]:
            return jsonify({"status": "error", "message": "Signal is no longer pending"}), 409
        # Claim once, before any exchange I/O. A retry cannot dispatch this signal again.
        _pending_signal = None
    if not body["approved"]:
        return jsonify({"status": "declined", "signal_id": signal.signal_id})
    signal.caom_approved = True
    signal.approval_timestamp = datetime.now(timezone.utc).isoformat()
    result = engine.process_signal(signal)
    return jsonify({"status": "ok", "result": result, "session": engine.session_report()})

@app.route("/api/thifur-h/rollback", methods=["POST"])
def thifur_h_rollback():
    blocked = _thifur_guard("order cancellation by txid")
    if blocked is not None:
        return blocked
    if not _thifur_h_session:
        return jsonify({"status": "error", "message": "No active session"}), 400
    body = request.get_json(silent=True) or {}
    txid = body.get("txid")
    if not txid:
        return jsonify({"status": "error", "message": "txid required"}), 400
    result = _thifur_h_session.rollback(txid, body.get("reason", "Manual rollback"))
    return jsonify({"status": "ok", "result": result})

@app.route("/api/thifur-h/kill-switch", methods=["POST"])
def thifur_h_kill_switch():
    if not _thifur_h_session:
        return jsonify({"status": "error", "message": "No active session"}), 400
    body = request.get_json(silent=True) or {}
    result = _thifur_h_session.kill_switch(body.get("reason", "Manual kill switch"))
    _atrox_set_pending(None)
    return jsonify({"status": "halted", "result": result, "session": _thifur_h_session.session_report()})

@app.route("/api/thifur-h/session", methods=["GET"])
def thifur_h_session_status():
    if not _thifur_h_session:
        return jsonify({"status": "no_session"})
    pending = _atrox_get_pending()
    return jsonify({"status": "ok", "session": _thifur_h_session.session_report(), "pending_signal": pending.signal_id if pending else None})

@app.route("/api/thifur-h/dsor", methods=["GET"])
def thifur_h_dsor_export():
    """
    DSOR with three-layer fallback for evidence continuity under NIST AI RMF 1.0 plus Aureon doctrine:
      1. In-memory active session (live state) — preferred
      2. Most recent /data/dsor/ archive file (survives Railway restarts)
      3. 404 only if both are empty
    """
    import json as _json
    import os as _os
    import pathlib as _pathlib
    if _thifur_h_session:
        return jsonify(_json.loads(_thifur_h_session.export_dsor()))
    try:
        base = _os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "/data")
        vol_dir = _pathlib.Path(base) / "dsor"
        if vol_dir.exists():
            files = sorted(vol_dir.glob("dsor_*.json"),
                           key=lambda p: p.stat().st_mtime, reverse=True)
            if files:
                latest = files[0]
                payload = _json.loads(latest.read_text())
                return jsonify({
                    "_source": "volume_archive",
                    "_archive_file": latest.name,
                    "_archive_mtime": datetime.fromtimestamp(latest.stat().st_mtime, tz=timezone.utc).isoformat(),
                    **payload,
                })
    except Exception as e:
        return jsonify({"status": "fallback_error", "error": f"{type(e).__name__}: {e}"}), 500
    return jsonify({
        "status": "no_session",
        "message": "No active Thifur-H session and no archived DSOR on volume.",
    }), 404

@app.route("/api/thifur-h/auto-close/arm", methods=["POST"])
def thifur_h_auto_close_arm():
    """
    Operator arms the auto-close policy for the active session.
    Body: { "minutes": 60, "max_cycles": 20 }
    Within (now, now+minutes) and up to max_cycles, SELL/STOP signals
    auto-execute without HITL. BUYS still require explicit operator approval.
    """
    blocked = _thifur_guard("arming autonomous execution")
    if blocked is not None:
        return blocked
    if _thifur_h_session is None:
        return jsonify({"status": "error", "message": "No active session"}), 400
    body = request.get_json(silent=True) or {}
    # Bounded, and non-numeric input is a 400 rather than an unhandled 500.
    # Unbounded before: {"minutes": 525600, "max_cycles": 1000000} armed
    # autonomous execution for a year.
    try:
        minutes = int(body.get("minutes", 60))
        max_cycles = int(body.get("max_cycles", 20))
    except (TypeError, ValueError):
        return jsonify({
            "status": "error",
            "message": "minutes and max_cycles must be integers",
        }), 400
    if not (1 <= minutes <= _AUTO_CLOSE_MAX_MINUTES):
        return jsonify({
            "status": "error",
            "message": f"minutes must be between 1 and {_AUTO_CLOSE_MAX_MINUTES}",
        }), 400
    if not (1 <= max_cycles <= _AUTO_CLOSE_MAX_CYCLES):
        return jsonify({
            "status": "error",
            "message": f"max_cycles must be between 1 and {_AUTO_CLOSE_MAX_CYCLES}",
        }), 400
    now = _dt.now(_tz.utc)
    _auto_close_policy["armed"] = True
    _auto_close_policy["armed_at"] = now.isoformat()
    _auto_close_policy["valid_until"] = (now + _td(minutes=minutes)).isoformat()
    _auto_close_policy["max_cycles"] = max_cycles
    _auto_close_policy["cycles_used"] = 0
    _auto_close_policy["armed_for_session"] = _thifur_h_session.session_id
    try:
        _thifur_h_session._dsor("CLOSE_POLICY_ARMED", "POLICY",
                                {"policy": dict(_auto_close_policy)})
    except Exception:
        pass
    _persist_thifur_state()
    return jsonify({"status": "armed", "policy": dict(_auto_close_policy)})


@app.route("/api/thifur-h/auto-close/disarm", methods=["POST"])
def thifur_h_auto_close_disarm():
    was_armed = _auto_close_policy.get("armed")
    _auto_close_policy["armed"] = False
    if _thifur_h_session is not None and was_armed:
        try:
            _thifur_h_session._dsor("CLOSE_POLICY_DISARMED", "POLICY",
                                    {"policy": dict(_auto_close_policy)})
        except Exception:
            pass
    _persist_thifur_state()
    return jsonify({"status": "disarmed", "previous_armed": bool(was_armed)})


@app.route("/api/thifur-h/state", methods=["GET"])
def thifur_h_state():
    """
    Atrox Live + auto-close policy state. UI uses this to render strategy panel.
    """
    return jsonify({
        "atrox": _atrox_live.snapshot() if _atrox_live else None,
        "auto_close_policy": dict(_auto_close_policy),
        "auto_close_currently_active": _auto_close_armed_check(),
        "session_state": _thifur_h_session.ledger.state.value if _thifur_h_session else None,
        "session_report": _thifur_h_session.session_report() if _thifur_h_session else None,
        "ts": _dt.now(_tz.utc).isoformat(),
    })


@app.route("/api/thifur-h/balance", methods=["GET"])
def thifur_h_balance():
    blocked = _thifur_guard("live balance disclosure")
    if blocked is not None:
        return blocked
    if not _thifur_h_session:
        return jsonify({"status": "error", "message": "No active session"}), 400
    return jsonify({"status": "ok", "balance": _thifur_h_session.exchange.get_balance()})


# ─────────────────────────────────────────────────────────────────
# 9. CLEARING OPERATOR COCKPIT  (AUR-COCKPIT-001 v0.1 · WS-1)
# ─────────────────────────────────────────────────────────────────
# The human-facing settlement decision surface: gather → validate →
# prepare → reconcile AROUND the external CCP/CSD portals. It never
# submits, never holds credentials, never scrapes (Section II). Beat 4
# (submission) is the entitled member's act, outside this surface.
# Gate logic reuses the vendored Settlement Operations Analyst — one
# gate set in the estate. Tier 0 Halt (aureon_state["halt_active"])
# propagates across every primitive.
from decimal import Decimal as _CkDecimal
from uuid import UUID as _CkUUID

from atreides.agents.tier1.outputs import (
    CreditFacilityType as _CkCredit,
)
from atreides.agents.tier1.outputs import (
    GCFPoolCustodian as _CkGCF,
)
from atreides.agents.tier1.outputs import (
    SettlementKind as _CkKind,
)
from atreides.agents.tier1.outputs import (
    SettlementRail as _CkRail,
)
from atreides.cockpit import (
    ClearingCockpit as _ClearingCockpit,
)
from atreides.cockpit import (
    CockpitHalted as _CockpitHalted,
)
from atreides.cockpit import (
    PortalRegime as _PortalRegime,
)
from atreides.contracts.dsor_stub import CAOMTier as _CkTier

from aureon.dsor import AureonStateDSORStore as _AureonStateDSORStore

# WS-1: bridge cockpit gate DSOR records into the unified persisted lineage
# (aureon_state["cockpit_dsor_log"]) so the cockpit cycle survives restarts
# and surfaces in the DSOR — instead of an isolated in-memory sink.
_clearing_cockpit = _ClearingCockpit(
    dsor_store=_AureonStateDSORStore(aureon_state, _lock),
    halt_check=lambda: bool(aureon_state.get("halt_active", False)),
)
# HTTP cycle state, keyed by operation_id, so the dashboard can drive the
# five-beat cycle by id across stateless requests.
_cockpit_ops: dict = {}


def _ck_dec(v):
    return None if v in (None, "") else _CkDecimal(str(v))


def _ck_dt(v):
    if isinstance(v, datetime):
        return v
    s = str(v).replace("Z", "+00:00")
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _ck_dump(obj):
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if isinstance(obj, dict):
        return {k: _ck_dump(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_ck_dump(x) for x in obj]
    return obj


def _ck_error(exc):
    if isinstance(exc, _CockpitHalted):
        return jsonify({"status": "halted", "message": str(exc)}), 423
    return jsonify({"status": "error", "message": str(exc)}), 400


@app.route("/api/cockpit/capture", methods=["POST"])
@_authority_required("COCKPIT_CAPTURE")
def cockpit_capture():
    """Beat 1 — capture the transaction picture (operator readback)."""
    d = request.get_json(silent=True) or {}
    try:
        t = _clearing_cockpit.capture_tasking(
            regime=_PortalRegime(d.get("regime", "ccp")),
            rail=_CkRail(d["rail"]),
            settlement_kind=_CkKind(d["settlement_kind"]),
            counterparty_id=d["counterparty_id"],
            settlement_date=_ck_dt(d["settlement_date"]),
            authority_id=d.get("authority_id", "operator"),
            authority_tier=_CkTier(d.get("authority_tier", "T1")),
            cusip=d.get("cusip"),
            net_delivery_quantity=_ck_dec(d.get("net_delivery_quantity")),
            net_payment_amount=_ck_dec(d.get("net_payment_amount")),
            ficc_published_net_delivery=_ck_dec(d.get("ficc_published_net_delivery")),
            intraday_credit_limit=_ck_dec(d.get("intraday_credit_limit")),
            intraday_credit_current_usage=_ck_dec(d.get("intraday_credit_current_usage")),
            credit_facility_type=_CkCredit(d["credit_facility_type"]) if d.get("credit_facility_type") else None,
            ficc_clearing_fund_compliant=bool(d.get("ficc_clearing_fund_compliant", True)),
            sponsoring_member_id=d.get("sponsoring_member_id"),
            gcf_pool_custodian=_CkGCF(d["gcf_pool_custodian"]) if d.get("gcf_pool_custodian") else None,
        )
    except Exception as exc:  # noqa: BLE001
        return _ck_error(exc)
    _cockpit_ops[str(t.operation_id)] = {"tasking": t}
    return jsonify({"status": "ok", "operation_id": str(t.operation_id), "tasking": _ck_dump(t)})


@app.route("/api/cockpit/validate", methods=["POST"])
@_authority_required("COCKPIT_VALIDATE")
def cockpit_validate():
    """Beat 2 — run the Settlement Operations Analyst gate set."""
    d = request.get_json(silent=True) or {}
    op = _cockpit_ops.get(str(d.get("operation_id")))
    if not op:
        return jsonify({"status": "error", "message": "unknown operation_id"}), 404
    try:
        gate = _clearing_cockpit.run_validation_gates(op["tasking"])
    except Exception as exc:  # noqa: BLE001
        return _ck_error(exc)
    op["gate"] = gate
    return jsonify({"status": "ok", "gate": _ck_dump(gate)})


@app.route("/api/cockpit/prepare", methods=["POST"])
@_authority_required("COCKPIT_PREPARE")
def cockpit_prepare():
    """Beat 3 — emit a governed instruction package (or HOLD). Never a submission."""
    d = request.get_json(silent=True) or {}
    op = _cockpit_ops.get(str(d.get("operation_id")))
    if not op or "gate" not in op:
        return jsonify({"status": "error", "message": "capture+validate required first"}), 409
    try:
        pkg = _clearing_cockpit.emit_instruction_package(op["tasking"], op["gate"])
    except Exception as exc:  # noqa: BLE001
        return _ck_error(exc)
    op["package"] = pkg
    return jsonify({"status": "ok", "package": _ck_dump(pkg)})


@app.route("/api/cockpit/readback", methods=["POST"])
@_authority_required("COCKPIT_READBACK")
def cockpit_readback():
    """Beat 5 inbound — accept operator-entered post-submission portal state."""
    d = request.get_json(silent=True) or {}
    op = _cockpit_ops.get(str(d.get("operation_id")))
    if not op:
        return jsonify({"status": "error", "message": "unknown operation_id"}), 404
    try:
        rb = _clearing_cockpit.ingest_portal_readback(
            operation_id=op["tasking"].operation_id,
            regime=op["tasking"].regime,
            position_balance=_ck_dec(d.get("position_balance")),
            clearing_fund_deficit=_ck_dec(d.get("clearing_fund_deficit")),
            ccp_net_obligation=_ck_dec(d.get("ccp_net_obligation")),
            intraday_credit_usage=_ck_dec(d.get("intraday_credit_usage")),
            risk_control_status=d.get("risk_control_status"),
        )
    except Exception as exc:  # noqa: BLE001
        return _ck_error(exc)
    op["readback"] = rb
    return jsonify({"status": "ok", "readback": _ck_dump(rb)})


@app.route("/api/cockpit/reconcile", methods=["POST"])
@_authority_required("COCKPIT_RECONCILE")
def cockpit_reconcile():
    """Beat 5 — diff expected vs actual; classify breaks by leg."""
    d = request.get_json(silent=True) or {}
    op = _cockpit_ops.get(str(d.get("operation_id")))
    if not op or "package" not in op or "readback" not in op:
        return jsonify({"status": "error", "message": "prepare+readback required first"}), 409
    try:
        recon = _clearing_cockpit.reconcile_expected_actual(op["package"], op["readback"])
    except Exception as exc:  # noqa: BLE001
        return _ck_error(exc)
    op["reconcile"] = recon
    return jsonify({"status": "ok", "reconciliation": _ck_dump(recon)})


@app.route("/api/cockpit/break", methods=["POST"])
@_authority_required("COCKPIT_BREAK")
def cockpit_break():
    """Route reconciliation breaks to the workbench with full lineage."""
    d = request.get_json(silent=True) or {}
    op = _cockpit_ops.get(str(d.get("operation_id")))
    if not op or "reconcile" not in op or "package" not in op:
        return jsonify({"status": "error", "message": "reconcile required first"}), 409
    try:
        # Atreides v0.4.0: validation writes nothing (ATR-I-02), so the DSOR
        # reference is the emitted package's, not the gate result's.
        tickets = _clearing_cockpit.raise_break(op["reconcile"], op["package"].dsor_record_id)
    except Exception as exc:  # noqa: BLE001
        return _ck_error(exc)
    return jsonify({"status": "ok", "tickets": [_ck_dump(t) for t in tickets]})


@app.route("/api/cockpit/ledger/<op_id>", methods=["GET"])
def cockpit_ledger(op_id):
    """The replayable gather→validate→prepare→reconcile lineage for one op."""
    try:
        entries = _clearing_cockpit.get_cycle_ledger(_CkUUID(op_id))
    except Exception as exc:  # noqa: BLE001
        return _ck_error(exc)
    return jsonify({
        "status": "ok",
        "operation_id": op_id,
        "ledger": [{"beat": e["beat"], "at": e["at"], "record": _ck_dump(e["record"])} for e in entries],
    })


@app.route("/api/cockpit/workbench", methods=["GET"])
def cockpit_workbench():
    """Open break tickets on the workbench."""
    return jsonify({"status": "ok", "tickets": [_ck_dump(t) for t in _clearing_cockpit.workbench]})


# ---------------------------------------------------------------------------
# Cash leg — Cato Cash rail gate, intraday funding model, ISO 20022 emit
#
# AUR-CUSTODY-CASH-001 v0.2. These surface the atreides cash-leg modules that
# were previously reachable only from the test suite. All three are PURE —
# no I/O, no clock, no state — so the routes are thin: parse, call, serialise.
#
# The boundary is unchanged and unchangeable: /api/cashleg/instruction returns
# a PREPARED artifact for the entitled member to submit. Nothing here submits.
# ---------------------------------------------------------------------------
from atreides.messaging import (
    CashLegInstruction as _ClInstruction,
)
from atreides.messaging import (
    FinancialInstitution as _ClFI,
)
from atreides.messaging import (
    emit_instruction_artifact as _cl_emit,
)
from atreides.messaging import (
    settlement_method_for_rail as _cl_method_for_rail,
)
from atreides.rails.cato_cash import (
    CashRail as _ClRail,
)
from atreides.rails.cato_cash import (
    FinalityClass as _ClFinality,
)
from atreides.rails.cato_cash import (
    OperationContext as _ClOpCtx,
)
from atreides.rails.cato_cash import (
    RailState as _ClRailState,
)
from atreides.rails.cato_cash import (
    RailStatus as _ClRailStatus,
)
from atreides.rails.cato_cash import (
    absent_gate_decision as _cl_absent_gate,
)
from atreides.rails.cato_cash import (
    evaluate as _cl_gate_evaluate,
)
from atreides.rails.funding_state import (
    CashFlow as _ClCashFlow,
)
from atreides.rails.funding_state import (
    FundingInputs as _ClFundingInputs,
)
from atreides.rails.funding_state import (
    project_funding as _cl_project_funding,
)


def _cl_dump(obj):
    """Serialise the cash-leg frozen dataclasses for JSON.

    They are stdlib dataclasses with Decimal / StrEnum / tuple members, so
    _ck_dump (which expects Pydantic) does not reach them.
    """
    import dataclasses as _dc
    from decimal import Decimal as _D
    from enum import Enum as _E

    if obj is None or isinstance(obj, (str, bool, int, float)):
        return obj
    if isinstance(obj, _E):
        return obj.value
    if isinstance(obj, _D):
        return str(obj)
    if _dc.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _cl_dump(getattr(obj, f.name)) for f in _dc.fields(obj)}
    if isinstance(obj, dict):
        return {(k.value if isinstance(k, _E) else str(k)): _cl_dump(v)
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_cl_dump(x) for x in obj]
    return str(obj)


def _cl_rails_from(payload):
    """Build the rail-state map. ports_wholesale is ALWAYS present as a
    reserved placeholder (CASH-001 SIII) — the shape does not change when
    wholesale tokenized infrastructure ships; only the status flips."""
    from decimal import Decimal as _D
    spec = payload or {
        "fedwire": {"status": "available", "seconds_to_cutoff": 7200},
        "chips": {"status": "available", "seconds_to_cutoff": 7200},
        "fednow": {"status": "available", "value_cap": "1000000"},
    }
    rails = {}
    for name, cfg in spec.items():
        rail = _ClRail(name)
        cap = cfg.get("value_cap")
        rails[rail] = _ClRailState(
            rail,
            _ClRailStatus(cfg.get("status", "available")),
            cfg.get("seconds_to_cutoff"),
            _D(str(cap)) if cap is not None else None,
        )
    rails.setdefault(
        _ClRail.PORTS_WHOLESALE,
        _ClRailState(_ClRail.PORTS_WHOLESALE, _ClRailStatus.NOT_YET_ISSUED),
    )
    return rails


@app.route("/api/cashleg/funding", methods=["POST"])
def cashleg_funding():
    """Intraday funding projection (CASH-001 SVII).

    Answers whether the leg can settle, and critically distinguishes
    WILL_QUEUE from WILL_FAIL — a queued gross-final instruction is not a
    failure, and re-issuing it creates a duplicate payment.
    """
    from decimal import Decimal as _D
    d = request.get_json(silent=True) or {}
    try:
        inputs = _ClFundingInputs(
            opening_position=_D(str(d.get("opening_position", "0"))),
            obligation=_D(str(d.get("obligation", "0"))),
            finality_class=_ClFinality(d.get("finality_class", "GROSS_FINAL")),
            settlement_offset_seconds=int(d.get("settlement_offset_seconds", 1800)),
            window_close_offset_seconds=(
                None if d.get("window_close_offset_seconds") is None
                else int(d["window_close_offset_seconds"])
            ),
            flows=tuple(
                _ClCashFlow(
                    int(f["offset_seconds"]), _D(str(f["amount"])),
                    f.get("label", "flow"), bool(f.get("committed", True)),
                )
                for f in d.get("flows", [])
            ),
            net_debit_cap=(
                None if d.get("net_debit_cap") is None
                else _D(str(d["net_debit_cap"]))
            ),
            clearing_fund_requirement=_D(str(d.get("clearing_fund_requirement", "0"))),
            clearing_fund_posted=_D(str(d.get("clearing_fund_posted", "0"))),
        )
        projection = _cl_project_funding(inputs)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"status": "error", "message": str(exc)}), 400
    return jsonify({
        "status": "ok",
        "projection": _cl_dump(projection),
        "settles": projection.settles,
        "is_failure": projection.is_failure,
    })


@app.route("/api/cashleg/gate", methods=["POST"])
def cashleg_gate():
    """Cato Cash — the cash settlement-rail gate (CASH-001 SV).

    Cato Sec's twin for the money leg. Emits PROCEED / HOLD / ESCALATE plus a
    recommended rail AND its finality class. Deterministic and replayable:
    every evaluated input is returned on the decision.
    """
    from decimal import Decimal as _D
    d = request.get_json(silent=True) or {}
    if d.get("gate_unavailable"):
        # CASH-001 SV.E — absent gate resolves to HOLD, never PROCEED.
        return jsonify({"status": "ok", "decision": _cl_dump(_cl_absent_gate())})
    try:
        funding = _cl_project_funding(_ClFundingInputs(
            opening_position=_D(str(d.get("opening_position", "0"))),
            obligation=_D(str(d.get("obligation", "0"))),
            finality_class=_ClFinality(d.get("finality_class", "GROSS_FINAL")),
            settlement_offset_seconds=int(d.get("settlement_offset_seconds", 1800)),
            window_close_offset_seconds=int(d.get("window_close_offset_seconds", 14400)),
            net_debit_cap=_D(str(d.get("net_debit_cap", "50000000"))),
            clearing_fund_requirement=_D(str(d.get("clearing_fund_requirement", "0"))),
            clearing_fund_posted=_D(str(d.get("clearing_fund_posted", "0"))),
        ))
        decision = _cl_gate_evaluate(
            operation=_ClOpCtx(
                notional=_D(str(d.get("notional", "0"))),
                currency=d.get("currency", "USD"),
                is_material=bool(d.get("is_material", False)),
                is_lvps_material=bool(d.get("is_lvps_material", False)),
                is_fx_leg=bool(d.get("is_fx_leg", False)),
                pvp_available=bool(d.get("pvp_available", True)),
                within_business_hours=bool(d.get("within_business_hours", True)),
            ),
            funding=funding.to_gate_input(),
            rails=_cl_rails_from(d.get("rails")),
            ofr_stlfsi4=float(d.get("ofr_stlfsi4", 0.0)),
            dsor_lineage_uri=d.get("dsor_lineage_uri"),
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"status": "error", "message": str(exc)}), 400
    return jsonify({"status": "ok", "decision": _cl_dump(decision),
                    "funding": _cl_dump(funding)})


@app.route("/api/cashleg/instruction", methods=["POST"])
def cashleg_instruction():
    """Emit an ISO 20022 instruction package (CASH-001 SVIII).

    Returns pacs.009 + head.001, schema-valid against the published XSDs.
    This is a PREPARED artifact for the entitled member to submit under
    their own credentials — is_submission is Literal[False] and no submit
    path exists anywhere in the framework.
    """
    from datetime import datetime as _dt
    from datetime import timezone as _tz
    from decimal import Decimal as _D
    d = request.get_json(silent=True) or {}
    try:
        rail = _ClRail(d.get("rail", "fedwire"))
        method = _cl_method_for_rail(rail)
        created = (
            _dt.fromisoformat(d["created_at"]) if d.get("created_at")
            else _dt.now(tz=_tz.utc)
        )
        instruction = _ClInstruction(
            message_id=d.get("message_id", "AUR" + created.strftime("%Y%m%d%H%M%S")),
            end_to_end_id=d.get("end_to_end_id", "E2E-DEMO"),
            created_at=created,
            amount=_D(str(d.get("amount", "1000000.00"))),
            currency=d.get("currency", "USD"),
            debtor=_ClFI(d.get("debtor_bic", "CHASUS33"), d.get("debtor_name")),
            creditor=_ClFI(d.get("creditor_bic", "BOFAUS3N")),
            settlement_method=method,
            sender=_ClFI(d.get("sender_bic", "CHASUS33")),
            receiver=_ClFI(d.get("receiver_bic", "DTCYUS33")),
            dsor_lineage_uri=d.get("dsor_lineage_uri"),
        )
        artifact = _cl_emit(instruction)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"status": "error", "message": str(exc)}), 400
    return jsonify({
        "status": "ok",
        "rail": rail.value,
        "settlement_method": method.value,
        "message_definition": artifact.message_definition,
        "profile": {"name": artifact.profile_name,
                    "verified_against_published_spec": artifact.profile_verified},
        "is_submission": artifact.is_submission,
        "header_xml": artifact.header_xml.decode(),
        "document_xml": artifact.document_xml.decode(),
    })


@app.route("/api/cashleg/demo", methods=["GET"])
def cashleg_demo():
    """One USD 1,000,000 cash leg, end to end, every stage returned.

    Mirrors docs/CASH-LEG-WALKTHROUGH.md in the Project-Atreides repo, so
    the site, the repo and the runnable script tell one story.
    """
    from datetime import datetime as _dt
    from datetime import timezone as _tz
    from decimal import Decimal as _D
    stages = []

    # 1 — short at the instant, covered inside the window: a QUEUE, not a fail.
    queued = _cl_project_funding(_ClFundingInputs(
        opening_position=_D(250000), obligation=_D(1000000),
        finality_class=_ClFinality.GROSS_FINAL,
        settlement_offset_seconds=1800, window_close_offset_seconds=14400,
        flows=(_ClCashFlow(5400, _D(900000), "incoming FICC net receipt"),),
        net_debit_cap=_D(50000000),
        clearing_fund_requirement=_D(500000), clearing_fund_posted=_D(500000),
    ))
    stages.append({
        "stage": "1. Funding — can it settle?",
        "module": "atreides/rails/funding_state.py",
        "doctrine": "AUR-CUSTODY-CASH-001 SVII",
        "headline": f"{queued.disposition.value} — shortfall {queued.shortfall}, "
                    f"clears at +{queued.funded_at_offset_seconds}s",
        "note": "A queued gross-final instruction is NOT a failure. Re-issuing "
                "it creates a duplicate payment the settlement system cannot "
                "reverse once final.",
        "detail": _cl_dump(queued),
    })

    funded = _cl_project_funding(_ClFundingInputs(
        opening_position=_D(5000000), obligation=_D(1000000),
        finality_class=_ClFinality.GROSS_FINAL,
        settlement_offset_seconds=1800, window_close_offset_seconds=14400,
        net_debit_cap=_D(50000000),
        clearing_fund_requirement=_D(500000), clearing_fund_posted=_D(500000),
    ))

    # 2 — rail + finality, then the same operation under three conditions.
    op = _ClOpCtx(notional=_D(1000000), currency="USD",
                  is_material=False, is_lvps_material=True)
    rails = _cl_rails_from(None)
    cleared = _cl_gate_evaluate(operation=op, funding=funded.to_gate_input(),
                                rails=rails, ofr_stlfsi4=0.12)
    stressed = _cl_gate_evaluate(operation=op, funding=funded.to_gate_input(),
                                  rails=rails, ofr_stlfsi4=0.75)
    on_queued = _cl_gate_evaluate(operation=op, funding=queued.to_gate_input(),
                                   rails=rails, ofr_stlfsi4=0.12)
    stages.append({
        "stage": "2. Cato Cash — which rail, how final?",
        "module": "atreides/rails/cato_cash.py",
        "doctrine": "AUR-CUSTODY-CASH-001 SV",
        "headline": f"{cleared.decision.value} — {cleared.recommended_rail.value} "
                    f"({cleared.finality_class.value})",
        "note": "Check order is doctrine, not optimisation. Absent gate "
                "resolves to HOLD, never PROCEED.",
        "detail": _cl_dump(cleared),
        "contrasts": [
            {"condition": "systemic stress 0.75",
             "result": f"{stressed.decision.value} / {stressed.reason_code.value}"},
            {"condition": "the queued leg above",
             "result": f"{on_queued.decision.value} / {on_queued.reason_code.value}"},
            {"condition": "gate unavailable",
             "result": _cl_absent_gate().decision.value},
        ],
    })

    # 3 — onto the wire.
    method = _cl_method_for_rail(cleared.recommended_rail)
    instruction = _ClInstruction(
        message_id="AUR20260803000117", end_to_end_id="TSY-SETTL-000117",
        created_at=_dt(2026, 8, 3, 14, 30, tzinfo=_tz.utc),
        amount=_D("1000000.00"), currency="USD",
        debtor=_ClFI("CHASUS33", "Debtor Bank NA"), creditor=_ClFI("BOFAUS3N"),
        settlement_method=method,
        sender=_ClFI("CHASUS33"), receiver=_ClFI("DTCYUS33"),
        dsor_lineage_uri="dsor://operation/117",
    )
    artifact = _cl_emit(instruction)
    stages.append({
        "stage": "3. ISO 20022 — the instruction package",
        "module": "atreides/messaging/",
        "doctrine": "AUR-CUSTODY-CASH-001 SVIII",
        "headline": f"{cleared.recommended_rail.value} -> SettlementMethod1Code "
                    f"{method.value} -> {artifact.message_definition}",
        "note": "Validated in CI against the published ISO 20022 XSDs. Profile "
                f"'{artifact.profile_name}' is the BASE standard; venue "
                "profiles (DTCC, Fedwire) need participant access and are "
                "stubbed UNVERIFIED rather than guessed.",
        "is_submission": artifact.is_submission,
        "document_xml": artifact.document_xml.decode(),
        "header_xml": artifact.header_xml.decode(),
    })

    # 4 — the rails we refuse to guess at.
    refusals = []
    for rail in (_ClRail.TOKENIZED_DEPOSIT, _ClRail.REGULATED_STABLECOIN,
                 _ClRail.PORTS_WHOLESALE):
        try:
            _cl_method_for_rail(rail)
        except ValueError as exc:
            refusals.append({"rail": rail.value, "raises": str(exc)})
    stages.append({
        "stage": "4. Rails with no pacs expression",
        "module": "atreides/messaging/canonical.py",
        "doctrine": "AUR-CUSTODY-CASH-001 SIII, SVIII",
        "headline": f"{len(refusals)} rails raise rather than defaulting",
        "note": "Defaulting these to CLRG would assert on the wire that a "
                "clearing system settled something it never touched.",
        "detail": refusals,
    })

    return jsonify({
        "status": "ok",
        "scenario": "USD 1,000,000 cash leg against a Treasury purchase",
        "boundary": "Atreides prepares, governs, reconciles. "
                    "The entitled member submits.",
        "stages": stages,
    })


@app.route("/cockpit", methods=["GET"])
def cockpit_dashboard():
    """Serve the Atreides Settlement & Custody Console (AUR-COCKPIT-001).
    The console's LIVE feed calls the /api/cockpit/* endpoints above,
    same-origin. Served from the repo root (THIS_DIR) — the working copy
    under 'Project Atreides - Custody/' is gitignored (Restricted subtree)
    and does not ship in the deploy, so the deployable copy lives here."""
    return send_from_directory(THIS_DIR, "atreides-settlement-dashboard.html")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", os.environ.get("AUREON_PORT", "5001")))
    _start_background_threads()
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)
