"""Starter catalogue: the scraped products in apps/shop/data/catalog.json.

Used by the `import_shop_catalog` management command and by the superadmin
shop console ("Import starter catalogue"), so both behave the same way.

Once imported, products are ordinary database rows: the superadmin edits,
hides or deletes them like any other product, and the storefront serves them.

Safety rules:
- By default only categories and products that do not exist yet (matched by
  slug) are created. Prices, photos, stock and text the superadmin has edited
  are never overwritten.
- `overwrite=True` refreshes names, descriptions and specs from the file;
  prices are only reset when `prices=True` as well. Not exposed in the UI.
- Photos are filled in only where a product or category has none, so uploaded
  photos are never replaced.
- Everything runs in one transaction; `dry_run=True` rolls it back.
"""
import json
from dataclasses import asdict, dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from django.db import transaction
from django.db.models import Q

from apps.shop.cache import bump_catalog_version
from apps.shop.models import Category, Product

DATA_FILE = Path(__file__).resolve().parents[1] / "data" / "catalog.json"


@lru_cache(maxsize=1)
def load_catalog() -> dict:
    """The starter catalogue as {"categories": [...], "products": [...]}. Read once per process."""
    return json.loads(DATA_FILE.read_text(encoding="utf-8"))


@dataclass
class ImportResult:
    categories_created: int = 0
    products_created: int = 0
    products_updated: int = 0
    photos_filled: int = 0
    dry_run: bool = False

    @property
    def changed(self) -> bool:
        return bool(self.categories_created or self.products_created or self.products_updated or self.photos_filled)

    def as_dict(self) -> dict:
        return {**asdict(self), "changed": self.changed}


def catalog_status() -> dict:
    """How much of the starter catalogue is already in the database (and therefore editable)."""
    data = load_catalog()
    product_slugs = [p["slug"] for p in data["products"]]
    category_slugs = [c["slug"] for c in data["categories"]]
    category_names = [c["name"] for c in data["categories"]]
    present = set(Product.objects.filter(slug__in=product_slugs).values_list("slug", flat=True))
    live = Product.objects.filter(slug__in=product_slugs, is_active=True).count()
    categories_present = Category.objects.filter(Q(slug__in=category_slugs) | Q(name__in=category_names)).count()
    return {
        "products_total": len(product_slugs),
        "products_in_shop": len(present),
        "products_live": live,
        "products_missing": len(product_slugs) - len(present),
        "categories_total": len(category_slugs),
        "categories_missing": len(category_slugs) - categories_present,
        "shop_product_count": Product.objects.count(),
    }


def import_catalog(*, overwrite: bool = False, prices: bool = False, dry_run: bool = False) -> ImportResult:
    data = load_catalog()
    result = ImportResult(dry_run=dry_run)

    with transaction.atomic():
        first_photo: dict[str, str] = {}
        for item in data["products"]:
            if item.get("image"):
                first_photo.setdefault(item["category_slug"], item["image"])

        categories: dict[str, Category] = {}
        for spec in data["categories"]:
            # Match by slug, or by name: names are unique, so a category the
            # superadmin created by hand with the same name is reused, not duplicated.
            category = (
                Category.objects.filter(slug=spec["slug"]).first()
                or Category.objects.filter(Q(name__iexact=spec["name"])).first()
            )
            if category is None:
                category = Category(
                    slug=spec["slug"], name=spec["name"], description=spec.get("description", "")[:320],
                    featured_brands=spec.get("featured_brands", []), sort_order=spec.get("sort_order", 0),
                    image=first_photo.get(spec["slug"], ""),
                )
                if not dry_run:
                    category.save()
                result.categories_created += 1
            elif not category.image and first_photo.get(spec["slug"]):
                category.image = first_photo[spec["slug"]]
                if not dry_run:
                    category.save(update_fields=["image"])
                result.photos_filled += 1
            categories[spec["slug"]] = category

        for item in data["products"]:
            text = {
                "name": item["name"][:255],
                "brand": item.get("brand", "")[:120],
                "summary": item.get("summary", "")[:200],
                "long_description": item.get("long_description", ""),
                "details": item.get("details", []),
                "materials": item.get("in_box", []),
                "specs_sheet": item.get("specs_sheet", {}),
                "warranty": item.get("warranty", "")[:120],
            }
            money = {
                "price": Decimal(str(item["price"])),
                "compare_at_price": Decimal(str(item["compare_at_price"])) if item.get("compare_at_price") else None,
            }
            product = Product.objects.filter(slug=item["slug"]).first()
            if product is None:
                product = Product(
                    slug=item["slug"], category=categories[item["category_slug"]], currency="KES",
                    track_stock=False, stock_quantity=0, is_active=True,
                    is_featured=bool(item.get("is_featured")), is_trending=bool(item.get("is_trending")),
                    sort_order=item.get("sort_order", 0),
                    image=item.get("image", ""), hover_image=item.get("hover_image", ""),
                    **text, **money,
                )
                if not dry_run:
                    product.save()
                result.products_created += 1
                continue
            if overwrite:
                for key, value in {**text, **(money if prices else {})}.items():
                    setattr(product, key, value)
                if not dry_run:
                    product.save()
                result.products_updated += 1
            if not product.image and item.get("image"):
                product.image = item["image"]
                product.hover_image = product.hover_image or item.get("hover_image", "")
                if not dry_run:
                    product.save(update_fields=["image", "hover_image"])
                result.photos_filled += 1

        if dry_run:
            transaction.set_rollback(True)

    if not dry_run and result.changed:
        bump_catalog_version()
    return result
