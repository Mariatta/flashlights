{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

Hi {{ presenter.display_name }},

Thank you for accepting. Your account for **{{ conference.name }}** is ready.

## Your account

- **Username:** {{ user.username }}
- **Email:** {{ presenter.email }}

To sign in again, use **Send me a sign-in code** on the login page and we will email you a code: <{{ login_url }}>

If you prefer a password, set one here: <{{ password_url }}>

## What happens next

{% if proposals_open %}Tell us about the session you would like to give: <{{ propose_url }}>

The team reads every proposal and answers by email. You are on the program once yours is accepted.{% else %}We are not taking session proposals right now. The team will be in touch about your session.{% endif %}

{% endblock content %}
