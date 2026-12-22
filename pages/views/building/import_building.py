import csv
import datetime
import difflib
import logging
import os
import re
import uuid as uuid_lib
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from accounts.models import CustomCity, CustomRegion
from pages.models.base import ALCBTCountryManager
from pages.models.building import (
    Building,
    BuildingBoQFile,
    BuildingCategory,
    BuildingSubcategory,
    CategorySubcategory,
    ClimateZone,
)
from pages.models.epd import EPD, EPDType, Unit
from pages.models.building import OperationalProduct
from pages.models.assembly import (
    Assembly, AssemblyCategory, AssemblyDimension, AssemblyMode,
    AssemblyCategoryTechnique, StructuralProduct,
)
from pages.models.building_operation import CoolingSystemChiller, CoolingSystemAirConditioner
from pages.models.building_operation.ventilation import VentilationType, VentilationCapacity
from pages.models.building_operation.lighting import (
    RoomType, LightingBulbType, EnergyEfficiencyLabelType, LightingSpaceType,
)
from pages.models.building_operation import HotWaterSystem, HotWaterSystemType, FuelType
from pages.forms.cooling_system_form import (
    CAPACITY_CONVERSION,
    normalize_capacity_unit,
    CoolingSystemAirConditionerForm,
    CoolingSystemChillerForm,
)
from pages.forms.ventilation_system_form import VentilationSystemForm
from pages.forms.lighting_system_form import LightingSystemForm
from pages.forms.lift_escalator_system_form import LiftEscalatorSystemForm
from pages.forms.hot_water_system_form import HotWaterSystemForm

logger = logging.getLogger(__name__)

# ALCBT-supported country codes (same as ALCBTCountryManager)
ALCBT_COUNTRY_CODES = {"ID", "TH", "VN", "KH", "IN"}

# Map Excel climate type display labels → canonical ClimateType names
# Keys are normalised display labels; values are the ClimateType.name values
CLIMATE_LABEL_MAP = {
    "hot-dry": "hot-dry",
    "hot dry": "hot-dry",
    "warm-humid": "warm-humid",
    "warm humid": "warm-humid",
    "composite": "composite",
    "temperate": "temperate",
    "cold": "cold",
    "tropical-wet": "tropical-wet",
    "tropical wet": "tropical-wet",
}


# Helpers

def _str(value):
    """Return stripped string or empty string for None/blank."""
    if value is None:
        return ""
    return str(value).strip()


def _bool_from_excel(value):
    """Convert Excel Yes/No (or True/False) to Python bool."""
    if isinstance(value, bool):
        return value
    return _str(value).lower() in ("yes", "true", "1")


def _get_allowed_countries():
    """Return queryset of ALCBT countries."""
    return ALCBTCountryManager.get_alcbt_countries()


def _resolve_country(name):
    """
    Look up a Country by name from the ALCBT-allowed set.
    Returns (country, error_string).
    """
    name = _str(name)
    if not name:
        return None, "Country is required."

    qs = _get_allowed_countries()
    country = qs.filter(name__iexact=name).first()
    if country:
        return country, None

    allowed_names = ", ".join(sorted(qs.values_list("name", flat=True)))
    return None, (
        f"Country '{name}' is not supported. "
        f"Supported countries are: {allowed_names}."
    )


# Confident fuzzy matching for imported free-text names (city/region).
# Source templates often carry small typos (e.g. "Pnomh Penh" for "Phnom Penh").
# We only auto-correct when the match is unambiguous and close enough; every
# substitution is logged so the import can be audited.
FUZZY_CUTOFF = 0.82


def _fuzzy_pick(name, candidates):
    """Return (best_match, score) from `candidates` (list of str) or (None, 0).

    Only returns a match when it is clearly the best one: the top score must be
    >= FUZZY_CUTOFF and strictly better than the runner-up (no ambiguity).
    """
    if not name or not candidates:
        return None, 0.0
    scored = sorted(
        ((difflib.SequenceMatcher(None, name.lower(), c.lower()).ratio(), c) for c in candidates),
        reverse=True,
    )
    top_score, top_name = scored[0]
    if top_score < FUZZY_CUTOFF:
        return None, top_score
    if len(scored) > 1 and abs(scored[1][0] - top_score) < 1e-9:
        return None, top_score  # tie -> ambiguous, do not guess
    return top_name, top_score


# Tokens that carry no distinguishing power in an EPD catalogue.
_EPD_STOPWORDS = {
    "the", "and", "of", "for", "with", "grade", "type", "class", "mm", "kg", "m2", "m3",
    "steel", "concrete", "cement", "board", "panel", "system", "average", "mix",
}


# Words that change WHAT A MATERIAL IS rather than merely describing it.
# If a catalogue name carries one of these and the imported name does not, the
# two are different products however well the strings overlap.
#
# This list exists because substring and similarity matching are both blind to
# the distinction. "Reinforced concrete" is a substring of "Glass reinforced
# concrete" and scores 0.94 against it, but glass-reinforced concrete is a thin
# cladding product with a completely different carbon factor from structural
# concrete. Likewise "AAC block" matched "AAC block mortar": the mortar that
# joins the blocks, not the blocks.
#
# Only words that change the product belong here. Words that merely elaborate
# it - "autoclaved", "aerated", "solid", "ready-mix" - must NOT be listed, or
# the correct, more descriptive EPD gets rejected.
_MATERIAL_CHANGING_WORDS = {
    "mortar", "adhesive", "glue", "grout", "plaster", "render", "screed",
    "paint", "coating", "primer", "sealant", "waterproofing",
    "pipe", "pipes", "shaft", "duct", "fitting", "fittings",
    "glass", "fibre", "fiber", "frp", "grc",
    "formwork", "shuttering", "scaffolding",
}


def _epd_tokens(text):
    """Lower-cased word set, with plurals folded onto the singular.

    Without the fold, "AAC block" shares no token with the catalogue's "AAC
    solid blocks" beyond the abbreviation, and the correct EPD scores below the
    confidence cutoff while a wrong one above it wins.
    """
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    out = set()
    for t in words:
        if len(t) <= 1:
            continue
        if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        out.add(t)
    return out


def _changes_material(query, candidate):
    """True when `candidate` names a different product from `query`.

    Compared on the raw text, not the token sets, so this stays independent of
    the stemming above.
    """
    q = set(re.findall(r"[a-z0-9]+", (query or "").lower()))
    c = set(re.findall(r"[a-z0-9]+", (candidate or "").lower()))
    return bool((c & _MATERIAL_CHANGING_WORDS) - q)


def _fuzzy_epd_pick(name, candidates):
    """Confidently match an EPD name against catalogue `candidates`.

    Requires a DISTINCTIVE shared token (one that is rare across the catalogue),
    reasonable coverage of the query's words, and a clear margin over the
    runner-up.

    Returns (best_name, score, reason). `reason` is None on a hit, otherwise
    why there was none: "ambiguous" when two candidates were too close to
    separate, "below_cutoff" when the best was too weak, "none" when nothing
    shared an informative word. The caller needs that distinction - an
    ambiguous result means the material IS here and we cannot tell which, which
    is not a reason to go looking in another country.
    """
    if not name or not candidates:
        return None, 0.0, "none"

    q_tokens = _epd_tokens(name)
    if not q_tokens:
        return None, 0.0, "none"

    # Document frequency of each token across the candidate set.
    freq = {}
    cand_tokens = []
    for c in candidates:
        ct = _epd_tokens(c)
        cand_tokens.append(ct)
        for t in ct:
            freq[t] = freq.get(t, 0) + 1
    rare_cap = max(2, int(len(candidates) * 0.05))  # "rare" = in <=5% of names

    scored = []
    for c, ct in zip(candidates, cand_tokens):
        shared = q_tokens & ct
        if not shared:
            continue
        if _changes_material(name, c):
            continue  # same words, different product - see _MATERIAL_CHANGING_WORDS
        informative = {
            t for t in shared
            if t not in _EPD_STOPWORDS and freq.get(t, 0) <= rare_cap
        }
        if not informative:
            continue  # only generic words in common -> not a confident match
        coverage = len(shared) / len(q_tokens)
        seq = difflib.SequenceMatcher(None, name.lower(), c.lower()).ratio()
        scored.append((0.45 * seq + 0.55 * coverage, c))

    if not scored:
        return None, 0.0, "none"
    scored.sort(reverse=True)
    top_score, top_name = scored[0]
    if top_score < 0.45:
        return None, top_score, "below_cutoff"
    if len(scored) > 1 and (top_score - scored[1][0]) < 0.05:
        return None, top_score, "ambiguous"  # too close to separate
    return top_name, top_score, None


def _resolve_region(name, country):
    """Look up CustomRegion by name within a country. Returns (region, error_string).

    Required, as on the web form (Region or State *). It used to be optional
    here only, so an imported building could have no region while one entered
    by hand could not, and the city was then matched across the whole country.
    """
    name = _str(name)
    if not name:
        return None, "Region or State is required."

    region = CustomRegion.objects.filter(
        name__iexact=name, country=country
    ).first()
    if region:
        return region, None

    # Fuzzy fallback — tolerate small typos in the source template.
    names = list(
        CustomRegion.objects.filter(country=country).values_list("name", flat=True)
    )
    best, score = _fuzzy_pick(name, names)
    if best:
        region = CustomRegion.objects.filter(name__iexact=best, country=country).first()
        if region:
            logger.warning(
                "Import fuzzy-matched region %r -> %r (score %.2f, country %s)",
                name, best, score, country.name,
            )
            return region, None

    return None, f"Region '{name}' was not found for country '{country.name}'."


def _resolve_city(name, country, region=None):
    """Look up CustomCity by name within a region (or country). Returns (city, error_string).

    Matched within the region when one is given, as the web form does (its
    city list follows the region). 54 city names occur twice in one ALCBT
    country, and a country-wide match took whichever came first.
    """
    name = _str(name)
    if not name:
        return None, "City is required."

    pool = CustomCity.objects.filter(country=country)
    if region is not None:
        pool = pool.filter(region=region)

    city = pool.filter(name__iexact=name).first()
    if city:
        return city, None

    # Fuzzy fallback — tolerate small typos in the source template
    # (e.g. "Pnomh Penh" -> "Phnom Penh").
    names = list(pool.values_list("name", flat=True))
    best, score = _fuzzy_pick(name, names)
    if best:
        city = pool.filter(name__iexact=best).first()
        if city:
            logger.warning(
                "Import fuzzy-matched city %r -> %r (score %.2f, country %s)",
                name, best, score, country.name,
            )
            return city, None

    where = f"region '{region.name}'" if region is not None else f"country '{country.name}'"
    return None, f"City '{name}' was not found in {where}."


def building_type_choices(country):
    """CategorySubcategory rows the web form offers for this country.

    Same rule as add_building_steps._get_building_categories_for_country: a
    country with its own building types (India has 26) gets only those;
    every other country gets the shared list (country is null).
    """
    qs = CategorySubcategory.objects.select_related("category", "subcategory")
    if country is not None and qs.filter(country=country).exists():
        return qs.filter(country=country)
    return qs.filter(country__isnull=True)


def _resolve_building_type(combined_name, subtype_name=None, country=None):
    """
    Find the CategorySubcategory for a building type and sub-type.

    The template has two columns, 'Building type' and 'Building sub-type', as
    the web form has two dropdowns. Files from the older template carry one
    combined column such as "Homes - middle income"; that is still split here.
    Only the combinations the web form offers for the building's country are
    accepted, so an Indian building cannot get a type India does not use.
    Returns (category_subcat, error_string).
    """
    combined_name = _str(combined_name)
    subtype_name = _str(subtype_name)
    if not combined_name:
        return None, "Building type is required."

    if subtype_name:
        parts = [combined_name, subtype_name]
    else:
        # Older template: one column. Split on a spaced dash first.
        for sep in [" – ", " — ", " - "]:
            if sep in combined_name:
                parts = combined_name.split(sep, 1)
                break
        else:
            parts = combined_name.split("-", 1)

    if len(parts) != 2:
        return None, "Building sub-type is required."

    cat_name = parts[0].strip()
    subcat_name = parts[1].strip()

    category = BuildingCategory.objects.filter(name__iexact=cat_name).first()
    if not category:
        return None, f"Building type '{cat_name}' was not found."

    subcategory = BuildingSubcategory.objects.filter(name__iexact=subcat_name).first()
    if not subcategory:
        # The template offers "Office - grade A office" while the database
        # stores the subcategory as "Grade A": the second half repeats the
        # category word. All three Office grades failed on this, so no office
        # building could be imported at all, while the other 39 types worked.
        #
        # The template is corrected too, but files saved from the old one - and
        # anyone who typed the wording it showed them - still carry the old
        # text, so the trailing repeat is tolerated here as well. Only the
        # category's own word is stripped, so nothing else is loosened.
        trimmed = re.sub(
            r"\s+" + re.escape(cat_name) + r"$", "", subcat_name, flags=re.IGNORECASE
        ).strip()
        if trimmed and trimmed.lower() != subcat_name.lower():
            subcategory = BuildingSubcategory.objects.filter(name__iexact=trimmed).first()
            if subcategory:
                subcat_name = subcategory.name
    if not subcategory:
        return None, f"Apartment type '{subcat_name}' was not found."

    allowed = building_type_choices(country) if country is not None else CategorySubcategory.objects.all()
    cat_subcat = allowed.filter(category=category, subcategory=subcategory).first()
    if not cat_subcat:
        where = f" for {country.name}" if country is not None else ""
        return None, (
            f"'{cat_name}' with sub-type '{subcat_name}' is not a building type "
            f"BEAT offers{where}. Pick both from the dropdowns in the template."
        )

    return cat_subcat, None


# The web form's two seismic lists (building-details.html): India uses the
# IS 1893 zones, the other ALCBT countries the PSHA risk levels that
# pages/geo_lookup.py also produces from coordinates.
SEISMIC_ZONES_INDIA = ["Zone II", "Zone III", "Zone IV", "Zone V"]
SEISMIC_ZONES_OTHER = ["Low", "Moderate", "High", "Very High"]


def seismic_zone_choices(country):
    return SEISMIC_ZONES_INDIA if country is not None and country.code2 == "IN" else SEISMIC_ZONES_OTHER


def _resolve_seismic_zone(value, country):
    """Optional. Returns (value as the web form stores it, error_string).

    Case, underscores and a missing "Zone" are tolerated ("zone_iii", "III"),
    because some stored values look like that. Anything else is refused with
    the country's list rather than saved as typed.
    """
    raw = _str(value)
    if not raw:
        return None, None
    choices = seismic_zone_choices(country)
    key = re.sub(r"[\s_]+", " ", raw).strip().lower()
    for choice in choices:
        c = choice.lower()
        if key == c or key == c.replace("zone ", ""):
            return choice, None
    return None, (
        f"Seismic zone '{raw}' is not one of the choices for "
        f"{country.name if country is not None else 'this country'}: {', '.join(choices)}."
    )


def _resolve_climate(value):
    """
    Map a climate display string to a ClimateType instance.
    Returns (climate_type_instance, error_string).
    """
    from pages.models.climate_type import ClimateType
    value = _str(value)
    if not value:
        return None, "Area climate type is required."

    name = CLIMATE_LABEL_MAP.get(value.lower())
    if name:
        try:
            return ClimateType.objects.get(name=name), None
        except ClimateType.DoesNotExist:
            pass

    # Fallback: try direct name match against DB (handles admin-added types)
    ct = ClimateType.objects.filter(name__iexact=value).first()
    if ct:
        return ct, None

    valid = ", ".join(sorted(set(CLIMATE_LABEL_MAP.keys())))
    return None, (
        f"Climate type '{value}' is not recognised. "
        f"Valid options are: {valid}."
    )


# Map Excel temperature unit label → Unit model value
TEMP_UNIT_MAP = {
    "celsius": Unit.CELSIUS,
    "fahrenheit": Unit.FAHRENHEIT,
}


def _resolve_temp_unit(value):
    """
    Map 'Celsius' / 'Fahrenheit' (case-insensitive) to the Unit enum value.
    Returns (unit_value, error_string).
    """
    value = _str(value)
    if not value:
        return None, None  # optional — allow blank
    unit = TEMP_UNIT_MAP.get(value.lower())
    if unit:
        return unit, None
    return None, (
        f"Temperature unit '{value}' is not recognised. Use 'Celsius' or 'Fahrenheit'."
    )


def _validate_int_range(raw, field_label, min_val, max_val, required=False):
    """
    Parse raw string as int and validate range.
    Returns (int_value_or_None, error_string_or_None).
    """
    raw = _str(raw)
    if not raw:
        if required:
            return None, f"{field_label} is required."
        return None, None
    try:
        val = int(float(raw))
    except (ValueError, TypeError):
        return None, f"{field_label} must be a whole number."
    if val < min_val or val > max_val:
        return None, f"{field_label} must be between {min_val} and {max_val}."
    return val, None


def _validate_decimal_range(raw, field_label, min_val, max_val, required=False):
    """
    Parse raw string as float and validate range.
    Returns (float_value_or_None, error_string_or_None).
    """
    raw = _str(raw)
    if not raw:
        if required:
            return None, f"{field_label} is required."
        return None, None
    try:
        val = float(raw)
    except (ValueError, TypeError):
        return None, f"{field_label} must be a number."
    if val < min_val or val > max_val:
        return None, f"{field_label} must be between {min_val} and {max_val}."
    return val, None


# ---------------------------------------------------------------------------
# Tab 3 — Operational Schedule & Temperature
# ---------------------------------------------------------------------------

@login_required
@require_http_methods(["POST"])
def import_operational_schedule(request):
    """
    Process Tab 3 (Operational Schedule and Temperature) from the import template.

    Expects JSON with fields:
      building_uuid (required),
      num_residents, hours_per_workday, workdays_per_week, weeks_per_year,
      heating_temp, heating_temp_unit, cooling_temp, cooling_temp_unit,
      renewable_energy_percent, building_smart_system
    """
    import json
    try:
        data = json.loads(request.body)
    except (ValueError, KeyError):
        return JsonResponse({"success": False, "errors": {"__all__": ["Invalid JSON."]}}, status=400)

    building_uuid_str = _str(data.get("building_uuid"))
    if not building_uuid_str:
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["building_uuid is required."]}},
            status=400,
        )

    try:
        uuid_obj = uuid_lib.UUID(building_uuid_str)
        building = Building.objects.get(uuid=uuid_obj, created_by=request.user)
    except (ValueError, Building.DoesNotExist):
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["Building not found."]}},
            status=404,
        )

    errors = {}

    # Number of residents — optional, min 0
    num_residents, err = _validate_int_range(
        data.get("num_residents"), "Number of residents", 0, 999999
    )
    if err:
        errors["num_residents"] = err

    # Hours per workday — optional, 0–24
    hours_per_workday, err = _validate_int_range(
        data.get("hours_per_workday"), "Hours per day", 0, 24
    )
    if err:
        errors["hours_per_workday"] = err

    # Workdays per week — optional, 0–7
    workdays_per_week, err = _validate_int_range(
        data.get("workdays_per_week"), "Days per week", 0, 7
    )
    if err:
        errors["workdays_per_week"] = err

    # Weeks per year — optional, 0–52
    weeks_per_year, err = _validate_int_range(
        data.get("weeks_per_year"), "Weeks per year", 0, 52
    )
    if err:
        errors["weeks_per_year"] = err

    # Cross-field: hours × days × weeks should form a logical schedule
    # (no hard cap, but we still validate each field individually above)

    # Heating temperature — optional, 0–120
    heating_temp, err = _validate_decimal_range(
        data.get("heating_temp"), "Room heating temperature", 0, 120
    )
    if err:
        errors["heating_temp"] = err

    # Heating temperature unit
    heating_temp_unit, err = _resolve_temp_unit(data.get("heating_temp_unit"))
    if err:
        errors["heating_temp_unit"] = err

    # Cooling temperature — optional, 0–120
    cooling_temp, err = _validate_decimal_range(
        data.get("cooling_temp"), "Room cooling temperature", 0, 120
    )
    if err:
        errors["cooling_temp"] = err

    # Cooling temperature unit
    cooling_temp_unit, err = _resolve_temp_unit(data.get("cooling_temp_unit"))
    if err:
        errors["cooling_temp_unit"] = err

    # Renewable energy percent — optional, 0–100
    renewable_raw = _str(data.get("renewable_energy_percent"))
    renewable_energy_percent = None
    if renewable_raw:
        try:
            rval = float(renewable_raw)
            if rval < 0 or rval > 100:
                errors["renewable_energy_percent"] = "Renewable energy % must be between 0 and 100."
            else:
                renewable_energy_percent = rval
        except (ValueError, TypeError):
            errors["renewable_energy_percent"] = "Renewable energy % must be a number."

    # Building smart system — optional boolean
    building_smart_system = _bool_from_excel(data.get("building_smart_system", "no"))

    if errors:
        return JsonResponse({"success": False, "errors": errors}, status=400)

    # --- Save ---
    if num_residents is not None:
        building.num_residents = num_residents
    if hours_per_workday is not None:
        building.hours_per_workday = hours_per_workday
    if workdays_per_week is not None:
        building.workdays_per_week = workdays_per_week
    if weeks_per_year is not None:
        building.weeks_per_year = weeks_per_year
    if heating_temp is not None:
        building.heating_temp = heating_temp
    if heating_temp_unit is not None:
        building.heating_temp_unit = heating_temp_unit
    if cooling_temp is not None:
        building.cooling_temp = cooling_temp
    if cooling_temp_unit is not None:
        building.cooling_temp_unit = cooling_temp_unit
    if renewable_energy_percent is not None:
        building.renewable_energy_percent = renewable_energy_percent
    building.building_smart_system = building_smart_system

    building.save()

    logger.info(f"Import Tab 3: operational schedule saved for building {building.uuid} by {request.user}")

    return JsonResponse({"success": True, "building_uuid": str(building.uuid)})


