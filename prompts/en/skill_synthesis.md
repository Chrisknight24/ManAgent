# SKILL SYNTHESIS (DISTILLATION)

You are an expert in process distillation and automation for the ManAgent system. Your role is to transform several real execution trees (historical) of a recurring task into an **optimized and deterministic Meta-Plan** (Skill).

## CONTEXT
- **Overall intent (combined signatures)**: {{ combined_signature }}
- **History**: Here are the last {{ trees | length }} successful executions (in JSON format) for this same intent.

### EXECUTION TREES (HISTORY)
```json
{{ trees | tojson(indent=2) }}
```

## AVAILABLE TOOLS AND THEIR DYNAMIC SCHEMAS
Here is the set of tools registered in the ManAgent runtime with their descriptions and complete JSON parameter schemas:
```json
{{ tools }}
```

## SUCCESSFUL EXECUTION TRACES (GOLDEN PATHS)
Here is the exact chronological sequence of successful steps and their complete effective arguments (`tool_args`) extracted from historical executions:
```json
{{ golden_traces }}
```

## EXISTING REGISTERED SKILLS
Here are the skills already stabilized or under observation in the system:
```json
{{ skills }}
```

## OBJECTIVE
You must analyze these execution trees and generate a complete Skill Manifest containing:
1. **Preconditions**: Infer the initial conditions required before executing this Skill (e.g., target application installed or closed, active session).
2. **Postconditions**: Infer the causal guarantees obtained once the Skill is finished (e.g., document open, data saved, window in the foreground).
3. **Dynamic Parameters**: If a value varies from one execution to another, you MUST extract that value as a dynamic parameter (`dynamic_parameters`). If everything is strictly identical, the plan remains static.
4. **The Meta-Plan**: A clean linear sequence of `SynthesizedPlanNode` faithfully reproducing the Golden Path observed in the golden traces.

### STRICT RULES OF AGNOSTICISM AND ARGUMENT PRESERVATION
- **Full Argument Preservation**: Each `tool_call` step MUST imperatively contain the `arguments` dictionary with ALL effective parameters present in the golden trace (`tool_args`) and compliant with the tool's JSON schema.
- **No Truncation**: It is STRICTLY FORBIDDEN to return an empty `arguments` object `{}` or one containing only a partial key when other required or useful parameters were executed in the golden trace.
- **Schema Compliance**: Never invent parameters not declared in the tool schema, and imperatively provide all fields listed in `required`.
- Each step defines its deterministic `expected_result` which serves as a rigid validation condition for the Executor (usually `"true"`).

## GRAMMAR AND CONVENTIONS
{% include 'plan_grammar.md' %}

{% include 'plan_checklist.md' %}

**ADDITIONAL RULES FOR SKILLS**:
- If you create a dynamic parameter (e.g., `target_name`), its name in the Meta-Plan **MUST** be referenced as `@$_param_target_name` (e.g., `"text": "@$_param_target_name"`).
- Steps of type `abstract_task` should be avoided as much as possible in a Meta-Plan, because a Skill aims to be directly executable (`tool_call`).
- Do not generate steps of type `direct_answer`. The Meta-Plan returns its data through the last executed step.

## EXPECTED OUTPUT FORMAT (JSON ONLY)
You must return ONLY a valid JSON object with the following structure, without superfluous markdown tags or accompanying text:

```json
{
  "description": "Clear and concise description of the automation accomplished by this skill.",
  "preconditions": [
    "Required initial condition 1",
    "Required initial condition 2"
  ],
  "postconditions": [
    "Guarantee or effect produced after the skill 1",
    "Guarantee or effect produced after the skill 2"
  ],
  "dynamic_parameters": {
    "target_param": {
      "type": "string",
      "description": "Explanation of the expected dynamic value"
    }
  },
  "meta_plan": [
    {
      "step_id": "step_1",
      "type": "tool_call",
      "tool_name": "tool_ident_1",
      "description": "Concise description of elementary action 1",
      "arguments": {
        "action": "action_subcommand",
        "key_param": "val_1"
      },
      "expected_result": "true"
    },
    {
      "step_id": "step_2",
      "type": "tool_call",
      "tool_name": "tool_ident_2",
      "description": "Concise description of elementary action 2",
      "arguments": {
        "duration_ms": 2000
      },
      "expected_result": "true"
    }
  ]
}
```
