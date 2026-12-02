"""
Find tenant subscriptions whose current period is longer than one billing
period (more than 31 days monthly / 366 days yearly) and, with --apply, trim
them back to one period from their start date.

Background: lapsed renewals used to keep the old billing day, so a tenant with
a 28th billing day paying on the 2nd got until the 28th of the following month.
New payments are fixed; this cleans up periods created before the fix.

Read-only by default. Early renewals are NOT flagged: paying early extends
from the current end date, so the period itself is still one month long.
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone
from django_tenants.utils import get_public_schema_name, schema_context

from apps.subscriptions.models import BillingCycle, CompanySubscription
from apps.subscriptions.perpetual import PERPETUAL_PERIOD_END


class Command(BaseCommand):
    help = "List (and optionally trim) tenant subscription periods longer than one billing period."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Trim the flagged periods. Without this nothing is changed.")
        parser.add_argument("--tenant", action="append", default=[], help="Limit to a schema name or company name (repeatable).")

    def handle(self, *args, **options):
        apply = bool(options["apply"])
        filters = [str(v).strip().lower() for v in options.get("tenant") or [] if str(v).strip()]
        flagged = trimmed = 0

        with schema_context(get_public_schema_name()):
            qs = (
                CompanySubscription.objects.select_related("company", "company__tenant")
                .filter(is_trial=False, current_period_start__isnull=False, current_period_end__isnull=False)
                .exclude(current_period_end__gte=PERPETUAL_PERIOD_END - timedelta(days=1))
                .order_by("company__name")
            )
            for sub in qs:
                tenant = getattr(sub.company, "tenant", None)
                label_bits = [sub.company.name.lower(), getattr(tenant, "schema_name", "").lower()]
                if filters and not any(f in bit for f in filters for bit in label_bits):
                    continue

                longest = timedelta(days=366 if sub.billing_period == "yearly" else 31)
                span = sub.current_period_end - sub.current_period_start
                if span <= longest:
                    continue

                flagged += 1
                old_start, old_end = sub.current_period_start, sub.current_period_end
                probe = CompanySubscription(billing_period=sub.billing_period)
                new_end = probe.begin_new_period(old_start)
                line = (
                    f"{sub.company.name} | {getattr(tenant, 'schema_name', '-')} | {sub.billing_period} | "
                    f"{old_start:%Y-%m-%d} -> {old_end:%Y-%m-%d} ({span.days} days) | "
                    f"one period ends {new_end:%Y-%m-%d} | extra days {(old_end - new_end).days}"
                )
                if not apply:
                    self.stdout.write(f"Would trim: {line}")
                    continue

                with transaction.atomic():
                    locked = CompanySubscription.objects.select_for_update().get(pk=sub.pk)
                    if locked.current_period_start != old_start or locked.current_period_end != old_end:
                        self.stdout.write(self.style.WARNING(f"Skipped (changed meanwhile): {sub.company.name}"))
                        continue
                    locked.begin_new_period(old_start)
                    locked.save(update_fields=["billing_anchor_day", "current_period_start", "current_period_end", "updated_at"])
                    if tenant:
                        BillingCycle.objects.filter(
                            tenant=tenant, subscription=locked, status="active",
                            start_date=old_start, end_date=old_end,
                        ).update(end_date=locked.current_period_end)
                trimmed += 1
                self.stdout.write(self.style.SUCCESS(f"Trimmed: {line}"))

        mode = "applied" if apply else "dry run, nothing changed"
        self.stdout.write(self.style.SUCCESS(f"Done ({mode}): flagged={flagged} trimmed={trimmed} at {timezone.now():%Y-%m-%d %H:%M}"))
