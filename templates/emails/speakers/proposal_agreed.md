{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

Hi {{ presenter.display_name }},

Thank you for accepting the invitation. You are now on this proposal for **{{ conference.name }}**:

- **{{ session.title }}** ({{ session.kind.name }}){% if proposer %}, proposed by {{ proposer.display_name }}{% endif %}

The team has yet to decide on it.

## Your account

- **Username:** {{ user.username }}
- **Email:** {{ presenter.email }}

To sign in again, use **Send me a sign-in code** on the login page and we will email you a code: <{{ login_url }}>

{% endblock content %}
