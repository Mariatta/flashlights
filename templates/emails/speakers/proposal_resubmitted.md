{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

Hi {{ presenter.display_name }},

The proposal **{{ session.title }}** for {{ conference.name }} has been resubmitted by {{ sender }}.

{% endblock content %}
