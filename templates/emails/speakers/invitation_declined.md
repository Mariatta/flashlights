{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

Hi {{ sender_name }},

{{ declined_by_name }} declined your invitation to {% if named %}collaborate on the proposal **{{ session_title }}** for **{{ conference.name }}**{% elif session %}be part of **{{ conference.name }}** with **{{ session_title }}**{% else %}propose a session for **{{ conference.name }}**{% endif %}.

{% endblock content %}
