{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

Hi {{ presenter.display_name }},

{{ leaving }} has withdrawn from the proposal **{{ session.title }}** for {{ conference.name }}, so it is now yours. It is still waiting for an answer.

You can read, change or withdraw it under My proposals: <{{ proposals_url }}>
{% if profile_url %}
The team also reads your answers to its questions about you. Please check them on your profile: <{{ profile_url }}>
{% endif %}
{% endblock content %}
