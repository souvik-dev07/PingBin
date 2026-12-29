import json
import logging
from handlers.api import handle_api_gateway
from handlers.dispatch import dispatch_workers
from handlers.intake import handle_location, handle_photo
from handlers.media import decimal_serializer, inline_priority_score, upload_photo
from handlers.verification import handle_worker_arrival, handle_worker_finish, run_verification
from handlers.warehouse import process_warehouse_and_revenue
from utils.dynamo import (
    find_assigned_report_for_worker,
    find_in_progress_report_for_worker,
    get_active_reports,
)

logger = logging.getLogger()
logger.setLevel(logging.INFO)

__all__ = [
    "dispatch_workers",
    "handle_photo",
    "handle_location",
    "handle_worker_arrival",
    "handle_worker_finish",
    "run_verification",
    "process_warehouse_and_revenue",
    "route_sqs_message",
    "lambda_handler",
    "decimal_serializer",
    "inline_priority_score",
    "upload_photo",
    "get_active_reports",
]


def route_sqs_message(msg: dict) -> None:
    """Route normalized SQS message according to sender role and pipeline state."""
    sender_phone = msg.get("sender_phone", "")
    msg_type = msg.get("message_type")
    body_text = (msg.get("body_text") or "").strip().upper()

    in_progress_report = find_in_progress_report_for_worker(sender_phone)
    if in_progress_report and (
        msg_type in ["photo", "image", "location"] or msg.get("media_url") or msg.get("image_base64")
    ):
        handle_worker_finish(msg, in_progress_report)
        return

    assigned_report = find_assigned_report_for_worker(sender_phone)
    if assigned_report and (
        msg_type in ["photo", "image", "location"] or msg.get("media_url") or msg.get("image_base64")
    ):
        handle_worker_arrival(msg, assigned_report)
        return

    if msg_type in ["photo", "image"] or (msg.get("media_url") and not assigned_report and not in_progress_report):
        handle_photo(msg)
    elif msg_type == "location" or (msg.get("latitude") and not assigned_report and not in_progress_report):
        handle_location(msg)
    else:
        logger.info(f"Unhandled message from {sender_phone}: {body_text or msg_type}")


def lambda_handler(event: dict, context: dict | None = None) -> dict:
    """Lambda 2: SQS processor + API Gateway handler."""
    if "Records" in event and event["Records"] and event["Records"][0].get("eventSource") == "aws:sqs":
        for record in event["Records"]:
            try:
                message = json.loads(record.get("body", "{}"))
                route_sqs_message(message)
            except Exception as e:
                logger.error(f"Error processing SQS record: {e}")
        return {"status": "processed", "records_count": len(event["Records"])}

    if "message_type" in event or "sender_phone" in event:
        route_sqs_message(event)
        return {"status": "processed", "direct": True}

    return handle_api_gateway(event, get_active_reports_fn=get_active_reports)
