Decide how to handle this return.

Decisions:
- `approve_credit`: accept the return and give the facility credit.
- `approve_replacement`: accept the return and send a new item (wrong item, damaged in delivery).
- `reject`: the return does not meet the policy. Examples: extra cold products the facility no
  longer needs, or returns after the 90-day window.
- `escalate_to_human`: the case is unusual, high in value, or the policy is unclear. Also use it for
  facilities with many returns, or anything about patients, bad reactions, or controlled substances.

Guidance:
- Follow the returns policy and the active rules in the context. Cite them by ID.
- Look at similar past cases and how they turned out. Cite them by ID (`RET-…`).
- `confidence` is how sure you are about the decision (0 to 1), not about the type.
- `flags` are short snake_case labels for risks you notice (for example `high_value`, `supplier_quality`).
- `applied_rule_ids` lists only rule IDs from the context that you actually followed.
- The facts include `frequent_returner=YES` or `frequent_returner=NO`. This check is already done.
  If it says NO, do not escalate because of the facility's return count, and do not apply rules
  about frequent returners.

Case:
{{case}}

The facility's reason:
{{customer}}

Context:
{{context}}
