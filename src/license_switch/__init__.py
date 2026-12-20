"""license-switch: Safe, stdlib-only open-source license switcher and auditor."""

from .core import (
    BACKUP_DIR_NAME,
    LEGAL_WARNINGS,
    AuditReport,
    Contributor,
    FileChange,
    ForkCheckResult,
    SwitchResult,
    audit_repo,
    revert_license,
    switch_license,
)
from .templates import LicenseTemplate, get_template, list_templates, register_template

__all__ = [
    "AuditReport",
    "BACKUP_DIR_NAME",
    "Contributor",
    "FileChange",
    "ForkCheckResult",
    "LEGAL_WARNINGS",
    "LicenseTemplate",
    "SwitchResult",
    "audit_repo",
    "get_template",
    "list_templates",
    "register_template",
    "revert_license",
    "switch_license",
]

__version__ = "0.1.0"
