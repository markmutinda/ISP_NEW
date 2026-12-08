"""
STEP 1 (read-only): list every tenant whose next subscription payment is more
than one billing period away, and say why.

    python manage.py audit_subscription_periods
    python manage.py audit_subscription_periods --csv periods.csv
    python manage.py audit_subscription_periods --tenant acme --tenant bluenet

Each tenant gets one category (see apps/subscriptions/period_audit.py):

    inflated    the billing-day bug gave more than one period for one payment -> trim
    unverified  longer than one period, not made by the bug (manual extension?) -> review
    paid_ahead  renewed early, the extra time is paid for -> keep

Nothing is ever changed by this command. Trim with trim_subscription_excess.
"""
import csv

from django.core.management.base import BaseCommand
from django.utils import timezone
from django_tenants.utils import get_public_schema_name, schema_context

from apps.subscriptions.period_audit import INFLATED, PAID_AHEAD, UNVERIFIED, find_extended

CSV_COLUMNS = [
    "category", "company", "schema", "plan", "billing_period", "status",
    "period_start", "period_end", "span_days", "days_left", "anchor_day",
    "correct_end", "excess_days", "trim_to", "days_removed", "new_anchor_day",
    "evidence", "notes", "advice", "subscription_id",
]


class Command(BaseCommand):
    help = "Read-only: list tenants whose subscription runs more than one billing period ahead, and why."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", action="append", default=[], help="Company name, schema or subdomain (repeatable, partial match).")
        parser.add_argument("--csv", dest="csv_path", help="Also write the full report to this CSV file.")
        parser.add_argument("--category", choices=[INFLATED, UNVERIFIED, PAID_AHEAD], action="append", default=[], help="Only show these categories.")
        parser.add_argument("--min-notice-days", type=int, default=7, help="Used to preview the trim date (default 7, same as the trim command).")
        parser.add_argument("--apply", action="store_true", help=(
            "Removed. Trimming now lives in trim_subscription_excess (backup, rollback, notice period)."
        ))

    def handle(self, *args, **options):
        if options["apply"]:
            self.stderr.write(self.style.ERROR(
                "audit_subscription_periods is read-only now. Use:\n"
                "  python manage.py trim_subscription_excess            (preview)\n"
                "  python manage.py trim_subscription_excess --apply ...  (trim)"
            ))
            return

        with schema_context(get_public_schema_name()):
            findings = find_extended(options["tenant"], min_notice_days=options["min_notice_days"])
        if options["category"]:
            findings = [f for f in findings if f.category in options["category"]]

        if not findings:
            self.stdout.write(self.style.SUCCESS("No tenant runs more than one billing period ahead."))
            return

        titles = {
            INFLATED: "INFLATED by the billing-day bug (trim with trim_subscription_excess)",
            UNVERIFIED: "UNVERIFIED long periods (review by hand, not trimmed automatically)",
            PAID_AHEAD: "PAID AHEAD by renewing early (keep)",
        }
        for category in (INFLATED, UNVERIFIED, PAID_AHEAD):
            group = [f for f in findings if f.category == category]
            if not group:
                continue
            style = {INFLATED: self.style.ERROR, UNVERIFIED: self.style.WARNING, PAID_AHEAD: self.style.SUCCESS}[category]
            self.stdout.write("")
            self.stdout.write(style(f"{titles[category]}: {len(group)}"))
            for f in group:
                line = (
                    f"  {f.company} [{f.schema}] {f.billing_period} {f.status} | "
                    f"{_d(f.period_start)} -> {_d(f.period_end)} ({f.span_days} days, {f.days_left} left)"
                )
                if f.category != PAID_AHEAD:
                    line += f" | one period ends {_d(f.correct_end)}, {f.excess_days} extra days"
                    if f.trim_to:
                        line += f" | would trim to {_d(f.trim_to)} (-{f.days_removed} days)"
                self.stdout.write(line)
                self.stdout.write(f"      evidence: {f.evidence}" + (f" | {'; '.join(f.notes)}" if f.notes else ""))

        counts = {c: sum(1 for f in findings if f.category == c) for c in (INFLATED, UNVERIFIED, PAID_AHEAD)}
        extra = sum(f.excess_days for f in findings if f.category == INFLATED)
        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(
            f"Summary at {timezone.localtime():%Y-%m-%d %H:%M}: inflated={counts[INFLATED]} "
            f"({extra} extra days in total), unverified={counts[UNVERIFIED]}, paid_ahead={counts[PAID_AHEAD]}. Nothing changed."
        ))

        if options.get("csv_path"):
            with open(options["csv_path"], "w", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, extrasaction="ignore")
                writer.writeheader()
                for f in findings:
                    writer.writerow(f.as_row())
            self.stdout.write(self.style.SUCCESS(f"Wrote {len(findings)} rows to {options['csv_path']}"))


def _d(value):
    return timezone.localtime(value).strftime("%Y-%m-%d") if value else "-"
