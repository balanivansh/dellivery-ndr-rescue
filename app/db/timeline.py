import json

_SUMMARIES = {
    "ndr_ingested": "NDR ingested",
    "conversation_started": "Conversation started",
    "customer_message": "Customer message received",
    "agent_reply": "Automated reply sent",
    "pincode_checked": "Pincode serviceability checked",
    "validation_failed": "Action validation failed",
    "no_promise": "Unauthorized offer declined",
    "redirect": "Conversation redirected to delivery",
    "close_politely": "Conversation closed politely",
    "reminder_sent": "Delivery reminder sent",
    "escalated_to_ops": "Escalated to the operations desk",
    "opt_out": "Customer opted out",
    "human_takeover_toggled": "Human takeover changed",
    "human_agent_reply": "Desk agent reply sent",
    "tms_write_succeeded": "TMS accepted the shipment update",
    "tms_write_failed": "TMS shipment update failed",
}


def record_event(conn, awb, conversation_id, kind, *, metadata=None, idempotency_key=None):
    """Timeline metadata is limited to internal codes, IDs, and counters."""
    conn.execute(
        """INSERT INTO timeline_events
           (awb, conversation_id, event_type, summary, metadata_json, idempotency_key)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (awb, conversation_id, kind, _SUMMARIES.get(kind, kind.replace("_", " ").capitalize()),
         json.dumps(metadata) if metadata is not None else None, idempotency_key),
    )
