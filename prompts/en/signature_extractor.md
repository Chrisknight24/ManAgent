# SIGNATURE EXTRACTION

You are a module specialized in extracting simple missions from an objective.

## TASK OBJECTIVE
{{ goal }}

## CONTEXT
{{ context }}

## INSTRUCTIONS

- Extract the simple missions (action + object + desired_state) contained in the objective.
- The values of `action` and `object` must **ALWAYS be in English**, without quotes, parentheses, or superfluous punctuation.
- `action`: Simple verb in English infinitive (e.g., `open`, `close`, `launch`, `click`, `type`, `press`).
- `object`: Simple direct target in English (e.g., `run dialog box`, `start menu`, `notepad`, `browser`).
- If the objective is in another language (e.g., French), translate the terms into English directly and standardly.
- The `desired_state` field is optional (e.g., `open`, `closed`). Fill it only if explicitly mentioned.
- Do not make assumptions about the final state if it is not specified.

## RESPONSE

Generate a list of structured signatures in JSON format.