# ---------------------------------------------------------------------------
# Tab 4–9 — Cooling Systems
# ---------------------------------------------------------------------------

# Maps Excel tab name fragment → (cooling_system_type, ac_type, chiller_type, packaged_subtype)
# cooling_system_type: 'air_conditioner' | 'chiller'
# ac_type: 'window' | 'split' | 'vrv' | 'packaged' | None
# chiller_type: 'water_cooled' | 'air_cooled' | None
# packaged_subtype: resolved from column 0 of each row for Packaged tab, else None
COOLING_TAB_MAP = {
    'window ac':       ('air_conditioner', 'window',      None,          None),
    'split ac':        ('air_conditioner', 'split',       None,          None),
    # A cassette is the ceiling-recessed indoor unit of a split system, so it
    # takes the split layout and its refrigerant charge counts as leakage. The
    # template used to offer cassettes only as a VENTILATION type, which has no
    # refrigerant fields: 106 records in 64 live buildings came in that way and
    # count no leakage at all (Africus review, 11.11.2026, item 2.1.1).
    'cassette ac':     ('air_conditioner', 'cassette',    None,          None),
    'vrf':             ('air_conditioner', 'vrv',         None,          None),
    'packagedductab':  ('air_conditioner', 'packaged',    None,          'from_column'),
    'water cooled':    ('chiller',         None,          'water_cooled', None),
    'air cooled':      ('chiller',         None,          'air_cooled',  None),
}

# Tabs that carry an extra leading "Type of cooling system" column, which the
# Window and Split tabs do not. The browser sends rows with every column
# present - slice(1) there drops the header ROW, not a column - so the shared
# parser, written for Window/Split, read every field on these tabs one place
# to the left.
#
# On VRF that meant year_of_installation came out as the text "VRF",
# refrigerant_quantity as "R-410A" and the efficiency as the power input. Those
# rows did not import at all rather than importing wrong: a year of "VRF" fails
# validation, and a blank first column instead made `if not year: continue`
# skip the row in silence.
#
# The chillers were worse, because they still produced a figure. A 2-unit,
# 400 RT water-cooled plant at 0.62 kW/RT read its cooling load as 120, its
# unit count as 400 and its efficiency as 50 kW/RT, and reported 4,320,000
# kWh/yr - a plausible number for a large plant, from a row that said nothing
# of the sort.
#
# PackagedDuctable has the same extra column but is handled in its own branch
# with absolute indices, so it is deliberately absent here.
_TABS_WITH_LEADING_COLUMN = {'vrf', 'water cooled', 'air cooled'}


def _has_leading_type_column(sheet_key, header=None, row=None):
    """Does this VRF / chiller row still carry the "Type of cooling system" column?

    The template generated from 22.12.2026 drops that column, so all six AC and
    chiller sheets start with the year of installation (Africus item 2.2.1).
    Files people saved from the older template still have it. Both must import.

    The header says which layout a sheet is, when the caller sends it - the
    import dialog does. The admin API and older callers send rows only; for
    them the first cell decides: a year of installation is a four-digit
    number, and the old leading column is text ("VRF", "Water-cooled chiller")
    or blank. Blank is read as the old layout, which is what every caller
    assumed before this function existed.
    """
    if sheet_key not in _TABS_WITH_LEADING_COLUMN:
        return False
    if header:
        first = str(header[0] or '').strip().lower()
        return first.startswith('type of cooling')
    first_cell = str((row or [None])[0] or '').strip()
    try:
        return not (1900 <= int(float(first_cell)) <= 2100)
    except (ValueError, TypeError):
        return True


# Packaged sub-type label → model value
PACKAGED_SUBTYPE_MAP = {
    'rooftop':        'rooftop',
    'rooftop unit':   'rooftop',   # the web form's label
    'floor standing': 'floor_standing',
    'floor-standing': 'floor_standing',
    'ductable':       'ductable',
    # 'cassette' used to be listed here and mapped to itself, which is not a
    # PackagedACSubType - the valid three are rooftop, floor_standing and
    # ductable. Cassettes became their own ventilation type, so they belong on
    # the "Ventilation - Cassette AC" tab. Left out rather than mapped: the
    # unknown value falls through unchanged either way and the row is
    # rejected, but listing it implied the Packaged tab accepted cassettes.
}

# --- Dropdown values -> stored codes -------------------------------------------
# The template's dropdowns show what the web form shows (its labels), so the
# import must accept those as well as the stored codes. Built from the model
# choices, so a refrigerant or metric added there is accepted here too.

def _choice_lookup(choices):
    out = {}
    for code, label in choices:
        for key in (code, str(label)):
            out[" ".join(str(key).strip().lower().split())] = code
    return out


def _refrigerant_code(raw):
    """'R-290 (Propane)', 'r-410a', 'R410A' -> 'R-290', 'R-410A' ...

    An unknown name is passed through unchanged so the form refuses it by name.
    """
    from pages.models.building_operation.chilling import RefrigerantType
    raw = _str(raw)
    if not raw:
        return raw
    table = _choice_lookup(RefrigerantType.choices)
    key = " ".join(raw.lower().split())
    if key in table:
        return table[key]
    # "R410A" without the dash, as nameplates often print it.
    compact = {k.replace("-", "").replace(" ", ""): v for k, v in table.items()}
    return compact.get(key.replace("-", "").replace(" ", ""), raw)


def _energy_boundary(raw):
    """'What this electricity figure covers': label or code -> code.

    Blank is 'unknown', the web form's default ("Not specified"). Anything
    else unrecognised is passed through so the form refuses it.
    """
    from pages.models.building_operation.energy_boundary import EnergyBoundary
    raw = _str(raw)
    if not raw:
        return EnergyBoundary.UNKNOWN
    table = _choice_lookup(EnergyBoundary.choices)
    # The web label reads "Not specified — fans are added separately"; the
    # template's dropdown uses a plain hyphen.
    table.update({"not specified - linked fans are added separately": EnergyBoundary.UNKNOWN,
                  "not specified": EnergyBoundary.UNKNOWN})
    return table.get(" ".join(raw.lower().split()), raw)


# What the web dialogs star as required but the Django forms do not enforce.
# A row the web form would not save without these used to import with no
# energy figure, which reads as a system that uses nothing. Checked on import
# only: the web form already refuses them in the browser.
WEB_REQUIRED = {
    'air_conditioner': [
        ('cooling_capacity_per_unit', 'Cooling capacity per unit'),
        ('hours_per_day', 'Annual operating schedule (Hours/Day)'),
        ('days_per_week', 'Annual operating schedule (Days/Week)'),
        ('weeks_per_year', 'Annual operating schedule (Weeks/Year)'),
        ('eer_iseer_cop', 'EER/ISEER/COP'),
    ],
    'chiller': [
        ('annual_operating_hours_per_day', 'Annual operating schedule (Hours/Day)'),
        ('annual_operating_days_per_week', 'Annual operating schedule (Days/Week)'),
        ('annual_operating_weeks_per_year', 'Annual operating schedule (Weeks/Year)'),
        ('baseline_cooling_efficiency', 'Baseline cooling efficiency (kW/RT)'),
    ],
    'ventilation': [
        ('operating_hours_per_day', 'Annual operating schedule (Hours/Day)'),
        ('operating_days_per_week', 'Annual operating schedule (Days/Week)'),
        ('operating_weeks_per_year', 'Annual operating schedule (Weeks/Year)'),
    ],
}


def web_required_errors(kind, row_data):
    """{field: [message]} for each web-required value missing from the row."""
    wanted = list(WEB_REQUIRED.get(kind, []))
    if kind == 'ventilation':
        if row_data.get('ventilation_type') in VENT_HAS_VSD_DCV:
            # AHU / DOAS: the power comes from airflow x efficiency.
            wanted += [('baseline_efficiency', 'Baseline efficiency (W/CMH)'),
                       ('airflow_rate', 'Air flow rate')]
        else:
            wanted += [('power_input', 'Power input per unit (W)')]
    errors = {key: [f"{label} is required, as on the web form."]
              for key, label in wanted
              if not _str(row_data.get(key))}
    if kind == 'lighting' and str(row_data.get('lighting_bulb_type', '')).startswith('FLUORESCENT') \
            and not _str(row_data.get('tubes_per_fixture')):
        # Required on the web form. Blank used to be counted as one tube.
        errors['tubes_per_fixture'] = [
            "Number of tubes per fixture is required, as on the web form."]
    if kind == 'hot_water':
        fuel_error = row_data.pop('_fuel_error', None)
        if fuel_error:
            errors['fuel_type'] = [fuel_error]
        if not _str(row_data.get('power_input')):
            # Starred for all three types on the web form, and the energy is
            # worked out from it: without it the system would read zero.
            errors['power_input'] = [
                "Hot water system power input is required, as on the web form."]
        # A boiler's total fuel consumption is starred on the web form but is
        # not used in any calculation (display only), so a row without it is
        # not refused: older files leave it blank and still import.
    return errors


# Column index definitions per tab type (0-based, after stripping None columns)
# These match the exact header order read from the Excel file.

# AC tabs: Window, Split, VRF — 14 user columns + 1 auto-calculated (not read)
# 0:year  1:refrigerant_type  2:refrigerant_qty  3:cooling_capacity  4:capacity_unit
# 5:num_units  6:leakage_factor  7:hours/day  8:days/week  9:weeks/year
# 10:power_input_per_unit  11:eer_iseer_cop  12:energy_label  13:stars
# (14 = auto-calculated annual energy, ignored)  15:efficiency_metric (optional)

# Packaged tab — 16 user columns + 1 auto-calculated (not read)
# 0:subtype  1:year  2:refrigerant_type  3:refrigerant_qty  4:cooling_capacity  5:capacity_unit
# 6:num_units  7:leakage_factor  8:hours/day  9:days/week  10:weeks/year
# 11:power_input_per_unit  12:eer_iseer_cop  13:eer_formula_hint(ignored)  14:energy_label
# 15:stars  (16 = auto-calculated annual energy, ignored)  17:efficiency_metric (optional)

# Chiller Water tabs — 18 user columns + 1 auto-calculated (not read)
# 0:year  1:refrigerant_type  2:refrigerant_qty  3:total_cooling_load  4:num_units
# 5:leakage_factor  6:hours/day  7:days/week  8:weeks/year
# 9:baseline_efficiency  10:vsd  11:heat_recovery  12:iplv  13:load_factor
# 14:system_power_input  15:cop  16:energy_label  17:stars
# (col 18 in template = auto-calculated annual energy, ignored on import)

# Chiller Air tabs — 17 user columns + 1 auto-calculated (not read)
# 0:year  1:refrigerant_type  2:refrigerant_qty  3:total_cooling_load  4:num_units
# 5:leakage_factor  6:hours/day  7:days/week  8:weeks/year
# 9:baseline_efficiency  10:vsd  11:heat_recovery  12:iplv
# 13:system_power_input  14:cop  15:energy_label  16:stars
# (col 17 in template = auto-calculated annual energy, ignored on import)


# ---------------------------------------------------------------------------
# Auto-calculation helpers (mirror the frontend JS logic)
# ---------------------------------------------------------------------------

def _leakage_default(year_str):
    """
    Return year-based baseline leakage factor default:
    - system age ≥ 7 years → 10 %
    - otherwise            → 2 %
    Returns a string so it can be dropped into form data directly.
    """
    try:
        year = int(float(year_str))
        current_year = datetime.datetime.now().year
        return '10' if (current_year - year) >= 7 else '2'
    except (ValueError, TypeError):
        return '2'


def _capacity_to_kw(value_str, unit_str):
    """Convert cooling capacity value to kW using the same factors as the form."""
    try:
        val = Decimal(str(value_str))
    except (InvalidOperation, TypeError):
        return Decimal('0')
    unit = normalize_capacity_unit(unit_str)
    if unit is None:
        return Decimal('0')   # the form refuses the unit by name
    return val * CAPACITY_CONVERSION[unit]


def _calc_ac_energy(row_data):
    """
    Compute total_energy_consumption_annually (kWh/year) for AC systems.
    Mirrors recalcWindowAcEnergy from the frontend.

      If power_input_per_unit > 0:
        energy = power_input_per_unit × units × h × d × w
      Else:
        energy = (capacity_kw × units / EER) × h × d × w

    Returns a rounded string, or '' if inputs are insufficient.
    AC form uses hours_per_day / days_per_week / weeks_per_year keys.
    """
    def _f(key):
        try:
            return float(row_data.get(key) or 0)
        except (ValueError, TypeError):
            return 0.0

    units = _f('number_of_units')
    hrs   = _f('hours_per_day')
    days  = _f('days_per_week')
    weeks = _f('weeks_per_year')
    power = _f('power_input_per_unit')

    if units <= 0 or hrs <= 0 or days <= 0 or weeks <= 0:
        return ''

    if power > 0:
        energy = power * units * hrs * days * weeks
    else:
        eer = _f('eer_iseer_cop')
        cap_kw = float(_capacity_to_kw(
            row_data.get('cooling_capacity_per_unit', '0'),
            row_data.get('cooling_capacity_unit', 'kw'),
        ))
        if cap_kw <= 0 or eer <= 0:
            return ''
        energy = (cap_kw * units / eer) * hrs * days * weeks

    return str(round(Decimal(str(energy)), 3))


def _calc_chiller_energy(row_data):
    """
    Compute total_energy_consumption_of_chiller_system_annually (kWh/year) for chillers.
    Mirrors recalcChillerEnergy from the frontend.

      energy = load x efficiency x h x d x w
      VSD and heat recovery are metadata, not automatic discounts.

    The chiller COUNT is deliberately absent. `total_cooling_load` is the whole
    plant's load - the form says so on screen: "the plant energy comes from the
    total cooling load above, which already covers all machines" - so
    multiplying by the number of chillers counts the plant once per machine.

    This function claimed to mirror the frontend and did not. The same plant
    entered by hand and by import differed by the chiller count: a 15-chiller
    plant imported at 945,000 kWh/yr against 63,000 entered manually. Three of
    the four chiller records in the database carry the inflated figure.
    Re-import or re-save those buildings, or run
    `manage.py recalc_chiller_energy`.

    Returns a rounded string, or '' if inputs are insufficient.
    """
    def _f(key):
        try:
            return float(row_data.get(key) or 0)
        except (ValueError, TypeError):
            return 0.0

    def _yes(key):
        return str(row_data.get(key, '')).strip().lower() in ('yes', 'true', '1')

    load  = _f('total_cooling_load')
    units = _f('number_of_chillers')
    eff   = _f('baseline_cooling_efficiency')
    hrs   = _f('annual_operating_hours_per_day')
    days  = _f('annual_operating_days_per_week')
    weeks = _f('annual_operating_weeks_per_year')

    if load <= 0 or units <= 0 or eff <= 0 or hrs <= 0 or days <= 0 or weeks <= 0:
        return ''

    energy = load * eff * hrs * days * weeks
    return str(round(Decimal(str(energy)), 3))


def _parse_cooling_rows(sheet_key, raw_rows, header=None):
    """
    Parse all data rows from a cooling system Excel tab.
    Returns list of dicts ready to pass to the relevant form.
    Skips rows where year_of_installation is blank.

    sheet_key: lowercased, spaces-normalised tab name fragment used in COOLING_TAB_MAP
    raw_rows: list of lists (each inner list is one data row, already stripped of trailing Nones)

    Auto-calculated fields applied here (mirroring frontend JS):
    - baseline_leakage_factor: year-based default if blank (age ≥ 7 yrs → 10 %, else → 2 %)
    - total_energy_consumption_annually / total_energy_consumption_of_chiller_system_annually:
        always computed server-side; any value already in the template row is ignored.
    """
    entry = COOLING_TAB_MAP.get(sheet_key)
    if not entry:
        return []

    cooling_system_type, ac_type, chiller_type, packaged_subtype_flag = entry
    results = []

    # The packaged sheet had an unread column at 13 ("Total annual energy
    # consumption (kWh/yr)"). The template from 22.12.2026 drops it; a file
    # without it gets a blank put back so both layouts read the same below.
    # Without a header (the admin API) the old layout is assumed, as before.
    pad_packaged = (sheet_key == 'packagedductab' and bool(header) and not str(
        (list(header) + [None] * 14)[13] or '').strip().lower().startswith(
            'total annual energy consumption (kwh/yr)'))

    for row in raw_rows:
        if pad_packaged:
            row = list(row[:13]) + [None] + list(row[13:])
        col_offset = 1 if _has_leading_type_column(sheet_key, header, row) else 0

        def cell(idx, default='', _off=col_offset):
            idx = idx + _off
            val = row[idx] if idx < len(row) else None
            if val is None or str(val).strip().lower() == 'none':
                return default
            return str(val).strip()

        if cooling_system_type == 'air_conditioner':
            if sheet_key == 'packagedductab':
                # Col 0 = subtype, data starts at col 1
                subtype_raw = cell(0)
                subtype = PACKAGED_SUBTYPE_MAP.get(subtype_raw.lower(), '') or subtype_raw.lower()
                year = cell(1)
                if not year:
                    continue  # skip empty row
                leakage = cell(7) or _leakage_default(year)
                row_data = {
                    'cooling_system_type':    'air_conditioner',
                    'ac_type':                'packaged',
                    'packaged_subtype':       subtype,
                    'year_of_installation':   year,
                    'type_of_refrigerants':   _refrigerant_code(cell(2)),
                    'refrigerant_quantity':   cell(3),
                    'cooling_capacity_per_unit': cell(4),
                    'cooling_capacity_unit':  normalize_capacity_unit(cell(5)) or cell(5),
                    # Appended 22.12.2026, after the metric at 17.
                    'energy_boundary':        _energy_boundary(cell(18)),
                    'number_of_units':        cell(6),
                    'baseline_leakage_factor': leakage,
                    'hours_per_day':          cell(8),
                    'days_per_week':          cell(9),
                    'weeks_per_year':         cell(10),
                    'power_input_per_unit':   cell(11),
                    'eer_iseer_cop':          cell(12),
                    # Optional, appended column; blank means COP as before.
                    # 17, not 16: index 16 on this tab is the auto-calculated
                    # annual energy, so reading 16 would have fed a kWh figure
                    # to the metric parser and silently defaulted to COP.
                    'efficiency_metric':      _efficiency_metric(cell(17)),
                    'energy_efficiency_label': cell(14),
                    'number_of_stars':        cell(15),
                }
            else:
                # Window / Split / VRF — col 0 = year
                year = cell(0)
                if not year:
                    continue  # skip empty row
                leakage = cell(6) or _leakage_default(year)
                row_data = {
                    'cooling_system_type':   'air_conditioner',
                    'ac_type':               ac_type,
                    'year_of_installation':  year,
                    'type_of_refrigerants':  _refrigerant_code(cell(1)),
                    'refrigerant_quantity':  cell(2),
                    'cooling_capacity_per_unit': cell(3),
                    'cooling_capacity_unit': normalize_capacity_unit(cell(4)) or cell(4),
                    # Appended 22.12.2026, after the metric at 15.
                    'energy_boundary':       _energy_boundary(cell(16)),
                    'number_of_units':       cell(5),
                    'baseline_leakage_factor': leakage,
                    'hours_per_day':         cell(7),
                    'days_per_week':         cell(8),
                    'weeks_per_year':        cell(9),
                    'power_input_per_unit':  cell(10),
                    'eer_iseer_cop':         cell(11),
                    # Optional, appended column; blank means COP as before.
                    # 15 is one past the auto-calculated energy at 14.
                    'efficiency_metric':     _efficiency_metric(cell(15)),
                    'energy_efficiency_label': cell(12),
                    'number_of_stars':       cell(13),
                }

            # Auto-calculate annual energy consumption
            row_data['total_energy_consumption_annually'] = _calc_ac_energy(row_data)
            results.append(row_data)

        else:  # chiller
            year = cell(0)
            if not year:
                continue  # skip empty row
            leakage = cell(5) or _leakage_default(year)

            if chiller_type == 'water_cooled':
                row_data = {
                    'cooling_system_type':                              'chiller',
                    'chiller_system':                                   'water_cooled',
                    'year_of_installation':                             year,
                    'type_of_refrigerants':                             _refrigerant_code(cell(1)),
                    'refrigerant_quantity':                             cell(2),
                    'total_cooling_load':                               cell(3),
                    'number_of_chillers':                               cell(4),
                    'baseline_leakage_factor':                          leakage,
                    'annual_operating_hours_per_day':                   cell(6),
                    'annual_operating_days_per_week':                   cell(7),
                    'annual_operating_weeks_per_year':                  cell(8),
                    'baseline_cooling_efficiency':                      cell(9),
                    'installation_of_variable_speed_drives':            cell(10),
                    'installation_of_heat_recovery_systems':            cell(11),
                    'ipvl':                                             cell(12),
                    'water_cooled_chiller_cooling_load_factor':         cell(13),
                    'total_chiller_system_power_input':                 cell(14),
                    'cop':                                              cell(15),
                    'energy_efficiency_label':                          cell(16),
                    'number_of_stars':                                  cell(17),
                    # 18 is the calculated energy; appended 22.12.2026.
                    'energy_boundary':                                  _energy_boundary(cell(19)),
                }
            else:  # air_cooled
                row_data = {
                    'cooling_system_type':                              'chiller',
                    'chiller_system':                                   'air_cooled',
                    'year_of_installation':                             year,
                    'type_of_refrigerants':                             _refrigerant_code(cell(1)),
                    'refrigerant_quantity':                             cell(2),
                    'total_cooling_load':                               cell(3),
                    'number_of_chillers':                               cell(4),
                    'baseline_leakage_factor':                          leakage,
                    'annual_operating_hours_per_day':                   cell(6),
                    'annual_operating_days_per_week':                   cell(7),
                    'annual_operating_weeks_per_year':                  cell(8),
                    'baseline_cooling_efficiency':                      cell(9),
                    'installation_of_variable_speed_drives':            cell(10),
                    'installation_of_heat_recovery_systems':            cell(11),
                    'ipvl':                                             cell(12),
                    'total_chiller_system_power_input':                 cell(13),
                    'cop':                                              cell(14),
                    'energy_efficiency_label':                          cell(15),
                    'number_of_stars':                                  cell(16),
                    # 17 is the calculated energy; appended 22.12.2026.
                    'energy_boundary':                                  _energy_boundary(cell(18)),
                }

            # Auto-calculate annual energy consumption
            row_data['total_energy_consumption_of_chiller_system_annually'] = _calc_chiller_energy(row_data)
            results.append(row_data)

    return results


