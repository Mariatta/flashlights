{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

Hi {{ presenter.display_name }},

{% if proposer %}Thank you for proposing **{{ session.title }}** with {{ proposer }} for {{ conference.name }}.{% else %}Thank you for proposing **{{ session.title }}** for {{ conference.name }}.{% endif %} We are not able to take it this time.

We had more proposals than places, and turning one down says nothing about you or the work. We would be glad to see you propose again another year, and we hope you will join us at the event.

{% endblock content %}
