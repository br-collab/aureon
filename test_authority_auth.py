"""AUR-I-03: every authority mutation is authenticated before any state change (W2B-2).

Before Wave 2 anyone who could reach the service could create and approve
decisions, open the session, propose and approve doctrine, resume paused
lifecycles and move MMF positions. The Aureon inventory §14 criterion: missing
or insufficient credentials fail before mutation.

Run: pytest -q test_authority_auth.py
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid

import pytest

os.environ.setdefault("RAILWAY_VOLUME_MOUNT_PATH", tempfile.mkdtemp(prefix="aureon-auth-test-"))

from cannae_kernel.effects import ExternalEffect

import server
from aureon.approval_service.operator_auth import (
    BOOT_SERVICE_ACTOR,
    OPERATOR_ACTOR,
    NonceCache,
    authenticate,
)

KEY = "test-operator-key-" + "x" * 16

#: (endpoint function, method, path, body). Bodies are realistic, so a route
#: that lost its guard would mutate state and the unchanged-state checks fail.
COVERED = [
    ("api_session_step1", "/api/session/step/1", {}),
    ("api_session_step2", "/api/session/step/2", {}),
    ("api_session_step3", "/api/session/step/3", {"acknowledged_tiers": [1, 2, 3]}),
    ("api_session_open", "/api/session/open", {}),
    ("api_create_decision", "/api/decisions/create",
     {"symbol": "SPY", "action": "BUY", "notional": 1000, "asset_class": "equity"}),
    ("api_resolve_decision", "/api/decisions/DEC-DOES-NOT-EXIST",
     {"resolution": "APPROVED", "approval_role": "TRADER"}),
    ("api_doctrine_propose", "/api/doctrine/propose",
     {"title": "t", "trigger": "t", "urgency": "LOW", "reason": "r", "frameworks": []}),
    ("api_doctrine_approve", "/api/doctrine/approve/DU-1", {"action": "APPROVE"}),
    ("api_c2_resume", "/api/c2/resume/TSK-1", {}),
    ("api_mmf_hitl_resolve", "/api/mmf/hitl/resolve", {}),
    ("api_mmf_subscribe", "/api/mmf/subscribe", {"amount": "100"}),
    ("api_mmf_redeem", "/api/mmf/redeem", {"amount": "100"}),
    ("api_mmf_register_investor", "/api/mmf/digital/register_investor", {}),
    ("api_mmf_test_cato_override", "/api/mmf/_test/cato_override", {"decision": "PROCEED"}),
    ("api_mmf_sweep_trigger", "/api/mmf/sweep/trigger", {}),
    ("api_mmf_circuit_reset", "/api/mmf/circuit/reset", {"reason": "x"}),
    ("api_atrox_promote", "/api/atrox/recommendations/REC-1/promote", {}),
    ("api_atrox_dismiss", "/api/atrox/recommendations/REC-1/dismiss", {}),
    ("api_c2_algo_inventory_check", "/api/c2/algo-inventory-check", {"active_algorithms": []}),
    ("cockpit_capture", "/api/cockpit/capture", {"rail": "ficc_gsd_dvp"}),
    ("cockpit_validate", "/api/cockpit/validate", {"operation_id": str(uuid.uuid4())}),
    ("cockpit_prepare", "/api/cockpit/prepare", {"operation_id": str(uuid.uuid4())}),
    ("cockpit_readback", "/api/cockpit/readback", {"operation_id": str(uuid.uuid4())}),
    ("cockpit_reconcile", "/api/cockpit/reconcile", {"operation_id": str(uuid.uuid4())}),
    ("cockpit_break", "/api/cockpit/break", {"operation_id": str(uuid.uuid4())}),
    # Both send real mail through the operator's account; the first sends the
    # portfolio report itself. Gated after the W2B-2 sweep recommended it.
    ("api_email_test", "/api/email/test", {}),
    # W3 R4: durable writes this process does not own, and a cooldown bypass.
    ("api_thesis_register", "/api/thesis/register", {"memo": "m"}),
    ("api_thesis_upload", "/api/thesis/upload", {}),
    ("api_atrox_scan", "/api/atrox/recommendations/scan", {}),
    ("api_test_email", "/api/test/email", {}),
    # W3 R4 remainder: metered third-party calls on the operator's credentials,
    # at a volume the caller chooses. Gated 21 Sep — see the note on
    # UNCONTAINED_ACCEPTED for why the reason to leave them open did not hold.
    ("api_atrox_packet", "/api/atrox/packet", {"symbols": ["SPY"]}),
    ("api_tradier_stress_packet", "/api/atrox/tradier/stress-packet", {"symbols": ["SPY"]}),
    ("api_alpaca_packet", "/api/atrox/alpaca/packet", {"symbols": ["SPY"]}),
    ("api_blockscout_onchain_packet", "/api/atrox/blockscout/onchain-packet", {"chain": "1"}),
]

#: POST routes reviewed and deliberately left without the operator key.
#:
#: W3 § R4 re-read every entry against a different question. The W2B-2 sweep asked
#: "does this mutate application state"; R4 asks **"is anything irreversible outside
#: this process"** — sends, pays, submits, publishes, or writes to anything the
#: process does not own. That is the question #34 failed: two routes that send real
#: mail change no application state at all.
#:
#: Each entry is now classified rather than listed. `()` is a claim of containment.
#: `UNCONTAINED_ACCEPTED` below carries the ones that reach outside and are still
#: ungated, with the reason — so the exposure is stated, not hidden, and a new
#: uncontained route cannot join the list without a decision.
#:
#: The effects come from the kernel now. They were spelled locally when this
#: classification was written, because aureon pinned a kernel that predated
#: `cannae_kernel.effects` and the tags to reach it did not exist. Both are fixed,
#: so the strings are gone: a typo is a construction error rather than a route
#: that quietly classifies itself as something no other repository recognises.
#: The vocabulary a new entry is written in. Every entry in the table below now
#: declares `()` — since 21 Sep 2026 no ungated route reaches outside this process —
#: so these three are currently unused. They are kept because the next person adding
#: an entry should reach for the kernel's names without rediscovering the convention
#: the paragraph above spent a page establishing.
SENDS = ExternalEffect.SENDS
WRITES_FOREIGN_STORE = ExternalEffect.WRITES_FOREIGN_STORE
CONSUMES_CREDENTIALED_QUOTA = ExternalEffect.CONSUMES_CREDENTIALED_QUOTA

REVIEWED_UNGUARDED_EFFECTS: dict[str, tuple[tuple[ExternalEffect, ...], str]] = {
    # --- Already gated inline by the same operator key before Wave 2 -------------
    "api_halt_activate":          ((), "gated inline by X-Admin-Key"),
    "api_halt_resume":            ((), "gated inline by X-Admin-Key"),
    "api_admin_reset_state":      ((), "gated inline by X-Admin-Key"),
    "thifur_h_start_session":     ((), "gated inline by X-Admin-Key"),
    "thifur_h_generate_signal":   ((), "gated inline by X-Admin-Key"),
    "thifur_h_approve_signal":    ((), "gated inline by X-Admin-Key"),
    "thifur_h_rollback":          ((), "gated inline by X-Admin-Key"),
    "thifur_h_auto_close_arm":    ((), "gated inline by X-Admin-Key"),

    # --- Reduce exposure by design: stopping must never wait for a key ----------
    "thifur_h_kill_switch":       ((), "stopping must not require a credential"),
    "thifur_h_auto_close_disarm": ((), "disarming must not require a credential"),

    # --- Contained: computed from the request and returned ----------------------
    "api_thesis_analyze":     ((), "parses the supplied memo and returns the analysis; registers nothing"),
    "api_aml_screen":         ((), "read-only screening of a supplied counterparty"),
    "api_surveillance_screen": ((), "read-only screening of a supplied record"),
    "api_cato_compare_rails": ((), "ranks rails from cached SOFR, OFR stress and prices; no outbound call"),
    "cashleg_funding":        ((), "intraday funding projection; pure computation"),
    "cashleg_gate":           ((), "Cato Cash decision; deterministic and replayable"),
    "cashleg_instruction":    ((), "prepares an ISO 20022 artefact for the member to submit under their "
                                   "own credentials; is_submission is Literal[False] and no submit path exists"),
    "api_edgar_institutional_packet": ((), "served from the 60s background cache; the request body is ignored, "
                                           "so a caller drives no outbound traffic"),
}

#: Uncontained and still ungated. **Empty, and that is the claim**: no route reaches
#: outside this process without the operator key.
#:
#: It is kept rather than deleted because an empty set is a stronger statement than a
#: missing one — a new ungated route that writes, sends or spends has to be added here
#: deliberately, and `test_no_uncontained_route_is_ungated` fails until somebody does.
#:
#: **How it emptied, 21 September 2026.** Three routes that wrote —
#: `api_thesis_register`, `api_thesis_upload`, `api_atrox_scan` — were gated in W3.
#: The four `CONSUMES_CREDENTIALED_QUOTA` routes were left, on this recorded reason:
#:
#:     "they are read-only against third parties, bounded by those providers' own rate
#:      limits, and the dashboard calls all four automatically to populate panels.
#:      Gating them would put an operator-key prompt on page load."
#:
#: **The last part was checked and is false.** Nothing in this repository calls any of
#: the four. `index.html` declares `atroxBsPacket` in its API map at line 3133 and
#: never invokes it; the other three appear nowhere outside their own route
#: definitions. The panels are populated by the status and stats routes, not by these.
#: So the cost side of the trade was zero and the four were gated.
#:
#: Recorded at length rather than deleted, because the defect is not the exposure —
#: it is that a plausible reason was written down, never re-checked, and then
#: load-bearing. That is #34's shape exactly: "no authority, position or doctrine
#: change" was true of the email routes, and they sent real mail.
UNCONTAINED_ACCEPTED: set[str] = set()

REVIEWED_UNGUARDED = set(REVIEWED_UNGUARDED_EFFECTS)


def _state() -> str:
    return json.dumps(server.aureon_state, default=str, sort_keys=True)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("AUREON_ADMIN_KEY", KEY)
    server.app.config["TESTING"] = True
    return server.app.test_client()


def _nonce() -> str:
    return uuid.uuid4().hex


@pytest.mark.parametrize(("endpoint", "path", "body"), COVERED, ids=[c[0] for c in COVERED])
@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, 401),
        ({"X-Admin-Key": "wrong-key"}, 403),
        ({"X-Admin-Key": ""}, 401),
    ],
    ids=["missing-key", "wrong-key", "empty-key"],
)
def test_refused_before_any_state_change(client, endpoint, path, body, headers, expected) -> None:  # type: ignore[no-untyped-def]
    before = _state()
    response = client.post(path, json=body, headers={**headers, "X-Request-Nonce": _nonce()})
    assert response.status_code == expected
    assert response.get_json()["action"]
    assert _state() == before


@pytest.mark.parametrize(("endpoint", "path", "body"), COVERED, ids=[c[0] for c in COVERED])
def test_refused_when_the_server_has_no_key(monkeypatch, endpoint, path, body) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("AUREON_ADMIN_KEY", raising=False)
    before = _state()
    response = server.app.test_client().post(
        path, json=body, headers={"X-Admin-Key": KEY, "X-Request-Nonce": _nonce()}
    )
    assert response.status_code == 403
    assert "fails closed" in response.get_json()["detail"]
    assert _state() == before


def test_missing_or_malformed_nonce_is_refused(client) -> None:  # type: ignore[no-untyped-def]
    before = _state()
    for headers in ({"X-Admin-Key": KEY}, {"X-Admin-Key": KEY, "X-Request-Nonce": "short"},
                    {"X-Admin-Key": KEY, "X-Request-Nonce": "has spaces in it ok?"}):
        assert client.post("/api/decisions/create", json={}, headers=headers).status_code == 401
    assert _state() == before


def test_a_replayed_request_is_refused(client) -> None:  # type: ignore[no-untyped-def]
    headers = {"X-Admin-Key": KEY, "X-Request-Nonce": _nonce()}
    first = client.post("/api/atrox/recommendations/REC-DOES-NOT-EXIST/dismiss", headers=headers)
    assert first.status_code == 404  # authenticated; the recommendation does not exist
    before = _state()
    replay = client.post("/api/atrox/recommendations/REC-DOES-NOT-EXIST/dismiss", headers=headers)
    assert replay.status_code == 403
    assert "replay" in replay.get_json()["detail"]
    assert _state() == before


def test_an_authenticated_request_is_recorded_as_the_human_operator(client) -> None:  # type: ignore[no-untyped-def]
    nonce = _nonce()
    response = client.post(
        "/api/atrox/recommendations/REC-DOES-NOT-EXIST/dismiss",
        headers={"X-Admin-Key": KEY, "X-Request-Nonce": nonce},
    )
    assert response.status_code == 404
    entry = next(e for e in server.aureon_state["authority_log"] if e.get("nonce") == nonce)
    assert entry["type"] == "AUTHENTICATED ATROX_DISMISS"
    assert entry["actor"]["actor_kind"] == "HUMAN"
    assert entry["actor"]["authenticated"] is True
    assert entry["actor"] == OPERATOR_ACTOR.model_dump(mode="json")


def test_every_covered_endpoint_is_guarded() -> None:
    assert {c[0] for c in COVERED} == server.AUTHORITY_ENDPOINTS
    for endpoint in server.AUTHORITY_ENDPOINTS:
        assert getattr(server.app.view_functions[endpoint], "__authority_action__", None)


def test_every_post_route_is_either_guarded_or_reviewed() -> None:
    post_endpoints = {
        rule.endpoint
        for rule in server.app.url_map.iter_rules()
        if "POST" in (rule.methods or set()) and rule.endpoint in server.app.view_functions
        and not rule.endpoint.startswith(("mcp.", "static"))
    }
    unclassified = post_endpoints - server.AUTHORITY_ENDPOINTS - REVIEWED_UNGUARDED
    assert unclassified == set(), (
        f"new POST routes must be guarded with _authority_required or reviewed: {unclassified}"
    )


def test_boot_session_auto_open_is_recorded_as_the_deterministic_service() -> None:
    server._record_boot_session_actor()
    entry = server.aureon_state["authority_log"][0]
    assert entry["id"] == "BOOT-SESSION-AUTO-OPEN"
    assert entry["actor"]["actor_kind"] == "DETERMINISTIC_SERVICE"
    assert entry["actor"] == BOOT_SERVICE_ACTOR.model_dump(mode="json")
    source = open(server.__file__, encoding="utf-8").read()
    boot = source[source.index("def _start_background_threads():"):]
    boot = boot[: boot.index("\ndef ", 10)]
    assert re.search(r"run_step_6_open_session\(\)\n\s+_record_boot_session_actor\(\)", boot)


# ---- operator_auth unit tests ------------------------------------------------------------------


def test_authenticate_unit_cases() -> None:
    cache = NonceCache(window_seconds=60)
    ok = authenticate({"X-Admin-Key": "k" * 20, "X-Request-Nonce": "n" * 20},
                      admin_key="k" * 20, nonces=cache, now=0.0)
    assert ok.ok and ok.actor == OPERATOR_ACTOR
    assert authenticate({}, admin_key=None, nonces=cache, now=0.0).status == 403
    again = authenticate({"X-Admin-Key": "k" * 20, "X-Request-Nonce": "n" * 20},
                         admin_key="k" * 20, nonces=cache, now=30.0)
    assert again.status == 403
    later = authenticate({"X-Admin-Key": "k" * 20, "X-Request-Nonce": "n" * 20},
                         admin_key="k" * 20, nonces=cache, now=61.0)
    assert later.ok, "a nonce may be reused only after the replay window"


def test_nonce_cache_refuses_a_flood_rather_than_forgetting_early() -> None:
    cache = NonceCache(window_seconds=60, max_entries=2)
    assert cache.first_use("a" * 16, 0.0)
    assert cache.first_use("b" * 16, 0.0)
    assert not cache.first_use("c" * 16, 1.0)
    assert cache.first_use("c" * 16, 61.0)


# --- W3 § R4: is anything irreversible outside this process? --------------------


def test_every_reviewed_route_is_classified_with_a_reason() -> None:
    """A verdict with no reasoning is the kind nobody can disagree with.

    #34's entry said "no authority, position or doctrine change", which was true,
    and the routes sent real mail.
    """
    for endpoint, (effects, reason) in REVIEWED_UNGUARDED_EFFECTS.items():
        assert reason.strip(), f"{endpoint} is classified with no reason"
        assert len(reason) > 25, f"{endpoint}: the reason is too short to be checkable"
        for effect in effects:
            assert isinstance(effect, ExternalEffect), (
                f"{endpoint} declares {effect!r}, which is not a kernel effect"
            )


def test_an_uncontained_route_is_either_gated_or_an_accepted_exposure() -> None:
    """The point of the classification: nothing reaches outside by accident.

    A new ungated route that writes, sends or spends has to be added to
    UNCONTAINED_ACCEPTED deliberately, which is a decision someone makes rather
    than a line someone forgets.
    """
    uncontained = {e for e, (effects, _) in REVIEWED_UNGUARDED_EFFECTS.items() if effects}
    undeclared = uncontained - UNCONTAINED_ACCEPTED
    assert undeclared == set(), (
        f"these reach outside this process and nobody has accepted the exposure: {undeclared}"
    )
    stale = UNCONTAINED_ACCEPTED - uncontained
    assert stale == set(), (
        f"accepted as exposures but now classified as contained; remove them: {stale}"
    )


def test_no_uncontained_route_is_ungated() -> None:
    """Today's posture, stated so that changing it is visible in a diff.

    `UNCONTAINED_ACCEPTED` is empty: every route that reaches outside this
    process requires the operator key. Re-opening one is a decision somebody
    makes on purpose, and this test is where they record it.
    """
    assert UNCONTAINED_ACCEPTED == set(), (
        "a route that reaches outside this process has been left ungated. If that is "
        "deliberate, say why here and in the comment on UNCONTAINED_ACCEPTED — and "
        "check the reason, rather than writing a plausible one. The four quota routes "
        "were left open on the reason that the dashboard called them, and nothing did: "
        f"{UNCONTAINED_ACCEPTED}"
    )


def test_the_quota_routes_left_the_reviewed_list_when_they_were_gated() -> None:
    """The W3 R4 remainder, held in place the way #34's email routes are.

    Each spent a metered third-party allowance on the operator's credentials, at a
    volume the caller chose, from an unauthenticated request.
    """
    for endpoint in (
        "api_alpaca_packet",
        "api_tradier_stress_packet",
        "api_atrox_packet",
        "api_blockscout_onchain_packet",
    ):
        assert endpoint not in REVIEWED_UNGUARDED_EFFECTS
        assert endpoint not in UNCONTAINED_ACCEPTED
        assert endpoint in server.AUTHORITY_ENDPOINTS


def test_the_blockscout_packet_is_gated_on_its_get_route_too() -> None:
    """It answers GET as well as POST, and the effect does not depend on the method.

    The POST inventory above cannot see this one, so it is asserted by name: a
    quota spent through a GET is spent just the same.
    """
    rule = next(
        r for r in server.app.url_map.iter_rules()
        if r.endpoint == "api_blockscout_onchain_packet"
    )
    assert "GET" in (rule.methods or set())
    response = server.app.test_client().get("/api/atrox/blockscout/onchain-packet?chain=1")
    assert response.status_code in (401, 403)


def test_a_gated_route_is_not_also_listed_as_ungated() -> None:
    assert REVIEWED_UNGUARDED.isdisjoint(server.AUTHORITY_ENDPOINTS)


def test_the_email_routes_left_the_reviewed_list_when_they_were_gated() -> None:
    """The regression #34 fixed, held in place."""
    for endpoint in ("api_email_test", "api_test_email"):
        assert endpoint not in REVIEWED_UNGUARDED_EFFECTS
        assert endpoint in server.AUTHORITY_ENDPOINTS


