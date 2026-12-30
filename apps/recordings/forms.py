"""Forms for editing recording metadata and creating recitals and playlists."""
from __future__ import annotations

from django import forms
from django.core.validators import URLValidator
from django.utils.translation import gettext_lazy as _

from apps.recordings.models import Playlist, Recital, Recording

HTTP_URL_VALIDATOR = URLValidator(schemes=["http", "https"])


class RecordingEditForm(forms.ModelForm):
    """Metadata editor for an existing Recording (uploader or moderator)."""

    class Meta:
        model = Recording
        fields = [
            "title",
            "composer",
            "composer_freetext",
            "catalogue_number",
            "period_genre",
            "period_genre_freetext",
            "liturgical_season",
            "liturgical_season_freetext",
            "vpo_software",
            "vpo_software_version",
            "sample_sets",
            "acoustics",
            "is_live_performance",
            "registration_notes",
            "description",
            "tags",
            "score_url",
            "youtube_url",
            "allow_download",
            "license",
        ]
        labels = {
            "title": _("Title"),
            "composer": _("Composer"),
            "composer_freetext": _("Composer (free-text)"),
            "catalogue_number": _("Catalogue number"),
            "period_genre": _("Period / genre"),
            "period_genre_freetext": _("Period / genre (free-text)"),
            "liturgical_season": _("Liturgical season"),
            "liturgical_season_freetext": _("Liturgical season (free-text)"),
            "vpo_software": _("VPO software"),
            "vpo_software_version": _("VPO software version"),
            "sample_sets": _("Sample sets"),
            "acoustics": _("Acoustics"),
            "is_live_performance": _("Live performance"),
            "registration_notes": _("Registration notes"),
            "description": _("Description"),
            "tags": _("Tags"),
            "score_url": _("Score URL"),
            "youtube_url": _("YouTube URL"),
            "allow_download": _("Allow download"),
            "license": _("License"),
        }
        help_texts = {
            "catalogue_number": _("e.g. BWV 565, Op. 42 No. 5"),
            "is_live_performance": _("Live played vs. MIDI-rendered"),
            "tags": _("Comma-separated tags"),
            "score_url": _("External score link e.g. IMSLP"),
        }
        widgets = {
            "title": forms.TextInput(attrs={"class": "vpo-input"}),
            "composer": forms.Select(attrs={"class": "vpo-select"}),
            "composer_freetext": forms.TextInput(
                attrs={"class": "vpo-input", "placeholder": _("If composer is not listed above")}
            ),
            "catalogue_number": forms.TextInput(
                attrs={"class": "vpo-input", "placeholder": _("e.g. BWV 565, Op. 42 No. 5")}
            ),
            "period_genre": forms.Select(attrs={"class": "vpo-select"}),
            "period_genre_freetext": forms.TextInput(attrs={"class": "vpo-input"}),
            "liturgical_season": forms.Select(attrs={"class": "vpo-select"}),
            "liturgical_season_freetext": forms.TextInput(attrs={"class": "vpo-input"}),
            "vpo_software": forms.Select(attrs={"class": "vpo-select"}),
            "vpo_software_version": forms.TextInput(
                attrs={"class": "vpo-input", "placeholder": _("e.g. Hauptwerk VIII 8.1")}
            ),
            "sample_sets": forms.SelectMultiple(attrs={"class": "vpo-select", "size": "6"}),
            "acoustics": forms.Select(attrs={"class": "vpo-select"}),
            "registration_notes": forms.Textarea(
                attrs={"class": "vpo-textarea", "rows": 5, "placeholder": _("Stops, divisions, couplers (Markdown supported)")}
            ),
            "description": forms.Textarea(
                attrs={"class": "vpo-textarea", "rows": 5, "placeholder": _("Program notes & performance commentary (Markdown supported)")}
            ),
            "tags": forms.TextInput(
                attrs={"class": "vpo-input", "placeholder": _("baroque, toccata, bach, pedal")}
            ),
            "score_url": forms.URLInput(
                attrs={"class": "vpo-input", "placeholder": "https://imslp.org/wiki/..."}
            ),
            "youtube_url": forms.URLInput(
                attrs={"class": "vpo-input", "placeholder": "https://www.youtube.com/watch?v=..."}
            ),
            "license": forms.Select(attrs={"class": "vpo-select"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name in ("score_url", "youtube_url"):
            if field_name in self.fields:
                self.fields[field_name].validators = [
                    v for v in self.fields[field_name].validators
                    if not isinstance(v, URLValidator)
                ] + [HTTP_URL_VALIDATOR]


class RecitalForm(forms.ModelForm):
    """Create or edit a multi-movement Recital / Album."""

    class Meta:
        model = Recital
        fields = ["title", "description", "is_public"]
        labels = {
            "title": _("Recital title"),
            "description": _("Program notes"),
            "is_public": _("Public"),
        }
        widgets = {
            "title": forms.TextInput(
                attrs={"class": "vpo-input", "placeholder": _("e.g. Complete Bach Trio Sonatas — St. Bavo")}
            ),
            "description": forms.Textarea(
                attrs={
                    "class": "vpo-textarea",
                    "rows": 5,
                    "placeholder": _("Program notes, concert details, and registrations (Markdown supported)"),
                }
            ),
        }


class PlaylistForm(forms.ModelForm):
    """Create or edit a listening Playlist."""

    class Meta:
        model = Playlist
        fields = ["title", "description", "is_public"]
        labels = {
            "title": _("Playlist title"),
            "description": _("Description"),
            "is_public": _("Public"),
        }
        widgets = {
            "title": forms.TextInput(
                attrs={"class": "vpo-input", "placeholder": _("e.g. Advent Chorale Preludes")}
            ),
            "description": forms.Textarea(
                attrs={
                    "class": "vpo-textarea",
                    "rows": 4,
                    "placeholder": _("What connects these recordings? (Markdown supported)"),
                }
            ),
        }
