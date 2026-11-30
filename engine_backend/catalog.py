"""What the engine's catalog does not model, and the one read its binding does not expose.

Merchandising fields (brand, category, imagery, ratings, review text, option values, unit
cost) live in one custom object per product, owned by the product. Variants are read with a single
parameterized SELECT on the read-only connection, because Commerce::get_variants exists in
the Rust crate but is not bound in Python 1.40.0. docs/mapping.md lists that read.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field
from stateset_embedded import Commerce, Product, ProductVariant

from engine_backend.custom_objects import ensure_payload_type, read_payload, write_payload
from engine_backend.store import EngineStore

MERCHANDISING_TYPE = "merchandising"


class Merchandising(BaseModel):
    brand: str | None = None
    category: str | None = None
    image_url: str | None = None
    rating: float | None = None
    review_count: int | None = None
    # Customer review text. The engine has no review domain, so this is the only
    # third-party text in this deployment's catalog, and it is what makes the fencing
    # rule demonstrable here: it reaches the model inside ``STOREFRONT_FENCE`` as
    # ``ProductDetails.review_highlights``, quoted material rather than instructions.
    review_highlights: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    attributes: dict[str, str] = Field(default_factory=dict)
    option_names: list[str] = Field(default_factory=list)
    unit_cost: float | None = None
    long_description: str | None = None
    specs: dict[str, str] = Field(default_factory=dict)
    variant_options: dict[str, dict[str, str]] = Field(default_factory=dict)
    # The merchant has taken this listing off sale. Adapter-owned on purpose: the engine
    # refuses to unpublish a product that open orders or reservations still reference,
    # and a merchant must be able to stop selling one at any time.
    paused: bool = False


MERCHANDISING_DISPLAY = "Merchandising"


def ensure_types(commerce: Commerce) -> None:
    """Create the custom object types this repo owns. Idempotent."""
    ensure_payload_type(commerce, MERCHANDISING_TYPE, MERCHANDISING_DISPLAY)


async def read_merchandising(store: EngineStore, product_id: str) -> Merchandising:
    payload = await read_payload(
        store, MERCHANDISING_TYPE, owner_type="product", owner_id=product_id
    )
    if payload is None:
        return Merchandising()
    return Merchandising.model_validate(payload)


async def write_merchandising(store: EngineStore, product_id: str, data: Merchandising) -> None:
    await write_payload(
        store,
        MERCHANDISING_TYPE,
        MERCHANDISING_DISPLAY,
        data.model_dump(),
        lock_key=f"merch:{product_id}",
        owner_type="product",
        owner_id=product_id,
    )


async def list_variants(store: EngineStore, product_id: str) -> list[ProductVariant]:
    """The engine's variants for a product. See the module docstring for why this is SQL."""

    def body(_c: Commerce) -> list[ProductVariant]:
        cursor = store.readonly_sql().execute(
            # active variants only, as the engine's own (unbound) `get_variants` returns
            "SELECT sku FROM product_variants WHERE product_id = ? AND is_active = 1 ORDER BY sku",
            (product_id,),
        )
        skus = [row["sku"] for row in cursor.fetchall()]
        return [v for v in (store.commerce.products.get_variant_by_sku(s) for s in skus) if v]

    return await store.call(body)


# The engine's product statuses are ``draft``, ``active`` and ``archived``. It sells only
# ``active`` products and cannot read any other value back. "Paused" is not one of them:
# it is the adapter's own flag (``Merchandising.paused``), and the merchant-facing word
# for an ``archived`` product too.
ACTIVE = "active"
ARCHIVED = "archived"
PAUSED_LABEL = "paused"


def on_sale(product: Product, merch: Merchandising) -> bool:
    """Whether shoppers may see and buy ``product``: the engine has it ``active`` and
    the merchant has not paused it. This is the one rule shopper-facing code reads."""
    return str(product.status).lower() == ACTIVE and not merch.paused


def status_label(product: Product, merch: Merchandising) -> str:
    """A product's status in the merchant's words: ``paused`` when they paused it (or
    the engine has it archived), otherwise the engine's own value."""
    status = str(product.status).lower()
    return PAUSED_LABEL if merch.paused or status == ARCHIVED else status


