{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

Hi {{ presenter.display_name }},

{% if by %}{{ by }} has{% else %}The organizing team has{% endif %} withdrawn the proposal **{{ session.title }}** for {{ conference.name }}.

{% if proposals_url %}It is kept under My proposals, where you can send it again: <{{ proposals_url }}>

If this was a mistake, just reply to this email.{% else %}It is kept. If you still want to present it, just reply to this email.{% endif %}

{% endblock content %}
