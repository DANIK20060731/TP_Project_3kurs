"""Формы подготовки вопросов и записи устных ответов."""

from typing import TYPE_CHECKING, Any

from django import forms

from apps.accounts.models import User

from .models import DefenseQuestion

if TYPE_CHECKING:
    AuthorChoiceBase = forms.ModelChoiceField[User]
    QuestionFormBase = forms.ModelForm[DefenseQuestion]
else:
    AuthorChoiceBase = forms.ModelChoiceField
    QuestionFormBase = forms.ModelForm


class AuthorChoice(AuthorChoiceBase):
    def label_from_instance(self, obj: User) -> str:
        return obj.username


class QuestionForm(QuestionFormBase):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.instance.origin == DefenseQuestion.Origin.SUGGESTION:
            self.fields["source"].disabled = True

    class Meta:
        model = DefenseQuestion
        fields = ["text", "source"]
        labels = {"text": "Вопрос", "source": "Источник"}
        widgets = {"text": forms.Textarea(attrs={"rows": 2})}
        help_texts = {"source": "Например, раздел работы или замечание из рецензии."}


class ResultForm(QuestionFormBase):
    class Meta:
        model = DefenseQuestion
        fields = ["asked", "result", "comment"]
        labels = {"asked": "Вопрос задан", "result": "Результат", "comment": "Комментарий"}

    def clean(self) -> dict[str, Any] | None:
        data = super().clean()
        if (
            data is not None
            and not data.get("asked")
            and (data.get("result") or data.get("comment"))
        ):
            raise forms.ValidationError(
                "Для незаданного вопроса оставьте результат и комментарий пустыми."
            )
        return data


class ChangeForm(forms.Form):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)


class ProposalForm(forms.Form):
    text = forms.CharField(
        label="Вопрос", max_length=1000, widget=forms.Textarea(attrs={"rows": 2})
    )
