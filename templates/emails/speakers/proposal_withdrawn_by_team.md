{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

Hi {{ presenter.display_name }},

The organizing team has withdrawn the proposal **{{ session.title }}** for {{ conference.name }}.

It is kept under My proposals, where you can send it again: <{{ proposals_url }}>

If this was a mistake, just reply to this email.

{% endblock content %}