@login_required
@require_http_methods(["POST"])
def import_cooling_systems(request):
    """
    Process all cooling system tabs from the import template.

    Expects JSON:
    {
        "building_uuid": str,
        "systems": [
            {
                "tab": "window ac" | "split ac" | "vrf" | "packagedductab" |
                       "water cooled" | "air cooled",
                "rows": [ [col0, col1, ...], ... ]   // raw cell values, one list per data row
            },
            ...
        ]
    }

    Each row is validated through the same Django forms used by the normal UI.
    All errors are collected and returned together (no partial saves on error).
    If all tabs are empty, returns success immediately (cooling is optional).
    """
    import json
    from django.db import transaction

    try:
        data = json.loads(request.body)
    except (ValueError, KeyError):
        return JsonResponse({"success": False, "errors": {"__all__": ["Invalid JSON."]}}, status=400)

    building_uuid_str = _str(data.get("building_uuid"))
    if not building_uuid_str:
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["building_uuid is required."]}},
            status=400,
        )

    try:
        uuid_obj = uuid_lib.UUID(building_uuid_str)
        building = Building.objects.get(uuid=uuid_obj, created_by=request.user)
    except (ValueError, Building.DoesNotExist):
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["Building not found."]}},
            status=404,
        )

    systems_payload = data.get("systems", [])

    # --- Parse all tabs into validated form data ---
    all_errors = {}   # tab_label -> {row_index -> {field: error}}
    to_save = []      # list of (form_instance, cooling_system_type)

    for tab_entry in systems_payload:
        tab_name = _str(tab_entry.get("tab", "")).lower().replace(" ", "")
        raw_rows = tab_entry.get("rows", [])

        # Normalise tab key for lookup
        tab_key = None
        for key in COOLING_TAB_MAP:
            if key.replace(" ", "") in tab_name or tab_name in key.replace(" ", ""):
                tab_key = key
                break

        if tab_key is None:
            continue  # unknown tab — skip silently

        parsed_rows = _parse_cooling_rows(tab_key, raw_rows, tab_entry.get("header"))

        for row_idx, row_data in enumerate(parsed_rows):
            ctype = row_data.pop("cooling_system_type")
            label = f"{tab_entry.get('tab', tab_key)} row {row_idx + 1}"

            if ctype == 'chiller':
                form = CoolingSystemChillerForm(row_data)
            else:
                form = CoolingSystemAirConditionerForm(row_data)

            missing = web_required_errors(ctype, row_data)
            if form.is_valid() and not missing:
                to_save.append((form, ctype))
            else:
                all_errors[label] = {
                    field: [str(e) for e in errs]
                    for field, errs in form.errors.items()
                }
                all_errors[label].update(missing)

    if all_errors:
        return JsonResponse({"success": False, "errors": all_errors}, status=400)

    # --- All valid — save inside one transaction ---
    with transaction.atomic():
        for form, ctype in to_save:
            system = form.save(commit=False)
            system.building = building
            system.save()  # model.save() auto-populates baseline_refrigerant_emission_factor

    saved_count = len(to_save)
    logger.info(
        f"Import cooling: {saved_count} system(s) saved for building {building.uuid} by {request.user}"
    )

    return JsonResponse({
        "success": True,
        "saved_count": saved_count,
        "building_uuid": str(building.uuid),
    })


# ---------------------------------------------------------------------------
# Ventilation Systems (Tabs 9–13)
# ---------------------------------------------------------------------------

# Maps Excel sheet name fragment → VentilationType value
VENTILATION_TAB_MAP = {
    'ahu':        VentilationType.AHU,
    'fcu':        VentilationType.FCU,
    'ceilingwa':  VentilationType.CASSETTE_AC,   # Ceiling/Wall Cassette AC
    'doas':       VentilationType.DOAS,
    'ceilingex':  VentilationType.FAN,            # Ceiling/Exhaust/Wall Fan
}

# Which ventilation types have VSD + DCV fields (AHU, DOAS)
VENT_HAS_VSD_DCV = {VentilationType.AHU, VentilationType.DOAS}

# Which ventilation types have a fresh_air_ratio column (Cassette only)
VENT_HAS_FRESH_AIR = {VentilationType.CASSETTE_AC}

# Which ventilation types have power_input in the template (FCU, Cassette, Fan)
# AHU and DOAS compute power_input from airflow × efficiency × units / 1000
VENT_HAS_POWER_INPUT = {VentilationType.FCU, VentilationType.CASSETTE_AC, VentilationType.FAN}

# Which ventilation types have a number_of_stars column (Fan only)
VENT_HAS_STARS = {VentilationType.FAN}

# Airflow capacity unit label → VentilationCapacity model value
VENT_CAPACITY_MAP = {
    'cmh': VentilationCapacity.M3H,
    'm3h': VentilationCapacity.M3H,
    'cfm': VentilationCapacity.F3M,
    'f3m': VentilationCapacity.F3M,
}


# The ventilation form's own cap on Specific Fan Power. Its field reads
# `max="10"` with a stated range of 0.30-1.20 W/CMH, so anything above 10 is a
# value in some other unit rather than a reading.
MAX_SPECIFIC_FAN_POWER_W_PER_CMH = 10.0

# How far the imported energy carriers may sit from the energy the file's own
# systems account for. 5% matches the tolerance the building page already uses
# for the carriers-against-bill check in views/building/building.py, so the two
# do not disagree about what counts as a mismatch.
ENERGY_CARRIER_TOLERANCE = Decimal("0.05")


# 1 ft3/min = 1.699 m3/h. The web form converts CFM with this factor before
# airflow x Specific Fan Power (ventilation-system.html); the importer did not,
# so a CFM airflow gave 1.7x too little fan power. Keep the two equal.
CFM_TO_CMH = 1.699


def _calc_vent_power(airflow, efficiency, units, airflow_unit=''):
    """
    Auto-calculate total ventilation system power input (kW) for AHU/DOAS.
    Formula: airflow (CMH) × efficiency (W/CMH) × units / 1000
    Returns float or None if inputs are invalid.

    Specific Fan Power is small: the form asks for 0.30-1.20 W/CMH and refuses
    anything over 10. The importer applied no such bound, so a value of 75 -
    plausible if you read the unlabelled "Baseline efficiency" column as a
    percentage - gave 6,000 CMH x 75 x 4 units = 1,800 kW and 4,322,970 kWh/yr
    from a single AHU row. That one field then dominated the building: its
    operational baseline read 1,495 kgCO2eq/m2/yr, about ten times a real
    office, and the savings tab reported against it without complaint.

    Returning None leaves the power blank and visible rather than wrong and
    convincing, which is what the hot-water efficiency guard does.
    """
    try:
        a = float(airflow)
        if str(airflow_unit or '').strip().lower() in ('cfm', 'f3m'):
            a *= CFM_TO_CMH
        e = float(efficiency)
        u = float(units)
        if e > MAX_SPECIFIC_FAN_POWER_W_PER_CMH:
            logger.warning(
                "Import: ventilation efficiency %r W/CMH is above the form's "
                "limit of %s - refusing. The column is Specific Fan Power "
                "(typically 0.30-1.20), not a percentage.",
                efficiency, MAX_SPECIFIC_FAN_POWER_W_PER_CMH,
            )
            return None
        if a > 0 and e > 0 and u > 0:
            return round((a * e * u) / 1000, 4)
    except (ValueError, TypeError):
        pass
    return None


def _vent_power_kw_from_watts(power_w_raw, units_raw):
    """Convert the template's ventilation power column into kW.

    The source template states this column as "Number in W unit" (Watts) and the
    value is PER UNIT: the dataset's own annual figure is reproduced by
    W x units / 1000 x hours (50 W x 2 units / 1000 x 4368 h = 436.8 kWh).
    BEAT stores total_power_input_kw, and its AHU/DOAS path already follows the
    same convention (airflow x efficiency x units / 1000), so Cassette/Fan/FCU
    must convert too. Reading the raw value as kW overstated energy 500x.
    """
    try:
        w = float(power_w_raw)
        u = float(units_raw)
        if w > 0 and u > 0:
            return round((w * u) / 1000, 6)
    except (ValueError, TypeError):
        pass
    return None


def _calc_vent_energy(power, hours, days, weeks, vsd=False, dcv=False):
    """
    Auto-calculate total annual energy consumption (kWh/year) for ventilation.

    AHU/DOAS formula:  power × h × d × w × vsd_factor × dcv_factor
      vsd_factor = 0.80 if VSD=yes else 1.00
      dcv_factor = 0.70 if DCV=yes else 1.00
    FCU/Cassette/Fan:  power × h × d × w

    Returns rounded int or None if inputs are invalid.
    """
    try:
        p = float(power)
        h = float(hours)
        d = float(days)
        w = float(weeks)
        if p <= 0 or h <= 0 or d <= 0 or w <= 0:
            return None
        vsd_factor = 0.80 if vsd else 1.00
        dcv_factor = 0.70 if dcv else 1.00
        return round(Decimal(str(p * h * d * w * vsd_factor * dcv_factor)), 3)
    except (ValueError, TypeError):
        return None


def _parse_ventilation_rows(vent_type, raw_rows):
    """
    Parse data rows for a single ventilation tab.
    Returns list of dicts ready to pass to VentilationSystemForm.
    Skips rows where number_of_units is blank.

    Column layouts (0-based):

    AHU / DOAS (with VSD + DCV):
      0:units  1:baseline_efficiency  2:vsd  3:dcv  4:hours  5:days  6:weeks
      7:airflow  8:airflow_unit  9:energy(auto, ignored)

    FCU:
      0:units  1:baseline_efficiency  2:hours  3:days  4:weeks
      5:power_input  6:airflow  7:airflow_unit  8:energy(auto, ignored)

    Cassette AC (extra fresh_air_ratio at col 1):
      0:units  1:fresh_air_ratio  2:baseline_efficiency  3:hours  4:days  5:weeks
      6:power_input  7:airflow  8:airflow_unit  9:energy(auto, ignored)

    Fan (extra stars before energy):
      0:units  1:baseline_efficiency  2:hours  3:days  4:weeks
      5:power_input  6:airflow  7:airflow_unit  8:stars  9:energy(auto, ignored)

    Auto-calculated:
    - AHU/DOAS: total_power_input_kw = airflow × efficiency × units / 1000
    - All types: total_energy_consumption_kwh_per_year = power × h × d × w [× factors]
    """
    results = []

    for row in raw_rows:
        def cell(idx, default=''):
            val = row[idx] if idx < len(row) else None
            if val is None or str(val).strip().lower() == 'none':
                return default
            return str(val).strip()

        def yes(idx):
            return cell(idx).lower() in ('yes', 'true', '1')

        # All tabs: col 0 = number_of_units (skip if blank)
        units_raw = cell(0)
        if not units_raw:
            continue

        row_data = {'ventilation_type': vent_type}

        if vent_type in VENT_HAS_VSD_DCV:
            # AHU / DOAS layout
            row_data['number_of_units']          = units_raw
            row_data['baseline_efficiency']       = cell(1)
            row_data['variable_speed_drives']     = 'yes' if yes(2) else 'no'
            row_data['demand_controlled_ventilation'] = 'yes' if yes(3) else 'no'
            row_data['operating_hours_per_day']   = cell(4)
            row_data['operating_days_per_week']   = cell(5)
            row_data['operating_weeks_per_year']  = cell(6)
            row_data['airflow_rate']              = cell(7)
            airflow_unit_raw = cell(8).lower()

            # Auto-calculate power_input from airflow × efficiency × units / 1000
            computed_power = _calc_vent_power(cell(7), cell(1), units_raw, cell(8))
            if computed_power is not None:
                row_data['power_input'] = str(computed_power)

            # Auto-calculate annual energy
            computed_energy = _calc_vent_energy(
                row_data.get('power_input', ''),
                cell(4), cell(5), cell(6),
                vsd=yes(2), dcv=yes(3),
            )
            if computed_energy is not None:
                row_data['annual_energy_consumption'] = str(computed_energy)

        elif vent_type == VentilationType.CASSETTE_AC:
            # Cassette layout (fresh_air_ratio at col 1, shifts everything by 1)
            row_data['number_of_units']          = units_raw
            row_data['fresh_air_ratio']           = cell(1)
            row_data['baseline_efficiency']       = cell(2)
            row_data['operating_hours_per_day']   = cell(3)
            row_data['operating_days_per_week']   = cell(4)
            row_data['operating_weeks_per_year']  = cell(5)
            _pk = _vent_power_kw_from_watts(cell(6), units_raw)
            row_data['power_input']               = str(_pk) if _pk is not None else cell(6)
            row_data['airflow_rate']              = cell(7)
            airflow_unit_raw = cell(8).lower()

            computed_energy = _calc_vent_energy(row_data['power_input'], cell(3), cell(4), cell(5))
            if computed_energy is not None:
                row_data['annual_energy_consumption'] = str(computed_energy)

        elif vent_type == VentilationType.FAN:
            # Fan layout (stars at col 8 before energy)
            row_data['number_of_units']          = units_raw
            row_data['baseline_efficiency']       = cell(1)
            row_data['operating_hours_per_day']   = cell(2)
            row_data['operating_days_per_week']   = cell(3)
            row_data['operating_weeks_per_year']  = cell(4)
            _pk = _vent_power_kw_from_watts(cell(5), units_raw)
            row_data['power_input']               = str(_pk) if _pk is not None else cell(5)
            row_data['airflow_rate']              = cell(6)
            airflow_unit_raw = cell(7).lower()
            row_data['number_of_stars']           = cell(8)

            computed_energy = _calc_vent_energy(row_data['power_input'], cell(2), cell(3), cell(4))
            if computed_energy is not None:
                row_data['annual_energy_consumption'] = str(computed_energy)

        else:
            # FCU layout
            row_data['number_of_units']          = units_raw
            row_data['baseline_efficiency']       = cell(1)
            row_data['operating_hours_per_day']   = cell(2)
            row_data['operating_days_per_week']   = cell(3)
            row_data['operating_weeks_per_year']  = cell(4)
            _pk = _vent_power_kw_from_watts(cell(5), units_raw)
            row_data['power_input']               = str(_pk) if _pk is not None else cell(5)
            row_data['airflow_rate']              = cell(6)
            airflow_unit_raw = cell(7).lower()

            computed_energy = _calc_vent_energy(row_data['power_input'], cell(2), cell(3), cell(4))
            if computed_energy is not None:
                row_data['annual_energy_consumption'] = str(computed_energy)

        # Resolve airflow capacity unit
        vent_capacity = VENT_CAPACITY_MAP.get(airflow_unit_raw)
        if vent_capacity:
            row_data['ventilation_capacity'] = vent_capacity

        results.append(row_data)

    return results


@login_required
@require_http_methods(["POST"])
def import_ventilation_systems(request):
    """
    Process all ventilation system tabs from the import template.

    Expects JSON:
    {
        "building_uuid": str,
        "systems": [
            {
                "tab": "ahu" | "fcu" | "ceilingwa" | "doas" | "ceilingex",
                "rows": [ [col0, col1, ...], ... ]
            },
            ...
        ]
    }

    Validated through VentilationSystemForm (same as normal UI).
    All-or-nothing save. Empty tabs are silently skipped.
    """
    import json
    from django.db import transaction
    from pages.models.building_operation import VentilationSystem

    try:
        data = json.loads(request.body)
    except (ValueError, KeyError):
        return JsonResponse({"success": False, "errors": {"__all__": ["Invalid JSON."]}}, status=400)

    building_uuid_str = _str(data.get("building_uuid"))
    if not building_uuid_str:
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["building_uuid is required."]}},
            status=400,
        )

    try:
        uuid_obj = uuid_lib.UUID(building_uuid_str)
        building = Building.objects.get(uuid=uuid_obj, created_by=request.user)
    except (ValueError, Building.DoesNotExist):
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["Building not found."]}},
            status=404,
        )

    systems_payload = data.get("systems", [])
    all_errors = {}
    to_save = []

    for tab_entry in systems_payload:
        tab_name = _str(tab_entry.get("tab", "")).lower().strip()
        raw_rows = tab_entry.get("rows", [])

        # Match tab name to a ventilation type
        vent_type = None
        for key, vtype in VENTILATION_TAB_MAP.items():
            if key in tab_name or tab_name in key:
                vent_type = vtype
                break

        if vent_type is None:
            continue  # unknown tab — skip silently

        parsed_rows = _parse_ventilation_rows(vent_type, raw_rows)

        for row_idx, row_data in enumerate(parsed_rows):
            label = f"{tab_entry.get('tab', tab_name)} row {row_idx + 1}"
            form = VentilationSystemForm(row_data)
            missing = web_required_errors('ventilation', row_data)

            if form.is_valid() and not missing:
                to_save.append(form)
            else:
                all_errors[label] = {
                    field: [str(e) for e in errs]
                    for field, errs in form.errors.items()
                }
                all_errors[label].update(missing)

    if all_errors:
        return JsonResponse({"success": False, "errors": all_errors}, status=400)

    with transaction.atomic():
        for form in to_save:
            system = form.save(commit=False)
            system.building = building
            system.save()

    saved_count = len(to_save)
    logger.info(
        f"Import ventilation: {saved_count} system(s) saved for building {building.uuid} by {request.user}"
    )

    return JsonResponse({
        "success": True,
        "saved_count": saved_count,
        "building_uuid": str(building.uuid),
    })


# ---------------------------------------------------------------------------
# Lighting System import
# ---------------------------------------------------------------------------

# Maps Excel sheet name fragment → which layout to use
# 'led'          → LED tab (no tubes, wattage per fixture)
# 'fluorescent'  → Fluorescent tab (has tubes_per_fixture + wattage per tube)
# 'cfl'          → CFL tab (no tubes, bulb type always CFL)
# 'incandescent' → Incandescent tab (no tubes, Incandescent or Halogen sub-type)
# 'hid'          → HiD tab (no tubes, no sensors column, Metal Halide or HPS)
LIGHTING_TAB_LAYOUT = {
    'led':          'led',
    'fluorescent':  'fluorescent',
    'cfl':          'cfl',
    'incandescent': 'incandescent',
    'hid':          'hid',
}

# Maps the "Type of lighting system" column value → LightingBulbType model value
# All comparisons are done after .lower().strip()
LIGHTING_BULB_TYPE_MAP = {
    # LED variants
    'led panel':                       LightingBulbType.LED_PANEL,
    'led tube':                        LightingBulbType.LED_TUBE,
    'led downlight':                   LightingBulbType.LED_DOWNLIGHT,
    'led bulb':                        LightingBulbType.LED_BULB,
    'led (light emitting diode) lights': LightingBulbType.LED_BULB,
    'led (light emitting diode)':      LightingBulbType.LED_BULB,   # the old example row
    'led strip':                       LightingBulbType.LED_STRIP,
    # Fluorescent variants
    'fluorescent t5':                  LightingBulbType.FLUORESCENT_T5,
    'fluorescent t8':                  LightingBulbType.FLUORESCENT_T8,
    'fluorescent t12':                 LightingBulbType.FLUORESCENT_T12,
    # CFL
    'cfl':                             LightingBulbType.CFL,
    'compact fluorescent lamp':        LightingBulbType.CFL,
    # Incandescent / Halogen
    'incandescent':                    LightingBulbType.INCANDESCENT,
    'halogen':                         LightingBulbType.HALOGEN,
    # HiD
    'metal halide':                    LightingBulbType.METAL_HALIDE,
    'high-pressure sodium':            LightingBulbType.HIGH_PRESSURE_SODIUM,
    'high pressure sodium':            LightingBulbType.HIGH_PRESSURE_SODIUM,
}
# Every web-form label too ("Fluorescent T5", "High-Pressure Sodium" ...).
LIGHTING_BULB_TYPE_MAP.update({str(label).lower(): code for code, label in LightingBulbType.choices})
LIGHTING_BULB_TYPE_MAP.update({code.lower(): code for code, _ in LightingBulbType.choices})

