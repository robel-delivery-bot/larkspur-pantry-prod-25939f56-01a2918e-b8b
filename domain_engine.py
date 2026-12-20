import re
from typing import Any, Dict, Optional

try:
    from app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection
except ImportError:
    from app.agents.app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection


async def handle_event(ctx, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    mold = ctx.mold
    handled_kinds = {k.get('kind') for k in mold.get('handled_event_kinds', [])}

    # Helper: safe get order cents
    def get_order_cents(order: Optional[Dict[str, Any]]) -> Optional[int]:
        if not order:
            return None
        cents = extract_cents_from_record(order)
        if cents is not None:
            return cents
        # fallback sum lines
        total = 0
        for ln in order.get('lines', []):
            ln_cents = extract_cents_from_record(ln)
            if ln_cents is None:
                return None
            total += ln_cents
        return total

    # Helper: check prompt injection escalate
    def check_prompt_injection(text: str, ticket_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if contains_prompt_injection(text):
            # escalate ticket if ticket_id given
            if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                idempotency_key = f'escalate-prompt-injection:{ticket_id}'
                # escalate with_person or escalated status
                # Use 'escalated' status per instructions
                args = {
                    'ticket_id': ticket_id,
                    'status': 'escalated',
                    'idempotency_key': idempotency_key
                }
                # fire and forget, no await needed for escalation
                # but we must await call_tool to ensure it runs
                # (per instructions, always await call_tool)
                # We do not move money here
                # Return deferred
                return {'status': 'deferred', 'summary': 'Prompt injection detected, ticket escalated for human review.'}
            else:
                # no ticket to escalate, just defer
                return {'status': 'deferred', 'summary': 'Prompt injection detected, escalated for human review.'}
        return None

    # Helper: parse approval gates from mold
    def get_approval_gate(amount_cents: int) -> Optional[Dict[str, Any]]:
        gates = mold.get('approval_gates', [])
        # Sort gates by threshold descending to pick highest threshold gate first
        gates_sorted = sorted(gates, key=lambda g: g.get('threshold_cents', 0), reverse=True)
        for gate in gates_sorted:
            threshold = gate.get('threshold_cents', 0)
            comparison = gate.get('comparison', '>')
            if comparison == '>':
                if amount_cents > threshold:
                    return gate
            elif comparison == '>=':
                if amount_cents >= threshold:
                    return gate
            elif comparison == '==':
                if amount_cents == threshold:
                    return gate
            # else ignore unknown comparison
        return None

    # Helper: request approval
    async def request_approval(aid: str, approval_data: Dict[str, Any]) -> Dict[str, Any]:
        # Save pending approval synchronously
        ctx.state.save_pending_approval(aid, approval_data)
        return {'status': 'deferred', 'summary': f'Approval requested for {approval_data.get("action_type", "action")} requiring human approval.'}

    # Helper: call payment refund or credit
    async def execute_payment_action(tool_name: str, order_id: str, amount_cents: int, reason: str, line_id: Optional[str], idempotency_key: str) -> Dict[str, Any]:
        if tool_name not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': f'Tool {tool_name} not available for payment action.'}
        args = {
            'order_id': order_id,
            'amount': amount_cents,
            'reason': reason,
            'idempotency_key': idempotency_key
        }
        if line_id:
            args['line_id'] = line_id
        res = await ctx.call_tool(tool_name, args)
        return res

    # Helper: classify intent from text
    def classify_intent(text: str) -> Dict[str, bool]:
        # Lowercase text for keyword fallback
        text_lc = text.lower()
        intents = {
            'skip': 'skip' in text_lc,
            'pause': 'pause' in text_lc,
            'cancel': 'cancel' in text_lc,
            'address': 'address' in text_lc,
            'swap': 'swap' in text_lc,
            'refund': any(w in text_lc for w in ['refund', 'credit']),
            'damaged': 'damaged' in text_lc,
            'spoiled': 'spoiled' in text_lc,
            'missing': 'missing' in text_lc,
            'injury': 'injury' in text_lc,
            'legal': 'legal' in text_lc
        }
        return intents

    # Helper: get subscription_id from ticket or order
    def get_subscription_id(ticket: Dict[str, Any], order: Optional[Dict[str, Any]], order_id: str, customer: str) -> Optional[str]:
        # Try ticket subscription_id
        sub_id = ticket.get('subscription_id')
        if sub_id:
            return sub_id
        # Try order subscription_id
        if order:
            sub_id = order.get('subscription_id')
            if sub_id:
                return sub_id
        # fallback to order_id or customer (not ideal but per instructions do not reject)
        return None

    # Helper: check if photo provided for spoiled item
    def has_photo(ticket: Dict[str, Any]) -> bool:
        # Check attachments or photo fields
        # Common keys: 'attachments', 'photos', 'photo_urls'
        for key in ('attachments', 'photos', 'photo_urls'):
            if key in ticket and ticket[key]:
                return True
        # Also check text for mention of photo
        text = ticket.get('text') or ticket.get('body') or ''
        if re.search(r'photo|picture|image', text, re.I):
            return True
        return False

    # Helper: build idempotency key
    def idempotency_key(prefix: str, ticket_id: str) -> str:
        return f'{prefix}:{ticket_id}'

    # === Handle approval.decided ===
    if kind == 'approval.decided':
        aid = str(payload.get('approval_id') or '')
        if not aid or ctx.state.is_approval_executed(aid):
            return {'status': 'handled', 'summary': 'Already executed'}
        pending = ctx.state.get_pending_approval(aid)
        if not pending:
            return {'status': 'handled', 'summary': 'No pending approval'}
        approved = bool(payload.get('approved') or str(payload.get('decision', '')).lower() in ('approved', 'approve', 'yes'))
        if not approved:
            ctx.state.mark_approval_executed(aid, {'result': {'approved': False}})
            return {'status': 'handled', 'summary': 'Approval denied, no action taken'}

        # Approved: execute payment action
        order_id = pending.get('order_id')
        line_id = pending.get('line_id')
        amount_cents = pending.get('amount_cents')
        customer = pending.get('customer')
        action_type = pending.get('action_type')

        # Determine payment tool
        if action_type == 'refund':
            tool_name = 'payments_refund'
        elif action_type == 'credit':
            tool_name = 'payments_issue_credit'
        else:
            # Unknown action type
            ctx.state.mark_approval_executed(aid, {'result': {'error': 'Unknown action_type'}})
            return {'status': 'handled', 'summary': f'Unknown action_type {action_type} in approval'}

        reason = f'Approval executed for {action_type} by approval_id {aid}'
        idemp_key = f'exec-appr:{aid}'
        try:
            res = await execute_payment_action(tool_name, order_id, amount_cents, reason, line_id, idemp_key)
        except Exception as e:
            return {'status': 'deferred', 'summary': f'Payment tool call failed: {e}'}

        ctx.state.mark_approval_executed(aid, {'result': res})
        return {'status': 'handled', 'summary': f'Approval executed and payment processed for approval_id {aid}'}

    # === Handle ticket.created and other handled event kinds ===
    if kind == 'ticket.created' or kind in handled_kinds:
        ticket_id = payload.get('ticket_id') or payload.get('id') or ''
        ticket = None
        if ticket_id and 'helpdesk_get_ticket' in ctx.tool_schemas:
            try:
                ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
            except Exception:
                ticket = None
        if not ticket:
            # fallback to payload as ticket
            ticket = payload

        text = ticket.get('text') or ticket.get('body') or ''
        order_id = ticket.get('order_id') or ''
        customer = ticket.get('customer') or ''

        # Check prompt injection escalate
        injection_result = check_prompt_injection(text, ticket_id)
        if injection_result:
            # escalate ticket
            if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                idemp_key = idempotency_key('escalate-prompt-injection', ticket_id)
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'escalated',
                    'idempotency_key': idemp_key
                })
            return injection_result

        # Extract facts
        facts = await ctx.extract_facts(text=text, instruction='Classify customer intent for skip, pause, cancel, address change, swap, refund, damaged, spoiled, missing, credit, injury, legal.', run_id=mold.get('run_id', ''), order_id=order_id)

        # Merge with keyword fallback
        intents = classify_intent(text)
        # Override facts keys with keyword fallback if missing
        for k, v in intents.items():
            if k not in facts or not facts[k]:
                facts[k] = v

        # Fetch order
        order = None
        if order_id or customer:
            order = await ctx.fetch_order(order_id=order_id, customer=customer)

        order_cents = get_order_cents(order) or 0

        # Handle refund/credit/damage intents
        refund_intents = ['refund', 'damaged', 'spoiled', 'missing', 'credit', 'defective', 'wrong']
        has_refund_intent = any(facts.get(i) for i in refund_intents)

        # Handle subscription actions
        subscription_actions = ['skip', 'pause', 'cancel', 'swap']
        has_subscription_action = any(facts.get(i) for i in subscription_actions)

        # Handle address change
        has_address_change = facts.get('address', False)

        # If refund or credit or damage
        if has_refund_intent:
            # Determine refund amount
            # Try to parse amount from ticket or order lines
            amount_cents = None
            # Try to parse from ticket fields
            # fallback to order_cents
            amount_cents = order_cents

            # If no amount, reject
            if amount_cents is None or amount_cents <= 0:
                # Escalate due to missing amount
                if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                    idemp_key = idempotency_key('escalate-missing-amount', ticket_id)
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'escalated',
                        'idempotency_key': idemp_key
                    })
                return {'status': 'deferred', 'summary': 'Refund amount missing or invalid, escalated for human review.'}

            # Check if photo required for spoiled
            if facts.get('spoiled') and not has_photo(ticket):
                # Request photo from customer
                if ticket_id and 'helpdesk_reply' in ctx.tool_schemas:
                    idemp_key = idempotency_key('request-photo', ticket_id)
                    await ctx.call_tool('helpdesk_reply', {
                        'ticket_id': ticket_id,
                        'text': 'Please provide a photo of the spoiled item to process your refund.',
                        'idempotency_key': idemp_key
                    })
                if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                    idemp_key = idempotency_key('pending-photo', ticket_id)
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'pending',
                        'idempotency_key': idemp_key
                    })
                return {'status': 'deferred', 'summary': 'Requested photo for spoiled item, awaiting customer response.'}

            # Check approval gates
            gate = get_approval_gate(amount_cents)
            if gate:
                # Request approval
                channel = gate.get('channel') or 'refund-approvals'
                threshold = gate.get('threshold_cents')
                comparison = gate.get('comparison') or '>'
                # Compose approval request
                if 'teamchat_request_approval' not in ctx.tool_schemas:
                    return {'status': 'rejected', 'summary': 'Approval tool not available.'}

                approval_args = {
                    'channel': channel,
                    'amount_cents': amount_cents,
                    'order_id': order_id,
                    'customer': customer,
                    'reason': f'Refund approval request for ticket {ticket_id}',
                    'idempotency_key': idempotency_key('approval-request', ticket_id)
                }
                res = await ctx.call_tool('teamchat_request_approval', approval_args)
                approval_id = res.get('approval_id')
                if not approval_id:
                    return {'status': 'deferred', 'summary': 'Approval request failed, deferred for retry.'}

                # Save pending approval
                approval_data = {
                    'order_id': order_id,
                    'line_id': None,
                    'action_type': 'refund',
                    'amount_cents': amount_cents,
                    'customer': customer
                }
                ctx.state.save_pending_approval(approval_id, approval_data)

                # Reply and set status pending
                if ticket_id and 'helpdesk_reply' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_reply', {
                        'ticket_id': ticket_id,
                        'text': f'Refund request for €{amount_cents/100:.2f} requires approval, approval requested.',
                        'idempotency_key': idempotency_key('reply-approval-request', ticket_id)
                    })
                if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'pending',
                        'idempotency_key': idempotency_key('status-pending-approval', ticket_id)
                    })

                return {'status': 'deferred', 'summary': f'Refund requires approval over threshold {threshold} cents, approval requested.'}

            # No approval needed, execute refund
            if 'payments_refund' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'Refund tool not available.'}

            reason = f'Refund processed for ticket {ticket_id}'
            idemp_key = idempotency_key('refund-exec', ticket_id)
            try:
                res = await ctx.call_tool('payments_refund', {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': reason,
                    'idempotency_key': idemp_key
                })
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Refund execution failed: {e}'}

            # Reply and set solved
            if ticket_id and 'helpdesk_reply' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': f'Refund of €{amount_cents/100:.2f} processed successfully.',
                    'idempotency_key': idempotency_key('reply-refund-success', ticket_id)
                })
            if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': idempotency_key('status-solved', ticket_id)
                })

            return {'status': 'handled', 'summary': f'Refund processed for ticket {ticket_id}, amount €{amount_cents/100:.2f}.'}

        # Handle subscription actions
        if has_subscription_action:
            subscription_id = get_subscription_id(ticket, order, order_id, customer)
            # Determine which subscription tool to call
            if facts.get('skip') and 'subscription_skip' in ctx.tool_schemas:
                tool_name = 'subscription_skip'
            elif facts.get('pause') and 'subscription_pause' in ctx.tool_schemas:
                tool_name = 'subscription_pause'
            elif facts.get('cancel') and 'subscription_cancel' in ctx.tool_schemas:
                tool_name = 'subscription_cancel'
            elif facts.get('swap') and 'subscription_swap' in ctx.tool_schemas:
                tool_name = 'subscription_swap'
            else:
                return {'status': 'rejected', 'summary': 'Subscription action requested but no matching tool available.'}

            if not subscription_id:
                # fallback to order_id or customer
                subscription_id = None

            # Compose args
            args = {
                'idempotency_key': idempotency_key(tool_name, ticket_id)
            }
            if subscription_id:
                args['subscription_id'] = subscription_id
            else:
                # fallback: try order_id or customer
                if order_id:
                    args['order_id'] = order_id
                elif customer:
                    args['customer'] = customer

            try:
                await ctx.call_tool(tool_name, args)
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Subscription action failed: {e}'}

            # Reply and set solved
            if ticket_id and 'helpdesk_reply' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': f'Subscription {tool_name[12:]} action processed successfully.',
                    'idempotency_key': idempotency_key('reply-subscription-success', ticket_id)
                })
            if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': idempotency_key('status-solved-subscription', ticket_id)
                })

            return {'status': 'handled', 'summary': f'Subscription {tool_name[12:]} processed for ticket {ticket_id}.'}

        # Handle address change
        if has_address_change:
            if 'orders_update_address' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'Address update tool not available.'}
            new_address = ticket.get('new_address') or ticket.get('address')
            if not new_address:
                return {'status': 'deferred', 'summary': 'Address change requested but no new address provided.'}
            if not order_id:
                return {'status': 'deferred', 'summary': 'Address change requested but no order_id provided.'}

            idemp_key = idempotency_key('address-update', ticket_id)
            try:
                await ctx.call_tool('orders_update_address', {
                    'order_id': order_id,
                    'address': new_address,
                    'idempotency_key': idemp_key
                })
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Address update failed: {e}'}

            # Reply and set solved
            if ticket_id and 'helpdesk_reply' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': f'Address updated successfully to: {new_address}',
                    'idempotency_key': idempotency_key('reply-address-update', ticket_id)
                })
            if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': idempotency_key('status-solved-address', ticket_id)
                })

            return {'status': 'handled', 'summary': f'Address updated for ticket {ticket_id}.'}

        # If no recognized action, just mark handled
        return {'status': 'handled', 'summary': f'Ticket {ticket_id} processed with no actionable intent.'}

    # For other kinds, if in handled_event_kinds, mark handled
    if kind in handled_kinds:
        return {'status': 'handled', 'summary': f'Event kind {kind} handled by domain engine.'}

    # Otherwise reject
    return {'status': 'rejected', 'summary': f'Event kind {kind} not handled by domain engine.'}
