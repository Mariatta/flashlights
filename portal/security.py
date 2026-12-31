"""Where a security problem is reported, on every instance.

A problem in the software goes to the core's private report form on GitHub.
A problem with one instance goes to whoever runs it, named by the optional
``SECURITY_CONTACT``: an email address or an ``https://`` page.
"""

from dataclasses import dataclass
from urllib.parse import quote

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import URLValidator, validate_email

#: GitHub's private vulnerability report form for the core. SECURITY.md, the
#: issue chooser and the docs link to the same address.
CORE_REPORT_URL = "https://github.com/mariatta/flashlights/security/advisories/new"


@dataclass(frozen=True)
class SecurityContact:
    """The instance's own contact: what a page shows and what it links to."""

    label: str
    url: str


def contact_from_env(environ):
    """``SECURITY_CONTACT`` as a :class:`SecurityContact`, None when unset.
    Anything but an email address or an https URL is a configuration error:
    a mistyped contact would lose reports without a sign."""
    value = environ.get("SECURITY_CONTACT", "").strip()
    if not value:
        return None
    try:
        if "://" in value:
            URLValidator(schemes=["https"])(value)
            return SecurityContact(label=value, url=value)
        validate_email(value)
    except ValidationError:
        raise ImproperlyConfigured(
            "SECURITY_CONTACT must be an email address or an https:// URL, "
            f"not {value!r}"
        ) from None
    return SecurityContact(label=value, url=f"mailto:{quote(value, safe='@')}")
