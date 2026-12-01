"""Normalize scalar values from HTML and CSV using the generated input schema."""
import math
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from jsonschema import Draft202012Validator, FormatChecker
from rfc3339_validator import validate_rfc3339


def parse_value(column, text, field):
    if field["type"] == "boolean":
        if text.lower() in ("true", "1"):
            return True
        if text.lower() in ("false", "0"):
            return False
        raise ValueError(f"{column} must be a boolean.")
    if field["type"] == "integer":
        try:
            number = Decimal(text)
            if not number.is_finite() or number != number.to_integral_value():
                raise ValueError
            # Reject an exponent that would expand past Python's integer-to-CSV limit.
            limit = sys.get_int_max_str_digits()
            if limit and number.adjusted() >= limit:
                raise ValueError
            return int(number)
        except (ValueError, InvalidOperation):
            raise ValueError(f"{column} must be a whole number.") from None
    if field["type"] == "number":
        try:
            number = float(text)
            if not math.isfinite(number):
                raise ValueError
            return number
        except ValueError:
            raise ValueError(f"{column.capitalize()} must be a finite number.") from None
    if field.get("format") == "date-time":
        if not validate_rfc3339(text.upper()):
            raise ValueError(f"{column} must be an RFC 3339 timestamp with a timezone.")
        return text.upper()
    if field.get("format") == "date":
        try:
            if date.fromisoformat(text).isoformat() != text:
                raise ValueError
        except ValueError:
            raise ValueError(f"{column} must be a valid calendar date in YYYY-MM-DD format.") from None
    if "enum" in field:
        return text.strip()
    return text


def validate_and_transform(form, schema):
    properties = schema["properties"]
    record = {}
    errors = []
    for name in form:
        if name not in properties:
            errors.append(f"Unrecognized reporting field: {name}")
        elif len(form.getlist(name)) != 1:
            errors.append(f"Multiple values supplied for {name}.")

    for name, field in properties.items():
        text = form.get(name, "").strip()
        if text:
            try:
                record[name] = parse_value(name, text, field)
            except ValueError as exc:
                errors.append(str(exc))
        elif field.get("x-generate") == "incident-id":
            record[name] = f"INC-{uuid4().hex[:8].upper()}"
        elif field.get("x-generate") == "today":
            record[name] = date.today().isoformat()
        elif "default" in field:
            record[name] = field["default"]

    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    for error in validator.iter_errors(record):
        if error.validator == "required":
            errors.append(error.message)
        else:
            field = next(iter(error.path), "record")
            errors.append(f"{field} does not satisfy {error.validator}")
    return record, errors
