Choose where this approved return goes.

Choices:
- `return_to_stock`: unopened product that does not need to stay cold, can still be sold, and has
  enough time before it expires. It is checked first.
- `quarantine`: hold it for a quality check when its condition or the cause is unclear.
- `return_to_manufacturer`: the maker caused the defect or the temperature problem, the lot was
  recalled, or the maker has a credit program.
- `reverse_distributor_destroy`: the product cannot be sold and must be destroyed. Examples: expired,
  damaged, or a temperature problem caused by us.
- `credit_no_return`: low-cost items. Give credit and do not ask for the item back.

Rules:
- Cold products are never `return_to_stock`.
- Recalled lots are never `return_to_stock`.
- Explain your choice in one or two sentences in `reason`. Cite policy IDs.

Case:
{{case}}

The facility's reason:
{{customer}}

Context:
{{context}}
