import logging
from config import settings
from utils.dynamo import assign_workers_to_report, get_free_workers
from utils.haversine import haversine
from utils.twilio_outbound import send_whatsapp

logger = logging.getLogger(__name__)


def dispatch_workers(report_id: str, rep_lat: float, rep_lng: float, report_data: dict) -> None:
    """Find nearest free workers within WORKER_SEARCH_RADIUS_KM, assign, and send WhatsApp dispatch."""
    needed_workers = int(report_data.get("estimated_workers_needed", 1))
    original_est_time = float(report_data.get("estimated_minutes_to_clean", 30))
    citizen_phone = report_data.get("citizen_phone", "")

    free_workers = get_free_workers()
    if not free_workers:
        logger.info(f"No free workers for report {report_id} — stays pending (unserviced).")
        if citizen_phone and citizen_phone != "ADMIN":
            send_whatsapp(
                citizen_phone,
                "Thanks for reporting. All workers are currently busy. "
                "Your report is queued and will be dispatched when a worker becomes free.",
            )
        return

    radius_m = settings.WORKER_SEARCH_RADIUS_KM * 1000

    def worker_dist(w: dict) -> float:
        loc = w.get("last_known_location", {})
        return haversine(rep_lat, rep_lng, float(loc.get("lat", rep_lat)), float(loc.get("lng", rep_lng)))

    nearby_workers = [w for w in free_workers if worker_dist(w) <= radius_m]
    if not nearby_workers:
        nearby_workers = sorted(free_workers, key=worker_dist)[:1]
        logger.info(f"No workers within radius for {report_id} — falling back to nearest worker")

    sorted_workers = sorted(nearby_workers, key=worker_dist)
    assigned_workers = sorted_workers[: min(needed_workers, len(sorted_workers))]
    assigned_count = len(assigned_workers)

    worker_ids = [w.get("worker_id", f"worker-{i}") for i, w in enumerate(assigned_workers)]
    worker_phones = [w.get("phone") or w.get("worker_phone") or "+919876543210" for w in assigned_workers]

    if assigned_count < needed_workers and assigned_count > 0:
        adjusted_estimated_minutes = original_est_time * (needed_workers / assigned_count)
    else:
        adjusted_estimated_minutes = original_est_time
    time_display = f"{adjusted_estimated_minutes:.0f}"

    assign_workers_to_report(
        report_id=report_id,
        worker_ids=worker_ids,
        worker_phones=worker_phones,
        assigned_count=assigned_count,
        original_estimated_minutes=original_est_time,
        adjusted_estimated_minutes=adjusted_estimated_minutes,
        recalculated_estimated_time=adjusted_estimated_minutes,
    )

    waste_type = report_data.get("waste_type", "general")
    fill_pct = report_data.get("fill_percent", 0)
    maps_url = f"https://maps.google.com/?q={rep_lat},{rep_lng}"

    for phone in worker_phones:
        send_whatsapp(
            phone,
            f"New assignment ({assigned_count} worker(s)): {waste_type} waste, {fill_pct}% full. "
            f"Estimated time: {time_display} min. Location: {maps_url}. "
            "Send a PHOTO + LOCATION when you arrive to confirm start.",
        )

    if citizen_phone and citizen_phone != "ADMIN":
        send_whatsapp(
            citizen_phone,
            f"Dispatched {assigned_count} worker(s) to your location. "
            f"Estimated cleanup: {time_display} min.",
        )
