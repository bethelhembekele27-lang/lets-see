from listings.media import photo_payload
from listings.views import dict_rows, to_float


def _attr(code, column):
    return (f"(SELECT v.{column} FROM property_attribute_values v "
            f"JOIN attribute_definitions a ON a.id = v.attribute_id "
            f"WHERE v.property_id = p.id AND a.code = '{code}') AS {code}")


CARD_SELECT = f"""
SELECT l.id, l.title, l.listing_type::text AS listing_type, l.status::text AS status,
       (l.status = 'active' AND (l.expires_at IS NULL OR l.expires_at > now())) AS is_live,
       l.published_at,
       pr.amount, pr.currency, pr.period::text AS period, pr.is_negotiable,
       pt.code AS property_type_code, pt.label AS property_type_label,
       p.availability_status::text AS availability,
       ci.name AS city, sc.name AS sub_city, ne.name AS neighborhood,
       {_attr('bedrooms', 'value_int')},
       {_attr('bathrooms', 'value_int')},
       {_attr('floor_area_m2', 'value_dec')},
       {_attr('land_size_m2', 'value_dec')},
       (SELECT m.storage_key FROM media_assets m
         WHERE m.property_id = p.id AND m.is_primary AND m.deleted_at IS NULL) AS cover_key,
       l.responsible_user_id, pf.display_name AS poster_name, ppt.code AS poster_type
FROM listings l
JOIN properties p ON p.id = l.property_id
JOIN property_types pt ON pt.id = p.property_type_id
LEFT JOIN listing_prices pr ON pr.listing_id = l.id AND pr.effective_to IS NULL
LEFT JOIN property_locations pl ON pl.property_id = p.id
LEFT JOIN geo_areas ci ON ci.id = pl.city_id
LEFT JOIN geo_areas sc ON sc.id = pl.sub_city_id
LEFT JOIN geo_areas ne ON ne.id = pl.neighborhood_id
LEFT JOIN profiles pf ON pf.user_id = l.responsible_user_id
LEFT JOIN poster_profiles pp ON pp.user_id = l.responsible_user_id
LEFT JOIN poster_types ppt ON ppt.id = pp.poster_type_id
"""


def shape(row):
    key = row["cover_key"]
    price = None
    if row["amount"] is not None:
        price = {"amount": str(row["amount"]), "currency": row["currency"],
                 "period": row["period"], "is_negotiable": row["is_negotiable"]}
    return {
        "id": row["id"],
        "title": row["title"],
        "listing_type": row["listing_type"],
        "status": row["status"],
        "is_live": row["is_live"],          # false = no longer available, show it greyed out
        "published_at": row["published_at"],
        "price": price,
        "property_type": {"code": row["property_type_code"],
                          "label": row["property_type_label"]},
        "availability": row["availability"],
        "location": {"city": row["city"], "sub_city": row["sub_city"],
                     "neighborhood": row["neighborhood"]},
        "bedrooms": row["bedrooms"],
        "bathrooms": row["bathrooms"],
        "floor_area_m2": to_float(row["floor_area_m2"]),
        "land_size_m2": to_float(row["land_size_m2"]),
        "cover": photo_payload({"id": None, "storage_key": key})["urls"] if key else None,
        "poster": {"user_id": row["responsible_user_id"],
                   "display_name": row["poster_name"], "poster_type": row["poster_type"]},
    }


def fetch_cards(cur, ids):
    """Listing cards for the given ids, in the same order. Deleted listings are skipped."""
    if not ids:
        return []
    marks = ", ".join(["%s::uuid"] * len(ids))
    cur.execute(CARD_SELECT + f" WHERE l.deleted_at IS NULL AND l.id IN ({marks})",
                [str(i) for i in ids])
    by_id = {str(r["id"]): shape(r) for r in dict_rows(cur)}
    return [by_id[str(i)] for i in ids if str(i) in by_id]