def test_every_declared_effect_is_one_the_kernel_knows() -> None:
    """The classification and the frozen taxonomy are one vocabulary.

    These were plain strings when the sweep was written, because aureon pinned a
    kernel that predated `cannae_kernel.effects` and there was no tag to reach it
    with. A local string cannot be mistyped into a name the other repositories
    recognise — it just quietly becomes a category of one.
    """
    known = set(ExternalEffect)
    for endpoint, (effects, _) in REVIEWED_UNGUARDED_EFFECTS.items():
        unknown = set(effects) - known
        assert unknown == set(), f"{endpoint} declares effects the kernel does not know: {unknown}"


def test_an_uncontained_route_declares_at_least_one_kernel_effect() -> None:
    """`UNCONTAINED_ACCEPTED` and the effect declarations must agree on which routes reach out."""
    for endpoint in UNCONTAINED_ACCEPTED:
        effects, reason = REVIEWED_UNGUARDED_EFFECTS[endpoint]
        assert effects, f"{endpoint} is an accepted exposure but declares no effect: {reason}"

def test_dashboard_serves_only_published_pages(tmp_path, monkeypatch):
    # The dashboard root also holds private runtime files in local installations.
    (tmp_path / "index.html").write_text("public dashboard")
    (tmp_path / "operator-private.txt").write_text("private fixture")
    monkeypatch.setattr(server, "THIS_DIR", str(tmp_path))
    client = server.app.test_client()
    assert "static" not in server.app.view_functions
    assert client.get("/operator-private.txt").status_code == 404
    assert client.get("/portfolio").data == b"public dashboard"
    assert client.get("/index.html").data == b"public dashboard"


def test_thifur_approval_claims_only_the_reviewed_signal(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    client = server.app.test_client()
    monkeypatch.setenv("AUREON_ADMIN_KEY", KEY)
    monkeypatch.setitem(server.aureon_state, "halt_active", False)
    headers = {"X-Admin-Key": KEY}
    signal = SimpleNamespace(signal_id="reviewed", caom_approved=False)
    engine = Mock()
    engine.session_report.return_value = {}
    monkeypatch.setattr(server, "_pending_signal", signal)
    monkeypatch.setattr(server, "_thifur_h_session", engine)
    def decide(approved, signal_id):
        return client.post("/api/thifur-h/approve", headers=headers,
                           json={"approved": approved, "signal_id": signal_id})

    assert decide("false", "reviewed").status_code == 400
    assert decide(True, "superseded").status_code == 409
    engine.process_signal.assert_not_called()

    def process(claimed):
        assert claimed is signal
        assert decide(True, "reviewed").status_code == 409
        return {"result": "fixture"}

    engine.process_signal.side_effect = process
    assert decide(True, "reviewed").status_code == 200
    engine.process_signal.assert_called_once_with(signal)
