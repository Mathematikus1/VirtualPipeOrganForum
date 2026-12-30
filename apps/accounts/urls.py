"""URL routing for the accounts app."""
from __future__ import annotations

from django.urls import path

from apps.accounts import views

app_name = "accounts"

urlpatterns = [
    path("register/", views.register_view, name="register"),
    path("login/", views.login_view, name="login"),
    path("login/2fa/", views.login_2fa_view, name="login_2fa"),
    path("logout/", views.logout_view, name="logout"),
    path("u/<str:username>/", views.profile_view, name="profile"),
    path("u/<str:username>/block/", views.toggle_block_view, name="toggle_block"),
    path("settings/profile/", views.profile_edit_view, name="profile_edit"),
    path("settings/security/", views.security_settings_view, name="security_settings"),
    path("settings/security/totp/setup/", views.totp_setup_view, name="totp_setup"),
    path("settings/security/totp/disable/", views.totp_disable_view, name="totp_disable"),
    path(
        "settings/security/totp/recovery-codes/",
        views.totp_regenerate_codes_view,
        name="totp_regenerate_codes",
    ),
    path("settings/delete/", views.delete_account_view, name="delete_account"),
    path("verify-email/send/", views.send_verification_email_view, name="send_verification_email"),
    path("verify-email/<str:token>/", views.verify_email_view, name="verify_email"),
    path(
        "passkeys/register/options/",
        views.passkey_register_options_view,
        name="passkey_register_options",
    ),
    path(
        "passkeys/register/verify/",
        views.passkey_register_verify_view,
        name="passkey_register_verify",
    ),
    path(
        "passkeys/<uuid:pk>/delete/",
        views.passkey_delete_view,
        name="passkey_delete",
    ),
    path(
        "passkeys/login/options/",
        views.passkey_login_options_view,
        name="passkey_login_options",
    ),
    path(
        "passkeys/login/verify/",
        views.passkey_login_verify_view,
        name="passkey_login_verify",
    ),
    path("oauth/<str:provider>/login/", views.oauth_start_view, name="oauth_start"),
    path("oauth/<str:provider>/callback/", views.oauth_callback_view, name="oauth_callback"),
    path("oauth/<uuid:pk>/disconnect/", views.oauth_disconnect_view, name="oauth_disconnect"),
]