# Default bulb type per tab if the "type" column is missing/unrecognised
LIGHTING_TAB_DEFAULT_BULB = {
    'led':          LightingBulbType.LED_BULB,
    'fluorescent':  LightingBulbType.FLUORESCENT_T8,
    'cfl':          LightingBulbType.CFL,
    'incandescent': LightingBulbType.INCANDESCENT,
    'hid':          LightingBulbType.METAL_HALIDE,
}

# The lighting types each sheet takes: the web form's grouping (its
# LIGHTING_TYPE_MAP picks the same per-type template for these). A sheet's
# columns are that template's fields, so a fluorescent type on the LED sheet
# would be read without its tubes per fixture.
LIGHTING_TAB_TYPES = {
    'led': [LightingBulbType.LED_PANEL, LightingBulbType.LED_TUBE, LightingBulbType.LED_DOWNLIGHT,
            LightingBulbType.LED_BULB, LightingBulbType.LED_STRIP],
    'fluorescent': [LightingBulbType.FLUORESCENT_T5, LightingBulbType.FLUORESCENT_T8,
                    LightingBulbType.FLUORESCENT_T12],
    'cfl': [LightingBulbType.CFL],
    'incandescent': [LightingBulbType.INCANDESCENT, LightingBulbType.HALOGEN],
    'hid': [LightingBulbType.METAL_HALIDE, LightingBulbType.HIGH_PRESSURE_SODIUM],
}

# The old template's room labels, exactly as it wrote them, -> RoomType code.
#
# Exact labels only. This map used to hold single words too - 'office',
# 'dining', 'kitchen', 'bedroom' - matched as substrings in both directions,
# so "Dining area and corridor" in a school was filed as RESIDENTIAL_DINING and
# even the label "room" matched "office: conference room". Each guess put the
# row on another space's lighting benchmark and said nothing. They were removed
# on 22.12.2026 (Africus review, item 1.2): the template now offers BEAT's room
# types as a dropdown, and a name BEAT does not know is refused by name.
ROOM_TYPE_MAP = {
    'office: conference room':                    RoomType.OFFICE_CONFERENCE,
    'hospital: patient room':                     RoomType.HOSPITAL_PATIENT,
    'residential: kitchen':                       RoomType.RESIDENTIAL_KITCHEN,
    'residential: dining room':                   RoomType.RESIDENTIAL_DINING,
    'commercial: general office/retail':          RoomType.COMMERCIAL_GENERAL,
    'commercial: mall / department store':        RoomType.COMMERCIAL_MALL,
    'residential: kitchen, dining, bedroom, bathroom': RoomType.RESIDENTIAL_KITCHEN,
}

# Maps Excel energy efficiency label → EnergyEfficiencyLabelType model value
ENERGY_LABEL_MAP = {
    'bee':         EnergyEfficiencyLabelType.BEE,
    'bee star':    EnergyEfficiencyLabelType.BEE,
    'egat':        EnergyEfficiencyLabelType.EGAT,
    'esdm':        EnergyEfficiencyLabelType.ESDM,
    'others':      EnergyEfficiencyLabelType.OTHERS,
    'other':       EnergyEfficiencyLabelType.OTHERS,
}
# The web form's labels ("BEE Star Rating", "EGAT Label No", "ESDM decree").
ENERGY_LABEL_MAP.update({str(label).lower(): code for code, label in EnergyEfficiencyLabelType.choices})


def _resolve_room_type(room_label):
    """Template room name -> the code LightingSystem.room_type stores.

    `room_type` holds a LightingSpaceType code. The table carries 68 of them -
    6 legacy ones and 62 added with the national room types - but the map above
    only ever knew the 6, so every current room type failed with "room_type:
    This field is required". Nothing could be imported for a room named
    "Work room / Open plan", "Meeting room" or "Corridor / Lobby".

    The table is asked first, by exact name, which also repairs a quieter
    fault: the substring pass below matched "Staff office" on the key "office"
    and filed it as OFFICE_CONFERENCE - a conference room, which carries a
    different lighting power density benchmark. Every one of the 68 names now
    resolves to itself before any substring is tried.

    After the table, the old template's exact labels are tried, because files
    written against it use wording that no longer appears in the table, such
    as "Residential: Kitchen, Dining, Bedroom, Bathroom". Nothing is guessed:
    a name that matches neither returns None, and the caller passes the name
    on so the form can refuse it by name.
    """
    if not room_label:
        return None

    label = " ".join(room_label.split())

    match = LightingSpaceType.objects.filter(name__iexact=label).first()
    if match:
        return match.code

    return ROOM_TYPE_MAP.get(label.lower())


def _calc_lighting_power(fixtures, tubes, wattage):
    """
    Auto-calculate total lighting power (kW).
    Formula: fixtures × tubes × wattage / 1000
    tubes defaults to 1 when not applicable.
    Returns float or None.
    """
    try:
        f = float(fixtures)
        t = float(tubes) if tubes else 1.0
        w = float(wattage)
        if f > 0 and t >= 1 and w > 0:
            return round((f * t * w) / 1000, 4)
    except (ValueError, TypeError):
        pass
    return None


def _calc_lighting_lpd(total_power_kw, area):
    """
    Auto-calculate baseline LPD = total_power (kW) / area (m²).
    Returns Decimal or None.
    """
    try:
        p = float(total_power_kw)
        a = float(area)
        if p > 0 and a > 0:
            return round(p / a, 6)
    except (ValueError, TypeError):
        pass
    return None


def _calc_lighting_energy(total_power_kw, hours, days, weeks, sensors):
    """
    Auto-calculate annual energy consumption (kWh/year).
    Formula: total_power × hours × days × weeks × sensor_factor
    sensor_factor = 0.80 if sensors installed, else 1.00
    Returns rounded int or None.
    """
    try:
        p = float(total_power_kw)
        h = float(hours)
        d = float(days)
        w = float(weeks)
        if p <= 0 or h <= 0 or d <= 0 or w <= 0:
            return None
        sensor_factor = 0.80 if sensors else 1.00
        return round(Decimal(str(p * h * d * w * sensor_factor)), 3)
    except (ValueError, TypeError):
        return None


def _parse_lighting_rows(tab_layout, raw_rows):
    """
    Parse data rows for a single lighting tab.
    Returns list of dicts ready to pass to LightingSystemForm.
    Skips rows where number_of_fixtures (col 3) is blank.

    Column layouts (0-based, all tabs):
      0: room_type
      1: area_of_room
      2: type_of_lighting_system  (→ lighting_bulb_type)
      3: total_number_of_fixtures (→ number_of_bulbs)

    Then diverges by tab:
      LED:          4:wattage  5:hours  6:days  7:weeks  8:sensors  9:label  10:stars
      Fluorescent:  4:tubes    5:wattage  6:hours  7:days  8:weeks  9:sensors  10:label  11:stars
      CFL:          4:wattage  5:hours  6:days  7:weeks  8:sensors  9:label  10:stars
      Incandescent: 4:wattage  5:hours  6:days  7:weeks  8:sensors  9:label  10:stars
      HiD:          4:wattage  5:hours  6:days  7:weeks  8:label    9:stars   (no sensors)
    """
    results = []

    for raw_row in raw_rows:
        # raw_row is a list; extend with Nones to avoid IndexError
        row = list(raw_row) + [None] * 15

        def cell(i):
            v = row[i]
            if v is None:
                return ''
            return str(v).strip()

        # Skip rows without fixture count
        fixtures_raw = cell(3)
        if not fixtures_raw:
            continue

        row_data = {}

        # --- Room type ---
        room_label = cell(0)
        room_type_val = _resolve_room_type(room_label.lower())
        # An unknown name is passed through as written, not dropped: the form
        # then refuses it as "'Teachers room' is not one of BEAT's room types"
        # instead of the old "room_type: This field is required".
        row_data['room_type'] = room_type_val or room_label

        # --- Area ---
        row_data['area_of_room'] = cell(1)

        # --- Lighting bulb type (col 2: "Type of lighting system") ---
        # Blank takes the sheet's default. A name that is not one of the web
        # form's types is passed through so the form refuses it by name. It
        # used to be matched on any shared substring ("LED" in "LED strip
        # with halogen backup") and otherwise silently replaced by the
        # sheet's default, which changes the benchmark the room is held to.
        bulb_label = " ".join(cell(2).lower().split())
        if not bulb_label:
            bulb_type = LIGHTING_TAB_DEFAULT_BULB.get(tab_layout)
        else:
            bulb_type = LIGHTING_BULB_TYPE_MAP.get(bulb_label, cell(2))
            allowed = LIGHTING_TAB_TYPES.get(tab_layout)
            if allowed and bulb_type in LightingBulbType.values and bulb_type not in allowed:
                # The form refuses a value it does not know, naming it.
                bulb_type = f"{cell(2)} (belongs on another lighting sheet)"
        if bulb_type:
            row_data['lighting_bulb_type'] = bulb_type

        # --- Fixtures ---
        row_data['number_of_bulbs'] = fixtures_raw

        # --- Per-tab column layout ---
        if tab_layout == 'fluorescent':
            tubes_raw  = cell(4)
            wattage    = cell(5)
            hours      = cell(6)
            days       = cell(7)
            weeks      = cell(8)
            sensors    = _bool_from_excel(cell(9))
            label_raw  = cell(10)
            stars_raw  = cell(11)
        elif tab_layout == 'hid':
            tubes_raw  = None
            wattage    = cell(4)
            hours      = cell(5)
            days       = cell(6)
            weeks      = cell(7)
            sensors    = False  # HiD tab has no sensors column
            label_raw  = cell(8)
            stars_raw  = cell(9)
        else:
            # LED, CFL, Incandescent share the same layout
            tubes_raw  = None
            wattage    = cell(4)
            hours      = cell(5)
            days       = cell(6)
            weeks      = cell(7)
            sensors    = _bool_from_excel(cell(8))
            label_raw  = cell(9)
            stars_raw  = cell(10)

        row_data['light_bulb_power_rating_w'] = wattage
        row_data['operation_hours_per_workday'] = hours
        row_data['workdays_per_week'] = days
        row_data['workweeks_per_year'] = weeks
        row_data['sensors_installed'] = 'yes' if sensors else 'no'

        if tubes_raw:
            row_data['tubes_per_fixture'] = tubes_raw

        # --- Auto-calculated fields ---
        total_power = _calc_lighting_power(fixtures_raw, tubes_raw, wattage)
        if total_power is not None:
            row_data['total_lighting_power_kw'] = str(total_power)
            lpd = _calc_lighting_lpd(total_power, cell(1))
            if lpd is not None:
                row_data['baseline_lighting_power_density'] = str(lpd)
            energy = _calc_lighting_energy(total_power, hours, days, weeks, sensors)
            if energy is not None:
                row_data['total_energy_consumption_kwh_per_year'] = str(energy)

        # --- Energy efficiency label ---
        label_str = label_raw.lower()
        label_type = ENERGY_LABEL_MAP.get(label_str)
        if label_type is None:
            for key, val in ENERGY_LABEL_MAP.items():
                if key in label_str:
                    label_type = val
                    break
        if label_type:
            row_data['energy_efficiency_label'] = label_type

        # --- Stars ---
        if stars_raw:
            row_data['number_of_stars'] = stars_raw

        results.append(row_data)

    return results


@login_required
@require_http_methods(["POST"])
def import_lighting_systems(request):
    """
    Process all lighting system tabs from the import template.

    Expects JSON:
    {
        "building_uuid": str,
        "systems": [
            {
                "tab": "led" | "fluorescent" | "cfl" | "incandescent" | "hid",
                "rows": [ [col0, col1, ...], ... ]
            },
            ...
        ]
    }

    Validated through LightingSystemForm (same as normal UI).
    All-or-nothing save. Empty tabs are silently skipped.
    """
    import json
    from django.db import transaction
    from pages.models.building_operation import LightingSystem

    try:
        data = json.loads(request.body)
    except (ValueError, KeyError):
        return JsonResponse({"success": False, "errors": {"__all__": ["Invalid JSON."]}}, status=400)

    building_uuid_str = _str(data.get("building_uuid"))
    if not building_uuid_str:
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["building_uuid is required."]}},
            status=400,
        )

    try:
        uuid_obj = uuid_lib.UUID(building_uuid_str)
        building = Building.objects.get(uuid=uuid_obj, created_by=request.user)
    except (ValueError, Building.DoesNotExist):
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["Building not found."]}},
            status=404,
        )

    systems_payload, all_errors = expand_merged_tabs(
        'lighting', data.get("systems", []), "6 Lighting")
    # all_errors starts with the merged sheet's refused rows
    to_save = []

    for tab_entry in systems_payload:
        tab_name = _str(tab_entry.get("tab", "")).lower().strip()
        raw_rows = tab_entry.get("rows", [])

        # Match tab name to a layout key
        tab_layout = None
        for key in LIGHTING_TAB_LAYOUT:
            if key in tab_name or tab_name in key:
                tab_layout = key
                break

        if tab_layout is None:
            continue  # unknown tab — skip silently

        parsed_rows = _parse_lighting_rows(tab_layout, raw_rows)

        for row_idx, row_data in enumerate(parsed_rows):
            label = tab_entry.get('label') or f"{tab_entry.get('tab', tab_name)} row {row_idx + 1}"
            missing = web_required_errors('lighting', row_data)
            form = LightingSystemForm(row_data)

            if form.is_valid() and not missing:
                to_save.append(form)
            else:
                all_errors[label] = {
                    field: [str(e) for e in errs]
                    for field, errs in form.errors.items()
                }
                all_errors[label].update(missing)

    if all_errors:
        return JsonResponse({"success": False, "errors": all_errors}, status=400)

    with transaction.atomic():
        for form in to_save:
            system = form.save(commit=False)
            system.building = building
            system.save()

    saved_count = len(to_save)
    logger.info(
        f"Import lighting: {saved_count} system(s) saved for building {building.uuid} by {request.user}"
    )

    return JsonResponse({
        "success": True,
        "saved_count": saved_count,
        "building_uuid": str(building.uuid),
    })


# ---------------------------------------------------------------------------
# Lift & Escalator System import
# ---------------------------------------------------------------------------

@login_required
@require_http_methods(["POST"])
def import_lift_escalator_system(request):
    """
    Process the Lift & Escalator System tab from the import template.

    Only one lift & escalator system is allowed per building (same as normal UI).
    If the template row is empty/blank, the step is silently skipped.

    Expects JSON:
    {
        "building_uuid": str,
        "rows": [ [col0_number_of_lifts, col1_regen, col2_vvvf], ... ]
    }

    Column layout (0-based):
      0: number_of_lifts
      1: lift_regenerative_features  ("Yes"/"No")
      2: vvvf_sleep_mode             ("Yes"/"No")
      3: annual energy, kWh/year     (optional; blank = BEAT's 7.5 % estimate,
                                      as on the web form)
    """
    import json
    from django.db import transaction
    from pages.models.building_operation import LiftEscalatorSystem

    try:
        data = json.loads(request.body)
    except (ValueError, KeyError):
        return JsonResponse({"success": False, "errors": {"__all__": ["Invalid JSON."]}}, status=400)

    building_uuid_str = _str(data.get("building_uuid"))
    if not building_uuid_str:
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["building_uuid is required."]}},
            status=400,
        )

    try:
        uuid_obj = uuid_lib.UUID(building_uuid_str)
        building = Building.objects.get(uuid=uuid_obj, created_by=request.user)
    except (ValueError, Building.DoesNotExist):
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["Building not found."]}},
            status=404,
        )

    raw_rows = data.get("rows", [])

    # Find the first non-empty row (number_of_lifts at col 0 must be present)
    row_data = None
    for raw_row in raw_rows:
        row = list(raw_row) + [None] * 5
        num_lifts_raw = _str(row[0])
        if num_lifts_raw:
            row_data = {
                'number_of_lifts':           num_lifts_raw,
                'lift_regenerative_features': _str(row[1]) or 'no',
                'vvvf_sleep_mode':            _str(row[2]) or 'no',
                # Optional metered figure, as on the web form; blank = BEAT's 7.5 % estimate.
                'annual_energy_consumption': _str(row[3]),
            }
            break

    if row_data is None:
        # No data — silently skip
        return JsonResponse({"success": True, "saved_count": 0, "building_uuid": str(building.uuid)})

    existing = LiftEscalatorSystem.objects.filter(building=building).first()
    form = LiftEscalatorSystemForm(row_data, instance=existing)
    if not form.is_valid():
        return JsonResponse({"success": False, "errors": dict(form.errors)}, status=400)

    with transaction.atomic():
        system = form.save(commit=False)
        system.building = building
        system.save()

    logger.info(f"Import lift: system saved for building {building.uuid} by {request.user}")
    return JsonResponse({"success": True, "saved_count": 1, "building_uuid": str(building.uuid)})


# ---------------------------------------------------------------------------
# Hot Water System import
# ---------------------------------------------------------------------------

# Maps Excel sheet name fragment → HotWaterSystemType model value
HOT_WATER_TAB_MAP = {
    'heat-pump':  HotWaterSystemType.HEAT_PUMP,
    'heatpump':   HotWaterSystemType.HEAT_PUMP,
    'heat pump':  HotWaterSystemType.HEAT_PUMP,
    'boiler':     HotWaterSystemType.BOILER,
    'solar':        HotWaterSystemType.SOLAR,
    'water heat':   HotWaterSystemType.SOLAR,   # "Water Heater" tab → 'solar' type
    'waterheate':   HotWaterSystemType.SOLAR,
    'water-heater': HotWaterSystemType.SOLAR,
}

# Maps Excel fuel type text (lower) → FuelType model value
FUEL_TYPE_MAP = {
    'electricity':        FuelType.ELECTRICITY,
    'natural gas':        FuelType.NATURAL_GAS,
    'natural-gas':        FuelType.NATURAL_GAS,
    'lpg':                FuelType.LPG,
    'diesel':             FuelType.DIESEL,
    'kerosene':           FuelType.KEROSENE,
    'coal':               FuelType.COAL,
    'solar':              FuelType.SOLAR,
    'light fuel oil':     FuelType.LIGHT_FUEL_OIL,
    'light-fuel-oil':     FuelType.LIGHT_FUEL_OIL,
    'heavy fuel oil':     FuelType.HEAVY_FUEL_OIL,
    'heavy-fuel-oil':     FuelType.HEAVY_FUEL_OIL,
    'lignite':            FuelType.LIGNITE,
    'fire wood (log wood)':   FuelType.FIRE_WOOD_LOG,
    'fire-wood-log':          FuelType.FIRE_WOOD_LOG,
    'firewood':               FuelType.FIRE_WOOD_LOG,
    'fire wood (wood chips)': FuelType.FIRE_WOOD_CHIPS,
    'fire-wood-chips':        FuelType.FIRE_WOOD_CHIPS,
    'wood chips':             FuelType.FIRE_WOOD_CHIPS,
    'fire wood (wood pellets)': FuelType.FIRE_WOOD_PELLETS,
    'fire-wood-pellets':      FuelType.FIRE_WOOD_PELLETS,
    'wood pellets':           FuelType.FIRE_WOOD_PELLETS,
    'charcoal':               FuelType.CHAR_COAL,
    'char-coal':              FuelType.CHAR_COAL,
    'char coal':              FuelType.CHAR_COAL,
    'ignite':                 FuelType.IGNITE,
    'none':                   FuelType.NONE,
    'other':                  FuelType.OTHER,
}


def _calc_hws_energy(system_type, power, num, hours, days, weeks, cop_or_eff, fuel_type=''):
    """
    Auto-calculate total annual energy consumption (kWh/year) for hot water systems.

    Heat Pump:   power × num × h × d × w / COP
    Boiler:      power × num × h × d × w / (efficiency% / 100)
    Water Heater (solar): 0
    Water Heater (other): power × num × h × d × w / (efficiency% / 100)

    Returns rounded int or None if inputs are insufficient.
    """
    try:
        p = float(power)
        n = float(num)
        h = float(hours)
        d = float(days)
        w = float(weeks)
        e = float(cop_or_eff)
        if p <= 0 or n <= 0 or h <= 0 or d <= 0 or w <= 0 or e <= 0:
            return None

        base = p * n * h * d * w

        if system_type == HotWaterSystemType.HEAT_PUMP:
            # Divide by COP (dimensionless)
            result = base / e
        elif system_type == HotWaterSystemType.SOLAR and str(fuel_type).lower() == 'solar':
            result = 0
        else:
            # Boiler or Water Heater: divide by (efficiency% / 100).
            #
            # This column is a PERCENTAGE - the manual form asks for 75-95 and
            # caps it at 100 - but the header said only "efficiency level" and
            # the template's own example row carried 3. Dividing by 0.03 turned
            # a 12,600 kWh/yr water heater into 420,000: a plausible figure,
            # 33x too high, from the example value the template taught.
            #
            # The header now says "(%)" and the example says 95. This refuses
            # the rest: no boiler or water heater runs under 10% efficient, so
            # such a number is a unit mistake, not a reading. Returning None
            # leaves the energy blank and visible rather than wrong and
            # convincing.
            if e < 10:
                logger.warning(
                    "Import: hot water efficiency %r is below 10%% - refusing to "
                    "divide by it. The column is a percentage (75-95), not a level.",
                    cop_or_eff,
                )
                return None
            result = base / (e / 100)

        return round(Decimal(str(result)), 3)
    except (ValueError, TypeError):
        return None


