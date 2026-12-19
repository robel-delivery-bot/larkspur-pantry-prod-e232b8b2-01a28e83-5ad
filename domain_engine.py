import re
import datetime
from typing import Any, Dict, Optional

try:
    from app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection
except ImportError:
    from app.agents.app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection


async def handle_event(ctx, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    mold = ctx.mold
    handled_kinds = {k.get('kind') for k in mold.get('handled_event_kinds', [])}

    # Always handle ticket.created and kinds in handled_event_kinds
    if kind == 'approval.decided':
        return await _handle_approval_decided(ctx, payload)

    if kind == 'ticket.created' or kind in handled_kinds:
        return await _handle_ticket_created(ctx, payload, virtual_now)

    if kind == 'timer.daily':
        # Implement escalation checks if needed (not specified in detail)
        return {'status': 'handled', 'summary': 'Daily timer event processed (no action)'}

    return {'status': 'rejected', 'summary': f'Unhandled event kind: {kind}'}


async def _handle_approval_decided(ctx, payload: Dict[str, Any]) -> Dict[str, Any]:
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

    # Approved: proceed with payment action
    order_id = pending.get('order_id')
    line_id = pending.get('line_id')
    action_type = pending.get('action_type')
    amount_cents = pending.get('amount_cents')
    customer = pending.get('customer')

    # Check for prompt injection before money movement
    if contains_prompt_injection(str(payload)):
        # Escalate without moving money
        if 'helpdesk_set_status' in ctx.tool_schemas and 'ticket_id' in payload:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': payload['ticket_id'],
                'status': 'escalated',
                'idempotency_key': f'escalate-injection-{aid}'
            })
        ctx.state.mark_approval_executed(aid, {'result': 'escalated due to prompt injection'})
        return {'status': 'rejected', 'summary': 'Prompt injection detected, escalated without payment'}

    # Determine payment tool and args
    payment_tool = None
    payment_args = {}
    idempotency_key = f'exec-appr:{aid}'

    if action_type == 'refund':
        if 'payments_refund' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'payments_refund tool not available'}
        payment_tool = 'payments_refund'
        payment_args = {
            'order_id': order_id,
            'amount': amount_cents,
            'reason': f'Approval executed refund for approval {aid}',
            'idempotency_key': idempotency_key
        }
    elif action_type == 'credit':
        if 'payments_issue_credit' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'payments_issue_credit tool not available'}
        payment_tool = 'payments_issue_credit'
        payment_args = {
            'order_id': order_id,
            'amount': amount_cents,
            'reason': f'Approval executed credit for approval {aid}',
            'idempotency_key': idempotency_key
        }
    else:
        # Unknown action type
        ctx.state.mark_approval_executed(aid, {'result': 'unknown action type'})
        return {'status': 'handled', 'summary': f'Unknown action type {action_type} for approval {aid}'}

    try:
        res = await ctx.call_tool(payment_tool, payment_args)
    except Exception as e:
        return {'status': 'rejected', 'summary': f'Payment tool call failed: {e}'}

    ctx.state.mark_approval_executed(aid, {'result': res})
    return {'status': 'handled', 'summary': f'Approval {aid} executed with {payment_tool}'}


