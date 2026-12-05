{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

**{{ speaker }}** ({{ presenter.email }}) has withdrawn from a session of {{ conference.name }}.

- **{{ title }}** ({{ session.kind.name }})
- {% if starts %}Scheduled {{ starts|date:"l j F, H:i" }} {{ timezone }}, {{ where }}{% else %}Not scheduled yet{% endif %}
{% if cancelled %}
- Nobody else has confirmed on it, so **the session is cancelled**: it is off the public schedule and its open checklist items are skipped.
{% else %}
- Still on it: {{ remaining }}. **The session is unchanged and waiting for you**: remove {{ speaker }} from it, or cancel it.
{% endif %}
{% if note %}

Their message, as written:

```
{{ note }}
```
{% endif %}

{% if cancelled %}
Follow up from the session page, where you can restore it if someone else can give it: <{{ session_url }}>
{% else %}
Follow up from the session page: <{{ session_url }}>
{% endif %}

{% endblock content %}
