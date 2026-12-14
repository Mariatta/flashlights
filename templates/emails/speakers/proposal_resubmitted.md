{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

Hi {{ presenter.display_name }},

The proposal **{{ session.title }}** for {{ conference.name }} has been resubmitted by {{ sender }}.
{% if proposals_url %}
You can read it under My proposals: <{{ proposals_url }}>
{% endif %}
{% endblock content %}
