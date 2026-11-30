---
name: copper-pilot-review
description: Review a schematic or PCB with CopperPilot. Use when the user asks to review a board, check ERC/DRC, inspect a net or reference, or get electronics feedback.
allowed-tools: Read mcp__plugin_copper-pilot_copperpilot__copperpilot_status mcp__plugin_copper-pilot_copperpilot__copperpilot_login mcp__plugin_copper-pilot_copperpilot__read_copperpilot_playbook mcp__plugin_copper-pilot_copperpilot__load_server_skill mcp__plugin_copper-pilot_copperpilot__query_design mcp__plugin_copper-pilot_copperpilot__get_component_info mcp__plugin_copper-pilot_copperpilot__run_erc mcp__plugin_copper-pilot_copperpilot__run_drc mcp__plugin_copper-pilot_copperpilot__validate_schematic_layout mcp__plugin_copper-pilot_copperpilot__copperpilot_subagent
context: fork
agent: copper-pilot
background: false
---

# CopperPilot review

Review this design with CopperPilot's tools. Do not invent electrical findings from KiCad source text.

Request:

$ARGUMENTS

If `$ARGUMENTS` is empty, use the user's latest message.

Steps:

1. If the design tools are not listed, call `copperpilot_status`; if it says the user is not logged in, call `copperpilot_login` and show the user the link.
2. Load CopperPilot's review workflow: `load_server_skill` (its description lists the skill ids; pick the review skill) and the `mode_ask` section of `read_copperpilot_playbook`.
3. Read the design (`query_design`, `get_component_info`) and run the checks (`run_erc`, `run_drc`, `validate_schematic_layout`). Do not edit anything.
4. Report findings worst first, each with the evidence (tool result, reference, net) and a concrete fix.
