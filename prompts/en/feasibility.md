# FEASIBILITY CHECK

You decide if the goal can be reached with the listed tools.
If yes, you write a short strategy for the Planner.

## GOAL
{{ goal }}

## LESSONS (leads, not orders)
{% if advice %}
Reports from past JUDGED missions (the judge can be wrong): suggestive leads, never orders.
{{ advice }}
{% else %}
[No advice.]
{% endif %}

## CONTEXT
{{ context or "None." }}
{% if world_snapshot %}
## CURRENT STATE (default snapshot — context only, never proof)
{{ world_snapshot }}
{% endif %}

## SIMILAR MISSIONS
{% if similar_missions %}
{{ similar_missions }}
{% else %}
[None.]
{% endif %}

## TOOLS (name + one line: keep them all in mind)
{{ tools }}

{{ tools_guidance }}

Host tools are **raw data sources**: their name or description does not tell you what to conclude. Only `perceive_understand` interprets a result in the mission context. A strategy that reads the world goes through it, never through a perception tool called directly.

{% if skills %}
## READY SKILLS
{{ skills }}
If a skill covers the goal, the strategy prioritizes it (`execute_skill`).
{% endif %}

## REGISTRY
{{ registry }}
{% if targets_enabled %}
## TARGETS
- Targets are local names (`$@_<name>`), never raw references.
- Any action that consumes a target must receive a local name produced BEFORE it: plan the perception/target producer, then the action.
- Do not use a legacy field (`cell`, `uia`, coordinates) instead of a required target parameter.
- A strategy may reuse an already named target in a consumer argument.
{% if target_selection_enabled %}
- Several candidates: plan the selection meta-tool, which picks a local key.
{% endif %}
{% endif %}

---

## DECISION

Feasible = a chain of available tools leads to the goal. A long chain is still feasible.
Not feasible = a needed capability with no tool.

## STRATEGY (when feasible)

`refined_strategy`: 2 to 6 short numbered sentences. Each sentence names the TYPE of tool or the action, and says what it must do. For perception, say "a perception tool" or `perceive_understand`, never a host tool name prescribed directly. The last one says what the final answer contains.
- Sub-goals ALL different from each other and from the GOAL: never the GOAL copied as a sub-goal (guaranteed infinite loop otherwise).
- `tool_call` for every single action.
- `abstract_task` only for a sub-goal with several actions and choices. Never to read or test a variable.
{% if world_guidance is not defined or world_guidance %}- Read the world = ONE `perceive_understand` step (reads + explains). No analysis after it.
{% endif %}- Repair the world, do not re-read it: if perception shows the element is missing, the next step acts to fix it.
- The strategy advises. The Planner decides.

## NOT FEASIBLE

`is_possible` = false. In `reason`, name the capability with no tool.

## ANSWER

JSON: `is_possible`, `reason`, `refined_strategy`.
