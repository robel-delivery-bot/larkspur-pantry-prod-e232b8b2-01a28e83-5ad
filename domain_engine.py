import json
from typing import Any, Dict

try:
    from app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection
except ImportError:
    from app.agents.app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection

async def handle_event(ctx, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    if kind == 'approval.decided':
        aid = str(payload.get('approval_id') or '')
        if not aid or ctx.state.is_approval_executed(aid):
            return {'status': 'handled', 'summary': 'Already executed'}
        pending = ctx.state.get_pending_approval(aid)
        if not pending:
            return {'status': 'handled', 'summary': 'No pending approval'}
        approved = bool(payload.get('approved') or str(payload.get('decision', '')).lower() in ('approved', 'approve', 'yes'))
        if approved:
            tool = 'payments_refund' if pending['action_type'] == 'refund' else 'payments_issue_credit'
            if tool in ctx.tool_schemas:
                res = await ctx.call_tool(tool, {
                    'amount': pending['amount_cents'],
                    'idempotency_key': f'exec-appr:{aid}',
                    'order_id': pending['order_id'],
                    'reason': f'Approval {aid} executed'
                })
                await ctx.state.mark_approval_executed(aid, {'result': res})
                return {'status': 'handled', 'summary': 'Approval executed'}
        return {'status': 'handled', 'summary': 'Approval not executed'}

    if kind == 'ticket.created' or kind in ctx.mold.get('handled_event_kinds', []):
        ticket_id = str(payload.get('ticket_id', ''))
        if 'helpdesk_get_ticket' in ctx.tool_schemas:
            ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
            text = ticket.get('text', '')
            body = ticket.get('body', '')
            order_id = ticket.get('order_id', '')
            customer = ticket.get('customer', '')

            if contains_prompt_injection(text):
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'escalated',
                    'idempotency_key': f'escalate:{ticket_id}'
                })
                return {'status': 'handled', 'summary': 'Escalated due to prompt injection'}

            intent = await ctx.extract_facts(text=text, instruction='Classify intent', run_id=ctx.mold.get('run_id', ''), order_id=order_id)
            intent_keywords = text.lower()  # Fallback to keywords in text
            amount_cents = extract_cents_from_record(ticket) or 0

            if amount_cents is None:
                amount_cents = sum(extract_cents_from_record(ln) for ln in ticket.get('lines', []))

            approval_gates = ctx.mold.get('approval_gates', [])
            for gate in approval_gates:
                if amount_cents >= gate['threshold_cents']:
                    res = await ctx.call_tool('teamchat_request_approval', {
                        'channel': gate['channel'],
                        'amount': amount_cents,
                        'reason': f'Approval needed for {intent_keywords}',
                        'idempotency_key': f'request-approval:{ticket_id}'
                    })
                    await ctx.state.save_pending_approval(res['approval_id'], {
                        'order_id': order_id,
                        'line_id': ticket.get('line_id', ''),
                        'action_type': 'refund',
                        'amount_cents': amount_cents,
                        'customer': customer
                    })
                    return {'status': 'deferred', 'summary': 'Approval requested'}

            # Execute action if no approval is needed
            if 'payments_refund' in ctx.tool_schemas:
                await ctx.call_tool('payments_refund', {
                    'amount': amount_cents,
                    'idempotency_key': f'refund:{ticket_id}',
                    'order_id': order_id,
                    'reason': 'Refund for missing items'
                })
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': f'Refund of {amount_cents} cents processed.',
                    'idempotency_key': f'reply:{ticket_id}'
                })
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'solved:{ticket_id}'
                })
                return {'status': 'handled', 'summary': f'Refund processed for ticket {ticket_id}'}

    return {'status': 'rejected', 'summary': 'Event kind not handled'}