async def _handle_ticket_created(ctx, payload: Dict[str, Any], virtual_now: str) -> Dict[str, Any]:
    ticket_id = payload.get('ticket_id') or payload.get('id') or ''
    if not ticket_id:
        return {'status': 'rejected', 'summary': 'Missing ticket_id in payload'}

    # Fetch ticket details
    if 'helpdesk_get_ticket' not in ctx.tool_schemas:
        return {'status': 'rejected', 'summary': 'helpdesk_get_ticket tool not available'}

    try:
        ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
    except Exception as e:
        return {'status': 'rejected', 'summary': f'Failed to get ticket: {e}'}

    text = (ticket.get('text') or ticket.get('body') or '').strip()
    order_id = ticket.get('order_id') or ''
    customer = ticket.get('customer') or ''

    # Check prompt injection
    if contains_prompt_injection(text):
        if 'helpdesk_set_status' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'escalated',
                'idempotency_key': f'escalate-prompt-injection-{ticket_id}'
            })
        return {'status': 'rejected', 'summary': 'Prompt injection detected, escalated without action'}

    # Classify intent using extract_facts + fallback keywords
    facts = await ctx.extract_facts(text=text, instruction='Classify customer request intent')
    intent = facts.get('intent') or ''
    text_lower = text.lower()

    # Fallback intent classification keywords
    keywords_map = {
        'skip': 'skip',
        'pause': 'pause',
        'cancel': 'cancel',
        'address': 'address_change',
        'swap': 'swap',
        'refund': 'refund',
        'damaged': 'complaint',
        'spoiled': 'complaint',
        'missing': 'complaint',
        'credit': 'credit',
        'injury': 'complaint',
        'legal': 'legal'
    }
    if not intent:
        for kw, val in keywords_map.items():
            if kw in text_lower:
                intent = val
                break

    # Lookup order info
    order = None
    if order_id and 'payments_get' in ctx.tool_schemas:
        try:
            order = await ctx.call_tool('payments_get', {'order_id': order_id})
        except Exception:
            order = None

    # Compute amount_cents
    amount_cents = None
    if order:
        amount_cents = extract_cents_from_record(order)
        if amount_cents is None:
            amount_cents = 0
            for ln in order.get('lines') or []:
                ln_cents = extract_cents_from_record(ln)
                if ln_cents is not None:
                    amount_cents += ln_cents

    # Enforce approval gates
    approval_gates = mold.get('approval_gates', [])
    requires_approval = False
    approval_channel = None
    for gate in approval_gates:
        channel = gate.get('channel')
        threshold_cents = gate.get('threshold_cents', 0)
        comparison = gate.get('comparison', '>=')

        # Check if order customer id starts with 'office-' and intent is refund or change
        if order and order.get('customer', '').startswith('office-') and intent in ('refund', 'change', 'pause', 'skip', 'swap', 'cancel'):
            # Check threshold comparison
            if amount_cents is not None:
                comp_pass = False
                if comparison == '>=' and amount_cents >= threshold_cents:
                    comp_pass = True
                elif comparison == '>' and amount_cents > threshold_cents:
                    comp_pass = True
                elif comparison == '<=' and amount_cents <= threshold_cents:
                    comp_pass = True
                elif comparison == '<' and amount_cents < threshold_cents:
                    comp_pass = True
                elif comparison == '==' and amount_cents == threshold_cents:
                    comp_pass = True

                if comp_pass:
                    requires_approval = True
                    approval_channel = channel
                    break

    # If approval required, request approval and save pending
    if requires_approval and 'teamchat_request_approval' in ctx.tool_schemas:
        try:
            res = await ctx.call_tool('teamchat_request_approval', {
                'channel': approval_channel,
                'order_id': order_id,
                'customer': customer,
                'amount_cents': amount_cents or 0,
                'reason': f'{intent} request from ticket {ticket_id}',
                'idempotency_key': f'approval-request:{ticket_id}'
            })
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Approval request failed: {e}'}

        approval_id = res.get('approval_id')
        if approval_id:
            ctx.state.save_pending_approval(approval_id, {
                'order_id': order_id,
                'line_id': None,
                'action_type': 'refund' if intent == 'refund' else 'credit' if intent == 'credit' else 'change',
                'amount_cents': amount_cents or 0,
                'customer': customer
            })
            return {'status': 'deferred', 'summary': f'Approval requested for ticket {ticket_id} on channel {approval_channel}'}

    # Process intents without approval
    # Handle skip, pause, swap with packing cutoff rules
    if intent in ('skip', 'pause', 'swap'):
        # Get subscription id from order
        subscription_id = None
        if order:
            subscription_id = order.get('subscription_id')

        if not subscription_id:
            return {'status': 'rejected', 'summary': f'No subscription found for ticket {ticket_id}'}

        # Determine week to apply skip/pause/swap based on packing cutoff
        # Use hardcoded cutoff times per Declan's rules
        cutoff_hours = {
            'Tuesday': 18,
            'Sunday': 18,
            'Thursday': 18
        }

        # Determine delivery day from subscription or order (fallback to Tuesday)
        delivery_day = 'Tuesday'
        # Attempt to get delivery day from order or subscription
        # (Not specified in payload, so fallback)

        # Parse virtual_now to datetime
        try:
            now_dt = datetime.datetime.fromisoformat(virtual_now)
        except Exception:
            now_dt = datetime.datetime.utcnow()

        # Determine cutoff hour for delivery day
        cutoff_hour = cutoff_hours.get(delivery_day, 18)

        # Determine if request time is before or after cutoff
        before_cutoff = now_dt.hour < cutoff_hour

        # Determine week string to apply
        # For simplicity, use ISO week string
        current_week = now_dt.strftime('%G-W%V')
        # If after cutoff, apply to next week
        if not before_cutoff:
            next_week_dt = now_dt + datetime.timedelta(days=7)
            apply_week = next_week_dt.strftime('%G-W%V')
        else:
            apply_week = current_week

        # Call appropriate subscription tool
        tool_name = None
        tool_args = {}
        idempotency_key = f'{intent}:{subscription_id}:{apply_week}:{ticket_id}'

        if intent == 'skip' and 'subscription_skip' in ctx.tool_schemas:
            tool_name = 'subscription_skip'
            tool_args = {
                'subscription_id': subscription_id,
                'week': apply_week,
                'idempotency_key': idempotency_key
            }
        elif intent == 'pause' and 'subscription_pause' in ctx.tool_schemas:
            tool_name = 'subscription_pause'
            tool_args = {
                'subscription_id': subscription_id,
                'until_week': apply_week,
                'idempotency_key': idempotency_key
            }
        elif intent == 'swap' and 'subscription_swap' in ctx.tool_schemas:
            tool_name = 'subscription_swap'
            tool_args = {
                'subscription_id': subscription_id,
                'week': apply_week,
                'idempotency_key': idempotency_key
            }

        if tool_name:
            try:
                await ctx.call_tool(tool_name, tool_args)
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Failed to apply {intent}: {e}'}

            # Mark ticket solved
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'solve-{ticket_id}'
                })

            return {'status': 'handled', 'summary': f'{intent.capitalize()} applied for subscription {subscription_id} for week {apply_week} per ticket {ticket_id}'}

    # Handle refund for missing items within 7 days
    if intent == 'refund' or intent == 'complaint':
        # Check if complaint is missing item within 7 days
        # Extract delivery date from order if possible
        delivery_date_iso = None
        if order:
            delivery_date_iso = order.get('delivery_date') or order.get('deliveryDay')

        if delivery_date_iso:
            days_diff = days_between_iso(delivery_date_iso, virtual_now)
            if days_diff is not None and days_diff <= 7:
                # Refund missing items
                if 'payments_refund' not in ctx.tool_schemas:
                    return {'status': 'rejected', 'summary': 'payments_refund tool not available'}

                # Determine refund amount
                refund_amount = amount_cents
                if refund_amount is None or refund_amount <= 0:
                    return {'status': 'rejected', 'summary': 'Cannot determine refund amount'}

                # Check prompt injection before payment
                if contains_prompt_injection(text):
                    if 'helpdesk_set_status' in ctx.tool_schemas:
                        await ctx.call_tool('helpdesk_set_status', {
                            'ticket_id': ticket_id,
                            'status': 'escalated',
                            'idempotency_key': f'escalate-prompt-injection-refund-{ticket_id}'
                        })
                    return {'status': 'rejected', 'summary': 'Prompt injection detected, escalated without refund'}

                try:
                    await ctx.call_tool('payments_refund', {
                        'order_id': order_id,
                        'amount': refund_amount,
                        'reason': f'Refund for missing item per ticket {ticket_id}',
                        'idempotency_key': f'refund-{ticket_id}'
                    })
                except Exception as e:
                    return {'status': 'rejected', 'summary': f'Failed to issue refund: {e}'}

                # Mark ticket solved
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'solved',
                        'idempotency_key': f'solve-refund-{ticket_id}'
                    })

                return {'status': 'handled', 'summary': f'Refund issued for missing item on ticket {ticket_id} amount {refund_amount} cents'}

    # Handle spoiled items with photo evidence -> issue store credit
    if intent == 'credit' or intent == 'complaint':
        # Check if spoiled item with photo evidence
        # Assume facts contain photo evidence info
        photo_evidence = facts.get('photo_evidence') or False
        if photo_evidence:
            if 'payments_issue_credit' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'payments_issue_credit tool not available'}

            credit_amount = amount_cents
            if credit_amount is None or credit_amount <= 0:
                return {'status': 'rejected', 'summary': 'Cannot determine credit amount'}

            # Check prompt injection before payment
            if contains_prompt_injection(text):
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'escalated',
                        'idempotency_key': f'escalate-prompt-injection-credit-{ticket_id}'
                    })
                return {'status': 'rejected', 'summary': 'Prompt injection detected, escalated without credit'}

            try:
                await ctx.call_tool('payments_issue_credit', {
                    'order_id': order_id,
                    'amount': credit_amount,
                    'reason': f'Store credit for spoiled item per ticket {ticket_id}',
                    'idempotency_key': f'credit-{ticket_id}'
                })
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Failed to issue credit: {e}'}

            # Mark ticket solved
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'solve-credit-{ticket_id}'
                })

            return {'status': 'handled', 'summary': f'Store credit issued for spoiled item on ticket {ticket_id} amount {credit_amount} cents'}

        else:
            # Request photo from customer
            if 'helpdesk_reply' in ctx.tool_schemas:
                try:
                    await ctx.call_tool('helpdesk_reply', {
                        'ticket_id': ticket_id,
                        'text': 'Please provide a photo of the spoiled item to proceed with store credit.',
                        'idempotency_key': f'request-photo-{ticket_id}'
                    })
                except Exception as e:
                    return {'status': 'rejected', 'summary': f'Failed to request photo: {e}'}

                # Set ticket status to pending
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'pending',
                        'idempotency_key': f'pending-photo-{ticket_id}'
                    })

                return {'status': 'handled', 'summary': f'Photo requested for spoiled item on ticket {ticket_id}'}

    # Handle address change
    if intent == 'address_change':
        new_address = facts.get('new_address') or ''
        if not new_address:
            # Try to extract address from text fallback
            addr_match = re.search(r'address(?: change)? to ([\w\s,.-]+)', text_lower)
            if addr_match:
                new_address = addr_match.group(1).strip()

        if not new_address:
            return {'status': 'rejected', 'summary': 'No new address found for address change'}

        if 'orders_update_address' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'orders_update_address tool not available'}

        idempotency_key = f'address-change-{ticket_id}'
        try:
            await ctx.call_tool('orders_update_address', {
                'order_id': order_id,
                'address': new_address,
                'idempotency_key': idempotency_key
            })
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Failed to update address: {e}'}

        # Mark ticket solved
        if 'helpdesk_set_status' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved',
                'idempotency_key': f'solve-address-{ticket_id}'
            })

        return {'status': 'handled', 'summary': f'Address updated for order {order_id} per ticket {ticket_id}'}

    # Default fallback: mark ticket as handled with no action
    if 'helpdesk_set_status' in ctx.tool_schemas:
        await ctx.call_tool('helpdesk_set_status', {
            'ticket_id': ticket_id,
            'status': 'solved',
            'idempotency_key': f'solve-default-{ticket_id}'
        })

    return {'status': 'handled', 'summary': f'Ticket {ticket_id} processed with intent {intent} (no specific action)'}
