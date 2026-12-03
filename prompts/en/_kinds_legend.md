## TOOLS: READ OR WRITE (`[perception]` = reads the world without changing it, `[action]` = changes it, `[utility]` = internal utility)

- `human_validation` is reserved for the validator/supervisor: never emit it as a tool call.
{% if world_guidance is not defined or world_guidance %}- To interpret the world, use `perceive_understand` (question + source tool + expected answer format). A direct call to a `[perception]` tool is allowed, but its result must be used; otherwise the harness will report it at convergence.
- Read before deciding or verify after acting: your choice depending on the mission, never an obligation.
{% endif %}- Any reference taken from a previous output MUST be copied verbatim from a variable in the context; if the information is missing, abandon cleanly instead of inventing.
