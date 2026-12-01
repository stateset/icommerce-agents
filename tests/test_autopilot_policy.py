"""What the brand's policy lets the autopilot do without a person."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from merchant_agent.types import ChangeItem, ChangeKind, StagedChange

from engine_backend.autopilot import (
    AUTOPILOT_PRINCIPAL,
    AutopilotPolicy,
    AutopilotPolicyError,
    evaluate,
    load_policy,
)

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "autopilot.example.json"

RULES = {
    "inventory_action": {"max_units": 100},
    "price_update": {"max_change_pct": 10},
    "listing_update": {"fields": ["description"]},
}


def _policy(**overrides) -> AutopilotPolicy:
    return AutopilotPolicy.model_validate(
        {"brief": "Look after the store.", "rules": RULES} | overrides
    )


def _change(kind: ChangeKind, *items: tuple) -> StagedChange:
    return StagedChange(
        change_id="c1",
        kind=kind,
        summary="s",
        items=[ChangeItem(target=t, field=f, before=b, after=a) for t, f, b, a in items],
        created_at=datetime.now(UTC),
        created_by=AUTOPILOT_PRINCIPAL,
    )


def _verdict(change: StagedChange, policy: AutopilotPolicy | None = None, *, known: bool = True):
    return evaluate(policy or _policy(), change, has_inventory_item=lambda _: known)


INV, PRICE, LISTING = (
    ChangeKind.INVENTORY_ACTION,
    ChangeKind.PRICE_UPDATE,
    ChangeKind.LISTING_UPDATE,
)


@pytest.mark.parametrize(
    ("change", "allowed", "reason"),
    [
        (_change(INV, ("TENT", "stock", 10, 50)), True, ""),
        (_change(INV, ("TENT", "stock", 10, 110)), True, ""),
        (_change(INV, ("TENT", "stock", 10, 210)), False, "100"),
        (_change(INV, ("TENT", "status", "active", "paused")), False, "paus"),
        (_change(INV, ("TENT", "stock", 10, 5)), False, "lower"),
        (_change(PRICE, ("TENT", "price", "100.00", "92.00")), True, ""),
        (_change(PRICE, ("TENT", "price", "100.00", "85.00")), False, "10"),
        (_change(PRICE, ("TENT", "price", "100.00", "105.00")), False, "increase"),
        (_change(PRICE, ("TENT", "price", "abc", "90.00")), False, "current price"),
        (_change(PRICE, ("TENT", "price", None, "90.00")), False, "current price"),
        (_change(PRICE, ("TENT", "price", "0", "90.00")), False, "current price"),
        (_change(LISTING, ("TENT", "description", "a", "b")), True, ""),
        (_change(LISTING, ("TENT", "unit_cost", 1, 2)), False, "unit_cost"),
        (
            _change(
                LISTING, ("TENT", "description", "a", "b"), ("TENT", "filter_rating", "a", "b")
            ),
            False,
            "filter_rating",
        ),
        (_change(ChangeKind.PROMOTION, ("TENT", "price", "100.00", "95.00")), False, "never"),
        (_change(ChangeKind.CAMPAIGN, ("Spring", "budget", None, 10)), False, "never"),
        (_change(INV), False, "no items"),
    ],
)
def test_each_change_is_allowed_or_held_with_a_reason(change, allowed, reason):
    verdict = _verdict(change)

    assert verdict.allowed is allowed, verdict.reason
    assert reason in verdict.reason


def test_a_price_rise_is_allowed_only_when_the_policy_says_so():
    policy = _policy(rules={"price_update": {"max_change_pct": 10, "allow_increase": True}})

    assert _verdict(_change(PRICE, ("TENT", "price", "100.00", "105.00")), policy).allowed


def test_a_kind_the_policy_does_not_list_is_held():
    policy = _policy(rules={"inventory_action": {"max_units": 5}})

    verdict = _verdict(_change(PRICE, ("TENT", "price", "100.00", "99.00")), policy)

    assert not verdict.allowed and "not in the policy" in verdict.reason


def test_a_restock_of_a_sku_with_no_inventory_record_is_held():
    verdict = _verdict(_change(INV, ("NEW", "stock", 0, 10)), known=False)

    assert not verdict.allowed and "inventory record" in verdict.reason


def test_the_digest_follows_the_policy():
    assert _policy().digest == _policy().digest
    assert _policy().digest != _policy(daily_limit=3).digest


# -- Loading ---------------------------------------------------------------------------


def _load(tmp_path, body: dict):
    path = tmp_path / "autopilot.json"
    path.write_text(json.dumps(body))
    return load_policy(str(path), max_price_delta_pct=20.0, max_restock_quantity=500)


def test_no_file_and_a_disabled_file_mean_no_autopilot(tmp_path):
    assert load_policy(None, max_price_delta_pct=20.0, max_restock_quantity=500) is None
    assert _load(tmp_path, {"enabled": False, "brief": "x", "rules": RULES}) is None


def test_the_example_policy_loads():
    policy = load_policy(str(EXAMPLE), max_price_delta_pct=20.0, max_restock_quantity=500)

    assert policy is not None and policy.rules.inventory_action is not None


@pytest.mark.parametrize(
    ("body", "named"),
    [
        ({"brief": "x", "rules": RULES, "surprise": 1}, "surprise"),
        ({"brief": "x", "rules": {"promotion": {"max_discount_pct": 5}}}, "promotion"),
        ({"brief": "x", "rules": {"campaign": {}}}, "campaign"),
        ({"brief": "x", "rules": {"price_update": {"max_change_pct": 25}}}, "20"),
        ({"brief": "x", "rules": {"inventory_action": {"max_units": 501}}}, "500"),
        ({"brief": "x", "rules": RULES, "interval_minutes": 3}, "interval_minutes"),
        ({"brief": "x", "rules": {"listing_update": {"fields": ["unit_cost"]}}}, "fields"),
        ({"brief": "x", "rules": {"listing_update": {"fields": []}}}, "fields"),
        ({"brief": "", "rules": RULES}, "brief"),
        ({"brief": "x", "rules": {}}, "rules"),
    ],
)
def test_a_policy_that_is_wrong_is_refused_and_says_where(tmp_path, body, named):
    with pytest.raises(AutopilotPolicyError, match=named):
        _load(tmp_path, body)


def test_a_missing_or_unreadable_file_is_refused(tmp_path):
    with pytest.raises(AutopilotPolicyError, match="not found"):
        load_policy(str(tmp_path / "nope.json"), max_price_delta_pct=20.0, max_restock_quantity=500)
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(AutopilotPolicyError, match="JSON"):
        load_policy(str(bad), max_price_delta_pct=20.0, max_restock_quantity=500)
