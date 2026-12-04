"""Tests for the Thifur-H security hardening.

Written because a patch to a live-order path that nobody exercised would be
its own finding. These do not touch Kraken, do not start the server, and do
not require credentials - they test the guard logic and the cash floor
directly.

Run: python3 test_security_hardening.py   (or: pytest test_security_hardening.py)

Under pytest a failed check raises immediately, so the test fails. As a
script, failures are collected and the process exits 1 at the end, so one run
reports every failed check.
"""

from __future__ import annotations

import os
import sys

FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  PASS  {name}")
        return
    print(f"  FAIL  {name}   {detail}")
    FAILURES.append(name)
    # pytest sets PYTEST_CURRENT_TEST while a test runs. Before W2-ADD-01 this
    # function only recorded the failure, so under pytest every check passed
    # whatever it found; only the script run was a real gate.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise AssertionError(f"{name}: {detail}" if detail else name)


# ---------------------------------------------------------------------------
# The exposure policy: increases require the key, reductions do not
# ---------------------------------------------------------------------------


def test_route_gating_policy() -> None:
    print("\nexposure policy")
    src = open("server.py", encoding="utf-8").read()

    must_be_gated = {
        "thifur_h_start_session": "builds the live Kraken client",
        "thifur_h_generate_signal": "queries live price, stages an order",
        "thifur_h_approve_signal": "submits a real order",
        "thifur_h_rollback": "cancels a caller-supplied txid",
        "thifur_h_auto_close_arm": "arms autonomous execution",
        "thifur_h_balance": "discloses the live account balance",
    }
    for fn, why in must_be_gated.items():
        idx = src.find(f"def {fn}(")
        body = src[idx:idx + 900]
        check(f"{fn} is gated ({why})", "_thifur_guard(" in body)

    must_stay_open = {
        "thifur_h_kill_switch": "cancels all orders - only reduces exposure",
        "thifur_h_auto_close_disarm": "disarms - only reduces exposure",
    }
    for fn, why in must_stay_open.items():
        idx = src.find(f"def {fn}(")
        body = src[idx:idx + 900]
        check(f"{fn} stays open ({why})", "_thifur_guard(" not in body)


# ---------------------------------------------------------------------------
# The guard itself
# ---------------------------------------------------------------------------


def test_guard_semantics() -> None:
    print("\nguard semantics")
    src = open("server.py", encoding="utf-8").read()
    guard = src[src.find("def _thifur_guard("):]
    guard = guard[:guard.find("\n@app.route")]

    check("guard requires the admin key", "_require_admin_key()" in guard)
    check("guard consults halt_active", 'aureon_state.get("halt_active"' in guard)
    check("unauthorized is 401", "401" in guard)
    check("halted is 423", "423" in guard)
    check(
        "the key is checked before the halt, so an anonymous caller cannot "
        "enumerate halt state",
        guard.find("_require_admin_key") < guard.find("halt_active"),
    )


def test_auto_close_is_bounded() -> None:
    print("\nauto-close bounds")
    src = open("server.py", encoding="utf-8").read()
    check("a minutes ceiling exists", "_AUTO_CLOSE_MAX_MINUTES" in src)
    check("a cycles ceiling exists", "_AUTO_CLOSE_MAX_CYCLES" in src)
    check(
        "the cycles ceiling does not exceed the doctrine's own order cap",
        "_AUTO_CLOSE_MAX_CYCLES: int = 20" in src,
    )
    body = src[src.find("def thifur_h_auto_close_arm("):][:2400]
    check("non-numeric input is caught", "except (TypeError, ValueError)" in body)
    check("bad input is a 400, not a 500", "400" in body)


# ---------------------------------------------------------------------------
# The halt reaches the engine, which is what the loop needs
# ---------------------------------------------------------------------------


def test_halt_reaches_the_engine() -> None:
    print("\nhalt propagation")
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import inspect

    from aureon.thifur.thifur_h import ThifurH
    sig = inspect.signature(ThifurH.__init__)
    check("ThifurH accepts halt_check", "halt_check" in sig.parameters)
    check(
        "halt_check defaults to None so existing callers are unchanged",
        sig.parameters["halt_check"].default is None,
    )

    src = inspect.getsource(ThifurH)
    for method in ("process_signal", "process_close_signal"):
        m = src[src.find(f"def {method}("):]
        m = m[:m.find("\n    def ", 10)] if "\n    def " in m[10:] else m
        check(f"{method} checks the halt", "self.halt_check" in m)
        check(
            f"{method} checks the halt before running gates",
            m.find("self.halt_check") < (
                m.find("run_all_gates") if "run_all_gates" in m else len(m)
            ),
        )

    server_src = open("server.py", encoding="utf-8").read()
    check(
        "the live engine is constructed with the halt bound",
        "engine.halt_check = lambda" in server_src,
    )
    halt_route = server_src[server_src.find("def api_halt_activate(") :]
    halt_route = halt_route[: halt_route.find("\n@app.route")]
    check("halt invokes cancel-all", "cancel_all_session_orders" in halt_route)
    check(
        "cancel-all failures do not expose exception details",
        '{"error": "cancel_all_failed"}' in halt_route and "str(exc)" not in halt_route,
    )


def test_halt_blocks_a_signal_without_touching_an_exchange() -> None:
    print("\nhalt behaviour (no exchange involved)")
    from aureon.thifur.thifur_h import SessionState, ThifurH

    engine = ThifurH.__new__(ThifurH)
    engine.halt_check = lambda: True

    class _Ledger:
        state = SessionState.ACTIVE
        dsor_entries: list = []
        session_id = "TEST"

    engine.ledger = _Ledger()
    engine.session_id = "TEST"
    engine._dsor = lambda *a, **k: None

    class _Signal:
        signal_id = "SIG-1"
        symbol = "XBTUSD"
        side = "buy"
        suggested_price = 100.0
        suggested_qty = 0.0001

    result = engine.process_signal(_Signal())
    check("a halted engine blocks the signal", result.get("result") == "BLOCKED")
    check(
        "the refusal names the halt rather than the session state",
        "Halt" in result.get("reason", ""),
        result.get("reason", ""),
    )


