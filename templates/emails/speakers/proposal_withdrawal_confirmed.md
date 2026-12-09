{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

Hi {{ presenter.display_name }},

We have your withdrawal from the proposal **{{ session.title }}** for {{ conference.name }}. Thank you for letting the organizing team know.

{% if withdrawn %}
The proposal is withdrawn. It is kept under My proposals, where you can send it again: <{{ proposals_url }}>
{% else %}
The proposal stays with {{ remaining }}.
{% endif %}

If this was a mistake, just reply to this email.

{% endblock content %}
