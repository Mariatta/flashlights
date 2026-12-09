{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

Hi {{ presenter.display_name }},

{{ sender }} has sent the proposal **{{ session.title }}** for {{ conference.name }} again. It went back with {{ sender }} alone, so you are not on it for now.

If you are still presenting it, just reply to this email and we will put you back.

{% endblock content %}
