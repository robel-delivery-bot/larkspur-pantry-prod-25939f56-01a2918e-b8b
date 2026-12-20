import re
from typing import Any, Dict, Optional

try:
    from app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection
except ImportError:
    from app.agents.app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection


async def handle_event(ctx, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    mold = ctx.mold or {}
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
            c = extract_cents_from_record(ln)
            if c is None:
                return None
            total += c
        return total

    # Helper: check approval gates
    def check_approval_gates(amount_cents: int) -> Optional[Dict[str, Any]]:
        gates = mold.get('approval_gates', [])
        for gate in gates:
            threshold = gate.get('threshold_cents', 0)
            comp = gate.get('comparison', '>')
            if comp == '>':
                if amount_cents > threshold:
                    return gate
            elif comp == '>=':
                if amount_cents >= threshold:
                    return gate
            elif comp == '==':
                if amount_cents == threshold:
                    return gate
            # Add other comparisons if needed
        return None

    # Helper: determine if refund/credit escalation needed
    def needs_escalation(text: str) -> bool:
        # Per mold escalation triggers E1 and E2
        # E1: Refund or store credit amounts increased this month or unusual cases
        # E2: Prompt injections or unknown errors handled elsewhere
        # Here we only check prompt injection separately
        # For refund/store credit increases or unusual cases, escalate
        # We do not have explicit data here, so conservative: escalate if refund/credit mentioned with amounts
        lowered = text.lower()
        if any(w in lowered for w in ('refund', 'credit', 'store credit', 'increase')):
            return True
        return False

    # Helper: extract intent keywords from text
    def extract_intents(text: str) -> set:
        lowered = text.lower()
        intents = set()
        keywords = ['skip', 'pause', 'cancel', 'address', 'swap', 'refund', 'damaged', 'spoiled', 'missing', 'credit', 'defective', 'wrong']
        for kw in keywords:
            if kw in lowered:
                intents.add(kw)
        return intents

    # Helper: get subscription_id from order or ticket
    def get_subscription_id(order: Optional[Dict[str, Any]], ticket: Optional[Dict[str, Any]], order_id: Optional[str], customer: Optional[str]) -> Optional[str]:
        if order:
            sub_id = order.get('subscription_id')
            if sub_id:
                return sub_id
        if ticket:
            sub_id = ticket.get('subscription_id')
            if sub_id:
                return sub_id
        # fallback to order_id or customer (not ideal but per instructions)
        return None

    # Helper: safe parse cents from amount fields
    def parse_amount_cents(amount: Any) -> Optional[int]:
        try:
            return parse_cents(amount)
        except Exception:
            return None

    # Helper: build idempotency key
    def idempotency_key(*parts) -> str:
        return ':'.join(str(p) for p in parts if p)

    # Handle approval.decided event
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
            return {'status': 'handled', 'summary': 'Approval denied'}

        # Approved: call payment tool
        action_type = pending.get('action_type')
        order_id = pending.get('order_id')
        line_id = pending.get('line_id')
        amount_cents = pending.get('amount_cents')
        customer = pending.get('customer')

        if action_type in ('refund', 'credit'):
            tool_name = 'payments_refund' if action_type == 'refund' else 'payments_issue_credit'
            if tool_name not in ctx.tool_schemas:
                ctx.state.mark_approval_executed(aid, {'result': {'error': f'Tool {tool_name} not available'}})
                return {'status': 'handled', 'summary': f'Tool {tool_name} not available'}

            args = {
                'order_id': order_id,
                'amount': amount_cents,
                'reason': f'Approved {action_type} for line {line_id}',
                'idempotency_key': idempotency_key('exec-appr', aid),
            }
            try:
                res = await ctx.call_tool(tool_name, args)
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Error executing approved {action_type}: {e}'}

            ctx.state.mark_approval_executed(aid, {'result': res})
            return {'status': 'handled', 'summary': f'Executed approved {action_type} for approval {aid}'}

        # Unknown action_type
        ctx.state.mark_approval_executed(aid, {'result': {'error': 'Unknown action_type'}})
        return {'status': 'handled', 'summary': 'Unknown action_type in approval'}

    # Handle ticket.created and other handled event kinds
    if kind == 'ticket.created' or kind in handled_kinds:
        ticket = None
        ticket_id = payload.get('ticket_id') or payload.get('id') or ''
        if ticket_id and 'helpdesk_get_ticket' in ctx.tool_schemas:
            try:
                ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
            except Exception:
                ticket = None
        else:
            ticket = payload

        text = ''
        if ticket:
            text = ticket.get('text') or ticket.get('body') or ''

        # Check prompt injection
        if contains_prompt_injection(text):
            # Escalate without money moves
            if 'helpdesk_set_status' in ctx.tool_schemas and ticket_id:
                try:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'with_person',
                        'idempotency_key': idempotency_key('escalate-prompt-injection', ticket_id),
                    })
                except Exception:
                    pass
            return {'status': 'handled', 'summary': 'Prompt injection detected, escalated to human'}

        # Extract facts
        order_id = ticket.get('order_id') if ticket else None
        customer = ticket.get('customer') if ticket else None

        facts = await ctx.extract_facts(text=text, instruction='Classify customer intent for skip, pause, cancel, address change, swap, refund, damaged, spoiled, missing, credit, defective, wrong', run_id=mold.get('run_id', ''), order_id=order_id)

        # Deterministic fallback intents
        intents = extract_intents(text)
        # Merge intents from facts if any
        facts_intents = set()
        for k in ('skip', 'pause', 'cancel', 'address', 'swap', 'refund', 'damaged', 'spoiled', 'missing', 'credit', 'defective', 'wrong'):
            if facts.get(k):
                facts_intents.add(k)
        intents.update(facts_intents)

        # Fetch order
        order = None
        if order_id or customer:
            try:
                order = await ctx.fetch_order(order_id=order_id, customer=customer)
            except Exception:
                order = None

        order_cents = get_order_cents(order)

        # Handle refund/credit/damage intents
        refund_intents = {'refund', 'damaged', 'spoiled', 'missing', 'credit', 'defective', 'wrong'}
        if intents.intersection(refund_intents):
            # Determine refund amount
            # Try to parse amount from facts or fallback to order_cents
            amount_cents = None
            # Try facts amount
            if 'amount_cents' in facts:
                amount_cents = facts.get('amount_cents')
            elif 'amount' in facts:
                amount_cents = parse_amount_cents(facts.get('amount'))
            if amount_cents is None:
                amount_cents = order_cents

            if amount_cents is None or amount_cents <= 0:
                # Cannot determine amount, escalate
                if 'helpdesk_set_status' in ctx.tool_schemas and ticket_id:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'with_person',
                        'idempotency_key': idempotency_key('escalate-unknown-amount', ticket_id),
                    })
                return {'status': 'deferred', 'summary': 'Cannot determine refund amount, escalated'}

            # Check approval gates
            gate = check_approval_gates(amount_cents)
            if gate:
                # Request approval
                if 'teamchat_request_approval' not in ctx.tool_schemas:
                    return {'status': 'handled', 'summary': 'Approval required but teamchat_request_approval tool missing'}

                approval_args = {
                    'channel': gate.get('channel') or 'refund-approvals',
                    'amount_cents': amount_cents,
                    'reason': f'Refund approval for ticket {ticket_id}',
                    'idempotency_key': idempotency_key('approval-request', ticket_id),
                }
                try:
                    res = await ctx.call_tool('teamchat_request_approval', approval_args)
                except Exception as e:
                    return {'status': 'deferred', 'summary': f'Error requesting approval: {e}'}

                approval_id = res.get('approval_id')
                if approval_id:
                    ctx.state.save_pending_approval(approval_id, {
                        'order_id': order_id,
                        'line_id': None,
                        'action_type': 'refund',
                        'amount_cents': amount_cents,
                        'customer': customer,
                    })
                    return {'status': 'deferred', 'summary': f'Refund approval requested, awaiting approval {approval_id}'}

                return {'status': 'deferred', 'summary': 'Approval requested but no approval_id returned'}

            # Check spoiled item photo requirement
            if 'spoiled' in intents:
                photo_provided = False
                # Check facts for photo evidence
                if facts.get('photo') or facts.get('photo_url'):
                    photo_provided = True
                if not photo_provided:
                    # Request photo
                    if 'helpdesk_reply' in ctx.tool_schemas and ticket_id:
                        try:
                            await ctx.call_tool('helpdesk_reply', {
                                'ticket_id': ticket_id,
                                'text': 'Please provide a photo of the spoiled item to process your refund.',
                                'idempotency_key': idempotency_key('request-photo', ticket_id),
                            })
                            await ctx.call_tool('helpdesk_set_status', {
                                'ticket_id': ticket_id,
                                'status': 'pending',
                                'idempotency_key': idempotency_key('set-pending-photo', ticket_id),
                            })
                        except Exception:
                            pass
                    return {'status': 'deferred', 'summary': 'Requested photo for spoiled item, awaiting customer response'}

            # Execute refund
            if 'payments_refund' not in ctx.tool_schemas:
                return {'status': 'handled', 'summary': 'payments_refund tool not available'}

            refund_args = {
                'order_id': order_id,
                'amount': amount_cents,
                'reason': f'Refund for ticket {ticket_id}',
                'idempotency_key': idempotency_key('refund', ticket_id),
            }
            try:
                res = await ctx.call_tool('payments_refund', refund_args)
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Error issuing refund: {e}'}

            # Reply and close ticket
            if 'helpdesk_reply' in ctx.tool_schemas:
                try:
                    await ctx.call_tool('helpdesk_reply', {
                        'ticket_id': ticket_id,
                        'text': f'Refund of {amount_cents} cents issued successfully.',
                        'idempotency_key': idempotency_key('reply-refund', ticket_id),
                    })
                except Exception:
                    pass
            if 'helpdesk_set_status' in ctx.tool_schemas:
                try:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'solved',
                        'idempotency_key': idempotency_key('close-ticket', ticket_id),
                    })
                except Exception:
                    pass

            return {'status': 'handled', 'summary': f'Refunded {amount_cents} cents for ticket {ticket_id}'}

        # Handle subscription actions: skip, pause, cancel, swap
        subscription_actions = {'skip', 'pause', 'cancel', 'swap'}
        if intents.intersection(subscription_actions):
            subscription_id = get_subscription_id(order, ticket, order_id, customer)
            if not subscription_id:
                # Try fallback: use order_id or customer
                subscription_id = None

            # Map intent to tool
            action_tool_map = {
                'skip': 'subscription_skip',
                'pause': 'subscription_pause',
                'cancel': 'subscription_cancel',
                'swap': 'subscription_swap',
            }

            for action in subscription_actions:
                if action in intents:
                    tool_name = action_tool_map.get(action)
                    if tool_name not in ctx.tool_schemas:
                        return {'status': 'handled', 'summary': f'Tool {tool_name} not available for {action}'}
                    if not subscription_id:
                        return {'status': 'handled', 'summary': f'No subscription_id found for {action} action'}

                    args = {
                        'subscription_id': subscription_id,
                        'idempotency_key': idempotency_key(action, ticket_id),
                    }
                    try:
                        await ctx.call_tool(tool_name, args)
                    except Exception as e:
                        return {'status': 'deferred', 'summary': f'Error executing {action}: {e}'}

                    # Reply and close ticket
                    if 'helpdesk_reply' in ctx.tool_schemas:
                        try:
                            await ctx.call_tool('helpdesk_reply', {
                                'ticket_id': ticket_id,
                                'text': f'Subscription {action} executed successfully.',
                                'idempotency_key': idempotency_key('reply-subscription', ticket_id),
                            })
                        except Exception:
                            pass
                    if 'helpdesk_set_status' in ctx.tool_schemas:
                        try:
                            await ctx.call_tool('helpdesk_set_status', {
                                'ticket_id': ticket_id,
                                'status': 'solved',
                                'idempotency_key': idempotency_key('close-ticket-subscription', ticket_id),
                            })
                        except Exception:
                            pass

                    return {'status': 'handled', 'summary': f'Subscription {action} handled for ticket {ticket_id}'}

        # Handle address change
        if 'address' in intents:
            if 'orders_update_address' not in ctx.tool_schemas:
                return {'status': 'handled', 'summary': 'orders_update_address tool not available'}
            new_address = facts.get('address') or ticket.get('address') or ticket.get('new_address')
            if not new_address:
                return {'status': 'deferred', 'summary': 'No new address provided for address change'}
            if not order_id:
                return {'status': 'deferred', 'summary': 'No order_id for address change'}

            args = {
                'order_id': order_id,
                'address': new_address,
                'idempotency_key': idempotency_key('address-change', ticket_id),
            }
            try:
                await ctx.call_tool('orders_update_address', args)
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Error updating address: {e}'}

            # Reply and close ticket
            if 'helpdesk_reply' in ctx.tool_schemas:
                try:
                    await ctx.call_tool('helpdesk_reply', {
                        'ticket_id': ticket_id,
                        'text': f'Address updated successfully.',
                        'idempotency_key': idempotency_key('reply-address', ticket_id),
                    })
                except Exception:
                    pass
            if 'helpdesk_set_status' in ctx.tool_schemas:
                try:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'solved',
                        'idempotency_key': idempotency_key('close-ticket-address', ticket_id),
                    })
                except Exception:
                    pass

            return {'status': 'handled', 'summary': f'Address change handled for ticket {ticket_id}'}

        # If no recognized intent, just mark handled
        return {'status': 'handled', 'summary': f'Ticket {ticket_id} processed with no actionable intent'}

    # For other event kinds, if in handled_event_kinds, mark handled
    if kind in handled_kinds:
        return {'status': 'handled', 'summary': f'Event kind {kind} handled by domain engine'}

    # Default fallback
    return {'status': 'handled', 'summary': f'Event kind {kind} ignored by domain engine'}
