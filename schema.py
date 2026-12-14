"""Read one form or CSV value using the type and limits in direct-hds.json."""
from datetime import date
import math
from decimal import Decimal, InvalidOperation
import sys

from rfc3339_validator import validate_rfc3339


def parse_value(column, text, field):
    """Return a typed value or a field-specific error. Error messages never echo report contents."""
    kind = field["type"]
    value = text
    if kind == "integer":
        try:
            # Decimal preserves all digits in historical counts such as 2.0 and 1.2e2.
            number = Decimal(text)
            if not number.is_finite() or number != number.to_integral_value():
                raise ValueError
            # A tiny input such as 1e99999999 must not expand into a huge integer in memory.
            # adjusted() counts digits before the decimal point, minus one.
            limit = sys.get_int_max_str_digits() or sys.int_info.default_max_str_digits
            if number.adjusted() >= limit and number:
                raise ValueError
            value = int(number)
        except (InvalidOperation, ValueError):
            raise ValueError(f"{column} must be a whole number within the supported size.") from None
    elif kind == "number":
        try:
            value = float(text)
            # Python accepts infinity and NaN; these are not measurements.
            if not math.isfinite(value):
                raise ValueError
        except ValueError:
            raise ValueError(f"{field['title']} must be a finite number.") from None
    elif kind == "date":
        try:
            # Round-tripping through ISO format also rejects compact dates and ISO week dates.
            if date.fromisoformat(text).isoformat() != text:
                raise ValueError
        except ValueError:
            raise ValueError(f"{column} must be a calendar date in YYYY-MM-DD format.") from None
    elif kind == "year-month":
        # A de-identified date keeps only its month (R3.4), e.g. 2026-03.
        try:
            if date.fromisoformat(text + "-01").isoformat() != text + "-01":
                raise ValueError
        except ValueError:
            raise ValueError(f"{column} must be a month in YYYY-MM format.") from None
    elif kind == "date-time":
        value = text.upper()
        if not validate_rfc3339(value):
            raise ValueError(f"{column} must be an RFC 3339 timestamp with a timezone.")
    elif kind == "boolean":
        if text.lower() in ("true", "1"):
            value = True
        elif text.lower() in ("false", "0"):
            value = False
        else:
            raise ValueError(f"{column} must be a boolean.")
    elif kind != "string":
        raise ValueError(f"Unknown input type for {column}: {kind}")
    if "enum" in field:
        # Legacy choice cells may have padding; a blank cell represents a missing optional value.
        if isinstance(value, str):
            value = value.strip()
        if value != "" and value not in field["enum"]:
            raise ValueError(f"{column} must be one of the configured choices.")
    if "minLength" in field and len(value) < field["minLength"]:
        raise ValueError(f"{field['title']} is too short.")
    if "minimum" in field and value < field["minimum"]:
        raise ValueError(f"{field['title']} must be at least {field['minimum']}.")
    if "maximum" in field and value > field["maximum"]:
        raise ValueError(f"{field['title']} must be at most {field['maximum']}.")
    return value


def validate_and_transform(form, fields):
    """Read Flask's submitted controls using the configured fields. Return a record and any errors."""
    record = {}
    errors = []
    for name in form:
        if name not in fields:
            errors.append(f"Unrecognized reporting field: {name}")
        # A normal HTML control sends one value. Taking only the first would drop data.
        elif len(form.getlist(name)) != 1:
            errors.append(f"Multiple values supplied for {name}.")
    for name, field in fields.items():
        if not field.get("visible", True) and name in form:
            errors.append(f"{name} cannot be supplied by the reporter.")
            continue
        text = form.get(name, "").strip()
        if not text:
            if field.get("generate") == "incident-id":
                # Assigned when the report is saved (report_csv.save_report): the next number
                # for its organisation, e.g. KCEI-2026-0007. Nothing to read from the form.
                continue
            elif field.get("generate") == "today":
                text = date.today().isoformat()
            elif "default" in field:
                text = str(field["default"])
            elif field.get("required"):
                errors.append(f"{field['title']} is required.")
        if text:
            try:
                record[name] = parse_value(name, text, field)
            except ValueError as exc:
                errors.append(str(exc))
    return record, errors