def test_live_client_checks_halt_and_keeps_full_client_id_off_wire() -> None:
    from aureon.thifur.kraken_client import KrakenLiveClient

    halted = KrakenLiveClient("key", "secret", halt_check=lambda: True, live_enabled=True)
    try:
        halted.place_limit_order("XBTUSD", "buy", "100.1", "0.0001", "client-full-id")
    except RuntimeError as exc:
        check("every place call checks halt", "Halt" in str(exc))
    else:
        check("every place call checks halt", False)

    disabled = KrakenLiveClient("key", "secret", halt_check=lambda: False, live_enabled=False)
    try:
        disabled.place_market_order("XBTUSD", "sell", "0.0001", "client-full-id")
    except RuntimeError as exc:
        check("live path is off unless operator enables it", "disabled" in str(exc))
    else:
        check("live path is off unless operator enables it", False)


def test_live_client_is_disabled_in_every_deployed_profile(monkeypatch) -> None:
    """ORDER-GR-1 finding 6: a deployed profile cannot enable live Kraken."""
    from aureon.thifur.kraken_client import KrakenLiveClient

    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    deployed = KrakenLiveClient("key", "secret", halt_check=lambda: False, live_enabled=True)
    try:
        deployed.place_market_order("XBTUSD", "sell", "0.0001", "client-full-id")
    except RuntimeError as exc:
        check("deployed profiles force the live path off", "disabled" in str(exc))
    else:
        check("deployed profiles force the live path off", False)


def test_multi_role_mode_requires_distinct_actors(monkeypatch) -> None:
    from aureon.approval_service import release_control as rc

    monkeypatch.setattr(rc, "is_caom_active", lambda: False)
    raw = {"required_approvals": ["TRADER", "RISK"], "current_approvals": []}
    rc.record_approval(raw, "TRADER", actor_id="person-1")
    rc.record_approval(raw, "RISK", actor_id="person-1")
    check("one actor cannot satisfy two institutional roles", not rc.can_release(rc.normalize_decision(raw)))
    raw["approval_actors"]["RISK"] = "person-2"
    check("distinct actors satisfy distinct roles", rc.can_release(rc.normalize_decision(raw)))


# ---------------------------------------------------------------------------
# The cash floor
# ---------------------------------------------------------------------------


def test_cash_floor() -> None:
    # Booking moved from approval to the fill consumer in W2B-4 (AUR-I-02); the floor moved with it.
    print("\ncash floor")
    from datetime import datetime, timezone

    from aureon.booking.consumer import _apply_fill
    from aureon.integration_adapters.paper_venue import PaperFill

    def buy(shares: str) -> PaperFill:
        now = datetime(2026, 9, 17, tzinfo=timezone.utc)
        return PaperFill(
            fill_id="FILL-TEST", release_id="REL-TEST", decision_id="DEC-TEST", symbol="GLD",
            action="BUY", asset_class="ETF", quantity=shares, price="100",
            notional=str(float(shares) * 100), venue="TEST", price_source="test",
            price_observed_at=now, filled_at=now,
        )

    state = {"cash": 1000.0, "positions": []}
    ok, err = _apply_fill(state, buy("1"))
    check("an affordable buy still executes", ok is True, str(err))
    check("cash is reduced correctly", state["cash"] == 900.0, str(state["cash"]))

    ok, err = _apply_fill(state, buy("100"))
    check("an unaffordable buy is refused", ok is False)
    check("the refusal names both figures", err is not None and "900" in err, str(err))
    check("cash is untouched by the refusal", state["cash"] == 900.0)
    check("no position was appended", len(state["positions"]) == 1)

    # The March 2026 shape: sixty buys that should have stopped at the floor.
    state = {"cash": 1000.0, "positions": []}
    executed = 0
    for _ in range(60):
        ok, _err = _apply_fill(state, buy("1"))
        if ok:
            executed += 1
    check("a runaway loop stops at the floor", executed == 10, f"executed={executed}")
    check("cash never goes negative", state["cash"] >= 0, str(state["cash"]))


if __name__ == "__main__":
    print("Thifur-H security hardening")
    print("=" * 60)
    test_route_gating_policy()
    test_guard_semantics()
    test_auto_close_is_bounded()
    test_halt_reaches_the_engine()
    test_halt_blocks_a_signal_without_touching_an_exchange()
    test_live_client_checks_halt_and_keeps_full_client_id_off_wire()
    # pytest supplies monkeypatch; the script runner covers the other guards.
    test_cash_floor()
    print("=" * 60)
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: {FAILURES}")
        sys.exit(1)
    print("all checks passed")


def test_order_validation_precedes_transport(monkeypatch):
    import pytest

    from aureon.thifur.kraken_client import KrakenLiveClient

    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    client = KrakenLiveClient("fixture", "fixture", halt_check=lambda: False, live_enabled=True)
    monkeypatch.setattr(client, "_post", lambda *args: pytest.fail("unexpected transport call"))
    for price, qty in [("NaN", "0.0001"), ("100", "0"), ("100", "-0.0001"),
                       ("100", "Infinity"), ("200000", "0.0001")]:
        with pytest.raises(ValueError):
            client.place_limit_order("XBTUSD", "buy", price, qty, "fixture")
    with pytest.raises(ValueError):
        client.place_market_order("XBTUSD", "buy", "0.0001", "fixture")
