"""Load the starter shop catalogue from apps/shop/data/catalog.json.

Safe to run more than once. By default it only creates categories and products
that do not exist yet, so prices, photos and stock the superadmin has edited
are never overwritten. Use --overwrite to refresh the text and specs from the
file (prices, stock and photos are still kept unless --prices is also given).

Photos: each product's image paths point at files the Netily frontend serves
under /shop-assets/products/catalog/. They are filled in on create and on any
later run where the product (or category) still has no photo, so photos
uploaded in the superadmin are never replaced.
"""
import json
from decimal import Decimal
from pathlib import Path

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.shop.cache import bump_catalog_version
from apps.shop.models import Category, Product

DATA_FILE = Path(__file__).resolve().parents[2] / "data" / "catalog.json"


class Command(BaseCommand):
    help = "Import the starter shop catalogue (idempotent; keeps admin edits by default)."

    def add_arguments(self, parser):
        parser.add_argument("--overwrite", action="store_true", help="Refresh names, descriptions and specs of existing products.")
        parser.add_argument("--prices", action="store_true", help="With --overwrite, also reset prices to the file.")
        parser.add_argument("--dry-run", action="store_true", help="Show what would change without saving.")

    def handle(self, *args, overwrite=False, prices=False, dry_run=False, **options):
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        created_c = created_p = updated_p = 0
        with transaction.atomic():
            first_photo = {}
            for item in data["products"]:
                if item.get("image"):
                    first_photo.setdefault(item["category_slug"], item["image"])
            photos_filled = 0
            categories = {}
            for spec in data["categories"]:
                category = Category.objects.filter(slug=spec["slug"]).first()
                if category is None:
                    category = Category(slug=spec["slug"], name=spec["name"], description=spec.get("description", "")[:320],
                                        featured_brands=spec.get("featured_brands", []), sort_order=spec.get("sort_order", 0))
                    category.image = first_photo.get(spec["slug"], "")
                    if not dry_run:
                        category.save()
                    created_c += 1
                elif not category.image and first_photo.get(spec["slug"]):
                    category.image = first_photo[spec["slug"]]
                    if not dry_run:
                        category.save(update_fields=["image"])
                    photos_filled += 1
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
                    created_p += 1
                elif overwrite:
                    for key, value in {**text, **(money if prices else {})}.items():
                        setattr(product, key, value)
                    if not dry_run:
                        product.save()
                    updated_p += 1
                if product.pk and not product.image and item.get("image"):
                    product.image = item["image"]
                    product.hover_image = product.hover_image or item.get("hover_image", "")
                    if not dry_run:
                        product.save(update_fields=["image", "hover_image"])
                    photos_filled += 1
            if dry_run:
                transaction.set_rollback(True)

        if not dry_run and (created_c or created_p or updated_p or photos_filled):
            bump_catalog_version()
        prefix = "[dry run] " if dry_run else ""
        self.stdout.write(self.style.SUCCESS(
            f"{prefix}Categories created: {created_c}. Products created: {created_p}, updated: {updated_p}. "
            f"Photos filled in: {photos_filled}. "
            f"New products are 'available to order' (stock not tracked) until you set stock in the superadmin shop."
        ))
