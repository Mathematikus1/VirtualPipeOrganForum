"""Management command to run the media transcoding & cold-archive worker."""
from __future__ import annotations

import os
import socket

from django.core.management.base import BaseCommand

from apps.media_pipeline.models import TranscodeJob
from apps.media_pipeline.worker import run_forever, run_once


class Command(BaseCommand):
    help = "Run the durable DB-backed FFmpeg transcode, cold-archive, and asset-purge worker."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--once",
            action="store_true",
            help="Process all currently due queued jobs and exit immediately.",
        )
        parser.add_argument(
            "--poll-interval",
            type=float,
            default=2.0,
            help="Seconds to sleep between polls when the queue is empty (default: 2.0).",
        )
        parser.add_argument(
            "--purge-expired",
            action="store_true",
            help="Enqueue an expired-asset purge job before processing.",
        )
        parser.add_argument(
            "--worker-id",
            type=str,
            default=f"{socket.gethostname()}-{os.getpid()}",
            help="Explicit worker identifier recorded on claimed jobs.",
        )

    def handle(self, *args, **options) -> None:
        del args
        # Lower worker CPU priority (best-effort) so FFmpeg never starves web requests
        try:
            os.nice(10)
        except OSError:
            pass

        worker_id: str = options["worker_id"]
        poll_interval: float = options["poll_interval"]

        if options["purge_expired"]:
            already_queued = TranscodeJob.objects.filter(
                job_type=TranscodeJob.JOB_PURGE,
                status__in=[TranscodeJob.STATUS_QUEUED, TranscodeJob.STATUS_RUNNING],
            ).exists()
            if not already_queued:
                TranscodeJob.objects.create(job_type=TranscodeJob.JOB_PURGE)
                self.stdout.write("Enqueued expired-asset purge job.")

        if options["once"]:
            processed = 0
            while run_once(worker_id=worker_id):
                processed += 1
            self.stdout.write(
                self.style.SUCCESS(f"Processed {processed} job(s) and exited (--once).")
            )
            return

        self.stdout.write(
            f"Starting media pipeline worker {worker_id} (poll_interval={poll_interval}s)..."
        )
        run_forever(poll_interval=poll_interval, worker_id=worker_id)
