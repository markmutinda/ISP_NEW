"""Load the starter shop catalogue from apps/shop/data/catalog.json.

Same logic as the superadmin console's "Import starter catalogue" button
(apps/shop/services/catalog.py). Safe to run more than once: by default it only
creates categories and products that do not exist yet, so prices, photos and
stock the superadmin has edited are never overwritten. Use --overwrite to
refresh the text and specs from the file (prices, stock and photos are still
kept unless --prices is also given).
"""
from django.core.management.base import BaseCommand

from apps.shop.services.catalog import catalog_status, import_catalog


class Command(BaseCommand):
    help = "Import the starter shop catalogue (idempotent; keeps admin edits by default)."

    def add_arguments(self, parser):
        parser.add_argument("--overwrite", action="store_true", help="Refresh names, descriptions and specs of existing products.")
        parser.add_argument("--prices", action="store_true", help="With --overwrite, also reset prices to the file.")
        parser.add_argument("--dry-run", action="store_true", help="Show what would change without saving.")

    def handle(self, *args, overwrite=False, prices=False, dry_run=False, **options):
        r = import_catalog(overwrite=overwrite, prices=prices, dry_run=dry_run)
        s = catalog_status()
        prefix = "[dry run] " if dry_run else ""
        self.stdout.write(self.style.SUCCESS(
            f"{prefix}Categories created: {r.categories_created}. Products created: {r.products_created}, "
            f"updated: {r.products_updated}. Photos filled in: {r.photos_filled}. "
            f"Starter products now in the shop: {s['products_in_shop']} of {s['products_total']}. "
            f"New products are 'available to order' (stock not tracked) until you set stock in the superadmin shop."
        ))
