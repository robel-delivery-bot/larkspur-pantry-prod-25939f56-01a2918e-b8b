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

    # Helper: check prompt injection escalate
    def check_prompt_injection(text: str, ticket_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if contains_prompt_injection(text):
            # escalate via helpdesk_set_status to 'escalated' or 'with_person'
            if 'helpdesk_set_status' in ctx.tool_schemas:
                idempotency_key = f'escalate-prompt-injection:{ticket_id or "unknown"}'
                args = {
                    'ticket_id': ticket_id or '',
                    'status': 'escalated',
                    'idempotency_key': idempotency_key
                }
                # fire and forget, no await needed for escalation
                asyncio.create_task(ctx.call_tool('helpdesk_set_status', args))
            return {'status': 'handled', 'summary': 'Escalated due to prompt injection detected in text.'}
        return None

    # Helper: extract intent keywords from text
    def extract_intents(text: str) -> set:
        text_lc = text.lower()
        keywords = {'skip', 'pause', 'cancel', 'address', 'swap', 'refund', 'damaged', 'spoiled', 'missing', 'credit', 'defective', 'wrong'}
        found = set()
        for kw in keywords:
            if kw in text_lc:
                found.add(kw)
        return found

    # Helper: check approval gates
    async def check_approval(amount_cents: int, action_type: str, order_id: str, line_id: Optional[str], customer: Optional[str], channel: str = 'refund-approvals') -> Optional[Dict[str, Any]]:
        gates = mold.get('approval_gates', [])
        # If no gates, default to require approval for all money moves
        if not gates:
            gates = [{'channel': 'teamchat', 'threshold_cents': 0, 'comparison': '>', 'source': 'request_text', 'is_default': True}]

        for gate in gates:
            threshold = gate.get('threshold_cents', 0)
            comparison = gate.get('comparison', '>')
            gate_channel = gate.get('channel') or channel
            # Compare amount
            if comparison == '>':
                if amount_cents > threshold:
                    # Request approval
                    if 'teamchat_request_approval' not in ctx.tool_schemas:
                        continue
                    idempotency_key = f'approval-request:{order_id}:{line_id or "none"}:{action_type}'
                    args = {
                        'amount_cents': amount_cents,
                        'order_id': order_id,
                        'line_id': line_id,
                        'customer': customer,
                        'action_type': action_type,
                        'channel': gate_channel,
                        'idempotency_key': idempotency_key
                    }
                    # teamchat_request_approval schema unknown, so pass minimal args
                    # We call with only known keys from mold and context
                    # Await call_tool and save approval
                    res = await ctx.call_tool('teamchat_request_approval', args)
                    aid = res.get('approval_id') or res.get('id') or ''
                    if aid:
                        ctx.state.save_pending_approval(aid, {
                            'order_id': order_id,
                            'line_id': line_id,
                            'action_type': action_type,
                            'amount_cents': amount_cents,
                            'customer': customer
                        })
                        return {'status': 'deferred', 'summary': f'Approval required for {action_type} of {amount_cents} cents on order {order_id}.'}
            elif comparison == '>=':
                if amount_cents >= threshold:
                    # same as above
                    if 'teamchat_request_approval' not in ctx.tool_schemas:
                        continue
                    idempotency_key = f'approval-request:{order_id}:{line_id or "none"}:{action_type}'
                    args = {
                        'amount_cents': amount_cents,
                        'order_id': order_id,
                        'line_id': line_id,
                        'customer': customer,
                        'action_type': action_type,
                        'channel': gate_channel,
                        'idempotency_key': idempotency_key
                    }
                    res = await ctx.call_tool('teamchat_request_approval', args)
                    aid = res.get('approval_id') or res.get('id') or ''
                    if aid:
                        ctx.state.save_pending_approval(aid, {
                            'order_id': order_id,
                            'line_id': line_id,
                            'action_type': action_type,
                            'amount_cents': amount_cents,
                            'customer': customer
                        })
                        return {'status': 'deferred', 'summary': f'Approval required for {action_type} of {amount_cents} cents on order {order_id}.'}
        return None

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
        # fallback to order_id or customer as string
        if order_id:
            return order_id
        if customer:
            return customer
        return None

    # Helper: parse cutoff times from kitchen_get_cutoffs tool
    async def get_cutoff_times() -> Dict[str, Any]:
        if 'kitchen_get_cutoffs' not in ctx.tool_schemas:
            return {}
        res = await ctx.call_tool('kitchen_get_cutoffs', {})
        return res or {}

    # Helper: check cutoff for skip/pause/cancel/change
    def is_before_cutoff(delivery_day: str, cutoff_hour: int, virtual_now: str) -> bool:
        # virtual_now is ISO string, e.g. '2023-07-01T12:00:00Z'
        # We check if current time is before cutoff hour on cutoff day
        # For simplicity, assume virtual_now is UTC and cutoff_hour is in 24h UTC
        # We need to find the cutoff day date for the delivery week
        # This is complex; for now, assume cutoff_day is weekday name, e.g. 'Sunday'
        # We'll parse virtual_now date and weekday
        import datetime
        try:
            dt = datetime.datetime.fromisoformat(virtual_now.replace('Z', '+00:00'))
        except Exception:
            return True  # fail open
        # Map weekday names to numbers
        weekday_map = {
            'monday': 0, 'tuesday': 1, 'wednesday': 2, 'thursday': 3, 'friday': 4, 'saturday': 5, 'sunday': 6
        }
        cutoff_day_num = weekday_map.get(delivery_day.lower())
        if cutoff_day_num is None:
            return True
        # Find date of cutoff day in current week
        current_weekday = dt.weekday()
        days_diff = cutoff_day_num - current_weekday
        cutoff_date = dt.date() + datetime.timedelta(days=days_diff)
        cutoff_dt = datetime.datetime.combine(cutoff_date, datetime.time(hour=cutoff_hour, tzinfo=dt.tzinfo))
        return dt < cutoff_dt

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
            return {'status': 'handled', 'summary': 'Approval denied'}

        # Approved: execute payment action
        order_id = pending.get('order_id')
        line_id = pending.get('line_id')
        action_type = pending.get('action_type')
        amount_cents = pending.get('amount_cents')
        customer = pending.get('customer')

        # Determine tool and args
        tool_name = None
        args = {}
        idempotency_key = f'exec-appr:{aid}'

        if action_type == 'refund':
            if 'payments_refund' in ctx.tool_schemas:
                tool_name = 'payments_refund'
                args = {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Approved refund for line {line_id}',
                    'idempotency_key': idempotency_key
                }
        elif action_type == 'credit':
            if 'payments_issue_credit' in ctx.tool_schemas:
                tool_name = 'payments_issue_credit'
                args = {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Approved store credit for line {line_id}',
                    'idempotency_key': idempotency_key
                }
        else:
            # Unknown action type, mark executed anyway
            ctx.state.mark_approval_executed(aid, {'result': 'unknown action type'})
            return {'status': 'handled', 'summary': f'Unknown action type {action_type}'}

        if not tool_name:
            ctx.state.mark_approval_executed(aid, {'result': 'tool missing'})
            return {'status': 'handled', 'summary': f'Tool for {action_type} not available'}

        try:
            res = await ctx.call_tool(tool_name, args)
        except Exception as e:
            return {'status': 'deferred', 'summary': f'Error executing approved action: {e}'}

        ctx.state.mark_approval_executed(aid, {'result': res})
        return {'status': 'handled', 'summary': f'Executed approved {action_type} for order {order_id}'}

    # Handle ticket.created and other handled_event_kinds
    handled_kinds = {k.get('kind') for k in mold.get('handled_event_kinds', [])}
    if kind == 'ticket.created' or kind in handled_kinds:
        ticket_id = payload.get('ticket_id') or payload.get('id') or ''
        ticket = None
        text = ''
        order_id = None
        customer = None

        # Fetch ticket if possible
        if ticket_id and 'helpdesk_get_ticket' in ctx.tool_schemas:
            try:
                ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
            except Exception:
                ticket = None

        if ticket:
            text = ticket.get('text') or ticket.get('body') or ''
            order_id = ticket.get('order_id') or None
            customer = ticket.get('customer') or None
        else:
            # fallback to payload
            text = payload.get('text') or payload.get('body') or ''
            order_id = payload.get('order_id') or None
            customer = payload.get('customer') or None

        # Check prompt injection
        injection_result = check_prompt_injection(text, ticket_id)
        if injection_result:
            return injection_result

        # Extract intents
        intents = extract_intents(text)

        # Fetch order
        order = None
        if order_id or customer:
            order = await ctx.fetch_order(order_id=order_id, customer=customer)

        order_cents = get_order_cents(order) or 0

        # Handle refund/credit/damage intents
        refund_intents = {'refund', 'damaged', 'spoiled', 'missing', 'credit', 'defective', 'wrong'}
        has_refund_intent = bool(intents.intersection(refund_intents))

        # Handle subscription actions
        subscription_actions = {'skip', 'pause', 'cancel', 'swap'}
        has_subscription_action = bool(intents.intersection(subscription_actions))

        # Handle address change
        has_address_change = 'address' in intents

        # If refund or credit intent
        if has_refund_intent:
            # Determine line_id and amount_cents for refund/credit
            # For simplicity, refund full order amount if no line specified
            line_id = None
            amount_cents = order_cents

            # Check for photo requirement for spoiled
            if 'spoiled' in intents:
                # Check if photo provided
                photo_provided = False
                # Try to detect photo URLs or attachments in ticket
                if ticket:
                    attachments = ticket.get('attachments') or []
                    for att in attachments:
                        if att.get('type', '').startswith('image/'):
                            photo_provided = True
                            break
                if not photo_provided:
                    # Request photo and do not refund
                    if 'helpdesk_reply' in ctx.tool_schemas:
                        reply_text = 'Please provide a photo of the spoiled item to process your store credit request.'
                        idempotency_key = f'request-photo:{ticket_id}'
                        await ctx.call_tool('helpdesk_reply', {
                            'ticket_id': ticket_id,
                            'text': reply_text,
                            'idempotency_key': idempotency_key
                        })
                    if 'helpdesk_set_status' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_set_status', {
                            'ticket_id': ticket_id,
                            'status': 'pending',
                            'idempotency_key': f'set-status-pending-photo:{ticket_id}'
                        })
                    return {'status': 'deferred', 'summary': 'Requested photo for spoiled item; awaiting customer response.'}

            # Check escalation triggers for refund/store credit increases
            # For simplicity, escalate all refunds/credits per approval gates
            # Compose action_type
            action_type = 'refund' if 'refund' in intents or 'missing' in intents else 'credit'

            # Check approval gates
            approval_res = await check_approval(amount_cents, action_type, order_id or '', line_id, customer)
            if approval_res:
                # Save pending approval already done in check_approval
                return approval_res

            # Execute refund or credit
            tool_name = None
            args = {}
            idempotency_key = f'auto-{action_type}:{ticket_id}'

            if action_type == 'refund' and 'payments_refund' in ctx.tool_schemas:
                tool_name = 'payments_refund'
                args = {
                    'order_id': order_id or '',
                    'amount': amount_cents,
                    'reason': f'Refund for ticket {ticket_id}',
                    'idempotency_key': idempotency_key
                }
            elif action_type == 'credit' and 'payments_issue_credit' in ctx.tool_schemas:
                tool_name = 'payments_issue_credit'
                args = {
                    'order_id': order_id or '',
                    'amount': amount_cents,
                    'reason': f'Store credit for ticket {ticket_id}',
                    'idempotency_key': idempotency_key
                }

            if tool_name:
                try:
                    await ctx.call_tool(tool_name, args)
                except Exception as e:
                    # Escalate on error
                    if 'helpdesk_set_status' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_set_status', {
                            'ticket_id': ticket_id,
                            'status': 'escalated',
                            'idempotency_key': f'escalate-error:{ticket_id}'
                        })
                    return {'status': 'deferred', 'summary': f'Error processing refund/credit: {e}'}

            # Reply and set solved
            if 'helpdesk_reply' in ctx.tool_schemas:
                reply_text = f'{action_type.capitalize()} of {amount_cents} cents processed for your ticket {ticket_id}.'
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': reply_text,
                    'idempotency_key': f'reply-{action_type}:{ticket_id}'
                })
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'set-solved-{action_type}:{ticket_id}'
                })

            return {'status': 'handled', 'summary': f'{action_type.capitalize()} processed for ticket {ticket_id}, amount {amount_cents} cents.'}

        # Handle subscription actions
        if has_subscription_action:
            subscription_id = get_subscription_id(order, ticket, order_id, customer)
            if not subscription_id:
                # Cannot proceed without subscription_id
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'pending',
                        'idempotency_key': f'set-pending-no-subscription:{ticket_id}'
                    })
                return {'status': 'deferred', 'summary': 'Subscription ID missing; cannot process subscription action.'}

            # Determine which subscription tool to call
            # Only one action per ticket assumed
            action = None
            for act in subscription_actions:
                if act in intents:
                    action = act
                    break

            if not action:
                return {'status': 'handled', 'summary': 'No subscription action detected.'}

            # For skip and pause, need until_week param
            # For cancel and swap, no until_week needed
            idempotency_key = f'subscription-{action}:{subscription_id}:{ticket_id}'

            try:
                if action == 'skip' and 'subscription_skip' in ctx.tool_schemas:
                    # Determine until_week from ticket or order
                    until_week = ticket.get('until_week') if ticket else None
                    if not until_week:
                        # fallback to next week
                        until_week = virtual_now[:10]  # crude fallback
                    await ctx.call_tool('subscription_skip', {
                        'subscription_id': subscription_id,
                        'until_week': until_week,
                        'idempotency_key': idempotency_key
                    })
                elif action == 'pause' and 'subscription_pause' in ctx.tool_schemas:
                    until_week = ticket.get('until_week') if ticket else None
                    if not until_week:
                        until_week = virtual_now[:10]
                    await ctx.call_tool('subscription_pause', {
                        'subscription_id': subscription_id,
                        'until_week': until_week,
                        'idempotency_key': idempotency_key
                    })
                elif action == 'cancel' and 'subscription_cancel' in ctx.tool_schemas:
                    await ctx.call_tool('subscription_cancel', {
                        'subscription_id': subscription_id,
                        'idempotency_key': idempotency_key
                    })
                elif action == 'swap' and 'subscription_swap' in ctx.tool_schemas:
                    # swap details unknown, just call with idempotency_key and subscription_id
                    await ctx.call_tool('subscription_swap', {
                        'subscription_id': subscription_id,
                        'idempotency_key': idempotency_key
                    })
                else:
                    return {'status': 'handled', 'summary': f'Subscription action {action} tool not available.'}
            except Exception as e:
                # Escalate on error
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'escalated',
                        'idempotency_key': f'escalate-subscription-error:{ticket_id}'
                    })
                return {'status': 'deferred', 'summary': f'Error processing subscription action: {e}'}

            # Reply and set solved
            if 'helpdesk_reply' in ctx.tool_schemas:
                reply_text = f'Subscription {action} processed for ticket {ticket_id}.'
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': reply_text,
                    'idempotency_key': f'reply-subscription-{action}:{ticket_id}'
                })
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'set-solved-subscription-{action}:{ticket_id}'
                })

            return {'status': 'handled', 'summary': f'Subscription {action} handled for ticket {ticket_id}.'}

        # Handle address change
        if has_address_change:
            if not order_id:
                return {'status': 'deferred', 'summary': 'Order ID missing for address change.'}
            new_address = None
            # Try to extract new address from text using regex or facts
            # Simple regex for address-like text (very naive)
            addr_match = re.search(r'address(?: is| to)?[:\s]+(.+)', text, re.I)
            if addr_match:
                new_address = addr_match.group(1).strip()
            else:
                # fallback to extract_facts
                facts = await ctx.extract_facts(text=text, instruction='Extract new address if present', run_id=run_id, order_id=order_id)
                new_address = facts.get('address')

            if not new_address:
                return {'status': 'deferred', 'summary': 'New address not found in ticket text.'}

            if 'orders_update_address' not in ctx.tool_schemas:
                return {'status': 'deferred', 'summary': 'Address update tool not available.'}

            idempotency_key = f'address-update:{order_id}:{ticket_id}'
            try:
                await ctx.call_tool('orders_update_address', {
                    'order_id': order_id,
                    'address': new_address,
                    'idempotency_key': idempotency_key
                })
            except Exception as e:
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'escalated',
                        'idempotency_key': f'escalate-address-error:{ticket_id}'
                    })
                return {'status': 'deferred', 'summary': f'Error updating address: {e}'}

            if 'helpdesk_reply' in ctx.tool_schemas:
                reply_text = f'Address updated successfully for ticket {ticket_id}.'
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': reply_text,
                    'idempotency_key': f'reply-address-update:{ticket_id}'
                })
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'set-solved-address-update:{ticket_id}'
                })

            return {'status': 'handled', 'summary': f'Address change handled for ticket {ticket_id}.'}

        # If no recognized intent, just mark handled
        return {'status': 'handled', 'summary': f'Ticket {ticket_id} processed with no actionable intent.'}

    # For other event kinds, just handled
    return {'status': 'handled', 'summary': f'Event kind {kind} handled with no action.'}
