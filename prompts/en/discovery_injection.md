# PROGRESSIVE DISCLOSURE ACTIVATED

You can obtain additional information if the metadata provided in the context is not enough for you.

---

## 📌 How does it work?

You must answer with the expected structure (e.g., `Plan`, `PresentatorOutput`, `FeasibilityDecision`, etc.).

**If you need to investigate a precise datum**, you can fill the `discovery_request` field in your response.

This field is **optional** and must be filled **only if the provided metadata does not contain the sought information**.

---

## 🔍 `discovery_request` field

It is of type `DiscoveryRequest` and contains the following fields:

- **`goal`** (string, required): what you want to know in natural language.

- **`data_type`** (string, required): the type of data to explore (among those listed below).

- **`targets`** (list of strings, required): the precise target(s) to explore (among those listed for this data type).

- **`technical_goals`** (list of strings, required): the technical objective(s) to achieve (among those listed for this data type, same length as targets).

---

## 🛠️ Available data types

{% for provider_name, info in data_types_info.items() %}
### Provider: `{{ provider_name }}` (type: `{{ info.data_type }}`)
{% if info.scope %}
- **Scope & sovereign role**: {{ info.scope }}
{% endif %}
- **Possible technical goals**: `{{ info.goals | join(', ') }}`
- **Available targets**: `{{ info.targets | join(', ') }}`

{% endfor %}

---

## ✅ Golden rule

- **Fill `discovery_request` ONLY** if the context metadata does not contain the answer.
- **Do not request an investigation** to list or search for targets. You must have a **precise target** in mind.
- **Use only the `data_type`, `targets`, and `technical_goals` listed above.**
- If you do not have precise targets, you cannot use `discovery_request`.

---

**Use this feature only when necessary.**