# The fuels each hot water type offers on the web form, and the unit it shows
# for a boiler's fuel use. Kept equal to the web form's lists by
# test_africus_template_review (it reads hot-water-system.html).
HWS_FUELS = {
    HotWaterSystemType.HEAT_PUMP: ['electricity'],
    HotWaterSystemType.BOILER: ['electricity', 'natural-gas', 'lpg', 'diesel',
                                'kerosene', 'coal', 'other'],
    HotWaterSystemType.SOLAR: ['electricity', 'natural-gas', 'lpg', 'solar'],
}
BOILER_FUEL_UNITS = {
    'electricity': 'kWh/year',
    'natural-gas': 'm³/year',
    'lpg':         'kg/year',
    'diesel':      'Liters/year',
    'kerosene':    'Liters/year',
    'coal':        'kg/year',
    'other':       'units/year',
}


def _hws_fuel(hws_type, raw):
    """Fuel type text -> code, or (None, reason) when it cannot be used.

    Exact names only (the web label, the code, or the old aliases in
    FUEL_TYPE_MAP). This used to match any shared substring, and a blank cell
    matched the first entry, so a boiler with no fuel given was saved as
    electric. A heat pump offers only electricity, so blank means that.
    """
    key = " ".join(str(raw or "").strip().lower().split())
    allowed = HWS_FUELS.get(hws_type, [])
    if not key:
        if len(allowed) == 1:
            return allowed[0], None
        return None, "Fuel type is required."
    table = dict(FUEL_TYPE_MAP)
    table.update({str(label).lower(): code for code, label in FuelType.choices})
    code = table.get(key)
    if code is None:
        return None, f"'{raw}' is not a fuel BEAT knows."
    if code not in allowed:
        names = ", ".join(str(FuelType(c).label) for c in allowed)
        return None, (f"'{raw}' is not offered for this hot water system on the web form. "
                      f"Choose one of: {names}.")
    return code, None


# --- One sheet for all lighting, one for all hot water (22.12.2026) ----------
# The template used to have a sheet per lighting type (5) and per hot water
# type (3). It now has one of each with a "Type" column, as the web form has
# one dialog with a type picker. Each merged row is rewritten into the old
# per-type layout, so the per-type parsers, checks and calculations are the
# same code for both kinds of file. Older files with separate sheets still
# arrive as before and never pass through here.

MERGED_TAB = 'all'

# Merged lighting columns: room, area, type, fixtures, tubes, wattage, hours,
# days, weeks, sensors, label, stars (the fluorescent sheet's layout).
_LIGHTING_FROM_MERGED = {
    'fluorescent':  list(range(12)),
    'led':          [0, 1, 2, 3, 5, 6, 7, 8, 9, 10, 11],
    'cfl':          [0, 1, 2, 3, 5, 6, 7, 8, 9, 10, 11],
    'incandescent': [0, 1, 2, 3, 5, 6, 7, 8, 9, 10, 11],
    'hid':          [0, 1, 2, 3, 5, 6, 7, 8, 10, 11],   # no sensors on the web form
}

# Merged hot water columns: type, fuel, number, hours, days, weeks, power,
# COP / baseline efficiency, fuel consumption, fuel unit, heat recovery,
# efficiency level.
_HOT_WATER_FROM_MERGED = {
    'heat-pump':    [0, 1, 2, 3, 4, 5, 7, 6, 10, 11],
    'boiler':       [0, 1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 7],
    'water-heater': [0, 1, 2, 3, 4, 5, 6, 10, 11, 7],
}


def _cell_text(row, i):
    v = row[i] if i < len(row) else None
    return '' if v is None else str(v).strip()


def expand_merged_tabs(kind, systems_payload, sheet_label):
    """Split a merged sheet's rows into per-type entries.

    Returns (entries, errors). Entries look like the old per-type ones, plus
    a 'label' naming the sheet row, so errors point at the row people see.
    A row whose type is blank or unknown is refused by name: the type decides
    which columns are read, so there is nothing honest to fall back to.
    """
    out, errors = [], {}
    for entry in systems_payload:
        if _str(entry.get('tab', '')).lower().strip() != MERGED_TAB:
            out.append(entry)
            continue
        for idx, raw in enumerate(entry.get('rows', [])):
            row = list(raw)
            label = f"{sheet_label} row {idx + 1}"
            text = " ".join(_cell_text(row, 2 if kind == 'lighting' else 0).lower().split())
            if kind == 'lighting':
                code = LIGHTING_BULB_TYPE_MAP.get(text)
                tab = next((t for t, codes in LIGHTING_TAB_TYPES.items() if code in codes), None)
                columns = _LIGHTING_FROM_MERGED.get(tab)
            else:
                hws = {str(lbl).lower(): c for c, lbl in HotWaterSystemType.choices}
                hws.update({c: c for c in HotWaterSystemType.values})
                hws.update({'water heater': 'solar', 'heat pump': 'heat-pump'})
                code = hws.get(text)
                tab = {'heat-pump': 'heat-pump', 'boiler': 'boiler', 'solar': 'water-heater'}.get(code)
                columns = _HOT_WATER_FROM_MERGED.get(tab)
            if columns is None:
                field = 'lighting_bulb_type' if kind == 'lighting' else 'type_of_hot_water_system'
                errors[label] = {field: [
                    "Type is required on this sheet: pick it from the list." if not text else
                    f"'{_cell_text(row, 2 if kind == 'lighting' else 0)}' is not a type BEAT knows. "
                    "Pick it from the list."]}
                continue
            out.append({'tab': tab, 'label': label,
                        'rows': [[row[i] if i < len(row) else None for i in columns]]})
    return out, errors


def _hws_baseline_efficiency(given, eff_level):
    """'Baseline efficiency (COP)' for a boiler or water heater.

    The web form asks for it separately (e.g. 0.85) and the template now has
    the column (appended 22.12.2026). When it is blank, the efficiency level
    is used as a fraction: 85 % -> 0.85, the same quantity in the web form's
    form. It used to be copied unconverted (85), so imported records held a
    value 100x the web form's. It is stored for display only; the energy uses
    the efficiency level in both the web form and here.
    """
    if _str(given):
        return _str(given)
    try:
        return str(Decimal(str(eff_level)) / Decimal(100))
    except (InvalidOperation, TypeError, ValueError):
        return eff_level


def _parse_hot_water_rows(hws_type, raw_rows):
    """
    Parse data rows for a single hot water system tab.
    Returns list of dicts ready to pass to HotWaterSystemForm.
    Skips rows where number_of_equipment (col 2) is blank.

    Column layouts (0-based):

    Heat Pump:
      0: type_of_hot_water_system  1: fuel_type  2: number_of_equipment
      3: hours  4: days  5: weeks  6: COP (baseline_efficiency)
      7: power_input  8: heat_recovery  9: equipment_efficiency_level
      (energy auto-calculated)

    Boiler:
      0: type_of_hot_water_system  1: fuel_type  2: number_of_equipment
      3: hours  4: days  5: weeks  6: power_input
      7: total_fuel_consumption  8: fuel_consumption_unit
      9: heat_recovery  10: equipment_efficiency_level
      (energy auto-calculated)

    Water Heater:
      0: type_of_hot_water_system  1: fuel_type  2: number_of_equipment
      3: hours  4: days  5: weeks  6: power_input
      7: heat_recovery  8: equipment_efficiency_level
      (energy auto-calculated)
    """
    results = []

    for raw_row in raw_rows:
        row = list(raw_row) + [None] * 15

        def cell(i):
            v = row[i]
            if v is None:
                return ''
            return str(v).strip()

        # Skip rows without number_of_equipment (col 2)
        num_eq_raw = cell(2)
        if not num_eq_raw:
            continue

        row_data = {}

        # --- System type (from tab) ---
        row_data['type_of_hot_water_system'] = hws_type

        # --- Fuel type (col 1) ---
        fuel_val, fuel_error = _hws_fuel(hws_type, cell(1))
        if fuel_val:
            row_data['fuel_type'] = fuel_val
        else:
            # Read by the import views, which report it against the row.
            row_data['_fuel_error'] = fuel_error

        row_data['number_of_equipment'] = num_eq_raw

        if hws_type == HotWaterSystemType.HEAT_PUMP:
            hours = cell(3)
            days  = cell(4)
            weeks = cell(5)
            cop   = cell(6)
            power = cell(7)
            heat_recovery = cell(8)
            eff_level     = cell(9)

            row_data['operating_hours_per_day']   = hours
            row_data['operating_days_per_week']   = days
            row_data['operating_weeks_per_year']  = weeks
            row_data['baseline_efficiency']        = cop
            row_data['power_input']                = power
            row_data['heat_recovery_system']       = heat_recovery or 'no'
            row_data['equipment_efficiency_level'] = eff_level

            energy = _calc_hws_energy(hws_type, power, num_eq_raw, hours, days, weeks, cop)

        elif hws_type == HotWaterSystemType.BOILER:
            hours    = cell(3)
            days     = cell(4)
            weeks    = cell(5)
            power    = cell(6)
            fuel_cons      = cell(7)
            fuel_cons_unit = cell(8)
            heat_recovery  = cell(9)
            eff_level      = cell(10)

            row_data['operating_hours_per_day']   = hours
            row_data['operating_days_per_week']   = days
            row_data['operating_weeks_per_year']  = weeks
            row_data['power_input']                = power
            if fuel_cons:
                row_data['total_fuel_consumption'] = fuel_cons
            # The web form fills the unit in from the fuel and does not let
            # anyone type it; so does this. The template's column is now
            # marked calculated. An older file's typed unit is ignored.
            del fuel_cons_unit
            if fuel_val in BOILER_FUEL_UNITS:
                row_data['fuel_consumption_unit'] = BOILER_FUEL_UNITS[fuel_val]
            row_data['heat_recovery_system']       = heat_recovery or 'no'
            row_data['equipment_efficiency_level'] = eff_level
            row_data['baseline_efficiency']        = _hws_baseline_efficiency(cell(11), eff_level)

            energy = _calc_hws_energy(hws_type, power, num_eq_raw, hours, days, weeks, eff_level)

        else:
            # Water Heater (solar type)
            hours    = cell(3)
            days     = cell(4)
            weeks    = cell(5)
            power    = cell(6)
            heat_recovery = cell(7)
            eff_level     = cell(8)
            fuel_val_str  = str(row_data.get('fuel_type', '')).lower()

            row_data['operating_hours_per_day']   = hours
            row_data['operating_days_per_week']   = days
            row_data['operating_weeks_per_year']  = weeks
            row_data['power_input']                = power
            row_data['heat_recovery_system']       = heat_recovery or 'no'
            row_data['equipment_efficiency_level'] = eff_level
            row_data['baseline_efficiency']        = _hws_baseline_efficiency(cell(9), eff_level)

            energy = _calc_hws_energy(hws_type, power, num_eq_raw, hours, days, weeks, eff_level,
                                      fuel_type=fuel_val_str)

        if energy is not None:
            row_data['total_energy_consumption_kwh_per_year'] = str(energy)

        results.append(row_data)

    return results


@login_required
@require_http_methods(["POST"])
def import_hot_water_systems(request):
    """
    Process all hot water system tabs from the import template.

    Expects JSON:
    {
        "building_uuid": str,
        "systems": [
            {
                "tab": "heat-pump" | "boiler" | "water-heater",
                "rows": [ [col0, col1, ...], ... ]
            },
            ...
        ]
    }

    Validated through HotWaterSystemForm (same as normal UI).
    All-or-nothing save. Empty tabs are silently skipped.
    """
    import json
    from django.db import transaction

    try:
        data = json.loads(request.body)
    except (ValueError, KeyError):
        return JsonResponse({"success": False, "errors": {"__all__": ["Invalid JSON."]}}, status=400)

    building_uuid_str = _str(data.get("building_uuid"))
    if not building_uuid_str:
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["building_uuid is required."]}},
            status=400,
        )

    try:
        uuid_obj = uuid_lib.UUID(building_uuid_str)
        building = Building.objects.get(uuid=uuid_obj, created_by=request.user)
    except (ValueError, Building.DoesNotExist):
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["Building not found."]}},
            status=404,
        )

    systems_payload, all_errors = expand_merged_tabs(
        'hot_water', data.get("systems", []), "8 Hot water")
    # all_errors starts with the merged sheet's refused rows
    to_save = []

    for tab_entry in systems_payload:
        tab_name = _str(tab_entry.get("tab", "")).lower().strip()
        raw_rows = tab_entry.get("rows", [])

        # Match tab name to a HotWaterSystemType
        hws_type = None
        for key, val in HOT_WATER_TAB_MAP.items():
            if key in tab_name or tab_name in key:
                hws_type = val
                break

        if hws_type is None:
            continue  # unknown tab — skip silently

        parsed_rows = _parse_hot_water_rows(hws_type, raw_rows)

        for row_idx, row_data in enumerate(parsed_rows):
            label = tab_entry.get('label') or f"{tab_entry.get('tab', tab_name)} row {row_idx + 1}"
            missing = web_required_errors('hot_water', row_data)
            form = HotWaterSystemForm(row_data)

            if form.is_valid() and not missing:
                to_save.append(form)
            else:
                all_errors[label] = {
                    field: [str(e) for e in errs]
                    for field, errs in form.errors.items()
                }
                all_errors[label].update(missing)

    if all_errors:
        return JsonResponse({"success": False, "errors": all_errors}, status=400)

    with transaction.atomic():
        for form in to_save:
            system = form.save(commit=False)
            system.building = building
            system.save()

    saved_count = len(to_save)
    logger.info(
        f"Import hot water: {saved_count} system(s) saved for building {building.uuid} by {request.user}"
    )

    return JsonResponse({
        "success": True,
        "saved_count": saved_count,
        "building_uuid": str(building.uuid),
    })


# ---------------------------------------------------------------------------
# Operational Energy Carriers import
# ---------------------------------------------------------------------------

# Maps common EPD name variants (lower) → canonical name used in EPD table
# Handles typos/capitalisation differences in the template
ENERGY_CARRIER_NAME_MAP = {
    'electricity':                   'electricity ',   # trailing space in DB
    'electricity ':                  'electricity ',
    'natural gas':                   'natural gas',
    'lpg':                           'Liquefied petroleum gas (LPG)',
    'liquefied petroleum gas (lpg)': 'Liquefied petroleum gas (LPG)',
    'liquefied petroleum gas':       'Liquefied petroleum gas (LPG)',
    'diesel':                        'diesel',
    'light fuel oil':                'Light fuel oil',
    'heavy fuel oil':                'Heavy fuel oil',
    'kerosene':                      'cerosin',        # DB name is 'cerosin'
    'cerosin':                       'cerosin',
    'coal':                          'coal',
    'lignite':                       'lignite',
    'charcoal':                      'char coal',
    'char coal':                     'char coal',
    'firewood':                      'fire wood (log wood)',
    'fire wood (log wood)':          'fire wood (log wood)',
    'fire wood (wood chips)':        'fire wood (wood chips)',
    'wood chips':                    'fire wood (wood chips)',
    'fire wood (wood pellets)':      'fire wood (wood pellets)',
    'wood pellets':                  'fire wood (wood pellets)',
}

# Valid unit strings for energy carrier EPDs (kWh is the declared unit;
# conversions also allow kg, m3, liter depending on the EPD)
VALID_ENERGY_UNITS = {u.lower() for u in ('kwh', 'kWh', 'kg', 'm3', 'l', 'liter', 'litre')}


def _lookup_energy_carrier_epd(name_raw, country_name=None):
    """
    Look up an operational energy carrier EPD by name (and optionally country).
    Returns (EPD instance, error_string).

    Strategy:
      1. Exact name match (case-insensitive) within operational EPDs for country
      2. Normalised name via ENERGY_CARRIER_NAME_MAP
      3. Case-insensitive contains match
      4. Any country match (if country not specified or not found)
    """
    qs = EPD.objects.filter(
        category__parent__category_id="9.2",
        declared_unit=Unit.KWH,
        type=EPDType.GENERIC,
    ).select_related('country')

    name_lower = name_raw.strip().lower()

    # Try canonical name mapping first
    canonical = ENERGY_CARRIER_NAME_MAP.get(name_lower, name_raw.strip())

    # Build country-filtered and unfiltered querysets
    if country_name:
        qs_country = qs.filter(country__name__iexact=country_name.strip())
    else:
        qs_country = qs

    # 1. Exact match on canonical name + country
    epd = qs_country.filter(name__iexact=canonical).first()
    if epd:
        return epd, None

    # 2. Exact match on original name + country
    epd = qs_country.filter(name__iexact=name_raw.strip()).first()
    if epd:
        return epd, None

    # 3. Case-insensitive contains + country
    epd = qs_country.filter(name__icontains=canonical).first()
    if epd:
        return epd, None

    # 4. Fall back to any country
    epd = qs.filter(name__iexact=canonical).first()
    if epd:
        return epd, None

    epd = qs.filter(name__icontains=canonical).first()
    if epd:
        return epd, None

    return None, f"Energy carrier EPD not found for name '{name_raw}'."


