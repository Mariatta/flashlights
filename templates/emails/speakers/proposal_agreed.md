{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

Hi {{ presenter.display_name }},

Thank you for saying yes. You are now on this proposal for **{{ conference.name }}**:

- **{{ session.title }}** ({{ session.kind.name }}){% if proposer %}, proposed by {{ proposer.display_name }}{% endif %}

It is a proposal, not a session on the program yet: the team has not answered it. We will email you when they do. There is nothing you need to do until then.

## Your account

- **Username:** {{ user.username }}
- **Email:** {{ presenter.email }}

To sign in again, use **Send me a sign-in code** on the login page and we will email you a code: <{{ login_url }}>

{% endblock content %}
