"""Staff/Admin views for viewing and triggering system consistency checks."""
from __future__ import annotations

import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.core.consistency import enqueue_consistency_check, run_consistency_check
from apps.core.models import ConsistencyCheckRun
from apps.media_pipeline.models import TranscodeJob


def _require_admin_or_staff(user) -> None:
    if not (
        user.is_authenticated
        and (
            getattr(user, "is_staff", False)
            or getattr(user, "is_superuser", False)
            or getattr(user, "is_site_admin", False)
        )
    ):
        raise PermissionDenied(_("Staff or site administrator access is required."))


@login_required
@require_GET
def consistency_dashboard_view(request):
    """Display recent ConsistencyCheckRun history and detailed check results."""
    _require_admin_or_staff(request.user)

    recent_runs = list(
        ConsistencyCheckRun.objects.select_related("triggered_by").order_by("-created_at")[:25]
    )

    selected_run = None
    requested_run_id = (request.GET.get("run") or "").strip()
    if requested_run_id:
        try:
            parsed_id = uuid.UUID(requested_run_id)
        except (ValueError, TypeError):
            parsed_id = None
        if parsed_id is not None:
            selected_run = (
                ConsistencyCheckRun.objects.select_related("triggered_by")
                .filter(pk=parsed_id)
                .first()
            )

    if selected_run is None and recent_runs:
        selected_run = recent_runs[0]

    pending_worker_jobs = TranscodeJob.objects.filter(
        job_type=TranscodeJob.JOB_CONSISTENCY_CHECK,
        status__in=(TranscodeJob.STATUS_QUEUED, TranscodeJob.STATUS_RUNNING),
    ).count()

    return render(
        request,
        "core/consistency_dashboard.html",
        {
            "recent_runs": recent_runs,
            "selected_run": selected_run,
            "pending_worker_jobs": pending_worker_jobs,
        },
    )


@login_required
@require_POST
def consistency_trigger_view(request):
    """Trigger either an async (worker-queued) or immediate synchronous consistency check."""
    _require_admin_or_staff(request.user)

    mode = (request.POST.get("mode") or "async").strip().lower()
    repair = (request.POST.get("repair") or "").strip().lower() in ("1", "true", "on", "yes")
    verify_checksums = (request.POST.get("verify_checksums") or "").strip().lower() in (
        "1",
        "true",
        "on",
        "yes",
    )

    if mode == "sync":
        run = run_consistency_check(
            repair=repair,
            verify_checksums=verify_checksums,
            trigger=ConsistencyCheckRun.TRIGGER_ADMIN,
            triggered_by=request.user,
        )
        if run.status == ConsistencyCheckRun.STATUS_OK:
            messages.success(
                request,
                _("Consistency check completed cleanly with 0 issues."),
            )
        elif run.status == ConsistencyCheckRun.STATUS_WARNINGS:
            messages.warning(
                request,
                _(
                    "Consistency check finished with warnings: %(issues)s issue(s) found, "
                    "%(repaired)s repaired."
                )
                % {"issues": run.issues_found, "repaired": run.issues_repaired},
            )
        else:
            messages.error(
                request,
                _(
                    "Consistency check detected errors: %(issues)s issue(s) found, "
                    "%(repaired)s repaired."
                )
                % {"issues": run.issues_found, "repaired": run.issues_repaired},
            )
    else:
        run, _job = enqueue_consistency_check(
            repair=repair,
            verify_checksums=verify_checksums,
            trigger=ConsistencyCheckRun.TRIGGER_ADMIN,
            triggered_by=request.user,
        )
        messages.success(
            request,
            _("Consistency check queued for asynchronous background worker execution."),
        )

    return redirect(f"{reverse('core:consistency_dashboard')}?run={run.id}")
