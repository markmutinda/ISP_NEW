from django.core.management.base import BaseCommand

from apps.subscriptions.perpetual import ensure_perpetual_subscriptions


class Command(BaseCommand):
    help = (
        "Force subscriptions of perpetual tenants (settings.PERPETUAL_SUBSCRIPTION_TENANTS, "
        "default: the demo workspace) to active/never-expiring. Idempotent."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Show changes without saving.")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        changes = ensure_perpetual_subscriptions(dry_run=dry_run)
        if not changes:
            self.stdout.write(self.style.SUCCESS("Perpetual subscriptions already correct; nothing changed."))
            return
        prefix = "[dry-run] " if dry_run else ""
        for line in changes:
            self.stdout.write(f"{prefix}{line}")
        self.stdout.write(self.style.SUCCESS(f"{prefix}{len(changes)} change(s)."))
