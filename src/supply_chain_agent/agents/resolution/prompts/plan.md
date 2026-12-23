Turn the planner's request and your advice into one action at most.

Actions:
- `none`: only information. Nothing changes.
- `expedite`: move an incoming shipment to a faster carrier on the same route.
- `carrier_switch`: move a shipment to a different carrier at the same speed.
- `reallocation`: move stock from one warehouse to another. Set `from_dc`, `to_dc`, and `quantity`.
- `standing_rule`: the planner asked for a lasting rule ("going forward", "always", "never").
  Put the rule in `rule`, the situation it covers in `pattern`, and one word in `category`.

Copy IDs exactly as they appear in the context. For `expedite` or `carrier_switch`, set
`estimated_cost_usd` to the carrier option's `estimated_cost_usd`. List the IDs of the sources
that support the action in `source_ids`.

Planner request:
{{question}}

Your advice:
{{answer}}

Context:
{{context}}
