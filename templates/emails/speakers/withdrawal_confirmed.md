{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

Hi {{ presenter.display_name }},

We have your withdrawal from **{{ session.title }}** at {{ conference.name }}. Thank you for telling us, and the organizing team has been told.

{% if cancelled %}
Nobody else had confirmed on it, so the session is cancelled and off the program. There is nothing more for you to do for it: its open to-dos have been closed.
{% else %}
Others are still on the session, so it stays on the program for now. The organizing team decides what happens next and will be in touch. You will get no more reminders about its to-dos.
{% endif %}

Your dashboard shows where everything else stands: <{{ dashboard_url }}>

If this was a mistake, or things change, just reply to this email.

{% endblock content %}
