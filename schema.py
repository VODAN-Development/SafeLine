"""Static form defaults and normalization. Semantic constraints come from RDF."""
import uuid
from datetime import date
import math
from jsonschema import Draft202012Validator, FormatChecker
from hds_mapping import CSV_FIELDS
from input_schema import current_input_schema

CSV_HEADERS = ["incident_id", *CSV_FIELDS]
FORM_DEFAULTS = {"incident_time_range": "Unknown", "violence_type": "Other",
                 "num_victims": 1, "victim_gender": "Unknown"}


def validate_and_transform(form_data):
    schema = current_input_schema()
    record = {}
    errors = []
    # Only the fixed HTML columns can be saved by the static form.
    for field in CSV_HEADERS:
        definition = schema["properties"][field]
        value = form_data.get(field, "").strip()
        if not value:
            if field == "incident_id":
                value = f"INC-{uuid.uuid4().hex[:8].upper()}"
            elif field in ("date_received", "date_recorded"):
                value = date.today().isoformat()
            elif field in FORM_DEFAULTS:
                value = FORM_DEFAULTS[field]
            else:
                continue
        try:
            if definition["type"] == "boolean":
                if value not in ("true", "false", "1", "0"):
                    raise ValueError
                value = value in ("true", "1")
            elif definition["type"] == "integer":
                value = int(value)
            elif definition["type"] == "number":
                value = float(value)
                if not math.isfinite(value):
                    raise ValueError
        except (ValueError, TypeError):
            errors.append(f"Invalid value for {field}")
            continue
        record[field] = value
    if "incident_date" not in record:
        errors.append("incident_date is required by the reporting form")
    # Additional approved CSV columns may be supplied upstream before publication.
    # At capture time only require values this static record can contain.
    required = []
    for field in schema["required"]:
        if field in CSV_HEADERS:
            required.append(field)
    form_schema = dict(schema, required=required)
    validator = Draft202012Validator(form_schema, format_checker=FormatChecker())
    for error in validator.iter_errors(record):
        field = next(iter(error.path), "record")
        errors.append(f"{field} does not satisfy {error.validator}")
    return record, errors
