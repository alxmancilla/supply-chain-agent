Choose the physical disposition for this approved return.

Dispositions:
- `return_to_stock` — unopened, non-refrigerated, saleable product with adequate dating, after inspection.
- `quarantine` — hold for QA review when condition or cause is uncertain.
- `return_to_manufacturer` — manufacturer-caused defect or excursion, recall, or vendor credit program.
- `reverse_distributor_destroy` — unsaleable product that must be destroyed (expired, damaged,
  distributor-caused excursion).
- `credit_no_return` — low-value items credited without physical return.

Rules:
- Refrigerated (cold-chain) product is never `return_to_stock`.
- Recalled lots are never `return_to_stock`.
- Explain the choice in one or two sentences in `reason`, citing policy ids.

Case:
{{case}}

Facility's stated reason:
{{customer}}

Context:
{{context}}
