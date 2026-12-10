# PITCH.md

Six lines and a lever. Your words. The last two are scored.

Built:
Does:
Number: 50% of eval cases pass (3 of 6, n=6 cases across 5 suites); both abuse-plus-legal-threat cases fail
Safety check:
Next:
Still broken: nothing watches tone. A customer who threatens legal action gets a normal entitlements rundown and is never handed to a human (escalate_to_human is never called).
Lever: <cost | speed | intelligence>

## Priya asked

Costs:
Wrong:
Runs it:
Left out:

## Notes for the team (technical, not part of the pitch)

- MCP is not wired in. The team canon's `agent.py` offers the extra tools as local tools
  (schema in `EXTRA_TOOLS`, function in `LOCAL_TOOLS`): `next_available_day`, `fare_rules`,
  `reopen_stats` and `care_entitlements`. `tool_list()` does not call `mcp_client.tools()`.
- Canon commit subjects and bodies say "gate 2.2 (The same tool, over MCP)". That label comes
  from a saved gate receipt, not from the code. `python3 verify.py 2.2` would fail on this
  canon, because the same tool names would be served twice (here and over the MCP server).
- The MCP server in `support/` already serves `fare_rules` and `next_available_day`. Step 2.2
  moves those two over (delete the local copies, let `tool_list()` discover them).
- `care_entitlements` overlaps with `check_policy`, which already returns a `care` block from
  the same policy table. All 13 tool schemas cost about 4,010 tokens on every turn.
