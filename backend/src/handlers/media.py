import logging
import os
import sys
from decimal import Decimal
from config import settings
from utils.bedrock import detect_image_format

logger = logging.getLogger(__name__)

# Locate standalone modules directory whether running locally, in Docker, or Lambda
_POSSIBLE_MOD_DIRS = [
    os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../modules")),
    os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../../modules")),
    os.path.abspath(os.path.join(os.path.dirname(__file__), "../modules")),
    os.path.abspath("modules"),
]
for _md in _POSSIBLE_MOD_DIRS:
    if os.path.isdir(_md):
        for _sub in [
            "truth-verification-engine",
            "reward-engine",
            "recycling-categorizer",
            "safety-gate",
            "whatsapp-intake",
        ]:
            _sp = os.path.join(_md, _sub)
            if os.path.isdir(_sp) and _sp not in sys.path:
                sys.path.insert(0, _sp)

try:
    session = settings.get_boto3_session()
    s3_client = session.client("s3")
except Exception as e:
    logger.warning(f"Failed to initialize S3 client: {e}")
    s3_client = None


def upload_photo(image_bytes: bytes, s3_key: str, fallback_url: str) -> str:
    """Upload image bytes to S3 and return presigned URL or accessible media URL."""
    content_type = "image/jpeg"
    if image_bytes:
        fmt = detect_image_format(image_bytes)
        content_type = f"image/{fmt}"

    if s3_client and image_bytes:
        try:
            s3_client.put_object(
                Bucket=settings.S3_BUCKET_IMAGES,
                Key=s3_key,
                Body=image_bytes,
                ContentType=content_type,
            )
            return s3_client.generate_presigned_url(
                "get_object",
                Params={"Bucket": settings.S3_BUCKET_IMAGES, "Key": s3_key},
                ExpiresIn=604800,
            )
        except Exception as e:
            logger.error(f"S3 upload or presign failed for {s3_key}: {e}")

    if fallback_url and not fallback_url.startswith("https://pingbin-images/"):
        return fallback_url
    return f"http://localhost:8000/media/{s3_key}"


def inline_priority_score(fill_percent: int) -> float:
    """Fixed 40/20/15/15/10 inline scoring engine."""
    overflow_score = fill_percent * 0.40
    wait_score = 50 * 0.20
    crowd_score = 0 * 0.15
    sensitive_score = 0 * 0.15
    weather_score = 50 * 0.10
    return round(overflow_score + wait_score + crowd_score + sensitive_score + weather_score, 2)


def decimal_serializer(obj):
    """JSON serializer for Decimal types from DynamoDB."""
    if isinstance(obj, Decimal):
        return float(obj)
    raise TypeError(f"Type {type(obj)} not serializable")
