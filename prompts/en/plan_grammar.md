## STEP GRAMMAR

Each step N automatically produces two channels:
- `$@_bool_step_N`: True if step N succeeded (for a yes/no perception: yes), False otherwise (no, or failure).
- `$@_data_step_N`: the returned text / data.

### Variables
- Only cite AUTO names (`$@_data_step_N`, `$@_bool_step_N`) or REGISTRY names.
- `output_variable_name` (e.g. `data_result`) creates `$@_bool_<root>` and `$@_data_<root>`. Never double the prefix (`$@_bool_bool_...` forbidden).
- A step uses only variables from EARLIER steps.
- `output_variable_name` NEVER goes into `tool_args_json` (top-level field only).
- Copy names EXACTLY; never invent a suffix.
{% if targets_enabled %}
- `output_target_name` names a produced target, reused as `$@_<name>` only in a consumer argument.
- A consuming action receives a local name produced before it; a missing required target parameter invalidates the plan.
- Create a target with a tool whose contract declares `produces`; otherwise `output_target_name` is forbidden.
- First target: `perceive_understand` + `source_tool` + `target_producer` + `target_description` + `output_target_name`, then consume `$@_<name>`. Never guess a candidate key (`t1`, `preset_*`): it only exists at runtime.
{% endif %}

### Conditions (`execute_if`) — two forms only
- `$@_bool_step_N == True` (or `== False`): step N succeeded (or failed). For a yes/no perception (`perceive_understand` + `format_response="yes or no"` + `expected_result="any"`), this is the VERDICT: True = yes, False = no (a "no" is a value, not a failure).
- `$@_data_step_N == "exact text"` (or `!=`): what it returned, comparing the TEXT.
- `and` / `or` allowed. FORBIDDEN: `.result`, `.data`, `IN`, `CONTAINS`, functions.

> Do not branch a yes/no perception on `$@_data_step_N == "yes"/"no"`: on "no", `data` may be a fallback description. The boolean carries the verdict.

### Advanced step fields
- `is_crucial: true`: highlights the data in the RUM (Mission Useful Registry). Reserve it for data that ANSWERS the question (result, value, final confirmation), never for intermediate artefacts.
- `should_world_state_change_after_action: true`: you expect a visible change after the action (else absent / `false`).
- `verify_with`: name of a `[perception]` tool to check a subtle effect (default `get_world_state`).
- `waiting_ms`: 0..30000 ms. Absent = default applied (declared host, else 3000 ms). BEFORE if reading, AFTER if acting.
- `execute_skill`: only if a matching skill is listed. All its required parameters must be filled (`@$_param_...`, never empty).

### Analyzing data or an image
`llm_analyze_data` handles ONLY an already-produced variable (`source: "$@_data_xxx"`). There is no magic source (`current_screen`). For visuals: first a capture tool → `output_variable_name`, then use its result; otherwise the harness will warn at convergence. Pass `$@_data_...` to `llm_analyze_data` (declared image: `$@_data_<step>_<field>`). Never an `abstract_task` to inspect a variable: direct `tool_call`.

{# P-D (GO 03/11): the final checklist now lives in the separate include
   `plan_checklist.md` (anti-duplicate — the planner prompt has its own
   dedicated CHECKLIST and does NOT load this include;
   skill_repair / skill_synthesis include it explicitly). #}
