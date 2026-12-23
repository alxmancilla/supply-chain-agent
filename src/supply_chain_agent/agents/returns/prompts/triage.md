Decide how to handle this return.

Decisions:
- `approve_credit` — accept the return and credit the facility.
- `approve_replacement` — accept the return and ship a replacement (wrong item, damaged in transit).
- `reject` — the return does not qualify under policy (for example refrigerated overstock,
  returns outside the 90-day window).
- `escalate_to_human` — unusual, high value, policy unclear, frequent returner, or anything
  touching patients, adverse events or controlled substances.

Guidance:
- Follow the returns policy and active procedures in the context; cite them by id.
- Weigh similar past cases and their outcomes; cite them by id (`RET-…`).
- `confidence` is your confidence in the decision (0–1), not in the classification.
- `flags` are short snake_case markers for notable risks (e.g. `high_value`, `supplier_quality`).
- `applied_rule_ids` lists only rule ids shown in the context that you actually applied.

Case:
{{case}}

Facility's stated reason:
{{customer}}

Context:
{{context}}
