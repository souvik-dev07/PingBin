import logging
from handlers import media as _media_init  # noqa: F401 - ensures modules sys.path
from utils.bedrock import download_twilio_media
from utils.dynamo import get_all_warehouses, update_report_warehouse_details
from utils.haversine import haversine

try:
    from categorizer import categorize_for_recycling
except ImportError:
    categorize_for_recycling = None

logger = logging.getLogger(__name__)

_BASE_PRICING_TABLE = {
    "plastic": 8.0,
    "metal": 15.0,
    "paper": 5.0,
    "glass": 4.0,
    "e_waste": 25.0,
    "organic": 2.0,
    "mixed": 3.0,
    "hazardous": 0.0,
}


def _match_category(cat: str, accepted: list[str]) -> bool:
    c_low = cat.lower()
    for a in accepted:
        a_low = a.lower()
        if c_low == a_low or c_low in a_low or a_low in c_low or ("hazard" in c_low and "hazard" in a_low):
            return True
    return False


def process_warehouse_and_revenue(
    report_id: str,
    report: dict,
    finish_photo_url: str | None,
    finish_location: dict | None,
) -> dict:
    """Run recycling material categorization, match nearest warehouse, and compute recycling revenue."""
    try:
        cat_result = None
        if finish_photo_url and categorize_for_recycling:
            try:
                img_bytes = download_twilio_media(finish_photo_url) if "http" in finish_photo_url else b""
                cat_result = categorize_for_recycling(img_bytes)
                logger.info(f"Recycling Categorizer Raw Result for {report_id}: {cat_result}")
            except Exception as e:
                logger.warning(f"Could not run recycling categorizer on photo: {e}")

        if not cat_result:
            fallback_type = report.get("waste_type", "mixed")
            cat_result = {
                "recycling_category": fallback_type,
                "purity_score": 85,
                "notes": "Classified from initial report waste stream.",
            }

        recycling_category = cat_result.get("recycling_category", "mixed").lower()
        purity_score = int(cat_result.get("purity_score", 85))

        warehouses = get_all_warehouses()
        matching_warehouses = [
            w for w in warehouses
            if _match_category(recycling_category, w.get("accepted_categories", []))
        ]

        rep_loc = finish_location or report.get("location_before") or {}
        rep_lat = float(rep_loc["lat"]) if "lat" in rep_loc else None
        rep_lng = float(rep_loc["lng"]) if "lng" in rep_loc else None

        chosen_wh = None
        if matching_warehouses and rep_lat is not None and rep_lng is not None:
            wh_distances = [
                (
                    w,
                    haversine(
                        rep_lat,
                        rep_lng,
                        float((w.get("location") or {}).get("lat", 0)),
                        float((w.get("location") or {}).get("lng", 0)),
                    ),
                )
                for w in matching_warehouses
            ]
            wh_distances.sort(key=lambda x: x[1])
            chosen_wh = wh_distances[0][0]
        elif matching_warehouses:
            chosen_wh = matching_warehouses[0]

        if chosen_wh:
            assigned_wid = chosen_wh.get("warehouse_id")
            assigned_wname = chosen_wh.get("name")
            wh_status = "pending_pickup"
        else:
            assigned_wid = None
            assigned_wname = "Special Handling Facility"
            wh_status = "special_handling_required"

        fill_pct = float(report.get("fill_percent", 50))
        estimated_weight_kg = round(fill_pct * 0.5, 1)
        base_price = _BASE_PRICING_TABLE.get(recycling_category, 3.0)
        estimated_revenue = round(estimated_weight_kg * base_price * (purity_score / 100.0), 2)

        update_report_warehouse_details(
            report_id=report_id,
            recycling_category=recycling_category,
            purity_score=purity_score,
            assigned_warehouse_id=assigned_wid,
            assigned_warehouse_name=assigned_wname,
            warehouse_status=wh_status,
            estimated_weight_kg=estimated_weight_kg,
            estimated_revenue=estimated_revenue,
        )
        logger.info(
            f"Warehouse assigned for report {report_id}: {assigned_wname} ({wh_status}) "
            f"category={recycling_category} purity={purity_score}% "
            f"weight={estimated_weight_kg}kg rev=₹{estimated_revenue}"
        )
        return {
            "recycling_category": recycling_category,
            "purity_score": purity_score,
            "assigned_warehouse_id": assigned_wid,
            "assigned_warehouse_name": assigned_wname,
            "warehouse_status": wh_status,
            "estimated_weight_kg": estimated_weight_kg,
            "estimated_revenue": estimated_revenue,
        }
    except Exception as e:
        logger.error(f"Failed to process warehouse for report {report_id}: {e}")
        return {}
