{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

**{{ speaker }}** ({{ presenter.email }}) has withdrawn from a session of {{ conference.name }}.

- **{{ title }}** ({{ session.kind.name }})
- {% if starts %}Scheduled {{ starts|date:"l j F, H:i" }} {{ timezone }}, {{ where }}{% else %}Not scheduled yet{% endif %}
{% if cancelled %}
- **The session is cancelled**: it is off the public schedule and its open checklist items are skipped.
{% else %}

**{% if remaining %}Because {{ remaining }} {% if several %}are{% else %}is{% endif %} still on it, the session{% else %}The session{% endif %} has not been cancelled and stays on the program.** It is waiting for you: remove {{ speaker }} from it, cancel it, or put them back if they can give it after all.
{% endif %}
{% if note %}

Their message, as written:

```
{{ note }}
```
{% endif %}

{% if cancelled %}
Follow up from the session page, where you can restore it if someone else can give it, or if {{ speaker }} can after all: <{{ session_url }}>
{% else %}
Follow up from the session page: <{{ session_url }}>
{% endif %}

{% endblock content %}
