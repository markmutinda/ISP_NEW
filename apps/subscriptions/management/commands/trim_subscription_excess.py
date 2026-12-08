"""
STEP 2: cut the excess days the billing-day bug gave tenants.

Preview (default, changes nothing):
    python manage.py trim_subscription_excess
    python manage.py trim_subscription_excess --tenant acme

Trim:
    python manage.py trim_subscription_excess --apply --tenant acme
    python manage.py trim_subscription_excess --apply --all-inflated --notify

Undo a run:
    python manage.py trim_subscription_excess --rollback subscription_trim_backups/trim_20261203_101500.json
    python manage.py trim_subscription_excess --rollback <file> --apply

Safety rules:
  * Only ``inflated`` periods (the bug's exact fingerprint) are trimmed. Paid
    ahead tenants are never touched. ``unverified`` ones only with
    --include-unverified AND named with --tenant.
  * Nobody is pulled into the past: the new end is at least --min-notice-days
    (default 7) from now, so a tenant always gets warning before renewal.
  * Each row is locked and re-checked; a tenant who paid meanwhile is skipped.
  * A JSON backup of every change is written BEFORE the run finishes, and
    --rollback restores it (only where nothing changed since).
  * --apply without --tenant requires --all-inflated, and asks for
    confirmation unless --yes is given.
"""
import json
import os
import sys

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django_tenants.utils import get_public_schema_name, schema_context

from apps.subscriptions.period_audit import (
    INFLATED,
    UNVERIFIED,
    find_extended,
    notify_tenant,
    rollback_trim,
    trim_subscription,
)


