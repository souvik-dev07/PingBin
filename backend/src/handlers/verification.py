import base64
import logging
from datetime import datetime, timezone
from config import settings
from handlers.media import upload_photo
from handlers.warehouse import process_warehouse_and_revenue
from utils.bedrock import download_twilio_media
from utils.dynamo import (
    complete_and_verify_report,
    generate_and_save_coupon,
    get_citizen_reward_count,
    record_worker_arrival_step,
    record_worker_finish_step,
    set_report_worker_finished,
    set_report_worker_started,
)
from utils.haversine import haversine
from utils.twilio_outbound import send_whatsapp

logger = logging.getLogger(__name__)


def _extract_worker_photo(msg: dict, s3_key: str, default_url: str) -> str | None:
    image_b64 = msg.get("image_base64")
    media_url = msg.get("media_url")
    if image_b64:
        try:
            image_bytes = base64.b64decode(image_b64)
            return upload_photo(image_bytes, s3_key, default_url)
        except Exception:
            return None
    if media_url:
        image_bytes = download_twilio_media(media_url)
        return upload_photo(image_bytes, s3_key, media_url)
    return None


def handle_worker_arrival(msg: dict, report: dict) -> None:
    """Worker sends photo + location upon arrival (GPS <= 50m starts work timer)."""
    report_id = report["report_id"]
    worker_phone = msg.get("sender_phone", "")
    lat_w = msg.get("latitude")
    lng_w = msg.get("longitude")

    start_photo_url = _extract_worker_photo(
        msg, f"start/{report_id}.jpg", "https://pingbin-images/start.jpg"
    )
    start_loc = {"lat": lat_w, "lng": lng_w} if lat_w is not None and lng_w is not None else None

    updated_report = record_worker_arrival_step(
        report_id, start_photo_url=start_photo_url, start_location=start_loc
    )

    has_photo = bool(updated_report.get("start_photo_url") or updated_report.get("arrival_photo_received"))
    has_location = bool(updated_report.get("start_location") or updated_report.get("arrival_location_received"))

    if has_photo and not has_location:
        send_whatsapp(worker_phone, "📸 Arrival photo received! Please now share your GPS Location in WhatsApp to confirm arrival on site.")
        return
    if has_location and not has_photo:
        send_whatsapp(worker_phone, "📍 Arrival location received! Please send a PHOTO of the bin to confirm arrival on site.")
        return

    loc_before = updated_report.get("location_before", {})
    sloc = updated_report.get("start_location") or {}
    gps_ok = True
    if sloc and "lat" in sloc and loc_before and "lat" in loc_before:
        dist_m = haversine(float(loc_before["lat"]), float(loc_before["lng"]), float(sloc["lat"]), float(sloc["lng"]))
        gps_ok = dist_m <= 50.0

    if not gps_ok:
        logger.warning(f"Worker arrival GPS check failed for {report_id} (>50m).")
        send_whatsapp(worker_phone, "⚠️ You are more than 50m from the reported bin. Please move to the location before confirming start.")
        return

    now_iso = msg.get("timestamp") or datetime.now(timezone.utc).isoformat()
    set_report_worker_started(
        report_id=report_id,
        arrival_time=now_iso,
        start_photo_url=updated_report.get("start_photo_url"),
        start_location=sloc,
    )
    send_whatsapp(worker_phone, "✅ Arrival confirmed on site! Work timer started. When cleanup is complete, send the AFTER-cleanup photo and location pin.")
    logger.info(f"Worker {worker_phone} started report {report_id} at {now_iso}")


def handle_worker_finish(msg: dict, report: dict) -> None:
    """Worker sends after-photo + location, triggering two-gate verification."""
    report_id = report["report_id"]
    worker_phone = msg.get("sender_phone", "")
    lat_w = msg.get("latitude")
    lng_w = msg.get("longitude")

    finish_photo_url = _extract_worker_photo(
        msg, f"after/{report_id}.jpg", "https://pingbin-images/after.jpg"
    )
    finish_loc = {"lat": lat_w, "lng": lng_w} if lat_w is not None and lng_w is not None else None

    updated_report = record_worker_finish_step(
        report_id, finish_photo_url=finish_photo_url, finish_location=finish_loc
    )

    has_photo = bool(updated_report.get("finish_photo_url") or updated_report.get("finish_photo_received"))
    has_location = bool(updated_report.get("finish_location") or updated_report.get("finish_location_received"))

    if has_photo and not has_location:
        send_whatsapp(worker_phone, "📸 Cleanup photo received! Please now share your GPS Location to complete verification and claim rewards.")
        return
    if has_location and not has_photo:
        send_whatsapp(worker_phone, "📍 Cleanup location received! Please send the clean AFTER-photo of the bin to complete verification.")
        return

    finish_time = msg.get("timestamp") or datetime.now(timezone.utc).isoformat()
    set_report_worker_finished(
        report_id=report_id,
        finish_time=finish_time,
        finish_photo_url=updated_report.get("finish_photo_url"),
        finish_location=updated_report.get("finish_location"),
    )

    run_verification(
        report_id,
        updated_report,
        finish_time,
        updated_report.get("finish_photo_url"),
        updated_report.get("finish_location"),
        worker_phone,
    )


