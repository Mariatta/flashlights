{% extends "emails/base_email.md" %}
{% load i18n %}
{% block content %}

**{{ speaker }}** ({{ presenter.email }}) has withdrawn from a proposal for {{ conference.name }}.

- **{{ title }}** ({{ session.kind.name }})
{% if withdrawn %}
- **The proposal is withdrawn**: nobody else could hold it.
{% elif new_proposer %}
- **The proposal is still waiting for an answer**, and it is now {{ new_proposer }}'s.
{% else %}
- **The proposal is still waiting for an answer**, with {{ remaining }} on it.
{% endif %}
{% if note %}

Their message, as written:

```
{{ note }}
```
{% endif %}

{% if not withdrawn %}
If they ask for the whole proposal to be withdrawn, you can do that from its page: <{{ session_url }}>
{% else %}
The proposal's page: <{{ session_url }}>
{% endif %}

{% endblock content %}
