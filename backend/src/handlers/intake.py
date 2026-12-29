import base64
import logging
import uuid
from datetime import datetime, timezone
from config import settings
from handlers.dispatch import dispatch_workers
from handlers.media import inline_priority_score, upload_photo
from utils.bedrock import classify_image_base64, download_twilio_media
from utils.dynamo import (
    complete_intake_location_step,
    complete_intake_photo_step,
    create_awaiting_location_report,
    create_awaiting_photo_report,
    find_active_intake_by_phone,
    flag_report_classification_error,
    save_raw_pending_report,
    set_report_pending_admin_review,
    update_report_location,
)
from utils.twilio_outbound import send_whatsapp

logger = logging.getLogger(__name__)


def handle_photo(msg: dict) -> str:
    """Citizen photo intake (order-agnostic with configurable intake timeout)."""
    timestamp = msg.get("timestamp") or datetime.now(timezone.utc).isoformat()
    citizen_phone = msg.get("sender_phone", "")

    active_report, is_timed_out = find_active_intake_by_phone(
        citizen_phone, timeout_seconds=settings.INTAKE_TIMEOUT_SECONDS
    )
    if is_timed_out and citizen_phone:
        send_whatsapp(
            citizen_phone,
            "Your previous report timed out. Please send a photo and location again to start a new report.",
        )

    media_url = msg.get("media_url", "")
    image_bytes = b""
    if msg.get("image_base64"):
        try:
            image_bytes = base64.b64decode(msg["image_base64"])
        except Exception:
            pass
    elif media_url:
        image_bytes = download_twilio_media(media_url)

    image_b64 = base64.b64encode(image_bytes).decode("utf-8") if image_bytes else (msg.get("image_base64") or "")
    classification = classify_image_base64(image_b64)

    if not active_report:
        active_report, _ = find_active_intake_by_phone(
            citizen_phone, timeout_seconds=settings.INTAKE_TIMEOUT_SECONDS
        )

    # Scenario A: Location arrived first (status == 'awaiting_photo')
    if active_report and active_report.get("status") == "awaiting_photo":
        report_id = active_report["report_id"]
        photo_url = upload_photo(
            image_bytes, f"before/{report_id}.jpg", media_url or "https://pingbin-images/before.jpg"
        )

        if "_error" in classification or not classification.get("is_valid_report", False):
            logger.warning(f"Classification failed for report {report_id} — flagging needs_review")
            flag_report_classification_error(report_id, "classification_error")
            if citizen_phone:
                send_whatsapp(
                    citizen_phone,
                    "We received your image but couldn't classify the waste clearly. "
                    "Please resend a clearer photo of the waste or bin. Your report has been logged for review.",
                )
            return report_id

        confidence = int(classification.get("confidence", 85))
        suspicious_flag = bool(classification.get("suspicious_flag", False))
        if confidence < 25 or suspicious_flag:
            logger.info(
                f"Report {report_id} confidence={confidence}, suspicious={suspicious_flag} "
                "— routing to pending_admin_review"
            )
            set_report_pending_admin_review(
                report_id=report_id,
                photo_before_url=photo_url,
                classification=classification,
            )
            if citizen_phone:
                send_whatsapp(
                    citizen_phone,
                    "Thanks for reporting! We've received your report. It is currently being processed.",
                )
            return report_id

        priority_score = inline_priority_score(int(classification.get("fill_percent", 50)))
        updated_report = complete_intake_photo_step(
            report_id, photo_url, classification, priority_score=priority_score
        )
        logger.info(f"Order-agnostic: Both Photo & Location present for {report_id}, score={priority_score}. Dispatching...")

        loc = updated_report.get("location_before") or {}
        lat = float(loc.get("lat", 20.3533))
        lng = float(loc.get("lng", 85.8197))
        dispatch_workers(report_id, lat, lng, updated_report)
        return report_id

    # Scenario B: Fresh intake (Photo arrives first)
    report_id = str(uuid.uuid4())
    photo_url = upload_photo(
        image_bytes, f"before/{report_id}.jpg", media_url or "https://pingbin-images/before.jpg"
    )

    if "_error" in classification or not classification.get("is_valid_report", False):
        logger.warning(f"Classification failed for report {report_id} — flagging needs_review")
        save_raw_pending_report(report_id, citizen_phone, timestamp)
        flag_report_classification_error(report_id, "classification_error")
        if citizen_phone:
            send_whatsapp(
                citizen_phone,
                "We received your image but couldn't classify the waste clearly. "
                "Please resend a clearer photo of the waste or bin. Your report has been logged for review.",
            )
        return report_id

    confidence = int(classification.get("confidence", 85))
    suspicious_flag = bool(classification.get("suspicious_flag", False))

    create_awaiting_location_report(
        report_id=report_id,
        citizen_phone=citizen_phone,
        photo_before_url=photo_url,
        classification=classification,
        timestamp=timestamp,
    )
    logger.info(f"Order-agnostic: Saved photo-first report {report_id}, confidence={confidence}, suspicious={suspicious_flag}")

    if confidence < 25 or suspicious_flag:
        if citizen_phone:
            send_whatsapp(
                citizen_phone,
                "Thanks for reporting! We've received your report. It is currently being processed.",
            )
        return report_id

    if citizen_phone:
        send_whatsapp(
            citizen_phone,
            "Thanks for reporting! Please share your location in WhatsApp so we can dispatch workers.",
        )
    return report_id


