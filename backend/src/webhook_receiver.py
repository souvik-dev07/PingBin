import json
import base64
import logging
from datetime import datetime, timezone
from urllib.parse import parse_qs
from config import settings

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Instantiate SQS client at module level using session
try:
    session = settings.get_boto3_session()
    sqs_client = session.client("sqs", region_name=settings.AWS_REGION or "ap-south-1")
except Exception as e:
    logger.warning(f"Failed to initialize SQS client: {e}")
    sqs_client = None


def _validate_twilio_signature(event: dict, raw_body: str) -> bool:
    """Validate Twilio X-Twilio-Signature header in production when TWILIO_AUTH_TOKEN is configured."""
    if not settings.TWILIO_AUTH_TOKEN or settings.ENV.strip().lower() != "production":
        return True

    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    signature = headers.get("x-twilio-signature", "")
    if not signature:
        logger.warning("Missing X-Twilio-Signature header on webhook request")
        return False

    try:
        from twilio.request_validator import RequestValidator

        host = headers.get("host", "")
        proto = headers.get("x-forwarded-proto", "https")
        http_ctx = (event.get("requestContext") or {}).get("http") or {}
        path = http_ctx.get("path") or event.get("rawPath") or event.get("path") or "/webhook"
        raw_qs = event.get("rawQueryString") or ""
        url = f"{proto}://{host}{path}" if host else ""
        if url and raw_qs:
            url = f"{url}?{raw_qs}"
        if not url:
            logger.warning("Cannot reconstruct request URL for Twilio signature validation")
            return False

        parsed = parse_qs(raw_body, keep_blank_values=True) if isinstance(raw_body, str) else {}
        params = {k: v[0] if isinstance(v, list) and v else v for k, v in parsed.items()}

        validator = RequestValidator(settings.TWILIO_AUTH_TOKEN)
        return validator.validate(url, params, signature)
    except Exception as e:
        logger.error(f"Twilio signature validation error: {e}")
        return False


def lambda_handler(event: dict, context: dict | None = None) -> dict:
    """Lambda 1: Fast webhook receiver for Twilio WhatsApp webhooks (<500ms).

    Parses URL-encoded body, normalizes payload, pushes to AWS SQS, and returns 200 OK.
    """
    try:
        body = event.get("body", "")
        # Decode base64 if encoded by AWS API Gateway
        if event.get("isBase64Encoded") and isinstance(body, str):
            try:
                body = base64.b64decode(body).decode("utf-8")
            except Exception as b64_err:
                logger.warning(f"Failed to decode base64 body: {b64_err}")

        if isinstance(body, str) and not _validate_twilio_signature(event, body):
            logger.warning("Rejected webhook request with invalid Twilio signature")
            return {
                "statusCode": 403,
                "headers": {"Content-Type": "text/plain"},
                "body": "Forbidden: invalid Twilio signature",
            }

        if isinstance(body, str):
            parsed = parse_qs(body)
        elif isinstance(body, dict):
            parsed = body
        else:
            parsed = {}

        sender_raw = parsed.get("From", [""])[0] if isinstance(parsed.get("From"), list) else parsed.get("From", "")
        sender = sender_raw.replace("whatsapp:", "").strip()

        media_url = parsed.get("MediaUrl0", [None])[0] if isinstance(parsed.get("MediaUrl0"), list) else parsed.get("MediaUrl0")
        latitude = parsed.get("Latitude", [None])[0] if isinstance(parsed.get("Latitude"), list) else parsed.get("Latitude")
        longitude = parsed.get("Longitude", [None])[0] if isinstance(parsed.get("Longitude"), list) else parsed.get("Longitude")
        body_text = parsed.get("Body", [""])[0] if isinstance(parsed.get("Body"), list) else parsed.get("Body", "")

        if media_url:
            msg_type = "photo"
        elif latitude and longitude:
            msg_type = "location"
        else:
            msg_type = "text"

        message = {
            "sender_phone": sender,
            "message_type": msg_type,
            "media_url": media_url,
            "latitude": float(latitude) if latitude else None,
            "longitude": float(longitude) if longitude else None,
            "body_text": body_text.strip() if body_text else "",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        if sqs_client and settings.SQS_QUEUE_URL:
            sqs_client.send_message(
                QueueUrl=settings.SQS_QUEUE_URL,
                MessageBody=json.dumps(message),
            )
            logger.info(f"Queued {msg_type} message from {sender} to SQS")
        else:
            logger.warning(f"SQS queue not configured; message logged: {message}")

    except Exception as e:
        logger.error(f"Error in webhook_receiver: {e}")

    # ALWAYS return 200 OK to Twilio within <500ms
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "text/xml"},
        "body": "<Response></Response>",
    }