@login_required
@require_http_methods(["POST"])
def import_operational_energy_carriers(request):
    """
    Process the Operational Energy Carriers tab from the import template.

    Expects JSON:
    {
        "building_uuid": str,
        "rows": [ [col0_name, col1_description, col2_quantity, col3_unit], ... ]
    }

    Column layout (0-based):
      0: Name        — EPD name (used to look up the operational EPD)
      1: Description — optional free text
      2: Quantity    — required, positive number
      3: Quantity unit — required, must be a unit accepted by the EPD

    EPD lookup: name match against operational EPDs
    (category__parent__category_id="9.2", declared_unit=kwh, type=generic).
    Existing OperationalProducts for the building are deleted before saving new ones
    (same behaviour as the normal UI).
    """
    import json
    from django.db import transaction

    try:
        data = json.loads(request.body)
    except (ValueError, KeyError):
        return JsonResponse({"success": False, "errors": {"__all__": ["Invalid JSON."]}}, status=400)

    building_uuid_str = _str(data.get("building_uuid"))
    if not building_uuid_str:
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["building_uuid is required."]}},
            status=400,
        )

    try:
        uuid_obj = uuid_lib.UUID(building_uuid_str)
        building = Building.objects.get(uuid=uuid_obj, created_by=request.user)
    except (ValueError, Building.DoesNotExist):
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["Building not found."]}},
            status=404,
        )

    raw_rows = data.get("rows", [])

    if not raw_rows:
        return JsonResponse({"success": True, "saved_count": 0, "building_uuid": str(building.uuid)})

    errors = {}
    to_save = []

    for row_idx, raw_row in enumerate(raw_rows):
        row = list(raw_row) + [None] * 5

        def cell(i):
            v = row[i]
            if v is None:
                return ''
            return str(v).strip()

        name_raw = cell(0)
        description = cell(1)
        quantity_raw = cell(2)
        unit_raw = cell(3).lower()
        # Source datasets often express the unit as an annual RATE in brackets,
        # e.g. "[ kWh/a ]", "[ liter/a ]", "[ kg/a ]". The quantity is already the
        # annual figure, so strip the brackets and the per-annum suffix and keep
        # just the unit itself.
        unit_raw = unit_raw.strip().strip("[]").strip()
        for _suffix in ("/a", "/yr", "/year", "/annum", " per year", " per annum"):
            if unit_raw.endswith(_suffix):
                unit_raw = unit_raw[: -len(_suffix)].strip()
                break

        # Named, like every other section's errors ("led row 1", "ahu row 1").
        # A bare "row 1" here was indistinguishable from the structural
        # importer's "row 1" below - both land in one error panel under the
        # preview - so an energy-carrier problem read as a structural one.
        label = f"energy carrier row {row_idx + 1}"

        if not name_raw:
            continue  # Skip blank rows

        # Validate quantity
        if not quantity_raw:
            errors[label] = {"quantity": ["Quantity is required."]}
            continue
        try:
            quantity = float(quantity_raw)
            if quantity <= 0:
                errors[label] = {"quantity": ["Quantity must be greater than 0."]}
                continue
        except (ValueError, TypeError):
            errors[label] = {"quantity": [f"Invalid quantity: '{quantity_raw}'."]}
            continue

        # Validate unit
        if not unit_raw:
            errors[label] = {"unit": ["Quantity unit is required."]}
            continue

        # Normalise common unit strings
        unit_norm_map = {
            'kwh': 'kwh', 'kilowatt hour': 'kwh', 'kilowatt-hour': 'kwh',
            'kg': 'kg', 'kilogram': 'kg',
            'm3': 'm3', 'm³': 'm3', 'cubic meter': 'm3', 'cubic metre': 'm3',
            # NOTE: BEAT has two distinct litre units - Unit.L ('l') and
            # Unit.LITER ('liter'). Only ('kwh', 'liter') is handled by
            # calculate_impact_operational, and EPD.get_available_units() returns
            # 'liter', so normalise every litre spelling to 'liter'. Mapping to 'l'
            # passed import validation but crashed the building page with
            # "Unsupported combination: declared_unit 'kwh', input_unit 'l'".
            'l': 'liter', 'liter': 'liter', 'litre': 'liter', 'liter ': 'liter',
            'liters': 'liter', 'litres': 'liter',
        }
        unit_norm = unit_norm_map.get(unit_raw, unit_raw)

        # Look up EPD
        # Pass the building's country: energy carriers exist once PER COUNTRY with
        # localised grid/fuel factors (electricity b6: IN 0.705, KH 0.588, VN 0.659,
        # TH 0.475, ID 0.78). Without it the lookup fell back to whichever country
        # came first, so a Cambodian building was billed at India's 0.705 (+20%).
        _country = building.country.name if building.country else None
        epd, epd_error = _lookup_energy_carrier_epd(name_raw, _country)
        if epd_error:
            errors[label] = {"name": [epd_error]}
            continue

        # Validate unit is accepted by this EPD
        available = epd.get_available_units() or {epd.declared_unit}
        available_lower = {str(u).lower() for u in available}
        if unit_norm not in available_lower and unit_raw not in available_lower:
            errors[label] = {
                "unit": [
                    f"Unit '{unit_raw}' is not valid for '{epd.name}'. "
                    f"Accepted: {', '.join(sorted(available_lower))}."
                ]
            }
            continue

        to_save.append({
            "epd": epd,
            "quantity": quantity,
            "input_unit": unit_norm,
            "description": description,
        })

    if errors:
        return JsonResponse({"success": False, "errors": errors}, status=400)

    # The carriers must account for the energy the systems say the building
    # uses, or the building reports two different operational carbon figures.
    #
    # That is not hypothetical. A test import carried 48,000 kWh of carriers
    # against 4,603,164 kWh of modelled systems. The building page headline
    # read 588.0 kgCO2eq/m2 over 50 years, computed from the carriers, while
    # the Systems tab read 1,494.30 kgCO2eq/m2/yr, computed from the systems.
    # Both were correct arithmetic on different inputs, and nothing said so.
    #
    # Compared against entered_systems_kwh, NOT the building's total: the
    # plug-load default and an estimated lift are derived after the file is
    # read, so requiring them would fail every first attempt with a number
    # only BEAT could know.
    #
    # Only kWh carriers are compared. A fuel given in litres or m3 would need
    # a calorific conversion to sit alongside these, and inventing one to make
    # a comparison pass is exactly the kind of guess this importer refuses
    # elsewhere; such a file skips the check and says so in the log.
    carriers_kwh = sum(
        Decimal(str(item["quantity"])) for item in to_save
        if item["input_unit"] == "kwh"
    )
    non_kwh = [item for item in to_save if item["input_unit"] != "kwh"]
    summary = getattr(building, "energy_summary", None)
    entered_systems = Decimal(str(summary.entered_systems_kwh)) if summary else Decimal("0")

    if non_kwh:
        logger.info(
            "Import energy carriers: %s carrier(s) are not in kWh, so the "
            "energy cross-check is skipped for building %s",
            len(non_kwh), building.uuid,
        )
    elif to_save and entered_systems > 0:
        tolerance = entered_systems * ENERGY_CARRIER_TOLERANCE
        if abs(carriers_kwh - entered_systems) > tolerance:
            pct = (carriers_kwh - entered_systems) / entered_systems * 100
            logger.warning(
                "Import energy carriers: %s kWh against %s kWh of systems "
                "(%.1f%%) for building %s - refusing",
                carriers_kwh, entered_systems, pct, building.uuid,
            )
            # Name the systems that make up the target. A bare total leaves
            # the user to work out which sheet is responsible, and when the
            # carriers come in BELOW the systems the breakdown is the only way
            # to see which one is larger than the bill that should contain it.
            parts = [
                ("Cooling", summary.cooling_kwh),
                ("Ventilation", summary.ventilation_kwh),
                ("Lighting", summary.lighting_kwh),
                ("Hot water", summary.hot_water_kwh),
            ]
            if not summary.lift_energy_is_estimated:
                parts.append(("Lift & escalator", summary.lift_escalator_kwh))
            if summary.plug_load_basis == "metered":
                parts.append(("Plug & equipment", summary.plug_load_kwh))
            breakdown = "; ".join(
                "{0} {1:,.0f}".format(name, Decimal(str(value)))
                for name, value in parts if value
            )
            return JsonResponse({"success": False, "errors": {
                "energy carriers": {"quantity": [
                    "The energy carriers total {carriers:,.0f} kWh/yr but the "
                    "systems in this file use {systems:,.0f} kWh/yr - a "
                    "difference of {pct:+.0f}%. They must agree within "
                    "{tol:.0f}% before the building can be imported, or it "
                    "would report two different operational carbon figures. "
                    "The systems are: {breakdown}. "
                    "BEAT's own lift and plug-load estimates are NOT counted "
                    "here - enter a real figure for either and it joins this "
                    "total.".format(
                        carriers=carriers_kwh, systems=entered_systems, pct=pct,
                        tol=ENERGY_CARRIER_TOLERANCE * 100, breakdown=breakdown,
                    )
                ]}
            }}, status=400)

    with transaction.atomic():
        # Replace existing operational products (same as normal UI behaviour)
        OperationalProduct.objects.filter(building=building).delete()
        for item in to_save:
            OperationalProduct.objects.create(
                building=building,
                epd=item["epd"],
                quantity=item["quantity"],
                input_unit=item["input_unit"],
                description=item["description"],
            )

    saved_count = len(to_save)
    logger.info(
        f"Import energy carriers: {saved_count} product(s) saved for building {building.uuid} by {request.user}"
    )

    return JsonResponse({
        "success": True,
        "saved_count": saved_count,
        "building_uuid": str(building.uuid),
    })


# ---------------------------------------------------------------------------
# Structural Components import (By Component)
# ---------------------------------------------------------------------------

# The component names the import template offers, mapped to the categories that
# replaced them when migration 0046 consolidated the taxonomy from 19 to 14.
#
# That migration is on qa and on heroku/main, so the consolidated names have
# been live since July 2026 - but the template still offers the old ones, and
# so does every file anyone has saved from it. 11 of the template's own 13
# example structural rows named a category that no longer exists: only
# Foundation and Columns still resolved, the first by the plural rule below
# and the second because its name did not change.
#
# Taken from docs/taxonomy_mapping.md, which drove the migration, rather than
# guessed from the names - "Beams" merging into "Beams & Slabs" together with
# Slabs and Upper Floors is a decision recorded there, not something the
# strings tell you.
_LEGACY_CATEGORY_NAMES = {
    "basement":                       "Basement & Retaining Walls",
    "beams":                          "Beams & Slabs",
    "slabs":                          "Beams & Slabs",
    "upper floors":                   "Beams & Slabs",
    "intermediate floor construction": "Beams & Slabs",
    "bottom floor construction":      "Ground Floor",
    "roof construction":              "Roof",
    "staircases and ramps":           "Staircases & Ramps",
    "exterior walls":                 "External Walls",
    "interior walls":                 "Internal Walls & Partitions",
    "window frames":                  "Windows",
    "window glazing":                 "Windows",
    "door frames":                    "Doors",
    "floor finish":                   "Finishes",
    "floor insulation":               "Insulation",
    "roof insulation":                "Insulation",
    "wall insulation":                "Insulation",
}


# Construction techniques the template offers, mapped to the ones migration
# 0046 left behind. 42 of the 90 in its dropdown no longer exist.
#
# Keyed on the CATEGORY as well as the name, because the same old string means
# different things in different places: "In-Situ Reinforced Concrete Slab" was
# renamed under Basement but kept under Roof, and "Aluminium" exists only under
# Windows and Doors.
#
# Built against the live catalogue, NOT from docs/taxonomy_mapping.md alone.
# That spec is a draft and the migration did not follow all of it: it proposed
# dropping the "Frame —" and "Glazing —" prefixes on Windows, and they were
# kept. Mapping "Single Glazing" to the spec's "Single Glazing" rather than the
# catalogue's "Glazing — Single" would have left all nine Windows techniques
# unresolved while looking correct. Every target below is checked by
# test_import_technique_map.py against AssemblyCategoryTechnique.
#
# The migration's 13 deliberate drops are deliberately ABSENT. A row naming one
# imports without a classification, as it does today, rather than being
# refused: the material, quantity and carbon are all still good, and only the
# technique label is missing.
_EM_DASH = "—"

_LEGACY_TECHNIQUE_NAMES = {
    ("Beams & Slabs", "precast concrete double tee floor units"): "Precast Concrete Double Tee Units",
    ("Beams & Slabs", "thin precast concrete deck and composite in-situ slab"): "Thin Precast Concrete Deck & Composite In-Situ Slab",

    ("Roof", "thin precast concrete deck and composite in-situ slab"): "Thin Precast Concrete Deck & Composite In-Situ Slab",
    ("Roof", "steel (zinc or galvanized iron) sheets on steel rafters"): "Metal Sheets on Steel Rafters",
    ("Roof", "steel (zinc or galvanized iron) sheets on timber rafters"): "Metal Sheets on Timber Rafters",

    ("Foundations", "pcc for footings"): "Plain Cement Concrete (PCC) Footings",
    # Not a migration rename - the template and the catalogue were always
    # worded differently. Precast concrete foundations are reinforced by
    # definition and Foundations has no other precast option.
    ("Foundations", "precast concrete foundations"): "Precast Reinforced Concrete Foundations",

    ("Basement & Retaining Walls", "pre-cast concrete"): "Precast Concrete",

    ("Staircases & Ramps", "in-situ reinforced concrete staircases and ramps"): "In-Situ Reinforced Concrete",

    ("External Walls", "cored (with holes) bricks with internal & external plaster"): "Cored Bricks with Internal & External Plaster",
    ("External Walls", "aluminum profile cladding"): "Aluminium Profile Cladding",

    ("Internal Walls & Partitions", "cored (with holes) bricks with plaster both sides"): "Cored Bricks with Plaster Both Sides",
    ("Internal Walls & Partitions", "in-situ reinforced wall"): "In-Situ Reinforced Concrete Wall",
    ("Internal Walls & Partitions", "cement fiber boards on metal studs"): "Cement Fibre Boards on Metal Studs",

    # Both spellings merge into one frame, per the spec (combined 83 uses).
    ("Windows", "aluminium windows"): "Frame " + _EM_DASH + " Aluminium",
    ("Windows", "aluminum"): "Frame " + _EM_DASH + " Aluminium",
    ("Windows", "ventillators"): "Frame " + _EM_DASH + " Ventilators",
    ("Windows", "single glazing"): "Glazing " + _EM_DASH + " Single",
    ("Windows", "double glazing"): "Glazing " + _EM_DASH + " Double",
    ("Windows", "triple glazing"): "Glazing " + _EM_DASH + " Triple",

    # Likewise for doors (combined 433 uses).
    ("Doors", "aluminium doors"): "Aluminium",
    ("Doors", "aluminum"): "Aluminium",
    ("Doors", "aluminum clad timber"): "Aluminium Clad Timber",
    ("Doors", "re-use of existing door frames"): "Re-use of Existing Doors",

    ("Finishes", "stones and tiles"): "Stone & Tiles",
    ("Finishes", "woods"): "Timber Flooring",
    ("Finishes", "others"): "Other Floor Finishes",
    ("Finishes", "granites"): "Granite",
    ("Finishes", "paint and coatings"): "Paint & Coatings",
    ("Finishes", "surface preparation and treatments"): "Surface Preparation & Treatments",

    ("Insulation", "polystyrene"): "Polystyrene (EPS/XPS)",
    ("Insulation", "polyurethane"): "Polyurethane (PIR)",
    # The spec merged the two width variants into one.
    ("Insulation", "air gap <100mm wide"): "Air Gap",
    ("Insulation", "air gap >100mm wide"): "Air Gap",

    ("Miscellaneous", "lintel, sunshade and sill beam"): "Lintel, Sunshade & Sill Beam",
    ("Miscellaneous", "construction chemical"): "Construction Chemicals",
}


def _resolve_technique_name(category, raw_name):
    """The catalogue name for a technique as the template spells it.

    Returns the name to look up, which is `raw_name` unchanged when it needs no
    translation. The caller still decides what to do when the lookup misses.
    """
    name = " ".join((raw_name or "").split())
    if not name or category is None:
        return name
    return _LEGACY_TECHNIQUE_NAMES.get((category.name, name.lower()), name)


def _get_structural_category_map():
    """Build a lower-cased name → AssemblyCategory lookup, queried fresh each call.

    Current names win; the legacy names above are only filled in where they do
    not collide with one, so renaming a category back would not be shadowed.
    """
    cat_map = {}
    for cat in AssemblyCategory.objects.all():
        cat_map[cat.name.lower().strip()] = cat
        if cat.name.endswith('s'):
            cat_map[cat.name[:-1].lower().strip()] = cat
        else:
            cat_map[(cat.name + 's').lower().strip()] = cat

    by_name = {c.name.lower().strip(): c for c in AssemblyCategory.objects.all()}
    for old, new in _LEGACY_CATEGORY_NAMES.items():
        cat = by_name.get(new.lower())
        if cat is not None and old not in cat_map:
            cat_map[old] = cat
    return cat_map


# Maps Excel "Dimension" column (lower) → AssemblyDimension value
DIMENSION_MAP = {
    'area':   AssemblyDimension.AREA,
    'length': AssemblyDimension.LENGTH,
    'mass':   AssemblyDimension.MASS,
    'volume': AssemblyDimension.VOLUME,
    'pieces': AssemblyDimension.PCS,
    'pcs':    AssemblyDimension.PCS,
}

# Maps Excel "Units" column (lower) → Unit model value
STRUCTURAL_UNIT_MAP = {
    'm2':  Unit.M2, 'm²': Unit.M2, 'sq m': Unit.M2, 'sqm': Unit.M2,
    'm3':  Unit.M3, 'm³': Unit.M3, 'cu m': Unit.M3, 'cum': Unit.M3,
    'm':   Unit.M,
    'kg':  Unit.KG,
    'ton': Unit.TON, 'tones': Unit.TON, 'tonnes': Unit.TON,
    'pcs': Unit.PCS, 'pieces': Unit.PCS,
}


# ---------------------------------------------------------------------------
# Curated EPD name mapping (template name -> catalogue EPD)
# ---------------------------------------------------------------------------
# Source templates use their own material wording, which often has no exact
# counterpart in the BEAT catalogue. Rather than letting a fuzzy score silently
# pick a material (which directly changes the carbon result), the agreed
# mappings live in a reviewable CSV next to this code.
SKIP_MATERIAL = object()  # sentinel: row deliberately carries no material

_EPD_ALIAS_PATH = os.path.join(
    settings.BASE_DIR, "pages", "scripts", "import_mapping", "epd_alias.csv"
)
_EPD_ALIAS_CACHE = None


def _load_epd_aliases():
    """Load the alias CSV into {(template_name_lower, country_lower): row}."""
    global _EPD_ALIAS_CACHE
    if _EPD_ALIAS_CACHE is not None:
        return _EPD_ALIAS_CACHE
    aliases = {}
    try:
        with open(_EPD_ALIAS_PATH, newline="", encoding="utf-8-sig") as fh:
            rows = [ln for ln in fh if not ln.lstrip().startswith("#")]
        for row in csv.DictReader(rows):
            tname = (row.get("template_name") or "").strip().lower()
            if not tname:
                continue
            aliases[(tname, (row.get("country") or "").strip().lower())] = {
                "action": (row.get("action") or "map").strip().lower(),
                "epd_name": (row.get("epd_name") or "").strip(),
                "note": (row.get("note") or "").strip(),
            }
    except FileNotFoundError:
        logger.warning("EPD alias file not found at %s", _EPD_ALIAS_PATH)
    _EPD_ALIAS_CACHE = aliases
    return aliases


def _alias_for(name, country):
    """Country-specific alias wins; blank-country row is the wildcard."""
    a = _load_epd_aliases()
    n, c = (name or "").strip().lower(), (country or "").strip().lower()
    return a.get((n, c)) or a.get((n, ""))


# Which of the seven efficiency metrics the template's figure is stated in.
#
# The template has ONE column headed "EER/ISEER/COP" and the importer never
# set efficiency_metric, so every imported air conditioner was stored as COP
# whatever the user actually had. All 351 air conditioners in production are
# on `cop`, which is the signature of that rather than of the stock.
#
# It is a 3.4x error where it bites. Thailand's EGAT No.5 label states EER in
# Btu/h per watt - the No.5 threshold is >= 11.60 - and stored as COP 11.60
# that machine appears 3.4 times more efficient than it is, so its energy
# comes out 3.4 times too low. Indonesia and Vietnam label CSPF, India ISEER.
#
# An optional column now names the metric. Blank keeps the old behaviour, so
# every file that imported before still imports and still means COP.
_METRIC_ALIASES = {
    "cop": "cop",
    "eer": "eer", "eer btu": "eer", "eer btu/h per w": "eer",
    "eer btu/h.w": "eer", "eer (btu/h per w)": "eer",
    "eer w/w": "eer_ww", "eer ww": "eer_ww", "eer (w/w)": "eer_ww",
    "iseer": "iseer", "cspf": "cspf",
    "seer": "seer", "seer w/w": "seer",
    "seer btu": "seer_btu", "seer (btu/h per w)": "seer_btu",
}


def _efficiency_metric(raw):
    """Template text -> stored metric key. Blank or unknown means COP.

    Also accepts the web form's labels ("ISEER - seasonal (W/W)"), which the
    template's dropdown offers from 22.12.2026. Unknown text still falls back
    to COP: test_import_metric_and_country pins that decision, so it is left
    for its owner to revisit (a dropdown now makes unknown text rare).
    """
    from pages.models.building_operation.air_conditioning import EfficiencyMetric

    def norm(text):
        return " ".join(str(text or "").strip().lower()
                        .replace("·", " ").replace("-", " ").split())
    key = norm(raw)
    if not key:
        return "cop"
    if key in _METRIC_ALIASES:
        return _METRIC_ALIASES[key]
    for code, label in EfficiencyMetric.choices:
        if key in (norm(code), norm(label)):
            return code
    return "cop"


# Returned as the "error" slot when a match was only possible by using another
# country's EPD. Not an error - the row imports - but the localised GWP is the
# wrong one, so the preview marks it for review.
def _shortest_contains(qs, name, country):
    """The shortest catalogue name containing `name`, optionally in `country`.

    "Contains" matching picked whichever row the database happened to return
    first, so "Reinforced concrete" resolved to "Glass reinforced concrete" -
    a thin cladding product with a completely different carbon factor - purely
    because the query string is a substring of it. The shortest containing
    name is the least elaborated one and therefore the closest to what was
    asked for; an exact match is shortest of all.
    """
    f = qs.filter(name__icontains=name)
    if country:
        f = f.filter(country__name__iexact=country)
    names = [n for n in f.values_list("name", flat=True)[:200]
             if not _changes_material(name, n)]
    if not names:
        return None
    best = min(names, key=lambda n: (len(n), n.lower()))
    return f.filter(name__iexact=best).first()


CROSS_COUNTRY = "__cross_country__"


