"""Normalize scalar values from HTML and CSV using the generated input schema."""
import math
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from jsonschema import Draft202012Validator, FormatChecker

# jsonschema uses the installed RFC 3339 checker for timestamp strings.
FORMATS = FormatChecker()


def parse_value(column, text, field):
    """Convert one HTML or CSV string to the Python type in field. Raise a column-specific error on invalid input."""
    if field["type"] == "boolean":
        # Browsers send strings. Accept the boolean spellings already present in historical report files.
        if text.lower() in ("true", "1"):
            return True
        if text.lower() in ("false", "0"):
            return False
        raise ValueError(f"{column} must be a boolean.")
    # CSVs may contain 2.0 for a count. Decimal distinguishes a whole number
    # from a fractional one without silently rounding through a float.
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
            # NaN and infinity are valid Python floats but cannot be geographic coordinates or JSON numbers.
            number = float(text)
            if not math.isfinite(number):
                raise ValueError
            return number
        except ValueError:
            raise ValueError(f"{column.capitalize()} must be a finite number.") from None
    # HTML and CSV both carry dates as text. Use the same calendar and timestamp
    # rules as the JSON Schema validator before constructing an RDF literal.
    kind = field.get("format")
    if kind == "date-time":
        text = text.upper()  # Normalize t/z while preserving every fractional second.
        if not FORMATS.conforms(text, kind):
            raise ValueError(f"{column} must be an RFC 3339 timestamp with a timezone.")
    if kind == "date" and not FORMATS.conforms(text, kind):
        raise ValueError(f"{column} must be a valid calendar date in YYYY-MM-DD format.")
    if "enum" in field:
        return text.strip()
    return text


def validate_and_transform(form, schema):
    """Read submitted form values, generate configured defaults and return the normalized record and its validation messages."""
    properties = schema["properties"]
    record = {}
    errors = []
    # Flask stores repeated values under the same name. Reading just form[name]
    # would silently discard extras from a malformed submission.
    for name in form:
        if name not in properties:
            errors.append(f"Unrecognized reporting field: {name}")
        elif len(form.getlist(name)) != 1:
            errors.append(f"Multiple values supplied for {name}.")

    for name, field in properties.items():
        if field.get("readOnly") and name in form:
            errors.append(f"{name} cannot be supplied by the reporter.")
            continue
        text = form.get(name, "").strip()
        if text:
            try:
                record[name] = parse_value(name, text, field)
            except ValueError as exc:
                errors.append(str(exc))
        elif field.get("x-generate") == "incident-id":
            # uuid4 uses random bytes, avoiding any identifying information in an automatically assigned ID.
            record[name] = f"INC-{uuid4().hex[:8].upper()}"
        elif field.get("x-generate") == "today":
            # Use the server calendar on submission, even when the form was opened yesterday.
            record[name] = date.today().isoformat()
        elif "default" in field:
            record[name] = field["default"]

    # JSON Schema checks the typed record as a whole; FormatChecker also checks dates.
    validator = Draft202012Validator(schema, format_checker=FORMATS)
    for error in validator.iter_errors(record):
        if error.validator == "required":
            errors.append(error.message)
        else:
            # The first validation path element is the CSV field name. Keep the submitted value out of the error.
            field = next(iter(error.path), "record")
            errors.append(f"{field} does not satisfy {error.validator}")
    return record, errors
