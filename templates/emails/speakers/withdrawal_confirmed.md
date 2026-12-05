{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

Hi {{ presenter.display_name }},

We have your withdrawal from **{{ session.title }}** at {{ conference.name }}. Thank you for telling us, and the organizing team has been told.

{% if cancelled %}
The session is cancelled and has been taken off the schedule and the calendar feeds. There is nothing more for you to do for it.
{% else %}
Because there is still an active co-presenter, the session stays on the program. If you want it cancelled for the other speakers as well, reply to this email and the organizing team will cancel it for you. You will get no more reminders about its to-dos.
{% endif %}

Your dashboard shows where everything else stands: <{{ dashboard_url }}>

If this was a mistake, or things change, just reply to this email.

{% endblock content %}