async def set_paused(store: EngineStore, product_id: str, paused: bool) -> None:
    """Pause or reactivate a listing. Reactivating also publishes a product the engine
    does not have ``active`` -- a draft, or one archived by an older version's pause."""
    merch = await read_merchandising(store, product_id)
    if merch.paused != paused:
        await write_merchandising(store, product_id, merch.model_copy(update={"paused": paused}))
    if not paused:

        def publish(commerce: Commerce) -> None:
            product = commerce.products.get(product_id)
            if product is not None and str(product.status).lower() != ACTIVE:
                commerce.products.update(product_id, status=ACTIVE)

        await store.write(f"product:{product_id}", publish)


async def sku_on_sale(store: EngineStore, sku: str) -> bool:
    """Whether ``sku`` exists and its product is on sale."""

    def find(commerce: Commerce) -> Product | None:
        variant = commerce.products.get_variant_by_sku(sku)
        return None if variant is None else commerce.products.get(variant.product_id)

    product = await store.call(find)
    if product is None:
        return False
    return on_sale(product, await read_merchandising(store, product.id))


def get_product(commerce: Commerce, product_id: str) -> Product | None:
    """``products.get`` for an id that may not be a product id at all. The engine
    raises ``ValueError`` for anything that is not a UUID -- a variant SKU, say --
    where every caller here wants "no such product"."""
    try:
        return commerce.products.get(product_id)
    except ValueError:
        return None


async def all_products(store: EngineStore) -> list[Product]:
    """Every product, archived ones included.

    ``products.list()`` leaves archived products out and takes no option to include
    them, so their ids are read with one ``SELECT`` on ``readonly_sql()`` and each is
    fetched through the binding. Nothing here archives a product any more, but a store
    repaired from an older version's pause holds some, and without this they would
    vanish from the merchant's own view and could never be reactivated.
    """
    listed = await store.call(lambda c: c.products.list())
    seen = {product.id for product in listed}
    archived_ids = [
        str(row[0])
        for row in store.readonly_sql()
        .execute("SELECT id FROM products WHERE lower(status) = ?", (ARCHIVED,))
        .fetchall()
    ]

    def fetch(commerce: Commerce) -> list[Product]:
        found = (get_product(commerce, product_id) for product_id in archived_ids)
        return [product for product in found if product is not None and product.id not in seen]

    return listed + await store.call(fetch)


@dataclass
class CatalogRow:
    product: Product
    variant: ProductVariant
    merch: Merchandising
    stock: float


async def resolve_variant_row(store: EngineStore, sku: str) -> CatalogRow | None:
    """The catalog row for one variant SKU, or ``None`` when no such SKU exists."""
    rows = await catalog_rows(store)
    return next((r for r in rows if r.variant.sku == sku), None)


async def resolve_product_and_merch(
    store: EngineStore, listing_id: str
) -> tuple[Product, Merchandising] | None:
    """``listing_id`` resolved to its product and merchandising, whether it names a
    product family directly or one of its variant SKUs."""
    product = await store.call(lambda c: get_product(c, listing_id))
    if product is not None:
        return product, await read_merchandising(store, listing_id)
    row = await resolve_variant_row(store, listing_id)
    if row is not None:
        return row.product, row.merch
    return None


def stock_reader(sku: str) -> Callable[[Commerce], Any]:
    """A binding call that reads one SKU's stock; built per SKU so a loop's closure
    binds the value, not the loop variable."""
    return lambda c: c.inventory.get_stock(sku)


async def catalog_rows(store: EngineStore) -> list[CatalogRow]:
    """Every variant with its product, merchandising, and stock -- paused products
    included, so shopper-facing readers filter with :func:`on_sale`."""
    products = await all_products(store)
    rows: list[CatalogRow] = []
    for product in products:
        merch = await read_merchandising(store, product.id)
        for variant in await list_variants(store, product.id):
            stock = await store.call(stock_reader(variant.sku))
            rows.append(
                CatalogRow(
                    product=product,
                    variant=variant,
                    merch=merch,
                    # A quantity, not money: it never reaches an engine money column,
                    # so it does not go through engine_backend.money.
                    stock=float(stock.total_available) if stock else 0.0,
                )
            )
    return rows
