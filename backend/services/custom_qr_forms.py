"""Data contract for anonymously submitted, versioned QR forms."""

import json
import re
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CHOICE_TYPES = {"single", "multiple"}
TEXT_LIMITS = {"text": 200, "textarea": 2000}


def _clean(value: str) -> str:
    value = value.strip()
    if any((ord(ch) < 32 and ch not in "\n\r\t") or 0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        raise ValueError("invalid_characters")
    return value


class FormField(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,39}$")
    label: str = Field(max_length=80)
    type: Literal["text", "textarea", "number", "single", "multiple", "date"]
    help: str = Field(default="", max_length=300)
    required: bool = False
    options: list[str] = Field(default_factory=list, max_length=30)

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
        return self


class FormSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    title: str = Field(max_length=100)
    description: str = Field(default="", max_length=1000)
    fields: list[FormField] = Field(default_factory=list, max_length=30)

    @field_validator("title", "description")
    @classmethod
    def normalize_text(cls, value: str) -> str:
        return _clean(value)

    @model_validator(mode="after")
    def check_schema(self):
        if not self.title or len({field.id for field in self.fields}) != len(self.fields):
            raise ValueError("invalid_form_definition")
        return self


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def validate_answers(schema: FormSchema, answers: dict) -> tuple[dict, dict]:
    """Return normalized answers and safe field error codes without echoing user input."""
    if answers.keys() - {field.id for field in schema.fields}:
        return {}, {"_form": "unknown_field"}
    normalized, errors = {}, {}
    for field in schema.fields:
        value = answers.get(field.id)
        if value is None or (isinstance(value, str) and not value.strip()) or (field.type == "multiple" and value == []):
            if field.required:
                errors[field.id] = "required"
            continue
        try:
            if field.type == "multiple":
                if not isinstance(value, list) or len(value) > len(field.options) or any(not isinstance(item, str) or item not in field.options for item in value) or len(set(value)) != len(value):
                    raise ValueError
                value = [option for option in field.options if option in value]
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