class Command(BaseCommand):
    help = "Trim subscription periods inflated by the billing-day bug (preview by default; backup + rollback)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Make the changes. Without it this is a preview.")
        parser.add_argument("--tenant", action="append", default=[], help="Company name, schema or subdomain (repeatable).")
        parser.add_argument("--all-inflated", action="store_true", help="Required with --apply when no --tenant is given.")
        parser.add_argument("--include-unverified", action="store_true", help="Also trim 'unverified' long periods. Needs --tenant.")
        parser.add_argument("--min-notice-days", type=int, default=7, help="Never set a renewal sooner than this many days from now (default 7).")
        parser.add_argument("--min-excess-days", type=int, default=2, help="Skip tenants with fewer extra days than this (default 2).")
        parser.add_argument("--notify", action="store_true", help="SMS each trimmed tenant's billing contacts about the corrected date.")
        parser.add_argument("--reason", default="Billing-day bug: one payment granted more than one period.", help="Stored in the backup and audit log.")
        parser.add_argument("--backup-dir", default="subscription_trim_backups", help="Where the JSON backup is written.")
        parser.add_argument("--rollback", metavar="BACKUP_JSON", help="Restore a previous run from its backup file.")
        parser.add_argument("--yes", action="store_true", help="Skip the confirmation prompt.")

    def handle(self, *args, **options):
        with schema_context(get_public_schema_name()):
            if options["rollback"]:
                return self._rollback(options)
            return self._trim(options)

    # ── trim ────────────────────────────────────────────────────────────────
    def _trim(self, options):
        apply = options["apply"]
        tenants = options["tenant"]
        if options["include_unverified"] and not tenants:
            raise CommandError("--include-unverified needs --tenant: review those tenants one by one.")
        if apply and not tenants and not options["all_inflated"]:
            raise CommandError("Name tenants with --tenant, or pass --all-inflated to trim every inflated tenant.")

        allowed = {INFLATED} | ({UNVERIFIED} if options["include_unverified"] else set())
        findings = find_extended(tenants, min_notice_days=options["min_notice_days"])
        targets, skipped = [], []
        for f in findings:
            if f.category not in allowed:
                continue
            if f.status != "active":
                skipped.append((f, f"status is {f.status}"))
            elif not f.trimmable:
                skipped.append((f, "; ".join(f.notes) or "nothing to trim"))
            elif f.days_removed < options["min_excess_days"]:
                skipped.append((f, f"only {f.days_removed} day(s) to remove"))
            else:
                targets.append(f)

        for f, why in skipped:
            self.stdout.write(self.style.WARNING(f"Skip {f.company} [{f.schema}]: {why}"))
        if not targets:
            self.stdout.write(self.style.SUCCESS("Nothing to trim."))
            return

        self.stdout.write("")
        for f in targets:
            self.stdout.write(
                f"{'Trim' if apply else 'Would trim'} {f.company} [{f.schema}] ({f.category}): "
                f"{_d(f.period_end)} -> {_d(f.trim_to)}  (-{f.days_removed} days; period started {_d(f.period_start)}; {f.evidence})"
                + (f" | {'; '.join(f.notes)}" if f.notes else "")
            )
        total = sum(f.days_removed for f in targets)
        self.stdout.write("")
        if not apply:
            self.stdout.write(self.style.SUCCESS(
                f"Preview: {len(targets)} tenant(s), {total} days in total. Nothing changed. Re-run with --apply to trim."
            ))
            return

        if not options["yes"]:
            if not sys.stdin.isatty():
                raise CommandError("Not a terminal: pass --yes to confirm.")
            answer = input(f"Trim {len(targets)} tenant(s), {total} days in total? Type TRIM to continue: ")
            if answer.strip() != "TRIM":
                self.stdout.write("Cancelled. Nothing changed.")
                return

        os.makedirs(options["backup_dir"], exist_ok=True)
        stamp = timezone.localtime().strftime("%Y%m%d_%H%M%S")
        backup_path = os.path.join(options["backup_dir"], f"trim_{stamp}.json")
        backup = {"created_at": timezone.now().isoformat(), "reason": options["reason"], "records": []}
        actor = os.environ.get("USER") or os.environ.get("USERNAME") or "manage.py"

        done = changed = 0
        for f in targets:
            try:
                record = trim_subscription(f, reason=options["reason"], actor=actor)
            except Exception as exc:
                self.stderr.write(self.style.ERROR(f"Failed {f.company}: {exc}"))
                continue
            if not record:
                changed += 1
                self.stdout.write(self.style.WARNING(f"Skipped {f.company}: changed since the audit (paid meanwhile?)"))
                continue
            backup["records"].append(record)
            # Write after every tenant so a crash never loses the undo data.
            _write_json(backup_path, backup)
            done += 1
            self.stdout.write(self.style.SUCCESS(f"Trimmed {f.company}: renews {_d(f.trim_to)}"))

            if options["notify"]:
                sent, failed = notify_tenant(record)
                note = f"  notice SMS: sent={sent} failed={failed}"
                self.stdout.write(self.style.SUCCESS(note) if sent and not failed else self.style.WARNING(note))

        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(f"Done: trimmed={done} skipped_changed={changed}."))
        if done:
            self.stdout.write(self.style.SUCCESS(f"Backup: {os.path.abspath(backup_path)}"))
            self.stdout.write(f"Undo with: python manage.py trim_subscription_excess --rollback \"{backup_path}\" --apply")

    # ── rollback ────────────────────────────────────────────────────────────
    def _rollback(self, options):
        path = options["rollback"]
        try:
            with open(path, encoding="utf-8") as fh:
                backup = json.load(fh)
        except (OSError, ValueError) as exc:
            raise CommandError(f"Cannot read backup {path}: {exc}")
        records = backup.get("records") or []
        if options["tenant"]:
            wanted = [t.lower() for t in options["tenant"]]
            records = [r for r in records if any(w in r.get("company", "").lower() or w in r.get("schema", "").lower() for w in wanted)]
        if not records:
            self.stdout.write("No records to restore.")
            return

        for r in records:
            self.stdout.write(f"{'Restore' if options['apply'] else 'Would restore'} {r['company']} [{r['schema']}]: "
                              f"{r['new_period_end'][:10]} -> {r['old_period_end'][:10]}")
        if not options["apply"]:
            self.stdout.write(self.style.SUCCESS(f"Preview: {len(records)} record(s). Re-run with --apply to restore."))
            return
        if not options["yes"]:
            if not sys.stdin.isatty():
                raise CommandError("Not a terminal: pass --yes to confirm.")
            if input("Type RESTORE to continue: ").strip() != "RESTORE":
                self.stdout.write("Cancelled. Nothing changed.")
                return

        restored = 0
        for r in records:
            outcome = rollback_trim(r)
            if outcome == "restored":
                restored += 1
                self.stdout.write(self.style.SUCCESS(f"Restored {r['company']}"))
            else:
                self.stdout.write(self.style.WARNING(f"Skipped {r['company']}: {outcome}"))
        self.stdout.write(self.style.SUCCESS(f"Done: restored={restored} of {len(records)}."))


def _write_json(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, default=str)
    os.replace(tmp, path)


def _d(value):
    return timezone.localtime(value).strftime("%Y-%m-%d") if value else "-"
