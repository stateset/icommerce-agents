"""The autopilot's policy: what a brand lets the merchant agent do without a person.

The merchant agent proposes changes; a person approves them. A brand that wants to run
unattended writes a policy file (``ICOMMERCE_AUTOPILOT_FILE``) listing the kinds of
change, and the size of each, that may be approved without a person. :func:`evaluate`
is that decision, and it is deliberately not the model's: it is a fixed check the host
runs after the agent's turn has ended. Anything the policy does not allow is held and
waits for a person exactly as it does without an autopilot.

Promotions and campaigns are never allowed. A promotion writes a lasting price and
nothing ends it (``docs/enforcement.md``), so it always needs a person.
``docs/autopilot.md`` is the operator's guide.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal, NamedTuple

from merchant_agent.types import ChangeItem, ChangeKind, StagedChange
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

AUTOPILOT_FILE_ENV = "ICOMMERCE_AUTOPILOT_FILE"
# Stamped as `created_by` on what the agent staged during a run and as `applied_by`
# on what the policy applied, so the audit trail shows which changes no person approved.
AUTOPILOT_PRINCIPAL = "service:autopilot"
MIN_INTERVAL_MINUTES = 5

ListingField = Literal["description", "image_url", "category", "brand", "labels"]


class AutopilotPolicyError(ValueError):
    """The configured policy file is missing, unparseable or invalid."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InventoryRule(_Strict):
    max_units: int = Field(ge=1)


class PriceRule(_Strict):
    max_change_pct: float = Field(gt=0)
    allow_increase: bool = False


class ListingRule(_Strict):
    fields: list[ListingField] = Field(min_length=1)


class Rules(_Strict):
    inventory_action: InventoryRule | None = None
    price_update: PriceRule | None = None
    listing_update: ListingRule | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> Rules:
        if not (self.inventory_action or self.price_update or self.listing_update):
            raise ValueError("rules must allow at least one kind of change")
        return self


class AutopilotPolicy(_Strict):
    enabled: bool = True
    brief: str = Field(min_length=1, max_length=2000)
    interval_minutes: int = Field(default=0, ge=0)
    daily_limit: int = Field(default=20, ge=1)
    max_open_changes: int = Field(default=10, ge=1)
    rules: Rules

    @model_validator(mode="after")
    def _interval(self) -> AutopilotPolicy:
        if 0 < self.interval_minutes < MIN_INTERVAL_MINUTES:
            raise ValueError(
                f"interval_minutes must be 0 (on demand) or at least {MIN_INTERVAL_MINUTES}"
            )
        return self

    @property
    def digest(self) -> str:
        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


def load_policy(
    path: str | None, *, max_price_delta_pct: float, max_restock_quantity: int
) -> AutopilotPolicy | None:
    """The policy in ``path``, or ``None`` when there is no autopilot.

    The two limits are the guardrails the backend enforces on every staged change; a
    policy can only narrow them.
    """
    if not path:
        return None
    file = Path(path)
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise AutopilotPolicyError(f"autopilot policy file not found: {path}") from error
    except (OSError, json.JSONDecodeError) as error:
        raise AutopilotPolicyError(
            f"autopilot policy file is not readable JSON: {error}"
        ) from error
    try:
        policy = AutopilotPolicy.model_validate(raw)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in issue['loc']) or 'policy'}: {issue['msg']}"
            for issue in error.errors()
        )
        raise AutopilotPolicyError(f"autopilot policy is invalid: {problems}") from error
    if not policy.enabled:
        return None
    price, stock = policy.rules.price_update, policy.rules.inventory_action
    if price is not None and price.max_change_pct > max_price_delta_pct:
        raise AutopilotPolicyError(
            f"autopilot policy is invalid: rules.price_update.max_change_pct cannot exceed "
            f"the {max_price_delta_pct:g}% limit every price change already has"
        )
    if stock is not None and stock.max_units > max_restock_quantity:
        raise AutopilotPolicyError(
            f"autopilot policy is invalid: rules.inventory_action.max_units cannot exceed "
            f"the {max_restock_quantity}-unit limit every restock already has"
        )
    return policy


class Verdict(NamedTuple):
    allowed: bool
    reason: str


def _hold(reason: str) -> Verdict:
    return Verdict(False, reason)


def _number(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _inventory(rule: InventoryRule, item: ChangeItem, known: Callable[[str], bool]) -> str | None:
    if item.field == "status":
        return "pausing or reactivating a product needs a person"
    if item.field != "stock":
        return f"an inventory change to '{item.field}' needs a person"
    before, after = _number(item.before), _number(item.after)
    if before is None or after is None:
        return f"the stock figures for {item.target} are not numbers"
    added = after - before
    if added <= 0:
        return f"a change that would lower or leave the stock of {item.target} needs a person"
    if added > rule.max_units:
        return (
            f"restock of {added:f} units on {item.target} is over the policy's "
            f"{rule.max_units}-unit limit"
        )
    if not known(item.target):
        return f"{item.target} has no inventory record yet; creating one needs a person"
    return None


def _price(rule: PriceRule, item: ChangeItem) -> str | None:
    if item.field != "price":
        return f"a price change to '{item.field}' needs a person"
    before, after = _number(item.before), _number(item.after)
    if before is None or before <= 0:
        return f"{item.target} has no usable current price to measure the change against"
    if after is None or after <= 0:
        return f"the new price for {item.target} is not a positive amount"
    if after > before and not rule.allow_increase:
        return f"a price increase on {item.target} needs a person"
    moved = abs(after - before) / before * 100
    if moved > Decimal(str(rule.max_change_pct)):
        return (
            f"price move of {moved:.1f}% on {item.target} is over the policy's "
            f"{rule.max_change_pct:g}% limit"
        )
    return None


def _listing(rule: ListingRule, item: ChangeItem) -> str | None:
    if item.field not in rule.fields:
        return f"a change to '{item.field}' on {item.target} needs a person"
    return None


def evaluate(
    policy: AutopilotPolicy,
    change: StagedChange,
    *,
    has_inventory_item: Callable[[str], bool],
) -> Verdict:
    """Whether ``change`` may be approved without a person. Every item must qualify."""
    if change.kind in (ChangeKind.PROMOTION, ChangeKind.CAMPAIGN):
        return _hold(f"a {change.kind.value} is never applied without a person")
    if not change.items:
        return _hold("the change has no items to check")
    rules = policy.rules
    check: Callable[[ChangeItem], str | None]
    if change.kind is ChangeKind.INVENTORY_ACTION and rules.inventory_action is not None:
        stock_rule = rules.inventory_action
        check = lambda item: _inventory(stock_rule, item, has_inventory_item)  # noqa: E731
    elif change.kind is ChangeKind.PRICE_UPDATE and rules.price_update is not None:
        price_rule = rules.price_update
        check = lambda item: _price(price_rule, item)  # noqa: E731
    elif change.kind is ChangeKind.LISTING_UPDATE and rules.listing_update is not None:
        listing_rule = rules.listing_update
        check = lambda item: _listing(listing_rule, item)  # noqa: E731
    else:
        return _hold(f"{change.kind.value} is not in the policy")
    for item in change.items:
        problem = check(item)
        if problem is not None:
            return _hold(problem)
    return Verdict(True, "inside the policy")