def handle_location(msg: dict) -> None:
    """Citizen location share (order-agnostic with configurable intake timeout)."""
    sender_phone = msg.get("sender_phone", "")
    lat = msg.get("latitude")
    lng = msg.get("longitude")
    timestamp = msg.get("timestamp") or datetime.now(timezone.utc).isoformat()

    if lat is None or lng is None:
        return

    active_report, is_timed_out = find_active_intake_by_phone(
        sender_phone, timeout_seconds=settings.INTAKE_TIMEOUT_SECONDS
    )
    if is_timed_out and sender_phone:
        send_whatsapp(
            sender_phone,
            "Your previous report timed out. Please send a photo and location again to start a new report.",
        )

    # Scenario A: Photo was already provided
    if active_report and active_report.get("status") in ["awaiting_location", "pending_admin_review", "pending"]:
        report_id = active_report["report_id"]
        is_gated = (
            active_report.get("status") == "pending_admin_review"
            or int(active_report.get("confidence", 100)) < 25
            or active_report.get("suspicious_flag", False)
        )

        if is_gated:
            update_report_location(report_id, lat, lng)
            logger.info(f"Attached location to gated report {report_id} (pending_admin_review). Dispatch held.")
            return

        priority_score = inline_priority_score(int(active_report.get("fill_percent", 50)))
        updated_report = complete_intake_location_step(report_id, lat, lng, priority_score=priority_score)
        logger.info(f"Order-agnostic: Both Photo & Location present for {report_id}, score={priority_score}. Dispatching...")

        dispatch_workers(report_id, lat, lng, updated_report)
        return

    # Scenario B: Existing awaiting_photo report (location updated before photo)
    if active_report and active_report.get("status") == "awaiting_photo":
        report_id = active_report["report_id"]
        update_report_location(report_id, lat, lng)
        if sender_phone:
            send_whatsapp(
                sender_phone,
                "Location updated! Please send a clear photo of the waste or overflowing dustbin to complete your report.",
            )
        return

    # Scenario C: Fresh intake (Location arrives first)
    report_id = str(uuid.uuid4())
    create_awaiting_photo_report(
        report_id=report_id,
        citizen_phone=sender_phone,
        lat=lat,
        lng=lng,
        timestamp=timestamp,
    )
    logger.info(f"Order-agnostic: Created location-first report {report_id} (awaiting_photo)")

    if sender_phone:
        send_whatsapp(
            sender_phone,
            "Location received! Please send a clear photo of the waste or overflowing dustbin to complete your report.",
        )
