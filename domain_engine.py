import re
from typing import Any, Dict, Optional
try:
    from app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection
except ImportError:
    from app.agents.app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection


async def handle_event(ctx, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    mold = ctx.mold
    run_id = mold.get('run_id', '')

    # Helper: safe order cents extraction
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

    # Helper: check prompt injection and escalate
    async def escalate_prompt_injection(ticket_id: Optional[str]) -> Dict[str, Any]:
        if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'pending',
                'idempotency_key': f'escalate-prompt-injection:{ticket_id}'
            })
        return {'status': 'handled', 'summary': 'Prompt injection detected, escalated to human agent without payment action.'}

    # Helper: request approval
    def approval_required(amount_cents: int) -> bool:
        gates = mold.get('approval_gates', [])
        if not gates:
            return False
        for gate in gates:
            threshold = gate.get('threshold_cents', 0)
            comp = gate.get('comparison', '>')
            if comp == '>':
                if amount_cents > threshold:
                    return True
            elif comp == '>=':
                if amount_cents >= threshold:
                    return True
            elif comp == '==':
                if amount_cents == threshold:
                    return True
            elif comp == '<':
                if amount_cents < threshold:
                    return True
            elif comp == '<=':
                if amount_cents <= threshold:
                    return True
        return False

    # Helper: save approval and defer
    def save_approval_and_defer(aid: str, details: Dict[str, Any], summary: str) -> Dict[str, Any]:
        ctx.state.save_pending_approval(aid, details)
        return {'status': 'deferred', 'summary': summary}

    # Helper: extract intent keywords from text
    def extract_intents(text: str) -> set:
        text_lc = text.lower()
        intents = set()
        keywords = {
            'skip': ['skip'],
            'pause': ['pause'],
            'cancel': ['cancel'],
            'address': ['address', 'change address', 'update address'],
            'swap': ['swap', 'change meal', 'change box'],
            'refund': ['refund'],
            'damaged': ['damaged', 'damage'],
            'spoiled': ['spoiled', 'spoil'],
            'missing': ['missing'],
            'credit': ['credit'],
            'defective': ['defective'],
            'wrong': ['wrong'],
            'injury': ['injury'],
            'legal': ['legal']
        }
        for intent, kws in keywords.items():
            for kw in kws:
                if kw in text_lc:
                    intents.add(intent)
                    break
        return intents

    # Helper: get subscription_id from ticket or order
    def get_subscription_id(ticket: Dict[str, Any], order: Optional[Dict[str, Any]]) -> Optional[str]:
        # Try ticket
        sub_id = ticket.get('subscription_id')
        if sub_id:
            return sub_id
        # Try order
        if order:
            sub_id = order.get('subscription_id')
            if sub_id:
                return sub_id
        # fallback None
        return None

    # Helper: check if refund/store credit escalation needed
    def needs_escalation(text: str) -> bool:
        # Per mold escalation triggers E1 and E2
        # E1: refund or store credit amounts increased this month or unusual cases
        # E2: prompt injections handled separately
        # We do not have direct data on amount increases, so escalate all refund/store credit requests
        # as per approval gates and mold escalation triggers
        # Here we conservatively escalate all refund/store credit intents
        intents = extract_intents(text)
        if 'refund' in intents or 'credit' in intents or 'spoiled' in intents or 'damaged' in intents:
            return True
        return False

    # Helper: call payment refund or credit
    async def call_payment_tool(tool_name: str, order_id: str, amount_cents: int, reason: str, idempotency_key: str) -> Dict[str, Any]:
        if tool_name not in ctx.tool_schemas:
            raise RuntimeError(f'Tool {tool_name} not available')
        args = {
            'order_id': order_id,
            'amount': amount_cents,
            'reason': reason,
            'idempotency_key': idempotency_key
        }
        return await ctx.call_tool(tool_name, args)

    # Helper: call subscription action
    async def call_subscription_action(action: str, subscription_id: str, idempotency_key: str, until_week: Optional[str] = None) -> Dict[str, Any]:
        if action not in ctx.tool_schemas:
            raise RuntimeError(f'Subscription action {action} not available')
        args = {'subscription_id': subscription_id, 'idempotency_key': idempotency_key}
        if action == 'subscription_pause' and until_week:
            args['until_week'] = until_week
        return await ctx.call_tool(action, args)

    # Helper: update address
    async def update_address(order_id: str, address: str, idempotency_key: str) -> Dict[str, Any]:
        if 'orders_update_address' not in ctx.tool_schemas:
            raise RuntimeError('orders_update_address tool not available')
        args = {
            'order_id': order_id,
            'address': address,
            'idempotency_key': idempotency_key
        }
        return await ctx.call_tool('orders_update_address', args)

    # Helper: reply and solve ticket
    async def reply_and_solve(ticket_id: str, text: str, idempotency_key: str) -> None:
        if 'helpdesk_reply' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_reply', {
                'ticket_id': ticket_id,
                'text': text,
                'idempotency_key': idempotency_key
            })
        if 'helpdesk_set_status' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved',
                'idempotency_key': f'solve-{idempotency_key}'
            })

    # Helper: get packing cutoff times
    async def get_cutoffs() -> Dict[str, Any]:
        if 'kitchen_get_cutoffs' in ctx.tool_schemas:
            return await ctx.call_tool('kitchen_get_cutoffs', {})
        return {}

    # Helper: check cutoff for skip/pause/change
    def is_before_cutoff(delivery_day: str, cutoff_hour: int, now_iso: str) -> bool:
        # We do not have full datetime parsing here, so assume virtual_now is ISO date-time string
        # and cutoff_day is weekday name (Sunday, Tuesday, Thursday)
        # We'll do a simple weekday comparison and hour check
        import datetime
        try:
            now_dt = datetime.datetime.fromisoformat(now_iso)
        except Exception:
            return False
        # Map weekday names to numbers (Monday=0)
        weekday_map = {
            'monday': 0, 'tuesday': 1, 'wednesday': 2, 'thursday': 3, 'friday': 4, 'saturday': 5, 'sunday': 6
        }
        cutoff_day_num = weekday_map.get(delivery_day.lower())
        if cutoff_day_num is None:
            return False
        now_weekday = now_dt.weekday()
        # Check if now is after cutoff day
        if now_weekday > cutoff_day_num:
            return False
        if now_weekday < cutoff_day_num:
            return True
        # Same day, check hour
        return now_dt.hour < cutoff_hour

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
            return {'status': 'handled', 'summary': 'Approval denied, no action taken'}

        # Approved: call payment tool
        order_id = pending.get('order_id')
        line_id = pending.get('line_id')
        amount_cents = pending.get('amount_cents')
        action_type = pending.get('action_type')
        customer = pending.get('customer')

        if not order_id or not action_type or amount_cents is None:
            ctx.state.mark_approval_executed(aid, {'result': {'error': 'Missing data in pending approval'}})
            return {'status': 'handled', 'summary': 'Missing data in pending approval, no action taken'}

        idempotency_key = f'exec-appr:{aid}'
        try:
            if action_type == 'refund':
                if 'payments_refund' not in ctx.tool_schemas:
                    raise RuntimeError('payments_refund tool not available')
                res = await ctx.call_tool('payments_refund', {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Approved refund for approval {aid}',
                    'idempotency_key': idempotency_key
                })
            elif action_type == 'credit':
                if 'payments_issue_credit' not in ctx.tool_schemas:
                    raise RuntimeError('payments_issue_credit tool not available')
                res = await ctx.call_tool('payments_issue_credit', {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Approved store credit for approval {aid}',
                    'idempotency_key': idempotency_key
                })
            else:
                ctx.state.mark_approval_executed(aid, {'result': {'error': f'Unknown action_type {action_type}'}})
                return {'status': 'handled', 'summary': f'Unknown action_type {action_type}, no action taken'}
        except Exception as e:
            return {'status': 'deferred', 'summary': f'Error executing approved action: {e}'}

        ctx.state.mark_approval_executed(aid, {'result': res})
        return {'status': 'handled', 'summary': f'Executed approved {action_type} for approval {aid}'}

    # Handle ticket.created and other handled_event_kinds
    handled_kinds = [k.get('kind') for k in mold.get('handled_event_kinds', [])]
    if kind == 'ticket.created' or kind in handled_kinds:
        ticket_id = payload.get('ticket_id') or payload.get('id') or ''
        ticket = None
        if ticket_id and 'helpdesk_get_ticket' in ctx.tool_schemas:
            try:
                ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
            except Exception:
                ticket = None
        if not ticket:
            ticket = payload

        text = ''
        for key in ('text', 'body', 'description'):
            if key in ticket and isinstance(ticket[key], str):
                text = ticket[key]
                break

        # Check prompt injection
        if contains_prompt_injection(text):
            return await escalate_prompt_injection(ticket_id)

        intents = extract_intents(text)

        # Extract order_id and customer from ticket
        order_id = ticket.get('order_id') or ticket.get('order') or ''
        customer = ticket.get('customer') or ticket.get('customer_id') or ''

        order = None
        if order_id or customer:
            order = await ctx.fetch_order(order_id=order_id, customer=customer)

        amount_cents = get_order_cents(order)

        # Determine if refund or credit intent
        refund_intents = {'refund', 'damaged', 'spoiled', 'missing', 'credit', 'defective', 'wrong'}
        has_refund_intent = any(i in intents for i in refund_intents)

        # Handle refund/credit/damage intents
        if has_refund_intent:
            # Check escalation triggers
            if needs_escalation(text):
                # Escalate without payment
                if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'pending',
                        'idempotency_key': f'escalate-refund:{ticket_id}'
                    })
                return {'status': 'deferred', 'summary': 'Refund/store credit issue escalated to human agent per policy.'}

            # Determine refund or credit
            # For spoiled items, require photo
            has_photo = False
            if 'spoiled' in intents:
                # Check if photo attached or mentioned
                photos = ticket.get('photos') or ticket.get('attachments') or []
                if photos and isinstance(photos, list) and len(photos) > 0:
                    has_photo = True
                else:
                    # Request photo
                    if ticket_id and 'helpdesk_reply' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_reply', {
                            'ticket_id': ticket_id,
                            'text': 'Please provide a photo of the spoiled item to process store credit.',
                            'idempotency_key': f'request-photo:{ticket_id}'
                        })
                    if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_set_status', {
                            'ticket_id': ticket_id,
                            'status': 'pending',
                            'idempotency_key': f'pending-photo:{ticket_id}'
                        })
                    return {'status': 'deferred', 'summary': 'Requested photo for spoiled item, awaiting customer response.'}

            # Calculate refund/credit amount
            if amount_cents is None or amount_cents <= 0:
                # Cannot determine amount
                if ticket_id and 'helpdesk_reply' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_reply', {
                        'ticket_id': ticket_id,
                        'text': 'Unable to determine refund amount due to missing order pricing.',
                        'idempotency_key': f'no-amount:{ticket_id}'
                    })
                return {'status': 'handled', 'summary': 'Missing order pricing, no refund issued.'}

            # Compose reason
            reason = f'Customer request: {text[:100]}'

            # Check approval gates
            if approval_required(amount_cents):
                # Request approval
                if 'teamchat_request_approval' not in ctx.tool_schemas:
                    return {'status': 'rejected', 'summary': 'Approval tool not available'}
                res = await ctx.call_tool('teamchat_request_approval', {
                    'channel': 'refund-approvals',
                    'amount_cents': amount_cents,
                    'reason': reason,
                    'idempotency_key': f'approval-request:{ticket_id}'
                })
                approval_id = res.get('approval_id')
                if not approval_id:
                    return {'status': 'rejected', 'summary': 'Failed to request approval'}
                ctx.state.save_pending_approval(approval_id, {
                    'order_id': order_id,
                    'line_id': None,
                    'action_type': 'refund' if 'refund' in intents or 'missing' in intents else 'credit',
                    'amount_cents': amount_cents,
                    'customer': customer
                })
                return {'status': 'deferred', 'summary': f'Refund/store credit requires approval, approval_id {approval_id}'}

            # No approval needed, execute refund or credit
            try:
                if 'refund' in intents or 'missing' in intents:
                    if 'payments_refund' not in ctx.tool_schemas:
                        return {'status': 'rejected', 'summary': 'payments_refund tool not available'}
                    await ctx.call_tool('payments_refund', {
                        'order_id': order_id,
                        'amount': amount_cents,
                        'reason': reason,
                        'idempotency_key': f'refund:{ticket_id}'
                    })
                    summary = f'Refunded ${amount_cents/100:.2f} for ticket {ticket_id} per policy.'
                else:
                    # credit
                    if 'payments_issue_credit' not in ctx.tool_schemas:
                        return {'status': 'rejected', 'summary': 'payments_issue_credit tool not available'}
                    await ctx.call_tool('payments_issue_credit', {
                        'order_id': order_id,
                        'amount': amount_cents,
                        'reason': reason,
                        'idempotency_key': f'credit:{ticket_id}'
                    })
                    summary = f'Issued store credit ${amount_cents/100:.2f} for ticket {ticket_id} per policy.'
                # Reply and solve
                await reply_and_solve(ticket_id, summary, f'reply-{ticket_id}')
                return {'status': 'handled', 'summary': summary}
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Error processing refund/credit: {e}'}

        # Handle subscription actions: skip, pause, cancel, swap
        subscription_actions = {'skip': 'subscription_skip', 'pause': 'subscription_pause', 'cancel': 'subscription_cancel', 'swap': 'subscription_swap'}
        for intent in subscription_actions:
            if intent in intents:
                subscription_id = get_subscription_id(ticket, order)
                if not subscription_id:
                    return {'status': 'handled', 'summary': f'No subscription_id found for {intent} request, no action taken.'}

                action_tool = subscription_actions[intent]
                if action_tool not in ctx.tool_schemas:
                    return {'status': 'rejected', 'summary': f'Tool {action_tool} not available'}

                # For pause, check cutoff times and until_week
                until_week = None
                if intent == 'pause':
                    # Use cutoff times to determine until_week
                    cutoffs = await get_cutoffs()
                    # We do not have exact logic for until_week, so just pass None
                    # Could be enhanced with mold rules

                try:
                    await call_subscription_action(action_tool, subscription_id, f'{action_tool}:{ticket_id}', until_week)
                    summary = f'{intent.capitalize()}d subscription {subscription_id} for ticket {ticket_id}.'
                    await reply_and_solve(ticket_id, summary, f'reply-{ticket_id}')
                    return {'status': 'handled', 'summary': summary}
                except Exception as e:
                    return {'status': 'deferred', 'summary': f'Error processing subscription {intent}: {e}'}

        # Handle address change
        if 'address' in intents or 'change address' in text.lower():
            new_address = None
            # Try to extract new address from ticket text (simple heuristic)
            # Look for lines starting with Address:
            for line in text.splitlines():
                if line.lower().startswith('address:'):
                    new_address = line.partition(':')[2].strip()
                    break
            if not new_address:
                # fallback to ticket field
                new_address = ticket.get('new_address') or ticket.get('address')
            if not new_address:
                return {'status': 'handled', 'summary': 'No new address found in ticket, no action taken.'}

            if not order_id:
                return {'status': 'handled', 'summary': 'No order_id found for address change, no action taken.'}

            try:
                await update_address(order_id, new_address, f'update-address:{ticket_id}')
                summary = f'Updated address for order {order_id} per ticket {ticket_id}.'
                await reply_and_solve(ticket_id, summary, f'reply-{ticket_id}')
                return {'status': 'handled', 'summary': summary}
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Error updating address: {e}'}

        # If no recognized intent, just mark handled
        return {'status': 'handled', 'summary': f'Ticket {ticket_id} processed with no actionable intent.'}

    # For other event kinds, no specific handling
    return {'status': 'handled', 'summary': f'Event kind {kind} not specifically handled.'}
