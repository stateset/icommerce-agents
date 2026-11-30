"""The deployer's own store, as one JSON file.

Without ``ICOMMERCE_STORE_FILE`` a new database is seeded with the fictional ACME Supply
catalog in ``seed.py``. With it, a new database is seeded from that file instead: its
products, stock, policies and customers, under its brand name. ``docs/make-it-yours.md``
walks through it and ``examples/store.example.json`` is a complete one.

The file is read when a store is first seeded and is not watched afterwards. Once a
database has products in it the file is not applied again, so later changes go through
the merchant agent's staged changes like any other edit to a live store.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from engine_backend.catalog import Merchandising

STORE_FILE_ENV = "ICOMMERCE_STORE_FILE"
DEFAULT_BRAND_NAME = "ACME Supply"
# Demo authentication signs every visitor in as this one customer, and the shopping MCP
# server acts for it by default, so every seeded store has it.
DEMO_SHOPPER_EMAIL = "rowan@example.invalid"


class StoreFileError(ValueError):
    """The configured store file is missing, unparseable or invalid."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VariantSpec(_Strict):
    sku: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1)
    price: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    stock: int = Field(default=0, ge=0)


class ProductSpec(_Strict):
    name: str = Field(min_length=1)
    description: str = ""
    variants: list[VariantSpec] = Field(min_length=1)
    merch: Merchandising = Field(default_factory=Merchandising)


class PolicySpec(_Strict):
    policy_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    body: str = Field(min_length=1)
    category: str | None = None


class CustomerSpec(_Strict):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+$")
    first_name: str = Field(min_length=1)
    last_name: str = Field(min_length=1)


class StoreFile(_Strict):
    brand_name: str = Field(default=DEFAULT_BRAND_NAME, min_length=1)
    products: list[ProductSpec] = Field(min_length=1)
    policies: list[PolicySpec] = Field(default_factory=list)
    customers: list[CustomerSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _identifiers_are_unique(self) -> StoreFile:
        for what, values in (
            ("sku", [v.sku for p in self.products for v in p.variants]),
            ("policy_id", [p.policy_id for p in self.policies]),
            ("customer email", [c.email for c in self.customers]),
        ):
            repeated = sorted({value for value in values if values.count(value) > 1})
            if repeated:
                raise ValueError(f"{what} appears more than once: {', '.join(repeated)}")
        return self


def load_store_file(path: str | Path) -> StoreFile:
    """Read and validate ``path``, or raise :class:`StoreFileError` naming it and why."""
    path = Path(path)
    if not path.is_file():
        raise StoreFileError(f"store file {path} does not exist")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise StoreFileError(f"store file {path} is not valid JSON: {error}") from error
    try:
        return StoreFile.model_validate(document)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in issue['loc']) or 'file'}: {issue['msg']}"
            for issue in error.errors()
        )
        raise StoreFileError(f"store file {path} is invalid: {problems}") from error


def configured_store_file(environ: Mapping[str, str] | None = None) -> StoreFile | None:
    """The store file ``ICOMMERCE_STORE_FILE`` names, or ``None`` when it is unset."""
    path = (os.environ if environ is None else environ).get(STORE_FILE_ENV, "").strip()
    return load_store_file(path) if path else None


def brand_name(environ: Mapping[str, str] | None = None) -> str:
    """The name both agents speak for: the store file's, or ACME Supply's."""
    store_file = configured_store_file(environ)
    return store_file.brand_name if store_file else DEFAULT_BRAND_NAME
