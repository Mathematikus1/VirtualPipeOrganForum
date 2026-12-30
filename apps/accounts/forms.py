"""Forms for user registration, login, profile editing, and GDPR account deletion."""
from __future__ import annotations

import re
import uuid

from django import forms
from django.apps import apps
from django.contrib.auth import authenticate
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.core.validators import URLValidator
from django.db import OperationalError, ProgrammingError, models
from django.db.models.fields.files import FieldFile
from django.utils.translation import gettext as _, gettext_lazy as _l

from apps.accounts.models import User
from apps.core.image_utils import validate_and_sanitize_image

USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,29}$")
RESERVED_USERNAMES = {
    "admin",
    "administrator",
    "anonymous",
    "virtual-pipe-organ",
    "virtualpipeorgan",
    "deleted",
    "guest",
    "login",
    "logout",
    "moderator",
    "register",
    "root",
    "settings",
    "staff",
    "support",
    "system",
}
MAX_AVATAR_BYTES = 5 * 1024 * 1024  # 5 MB


class RegisterForm(forms.Form):
    """Musician registration form with password validation and disposable-email check."""

    username = forms.CharField(
        min_length=3,
        max_length=30,
        label=_l("Username"),
        help_text=_l("3–30 characters: letters, numbers, dots, underscores, or hyphens."),
        widget=forms.TextInput(
            attrs={
                "autocomplete": "username",
                "placeholder": _l("e.g. bach_fan_1685"),
            }
        ),
    )
    email = forms.EmailField(
        label=_l("Email Address"),
        widget=forms.EmailInput(
            attrs={
                "autocomplete": "email",
                "placeholder": _l("you@example.com"),
            }
        ),
    )
    password = forms.CharField(
        label=_l("Password"),
        widget=forms.PasswordInput(
            attrs={
                "autocomplete": "new-password",
                "placeholder": _l("At least 8 characters"),
            }
        ),
    )
    password_confirm = forms.CharField(
        label=_l("Confirm Password"),
        widget=forms.PasswordInput(
            attrs={
                "autocomplete": "new-password",
                "placeholder": _l("Repeat your password"),
            }
        ),
    )

    def clean_username(self) -> str:
        username = self.cleaned_data["username"].strip()
        if not USERNAME_RE.match(username):
            raise ValidationError(
                _(
                    "Username must be 3–30 characters, start with a letter or number, "
                    "and contain only letters, numbers, dots, underscores, or hyphens."
                )
            )
        lower = username.lower()
        if lower in RESERVED_USERNAMES or lower.startswith("deleted_"):
            raise ValidationError(_("This username is reserved. Please choose another."))
        if User.objects.filter(username__iexact=username).exists():
            raise ValidationError(_("That username is already taken."))
        return username

    def clean_email(self) -> str:
        email = self.cleaned_data["email"].strip().lower()
        try:
            from apps.core.antispam import is_disposable_email

            if is_disposable_email(email):
                raise ValidationError(
                    _("Disposable or temporary email addresses are not permitted.")
                )
        except ImportError:
            pass
        if User.objects.filter(email__iexact=email).exists():
            raise ValidationError(_("An account with this email address already exists."))
        return email

    def clean(self) -> dict:
        cleaned = super().clean()
        password = cleaned.get("password")
        password_confirm = cleaned.get("password_confirm")
        if password and password_confirm and password != password_confirm:
            self.add_error("password_confirm", _("Passwords do not match."))
        if password:
            temp_user = User(
                username=cleaned.get("username", ""),
                email=cleaned.get("email", ""),
            )
            try:
                validate_password(password, user=temp_user)
            except ValidationError as exc:
                self.add_error("password", exc)
        return cleaned


