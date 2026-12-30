"""Django Unfold admin registration for accounts models."""
from __future__ import annotations

from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.utils.translation import gettext_lazy as _
from unfold.admin import ModelAdmin
from unfold.forms import AdminPasswordChangeForm, UserChangeForm, UserCreationForm

from apps.accounts.models import (
    EmailVerificationToken,
    SocialAccount,
    User,
    UserBlock,
    UserPasskey,
    UserRecoveryCode,
    UserTOTPDevice,
)
from apps.accounts.services import record_audit_log


class CustomUserChangeForm(UserChangeForm):
    class Meta(UserChangeForm.Meta):
        model = User


class CustomUserCreationForm(UserCreationForm):
    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username", "email")


@admin.register(User)
class UserAdmin(BaseUserAdmin, ModelAdmin):
    form = CustomUserChangeForm
    add_form = CustomUserCreationForm
    change_password_form = AdminPasswordChangeForm

    list_display = (
        "username",
        "email",
        "email_verified",
        "role",
        "can_view_all_stats",
        "trust_level",
        "is_active",
        "is_banned",
        "storage_used_bytes",
        "date_joined",
    )
    list_filter = ("role", "can_view_all_stats", "trust_level", "email_verified", "is_banned", "is_active")
    search_fields = ("username", "email", "first_name", "last_name", "location")
    ordering = ("-date_joined",)
    readonly_fields = ("id", "date_joined", "last_login", "email_verified_at", "deleted_at")

    fieldsets = (
        (None, {"fields": ("id", "username", "email", "email_verified", "email_verified_at", "password")}),
        (
            _("Profile & VPO Setup"),
            {
                "fields": (
                    "first_name",
                    "last_name",
                    "location",
                    "bio",
                    "vpo_setup",
                    "website_url",
                    "youtube_url",
                    "avatar",
                    "owned_sample_set_ids",
                )
            },
        ),
        (
            _("Privacy & Storage Quota"),
            {
                "fields": (
                    "profile_public_to_logged_in",
                    "profile_public_to_guests",
                    "storage_quota_bytes",
                    "storage_used_bytes",
                )
            },
        ),
        (
            _("Role, Trust & Moderation"),
            {
                "fields": (
                    "role",
                    "can_view_all_stats",
                    "trust_level",
                    "is_banned",
                    "deleted_at",
                )
            },
        ),
        (
            _("Permissions"),
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                )
            },
        ),
        (_("Important dates"), {"fields": ("last_login", "date_joined")}),
    )

    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "username",
                    "email",
                    "password1",
                    "password2",
                    "role",
                    "trust_level",
                ),
            },
        ),
    )

    actions = [
        "promote_to_tl1",
        "promote_to_tl2",
        "action_safe_spam_nuke",
        "action_restore_from_spam_nuke",
    ]

    @admin.action(description="Promote to TL1")
    def promote_to_tl1(self, request, queryset):
        targets = list(queryset.filter(trust_level__lt=1))
        updated = queryset.filter(trust_level__lt=1).update(trust_level=1)
        for target in targets:
            record_audit_log(
                action="admin.promote_tl1",
                summary=f"Promoted {target.username} to TL1 - Member",
                actor=request.user,
                target=target,
                target_type="user",
                target_id=str(target.id),
                details={"trust_level": 1},
                request=request,
            )
        self.message_user(request, f"Promoted {updated} user(s) to TL1 - Member.", messages.SUCCESS)

    @admin.action(description="Promote to TL2")
    def promote_to_tl2(self, request, queryset):
        targets = list(queryset.filter(trust_level__lt=2))
        updated = queryset.filter(trust_level__lt=2).update(trust_level=2)
        for target in targets:
            record_audit_log(
                action="admin.promote_tl2",
                summary=f"Promoted {target.username} to TL2 - Trusted",
                actor=request.user,
                target=target,
                target_type="user",
                target_id=str(target.id),
                details={"trust_level": 2},
                request=request,
            )
        self.message_user(request, f"Promoted {updated} user(s) to TL2 - Trusted.", messages.SUCCESS)

    @admin.action(description="Safe Spam Nuke (Reversible)")
    def action_safe_spam_nuke(self, request, queryset):
        from apps.core.moderation_service import safe_spam_nuke

        nuked = 0
        skipped = 0
        for target in queryset:
            is_privileged = (
                target.is_superuser
                or target.is_staff
                or target.is_site_admin
                or target.is_moderator
            )
            if target.pk == request.user.pk or target.is_superuser or (
                is_privileged and not request.user.is_superuser
            ):
                skipped += 1
                continue
            safe_spam_nuke(
                actor=request.user,
                target_user=target,
                reason="Admin action: Safe Spam Nuke",
                request=request,
            )
            nuked += 1

        msg = f"Safe Spam Nuke applied to {nuked} user(s)."
        if skipped:
            msg += f" Skipped {skipped} protected account(s)."
        self.message_user(request, msg, messages.WARNING)

    @admin.action(description="Restore from Spam Nuke")
    def action_restore_from_spam_nuke(self, request, queryset):
        from apps.core.moderation_service import restore_user_from_nuke

        restored = 0
        skipped = 0
        can_restore_privileged = bool(request.user.is_superuser or request.user.is_site_admin)
        for target in queryset:
            is_privileged = (
                target.is_superuser
                or target.is_staff
                or target.is_site_admin
                or target.is_moderator
            )
            if is_privileged and not can_restore_privileged:
                skipped += 1
                continue
            restore_user_from_nuke(
                actor=request.user,
                target_user=target,
                request=request,
            )
            restored += 1

        msg = f"Restored {restored} user(s) from spam nuke."
        if skipped:
            msg += f" Skipped {skipped} privileged account(s)."
        self.message_user(
            request,
            msg,
            messages.SUCCESS if not skipped else messages.WARNING,
        )