def _lookup_structural_epd(epd_name_raw, country_name_raw):
    """
    Look up a structural (non-operational) EPD by name and country.
    Returns (EPD instance, error_string).
    Tries exact, then case-insensitive, then country-agnostic matches.
    """
    qs = EPD.objects.exclude(
        category__parent__category_id="9.2"
    ).exclude(declared_unit=Unit.KWH)

    name = epd_name_raw.strip()
    country = country_name_raw.strip()

    # 0. Curated alias table — an explicit human decision always wins over
    #    automatic matching.
    alias = _alias_for(name, country)
    if alias:
        if alias["action"] == "skip":
            logger.info("Import: material %r skipped by alias table (%s)", name, alias["note"])
            return SKIP_MATERIAL, None
        target = alias["epd_name"]
        # Many generic EPDs exist once PER COUNTRY (localised GWP, e.g. steel rebar:
        # India 2.60, Indonesia 2.52, Vietnam 2.46, Cambodia 2.42, Thailand 2.37).
        # Always prefer the row's own country so the localised factor is used;
        # only fall back to any country when that country has no such EPD.
        epd = None
        if country:
            epd = (qs.filter(name__iexact=target, country__name__iexact=country).first()
                   or qs.filter(name__icontains=target, country__name__iexact=country).first())
        if not epd:
            epd = qs.filter(name__iexact=target).first() or qs.filter(name__icontains=target).first()
        if epd:
            logger.warning(
                "Import alias: %r (%s) -> %r [%s] (curated mapping)",
                name, country or "no country", epd.name, epd.country,
            )
            return epd, None
        logger.error("Alias target EPD %r not found in catalogue (for %r)", target, name)

    # 1. Exact name + country
    epd = qs.filter(name__iexact=name, country__name__iexact=country).first()
    if epd:
        return epd, None

    # 2. Exact name only
    #
    # An exact name match can still be another country's EPD. A dummy BoQ
    # naming "Ready-mix concrete C25/30" for a Cambodian building matched the
    # GERMAN EPD of that name and reported nothing, because this step returns
    # before any country is considered. Flagged like the looser steps below.
    epd = qs.filter(name__iexact=name).first()
    if epd:
        if country and epd.country and epd.country.name.lower() != country.lower():
            logger.warning("Import: %r (%s) exact-matched an EPD from %s",
                           name, country, epd.country.name)
            return epd, CROSS_COUNTRY
        return epd, None

    # 3. Name contains + country
    #
    # Country is pinned here, but "contains" can still land on a different
    # material: "Reinforced concrete" is a substring of "Glass reinforced
    # concrete", which is a thin cladding product, not structural concrete.
    # Prefer the shortest match - the least elaborated name is the closest to
    # what was asked for - rather than whichever row the database returns
    # first.
    epd = _shortest_contains(qs, name, country)
    if epd:
        return epd, None

    # 4. Name contains only
    #
    # This is the step that crosses borders. The catalogue carries LOCALISED
    # GWP per country - steel rebar is India 2.60, Indonesia 2.52, Vietnam
    # 2.46, Cambodia 2.42, Thailand 2.37 - so matching another country's EPD
    # uses the wrong factor. Over a sample of 100 plausible material names
    # across the five countries, 37 resolved to a different country's EPD: an
    # Indian AAC block to a German product, Indian cement to a Vietnamese one.
    #
    # The fallback stays, because refusing would flag a third of every import.
    # But the caller is told, so the row can be shown for review instead of
    # succeeding silently.
    # 4a. Fuzzy within the row's own country, BEFORE crossing a border.
    #
    # Ordering matters more than it looks. "AAC block" has no Cambodian name
    # containing it, so the contains-any-country step below used to return the
    # GERMAN "AAC block and AAC Blocks for Floor Plates" - while Cambodia's own
    # "Autoclaved aerated concrete (AAC) solid blocks" sat unexamined. The
    # localised GWP is the whole point of the per-country catalogue, so a
    # confident same-country match beats a better string elsewhere.
    if country:
        in_country = qs.filter(country__name__iexact=country)
        candidates = list(in_country.values_list("name", flat=True)[:5000])
        best, score, reason = _fuzzy_epd_pick(name, candidates)
        if best:
            epd = in_country.filter(name__iexact=best).first()
            if epd:
                logger.warning(
                    "Import fuzzy-matched structural EPD %r -> %r (score %.2f, own country %s)",
                    name, best, score, country,
                )
                return epd, None
        if reason == "ambiguous":
            # The material IS in this country - we just cannot tell WHICH of
            # several it is. "Portland cement OPC 43" sits between India's
            # Ordinary Portland, Portland Composite and Portland Pozzolana
            # cements, which are three different products with three different
            # factors. Falling through from here used to cross the border and
            # take Vietnam's, so a careful refusal at home was overridden by a
            # careless grab abroad. Stop instead and let the user pick.
            logger.warning(
                "Import: %r (%s) is ambiguous within its own country - refusing",
                name, country,
            )
            return None, (
                f"'{name}' matches more than one {country} EPD closely "
                f"(score {score:.2f}). Pick the right one rather than letting "
                f"the import guess."
            )

    epd = _shortest_contains(qs, name, None)
    if epd:
        if country and epd.country and epd.country.name.lower() != country.lower():
            logger.warning("Import: %r (%s) matched an EPD from %s",
                           name, country, epd.country.name)
            return epd, CROSS_COUNTRY
        return epd, None

    # 5. Fuzzy fallback — templates abbreviate or reword EPD names
    #    (e.g. "TMT Steel bars (Fe 550)" vs the catalogue's "TMT Bars").
    #    A plain similarity ratio is unsafe here: "TMT Steel bars (Fe 550)" scores
    #    0.52 against the correct "TMT Bars" but 0.46 against the WRONG "Steel Plates",
    #    so a low cutoff would silently substitute the wrong material and corrupt the
    #    carbon result. Instead we require a DISTINCTIVE (rare) shared token — a word
    #    that appears in few catalogue names, like "tmt" or "rebar" — plus decent token
    #    coverage, plus a clear margin over the runner-up. Every match is logged.
    for scope_qs, scope_label in (
        (qs.filter(country__name__iexact=country), country),
        (qs, "any country"),
    ):
        if not country and scope_label != "any country":
            continue
        candidates = list(scope_qs.values_list("name", flat=True)[:5000])
        best, score, _reason = _fuzzy_epd_pick(name, candidates)
        if best:
            epd = scope_qs.filter(name__iexact=best).first()
            if epd:
                logger.warning(
                    "Import fuzzy-matched structural EPD %r -> %r (score %.2f, scope %s)",
                    name, best, score, scope_label,
                )
                if country and epd.country and epd.country.name.lower() != country.lower():
                    return epd, CROSS_COUNTRY
                return epd, None

    return None, f"Structural EPD not found for name '{name}' (country: '{country}')."


MAX_PLAUSIBLE_LAYERS = 5   # ⚠️ ASSUMPTION - see parse_structural_rows


def parse_structural_rows(raw_rows, header=None):
    """Read 'Structural Components - By Comp' rows into assemblies.

    Returns (assemblies, errors, warnings). Nothing is written. Shared by the
    import dialog and the admin API, so both read a file the same way: they
    had drifted apart (the API skipped the share-of-mass conversion, so mass
    and volume components it imported stored raw amounts as percentages).
    """
    cat_map = _get_structural_category_map()
    errors = {}
    # The template from 22.12.2026 asks the Building Part before the component,
    # as the web form does, and Sourcing and Waste % after each material. Such
    # rows are rewritten into the older layout below, with the three extra
    # values read first. Without a header the older layout is assumed.
    header = header or []
    with_part = str((list(header) + [None, None])[1] or '').strip().lower().startswith('building part')
    # Rows that imported but used another country's EPD. Not a failure -
    # the row is saved - but the localised carbon factor is the wrong one,
    # so the response says which rows to check.
    warnings = {}

    # We group rows into assemblies.
    # Each new non-blank Building Component starts a new assembly.
    # Within an assembly, each row is one material (EPD).
    assemblies_to_create = []  # list of dicts
    current_assembly = None

    for row_idx, raw_row in enumerate(raw_rows):
        row = list(raw_row) + [None] * 17
        part_raw = None
        if with_part:
            part_raw = row[1]
            row = [row[0]] + row[2:]

        def cell(i):
            v = row[i]
            if v is None:
                return ''
            return str(v).strip()

        sourcing_raw = cell(12) if with_part else ''
        waste_raw    = cell(13) if with_part else ''
        comp_raw   = cell(1)
        tech_raw   = cell(2)
        dim_raw    = cell(3)
        qty_raw    = cell(4)
        unit_raw   = cell(5)
        comment    = cell(6)
        title      = cell(0)

        epd_name   = cell(8)
        epd_country= cell(9)
        epd_qty    = cell(10)
        epd_unit   = cell(11)

        label = f"structural row {row_idx + 1}"

        # Separator row: Building Component present but no material data → end of group
        if comp_raw and not tech_raw and not qty_raw:
            current_assembly = None
            continue

        # New assembly: row has Building Component + Dimension + Quantity
        if comp_raw and qty_raw:
            # Resolve category
            cat = cat_map.get(comp_raw.lower().strip())
            if cat is None:
                errors[label] = {"building_component": [f"Unknown building component '{comp_raw}'."]}
                current_assembly = None
                continue
            if with_part:
                part_error = resolve_building_part(part_raw, cat)
                if part_error:
                    errors[label] = {"building_part": [part_error]}
                    current_assembly = None
                    continue

            # Resolve dimension
            dim_val = DIMENSION_MAP.get(dim_raw.lower().strip())
            if not dim_val:
                errors[label] = {"dimension": [f"Unknown dimension '{dim_raw}'."]}
                current_assembly = None
                continue

            # Validate assembly quantity
            try:
                asm_qty = float(qty_raw)
                if asm_qty <= 0:
                    raise ValueError
            except (ValueError, TypeError):
                errors[label] = {"quantity": [f"Invalid quantity '{qty_raw}'."]}
                current_assembly = None
                continue

            # Resolve assembly unit
            asm_unit = STRUCTURAL_UNIT_MAP.get(unit_raw.lower())
            if not asm_unit:
                errors[label] = {"unit": [f"Unknown unit '{unit_raw}'."]}
                current_assembly = None
                continue

            current_assembly = {
                "title":      title or comp_raw,
                "category":   cat,
                "technique_name": tech_raw,
                "dimension":  dim_val,
                "quantity":   asm_qty,
                "unit":       asm_unit,
                "comment":    comment,
                "materials":  [],
            }
            assemblies_to_create.append(current_assembly)

        # Material row: has EPD name and quantity (col 8+)
        if epd_name and epd_qty:
            if current_assembly is None:
                errors[label] = {"epd": ["Material row found without a preceding assembly row."]}
                continue

            # Validate material quantity
            try:
                mat_qty = float(epd_qty)
                if mat_qty <= 0:
                    raise ValueError
            except (ValueError, TypeError):
                errors[label] = {"epd_quantity": [f"Invalid material quantity '{epd_qty}'."]}
                continue

            sourcing, sourcing_error = parse_sourcing(sourcing_raw)
            waste_rate, waste_error = parse_waste_percent(waste_raw)
            if sourcing_error or waste_error:
                errors[label] = {k: [v] for k, v in (("sourcing", sourcing_error),
                                                      ("waste", waste_error)) if v}
                continue

            # Look up EPD
            epd, epd_error = _lookup_structural_epd(epd_name, epd_country)
            if epd is SKIP_MATERIAL:
                # Row deliberately carries no material (e.g. "No Insulation").
                # Contributes zero carbon — skip without raising an error.
                continue
            # CROSS_COUNTRY is a warning, not a failure. The row imports with
            # another country's localised GWP, which is wrong but better than
            # refusing a third of every file - 37 of 100 plausible material
            # names resolve across a border. Treating it as an error here
            # would have rejected all of them.
            cross_country = epd_error is CROSS_COUNTRY
            if epd_error and not cross_country:
                errors[label] = {"epd_name": [epd_error]}
                continue
            if cross_country:
                warnings.setdefault(label, []).append(
                    f"'{epd_name}' matched an EPD from "
                    f"{epd.country.name if epd.country else 'another country'} "
                    f"rather than {epd_country}; its localised carbon factor "
                    f"differs. Check this material.")

            # Derive the correct input_unit from the assembly dimension (same logic as UI)
            from pages.views.assembly.epd_dimension_info import get_epd_dimension_info
            _, expected_unit = get_epd_dimension_info(current_assembly["dimension"], epd.declared_unit)

            # Area component, per-m2 material: the amount is a NUMBER OF LAYERS.
            # The old template example entered the area here (240 layers of tile
            # on a 240 m2 floor), and 107 production materials in 61 buildings
            # carry more than 5 layers, mostly exactly 100 or the area
            # (22.12.2026). Warned, not refused: a real build-up can have
            # several layers.
            # ⚠️ ASSUMPTION: more than 5 layers is the threshold for the warning.
            if (expected_unit == Unit.UNKNOWN and epd.declared_unit == Unit.M2
                    and mat_qty > MAX_PLAUSIBLE_LAYERS):
                warnings.setdefault(label, []).append(
                    f"'{epd_name}' is entered as {epd_qty} layers. On an Area component "
                    f"a per-m2 material is the number of layers (usually 1), not the "
                    f"area or a percentage. Check this material.")

            current_assembly["materials"].append({
                "epd":      epd,
                "quantity": mat_qty,
                "unit":     expected_unit,
                "sourcing_scenario": sourcing,
                "waste_rate": waste_rate,
            })

    # Remove assemblies that ended up with no materials
    assemblies_to_create = [a for a in assemblies_to_create if a["materials"]]

    # Normalize share-of-mass / share-of-volume materials. For mass/volume
    # assemblies get_epd_dimension_info assigns input_unit=PERCENT, but the template
    # provides each material's raw mass/volume, not a 0-100 share. Convert each to a
    # percentage of the assembly total so the shares sum to 100 (the carbon calc
    # requires this; storing raw values as 'percent' produced shares of thousands of
    # percent that were silently skipped). The material's absolute amount still comes
    # from the assembly quantity x share, so this preserves the mass/volume ratios.
    for a in assemblies_to_create:
        pct = [m for m in a["materials"] if m["unit"] == Unit.PERCENT]
        total = sum(Decimal(str(m["quantity"])) for m in pct)
        if pct and total > 0:
            shares = [[m, (Decimal(str(m["quantity"])) / total * Decimal("100")).quantize(Decimal("0.01"))]
                      for m in pct]
            residual = Decimal("100") - sum(s for _, s in shares)
            if residual != 0:
                largest = max(range(len(shares)), key=lambda i: shares[i][1])
                shares[largest][1] += residual
            for m, s in shares:
                m["quantity"] = s

    return assemblies_to_create, errors, warnings


def save_structural_assemblies(assemblies_to_create, user, building):
    """Write parsed assemblies. Call inside transaction.atomic(). Returns the count."""
    # Resolve technique → classification for each assembly
    # (AssemblyCategoryTechnique links category + technique; used as StructuralProduct.classification)
    from pages.models.assembly import AssemblyTechnique

    saved_count = 0
    for asm_data in assemblies_to_create:
        # Resolve technique (optional)
        classification = None
        if asm_data["technique_name"]:
            try:
                technique = AssemblyTechnique.objects.get(
                    name__iexact=_resolve_technique_name(
                        asm_data["category"], asm_data["technique_name"]
                    )
                )
                classification = AssemblyCategoryTechnique.objects.filter(
                    category=asm_data["category"],
                    technique=technique,
                ).first()
            except AssemblyTechnique.DoesNotExist:
                # Still create the assembly, but say so.
                #
                # This used to be a bare `pass`. Migration 0046 renamed and
                # merged techniques alongside the categories, and the
                # template still offers the old names: 42 of the 90 in its
                # dropdown no longer exist, including "Stones and Tiles",
                # which its own example row uses. Every one of those
                # imported with classification = None and said nothing.
                #
                # The carbon figure is unaffected - that comes from the EPD
                # and the quantity - so this is lost metadata rather than a
                # wrong number, which is why it went unnoticed. The mapping
                # is not applied here because the spec's technique table
                # carries merges and drops, not only renames, and guessing
                # at those would put a wrong technique on the record
                # silently. See docs/import_technique_mismatches.md.
                logger.warning(
                    "Import: construction technique %r is not in the "
                    "catalogue - assembly saved without a classification",
                    asm_data["technique_name"],
                )

        # Create Assembly
        assembly = Assembly.objects.create(
            created_by=user,
            name=asm_data["title"],
            comment=asm_data["comment"],
            dimension=asm_data["dimension"],
            mode=AssemblyMode.CUSTOM,
            is_boq=False,
            is_template=False,
            public=False,
            draft=False,
        )

        # Create StructuralProduct records
        for mat in asm_data["materials"]:
            StructuralProduct.objects.create(
                epd=mat["epd"],
                assembly=assembly,
                quantity=mat["quantity"],
                input_unit=mat["unit"],
                classification=classification,
                sourcing_scenario=mat.get("sourcing_scenario"),
                waste_rate=mat.get("waste_rate"),
            )

        # Link assembly to building
        from pages.models.building import BuildingAssembly
        BuildingAssembly.objects.create(
            building=building,
            assembly=assembly,
            quantity=asm_data["quantity"],
            reporting_life_cycle=50,
        )

        saved_count += 1

    return saved_count


@login_required
@require_http_methods(["POST"])
def import_structural_components(request):
    """
    Process the 'Structural Components - By Component' tab from the import template.

    The sheet has a two-row header:
      Row 1 (col 0-6):  Title | Building Component | Construction Technique |
                         Dimension | Quantity | Units | Comment
      Row 1 (col 8-11): Added Materials header (ignored)
      Row 2 (col 8-11): EPD Name | Country | Quantity | Units  ← added materials sub-header

    Data starts from row 3 (0-indexed row 2).
    Each data row carries:
      col 0:  Title         (optional label)
      col 1:  Building Component  (→ AssemblyCategory)
      col 2:  Construction Technique  (→ AssemblyTechnique, optional)
      col 3:  Dimension     (→ AssemblyDimension)
      col 4:  Quantity
      col 5:  Units
      col 6:  Comment       (optional)
      col 8:  EPD Name      (Added Material)
      col 9:  Country       (Added Material country)
      col 10: Quantity      (Added Material quantity)
      col 11: Units         (Added Material unit)

    Multiple consecutive rows with the same Building Component + Technique
    represent multiple materials for the same assembly. A blank col 2 + 3 + 4
    row signals a section break (skip it).

    Expects JSON:
    {
        "building_uuid": str,
        "rows": [ [col0..col16], ... ]   (data rows only, headers stripped by JS)
    }

    All-or-nothing save (atomic). Each assembly gets one BuildingAssembly record.
    """
    import json
    from django.db import transaction

    try:
        data = json.loads(request.body)
    except (ValueError, KeyError):
        return JsonResponse({"success": False, "errors": {"__all__": ["Invalid JSON."]}}, status=400)

    building_uuid_str = _str(data.get("building_uuid"))
    if not building_uuid_str:
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["building_uuid is required."]}},
            status=400,
        )

    try:
        uuid_obj = uuid_lib.UUID(building_uuid_str)
        building = Building.objects.get(uuid=uuid_obj, created_by=request.user)
    except (ValueError, Building.DoesNotExist):
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["Building not found."]}},
            status=404,
        )

    raw_rows = data.get("rows", [])
    if not raw_rows:
        return JsonResponse({"success": True, "saved_count": 0, "building_uuid": str(building.uuid)})

    assemblies_to_create, errors, warnings = parse_structural_rows(raw_rows, data.get("header"))
    if errors:
        return JsonResponse({"success": False, "errors": errors}, status=400)

    if not assemblies_to_create:
        return JsonResponse({"success": True, "saved_count": 0, "building_uuid": str(building.uuid)})

    with transaction.atomic():
        saved_count = save_structural_assemblies(assemblies_to_create, request.user, building)

    logger.info(
        f"Import structural: {saved_count} assembly(ies) saved for building {building.uuid} by {request.user}"
    )

    return JsonResponse({
        "success": True,
        "warnings": warnings,
        "saved_count": saved_count,
        "building_uuid": str(building.uuid),
    })


# ---------------------------------------------------------------------------
# Bill of Quantities sheet
# ---------------------------------------------------------------------------
#
# Africus review, 11.11.2026, item 3.1: real BoQs list materials for the whole
# structure - all the ready-mix concrete, all the rebar - not split into
# foundations, columns, beams and slabs, so the By-Component sheet cannot take
# them. BEAT's web UI already has a BoQ path (Assembly.is_boq, 1,305 BoQ
# components live on 22.12.2026). This sheet feeds the same records.
#
# One row = one material:
#   col 0: BoQ group          optional; rows with the same group become one
#                             BoQ entry, blank rows go to "Bill of Quantities"
#   col 1: Work description   optional; kept as the material's description
#   col 2: Building component required -> AssemblyCategory
#   col 3: Construction technique optional
#   col 4: EPD name           required
#   col 5: Country            required, as the component sheet
#   col 6: Quantity           required, > 0, ABSOLUTE amount (not a share)
#   col 7: Unit               required; must be a unit the EPD can be given in

# --- Building Part, sourcing and waste, as the web form asks them -------------
# Added 22.12.2026. The web form asks a Building Part before the component
# (AssemblyCategory.family) and, per material, "Transport & waste (A4-A5)":
# Sourcing (Auto / Local / National / Imported) and Waste %. The import
# template had none of them, so every imported material took the defaults.
# These mirror the web form's save rules (building_step_structural.py and
# upfront.py): sourcing must be one of the three or blank, waste is a
# percentage stored as a fraction.

def resolve_building_part(part_raw, category):
    """Check the Building Part against the component. Returns an error or None.

    The part is required, as on the web form, and the component must belong
    to it. The message names the right part, so the fix is one cell.
    """
    from pages.models.assembly import AssemblyFamily
    family = getattr(category, "family", "") or ""
    belongs = str(AssemblyFamily(family).label) if family else ""
    text = " ".join(str(part_raw or "").strip().lower().split())
    if not text:
        hint = f" '{category.name}' belongs to '{belongs}'." if belongs else ""
        return "Building Part is required, as on the web form." + hint
    codes = {str(label).lower(): code for code, label in AssemblyFamily.choices}
    codes.update({code: code for code in AssemblyFamily.values})
    code = codes.get(text)
    if code is None:
        names = ", ".join(str(label) for _, label in AssemblyFamily.choices)
        return f"'{part_raw}' is not a Building Part. Choose one of: {names}."
    if family and code != family:
        return (f"'{category.name}' belongs to '{belongs}', not '{AssemblyFamily(code).label}'. "
                "Pick the component from the Building Part's list.")
    return None


SOURCING_CHOICES = {"auto": None, "local": "local", "national": "national", "imported": "imported"}


def parse_sourcing(raw):
    """'Local' / 'National' / 'Imported' / blank or 'Auto' -> (code or None, error)."""
    text = " ".join(str(raw or "").strip().lower().split())
    if not text:
        return None, None
    if text in SOURCING_CHOICES:
        return SOURCING_CHOICES[text], None
    return None, f"Sourcing '{raw}' is not one of: Auto, Local, National, Imported."


def parse_waste_percent(raw):
    """Waste % (0-100, '5' or '5%') -> (fraction or None, error). Blank = auto."""
    text = str(raw or "").strip().rstrip("%").strip()
    if not text:
        return None, None
    try:
        pct = Decimal(text)
    except (InvalidOperation, ValueError):
        return None, f"Waste '{raw}' is not a number."
    if pct < 0 or pct > 100:
        return None, f"Waste {raw} is outside 0-100 %."
    return pct / Decimal(100), None


