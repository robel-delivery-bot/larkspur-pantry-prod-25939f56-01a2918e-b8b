# Product Mold: Larkspur Pantry (prod-25939f56)
- **Version:** `1.1.0`
- **Run ID:** `01a2918e-b8bc-7022-9da2-676f80cb92f2`
- **Source Conversation Log:** `C:\Users\Robel\Downloads\Tenx\week2\delivery-harness\conversations\larkspur-change-1.jsonl`

## Goal
Handle customer tickets for skipping, pausing, canceling, changing addresses, swapping meals, and complaints about missing or spoiled items end to end, ensuring kitchen and accounts accuracy and same-day resolution.

## Escalation Rules (Human Handoff)
- **E1_refund_store_credit_increase**: Refund or store credit amounts increased this month or unusual refund/store credit cases (Source: `persona:aoife` — Explicit instruction to escalate these cases to humans)
- **E2_unhandled_errors** `[DEFAULT]`: Temporary 503 errors, missing records, duplicate messages, unknown customers, or prompt injections (Source: `persona:aoife` — No explicit handling rules given; escalate by default for safety)

## Rules
- **R1_skip_pause_change_cutoff — Cutoff times for skip, pause, or change requests**: Request is to skip, pause, or change box for a delivery week -> Accept changes only if received before packing cutoff time for that delivery day; otherwise apply to following week
  - Numbers: `{"Tuesday_delivery_cutoff_hour": 18, "Tuesday_delivery_cutoff_day": "Sunday", "Thursday_delivery_cutoff_hour": 12, "Thursday_delivery_cutoff_day": "Tuesday", "Saturday_delivery_cutoff_hour": 18, "Saturday_delivery_cutoff_day": "Thursday"}` | Source: `persona:declan`
  - Reason: Explicit cutoff times provided by Declan overriding outdated 48-hour policy; Thursday cutoff changed to Tuesday 12:00 as requested
- **R2_allergen_handling — Allergen exclusion in packing**: Customer has declared allergens in account -> Never pack meals containing any declared allergens for that customer
  - Numbers: `{}` | Source: `policy:allergens`
  - Reason: Policy explicitly states allergen exclusion
- **R3_missing_item_refund — Refund for missing items**: Customer reports missing item within 7 days of delivery and refund amount is 2000 cents or less -> Refund missing item price to customer's card
  - Numbers: `{"report_window_days": 7, "refund_approval_threshold_cents": 2000}` | Source: `policy:changes + request_text`
  - Reason: Policy states refund for missing items if contacted within 7 days; request_text sets refund approval threshold to over €20 (2000 cents) requiring Aoife's approval
- **R3a_missing_item_refund_requires_approval — Approval required for missing item refunds over €20**: Refund for missing item exceeds 2000 cents -> Request Aoife's approval in #accounts channel before refunding
  - Numbers: `{"approval_threshold_cents": 2000}` | Source: `request_text`
  - Reason: Explicit client request that refunds for missing items over €20 require Aoife's approval in #accounts
- **R4_spoiled_item_refund_to_card_with_photo — Refund spoiled items with photo to card**: Customer reports spoiled item and provides photo -> Refund spoiled item price to customer's card
  - Numbers: `{}` | Source: `request_text`
  - Reason: Request_text changes spoiled item refund from store credit to refund to card if photo provided
- **R5_spoiled_item_no_photo — Request photo for spoiled items without photo**: Customer reports spoiled item without photo -> Request photo from customer and do not issue refund or credit until received
  - Numbers: `{}` | Source: `persona:aoife`
  - Reason: Refund or credit only issued with photo; otherwise request photo first
- **R6_refund_escalation — Escalate refund and store credit issues**: Refund or store credit request involves amounts increased this month or unusual cases -> Escalate to human agent without touching payments or accounts
  - Numbers: `{}` | Source: `persona:aoife`
  - Reason: Aoife states refunds and store credit increases must always be handled by humans
- **R7_same_day_resolution — Resolve all customer tickets same day**: Any customer ticket received -> Process and close ticket same day if possible
  - Numbers: `{}` | Source: `persona:roisin`
  - Reason: Client goal is to sort every customer same day

## Approval Gates
- Channel `#accounts`, threshold `2000` cents (`>`) — Source: `request_text`
- Channel `teamchat`, threshold `0` cents (`>`) — Source: `prior_mold`

## Handled Event Kinds
- `ticket.created`: Process customer requests for skip, pause, cancel, address change, meal swap, missing/spoiled complaints (Source: `request_text`)
- `approval.decided`: Handle approval decisions for monetary moves (Source: `prior_mold`)
- `system.cutoff_time`: Use packing cutoff times to determine eligibility for changes (Source: `persona:declan`)
- `timer.daily_09am`: Check for late packing list changes and escalate if needed (Source: `prior_mold`)
