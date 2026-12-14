"""
System roles and permissions (R4.1).

These are the roles of people who USE SafeLine. They decide what a user may
do in the app. They are different from the provenance roles recorded about
each report (entered by, authored by, reported by, source, witness), which
are defined in schema.py.

A user can have more than one role. A permission is granted when at least
one of the user's roles has it.
"""

# Everything the app lets a user do. Each route checks one of these.
SUBMIT_REPORT = "submit_report"          # fill in the incident form
VIEW_OWN_REPORTS = "view_own_reports"    # see reports you entered or authored
VIEW_ALL_REPORTS = "view_all_reports"    # see all identifiable reports
REVIEW_REPORTS = "review_reports"        # mark verified / needs correction / rejected
RELEASE_DATA = "release_data"            # de-identify and upload to the triple store
VIEW_AGGREGATES = "view_aggregates"      # de-identified counts only
MANAGE_USERS = "manage_users"            # accounts and roles
INSPECT_MODEL = "inspect_model"          # field configuration and ontology browser

ROLES = {
    "collector": {
        "label": "Collector",
        "description": "Enters incident reports and sees their own reports.",
        "permissions": {SUBMIT_REPORT, VIEW_OWN_REPORTS},
    },
    "reviewer": {
        "label": "Reviewer / QA",
        "description": "Checks reports for quality and marks them verified or needing correction.",
        "permissions": {VIEW_ALL_REPORTS, REVIEW_REPORTS},
    },
    "steward": {
        "label": "Data steward",
        "description": "Decides which verified reports are de-identified and released to the triple store.",
        "permissions": {VIEW_ALL_REPORTS, RELEASE_DATA, VIEW_AGGREGATES},
    },
    "analyst": {
        "label": "Analyst",
        "description": "Works with de-identified, aggregated data only. Never sees individual reports.",
        "permissions": {VIEW_AGGREGATES},
    },
    "admin": {
        "label": "Administrator",
        "description": "Manages accounts and roles and inspects the data model. Has no access to report content.",
        "permissions": {MANAGE_USERS, INSPECT_MODEL},
    },
}

# Combinations that undo the separation of duties. A reviewer who could also
# release data would be able to approve and publish their own decision alone.
FORBIDDEN_COMBINATIONS = [
    {"reviewer", "steward"},
]


def permissions_for(roles):
    perms = set()
    for role in roles:
        perms |= ROLES.get(role, {}).get("permissions", set())
    return perms


def has_permission(user, permission):
    if not user or not user.get("active", False):
        return False
    return permission in permissions_for(user.get("roles", []))


def check_role_combination(roles):
    """Return an error message when roles are unknown or not allowed together."""
    unknown = [r for r in roles if r not in ROLES]
    if unknown:
        return f"Unknown role(s): {', '.join(unknown)}."
    if not roles:
        return "A user needs at least one role."
    for combo in FORBIDDEN_COMBINATIONS:
        if combo <= set(roles):
            labels = " and ".join(ROLES[r]["label"] for r in sorted(combo))
            return f"{labels} cannot be combined in one account (separation of duties)."
    return None