@admin.register(UserBlock)
class UserBlockAdmin(ModelAdmin):
    list_display = ("blocker", "blocked", "created_at")
    search_fields = ("blocker__username", "blocked__username")
    ordering = ("-created_at",)
    raw_id_fields = ("blocker", "blocked")


@admin.register(EmailVerificationToken)
class EmailVerificationTokenAdmin(ModelAdmin):
    list_display = ("user", "email", "created_at", "expires_at", "used_at")
    list_filter = ("used_at",)
    search_fields = ("user__username", "email")
    ordering = ("-created_at",)
    raw_id_fields = ("user",)
    readonly_fields = ("id", "user", "email", "token_hash", "created_at", "expires_at", "used_at")

    def has_add_permission(self, request):
        return False


@admin.register(UserTOTPDevice)
class UserTOTPDeviceAdmin(ModelAdmin):
    list_display = ("user", "is_confirmed", "confirmed_at", "last_used_at", "created_at")
    list_filter = ("is_confirmed",)
    search_fields = ("user__username", "user__email")
    ordering = ("-created_at",)
    raw_id_fields = ("user",)
    exclude = ("secret_encrypted",)
    readonly_fields = (
        "id",
        "user",
        "is_confirmed",
        "last_used_timestep",
        "created_at",
        "confirmed_at",
        "last_used_at",
    )

    def has_add_permission(self, request):
        return False


@admin.register(UserRecoveryCode)
class UserRecoveryCodeAdmin(ModelAdmin):
    list_display = ("user", "used_at", "created_at")
    list_filter = ("used_at",)
    search_fields = ("user__username", "user__email")
    ordering = ("-created_at",)
    raw_id_fields = ("user",)
    readonly_fields = ("id", "user", "code_hash", "used_at", "created_at")

    def has_add_permission(self, request):
        return False


@admin.register(UserPasskey)
class UserPasskeyAdmin(ModelAdmin):
    list_display = ("user", "name", "sign_count", "backed_up", "last_used_at", "created_at")
    list_filter = ("backed_up",)
    search_fields = ("user__username", "name", "credential_id")
    ordering = ("-created_at",)
    raw_id_fields = ("user",)
    readonly_fields = (
        "id",
        "user",
        "credential_id",
        "public_key",
        "sign_count",
        "transports",
        "aaguid",
        "backed_up",
        "created_at",
        "last_used_at",
    )

    def has_add_permission(self, request):
        return False


@admin.register(SocialAccount)
class SocialAccountAdmin(ModelAdmin):
    list_display = ("user", "provider", "email", "display_name", "last_login_at", "created_at")
    list_filter = ("provider",)
    search_fields = ("user__username", "email", "display_name", "provider_uid")
    ordering = ("-created_at",)
    raw_id_fields = ("user",)
    readonly_fields = (
        "id",
        "user",
        "provider",
        "provider_uid",
        "extra_data",
        "created_at",
        "last_login_at",
    )
