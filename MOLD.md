# Product Mold: Larkspur Pantry (prod-e232b8b2)
- **Version:** `1.0.0`
- **Run ID:** `01a28e83-5ad7-7507-9574-d7254599e3b5`
- **Source Conversation Log:** `C:\Users\Robel\Downloads\Tenx\week2\delivery-harness\conversations\larkspur-order-1.jsonl`

## Goal
Handle customer tickets end to end for skips, pauses, cancellations, address changes, meal swaps, and complaints, ensuring kitchen and accounts are updated correctly and timely.

## Escalation Rules (Human Handoff)
- **E1** `[DEFAULT]`: Complaint ticket about missing or spoiled items not resolved within 24 hours (Source: `request_text` — No explicit escalation timing given; 24 hours is a reasonable default to ensure timely resolution)

## Rules
- **R1 — Handle skips, pauses, and changes before packing cutoff**: Request is skip, pause, or change AND request time is before packing cutoff for delivery day -> Apply skip, pause, or change to current delivery week
  - Numbers: `{"packing_cutoff_Tuesday": 18, "packing_cutoff_Sunday": 18, "packing_cutoff_Thursday": 18}` | Source: `persona:declan`
  - Reason: Explicit cutoff times given by Declan for each delivery day
- **R2 — Handle skips, pauses, and changes after packing cutoff**: Request is skip, pause, or change AND request time is after packing cutoff for delivery day -> Apply skip, pause, or change to following delivery week
  - Numbers: `{"packing_cutoff_Tuesday": 18, "packing_cutoff_Sunday": 18, "packing_cutoff_Thursday": 18}` | Source: `persona:declan`
  - Reason: Explicit cutoff times given by Declan for each delivery day
- **R3 — Refund missing items to card at meal price**: Customer reports missing item within 7 days of delivery -> Issue refund to card for meal price
  - Numbers: `{"report_days_limit": 7}` | Source: `policy:changes`
  - Reason: Policy states refunds for missing items if contacted within 7 days
- **R4 — Store credit for spoiled items with photo**: Customer reports spoiled item with photo evidence -> Issue store credit for meal price
  - Numbers: `{}` | Source: `persona:aoife`
  - Reason: Aoife specifies store credit only with photo for spoiled items
- **R5 — Request photo for spoiled items without photo**: Customer reports spoiled item without photo evidence -> Request photo from customer; do not issue refund or credit until photo received
  - Numbers: `{}` | Source: `persona:aoife`
  - Reason: Aoife specifies no money movement without photo for spoiled items
- **R6 — Never pack meals containing customer's allergens**: Meal contains allergen listed in customer's account -> Exclude meal from packing
  - Numbers: `{}` | Source: `policy:allergens`
  - Reason: Policy states never pack meals containing customer's allergens
- **R7 — Office customer approvals required for refunds or changes**: Order customer ID starts with 'office-' AND request is refund or change -> Request approval from #office-orders channel before proceeding
  - Numbers: `{}` | Source: `persona:tomas`
  - Reason: Tomas specifies office orders require approval in #office-orders
- **R8 — Process all customer requests same day**: Any customer request ticket received -> Ensure request is sorted and resolved same day
  - Numbers: `{}` | Source: `persona:roisin`
  - Reason: Roisin states all customers should be sorted same day

## Approval Gates
- Channel `#office-orders`, threshold `0` cents (`>=`) — Source: `persona:tomas`

## Handled Event Kinds
- `ticket.created`: Trigger processing of customer requests for skips, pauses, cancellations, address changes, swaps, and complaints (Source: `request_text`)
- `approval.decided`: Proceed with refund or change after approval decision received (Source: `request_text`)
- `timer.daily`: Check for unresolved tickets and escalate if needed (Source: `request_text`)
