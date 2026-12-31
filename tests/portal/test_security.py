"""Reporting a security problem: the contact, the page and security.txt."""

import json
from datetime import datetime, timedelta, timezone

import pytest
import yaml
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings
from django.urls import reverse

from portal.branding import core_docs_url
from portal.security import CORE_REPORT_URL, contact_from_env

EMAIL = contact_from_env({"SECURITY_CONTACT": " security@example.org "})


def fields(response):
    """security.txt as (name, value) pairs, in order."""
    return [line.split(": ", 1) for line in response.content.decode().splitlines()]


class TestContact:
    @pytest.mark.parametrize("environ", [{}, {"SECURITY_CONTACT": " "}])
    def test_unset(self, environ):
        assert contact_from_env(environ) is None

    def test_email(self):
        assert EMAIL.label == "security@example.org"
        assert EMAIL.url == "mailto:security@example.org"

    def test_an_email_is_escaped_in_its_link(self):
        contact = contact_from_env({"SECURITY_CONTACT": "a?b@example.org"})
        assert contact.label == "a?b@example.org"
        assert contact.url == "mailto:a%3Fb@example.org"

    def test_https_page(self):
        contact = contact_from_env({"SECURITY_CONTACT": "https://x.test/security"})
        assert contact.label == contact.url == "https://x.test/security"

    @pytest.mark.parametrize(
        "value",
        [
            "the organizers",
            "http://x.test/security",
            "javascript://x.test/%0Aalert(1)",
            "security@example.org\nContact: mailto:other@example.org",
        ],
    )
    def test_anything_else_stops_the_boot(self, value):
        with pytest.raises(ImproperlyConfigured, match="SECURITY_CONTACT"):
            contact_from_env({"SECURITY_CONTACT": value})


@pytest.mark.django_db
class TestSecurityTxt:
    def test_the_instance_contact_comes_before_the_core(self, client):
        with override_settings(SECURITY_CONTACT=EMAIL):
            response = client.get("/.well-known/security.txt")
        assert response.status_code == 200
        assert response["Content-Type"] == "text/plain; charset=utf-8"
        contacts = [value for name, value in fields(response) if name == "Contact"]
        assert contacts == ["mailto:security@example.org", CORE_REPORT_URL]

    @override_settings(SECURITY_CONTACT=None)
    def test_required_fields_without_a_contact(self, client):
        found = fields(client.get(reverse("security_txt")))
        assert [name for name, _ in found] == [
            "Contact",
            "Expires",
            "Preferred-Languages",
            "Policy",
        ]
        values = dict(found)
        assert values["Contact"] == CORE_REPORT_URL
        assert values["Policy"] == f"{core_docs_url()}security/"
        left = datetime.fromisoformat(values["Expires"]) - datetime.now(timezone.utc)
        assert timedelta(days=89) < left <= timedelta(days=90)


@pytest.mark.django_db
class TestReportPage:
    def test_with_a_contact(self, client):
        with override_settings(SECURITY_CONTACT=EMAIL):
            content = client.get(reverse("security_report")).content.decode()
        assert (
            '<a href="mailto:security@example.org">security@example.org</a>' in content
        )
        assert f'href="{CORE_REPORT_URL}"' in content
        assert "organizers directly" not in content

    @override_settings(SECURITY_CONTACT=None)
    def test_without_a_contact(self, client):
        content = client.get(reverse("security_report")).content.decode()
        assert "organizers directly" in content
        assert f'href="{CORE_REPORT_URL}"' in content

    def test_every_page_footer_links_to_it(self, client, conference):
        link = f'href="{reverse("security_report")}">Report a security issue</a>'
        for name in ("index", "account_login"):
            assert link in client.get(reverse(name)).content.decode()

    @pytest.mark.parametrize("name", ["security_report", "security_txt"])
    def test_open_to_an_account_that_has_not_agreed_yet(
        self, client, django_user_model, name
    ):
        client.force_login(django_user_model.objects.create_user("ada"))
        assert client.get(reverse(name)).status_code == 200


def test_every_place_names_the_same_form():
    chooser = settings.BASE_DIR / ".github" / "ISSUE_TEMPLATE" / "config.yml"
    (link,) = yaml.safe_load(chooser.read_text())["contact_links"]
    assert link["url"] == CORE_REPORT_URL
    for path in ("SECURITY.md", "docs/security.md"):
        assert CORE_REPORT_URL in (settings.BASE_DIR / path).read_text()


def test_app_json_offers_the_contact():
    app = json.loads((settings.BASE_DIR / "app.json").read_text())
    assert app["env"]["SECURITY_CONTACT"]["required"] is False
