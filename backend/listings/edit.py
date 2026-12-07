from decimal import InvalidOperation

from rest_framework import serializers

from .views import LEVEL_COLUMNS, convert_value, dict_rows


def apply_property_edits(cur, listing_id, d):
    """Changes the property details of a listing: name, fields, amenities, location."""
    cur.execute("""SELECT p.id, p.property_type_id, pt.code FROM listings l
                   JOIN properties p ON p.id = l.property_id
                   JOIN property_types pt ON pt.id = p.property_type_id
                   WHERE l.id = %s::uuid""", [str(listing_id)])
    property_id, type_id, type_code = cur.fetchone()
    property_id = str(property_id)

    if "property_name" in d:
        cur.execute("UPDATE properties SET name = %s WHERE id = %s::uuid",
                    [d["property_name"] or None, property_id])
    if "attributes" in d:
        edit_attributes(cur, property_id, type_id, type_code, d["attributes"])
    if "amenities" in d:
        edit_amenities(cur, property_id, type_id, type_code, d["amenities"])
    if "location" in d:
        edit_location(cur, property_id, d["location"])


def edit_attributes(cur, property_id, type_id, type_code, attrs):
    """Sets the fields you send. A value of null removes an optional field."""
    cur.execute("""SELECT a.id, a.code, a.data_type::text AS data_type, pta.is_required
                   FROM property_type_attributes pta
                   JOIN attribute_definitions a ON a.id = pta.attribute_id
                   WHERE pta.property_type_id = %s""", [type_id])
    allowed = {r["code"]: r for r in dict_rows(cur)}
    cur.execute("""SELECT o.attribute_id, o.code, o.id FROM attribute_options o
                   WHERE o.attribute_id IN (
                     SELECT attribute_id FROM property_type_attributes
                     WHERE property_type_id = %s)""", [type_id])
    options = {}
    for attr_id, code, option_id in cur.fetchall():
        options.setdefault(attr_id, {})[code] = option_id

    unknown = sorted(set(attrs) - set(allowed))
    if unknown:
        raise serializers.ValidationError(
            {"attributes": f"Not valid for {type_code}: {', '.join(unknown)}"})
    errors, writes = {}, []
    for code, raw in attrs.items():
        definition = allowed[code]
        if raw is None:
            if definition["is_required"]:
                errors[code] = "This field is required."
            else:
                writes.append((definition["id"], None, None))
            continue
        try:
            column, value = convert_value(definition, raw, options)
            writes.append((definition["id"], column, value))
        except (ValueError, TypeError, InvalidOperation):
            errors[code] = "Invalid value."
    if errors:
        raise serializers.ValidationError({"attributes": errors})
    for attr_id, column, value in writes:
        cur.execute("""DELETE FROM property_attribute_values
                       WHERE property_id = %s::uuid AND attribute_id = %s""",
                    [property_id, attr_id])
        if column:
            cur.execute(f"""INSERT INTO property_attribute_values(property_id, attribute_id, {column})
                            VALUES (%s::uuid, %s, %s)""", [property_id, attr_id, value])


def edit_amenities(cur, property_id, type_id, type_code, codes):
    """Replaces the whole amenity list with the one you send."""
    cur.execute("""SELECT am.code, am.id FROM property_type_amenities pa
                   JOIN amenities am ON am.id = pa.amenity_id
                   WHERE pa.property_type_id = %s AND am.is_active""", [type_id])
    amenity_ids = dict(cur.fetchall())
    wanted = sorted(set(codes))
    bad = [c for c in wanted if c not in amenity_ids]
    if bad:
        raise serializers.ValidationError(
            {"amenities": f"Not valid for {type_code}: {', '.join(bad)}"})
    cur.execute("DELETE FROM property_amenities WHERE property_id = %s::uuid", [property_id])
    for code in wanted:
        cur.execute("""INSERT INTO property_amenities(property_id, amenity_id)
                       VALUES (%s::uuid, %s)""", [property_id, amenity_ids[code]])


def edit_location(cur, property_id, loc):
    sets, params = [], []
    if "area_id" in loc:
        cur.execute("""
            WITH RECURSIVE chain AS (
              SELECT id, parent_id, level::text AS level FROM geo_areas
              WHERE id = %s AND is_active
              UNION ALL
              SELECT g.id, g.parent_id, g.level::text FROM geo_areas g
              JOIN chain c ON g.id = c.parent_id
            )
            SELECT level, id FROM chain""", [loc["area_id"]])
        levels = dict(cur.fetchall())
        if "country" not in levels:
            raise serializers.ValidationError({"location": "Unknown area."})
        for level, column in LEVEL_COLUMNS.items():       # levels below the new area become empty
            sets.append(f"{column} = %s")
            params.append(levels.get(level))
    if "address_line" in loc:
        sets.append("address_line = %s")
        params.append(loc["address_line"] or None)
    if "hide_address" in loc:
        sets.append("hide_address = %s")
        params.append(loc["hide_address"])
    if "latitude" in loc:
        lat = loc["latitude"]
        sets += ["latitude = %s", "longitude = %s",
                 "coordinate_precision = %s::coordinate_precision"]
        params += [lat, loc["longitude"],
                   (loc.get("coordinate_precision") or "approximate") if lat is not None
                   else "none"]
    if sets:
        cur.execute(f"UPDATE property_locations SET {', '.join(sets)} "
                    f"WHERE property_id = %s::uuid", params + [property_id])