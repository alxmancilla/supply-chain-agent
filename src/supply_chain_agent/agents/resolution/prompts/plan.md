Convert the planner request and your recommendation into at most one concrete action.

Actions:
- `none` — information only, nothing changes.
- `expedite` — upgrade an inbound shipment to a faster carrier on its lane.
- `carrier_switch` — move a shipment to a different carrier without upgrading service.
- `reallocation` — transfer stock between distribution centers (`from_dc` → `to_dc`, `quantity`).
- `standing_rule` — the planner asked for a durable rule ("going forward", "always", "never").
  Put the rule text in `rule`, the situation it applies to in `pattern`, and a one-word `category`.

Use identifiers exactly as they appear in the context. Use the carrier option's
`estimated_cost_usd` for `estimated_cost_usd` when an expedite or switch is proposed.
List the source identifiers that justify the action in `source_ids`.

Planner request:
{{question}}

Recommendation:
{{answer}}

Context:
{{context}}
