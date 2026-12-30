"""Forms for creating, editing, and merging Sample Sets and Composers."""
from __future__ import annotations

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.utils.translation import gettext_lazy as _

from apps.catalog.models import Composer, SampleSet, VPOSoftware
from apps.core.image_utils import validate_and_sanitize_image

MAX_PHOTO_BYTES = 8 * 1024 * 1024  # 8 MB
HTTP_URL_VALIDATOR = URLValidator(schemes=["http", "https"])


class SampleSetForm(forms.ModelForm):
    """Create or edit a Virtual Pipe Organ sample set with optional photo upload."""

    compatible_software = forms.ModelMultipleChoiceField(
        queryset=VPOSoftware.objects.all(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label=_("Compatible VPO Software"),
    )
    photo = forms.ImageField(
        required=False,
        label=_("Upload Console / Organ Photo"),
        help_text=_("Optional JPEG, PNG, or WebP photo (max 8 MB)."),
    )
    photo_caption = forms.CharField(
        required=False,
        max_length=200,
        label=_("Photo Caption"),
        widget=forms.TextInput(
            attrs={
                "class": "vpo-input",
                "placeholder": _("e.g., Console view, Case facade, Principal pipes…"),
            }
        ),
    )

    class Meta:
        model = SampleSet
        fields = [
            "name",
            "producer",
            "organ_builder",
            "location",
            "country",
            "year_built",
            "manuals",
            "pedal_keys",
            "stops",
            "ranks",
            "acoustics",
            "compatible_software",
            "is_free",
            "official_url",
            "description",
        ]
        labels = {
            "name": _("Name"),
            "producer": _("Producer"),
            "organ_builder": _("Organ Builder"),
            "location": _("Location"),
            "country": _("Country"),
            "year_built": _("Year Built"),
            "manuals": _("Manuals"),
            "pedal_keys": _("Pedal Keys"),
            "stops": _("Stops"),
            "ranks": _("Ranks"),
            "acoustics": _("Acoustics"),
            "is_free": _("Is Free"),
            "official_url": _("Official URL"),
            "description": _("Description"),
        }
        widgets = {
            "name": forms.TextInput(
                attrs={"class": "vpo-input", "placeholder": _("e.g., St. Etienne Caen")}
            ),
            "producer": forms.TextInput(
                attrs={"class": "vpo-input", "placeholder": _("e.g., Sonus Paradisi, Piotr Grabowski")}
            ),
            "organ_builder": forms.TextInput(
                attrs={"class": "vpo-input", "placeholder": _("e.g., Aristide Cavaillé-Coll, Arp Schnitger")}
            ),
            "location": forms.TextInput(
                attrs={"class": "vpo-input", "placeholder": _("e.g., Abbaye aux Hommes, Caen")}
            ),
            "country": forms.TextInput(
                attrs={"class": "vpo-input", "placeholder": _("e.g., France, Germany, Netherlands")}
            ),
            "year_built": forms.NumberInput(
                attrs={"class": "vpo-input", "min": 1000, "max": 2100, "placeholder": _("e.g., 1885")}
            ),
            "manuals": forms.NumberInput(
                attrs={"class": "vpo-input", "min": 1, "max": 10, "placeholder": _("e.g., 3")}
            ),
            "pedal_keys": forms.NumberInput(
                attrs={"class": "vpo-input", "min": 1, "max": 64, "placeholder": _("e.g., 30")}
            ),
            "stops": forms.NumberInput(
                attrs={"class": "vpo-input", "min": 1, "max": 1000, "placeholder": _("e.g., 50")}
            ),
            "ranks": forms.NumberInput(
                attrs={"class": "vpo-input", "min": 1, "max": 2000, "placeholder": _("e.g., 64")}
            ),
            "acoustics": forms.Select(attrs={"class": "vpo-select"}),
            "official_url": forms.URLInput(
                attrs={"class": "vpo-input", "placeholder": _("https://example.org/sample-set")}
            ),
            "description": forms.Textarea(
                attrs={
                    "class": "vpo-textarea",
                    "rows": 7,
                    "placeholder": _(
                        "Describe the instrument history, acoustic space, stoplist highlights, and recording notes (Markdown supported)…"
                    ),
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "official_url" in self.fields:
            self.fields["official_url"].validators = [
                v for v in self.fields["official_url"].validators
                if not isinstance(v, URLValidator)
            ] + [HTTP_URL_VALIDATOR]

    def clean_year_built(self):
        year = self.cleaned_data.get("year_built")
        if year is not None and (year < 1000 or year > 2100):
            raise ValidationError(_("Please enter a plausible year between 1000 and 2100."))
        return year

    def clean_manuals(self):
        manuals = self.cleaned_data.get("manuals")
        if manuals is not None and (manuals < 1 or manuals > 10):
            raise ValidationError(_("Number of manuals must be between 1 and 10."))
        return manuals

    def clean_pedal_keys(self):
        pedal_keys = self.cleaned_data.get("pedal_keys")
        if pedal_keys is not None and (pedal_keys < 1 or pedal_keys > 64):
            raise ValidationError(_("Pedalboard key count must be between 1 and 64."))
        return pedal_keys

    def clean_photo(self):
        photo = self.cleaned_data.get("photo")
        if photo is None:
            return None
        try:
            sanitized, _mime = validate_and_sanitize_image(
                photo,
                max_bytes=MAX_PHOTO_BYTES,
                max_width=2400,
                max_height=2400,
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        return sanitized


class ComposerForm(forms.ModelForm):
    """Add or edit a composer in the repertoire catalog."""

    class Meta:
        model = Composer
        fields = [
            "name",
            "sort_name",
            "birth_year",
            "death_year",
            "nationality",
            "bio",
        ]
        labels = {
            "name": _("Name"),
            "sort_name": _("Sort Name"),
            "birth_year": _("Birth Year"),
            "death_year": _("Death Year"),
            "nationality": _("Nationality"),
            "bio": _("Bio"),
        }
        widgets = {
            "name": forms.TextInput(
                attrs={"class": "vpo-input", "placeholder": _("e.g., Johann Sebastian Bach")}
            ),
            "sort_name": forms.TextInput(
                attrs={
                    "class": "vpo-input",
                    "placeholder": _("e.g., Bach, Johann Sebastian (leave blank to auto-fill)"),
                }
            ),
            "birth_year": forms.NumberInput(
                attrs={"class": "vpo-input", "placeholder": _("e.g., 1685")}
            ),
            "death_year": forms.NumberInput(
                attrs={"class": "vpo-input", "placeholder": _("e.g., 1750")}
            ),
            "nationality": forms.TextInput(
                attrs={"class": "vpo-input", "placeholder": _("e.g., German, French, Dutch")}
            ),
            "bio": forms.Textarea(
                attrs={
                    "class": "vpo-textarea",
                    "rows": 5,
                    "placeholder": _("Brief biographical notes and notable organ works…"),
                }
            ),
        }

    def clean_name(self):
        name = " ".join((self.cleaned_data.get("name") or "").strip().split())
        if not name:
            raise ValidationError(_("Composer name is required."))
        qs = Composer.objects.filter(name__iexact=name)
        if self.instance and self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError(_("A composer with this name already exists in the catalog."))
        return name

    def clean(self):
        cleaned = super().clean()
        birth = cleaned.get("birth_year")
        death = cleaned.get("death_year")
        if birth is not None and death is not None and death < birth:
            self.add_error("death_year", _("Death year cannot be earlier than birth year."))
        return cleaned


class SampleSetMergeForm(forms.Form):
    """Curator/Admin form to merge a duplicate sample set into a canonical target."""

    target = forms.ModelChoiceField(
        queryset=SampleSet.objects.none(),
        label=_("Canonical Target Sample Set"),
        help_text=_(
            "All recordings, photos, owners, and reactions from the duplicate will be moved to this entry."
        ),
        widget=forms.Select(attrs={"class": "vpo-select"}),
    )
    confirm_merge = forms.BooleanField(
        required=True,
        label=_("I confirm this merge and understand the duplicate sample set will be soft-deleted."),
    )

    def __init__(self, *args, source: SampleSet, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.source = source
        self.fields["target"].queryset = (
            SampleSet.objects.filter(deleted_at__isnull=True)
            .exclude(pk=source.pk)
            .order_by("name", "producer")
        )

    def clean_target(self):
        target = self.cleaned_data.get("target")
        if target is not None and target.pk == self.source.pk:
            raise ValidationError(_("You cannot merge a sample set into itself."))
        return target