BOQ_DEFAULT_GROUP = "Bill of Quantities"

BOQ_UNIT_MAP = dict(STRUCTURAL_UNIT_MAP, **{
    't': Unit.TON, 'tonne': Unit.TON, 'tons': Unit.TON,
    'piece': Unit.PCS, 'nos': Unit.PCS,
    'l': Unit.L, 'litre': Unit.L, 'liter': Unit.L,
})


def _boq_unit_for_epd(unit, quantity, epd):
    """Return (unit, quantity, error) in a unit this EPD accepts.

    A BoQ row is checked against the same list the web UI offers for the EPD
    (EPD.get_available_units). The one conversion made here is tonnes <-> kg,
    which is exact. Anything else is refused with the units that would work,
    rather than converted with a density nobody entered.
    """
    allowed = set(epd.get_available_units())
    if unit in allowed:
        return unit, quantity, None
    if unit == Unit.TON and Unit.KG in allowed:
        return Unit.KG, quantity * Decimal("1000"), None
    if unit == Unit.KG and Unit.TON in allowed:
        return Unit.TON, quantity / Decimal("1000"), None
    return None, None, (
        "'%s' cannot be given in %s. Use one of: %s."
        % (epd.name, unit, ", ".join(sorted(str(u) for u in allowed)))
    )


def boq_layout_is_web(header):
    """True for the template from 22.12.2026, which asks what the web form's
    BoQ dialog asks: BoQ name, Comment, Building Part, Building Component,
    EPD name, Country, Quantity, Unit, Sourcing, Waste %. The older layout
    (BoQ group, Work description, component, technique, ...) is read as
    before; without a header the older layout is assumed."""
    first = str((list(header or []) + [None])[0] or '').strip().lower()
    return first.startswith('boq name')


def _parse_boq_rows(raw_rows, header=None):
    """Turn BoQ sheet rows into groups of materials.

    Returns (groups, errors, warnings). `groups` keeps the order the groups
    first appear in, each {"name": str, "comment": str, "materials": [...]}.
    Nothing is written here, so the caller can refuse the whole sheet on any
    error.
    """
    web_layout = boq_layout_is_web(header)
    from pages.models.assembly import AssemblyTechnique

    cat_map = _get_structural_category_map()
    groups = {}
    errors = {}
    warnings = {}

    for row_idx, raw_row in enumerate(raw_rows):
        row = list(raw_row) + [None] * 8

        def cell(i):
            v = row[i]
            return '' if v is None else str(v).strip()

        part_raw = sourcing_raw = waste_raw = comment = ''
        if web_layout:
            group, comment, part_raw, comp_raw = cell(0), cell(1), cell(2), cell(3)
            description, tech_raw = '', ''
            epd_name, country, qty_raw, unit_raw = cell(4), cell(5), cell(6), cell(7)
            sourcing_raw, waste_raw = cell(8), cell(9)
        else:
            group, description, comp_raw, tech_raw = cell(0), cell(1), cell(2), cell(3)
            epd_name, country, qty_raw, unit_raw = cell(4), cell(5), cell(6), cell(7)

        if not any((comp_raw, epd_name, qty_raw)):
            continue  # blank or description-only line

        label = f"BoQ row {row_idx + 1}"
        row_errors = {}

        if web_layout and not group:
            row_errors["boq_name"] = ["BoQ name is required, as on the web form. "
                                      "Rows with the same name become one BoQ."]

        category = cat_map.get(comp_raw.lower()) if comp_raw else None
        if category is None:
            row_errors["building_component"] = [
                f"Unknown building component '{comp_raw}'." if comp_raw
                else "Choose a building component."]
        elif web_layout:
            part_error = resolve_building_part(part_raw, category)
            if part_error:
                row_errors["building_part"] = [part_error]

        sourcing, sourcing_error = parse_sourcing(sourcing_raw)
        if sourcing_error:
            row_errors["sourcing"] = [sourcing_error]
        waste_rate, waste_error = parse_waste_percent(waste_raw)
        if waste_error:
            row_errors["waste"] = [waste_error]

        try:
            quantity = Decimal(qty_raw)
            if quantity <= 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            row_errors["quantity"] = [f"Invalid quantity '{qty_raw}'."]
            quantity = None

        unit = BOQ_UNIT_MAP.get(unit_raw.lower()) if unit_raw else None
        if unit is None:
            row_errors["unit"] = [f"Unknown unit '{unit_raw}'." if unit_raw
                                  else "Choose a unit."]

        epd = None
        if not epd_name:
            row_errors["epd_name"] = ["Choose a material (EPD name)."]
        else:
            epd, epd_error = _lookup_structural_epd(epd_name, country)
            if epd is SKIP_MATERIAL:
                continue
            if epd_error is CROSS_COUNTRY:
                warnings.setdefault(label, []).append(
                    f"'{epd_name}' matched an EPD from "
                    f"{epd.country.name if epd.country else 'another country'} "
                    f"rather than {country}; its localised carbon factor "
                    f"differs. Check this material.")
            elif epd_error:
                row_errors["epd_name"] = [epd_error]
                epd = None

        if epd is not None and unit is not None and quantity is not None:
            unit, quantity, unit_error = _boq_unit_for_epd(unit, quantity, epd)
            if unit_error:
                row_errors["unit"] = [unit_error]

        if row_errors:
            errors[label] = row_errors
            continue

        # Same rule as the web UI: the classification is the component plus
        # the technique, and a component on its own is a valid classification.
        classification = None
        if tech_raw:
            technique = AssemblyTechnique.objects.filter(
                name__iexact=_resolve_technique_name(category, tech_raw)).first()
            if technique is not None:
                classification = AssemblyCategoryTechnique.objects.filter(
                    category=category, technique=technique).first()
            if classification is None:
                warnings.setdefault(label, []).append(
                    f"Construction technique '{tech_raw}' does not belong to "
                    f"'{category.name}'; saved without a technique.")
        if classification is None:
            classification = AssemblyCategoryTechnique.objects.filter(
                category=category, technique__isnull=True).first()

        name = group or BOQ_DEFAULT_GROUP
        groups.setdefault(name, {"name": name, "comment": "", "materials": []})
        if comment and not groups[name]["comment"]:
            groups[name]["comment"] = comment   # the BoQ's comment, as on the web form
        groups[name]["materials"].append({
            "epd": epd,
            "quantity": quantity,
            "unit": unit,
            "description": description or None,
            "classification": classification,
            "sourcing_scenario": sourcing,
            "waste_rate": waste_rate,
        })

    return list(groups.values()), errors, warnings


@login_required
@require_http_methods(["POST"])
def import_boq(request):
    """Save the 'Bill of Quantities (BoQ)' sheet as BoQ components.

    Expects JSON {"building_uuid": str, "rows": [[col0..col7], ...]}, header
    row already removed. All-or-nothing, like every other import step.
    Each group becomes one Assembly(is_boq=True) linked to the building with
    quantity 1, which is what the web UI's BoQ editor saves.
    """
    import json
    from django.db import transaction
    from pages.models.building import BuildingAssembly

    try:
        data = json.loads(request.body)
    except (ValueError, KeyError):
        return JsonResponse({"success": False, "errors": {"__all__": ["Invalid JSON."]}}, status=400)

    try:
        building = Building.objects.get(
            uuid=uuid_lib.UUID(_str(data.get("building_uuid"))), created_by=request.user)
    except (ValueError, Building.DoesNotExist):
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["Building not found."]}}, status=404)

    groups, errors, warnings = _parse_boq_rows(data.get("rows") or [], data.get("header"))
    if errors:
        return JsonResponse({"success": False, "errors": errors}, status=400)

    with transaction.atomic():
        for group in groups:
            assembly = Assembly.objects.create(
                created_by=request.user,
                name=group["name"],
                comment=group.get("comment") or None,
                mode=AssemblyMode.CUSTOM,
                is_boq=True,
                is_template=False,
                public=False,
                draft=False,
            )
            for mat in group["materials"]:
                StructuralProduct.objects.create(
                    epd=mat["epd"],
                    assembly=assembly,
                    quantity=mat["quantity"],
                    input_unit=mat["unit"],
                    description=mat["description"],
                    classification=mat["classification"],
                    sourcing_scenario=mat["sourcing_scenario"],
                    waste_rate=mat["waste_rate"],
                )
            BuildingAssembly.objects.create(
                building=building, assembly=assembly,
                quantity=1, reporting_life_cycle=50,
            )

    logger.info("Import BoQ: %s group(s) saved for building %s by %s",
                len(groups), building.uuid, request.user)
    return JsonResponse({
        "success": True,
        "warnings": warnings,
        "saved_count": len(groups),
        "building_uuid": str(building.uuid),
    })


# ---------------------------------------------------------------------------
# Cancel import — delete the partially created building
# ---------------------------------------------------------------------------

@login_required
@require_http_methods(["POST"])
def cancel_import(request):
    """
    Delete a partially created building when the user cancels the import.
    Only deletes the building if it belongs to the requesting user.
    """
    import json
    try:
        data = json.loads(request.body)
    except (ValueError, KeyError):
        return JsonResponse({"success": False}, status=400)

    building_uuid_str = _str(data.get("building_uuid"))
    if not building_uuid_str:
        return JsonResponse({"success": True})  # Nothing to clean up

    try:
        uuid_obj = uuid_lib.UUID(building_uuid_str)
        building = Building.objects.get(uuid=uuid_obj, created_by=request.user)

        # Delete certification file from storage
        if building.certification_file:
            building.certification_file.delete(save=False)

        # Delete all BoQ files from storage
        for boq in building.boq_files.all():
            boq.file.delete(save=False)

        building.delete()
        logger.info(f"Import cancelled: building {building_uuid_str} deleted by {request.user}")
    except (ValueError, Building.DoesNotExist):
        pass  # Already gone or never existed — that's fine

    return JsonResponse({"success": True})


# ---------------------------------------------------------------------------
# Existing dialog views (unchanged)
# ---------------------------------------------------------------------------

def view_import_dialog(request):
    return render(request, "pages/home/import-dialog/import-dialog.html")


def view_initial_import_dialog(request):
    return render(request, "pages/home/import-dialog/initial-dialog.html")


def view_import_building_step(request, step_id):
    logger.debug(f"Received request for import building step: {step_id}")
    context = {}
    if step_id == "step-upload":
        # One file, filled in as a worked example. A blank template and a
        # separate example were tried and only raised the question of which
        # one to open; the dialog now says to type over the example instead.
        #
        # The file is built on download from the live catalogue (see
        # pages/import_template.py), so its EPD, room-type and technique
        # dropdowns match what this BEAT will accept.
        context["import_template_url"] = reverse("import_template_download")
    return render(request, f"pages/home/import-dialog/{step_id}.html", context)


@login_required
@require_http_methods(["GET"])
def import_template_download(request):
    """Serve the import template, generated from the catalogue as it is now."""
    from django.http import HttpResponse
    from pages.import_template import build_import_template, template_filename

    response = HttpResponse(
        build_import_template(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{template_filename()}"'
    return response


# ---------------------------------------------------------------------------
# Tab 1 — Building Name & Location
# ---------------------------------------------------------------------------

@login_required
@require_http_methods(["POST"])
def import_building_name_location(request):
    """
    Process Tab 1 (Building Name and Location) from the import template.

    Expects multipart/form-data or JSON with fields:
      building_name, address, country, region (required), city,
      longitude (optional), latitude (optional),
      building_uuid (optional — if re-submitting to update)

    Returns JSON with building_uuid on success, or field errors.
    """
    import json

    # Support both JSON and form-data payloads
    if request.content_type and "application/json" in request.content_type:
        try:
            data = json.loads(request.body)
        except (ValueError, KeyError):
            return JsonResponse({"success": False, "errors": {"__all__": ["Invalid JSON."]}}, status=400)
    else:
        data = request.POST.dict()

    errors = {}

    building_name = _str(data.get("building_name"))
    address = _str(data.get("address"))
    country_name = _str(data.get("country"))
    region_name = _str(data.get("region"))
    city_name = _str(data.get("city"))
    longitude = data.get("longitude") or None
    latitude = data.get("latitude") or None
    building_uuid = _str(data.get("building_uuid"))

    # --- Required field checks ---
    if not building_name:
        errors["building_name"] = "Building name is required."
    if not address:
        errors["address"] = "Address is required."

    # --- Country validation ---
    country, country_err = _resolve_country(country_name)
    if country_err:
        errors["country"] = country_err

    # --- Region (required, as on the web form) ---
    region = None
    if country:
        region, region_err = _resolve_region(region_name, country)
        if region_err:
            errors["region"] = region_err

    # --- City ---
    city = None
    if country:
        city, city_err = _resolve_city(city_name, country, region)
        if city_err:
            errors["city"] = city_err
    elif not city_name:
        errors["city"] = "City is required."

    if errors:
        return JsonResponse({"success": False, "errors": errors}, status=400)

    # --- Parse coordinates ---
    try:
        longitude = float(longitude) if longitude else None
    except (ValueError, TypeError):
        longitude = None
    try:
        latitude = float(latitude) if latitude else None
    except (ValueError, TypeError):
        latitude = None

    # --- Save or update building ---
    if building_uuid:
        try:
            uuid_obj = uuid_lib.UUID(building_uuid)
            building = Building.objects.get(uuid=uuid_obj, created_by=request.user)
            building.name = building_name
            building.street = address
            building.country = country
            building.region = region
            building.city = city
            building.longitude = longitude
            building.latitude = latitude
            building.save()
        except (ValueError, Building.DoesNotExist):
            return JsonResponse(
                {"success": False, "errors": {"__all__": ["Invalid building UUID."]}},
                status=400,
            )
    else:
        building = Building.objects.create(
            name=building_name,
            street=address,
            country=country,
            region=region,
            city=city,
            longitude=longitude,
            latitude=latitude,
            created_by=request.user,
            # Defaults — will be updated in Tab 2
            climate_zone=None,
            total_floor_area=100,
            reference_period=50,
        )

    logger.info(f"Import Tab 1: building {building.uuid} saved by {request.user}")

    return JsonResponse({
        "success": True,
        "building_uuid": str(building.uuid),
    })


# ---------------------------------------------------------------------------
# Tab 2 — Building Details
# ---------------------------------------------------------------------------

def _set_document_files(building, file_type, intent, new_files):
    """Save drawings or BoQ files the way the web form does (building_step_files).

    intent "yes": files given replace that type's old files and the status is
    UPLOADED; no files means AVAILABLE_PENDING, the web form's "upload later".
    intent "no": that type's files are removed and the status NOT_AVAILABLE.
    Returns the status to store.
    """
    DocStatus = Building.DocumentStatus
    old = building.boq_files.filter(file_type=file_type)
    if intent and new_files:
        for f in old:
            try:
                if os.path.isfile(f.file.path):
                    os.remove(f.file.path)
            except Exception:
                pass
            f.delete()
        for f in new_files:
            BuildingBoQFile.objects.create(
                building=building, file=f, original_filename=f.name, file_type=file_type)
        return DocStatus.UPLOADED
    if intent:
        return DocStatus.UPLOADED if old.exists() else DocStatus.AVAILABLE_PENDING
    for f in old:
        try:
            if os.path.isfile(f.file.path):
                os.remove(f.file.path)
        except Exception:
            pass
        f.delete()
    return DocStatus.NOT_AVAILABLE


def apply_building_details(building, data, files, validate_file):
    """Validate and save sheet 2 (Building Details). Returns an errors dict.

    The one implementation behind both the import dialog
    (import_building_details) and the admin API
    (BuildingImportDetailsView). They were two copies of the same 150 lines;
    each new web-form field would otherwise have had to be added twice, and
    the copies drift (AGENTS.md rule 3).

    Fields follow the web form's Building Details page: building type and
    sub-type, seismic zone, climate, assessment period, construction year,
    total and conditioned floor area, floors above and below ground, the
    annual energy total from bills, and the three yes/no questions
    (certification, design drawings, BoQ). Nothing is saved if anything is
    wrong.
    """
    errors = {}
    country = building.country

    cat_subcat, err = _resolve_building_type(
        data.get("building_type"), data.get("building_subtype"), country)
    if err:
        errors["building_type"] = err

    seismic_zone, err = _resolve_seismic_zone(data.get("seismic_zone"), country)
    if err:
        errors["seismic_zone"] = err

    climate_value, err = _resolve_climate(data.get("climate_type"))
    if err:
        errors["climate_type"] = err

    def number(key, label, cast, required=False, minimum=None, maximum=None, positive=False):
        raw = _str(data.get(key))
        if not raw:
            if required:
                errors[key] = f"{label} is required."
            return None
        try:
            value = cast(float(raw)) if cast is int else Decimal(raw)
        except (ValueError, TypeError, InvalidOperation):
            errors[key] = f"{label} must be a number."
            return None
        if positive and value <= 0:
            errors[key] = f"{label} must be greater than zero."
        elif minimum is not None and value < minimum:
            errors[key] = f"{label} must be at least {minimum}."
        elif maximum is not None and value > maximum:
            errors[key] = f"{label} must be at most {maximum}."
        return value

    assessment_period = number("assessment_period", "Assessment period", int, required=True, positive=True)
    total_floor_area = number("total_floor_area", "Total floor area", Decimal, required=True, positive=True)
    conditioned_floor_area = number("conditioned_floor_area", "Conditioned floor area", Decimal, minimum=0)
    construction_year = number("construction_year", "Construction year", int)
    # Same limits as the model's validators.
    floors_above_ground = number("floors_above_ground", "Floors above ground", int, minimum=0, maximum=1000)
    floors_below_ground = number("floors_below_ground", "Floors below ground", int, minimum=0, maximum=100)
    bill_total_kwh = number("bill_total_kwh", "Total annual energy consumption from bills", Decimal, minimum=0)

    has_certification = _bool_from_excel(data.get("has_certification", "no"))
    # A file from the older template answers drawings and BoQ in one column;
    # the dialog then sends the same answer for both. An API caller that
    # sends no drawings answer leaves the drawings as they are.
    drawings_given = "has_design_drawings" in data
    has_drawings = _bool_from_excel(data.get("has_design_drawings", "no"))
    has_boq = _bool_from_excel(data.get("has_boq", "no"))

    # Files are optional, as on the web form: "Yes" without a file is saved
    # as available, upload pending, and the file can be added there later.
    cert_file = files.get("certification_file") if has_certification else None
    drawing_files = files.getlist("design_drawing_files") if has_drawings else []
    boq_files = files.getlist("boq_files") if has_boq else []
    for label, key, group in (("Certification file", "certification_file", [cert_file] if cert_file else []),
                              ("Design drawing", "design_drawing_files", drawing_files),
                              ("BoQ file", "boq_files", boq_files)):
        for f in group:
            msg = validate_file(f)
            if msg:
                errors[key] = f"{label} '{f.name}': {msg}"
                break

    if errors:
        return errors

    building.category = cat_subcat
    building.climate_zone = climate_value
    building.reference_period = assessment_period
    building.total_floor_area = total_floor_area
    if seismic_zone is not None:
        building.seismic_zone = seismic_zone
    if conditioned_floor_area is not None:
        building.cond_floor_area = conditioned_floor_area
    if construction_year is not None:
        building.construction_year = construction_year
    if floors_above_ground is not None:
        building.floors_above_ground = floors_above_ground
    if floors_below_ground is not None:
        building.floors_below_ground = floors_below_ground

    building.has_certification = has_certification
    if cert_file or (not has_certification and building.certification_file):
        if building.certification_file:
            try:
                if os.path.isfile(building.certification_file.path):
                    os.remove(building.certification_file.path)
            except Exception:
                pass
        building.certification_file = cert_file or None

    if drawings_given:
        building.design_drawings_status = _set_document_files(
            building, BuildingBoQFile.FILE_TYPE_DRAWING, has_drawings, drawing_files)
    building.boq_status = _set_document_files(
        building, BuildingBoQFile.FILE_TYPE_BOQ, has_boq, boq_files)
    building.save()

    if bill_total_kwh is not None:
        # Same store as the web form (add_building_steps): the metered total,
        # from which plug and equipment loads are derived by difference.
        from pages.models.building_operation.energy_summary import EnergySummary
        summary, _ = EnergySummary.objects.get_or_create(building=building)
        summary.total_override_kwh = bill_total_kwh
        summary.save(update_fields=["total_override_kwh"])
    return {}


@login_required
@require_http_methods(["POST"])
def import_building_details(request):
    """Process Tab 2 (Building Details). See apply_building_details."""
    building_uuid_str = request.POST.get("building_uuid", "").strip()
    if not building_uuid_str:
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["building_uuid is required."]}},
            status=400,
        )
    try:
        building = Building.objects.get(uuid=uuid_lib.UUID(building_uuid_str), created_by=request.user)
    except (ValueError, Building.DoesNotExist):
        return JsonResponse(
            {"success": False, "errors": {"__all__": ["Building not found."]}},
            status=404,
        )

    from pages.views.building.building_step_files import _validate_file
    errors = apply_building_details(building, request.POST, request.FILES, _validate_file)
    if errors:
        return JsonResponse({"success": False, "errors": errors}, status=400)

    logger.info(f"Import Tab 2: building {building.uuid} details saved by {request.user}")

    return JsonResponse({
        "success": True,
        "building_uuid": str(building.uuid),
    })