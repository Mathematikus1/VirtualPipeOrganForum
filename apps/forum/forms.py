"""Forms for creating community forum topics."""
from __future__ import annotations

from django import forms
from django.utils.translation import gettext_lazy as _

from apps.forum.models import ForumCategory


class TopicCreateForm(forms.Form):
    """Form for starting a new forum discussion topic."""

    category = forms.ModelChoiceField(
        queryset=ForumCategory.objects.all(),
        empty_label=None,
        widget=forms.Select(attrs={"class": "vpo-select"}),
        label=_("Board / Category"),
    )
    title = forms.CharField(
        max_length=240,
        min_length=3,
        widget=forms.TextInput(
            attrs={
                "class": "vpo-input",
                "placeholder": _("e.g. Recommended registration for Bach BWV 542 on Silbermann?"),
                "autocomplete": "off",
            }
        ),
        label=_("Topic Title"),
    )
    body_markdown = forms.CharField(
        min_length=3,
        max_length=50_000,
        widget=forms.Textarea(
            attrs={
                "class": "vpo-textarea",
                "rows": 8,
                "placeholder": _(
                    "Write your post in Markdown (**bold**, *italic*, > quotes, lists, tables)…"
                ),
            }
        ),
        label=_("Message (Markdown supported)"),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = ForumCategory.objects.order_by("position", "name")