class LoginForm(forms.Form):
    """Sign-in form accepting either username or email address."""

    identifier = forms.CharField(
        label=_l("Username or Email"),
        max_length=254,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "username",
                "placeholder": _l("Username or email address"),
                "autofocus": True,
            }
        ),
    )
    password = forms.CharField(
        label=_l("Password"),
        widget=forms.PasswordInput(
            attrs={
                "autocomplete": "current-password",
                "placeholder": _l("Your password"),
            }
        ),
    )

    def __init__(self, *args, request=None, **kwargs):
        self.request = request
        self.user: User | None = None
        super().__init__(*args, **kwargs)

    def clean(self) -> dict:
        cleaned = super().clean()
        identifier = (cleaned.get("identifier") or "").strip()
        password = cleaned.get("password") or ""
        if not identifier or not password:
            return cleaned

        candidate = (
            User.objects.filter(
                models.Q(username__iexact=identifier) | models.Q(email__iexact=identifier)
            )
            .first()
        )

        if candidate is None:
            # Run the default password hasher once to prevent user-enumeration timing oracles.
            User().set_password(password)
            raise ValidationError(_("Invalid username/email or password."))

        if not candidate.check_password(password):
            raise ValidationError(_("Invalid username/email or password."))

        if candidate.is_banned:
            raise ValidationError(
                _("This account has been suspended. Contact the moderators if you believe this is an error.")
            )

        if candidate.deleted_at is not None:
            raise ValidationError(_("This account has been deleted."))

        if not candidate.is_active:
            raise ValidationError(
                _("This account is inactive or awaiting moderator approval.")
            )

        authed = authenticate(
            self.request,
            username=candidate.username,
            password=password,
        )
        if authed is None:
            raise ValidationError(_("Unable to authenticate with the provided credentials."))

        self.user = authed
        return cleaned

    def get_user(self) -> User | None:
        return self.user


