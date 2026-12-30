"""The "Report a security issue" page and its machine-readable twin,
``/.well-known/security.txt`` (RFC 9116)."""

from datetime import timedelta

from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone

from portal.branding import core_docs_url
from portal.security import CORE_REPORT_URL

#: The RFC asks for an expiry under a year away. The file is written on each
#: request from the live configuration, so the date only limits saved copies.
EXPIRES_AFTER = timedelta(days=90)


def report(request):
    """Who to tell, for the software and for this instance."""
    return render(
        request,
        "portal/security.html",
        {
            "core_report_url": CORE_REPORT_URL,
            "security_contact": settings.SECURITY_CONTACT,
        },
    )


def security_txt(request):
    """The instance's own contact comes first: the RFC reads the order as
    preference, and a scanner that found this file was looking at a site."""
    contact = settings.SECURITY_CONTACT
    expires = timezone.now() + EXPIRES_AFTER
    lines = [f"Contact: {contact.url}"] if contact else []
    lines += [
        f"Contact: {CORE_REPORT_URL}",
        f"Expires: {expires:%Y-%m-%dT%H:%M:%SZ}",
        "Preferred-Languages: en",
        f"Policy: {core_docs_url()}security/",
    ]
    return HttpResponse(
        "\n".join(lines) + "\n", content_type="text/plain; charset=utf-8"
    )