def run_verification(
    report_id: str,
    report: dict,
    finish_time: str,
    finish_photo_url: str | None,
    finish_location: dict | None,
    worker_phone: str,
) -> None:
    """Deterministic two-gate verification (Gate A <= 50m GPS, Gate B >= 50% duration)."""
    arrival_time_str = report.get("arrival_time") or report.get("start_time") or finish_time
    worker_phones = report.get("worker_phones") or (
        [report.get("worker_phone")] if report.get("worker_phone") else [worker_phone]
    )
    citizen_phone = report.get("citizen_phone", "")

    try:
        t_start = datetime.fromisoformat(arrival_time_str)
        t_finish = datetime.fromisoformat(finish_time)
        diff_sec = max((t_finish - t_start).total_seconds(), 0.1)
    except Exception:
        diff_sec = 10.0

    adjusted_est = float(report.get("adjusted_estimated_minutes") or report.get("estimated_minutes_to_clean") or 30.0)

    if getattr(settings, "TEST_MODE_SECONDS", False) or diff_sec < 300:
        unit = "s"
        actual_duration = round(diff_sec, 1)
        est_time_used = min(float(adjusted_est), 8.0)
        truth_score = min(100, round((actual_duration / max(est_time_used, 1.0)) * 100))
        logger.info(
            f"[Gate B Dev] actual={actual_duration}s, llm_est={adjusted_est}min → dev_est={est_time_used}s, truth={truth_score}%"
        )
    else:
        unit = "m"
        actual_duration = round(diff_sec / 60.0, 1)
        est_time_used = adjusted_est
        truth_score = min(100, round((actual_duration / max(est_time_used, 1.0)) * 100))

    arrival_loc = report.get("arrival_location") or report.get("start_location") or {}
    gate_a_pass = True
    gate_a_dist = 0.0
    if finish_location and arrival_loc and "lat" in arrival_loc:
        gate_a_dist = haversine(
            float(arrival_loc["lat"]), float(arrival_loc["lng"]),
            float(finish_location.get("lat", 0)), float(finish_location.get("lng", 0)),
        )
        gate_a_pass = gate_a_dist <= 50.0

    gate_b_pass = truth_score >= 50
    location_after = finish_location

    if gate_a_pass and gate_b_pass:
        rep_loc = report.get("location_before") or report.get("start_location") or finish_location or {}
        rep_lat = float(rep_loc["lat"]) if "lat" in rep_loc else None
        rep_lng = float(rep_loc["lng"]) if "lng" in rep_loc else None

        coupon = generate_and_save_coupon(report_id, citizen_phone, rep_lat, rep_lng)
        coupon_code = coupon["code"] if coupon else "CLEAN10"
        coupon_desc = coupon["offer_description"] if coupon else "10% off at local store"
        vendor_name = coupon["vendor_name"] if coupon else "Local Store"
        validation_info = coupon.get("validation_text", "Valid for 30 days") if coupon else "Valid for 30 days"
        coupon_id = coupon["coupon_id"] if coupon else None

        count = get_citizen_reward_count(citizen_phone) + 1
        if citizen_phone and citizen_phone != "ADMIN":
            send_whatsapp(
                citizen_phone,
                f"🎉 Cleaning completed! Here's your reward: *{coupon_code}* — "
                f"{coupon_desc} at {vendor_name}. Details: {validation_info}. "
                f"You've helped resolve {count} reports in your neighborhood!",
            )
        send_whatsapp(
            worker_phone,
            f"✅ Cleanup verified (Truth Score: {truth_score}%). Job marked resolved. Thank you!",
        )

        complete_and_verify_report(
            report_id=report_id,
            worker_phones=worker_phones,
            finish_time=finish_time,
            actual_duration=actual_duration,
            truth_percentage=truth_score,
            final_status="resolved",
            reward_coupon_code=coupon_code,
            reward_coupon_id=coupon_id,
            photo_after_url=finish_photo_url,
            location_after=location_after,
        )
        logger.info(f"Report {report_id} resolved. Truth={truth_score}% Coupon={coupon_code}")

        process_warehouse_and_revenue(report_id, report, finish_photo_url, location_after)
    else:
        review_reason_parts = []
        if not gate_a_pass:
            review_reason_parts.append(f"GPS distance {gate_a_dist:.0f}m > 50m limit")
        if not gate_b_pass:
            if unit == "s":
                review_reason_parts.append(
                    f"Truth score {truth_score}% < 50% (actual {actual_duration:.1f}s vs dev_cap {est_time_used:.1f}s [llm={adjusted_est:.0f}min])"
                )
            else:
                review_reason_parts.append(
                    f"Truth score {truth_score}% < 50% (actual {actual_duration:.1f}m vs est {est_time_used:.1f}m)"
                )
        review_reason = ";".join(review_reason_parts)

        logger.warning(f"Report {report_id} → needs_review: {review_reason}")
        send_whatsapp(worker_phone, "Cleanup logged and sent to supervisor audit review.")

        complete_and_verify_report(
            report_id=report_id,
            worker_phones=worker_phones,
            finish_time=finish_time,
            actual_duration=actual_duration,
            truth_percentage=truth_score,
            final_status="needs_review",
            review_reason=review_reason,
            photo_after_url=finish_photo_url,
            location_after=location_after,
        )
