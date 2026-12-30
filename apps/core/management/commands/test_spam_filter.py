"""Management command to test the layered AI / heuristic spam filter from the CLI."""
from __future__ import annotations

import json
from dataclasses import asdict

from django.core.management.base import BaseCommand

from apps.core.spam_classifier import classify_tl0_content


class Command(BaseCommand):
    help = "Test the layered TL0 spam classifier on arbitrary text and print the verdict."

    def add_arguments(self, parser):
        parser.add_argument(
            "text",
            type=str,
            help="Message body text to classify.",
        )
        parser.add_argument(
            "--subject",
            type=str,
            default="",
            help="Optional topic title or DM subject.",
        )
        parser.add_argument(
            "--type",
            dest="content_type",
            choices=["comment", "dm"],
            default="comment",
            help="Content type being evaluated (default: comment).",
        )
        parser.add_argument(
            "--backend",
            choices=["auto", "none", "llamacpp", "onnx"],
            default="auto",
            help="Override spam classifier backend (default: auto).",
        )
        parser.add_argument(
            "--json",
            dest="as_json",
            action="store_true",
            help="Output the SpamVerdict as formatted JSON.",
        )

    def handle(self, *args, **options):
        backend_arg = options["backend"]
        backend_override = None if backend_arg == "auto" else backend_arg

        verdict = classify_tl0_content(
            options["text"],
            content_type=options["content_type"],
            subject=options["subject"],
            backend_override=backend_override,
        )

        if options["as_json"]:
            self.stdout.write(json.dumps(asdict(verdict), indent=2, ensure_ascii=False))
            return

        decision = "SPAM (HOLD FOR MODERATION)" if verdict.is_spam else "CLEAN (ALLOW)"
        style = self.style.ERROR if verdict.is_spam else self.style.SUCCESS
        self.stdout.write(style(f"Decision : {decision}"))
        self.stdout.write(f"Score    : {verdict.score:.4f}")
        self.stdout.write(f"Layer    : {verdict.layer}")
        self.stdout.write(f"Backend  : {verdict.backend}")
        self.stdout.write(f"Signals  : {', '.join(verdict.signals) if verdict.signals else '(none)'}")
        self.stdout.write(f"Reason   : {verdict.reason}")
