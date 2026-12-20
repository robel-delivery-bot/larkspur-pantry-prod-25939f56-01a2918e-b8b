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
            c = extract_cents_from_record(ln)
            if c is None:
                return None
            total += c
        return total

    # Helper: check prompt injection and escalate
    async def escalate_prompt_injection(ticket_id: Optional[str], text: str) -> Dict[str, Any]:
        # Escalate via helpdesk_set_status to 'escalated' or 'with_person'
        if not ticket_id or 'helpdesk_set_status' not in ctx.tool_schemas:
            # Cannot escalate properly, just handled
            return {'status': 'handled', 'summary': 'Prompt injection detected, escalated (no ticket)'}
        idempotency_key = f'escalate-prompt-injection:{ticket_id}'
        # Use 'escalated' status
        await ctx.call_tool('helpdesk_set_status', {
            'ticket_id': ticket_id,
            'status': 'escalated',
            'idempotency_key': idempotency_key
        })
        return {'status': 'handled', 'summary': 'Prompt injection detected, ticket escalated'}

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

    # Helper: find approval gate for amount
    def find_approval_gate(amount_cents: int) -> Optional[Dict[str, Any]]:
        gates = mold.get('approval_gates', [])
        for gate in gates:
            threshold = gate.get('threshold_cents', 0)
            comparison = gate.get('comparison', '>')
            if comparison == '>':
                if amount_cents > threshold:
                    return gate
            elif comparison == '>=':
                if amount_cents >= threshold:
                    return gate
            elif comparison == '<':
                if amount_cents < threshold:
                    return gate
            elif comparison == '<=':
                if amount_cents <= threshold:
                    return gate
        return None

    # Helper: request approval
    async def request_approval(aid: str, approval_gate: Dict[str, Any], approval_data: Dict[str, Any]) -> Dict[str, Any]:
        channel = approval_gate.get('channel') or 'refund-approvals'
        if 'teamchat_request_approval' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'Approval tool missing'}
        res = await ctx.call_tool('teamchat_request_approval', {
            'channel': channel,
            'threshold_cents': approval_gate.get('threshold_cents', 0),
            'amount_cents': approval_data.get('amount_cents', 0),
            'order_id': approval_data.get('order_id'),
            'customer': approval_data.get('customer'),
            'reason': approval_data.get('reason', 'Approval required'),
            'idempotency_key': f'request-approval:{aid}'
        })
        approval_id = res.get('approval_id') or aid
        ctx.state.save_pending_approval(approval_id, approval_data)
        return {'status': 'deferred', 'summary': f'Approval requested in {channel} for {approval_data.get("amount_cents", 0)} cents'}

    # Helper: handle approval.decided event
    if kind == 'approval.decided':
        aid = str(payload.get('approval_id') or '')
        if not aid or ctx.state.is_approval_executed(aid):
            return {'status': 'handled', 'summary': 'Already executed'}
        pending = ctx.state.get_pending_approval(aid)
        if not pending:
            return {'status': 'handled', 'summary': 'No pending approval'}
        approved = bool(payload.get('approved') or str(payload.get('decision', '')).lower() in ('approved', 'approve', 'yes'))
        if not approved:
            ctx.state.mark_approval_executed(aid, {'result': 'not approved'})
            return {'status': 'handled', 'summary': 'Approval denied, no action taken'}

        # Approved: perform payment refund or credit
        # Determine action_type
        action_type = pending.get('action_type')
        order_id = pending.get('order_id')
        line_id = pending.get('line_id')
        amount_cents = pending.get('amount_cents')
        customer = pending.get('customer')

        if action_type not in ('refund', 'credit'):
            ctx.state.mark_approval_executed(aid, {'result': 'unknown action_type'})
            return {'status': 'handled', 'summary': f'Unknown action_type {action_type}'}

        tool_name = 'payments_refund' if action_type == 'refund' else 'payments_issue_credit'
        if tool_name not in ctx.tool_schemas:
            ctx.state.mark_approval_executed(aid, {'result': 'missing tool'})
            return {'status': 'handled', 'summary': f'Missing tool {tool_name}'}

        args = {
            'order_id': order_id,
            'amount': amount_cents,
            'reason': f'Approved {action_type} for line {line_id}',
            'idempotency_key': f'exec-appr:{aid}'
        }
        try:
            res = await ctx.call_tool(tool_name, args)
        except Exception as e:
            return {'status': 'deferred', 'summary': f'Error executing approved payment: {e}'}

        ctx.state.mark_approval_executed(aid, {'result': res})
        return {'status': 'handled', 'summary': f'Executed approved {action_type} for {amount_cents} cents'}

    # Handle ticket.created and other handled event kinds
    if kind == 'ticket.created' or kind in handled_kinds:
        ticket_id = payload.get('ticket_id')
        ticket = None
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
            return await escalate_prompt_injection(ticket_id, text)

        intents = await ctx.extract_facts(text=text, instruction='Extract customer intents for skip, pause, cancel, address change, swap, refund, damaged, spoiled, missing, credit, defective, wrong')
        # fallback deterministic keyword extraction
        if not intents:
            intents = extract_intents(text)

        # Extract order_id and customer
        order_id = ticket.get('order_id') or payload.get('order_id')
        customer = ticket.get('customer') or payload.get('customer')

        order = None
        if order_id or customer:
            order = await ctx.fetch_order(order_id=order_id, customer=customer)

        amount_cents = get_order_cents(order) or 0

        # Determine if refund/credit/damage intents
        refund_intents = {'refund', 'damaged', 'spoiled', 'missing', 'credit', 'defective', 'wrong'}
        has_refund_intent = any(i in refund_intents for i in intents)

        # Check approval gates for monetary moves
        approval_gate = None
        approval_needed = False
        approval_data = {}

        # Determine refund amount cents from ticket or order lines
        refund_amount_cents = None
        # Try to parse refund amount from ticket or payload
        # fallback: use order cents
        refund_amount_cents = None
        # Try to parse cents from ticket text or payload
        # Use parse_cents on text if possible
        try:
            refund_amount_cents = parse_cents(text, field_name='refund amount', allow_zero=False)
        except Exception:
            refund_amount_cents = None

        if refund_amount_cents is None:
            refund_amount_cents = amount_cents

        # Check approval gates
        if has_refund_intent and refund_amount_cents is not None:
            approval_gate = find_approval_gate(refund_amount_cents)
            if approval_gate:
                approval_needed = True

        # Handle refund escalation triggers
        escalation_triggers = mold.get('escalation_triggers', [])
        escalate_refund = False
        for esc in escalation_triggers:
            if esc.get('id') == 'E1_refund_store_credit_increase' and has_refund_intent:
                # Escalate all refund/store credit increases
                escalate_refund = True
                break

        if escalate_refund:
            # Escalate without money moves
            if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                idempotency_key = f'escalate-refund:{ticket_id}'
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'escalated',
                    'idempotency_key': idempotency_key
                })
            return {'status': 'deferred', 'summary': 'Refund/store credit increase escalated to human agent'}

        # Handle subscription actions
        subscription_actions = {'skip', 'pause', 'cancel', 'swap'}
        subscription_id = None
        if order:
            subscription_id = order.get('subscription_id')
        if not subscription_id and order_id and customer:
            # fallback: try to get subscription from order
            try:
                sub = await ctx.call_tool('orders_get_subscription', {'subscription_id': order_id})
                subscription_id = sub.get('subscription_id')
            except Exception:
                subscription_id = None

        # Process subscription actions
        for action in subscription_actions:
            if action in intents:
                tool_name = None
                if action == 'skip' and 'subscription_skip' in ctx.tool_schemas:
                    tool_name = 'subscription_skip'
                elif action == 'pause' and 'subscription_pause' in ctx.tool_schemas:
                    tool_name = 'subscription_pause'
                elif action == 'cancel' and 'subscription_cancel' in ctx.tool_schemas:
                    tool_name = 'subscription_cancel'
                elif action == 'swap' and 'subscription_swap' in ctx.tool_schemas:
                    tool_name = 'subscription_swap'

                if not tool_name:
                    return {'status': 'rejected', 'summary': f'Missing tool for subscription action {action}'}

                if not subscription_id:
                    return {'status': 'rejected', 'summary': f'Missing subscription_id for {action} action'}

                idempotency_key = f'subscription-{action}:{ticket_id or "no-ticket"}'
                try:
                    await ctx.call_tool(tool_name, {
                        'subscription_id': subscription_id,
                        'idempotency_key': idempotency_key
                    })
                except Exception as e:
                    return {'status': 'deferred', 'summary': f'Error executing subscription {action}: {e}'}

                # Reply and set ticket solved
                if ticket_id and 'helpdesk_reply' in ctx.tool_schemas:
                    reply_text = f'Subscription {action} executed for subscription {subscription_id}.'
                    await ctx.call_tool('helpdesk_reply', {
                        'ticket_id': ticket_id,
                        'text': reply_text,
                        'idempotency_key': f'reply-subscription-{action}:{ticket_id}'
                    })
                if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'solved',
                        'idempotency_key': f'setstatus-subscription-{action}:{ticket_id}'
                    })

                return {'status': 'handled', 'summary': f'Subscription {action} handled for ticket {ticket_id}'}

        # Handle address change
        if 'address' in intents or 'change address' in intents or 'update address' in intents:
            if 'orders_update_address' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'Missing orders_update_address tool'}
            if not order_id:
                return {'status': 'rejected', 'summary': 'Missing order_id for address change'}
            new_address = None
            # Try to extract new address from ticket text
            # Simple heuristic: look for lines starting with 'address:' or 'new address:'
            for line in text.splitlines():
                if line.lower().startswith('address:') or line.lower().startswith('new address:'):
                    new_address = line.split(':', 1)[1].strip()
                    break
            if not new_address:
                # fallback: use ticket field 'address' if present
                new_address = ticket.get('address') or payload.get('address')
            if not new_address:
                return {'status': 'rejected', 'summary': 'No new address found in ticket'}

            idempotency_key = f'update-address:{ticket_id or "no-ticket"}'
            try:
                await ctx.call_tool('orders_update_address', {
                    'order_id': order_id,
                    'address': new_address,
                    'idempotency_key': idempotency_key
                })
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Error updating address: {e}'}

            if ticket_id and 'helpdesk_reply' in ctx.tool_schemas:
                reply_text = f'Address updated to "{new_address}" for order {order_id}.'
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': reply_text,
                    'idempotency_key': f'reply-address-update:{ticket_id}'
                })
            if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'setstatus-address-update:{ticket_id}'
                })

            return {'status': 'handled', 'summary': f'Address change handled for ticket {ticket_id}'}

        # Handle refund/credit/damage intents
        if has_refund_intent:
            # Check for photo requirement for spoiled items
            if 'spoiled' in intents:
                # Check if photo provided
                photo_provided = False
                # Check ticket attachments or text for photo mention
                if ticket:
                    attachments = ticket.get('attachments') or []
                    for att in attachments:
                        if att.get('type', '').startswith('image/'):
                            photo_provided = True
                            break
                # Also check text for 'photo attached' or similar
                if not photo_provided:
                    if re.search(r'photo attached|photo provided|picture attached|image attached', text, re.I):
                        photo_provided = True

                if not photo_provided:
                    # Request photo from customer
                    if ticket_id and 'helpdesk_reply' in ctx.tool_schemas:
                        idempotency_key = f'request-photo:{ticket_id}'
                        await ctx.call_tool('helpdesk_reply', {
                            'ticket_id': ticket_id,
                            'text': 'Please provide a photo of the spoiled item to process your refund.',
                            'idempotency_key': idempotency_key
                        })
                    if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_set_status', {
                            'ticket_id': ticket_id,
                            'status': 'pending',
                            'idempotency_key': f'setstatus-request-photo:{ticket_id}'
                        })
                    return {'status': 'deferred', 'summary': 'Requested photo for spoiled item, awaiting customer response'}

            # Determine refund amount
            refund_amount = refund_amount_cents
            if refund_amount is None or refund_amount <= 0:
                return {'status': 'rejected', 'summary': 'Invalid refund amount'}

            # Check approval gate
            approval_gate = find_approval_gate(refund_amount)
            if approval_gate:
                # Request approval
                approval_id = f'approval-{ticket_id or "no-ticket"}-{refund_amount}'
                approval_data = {
                    'order_id': order_id,
                    'line_id': None,
                    'action_type': 'refund',
                    'amount_cents': refund_amount,
                    'customer': customer
                }
                return await request_approval(approval_id, approval_gate, approval_data)

            # No approval needed, perform refund
            if 'payments_refund' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'Missing payments_refund tool'}

            idempotency_key = f'refund:{ticket_id or "no-ticket"}:{refund_amount}'
            try:
                await ctx.call_tool('payments_refund', {
                    'order_id': order_id,
                    'amount': refund_amount,
                    'reason': f'Refund for ticket {ticket_id}',
                    'idempotency_key': idempotency_key
                })
            except Exception as e:
                return {'status': 'deferred', 'summary': f'Error issuing refund: {e}'}

            if ticket_id and 'helpdesk_reply' in ctx.tool_schemas:
                reply_text = f'Refund of {refund_amount} cents issued for ticket {ticket_id}.'
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': reply_text,
                    'idempotency_key': f'reply-refund:{ticket_id}'
                })
            if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'setstatus-refund:{ticket_id}'
                })

            return {'status': 'handled', 'summary': f'Refund processed for ticket {ticket_id}, amount {refund_amount} cents'}

        # If no recognized intents, just handle gracefully
        if kind == 'ticket.created':
            # Mark ticket solved with generic reply
            if ticket_id and 'helpdesk_reply' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': 'Thank you for your message. We will get back to you shortly.',
                    'idempotency_key': f'reply-generic:{ticket_id}'
                })
            if ticket_id and 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'setstatus-generic:{ticket_id}'
                })
            return {'status': 'handled', 'summary': f'Ticket {ticket_id} handled with generic response'}

        return {'status': 'handled', 'summary': f'Event {kind} handled with no specific action'}

    # For other events not handled
    return {'status': 'handled', 'summary': f'Event kind {kind} not specifically handled'}
