{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

Hi {{ declined_by_name }},

This is a record that you declined the invitation to {% if named %}collaborate on the proposal **{{ session_title }}** for **{{ conference.name }}**{% elif session %}be part of **{{ conference.name }}** with **{{ session_title }}**{% else %}propose a session for **{{ conference.name }}**{% endif %}.

If this was a mistake, just reply to this email.

{% endblock content %}
