"""Management command to execute or enqueue system-wide data & media consistency checks.

Usage:
    python manage.py run_consistency_check [--repair] [--verify-checksums] [--enqueue] [--json]
"""
from __future__ import annotations

import json
import sys

from django.core.management.base import BaseCommand

from apps.core.consistency import enqueue_consistency_check, run_consistency_check
from apps.core.models import ConsistencyCheckRun


class Command(BaseCommand):
    help = "Run (or enqueue) comprehensive database, media storage, counter, and search consistency checks."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--repair",
            action="store_true",
            default=False,
            help="Automatically apply safe repairs (stale jobs, counter drift, expired sponsorships, corrupt JSON, FTS5).",
        )
        parser.add_argument(
            "--verify-checksums",
            action="store_true",
            default=False,
            help="Recompute SHA-256 hashes of active media assets to detect silent bit-rot or tampering.",
        )
        parser.add_argument(
            "--enqueue",
            action="store_true",
            default=False,
            help="Enqueue an asynchronous consistency_check TranscodeJob for the background media worker.",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=False,
            dest="as_json",
            help="Emit machine-readable JSON output.",
        )

    def handle(self, *args, **options) -> None:
        del args
        repair = bool(options.get("repair"))
        verify_checksums = bool(options.get("verify_checksums"))
        enqueue = bool(options.get("enqueue"))
        as_json = bool(options.get("as_json"))

        if enqueue:
            run, job = enqueue_consistency_check(
                repair=repair,
                verify_checksums=verify_checksums,
                trigger=ConsistencyCheckRun.TRIGGER_CLI,
                triggered_by=None,
            )
            if as_json:
                self.stdout.write(
                    json.dumps(
                        {
                            "ok": True,
                            "enqueued": True,
                            "run_id": str(run.id),
                            "job_id": str(job.id),
                            "status": run.status,
                            "repair_mode": run.repair_mode,
                            "verify_checksums": run.verify_checksums,
                        },
                        indent=2,
                    )
                )
            else:
                self.stdout.write(
                    self.style.SUCCESS(
                        f"Enqueued consistency check run {run.id} (job {job.id}, "
                        f"repair={run.repair_mode}, verify_checksums={run.verify_checksums})."
                    )
                )
            return

        run = run_consistency_check(
            repair=repair,
            verify_checksums=verify_checksums,
            trigger=ConsistencyCheckRun.TRIGGER_CLI,
            triggered_by=None,
        )

        if as_json:
            payload = {
                "ok": run.status not in (ConsistencyCheckRun.STATUS_ERRORS, ConsistencyCheckRun.STATUS_FAILED),
                "run_id": str(run.id),
                "status": run.status,
                "trigger": run.trigger,
                "repair_mode": run.repair_mode,
                "verify_checksums": run.verify_checksums,
                "issues_found": run.issues_found,
                "issues_repaired": run.issues_repaired,
                "checks_summary": run.checks_summary,
                "report": run.report_json,
                "error_message": run.error_message,
                "started_at": run.started_at.isoformat() if run.started_at else None,
                "completed_at": run.completed_at.isoformat() if run.completed_at else None,
            }
            self.stdout.write(json.dumps(payload, indent=2))
        else:
            self._render_human_report(run)

        if run.status in (ConsistencyCheckRun.STATUS_ERRORS, ConsistencyCheckRun.STATUS_FAILED):
            sys.exit(1)

    def _render_human_report(self, run: ConsistencyCheckRun) -> None:
        self.stdout.write("Virtual Pipe Organ System Consistency Check")
        self.stdout.write("=" * 60)
        self.stdout.write(
            f"Run ID: {run.id} | repair={run.repair_mode} | verify_checksums={run.verify_checksums}"
        )
        self.stdout.write("-" * 60)

        for item in run.report_json or []:
            status = str(item.get("status", "ok")).lower()
            if status == "ok":
                tag = self.style.SUCCESS("[OK]")
            elif status == "warn":
                tag = self.style.WARNING("[WARN]")
            else:
                tag = self.style.ERROR("[ERROR]")
            self.stdout.write(
                f"{tag} {item.get('id')}: {item.get('summary', '')} "
                f"(issues={item.get('issues_count', 0)}, repaired={item.get('repaired_count', 0)})"
            )

        if run.error_message:
            self.stdout.write(self.style.ERROR(f"Fatal error: {run.error_message}"))

        self.stdout.write("-" * 60)
        summary_line = (
            f"Final status: {run.status.upper()} | "
            f"issues_found={run.issues_found}, issues_repaired={run.issues_repaired}"
        )
        if run.status == ConsistencyCheckRun.STATUS_OK:
            self.stdout.write(self.style.SUCCESS(summary_line))
        elif run.status == ConsistencyCheckRun.STATUS_WARNINGS:
            self.stdout.write(self.style.WARNING(summary_line))
        else:
            self.stdout.write(self.style.ERROR(summary_line))
