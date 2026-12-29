import json
import logging
from datetime import datetime, timezone
from config import settings
from handlers.dispatch import dispatch_workers
from handlers.media import decimal_serializer, inline_priority_score
from utils.dynamo import (
    approve_report,
    assign_report_to_warehouse,
    create_vendor,
    create_warehouse,
    create_worker,
    get_all_coupons,
    get_all_vendors,
    get_all_warehouses,
    get_report_by_id,
    reject_report,
    workers_table,
)
from utils.twilio_outbound import send_whatsapp

logger = logging.getLogger(__name__)

_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    "Content-Type": "application/json",
}


def _ok(data) -> dict:
    return {"statusCode": 200, "headers": _CORS_HEADERS, "body": json.dumps(data, default=decimal_serializer)}


def _err(msg: str, code: int = 400) -> dict:
    return {"statusCode": code, "headers": _CORS_HEADERS, "body": json.dumps({"error": msg})}


def handle_api_gateway(event: dict, get_active_reports_fn) -> dict:
    """Handle API Gateway HTTP endpoints for the PingBin admin dashboard."""
    http_method = event.get("httpMethod") or (event.get("requestContext", {}).get("http", {}).get("method"))
    path = (
        event.get("path")
        or event.get("rawPath")
        or event.get("resource")
        or (event.get("requestContext", {}).get("http", {}).get("path"))
        or ""
    )
    path_params = event.get("pathParameters") or {}
    param_report_id = path_params.get("id") or path_params.get("report_id")

    if http_method == "OPTIONS":
        return {
            "statusCode": 200,
            "headers": {
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Amz-Date, X-Api-Key, X-Amz-Security-Token",
                "Access-Control-Max-Age": "86400",
            },
            "body": "",
        }

    if http_method == "GET" and path in ("/health", "/health/", "/"):
        return _ok({"status": "healthy", "service": "PingBin", "timestamp": datetime.now(timezone.utc).isoformat()})

    if http_method == "GET" and path in ("/reports", "/reports/"):
        return _ok(get_active_reports_fn())

    if http_method == "POST" and (path.endswith("/reject") or event.get("resource") == "/reports/{id}/reject"):
        parts = [p for p in path.strip("/").split("/") if p]
        report_id = param_report_id or (parts[1] if len(parts) >= 2 and parts[1] != "{id}" else None)
        if report_id:
            report = get_report_by_id(report_id)
            if reject_report(report_id):
                citizen_phone = report.get("citizen_phone") if report else None
                if citizen_phone and citizen_phone != "ADMIN":
                    send_whatsapp(
                        citizen_phone,
                        "Our admin team reviewed your report and determined it was not a valid waste complaint. "
                        "Please ensure accurate reporting to help us keep the city clean. Misuse of the reporting system may lead to blocked access.",
                    )
                return _ok({"status": "rejected", "report_id": report_id, "timestamp": datetime.now(timezone.utc).isoformat()})
        return _err("Invalid report id or reject failed", 400)

    if http_method == "POST" and (path.endswith("/approve") or event.get("resource") == "/reports/{id}/approve"):
        parts = [p for p in path.strip("/").split("/") if p]
        report_id = param_report_id or (parts[1] if len(parts) >= 2 and parts[1] != "{id}" else None)
        if report_id:
            report = get_report_by_id(report_id)
            if not report:
                return _err(f"Report {report_id} not found", 404)
            priority_score = inline_priority_score(int(report.get("fill_percent", 50)))
            approve_report(report_id, priority_score)
            rep_loc = report.get("location_before") or {}
            if rep_loc and "lat" in rep_loc and "lng" in rep_loc:
                dispatch_workers(report_id, float(rep_loc["lat"]), float(rep_loc["lng"]), report)
            elif report.get("citizen_phone") and report.get("citizen_phone") != "ADMIN":
                send_whatsapp(
                    report["citizen_phone"],
                    "Your report has been approved! Please share your location in WhatsApp so we can dispatch workers.",
                )
            return _ok({"status": "approved", "report_id": report_id, "priority_score": priority_score})
        return _err("Invalid report id", 400)

    if http_method == "GET" and path in ("/warehouses", "/warehouses/"):
        return _ok(get_all_warehouses())

    if http_method == "POST" and path in ("/warehouses", "/warehouses/"):
        try:
            body = json.loads(event.get("body") or "{}")
            name = body.get("name", "").strip()
            category = body.get("category", "mixed").strip()
            rate_per_kg = float(body.get("rate_per_kg", 8.0))
            capacity_kg = float(body.get("capacity_kg", 5000.0))
            address = body.get("address", "").strip()
            loc = body.get("location", {})
            lat = float(body.get("latitude") or loc.get("lat") or 20.3533)
            lng = float(body.get("longitude") or loc.get("lng") or 85.8197)
            accepted = body.get("accepted_categories", [category])
            if not name:
                return _err("Facility name is required", 400)
            item = create_warehouse(name, category, rate_per_kg, capacity_kg, address, lat, lng, accepted)
            return _ok({"status": "created", "warehouse": item})
        except Exception as e:
            logger.error(f"POST /warehouses error: {e}")
            return _err(str(e), 500)

    if http_method == "POST" and (path.endswith("/assign-warehouse") or "assign-warehouse" in path):
        parts = [p for p in path.strip("/").split("/") if p]
        report_id = param_report_id or (parts[1] if len(parts) >= 3 else None)
        if not report_id:
            return _err("Missing report_id", 400)
        try:
            body = json.loads(event.get("body") or "{}")
            warehouse_id = body.get("warehouse_id", "").strip()
            weight_kg = float(body.get("actual_weight_kg", 25.0))
            if not warehouse_id:
                return _err("warehouse_id is required", 400)
            res = assign_report_to_warehouse(report_id, warehouse_id, weight_kg)
            return _ok({"status": "assigned", "result": res})
        except Exception as e:
            logger.error(f"assign-warehouse error: {e}")
            return _err(str(e), 500)

    if http_method == "POST" and path.endswith("/prune-test-data"):
        if settings.ENV.strip().lower() == "production":
            return _err("Disabled in production", 403)
        try:
            from utils import dynamo as dynamo_mod

            prune_fn = getattr(dynamo_mod, "prune_test_reports", None)
            if not prune_fn:
                return _err("prune_test_reports is not implemented", 501)
            return _ok(prune_fn())
        except Exception as e:
            return _err(str(e), 500)

    if http_method == "GET" and path in ("/workers", "/workers/"):
        try:
            return _ok(workers_table.scan().get("Items", []))
        except Exception as e:
            logger.error(f"GET /workers error: {e}")
            return _err(str(e), 500)

    if http_method == "POST" and path in ("/workers", "/workers/"):
        try:
            body = json.loads(event.get("body") or "{}")
            fullname = (body.get("name") or body.get("fullname") or "").strip()
            phone = (body.get("phone") or "").strip()
            loc = body.get("last_known_location") or body.get("location") or {}
            latitude = float(body.get("latitude") or loc.get("lat") or 20.3533)
            longitude = float(body.get("longitude") or loc.get("lng") or 85.8197)
            photo_url = body.get("photo_url") or ""
            if not fullname or not phone:
                return _err("name and phone are required", 400)
            item = create_worker(fullname, phone, latitude, longitude, photo_url)
            return _ok({"status": "created", "worker": item})
        except ValueError as ve:
            logger.warning(f"POST /workers validation error: {ve}")
            return _err(str(ve), 400)
        except Exception as e:
            logger.error(f"POST /workers error: {e}")
            return _err(str(e), 500)

    if http_method == "POST" and path in ("/vendors", "/vendors/"):
        try:
            body = json.loads(event.get("body") or "{}")
            vendor_name = (body.get("vendor_name") or body.get("name") or "").strip()
            category = (body.get("category") or "General").strip()
            description = (body.get("description") or body.get("tagline") or "").strip()
            city = (body.get("city") or "").strip()
            area = (body.get("area") or body.get("neighborhood") or "").strip()
            loc = body.get("location") or {}
            lat_val = body.get("latitude") or loc.get("lat")
            lng_val = body.get("longitude") or loc.get("lng")
            lat = float(lat_val) if lat_val is not None and str(lat_val).strip() != "" else None
            lng = float(lng_val) if lng_val is not None and str(lng_val).strip() != "" else None
            coupon_templates = body.get("coupon_templates", [])
            if not vendor_name:
                return _err("vendor_name is required", 400)
            item = create_vendor(vendor_name, category, description, coupon_templates, lat, lng, city, area)
            return _ok({"status": "created", "vendor": item})
        except Exception as e:
            logger.error(f"POST /vendors error: {e}")
            return _err(str(e), 500)

    if http_method == "GET" and path in ("/vendors", "/vendors/"):
        return _ok(get_all_vendors())

    if http_method == "GET" and path in ("/coupons", "/coupons/"):
        return _ok(get_all_coupons())

    return _err("Not Found", 404)
