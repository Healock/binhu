"""Data contract for anonymously submitted, versioned QR forms."""

import json
import re
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CHOICE_TYPES = {"single", "multiple"}
MAX_FIELDS = 30
MAX_PHOTO_BYTES = 10 * 1024 * 1024
TEXT_LIMITS = {"text": 200, "textarea": 2000}


def _clean(value: str) -> str:
    value = value.strip()
    if any((ord(ch) < 32 and ch not in "\n\r\t") or 0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        raise ValueError("invalid_characters")
    return value


class DisplayRule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    field_id: str
    equals: str = Field(min_length=1, max_length=80)


class DropdownGroup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    label: str = Field(max_length=80)
    options: list[str] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def check_group(self):
        self.label = _clean(self.label)
        self.options = [_clean(option) for option in self.options]
        if not self.label or any(not option or len(option) > 80 for option in self.options) or len(set(self.options)) != len(self.options):
            raise ValueError("invalid_dropdown_group")
        return self


class FormField(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,39}$")
    label: str = Field(max_length=80)
    type: Literal["text", "textarea", "number", "single", "multiple", "date", "cascade", "photo"]
    help: str = Field(default="", max_length=300)
    required: bool = False
    options: list[str] = Field(default_factory=list, max_length=30)

    groups: list[DropdownGroup] = Field(default_factory=list, max_length=100)
    show_when: DisplayRule | None = None

    @field_validator("label", "help")
    @classmethod
    def normalize_label(cls, value: str) -> str:
        return _clean(value)

    @model_validator(mode="after")
    def check_field(self):
        if not self.label:
            raise ValueError("missing_label")
        self.options = [_clean(item) for item in self.options]
        if self.type in CHOICE_TYPES:
            if not self.options or any(not item or len(item) > 80 for item in self.options) or len(set(self.options)) != len(self.options):
                raise ValueError("invalid_options")
        elif self.options:
            raise ValueError("options_not_supported")
        if self.type == "cascade":
            if not self.groups or len({group.label for group in self.groups}) != len(self.groups):
                raise ValueError("invalid_dropdown_groups")
            if sum(len(group.options) for group in self.groups) > 1000:
                raise ValueError("too_many_dropdown_options")
        elif self.groups:
            raise ValueError("dropdown_groups_not_supported")
        return self


class FormSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    title: str = Field(max_length=100)
    description: str = Field(default="", max_length=1000)
    fields: list[FormField] = Field(default_factory=list, max_length=MAX_FIELDS)
    theme: Literal["blue", "green", "slate"] = "blue"
    completion_message: str = Field(default="提交成功", min_length=1, max_length=300)

    @field_validator("title", "description", "completion_message")
    @classmethod
    def normalize_text(cls, value: str) -> str:
        return _clean(value)

    @model_validator(mode="after")
    def check_schema(self):
        if not self.title or len({field.id for field in self.fields}) != len(self.fields):
            raise ValueError("invalid_form_definition")
        if not self.completion_message:
            raise ValueError("missing_completion_message")
        preceding = {}
        for field in self.fields:
            if field.show_when:
                source = preceding.get(field.show_when.field_id)
                if source is None or source.type != "single" or field.show_when.equals not in source.options:
                    raise ValueError("invalid_display_rule")
            preceding[field.id] = field
        return self


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def validate_answers(schema: FormSchema, answers: dict, photos: dict[str, str] | None = None) -> tuple[dict, dict]:
    """Return normalized answers and safe field error codes without echoing user input."""
    photos = photos or {}
    if answers.keys() - {field.id for field in schema.fields if field.type != "photo"} or photos.keys() - {field.id for field in schema.fields if field.type == "photo"}:
        return {}, {"_form": "unknown_field"}
    normalized, errors = {}, {}
    for field in schema.fields:
        if field.show_when and normalized.get(field.show_when.field_id) != field.show_when.equals:
            continue
        if field.type == "photo":
            if field.id in photos:
                normalized[field.id] = photos[field.id]
            elif field.required:
                errors[field.id] = "required"
            continue
        value = answers.get(field.id)
        if value is None or (isinstance(value, str) and not value.strip()) or (field.type in {"multiple", "cascade"} and value == []):
            if field.required:
                errors[field.id] = "required"
            continue
        try:
            if field.type == "multiple":
                if not isinstance(value, list) or len(value) > len(field.options) or any(not isinstance(item, str) or item not in field.options for item in value) or len(set(value)) != len(value):
                    raise ValueError
                value = [option for option in field.options if option in value]
            elif field.type == "cascade":
                if not isinstance(value, list) or len(value) != 2 or not all(isinstance(item, str) for item in value) or not any(group.label == value[0] and value[1] in group.options for group in field.groups):
                    raise ValueError
            elif not isinstance(value, str):
                raise ValueError
            else:
                value = _clean(value)
                if field.type in TEXT_LIMITS and len(value) > TEXT_LIMITS[field.type]:
                    raise ValueError
                if field.type == "single" and value not in field.options:
                    raise ValueError
                if field.type == "number" and not re.fullmatch(r"-?[0-9]{1,18}(?:\.[0-9]{1,8})?", value):
                    raise ValueError
                if field.type == "date":
                    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                        raise ValueError
                    date.fromisoformat(value)
            normalized[field.id] = value
        except ValueError:
            errors[field.id] = "invalid"
    return normalized, errors