class ProfileEditForm(forms.ModelForm):
    """Profile & privacy settings editor with optional catalog.SampleSet multi-select."""

    owned_sample_sets = forms.ModelMultipleChoiceField(
        queryset=User.objects.none(),
        required=False,
        label=_l("Owned Sample Sets"),
        help_text=_l("Select the virtual pipe organ sample sets you own or perform on."),
        widget=forms.SelectMultiple(attrs={"size": "8"}),
    )

    class Meta:
        model = User
        fields = [
            "first_name",
            "last_name",
            "preferred_language",
            "location",
            "bio",
            "vpo_setup",
            "website_url",
            "youtube_url",
            "avatar",
            "profile_public_to_logged_in",
            "profile_public_to_guests",
        ]
        labels = {
            "first_name": _l("First Name"),
            "last_name": _l("Last Name"),
            "preferred_language": _l("Interface Language"),
            "location": _l("Location"),
            "bio": _l("Biography"),
            "vpo_setup": _l("VPO Console & Audio Setup"),
            "website_url": _l("Website URL"),
            "youtube_url": _l("YouTube Channel URL"),
            "avatar": _l("Profile Avatar"),
            "profile_public_to_logged_in": _l("Visible to signed-in musicians"),
            "profile_public_to_guests": _l("Visible to public guests (unauthenticated visitors)"),
        }
        help_texts = {
            "preferred_language": _l("Choose your preferred interface language. Defaults to English if unset."),
            "vpo_setup": _l("Virtual pipe organ console, audio interface, speakers/headphones, VPO software"),
        }
        widgets = {
            "first_name": forms.TextInput(attrs={"placeholder": _l("First name (optional)")}),
            "last_name": forms.TextInput(attrs={"placeholder": _l("Last name (optional)")}),
            "location": forms.TextInput(attrs={"placeholder": _l("e.g. Leipzig, Germany")}),
            "bio": forms.Textarea(
                attrs={"rows": 4, "placeholder": _l("Tell fellow organists about your musical background...")}
            ),
            "vpo_setup": forms.Textarea(
                attrs={
                    "rows": 4,
                    "placeholder": _l("e.g. 3-manual MIDI console, Hauptwerk 8 / GrandOrgue, RME Babyface, Sennheiser HD800S..."),
                }
            ),
            "website_url": forms.URLInput(attrs={"placeholder": _l("https://example.org")}),
            "youtube_url": forms.URLInput(attrs={"placeholder": _l("https://youtube.com/@yourchannel")}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        http_url_validator = URLValidator(schemes=["http", "https"])
        for url_field_name in ("website_url", "youtube_url"):
            if url_field_name in self.fields:
                field = self.fields[url_field_name]
                field.validators = [
                    v for v in field.validators if not isinstance(v, URLValidator)
                ] + [http_url_validator]
        self._sample_set_model = None
        self._init_owned_sample_sets_field()

    def _init_owned_sample_sets_field(self) -> None:
        try:
            SampleSet = apps.get_model("catalog", "SampleSet")
            field_names = {f.name for f in SampleSet._meta.get_fields()}
            order_field = "name" if "name" in field_names else "pk"
            ss_filters: dict[str, object] = {}
            if "deleted_at" in field_names:
                ss_filters["deleted_at__isnull"] = True
            if "is_pending_mod" in field_names:
                ss_filters["is_pending_mod"] = False
            qs = SampleSet.objects.filter(**ss_filters).order_by(order_field)
            # Probe table existence safely
            qs.exists()
            self._sample_set_model = SampleSet
            self.fields["owned_sample_sets"].queryset = qs

            if self.instance and self.instance.pk:
                if hasattr(self.instance, "owned_sample_sets"):
                    self.fields["owned_sample_sets"].initial = list(
                        self.instance.owned_sample_sets.filter(**ss_filters).values_list(
                            "pk", flat=True
                        )
                    )
                elif self.instance.owned_sample_set_ids:
                    raw_ids = self.instance.owned_sample_set_ids
                    if isinstance(raw_ids, list):
                        valid_ids: list[str] = []
                        for item in raw_ids:
                            if item is None or isinstance(item, (bool, dict, list)):
                                continue
                            try:
                                valid_ids.append(str(uuid.UUID(str(item))))
                            except (ValueError, TypeError, AttributeError):
                                continue
                        if valid_ids:
                            self.fields["owned_sample_sets"].initial = list(
                                qs.filter(pk__in=valid_ids).values_list("pk", flat=True)
                            )
        except (LookupError, OperationalError, ProgrammingError, ValueError, TypeError, ValidationError):
            self.fields.pop("owned_sample_sets", None)

    def clean_avatar(self):
        avatar = self.cleaned_data.get("avatar")
        if not avatar or avatar is False:
            return avatar
        if isinstance(avatar, FieldFile) and not isinstance(avatar, UploadedFile) and "avatar" not in self.files:
            return avatar
        sanitized_file, _mime_type = validate_and_sanitize_image(
            avatar,
            max_bytes=MAX_AVATAR_BYTES,
            max_width=1024,
            max_height=1024,
        )
        return sanitized_file

    def save(self, commit: bool = True) -> User:
        user: User = super().save(commit=False)
        selected_sample_sets = self.cleaned_data.get("owned_sample_sets")

        if self._sample_set_model is not None and selected_sample_sets is not None:
            user.owned_sample_set_ids = [str(s.pk) for s in selected_sample_sets]

        if commit:
            user.save()
            if (
                self._sample_set_model is not None
                and selected_sample_sets is not None
                and hasattr(user, "owned_sample_sets")
            ):
                try:
                    rel = getattr(user, "owned_sample_sets")
                    if hasattr(rel, "set"):
                        rel.set(selected_sample_sets)
                except (OperationalError, ProgrammingError):
                    pass

        return user


class GDPRDeleteConfirmForm(forms.Form):
    """Double-confirmation form for irreversible GDPR account deletion."""

    confirm_text = forms.CharField(
        label=_l('Type "DELETE" to confirm'),
        widget=forms.TextInput(
            attrs={
                "placeholder": "DELETE",
                "autocomplete": "off",
            }
        ),
    )
    current_password = forms.CharField(
        label=_l("Current Password"),
        widget=forms.PasswordInput(
            attrs={
                "autocomplete": "current-password",
                "placeholder": _l("Enter your current password"),
            }
        ),
    )

    def __init__(self, *args, user: User, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_confirm_text(self) -> str:
        value = (self.cleaned_data.get("confirm_text") or "").strip()
        if value != "DELETE":
            raise ValidationError(_('You must type "DELETE" in all caps to confirm account deletion.'))
        return value

    def clean_current_password(self) -> str:
        password = self.cleaned_data.get("current_password") or ""
        if not self.user.check_password(password):
            raise ValidationError(_("Current password is incorrect."))
        return password
