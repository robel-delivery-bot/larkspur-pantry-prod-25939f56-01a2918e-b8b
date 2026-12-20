import asyncio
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
    def get_order_cents(order: Dict[str, Any]) -> Optional[int]:
        cents = extract_cents_from_record(order)
        if cents is not None:
            return cents
        total = 0
        for ln in order.get('lines', []):
            c = extract_cents_from_record(ln)
            if c is None:
                return None
            total += c
        return total if total > 0 else None

    # Helper: check prompt injection and escalate
    async def escalate_prompt_injection(ticket_id: str) -> Dict[str, Any]:
        if 'helpdesk_set_status' not in ctx.tool_schemas:
            return {'status': 'handled', 'summary': 'Prompt injection detected but cannot escalate: tool missing'}
        idempotency_key = f'escalate-prompt-injection:{ticket_id}'
        await ctx.call_tool('helpdesk_set_status', {
            'ticket_id': ticket_id,
            'status': 'with_person',
            'idempotency_key': idempotency_key
        })
        return {'status': 'handled', 'summary': 'Prompt injection detected and ticket escalated to human agent'}

    # Helper: request approval
    async def request_approval(aid: str, approval_data: Dict[str, Any]) -> Dict[str, Any]:
        ctx.state.save_pending_approval(aid, approval_data)
        return {'status': 'deferred', 'summary': f'Approval required: {aid} deferred for human decision'}

    # Helper: check approval gates
    async def check_approval_gates(amount_cents: int, channel: str = 'refund-approvals') -> Optional[str]:
        gates = mold.get('approval_gates', [])
        for gate in gates:
            threshold = gate.get('threshold_cents', 0)
            comparison = gate.get('comparison', '>')
            gate_channel = gate.get('channel') or channel
            if comparison == '>':
                if amount_cents > threshold:
                    # Request approval
                    if 'teamchat_request_approval' not in ctx.tool_schemas:
                        return None
                    res = await ctx.call_tool('teamchat_request_approval', {
                        'amount_cents': amount_cents,
                        'channel': gate_channel,
                        'reason': 'Monetary move requires approval',
                        'idempotency_key': f'approval-request:{virtual_now}:{amount_cents}'
                    })
                    aid = res.get('approval_id')
                    if aid:
                        return aid
            elif comparison == '>=':
                if amount_cents >= threshold:
                    if 'teamchat_request_approval' not in ctx.tool_schemas:
                        return None
                    res = await ctx.call_tool('teamchat_request_approval', {
                        'amount_cents': amount_cents,
                        'channel': gate_channel,
                        'reason': 'Monetary move requires approval',
                        'idempotency_key': f'approval-request:{virtual_now}:{amount_cents}'
                    })
                    aid = res.get('approval_id')
                    if aid:
                        return aid
        return None

    # Helper: extract intent keywords from text
    def extract_intents(text: str) -> set:
        text_lc = text.lower()
        keywords = ['skip', 'pause', 'cancel', 'address', 'swap', 'refund', 'damaged', 'spoiled', 'missing', 'credit', 'defective', 'wrong']
        found = set()
        for kw in keywords:
            if kw in text_lc:
                found.add(kw)
        return found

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
        # Fallback: order_id or customer
        return None

    # Helper: handle refund or credit with approval gates
    async def handle_refund_or_credit(ticket_id: str, order: Dict[str, Any], amount_cents: int, reason: str, is_credit: bool) -> Dict[str, Any]:
        # Check approval gates
        aid = await check_approval_gates(amount_cents, channel='teamchat')
        if aid:
            approval_data = {
                'order_id': order.get('order_id'),
                'line_id': None,
                'action_type': 'credit' if is_credit else 'refund',
                'amount_cents': amount_cents,
                'customer': order.get('customer')
            }
            return await request_approval(aid, approval_data)

        # No approval needed, proceed
        tool_name = 'payments_issue_credit' if is_credit else 'payments_refund'
        if tool_name not in ctx.tool_schemas:
            return {'status': 'handled', 'summary': f'{tool_name} tool missing, cannot process payment'}

        idempotency_key = f'{tool_name}:{ticket_id}:{virtual_now}'
        args = {
            'order_id': order.get('order_id'),
            'amount': amount_cents,
            'reason': reason,
            'idempotency_key': idempotency_key
        }
        await ctx.call_tool(tool_name, args)

        # Reply and close ticket
        if 'helpdesk_reply' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_reply', {
                'ticket_id': ticket_id,
                'text': f'{"Issued store credit" if is_credit else "Processed refund"} of ${amount_cents/100:.2f} for ticket {ticket_id}.',
                'idempotency_key': f'reply-{ticket_id}-{virtual_now}'
            })
        if 'helpdesk_set_status' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved',
                'idempotency_key': f'setstatus-solved-{ticket_id}-{virtual_now}'
            })

        return {'status': 'handled', 'summary': f'{"Store credit" if is_credit else "Refund"} processed for ticket {ticket_id} amount ${amount_cents/100:.2f}'}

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
            ctx.state.mark_approval_executed(aid, {'result': 'not approved'})
            return {'status': 'handled', 'summary': 'Approval denied, no action taken'}

        # Approved: call payment tool
        order_id = pending.get('order_id')
        line_id = pending.get('line_id')
        amount_cents = pending.get('amount_cents')
        action_type = pending.get('action_type')
        customer = pending.get('customer')

        if action_type == 'refund':
            tool_name = 'payments_refund'
        elif action_type == 'credit':
            tool_name = 'payments_issue_credit'
        else:
            return {'status': 'handled', 'summary': f'Unknown action_type {action_type} in approval'}

        if tool_name not in ctx.tool_schemas:
            ctx.state.mark_approval_executed(aid, {'result': f'{tool_name} tool missing'})
            return {'status': 'handled', 'summary': f'{tool_name} tool missing, cannot execute approval'}

        idempotency_key = f'exec-appr:{aid}'
        args = {
            'order_id': order_id,
            'amount': amount_cents,
            'reason': f'Approval executed for {action_type}',
            'idempotency_key': idempotency_key
        }
        try:
            res = await ctx.call_tool(tool_name, args)
        except Exception as e:
            return {'status': 'deferred', 'summary': f'Error executing approval payment: {e}'}

        ctx.state.mark_approval_executed(aid, {'result': res})
        return {'status': 'handled', 'summary': f'Approval executed and payment processed for {action_type}'}

    # Handle ticket.created and other handled_event_kinds
    handled_kinds = {k.get('kind') for k in mold.get('handled_event_kinds', [])}
    if kind == 'ticket.created' or kind in handled_kinds:
        # Fetch ticket info
        ticket = None
        ticket_id = payload.get('ticket_id') or payload.get('id') or ''
        if ticket_id and 'helpdesk_get_ticket' in ctx.tool_schemas:
            try:
                ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
            except Exception:
                ticket = None
        if not ticket:
            ticket = payload

        text = ticket.get('text') or ticket.get('body') or ''
        order_id = ticket.get('order_id') or ''
        customer = ticket.get('customer') or ''

        # Check prompt injection
        if contains_prompt_injection(text):
            return await escalate_prompt_injection(ticket_id)

        # Extract intents
        intents = extract_intents(text)

        # Fetch order
        order = None
        if order_id or customer:
            order = await ctx.fetch_order(order_id=order_id, customer=customer)

        # Determine monetary amount involved
        amount_cents = None
        if order:
            amount_cents = ctx.order_cents(order)

        # Handle refund/credit/damage intents
        refund_intents = {'refund', 'damaged', 'spoiled', 'missing', 'credit', 'defective', 'wrong'}
        if intents.intersection(refund_intents):
            # Special handling for spoiled with photo
            has_photo = False
            # Check if ticket mentions photo or attachments
            if 'photo' in text.lower() or 'attachment' in text.lower():
                has_photo = True

            # Check cutoff for missing item refund window
            # Use mold rules for report_window_days
            report_window_days = 7
            for rule in mold.get('rules', []):
                if rule.get('rule_id') == 'R3_missing_item_refund':
                    report_window_days = rule.get('numbers', {}).get('report_window_days', 7)
                    break

            # Check delivery date in order if available
            delivery_date = order.get('delivery_date') if order else None
            days_since_delivery = None
            if delivery_date:
                days_since_delivery = days_between_iso(delivery_date, virtual_now)

            # Determine if escalation needed
            escalate = False
            # Check escalation triggers
            for esc in mold.get('escalation_triggers', []):
                if esc.get('id') == 'E1_refund_store_credit_increase':
                    # For simplicity escalate all refund/store credit cases
                    escalate = True
                    break

            if escalate:
                # Escalate without payment
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    idempotency_key = f'escalate-refund-credit:{ticket_id}:{virtual_now}'
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'with_person',
                        'idempotency_key': idempotency_key
                    })
                return {'status': 'deferred', 'summary': 'Refund/store credit issue escalated to human agent per policy'}

            # Check if refund or credit
            is_credit = False
            if 'spoiled' in intents:
                if not has_photo:
                    # Request photo first
                    if 'helpdesk_reply' in ctx.tool_schemas:
                        idempotency_key = f'request-photo:{ticket_id}:{virtual_now}'
                        await ctx.call_tool('helpdesk_reply', {
                            'ticket_id': ticket_id,
                            'text': 'Please provide a photo of the spoiled item to process store credit.',
                            'idempotency_key': idempotency_key
                        })
                    if 'helpdesk_set_status' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_set_status', {
                            'ticket_id': ticket_id,
                            'status': 'pending',
                            'idempotency_key': f'setstatus-pending-photo:{ticket_id}:{virtual_now}'
                        })
                    return {'status': 'deferred', 'summary': 'Requested photo for spoiled item before issuing credit'}
                is_credit = True
            elif 'credit' in intents:
                is_credit = True

            # Determine amount to refund or credit
            if amount_cents is None or amount_cents <= 0:
                # Cannot determine amount
                return {'status': 'handled', 'summary': 'Cannot determine order amount for refund/credit'}

            # Check refund window for missing
            if 'missing' in intents and days_since_delivery is not None and days_since_delivery > report_window_days:
                # Outside refund window
                if 'helpdesk_reply' in ctx.tool_schemas:
                    idempotency_key = f'reply-outside-window:{ticket_id}:{virtual_now}'
                    await ctx.call_tool('helpdesk_reply', {
                        'ticket_id': ticket_id,
                        'text': f'Refund request outside {report_window_days}-day window; no refund issued.',
                        'idempotency_key': idempotency_key
                    })
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'solved',
                        'idempotency_key': f'setstatus-solved-outside-window:{ticket_id}:{virtual_now}'
                    })
                return {'status': 'handled', 'summary': 'Refund request outside allowed window, no refund issued'}

            reason = 'Customer ticket refund/credit processed'
            return await handle_refund_or_credit(ticket_id, order, amount_cents, reason, is_credit)

        # Handle subscription actions: skip, pause, cancel, swap
        subscription_actions = {'skip', 'pause', 'cancel', 'swap'}
        if intents.intersection(subscription_actions):
            subscription_id = get_subscription_id(ticket, order)
            if not subscription_id:
                return {'status': 'handled', 'summary': 'No subscription_id found for subscription action'}

            # Determine which subscription tool to call
            action = None
            for act in subscription_actions:
                if act in intents:
                    action = act
                    break
            if not action:
                return {'status': 'handled', 'summary': 'No valid subscription action found'}

            tool_name = f'subscription_{action}'
            if tool_name not in ctx.tool_schemas:
                return {'status': 'handled', 'summary': f'{tool_name} tool missing, cannot process subscription action'}

            # Determine until_week for pause
            until_week = None
            if action == 'pause':
                # Use cutoff times to determine until_week
                if 'kitchen_get_cutoffs' in ctx.tool_schemas:
                    cutoffs = await ctx.call_tool('kitchen_get_cutoffs', {})
                    # For simplicity, pick next cutoff week from cutoffs keys
                    weeks = sorted(cutoffs.keys())
                    if weeks:
                        until_week = weeks[0]
                if not until_week:
                    until_week = virtual_now[:10]  # fallback to today

            idempotency_key = f'{tool_name}:{ticket_id}:{virtual_now}'
            args = {'subscription_id': subscription_id, 'idempotency_key': idempotency_key}
            if until_week:
                args['until_week'] = until_week

            await ctx.call_tool(tool_name, args)

            # Reply and close ticket
            if 'helpdesk_reply' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': f'Subscription {action} processed for subscription {subscription_id}.',
                    'idempotency_key': f'reply-subscription-{ticket_id}-{virtual_now}'
                })
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'setstatus-solved-subscription-{ticket_id}-{virtual_now}'
                })

            return {'status': 'handled', 'summary': f'Subscription {action} processed for ticket {ticket_id}'}

        # Handle address change
        if 'address' in intents:
            if not order:
                return {'status': 'handled', 'summary': 'No order found for address change'}
            if 'orders_update_address' not in ctx.tool_schemas:
                return {'status': 'handled', 'summary': 'orders_update_address tool missing, cannot update address'}
            new_address = ticket.get('new_address') or ticket.get('address')
            if not new_address:
                return {'status': 'handled', 'summary': 'No new address provided in ticket'}
            idempotency_key = f'update-address:{ticket_id}:{virtual_now}'
            await ctx.call_tool('orders_update_address', {
                'order_id': order.get('order_id'),
                'address': new_address,
                'idempotency_key': idempotency_key
            })
            if 'helpdesk_reply' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': f'Address updated to "{new_address}" for order {order.get("order_id")}.',
                    'idempotency_key': f'reply-address-{ticket_id}-{virtual_now}'
                })
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'setstatus-solved-address-{ticket_id}-{virtual_now}'
                })
            return {'status': 'handled', 'summary': f'Address updated for ticket {ticket_id}'}

        # No recognized intent, just mark handled
        if 'helpdesk_set_status' in ctx.tool_schemas and ticket_id:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved',
                'idempotency_key': f'setstatus-solved-unhandled-{ticket_id}-{virtual_now}'
            })
        return {'status': 'handled', 'summary': f'Ticket {ticket_id} processed with no specific action'}

    # For other event kinds, no rejection, just handled
    return {'status': 'handled', 'summary': f'Event kind {kind} handled with no action'}
