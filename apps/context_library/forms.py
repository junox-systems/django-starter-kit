from django import forms

from .models import ContextLibrary, normalize_tags


class ContextLibraryForm(forms.ModelForm):
    tags = forms.CharField(
        required=False,
        help_text="Optional comma-separated tags (e.g. voice, hooks, product).",
        widget=forms.TextInput(attrs={"placeholder": "voice, hooks, product"}),
    )

    class Meta:
        model = ContextLibrary
        fields = ["name", "description"]
        widgets = {"description": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, organization=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.organization = organization
        if self.instance and self.instance.pk and self.instance.tags:
            self.fields["tags"].initial = ", ".join(self.instance.tags)
        if organization is not None:
            self.instance.organization = organization

    def clean_tags(self):
        return normalize_tags(self.cleaned_data.get("tags", ""))

    def save(self, commit=True):
        obj = super().save(commit=False)
        obj.organization = self.organization
        obj.tags = self.cleaned_data.get("tags", [])
        if commit:
            obj.full_clean()
            obj.save()
        return obj
