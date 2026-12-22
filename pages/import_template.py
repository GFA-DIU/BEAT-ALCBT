"""Build the Excel import template on download, from the live catalogue.

Why it is generated rather than served as a static file
--------------------------------------------------------
Africus reviewed the template on 11.11.2026 and found it out of step with the
web UI in ways a static file cannot avoid: material names that do not match the
EPD catalogue (item 3.2), room names that do not match BEAT's room types (1.2),
construction techniques retired by migration 0046 still in the dropdowns, and
no way to tell required columns from optional ones (1.1). Every one of those
lists lives in the database and changes there, so the file is now assembled
from it each time someone downloads it.

`static/docs/import-template.xlsx` stays the base: its sheets, headers and
worked example are what people already know. This module edits a copy:

- every dropdown is rebuilt from the database (building types, climate types,
  countries, components, techniques per component, room types, EPDs per
  country, units, yes/no);
- header colours mean one thing: green required, grey optional, blue
  calculated by BEAT;
- the cassette AC moves from a ventilation sheet to a cooling sheet with
  refrigerant columns (item 2.1.1);
- the "Type of cooling system" column the VRF and chiller sheets carried, and
  the other four AC sheets did not, is removed (item 2.2.1); the importer
  still reads files that have it;
- the fan coil and exhaust fan power column is relabelled per unit, in W,
  which is how the importer has always read it;
- a "Bill of Quantities (BoQ)" sheet is added (item 3.1);
- a "Read me" sheet explains all of the above.

openpyxl cannot keep the base file's own x14 dropdowns: it drops them on load.
That is why every dropdown is rebuilt here rather than edited.
"""
import datetime
import io
import os
import re
from copy import copy

from django.conf import settings
from openpyxl import load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.cell.cell import MergedCell
from openpyxl.utils import get_column_letter, quote_sheetname
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.hyperlink import Hyperlink

from pages.views.building.import_building import (  # noqa: E402
    SEISMIC_ZONES_INDIA as SEISMIC_INDIA, SEISMIC_ZONES_OTHER as SEISMIC_OTHER)

BASE_TEMPLATE = os.path.join(settings.BASE_DIR, "static", "docs", "import-template.xlsx")

LISTS_SHEET = "Lists"
EPD_SHEET = "EPD list"
PLACES_SHEET = "Place and type lists"
LOCATION_SHEET = "Building Name and Location"
DETAILS_SHEET = "Building Details"

# Sheet 2, in the order and wording of the web form's Building Details page.
# (header, comment). The import dialog finds each column by a word in its
# header (import-dialog.html, readFirstRow), so the words it looks for -
# 'building type', 'building sub-type', 'seismic', 'climate', 'from bills',
# 'certification', 'design drawings', 'bill of quantities' - must stay.
DETAILS_COLUMNS = [
    ("Building name or Code (for your reference, not imported)",
     "BEAT takes the name from the first sheet."),
    ("Building type", "Pick the country on the first sheet first: the list follows it. India has its own types; the other countries share one list. Turns red if it does not match the country."),
    ("Building sub-type", "Pick the building type first: the list follows it."),
    ("Seismic Zone / Risk Level (Optional)",
     "India: Zone II to Zone V. Other countries: Low, Moderate, High, Very High."),
    ("Area climate type", None),
    ("Assessment period (years)", None),
    ("Construction year (Optional)", None),
    ("Total floor area (m2)", None),
    ("Conditioned floor area (m2) (Optional)", None),
    ("Number of floors above ground (Optional)", None),
    ("Number of floors below ground (Optional)", None),
    ("Total annual energy consumption from bills (kWh/yr) (Optional)",
     "Your total annual energy from bills. Used to work out plug and equipment loads."),
    ("Has the green building certification process been completed? (Default No)",
     "If Yes, the import lets you upload the certificate, now or later."),
    ("Do you have design drawings available to upload? (Default No)",
     "If Yes, the import lets you upload them, now or later."),
    ("Do you have a Bill of Quantities (BoQ) available to upload? (Default No)",
     "If Yes, the import lets you upload it, now or later. To import the "
     "quantities themselves, use the 'Bill of Quantities (BoQ)' sheet."),
]
README_SHEET = "Read me"
BOQ_SHEET = "Bill of Quantities (BoQ)"
CASSETTE_SHEET = "Cooling System - Cassette AC"

# Rows that carry dropdowns. The worked example stops well before this.
LAST_ROW = 300

FILL_REQUIRED = PatternFill("solid", fgColor="92D050")
FILL_OPTIONAL = PatternFill("solid", fgColor="D9D9D9")
FILL_CALCULATED = PatternFill("solid", fgColor="BDD7EE")

FAN_POWER_LABEL = "Power input per unit (W)"

# Which columns are required, by sheet. A header is required when it starts
# with one of these (case and line breaks ignored). Taken from what BEAT
# actually refuses without, not from the old colours:
#   - sheets 1-3: the checks the import dialog runs before it continues;
#   - system sheets: the fields the Django form marks required, plus the
#     inputs the importer needs to compute what the form requires (AHU and
#     DOAS power comes from air flow x efficiency, for instance).
# A sheet itself is optional: these apply to a row once you fill one in.
REQUIRED = {
    "Building Name and Location": [
        "building name", "address", "country", "region", "city"],
    # The web form's starred fields. Construction year and conditioned floor
    # area have no star there, so they are optional here too. The three yes/no
    # questions are starred on the web but default to No, and a blank cell
    # imports as No, so nothing is refused for leaving them empty.
    "Building Details": [
        "building type", "building sub-type", "area climate type",
        "assessment period", "total floor area"],
    "Operational Schedule and Temper": [
        "number of residents", "annual operating schedule",
        "room heating temperature", "room cooling temperature",
        "renewable energy installation", "building smart system"],
    # Green = starred on the web form. Some starred fields have a default the
    # web form fills in (age-based leakage, COP, kW, No, the sheet's lighting
    # type). They are green too, decided 22.12.2026, and their header says
    # what a blank cell becomes; a blank still imports with that default.
    "_ac": [
        "year of installation", "type of refrigerants",
        "refrigerant quantity", "cooling capacity", "cooling capacity unit",
        "number of units", "number of outdoor units", "baseline leakage factor",
        "annual operating schedule", "eer/iseer/cop", "efficiency metric"],
    "Cooling System - PackagedDuctab": [
        "system sub-type", "year of installation", "type of refrigerants",
        "refrigerant quantity", "cooling capacity", "cooling capacity unit",
        "number of units", "baseline leakage factor",
        "annual operating schedule", "eer/iseer/cop", "efficiency metric"],
    "_chiller": [
        "year of installation", "type of refrigerants",
        "refrigerant quantity", "total cooling load", "number of units",
        "baseline leakage factor", "annual operating schedule",
        "baseline cooling efficiency", "installation of variable speed",
        "installation of heat recovery"],
    "_vent_computed_power": [
        "total number of units", "baseline efficiency", "air flow rate",
        "air flow rate unit", "annual operating schedule",
        "installation of variable speed", "installation of demand"],
    "_vent_unit_power": ["total number of units", FAN_POWER_LABEL.lower(),
                         "annual operating schedule"],
    "_lighting": [
        "room type", "area of room", "type of lighting system",
        "total number of fixtures", "wattage per", "number of tubes",
        "annual operating schedule", "installation of sensors"],
    "Lighting System": [
        "room type", "area of room", "type of lighting system",
        "total number of fixtures", "wattage per", "annual operating schedule",
        "installation of sensors"],
    "Hot water System": [
        "type of hot water system", "fuel type", "number of hot water",
        "system operating schedule", "hot water system power input", "cop / baseline",
        "installation of heat recovery", "baseline hot water system"],
    "Lift & Escalator System": ["number of lifts", "installation of lift regenerative",
                                "installation of vvvf"],
    # "Type of hot water system" is set by the sheet and is not required.
    "Hot water System - Heat Pump Wa": [
        "fuel type", "number of hot water",
        "system operating schedule", "coefficient of performance",
        "installation of heat recovery", "baseline hot water system"],
    "Hot water System - Boiler": [
        "fuel type", "number of hot water", "system operating schedule",
        "hot water system power input", "installation of heat recovery",
        "baseline hot water system"],
    "_hot_water": [
        "fuel type", "number of hot water", "system operating schedule",
        "hot water system power input", "installation of heat recovery",
        "baseline hot water system"],
    "Operational Energy Carriers": ["energy carrier", "annual quantity", "unit"],
    # Title, Building Part, Building Component and Dimension are starred on the
    # web form. Title has a default (the component's name).
    "Structural Components - By Comp": [
        "title", "building part", "building component", "dimension", "quantity", "units",
        "epd name", "country"],
    BOQ_SHEET: ["boq name", "building part", "building component", "epd name", "country",
                "quantity", "unit"],
}

SHEET_GROUP = {
    "Cooling System - Window air con": "_ac",
    "Cooling System - Split air cond": "_ac",
    CASSETTE_SHEET: "_ac",
    "Cooling System - Variable refri": "_ac",
    "Chiller System - Water cooled c": "_chiller",
    "Chiller System - Air cooled chi": "_chiller",
    "Ventilation System - AHU": "_vent_computed_power",
    "Ventilation System - DOAS": "_vent_computed_power",
    "Ventilation System - Fan Coil": "_vent_unit_power",
    "Ventilation - Exhaust Fan": "_vent_unit_power",
    "Lighting System - LED": "_lighting",
    "Lighting System - Fluorescent": "_lighting",
    "Lighting System - CFL": "_lighting",
    "Lighting System - Incandescent": "_lighting",
    "Lighting System - Metal Halide": "_lighting",
    "Hot water System - Water Heater": "_hot_water",
}

# Columns BEAT works out itself. Whatever is typed there is ignored.
CALCULATED_PREFIXES = (
    "total annual energy consumption", "total energy consumption",
    "total energy consunption", "baseline lighting power density",
    "total ventilation system power input", "total fuel consumption unit",
)

BOQ_HEADERS = [
    # The web form's "Bill of Quantity (BOQ)" dialog, decided 22.12.2026. The
    # importer reads the older layout too (boq_layout_is_web).
    ("BoQ name",
     "As on the web form (required). Rows with the same name become one BoQ in "
     "BEAT, for example 'Main Structure BOQ'."),
    ("Comment (optional)", "The BoQ's comment, as on the web form. One per BoQ name is enough."),
    ("Building Part", "Substructure, Superstructure, Envelope & Openings or Finishes & "
     "Other, as on the web form. The component list follows it."),
    ("Building Component", "Pick from the list; it follows the Building Part."),
    ("EPD name",
     "Pick the country first: this list then shows BEAT's EPDs for that country."),
    ("Country", "Country of the EPD. Use the building's country where you can."),
    ("Quantity",
     "The total amount from the BoQ, NOT a share. For example 158 for 158 m3."),
    ("Unit",
     "m3, kg, t, m2, m or pcs. It must be a unit the EPD can be given in; the "
     "import says which units work if it is not."),
    ("Sourcing (optional, blank = Auto)",
     "Transport (A4), as on the web form: Local (~50 km), National (~300 km) or "
     "Imported (sea + inland). Blank uses the country and material default."),
    ("Waste % (optional, blank = auto)",
     "Construction waste (A5), as on the web form, in percent, e.g. 5. Blank uses "
     "the material default."),
]


def _norm(text):
    return " ".join(str(text or "").split()).lower()


def _header_cells(ws, row=1):
    return [c for c in ws[row] if c.value not in (None, "")]


def _is_required(sheet_title, header):
    keys = REQUIRED.get(sheet_title) or REQUIRED.get(SHEET_GROUP.get(sheet_title), [])
    h = _norm(header)
    for key in keys:
        # "Room heating temperature unit" is not "Room heating temperature".
        if h.startswith(key) and ("unit" not in h or "unit" in key):
            return True
    return False


def _is_calculated(header):
    h = _norm(header)
    # The bill total is typed in by the user, not worked out by BEAT.
    return h.startswith(CALCULATED_PREFIXES) and "from bills" not in h


def _style_header(cell, state):
    cell.fill = {"required": FILL_REQUIRED, "optional": FILL_OPTIONAL,
                 "calculated": FILL_CALCULATED}[state]
    cell.font = Font(bold=state == "required", color="000000")
    cell.alignment = Alignment(wrap_text=True, vertical="center")


# ---------------------------------------------------------------------------
# Catalogue queries
# ---------------------------------------------------------------------------

def _catalogue():
    """Everything the dropdowns need, read once per download."""
    from pages.models.assembly import AssemblyCategory, AssemblyCategoryTechnique
    from pages.models.base import ALCBTCountryManager
    from pages.models.building import CategorySubcategory
    from pages.models.building_operation.lighting import LightingSpaceType
    from pages.models.climate_type import ClimateType
    from pages.models.epd import EPD, Unit

    building_types = sorted({
        f"{cs.category.name} – {cs.subcategory.name}"
        for cs in CategorySubcategory.objects.select_related("category", "subcategory")
    })
    climates = list(ClimateType.objects.order_by("name").values_list("name", flat=True))
    alcbt_countries = list(
        ALCBTCountryManager.get_alcbt_countries().order_by("name").values_list("name", flat=True))

    components = []
    for cat in AssemblyCategory.objects.order_by("name"):
        techniques = sorted({
            act.technique.name
            for act in AssemblyCategoryTechnique.objects.filter(
                category=cat, technique__isnull=False).select_related("technique")
        })
        if AssemblyCategoryTechnique.objects.filter(category=cat).exists():
            components.append((cat.name, techniques))

    from pages.views.building.import_building import (
        building_type_choices, seismic_zone_choices)
    from accounts.models import CustomCity, CustomRegion
    places = []
    for country in ALCBTCountryManager.get_alcbt_countries().order_by("name"):
        types = {}
        for cs in building_type_choices(country):
            types.setdefault(cs.category.name, set()).add(cs.subcategory.name)
        regions = []
        for region in CustomRegion.objects.filter(country=country).order_by("name"):
            cities = sorted(set(CustomCity.objects.filter(region=region)
                                .values_list("name", flat=True)), key=str.lower)
            regions.append((region.name, cities))
        places.append({
            "country": country.name,
            "types": {k: sorted(v, key=str.lower) for k, v in sorted(types.items())},
            "regions": regions,
            "seismic": seismic_zone_choices(country),
        })

    rooms = list(LightingSpaceType.objects.filter(legacy=False)
                 .order_by("sort_order", "name").values_list("name", flat=True))

    # The same set the structural importer searches (_lookup_structural_epd),
    # limited to PUBLIC entries: a private EPD's name belongs to its owner and
    # must not travel in a file anyone can download.
    epds = (EPD.objects.filter(public=True, draft=False)
            .exclude(category__parent__category_id="9.2")
            .exclude(declared_unit=Unit.KWH)
            .exclude(country__isnull=True)
            .values_list("country__name", "name"))
    by_country = {}
    for country, name in epds:
        name = " ".join((name or "").split())
        if name:
            by_country.setdefault(country, set()).add(name)
    # ALCBT countries first, in the order people look for them.
    epd_countries = ([c for c in alcbt_countries if c in by_country]
                     + sorted(c for c in by_country if c not in alcbt_countries))
    return {
        "building_types": building_types,
        "climates": climates,
        "alcbt_countries": alcbt_countries,
        "components": components,
        "parts": _parts(),
        "rooms": rooms,
        "places": places,
        "epd_countries": epd_countries,
        "epds": {c: sorted(by_country[c], key=str.lower) for c in epd_countries},
    }


# ---------------------------------------------------------------------------
# Workbook edits
# ---------------------------------------------------------------------------

def _parts():
    """[(part label, [component names])] in the web form's order."""
    from pages.models.assembly import AssemblyCategory, AssemblyCategoryTechnique, AssemblyFamily
    used = set(AssemblyCategoryTechnique.objects.values_list("category_id", flat=True))
    out = []
    for code, label in AssemblyFamily.choices:
        names = list(AssemblyCategory.objects.filter(family=code, id__in=used)
                     .order_by("name").values_list("name", flat=True))
        out.append((str(label), names))
    return out


def _write_column(ws, col, title, values):
    ws.cell(row=1, column=col, value=title).font = Font(bold=True)
    for i, v in enumerate(values, start=2):
        ws.cell(row=i, column=col, value=v)
    letter = get_column_letter(col)
    last = max(2, len(values) + 1)
    return f"{quote_sheetname(ws.title)}!${letter}$2:${letter}${last}"


def _add_name(wb, name, ref):
    dn = DefinedName(name, attr_text=ref)
    wb.defined_names[name] = dn


def _build_lists(wb, cat):
    """Hidden sheets holding every dropdown's values, plus named ranges."""
    for title in ("List", LISTS_SHEET, EPD_SHEET, PLACES_SHEET):
        if title in wb.sheetnames:
            del wb[title]

    ws = wb.create_sheet(LISTS_SHEET)
    refs = {
        "building_types": _write_column(ws, 1, "Building type", cat["building_types"]),
        "climates": _write_column(ws, 2, "Climate type", cat["climates"]),
        "alcbt_countries": _write_column(ws, 3, "Country (building)", cat["alcbt_countries"]),
        "components": _write_column(ws, 4, "Building component", [c for c, _ in cat["components"]]),
        "dimensions": _write_column(ws, 5, "Dimension", ["Area", "Length", "Mass", "Volume", "Pieces"]),
        "units": _write_column(ws, 6, "Unit", ["m2", "m3", "m", "kg", "ton", "pcs"]),
        "rooms": _write_column(ws, 7, "Room type", cat["rooms"]),
        "yes_no": _write_column(ws, 8, "Yes / No", ["Yes", "No"]),
        "epd_countries": _write_column(ws, 9, "Country (EPD)", cat["epd_countries"]),
    }
    # One named range per component's techniques: TECH_1, TECH_2 ... in the
    # order of the component list, so a dropdown can find them with MATCH.
    for i, (_, techniques) in enumerate(cat["components"], start=1):
        ref = _write_column(ws, 10 + i, f"TECH_{i}", techniques or ["(none)"])
        _add_name(wb, f"TECH_{i}", ref)
    ws.sheet_state = "hidden"

    _build_place_lists(wb, cat, refs)

    es = wb.create_sheet(EPD_SHEET)
    for i, country in enumerate(cat["epd_countries"], start=1):
        ref = _write_column(es, i, country, cat["epds"][country])
        _add_name(wb, f"EPD_{i}", ref)
    es.sheet_state = "hidden"
    return refs


def _build_place_lists(wb, cat, refs):
    """Regions per country, cities per region, building types per country.

    The web form's dropdowns depend on each other (country -> region -> city,
    country -> building type -> sub-type), so these do too. Each list is a
    named range found by its position in a key column:
      REG_n   regions of the n-th country of refs["alcbt_countries"]
      CITY_n  cities of the n-th "Country|Region" key
      BT_n    building types of the n-th country
      ST_n    sub-types of the n-th "Country|Building type" key
    Building types come from building_type_choices, the same rule the web
    form uses (India has its own list).
    """
    ws = wb.create_sheet(PLACES_SHEET)
    col = 1
    region_keys, type_keys = [], []
    for i, place in enumerate(cat["places"], start=1):
        _add_name(wb, f"REG_{i}", _write_column(ws, col, f"REG_{i}",
                                               [r for r, _ in place["regions"]] or ["(none)"]))
        col += 1
        _add_name(wb, f"BT_{i}", _write_column(ws, col, f"BT_{i}", list(place["types"]) or ["(none)"]))
        col += 1
        region_keys += [(f'{place["country"]}|{r}', cities) for r, cities in place["regions"]]
        type_keys += [(f'{place["country"]}|{t}', subs) for t, subs in place["types"].items()]
    refs["region_keys"] = _write_column(ws, col, "Country|Region", [k for k, _ in region_keys])
    col += 1
    refs["type_keys"] = _write_column(ws, col, "Country|Building type", [k for k, _ in type_keys])
    col += 1
    _add_name(wb, "SEIS_IN", _write_column(ws, col, "Seismic (India)", SEISMIC_INDIA))
    col += 1
    _add_name(wb, "SEIS_OTHER", _write_column(ws, col, "Seismic (others)", SEISMIC_OTHER))
    col += 1
    for i, (_, cities) in enumerate(region_keys, start=1):
        _add_name(wb, f"CITY_{i}", _write_column(ws, col, f"CITY_{i}", cities or ["(none)"]))
        col += 1
    for i, (_, subs) in enumerate(type_keys, start=1):
        _add_name(wb, f"ST_{i}", _write_column(ws, col, f"ST_{i}", subs or ["(none)"]))
        col += 1
    ws.sheet_state = "hidden"


SYSTEM_LISTS_SHEET = "System lists"

COOLING_SHEETS = (
    "Cooling System - Window air con", "Cooling System - Split air cond", CASSETTE_SHEET,
    "Cooling System - Variable refri", "Cooling System - PackagedDuctab",
    "Chiller System - Water cooled c", "Chiller System - Air cooled chi",
)
LIGHTING_SHEETS = {
    "Lighting System - LED": "led", "Lighting System - Fluorescent": "fluorescent",
    "Lighting System - CFL": "cfl", "Lighting System - Incandescent": "incandescent",
    "Lighting System - Metal Halide": "hid",
}
HOT_WATER_SHEETS = {
    "Hot water System - Heat Pump Wa": "heat-pump",
    "Hot water System - Boiler": "boiler",
    "Hot water System - Water Heater": "solar",
}
BOUNDARY_LABEL = "What this electricity figure covers (Optional, default Not specified)"
BOUNDARY_NOTE = (
    "As on the web form. Does the electricity figure already include the indoor "
    "fans? Leave blank (Not specified) and BEAT adds any linked fans separately. "
    "Fans cannot be linked to a cooling system from Excel: link them in the web "
    "form after the import.")


def _system_choices():
    """The web form's choices for every appliance dropdown, from the models.

    Read from the same TextChoices the web form's selects use, so a refrigerant
    or lighting type added there appears here on the next download.
    """
    from pages.models.building_operation.air_conditioning import (
        EfficiencyMetric, PackagedACSubType)
    from pages.models.building_operation.chilling import RefrigerantType
    from pages.models.building_operation.energy_boundary import EnergyBoundary
    from pages.models.building_operation.hot_water import FuelType, HotWaterSystemType
    from pages.models.building_operation.lighting import (
        EnergyEfficiencyLabelType, LightingBulbType, LightingSpaceType)
    from pages.views.building.import_building import HWS_FUELS, LIGHTING_TAB_TYPES

    rooms = list(LightingSpaceType.objects.filter(legacy=False).order_by("sort_order", "name"))
    return {
        "refrigerants": [str(label) for _, label in RefrigerantType.choices],
        "metrics": [str(label) for _, label in EfficiencyMetric.choices],
        "packaged": [str(label) for _, label in PackagedACSubType.choices],
        "boundary": [str(label) for _, label in EnergyBoundary.choices],
        "light_labels": [str(label) for _, label in EnergyEfficiencyLabelType.choices],
        "light_types": {layout: [str(LightingBulbType(c).label) for c in codes]
                        for layout, codes in LIGHTING_TAB_TYPES.items()},
        "hws_type": {code: str(label) for code, label in HotWaterSystemType.choices},
        "fuels": {code: [str(FuelType(f).label) for f in fuels]
                  for code, fuels in HWS_FUELS.items()},
        "rooms": rooms,
    }


def _build_system_lists(wb, cat, refs):
    """Hidden sheet with the appliance dropdowns' values, as named ranges."""
    if SYSTEM_LISTS_SHEET in wb.sheetnames:
        del wb[SYSTEM_LISTS_SHEET]
    ch = _system_choices()
    ws = wb.create_sheet(SYSTEM_LISTS_SHEET)
    col = 1

    def put(name, title, values):
        nonlocal col
        ref = _write_column(ws, col, title, values or ["(none)"])
        _add_name(wb, name, ref)
        col += 1
        return name

    refs["refrigerants"] = put("REFRIGERANTS", "Refrigerant type", ch["refrigerants"])
    refs["metrics"] = put("METRICS", "Efficiency metric", ch["metrics"])
    refs["packaged"] = put("PACKAGED", "Packaged sub-type", ch["packaged"])
    refs["boundary"] = put("BOUNDARY", "What the electricity covers", ch["boundary"])
    refs["light_labels"] = put("LIGHT_LABELS", "Lighting energy label", ch["light_labels"])
    refs["ac_labels"] = put("AC_LABELS", "Energy efficiency label", list("ABCDEFG"))
    refs["stars"] = put("STARS", "Number of stars", ["1", "2", "3", "4", "5"])
    for layout, labels in ch["light_types"].items():
        refs[f"light_{layout}"] = put(f"LIGHT_{layout.upper()}", f"Lighting types ({layout})", labels)
    refs["light_all"] = put("LIGHT_ALL", "Lighting types (all)",
                            [t for layout in ch["light_types"].values() for t in layout])
    hws_codes = list(ch["hws_type"])
    refs["hws_types"] = _write_column(ws, col, "Hot water type", [ch["hws_type"][c] for c in hws_codes])
    _add_name(wb, "HWS_TYPES", refs["hws_types"])
    col += 1
    for i, code in enumerate(hws_codes, start=1):
        put(f"FUEL_{i}", f"FUEL_{i}", ch["fuels"].get(code, []))
    put("FUEL_ALL", "Fuels (all)", sorted({f for fs in ch["fuels"].values() for f in fs},
                                          key=lambda f: (f != "Electricity", f)))
    for code, label in ch["hws_type"].items():
        key = code.replace("-", "_").upper()
        refs[f"hws_{code}"] = put(f"HWS_{key}", f"Hot water type ({code})", [label])
        refs[f"fuel_{code}"] = put(f"FUEL_{key}", f"Fuels ({code})", ch["fuels"].get(code, []))

    # Room types narrowed to the building type, the rule the web form uses
    # (_lighting_room_type_items): the rooms every building has, plus the
    # building type's own. ROOMS_ALL when no building type is picked yet.
    all_rooms = [r.name for r in ch["rooms"]]
    refs["rooms_all"] = put("ROOMS_ALL", "Room type (all)", all_rooms)
    refs["parts"] = put("PARTS", "Building Part", [p for p, _ in cat["parts"]])
    for i, (_, names) in enumerate(cat["parts"], start=1):
        put(f"COMP_{i}", f"COMP_{i}", names)
    _add_name(wb, "COMPONENTS_ALL", refs["components"])
    refs["sourcing"] = put("SOURCING", "Sourcing", ["Auto", "Local", "National", "Imported"])
    categories = sorted({t for place in cat["places"] for t in place["types"]}, key=str.lower)
    for i, category in enumerate(categories, start=1):
        put(f"ROOM_{i}", f"ROOM_{i}", [r.name for r in ch["rooms"]
                                      if r.is_common or category in (r.building_categories or [])])
    refs["room_keys"] = _write_column(ws, col, "Building type (rooms)", categories)
    col += 1
    ws.sheet_state = "hidden"
    return refs


CARRIER_SHEET = "Operational Energy Carriers"
START_SHEET = "Start here"
# The web form's units for an energy carrier (display_unit_op). The importer
# strips "/yr" and reads the rest (import_energy_carriers).
CARRIER_UNITS = ["kWh/yr", "m³/yr", "kg/yr", "liter/yr"]


def _carrier_names():
    """The energy carriers the web form offers in the ALCBT countries."""
    from pages.models.base import ALCBTCountryManager
    from pages.models.epd import EPD, EPDType, Unit
    names = (EPD.objects.filter(category__parent__category_id="9.2", declared_unit=Unit.KWH,
                                type=EPDType.GENERIC, public=True,
                                country__in=ALCBTCountryManager.get_alcbt_countries())
             .values_list("name", flat=True))
    found = sorted({" ".join(n.split()) for n in names if n}, key=str.lower)
    # Electricity first: nearly every building has it.
    return sorted(found, key=lambda n: (n.lower() != "electricity", n.lower()))


def _rebuild_carrier_sheet(wb, refs):
    """'Operational Energy Carriers' as the web form asks it.

    Same four columns in the same order as before (the importer reads them by
    position), with the web form's words: pick the carrier, describe it if
    you like, enter the annual quantity and its unit.
    """
    ws = wb[CARRIER_SHEET]
    example = [c.value for c in ws[2]]
    ws.delete_rows(1, ws.max_row)
    headers = [
        ("Energy carrier (factor of the building's country)",
         "Pick from the list, as on the web form. BEAT always uses the emission "
         "factor of the building's own country (sheet 1); to use another "
         "country's grid, change the carrier in the web form after the import."),
        ("Description (optional)", "Free text, for example 'Grid electricity, whole building'."),
        ("Annual quantity", "Total for one year. For electricity enter the total "
         "consumed, including any produced on site by renewables (as on the web form)."),
        ("Unit", "As on the web form: kWh/yr, m³/yr, kg/yr or liter/yr. Electricity "
         "is kWh/yr only."),
    ]
    for col, (header, note) in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col, value=header)
        _header_note(cell, note)
        ws.column_dimensions[get_column_letter(col)].width = 34 if col != 2 else 44
    if example and example[0]:
        name = str(example[0]).strip()
        ws.cell(row=2, column=1, value="Electricity" if name.lower() == "electricity" else name)
        ws.cell(row=2, column=2, value=example[1])
        ws.cell(row=2, column=3, value=example[2])
        ws.cell(row=2, column=4, value="kWh/yr")
    ws.data_validations.dataValidation = []
    names = _carrier_names()
    sl = wb[SYSTEM_LISTS_SHEET]
    col = sl.max_column + 1
    _add_name(wb, "CARRIERS", _write_column(sl, col, "Energy carrier", names or ["(none)"]))
    _add_name(wb, "CARRIER_UNITS", _write_column(sl, col + 1, "Carrier unit", CARRIER_UNITS))
    for c, name in ((1, "CARRIERS"), (4, "CARRIER_UNITS")):
        dv = _list_dv(name)
        dv.add(_col_range(ws, c, 2))
        ws.add_data_validation(dv)


# Sheet groups, in the web form's order, with a tab colour each.
SECTIONS = [
    ("Getting started", "404040", [README_SHEET]),
    ("Building information", "00B050",
     [LOCATION_SHEET, DETAILS_SHEET, "Operational Schedule and Temper"]),
    ("Cooling", "0070C0", list(COOLING_SHEETS)),
    ("Ventilation", "00B0F0", ["Ventilation System - AHU", "Ventilation System - Fan Coil",
                               "Ventilation System - DOAS", "Ventilation - Exhaust Fan"]),
    ("Lighting", "FFC000", ["Lighting System"]),
    ("Lift and hot water", "ED7D31", ["Lift & Escalator System", "Hot water System"]),
    ("Energy", "7030A0", [CARRIER_SHEET]),
    ("Structural materials", "806000", ["Structural Components - By Comp", BOQ_SHEET]),
]
SYSTEM_PURPOSE = "One row per group of identical units."
SHEET_PURPOSE = {
    LOCATION_SHEET: ("Required", "Name, address, country, region, city."),
    DETAILS_SHEET: ("Required", "Building type, climate, floor area, year."),
    "Operational Schedule and Temper": ("Required", "Occupants, operating hours, room temperatures."),
    "Lighting System": ("Optional", "One row per room or zone. Pick the lighting type in each row."),
    "Lift & Escalator System": ("Optional", "Number of lifts and their features."),
    "Hot water System": ("Optional", "One row per system. Pick the type in each row."),
    CARRIER_SHEET: ("Required, at least one row", "Annual energy per source, from bills or meters."),
    "Structural Components - By Comp": ("Optional", "Materials per building component."),
    BOQ_SHEET: ("Optional", "Materials from a bill of quantities, one per row."),
}


def _order_and_colour(wb):
    """Read me and Start here first, every group in the web form's order,
    each group with its own tab colour. Hidden list sheets go last."""
    order, seen = [], set()
    for _, colour, titles in SECTIONS:
        for title in titles:
            title = SHEET_NAMES.get(title, title)
            if title in wb.sheetnames and title not in seen:
                wb[title].sheet_properties.tabColor = colour
                order.append(wb[title])
                seen.add(title)
    rest = [ws for ws in wb.worksheets if ws.title not in seen]
    visible = [ws for ws in rest if ws.sheet_state == "visible"]
    hidden = [ws for ws in rest if ws.sheet_state != "visible"]
    wb._sheets = order + visible + hidden


# --- Final tab names (decided 22.12.2026) ----------------------------------
#
# The old names were cut at Excel's 31-character limit ("Chiller System -
# Water cooled c", "Operational Schedule and Temper") and inconsistent. The
# numbers follow the web form's steps, so the tabs read in order. The builder
# works with the old names throughout and renames at the very end; the import
# dialog accepts both, so files saved from older templates still import.
SHEET_NAMES = {
    "Building Name and Location": "1 Location",
    "Building Details": "2 Building details",
    "Operational Schedule and Temper": "3 Schedule",
    "Cooling System - Window air con": "4a Cooling - Window AC",
    "Cooling System - Split air cond": "4b Cooling - Split AC",
    "Cooling System - Cassette AC": "4c Cooling - Cassette AC",
    "Cooling System - Variable refri": "4d Cooling - VRF",
    "Cooling System - PackagedDuctab": "4e Cooling - Packaged",
    "Chiller System - Water cooled c": "4f Cooling - Water chiller",
    "Chiller System - Air cooled chi": "4g Cooling - Air chiller",
    "Ventilation System - AHU": "5a Ventilation - AHU",
    "Ventilation System - Fan Coil": "5b Ventilation - Fan coil",
    "Ventilation System - DOAS": "5c Ventilation - DOAS",
    "Ventilation - Exhaust Fan": "5d Ventilation - Exhaust fan",
    "Lighting System": "6 Lighting",
    "Lift & Escalator System": "7 Lift and escalator",
    "Hot water System": "8 Hot water",
    "Operational Energy Carriers": "9 Energy carriers",
    "Structural Components - By Comp": "10a Structural - Components",
    "Bill of Quantities (BoQ)": "10b Structural - BoQ",
}


def _rename_sheets(wb):
    """Give every sheet its final name, and repoint formulas and named ranges.

    openpyxl does not follow a rename: a dropdown that reads
    'Building Details'!$B$2 would keep the old name and break.
    """
    swaps = [(quote_sheetname(old) + "!", quote_sheetname(new) + "!")
             for old, new in SHEET_NAMES.items() if old in wb.sheetnames]

    def fix(text):
        for a, b in swaps:
            text = text.replace(a, b)
        return text

    for old, new in SHEET_NAMES.items():
        if old in wb.sheetnames:
            wb[old].title = new
    for ws in wb.worksheets:
        for dv in ws.data_validations.dataValidation:
            if dv.formula1:
                dv.formula1 = fix(dv.formula1)
    for name in list(wb.defined_names.values()):
        name.attr_text = fix(name.attr_text)


def _tidy_headers(wb):
    """One line per header, no trailing spaces.

    The base file's headers carry stray line breaks and spaces ("Year of
    installation\n", "Number of lifts\n"). The importers compare headers
    with strip() and lower(), so collapsing the whitespace changes nothing
    they read.
    """
    for old, new in SHEET_NAMES.items():
        if new not in wb.sheetnames:
            continue
        ws = wb[new]
        rows = (1, 2) if old == "Structural Components - By Comp" else (1,)
        for r in rows:
            for cell in ws[r]:
                if isinstance(cell.value, str):
                    cell.value = " ".join(cell.value.split())


def _flag_type_not_in_country(wb):
    """Turn Building type / sub-type red when it is not in the country's list.

    India has its own building types; the other ALCBT countries share one list
    (building_type_choices). Excel does not clear a picked type when the
    country on sheet 1 changes, so 'Office' can stay next to India, which has
    no 'Office'. The import refuses that; this shows it before the upload.
    The check reuses each cell's own dropdown formula, so the two cannot
    disagree.
    """
    from openpyxl.formatting.rule import FormulaRule
    ws = wb[SHEET_NAMES["Building Details"]]
    # Conditional formats take a solid fill's colour from bgColor, not fgColor.
    red_fill = PatternFill("solid", fgColor="FFC7CE", bgColor="FFC7CE")
    red_font = Font(color="9C0006")
    for header in ("building type", "building sub-type"):
        col = _find_col(ws, header)
        cell = f"{get_column_letter(col)}2"
        dv = next(d for d in ws.data_validations.dataValidation
                  if cell in str(d.sqref).split())
        rule = FormulaRule(
            formula=[f'AND(${cell}<>"",ISERROR(MATCH(${cell},{dv.formula1},0)))'],
            fill=red_fill, font=red_font)
        ws.conditional_formatting.add(cell, rule)


def _reset_tab_bar(wb):
    """Open on Read me with the tab bar at the start, one tab selected.

    The base file kept its own view settings: the tab bar started at sheet
    23 (a hidden list sheet), so Excel opened with the bar scrolled to the
    end, and a different sheet than the active one was marked selected.
    Excel treats several selected tabs as a group, and tabs then misbehave
    when clicked.
    """
    wb.active = 0
    for ws in wb.worksheets:
        ws.sheet_view.tabSelected = ws is wb.worksheets[0]
    view = wb.views[0]
    view.activeTab = 0
    view.firstSheet = 0
    view.tabRatio = 800   # the tab bar takes 80% of the bottom bar, so more tabs show


def _freeze_headers(wb):
    """Keep the header row in view when scrolling, on every sheet, and tall
    enough to show every header in full.

    The headers wrap, but most header rows had a fixed height of one line
    (15.75 pt), so a long header showed only its first words: the rest of
    "Total annual energy consumption from bills (kWh/yr)" was simply hidden.
    """
    import math
    for old, new in SHEET_NAMES.items():
        if new not in wb.sheetnames:
            continue
        ws = wb[new]
        header_row = 2 if old == "Structural Components - By Comp" else 1
        first_data = "A3" if header_row == 2 else "A2"
        # The base file saved some sheets scrolled away from A1 (Building
        # details at row 6, Location at column B). With a frozen header that
        # saved position becomes the frozen area itself, so the frozen rows
        # showed empty row 6 and the real headers could not be scrolled back.
        view = ws.sheet_view
        view.topLeftCell = None
        view.pane = None
        from openpyxl.worksheet.views import Selection
        view.selection = [Selection()]   # openpyxl's freeze needs one entry
        ws.freeze_panes = first_data
        for sel in view.selection:
            sel.activeCell = first_data
            sel.sqref = first_data
        lines = 1
        for cell in ws[header_row]:
            if not cell.value:
                continue
            width = ws.column_dimensions[cell.column_letter].width or 8.43
            if width < 18:                       # too narrow to read a header
                width = 18
                ws.column_dimensions[cell.column_letter].width = width
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            # ~1 character per width unit at 11 pt; a little slack for bold.
            lines = max(lines, math.ceil(len(str(cell.value)) * 1.15 / width))
        ws.row_dimensions[header_row].height = min(15 * lines + 4, 150)


def _link(cell, title):
    """A link to a sheet in this workbook.

    It must be a `location`, not a target of "#Sheet!A1": openpyxl stores a
    target as an EXTERNAL link, and Excel then tries to open a file of that
    name. That is why the contents links did nothing.
    """
    cell.hyperlink = Hyperlink(ref=cell.coordinate, location=f"{quote_sheetname(title)}!A1",
                               display=title)
    cell.font = Font(color="0563C1", underline="single")


def _header_note(cell, text):
    cell.comment = Comment(text, "BEAT")
    cell.comment.width, cell.comment.height = 320, 140


def _align_system_sheets(wb):
    """Make each appliance sheet ask what its web dialog asks.

    New columns go at the END of a sheet: the importer reads these sheets by
    column position, so a column inserted in the middle would shift every
    field after it, in this file and in every file people saved before.
    """
    ch = _system_choices()

    def append(ws, header, note, example=None):
        col = ws.max_column + 1
        while col > 1 and not ws.cell(row=1, column=col - 1).value:
            col -= 1
        cell = ws.cell(row=1, column=col, value=header)
        _header_note(cell, note)
        if example is not None:
            ws.cell(row=2, column=col, value=example)
        ws.column_dimensions[get_column_letter(col)].width = 28
        return col

    def relabel(ws, prefix, header, note=None):
        col = _find_col(ws, prefix)
        if col:
            cell = ws.cell(row=1, column=col, value=header)
            if note:
                _header_note(cell, note)
        return col

    def say_default(ws, prefix, header):
        col = _find_col(ws, prefix)
        if col:
            ws.cell(row=1, column=col, value=header)

    for title in COOLING_SHEETS:
        ws = wb[title]
        say_default(ws, "baseline leakage factor",
                    "Baseline leakage factor (%, blank = 2% if under 7 years old, else 10%)")
        say_default(ws, "cooling capacity unit", "Cooling capacity unit (blank = kW)")
        if not _find_col(ws, "what this electricity figure covers"):
            append(ws, BOUNDARY_LABEL, BOUNDARY_NOTE)
        relabel(ws, "efficiency metric", "Efficiency metric (blank = COP)",
                "As on the web form: what the EER/ISEER/COP figure is. Pick from the "
                "list. Blank means COP.")
        if ws.cell(row=2, column=1).value is not None or ws.cell(row=2, column=2).value:
            col = _find_col(ws, "efficiency metric")
            if col and _norm(ws.cell(row=2, column=col).value) == "cop":
                ws.cell(row=2, column=col, value=ch["metrics"][0])
    relabel(wb["Cooling System - Variable refri"], "number of units", "Number of outdoor units",
            "As on the web form: VRF systems are counted by outdoor unit.")
    # A leftover column nothing read. The importer tells the two layouts apart
    # by this header (_parse_cooling_rows), so older files still import.
    pk = wb["Cooling System - PackagedDuctab"]
    col = _find_col(pk, "total annual energy consumption (kwh/yr)")
    if col:
        pk.delete_cols(col)

    relabel(wb["Ventilation System - AHU"], "total annual energy consumption",
            "Total annual energy consumption of ventilation system (kWh/year)")
    fcu = wb["Ventilation System - Fan Coil"]
    _header_note(fcu.cell(row=1, column=1),
                 "The web form also asks which cooling system a fan coil belongs to. "
                 "Excel cannot point at a row on another sheet, so set that link in "
                 "the web form after the import.")

    lift = wb["Lift & Escalator System"]
    say_default(lift, "installation of lift regenerative",
                "Installation of lift regenerative features (blank = No)")
    say_default(lift, "installation of vvvf", "Installation of VVVF and sleep mode (blank = No)")
    for title in ("Ventilation System - AHU", "Ventilation System - DOAS"):
        say_default(wb[title], "air flow rate unit", "Air flow rate unit (CMH or CFM, blank = CMH)")
    if not _find_col(lift, "annual lift system energy"):
        append(lift, "Annual lift system energy consumption (kWh/year) (Optional)",
               "As on the web form. Leave blank and BEAT estimates it as 7.5% of the "
               "cooling, ventilation, lighting and hot water energy. Enter a metered "
               "figure to use that instead; 0 means the building uses no lift energy.")

    _merge_lighting_and_hot_water(wb, ch)


LIGHTING_SHEET = "Lighting System"
HOT_WATER_SHEET = "Hot water System"

# Column order is the importer's merged layout (expand_merged_tabs); change
# both together.
LIGHTING_COLUMNS = [
    ("Room type", "Rooms for the building type on 'Building Details', as on the web form."),
    ("Area of room (m²)", "Floor area of the room or zone. Decimals are fine."),
    ("Type of lighting system", "Pick from the list, as on the web form. The type decides "
     "which of the columns below are read."),
    ("Total number of fixtures installed", None),
    ("Number of tubes per fixture (fluorescent only, required there)",
     "Only for Fluorescent T5, T8 and T12. Leave blank for every other type."),
    ("Wattage per fixture (W; per tube for fluorescent)", None),
    ("Annual operating schedule (Hours/Day)", None),
    ("Annual operating schedule (Days/Week)", None),
    ("Annual operating schedule (Weeks/Year)", None),
    ("Installation of sensors (blank = No; not asked for metal halide or sodium)", None),
    ("Energy efficiency label (Optional)", None),
    ("Number of stars (Optional, 1-5)", None),
]
HOT_WATER_COLUMNS = [
    ("Type of hot water system", "Pick from the list, as on the web form: Heat Pump Water "
     "Heater, Boiler or Water Heaters."),
    ("Fuel type", "The list follows the type, as on the web form. A heat pump is electric."),
    ("Number of hot water equipment", None),
    ("System operating schedule (Hours/Day)", None),
    ("System operating schedule (Days/Week)", None),
    ("System operating schedule (Weeks/Year)", None),
    ("Hot water system power input per equipment (kW)", "Power of ONE piece of equipment, from its nameplate."),
    ("COP / baseline efficiency (heat pump: required; boiler and water heater: blank = efficiency level / 100)",
     "Heat pump: its COP, e.g. 3.5. Boiler or water heater: e.g. 0.85; leave blank and "
     "BEAT uses the efficiency level as a fraction (95% gives 0.95)."),
    ("Total fuel consumption per year (boiler only, in the measure the fuel is sold in)", None),
    ("Total fuel consumption unit (filled in from the fuel type)",
     "As on the web form, the unit follows the fuel: electricity kWh/year, natural gas "
     "m3/year, LPG and coal kg/year, diesel and kerosene Liters/year, other units/year."),
    ("Installation of heat recovery system (blank = No)", None),
    ("Baseline hot water system equipment efficiency level (%, e.g. 75-95)", None),
]


def _merged_sheet(wb, title, columns, after):
    ws = wb.create_sheet(title, index=wb.sheetnames.index(after) + 1)
    for col, (header, note) in enumerate(columns, start=1):
        cell = ws.cell(row=1, column=col, value=header)
        if note:
            _header_note(cell, note)
        ws.column_dimensions[get_column_letter(col)].width = 24
    ws.row_dimensions[1].height = 75
    ws.freeze_panes = "A2"
    return ws


def _merge_lighting_and_hot_water(wb, ch):
    """One lighting sheet and one hot water sheet, each with a type column.

    Decided 22.12.2026: the five lighting and three hot water sheets become one
    each, as the web form has one dialog with a type picker. The examples of
    the old sheets are carried over. Older files with separate sheets still
    import (the importer reads both).
    """
    old_light = [t for t in LIGHTING_SHEETS if t in wb.sheetnames]
    old_hws = [t for t in HOT_WATER_SHEETS if t in wb.sheetnames]

    lw = _merged_sheet(wb, LIGHTING_SHEET, LIGHTING_COLUMNS, old_light[-1])
    led = wb["Lighting System - LED"]
    if led.cell(row=2, column=4).value:   # carry the LED example over
        ex = [c.value for c in led[2]][:11]
        row = ex[:2] + ["LED Bulb", ex[3], None] + ex[4:9] + ex[9:11]
        for col, value in enumerate(row, start=1):
            lw.cell(row=2, column=col, value=value)

    hw = _merged_sheet(wb, HOT_WATER_SHEET, HOT_WATER_COLUMNS, old_hws[-1])
    heater = wb["Hot water System - Water Heater"]
    if heater.cell(row=2, column=3).value:
        ex = [c.value for c in heater[2]][:9]
        row = [ch["hws_type"]["solar"], ch["fuels"]["solar"][0]] + ex[2:7] + [
            None, None, None, ex[7], ex[8]]
        for col, value in enumerate(row, start=1):
            hw.cell(row=2, column=col, value=value)

    for title in old_light + old_hws:
        del wb[title]


def _list_dv(formula, strict=True, prompt=None):
    dv = DataValidation(type="list", formula1=formula, allow_blank=True)
    dv.showErrorMessage = strict
    if not strict:
        dv.errorStyle = "information"
    if prompt:
        dv.showInputMessage = True
        dv.prompt = prompt
    return dv


def _col_range(ws, col, first_row=2):
    letter = get_column_letter(col)
    return f"{letter}{first_row}:{letter}{LAST_ROW}"


def _find_col(ws, *prefixes, row=1):
    for c in ws[row]:
        if c.value and _norm(c.value).startswith(prefixes):
            return c.column
    return None


def _apply_dropdowns(ws, refs):
    """Rebuild every dropdown on a sheet from its headers."""
    ws.data_validations.dataValidation = []
    header_row = 2 if ws.title == "Structural Components - By Comp" else 1
    first_data = header_row + 1
    rules = []

    for cell in ws[1]:
        h = _norm(cell.value)
        if not h:
            continue
        col = cell.column
        if h.startswith(("installation of", "has the building", "does the building",
                         "has the green", "do you have", "building smart system")):
            rules.append((_list_dv(refs["yes_no"]), col))
        elif "temperature unit" in h:
            rules.append((_list_dv('"Celsius,Fahrenheit"'), col))
        elif h.startswith("cooling capacity unit"):
            rules.append((_list_dv('"kW,Ton,BTU/hr"'), col))
        elif h.startswith("air flow rate unit"):
            rules.append((_list_dv('"CMH,CFM"'), col))

    title = ws.title
    if "refrigerants" in refs:
        rules += _system_rules(ws, refs)
    countries = refs["alcbt_countries"]
    country_cell = f"{quote_sheetname(LOCATION_SHEET)}!$C$2"
    if title == LOCATION_SHEET:
        rules.append((_list_dv(countries), _find_col(ws, "country")))
        # Not strict: until a country is picked the lookup has nothing to
        # find, and the importer checks the names anyway.
        rules.append((_list_dv(f'INDIRECT("REG_"&MATCH($C2,{countries},0))', strict=False,
                               prompt="Pick the country first."), _find_col(ws, "region")))
        rules.append((_list_dv(f'INDIRECT("CITY_"&MATCH($C2&"|"&$D2,{refs["region_keys"]},0))',
                               strict=False, prompt="Pick the region first."), _find_col(ws, "city")))
    elif title == DETAILS_SHEET:
        rules.append((_list_dv(f'INDIRECT("BT_"&MATCH({country_cell},{countries},0))', strict=False,
                               prompt="Follows the country on the first sheet."),
                      _find_col(ws, "building type")))
        rules.append((_list_dv(f'INDIRECT("ST_"&MATCH({country_cell}&"|"&$B2,{refs["type_keys"]},0))',
                               strict=False, prompt="Pick the building type first."),
                      _find_col(ws, "building sub-type")))
        rules.append((_list_dv(f'INDIRECT(IF({country_cell}="India","SEIS_IN","SEIS_OTHER"))',
                               strict=False), _find_col(ws, "seismic")))
        rules.append((_list_dv(refs["climates"]), _find_col(ws, "area climate type")))
    elif title.startswith("Lighting System") and "room_keys" not in refs:
        rules.append((_list_dv(
            refs["rooms"], prompt="Pick one of BEAT's room types. Other names are refused."),
            _find_col(ws, "room type")))

    one_row = title in (LOCATION_SHEET, DETAILS_SHEET, "Operational Schedule and Temper")
    for dv, col in rules:
        if col:
            letter = get_column_letter(col)
            dv.add(f"{letter}2" if one_row else _col_range(ws, col, first_data))
            ws.add_data_validation(dv)


def _system_rules(ws, refs):
    """The appliance dropdowns, by header, as on each web dialog."""
    title = ws.title
    rules = []
    for cell in ws[1]:
        h = _norm(cell.value)
        col = cell.column
        if not h:
            continue
        if h.startswith("type of refrigerants"):
            rules.append((_list_dv(refs["refrigerants"]), col))
        elif h.startswith("efficiency metric"):
            rules.append((_list_dv(refs["metrics"]), col))
        elif h.startswith("system sub-type") and title == "Cooling System - PackagedDuctab":
            rules.append((_list_dv(refs["packaged"]), col))
        elif h.startswith("what this electricity figure covers"):
            rules.append((_list_dv(refs["boundary"]), col))
        elif h.startswith("number of stars"):
            rules.append((_list_dv(refs["stars"]), col))
        elif h.startswith("energy efficiency label"):
            key = "light_labels" if title in (*LIGHTING_SHEETS, LIGHTING_SHEET) else "ac_labels"
            rules.append((_list_dv(refs[key]), col))
        elif h.startswith("type of lighting system") and title in LIGHTING_SHEETS:
            rules.append((_list_dv(refs["light_" + LIGHTING_SHEETS[title]]), col))
        elif h.startswith("type of hot water system") and title in HOT_WATER_SHEETS:
            rules.append((_list_dv(refs["hws_" + HOT_WATER_SHEETS[title]]), col))
        elif h.startswith("fuel type") and title in HOT_WATER_SHEETS:
            rules.append((_list_dv(refs["fuel_" + HOT_WATER_SHEETS[title]]), col))
        elif h.startswith("type of lighting system") and title == LIGHTING_SHEET:
            rules.append((_list_dv("LIGHT_ALL"), col))
        elif h.startswith("type of hot water system") and title == HOT_WATER_SHEET:
            rules.append((_list_dv("HWS_TYPES"), col))
        elif h.startswith("fuel type") and title == HOT_WATER_SHEET:
            match = "MATCH($A2,HWS_TYPES,0)"
            rules.append((_list_dv(f'INDIRECT(IF(ISNA({match}),"FUEL_ALL","FUEL_"&{match}))',
                                   prompt="Follows the type in column A, as on the web form."),
                          col))
        elif h.startswith("room type") and title in (*LIGHTING_SHEETS, LIGHTING_SHEET) \
                and "room_keys" in refs:
            btype = f"{quote_sheetname(DETAILS_SHEET)}!$B$2"
            match = f'MATCH({btype},{refs["room_keys"]},0)'
            rules.append((_list_dv(
                f'INDIRECT(IF(ISNA({match}),"ROOMS_ALL","ROOM_"&{match}))',
                prompt="Rooms for the building type on 'Building Details', as on the "
                       "web form. Other names are refused."), col))
    return rules


def _structural_dropdowns(ws, refs, comp_col, tech_col, epd_col, country_col,
                          dim_col=None, unit_cols=(), first_row=3, part_col=None,
                          sourcing_col=None):
    """Component -> technique and country -> EPD dependent dropdowns.

    The technique list used to be bound to fixed row blocks (C3:C5 offered
    Ground Floor techniques, C6:C8 Beams & Slabs...), which matched the worked
    example and nothing else: add or move a row and the dropdown offered
    another component's techniques. Here it follows the component chosen on
    the same row, wherever that row is.
    """
    ws.data_validations.dataValidation = []
    c = get_column_letter(comp_col)
    n = get_column_letter(country_col)
    comps = refs["components"]
    countries = refs["epd_countries"]

    def rng(col):
        return _col_range(ws, col, first_row)

    if part_col:
        # Building Part first, then the components of that part, as on the
        # web form. All components until a part is picked.
        p = get_column_letter(part_col)
        dv = _list_dv("PARTS")
        dv.add(rng(part_col))
        ws.add_data_validation(dv)
        match = f"MATCH(${p}{first_row},PARTS,0)"
        dv = _list_dv(f'INDIRECT(IF(ISNA({match}),"COMPONENTS_ALL","COMP_"&{match}))',
                      prompt="Pick the Building Part first; this list then shows its components.")
    else:
        dv = _list_dv(comps)
    dv.add(rng(comp_col))
    ws.add_data_validation(dv)
    if sourcing_col:
        dv = _list_dv("SOURCING")
        dv.add(rng(sourcing_col))
        ws.add_data_validation(dv)

    # Not strict: an empty component makes MATCH fail, and a technique typed
    # by hand should reach the importer, which says plainly if it is unknown.
    if tech_col:
        dv = _list_dv(f'INDIRECT("TECH_"&MATCH(${c}{first_row},{comps},0))', strict=False)
        dv.add(rng(tech_col))
        ws.add_data_validation(dv)

    dv = _list_dv(countries, strict=False)
    dv.add(rng(country_col))
    ws.add_data_validation(dv)

    dv = _list_dv(f'INDIRECT("EPD_"&MATCH(${n}{first_row},{countries},0))', strict=False,
                  prompt="Pick the country first; this list then shows its EPDs.")
    dv.add(rng(epd_col))
    ws.add_data_validation(dv)

    if dim_col:
        dv = _list_dv(refs["dimensions"])
        dv.add(rng(dim_col))
        ws.add_data_validation(dv)
    for col in unit_cols:
        dv = _list_dv(refs["units"], strict=False)
        dv.add(rng(col))
        ws.add_data_validation(dv)


def _copy_sheet_layout(wb, source_title, new_title, after_title):
    """A new sheet with the source's header row and column widths, no data."""
    src = wb[source_title]
    ws = wb.create_sheet(new_title, index=wb.sheetnames.index(after_title) + 1)
    for cell in src[1]:
        new = ws.cell(row=1, column=cell.column, value=cell.value)
        if cell.has_style:
            new.font = copy(cell.font)
            new.alignment = copy(cell.alignment)
            new.border = copy(cell.border)
    for key, dim in src.column_dimensions.items():
        ws.column_dimensions[key].width = dim.width
    ws.row_dimensions[1].height = src.row_dimensions[1].height
    return ws


def _rebuild_building_details(ws):
    """Sheet 2 with the web form's fields, keeping the worked example.

    The old sheet had one combined building type ("Office – Grade A"), one
    question for drawings and BoQ together, and lacked seismic zone, floors
    above ground and the annual energy from bills.
    """
    old = {_norm(c.value): ws.cell(row=2, column=c.column).value for c in ws[1] if c.value}

    def pick(*prefixes):
        for key, value in old.items():
            if key.startswith(prefixes):
                return value
        return None

    btype, subtype = pick("building type"), None
    for sep in (" – ", " — ", " - "):
        if isinstance(btype, str) and sep in btype:
            btype, subtype = [p.strip() for p in btype.split(sep, 1)]
            break
    drawings_and_boq = pick("does the building have design drawings", "do you have")
    values = [
        pick("building name"), btype, subtype, None, pick("area climate type"),
        pick("assessment period"), pick("construction year"), pick("total floor area"),
        pick("conditioned floor area"), None, pick("number of floors below"), None,
        pick("has the building", "has the green") or "No",
        drawings_and_boq or "No", drawings_and_boq or "No",
    ]
    ws.delete_cols(1, ws.max_column)
    for col, ((title, note), value) in enumerate(zip(DETAILS_COLUMNS, values), start=1):
        cell = ws.cell(row=1, column=col, value=title)
        if note:
            cell.comment = Comment(note, "BEAT")
        ws.cell(row=2, column=col, value=value)
        ws.column_dimensions[get_column_letter(col)].width = 22
    ws.row_dimensions[1].height = 60


def _drop_leading_type_column(ws):
    if _norm(ws.cell(row=1, column=1).value).startswith("type of cooling"):
        ws.delete_cols(1)


def _add_building_part(ws):
    """Structural sheet as the web form asks it: Title, Building Part, Building
    Component ..., and per material Sourcing and Waste % (22.12.2026).

    The importer recognises this layout by the 'Building Part' header and
    still reads older files without it.
    """
    from pages.models.assembly import AssemblyCategory, AssemblyFamily
    family = {c.name.lower(): str(AssemblyFamily(c.family).label)
              for c in AssemblyCategory.objects.exclude(family="")}
    merged = [str(r) for r in ws.merged_cells.ranges]
    for r in merged:
        ws.unmerge_cells(r)
    ws.insert_cols(2)
    cell = ws.cell(row=1, column=2, value="Building Part")
    _header_note(cell, "As on the web form: Substructure, Superstructure, Envelope & "
                       "Openings or Finishes & Other. The component list follows it.")
    ws.cell(row=1, column=1, value="Title (blank = the component's name)")
    ws.column_dimensions["B"].width = 22
    for row in range(3, ws.max_row + 1):
        comp = ws.cell(row=row, column=3).value
        if comp and str(comp).strip().lower() in family:
            ws.cell(row=row, column=2, value=family[str(comp).strip().lower()])
    _header_note(ws.cell(row=2, column=12),
                 "How much of this material, depending on the component's Dimension "
                 "(as the web form asks it):\n"
                 "Volume or Mass: the material's own volume or mass in the component, "
                 "e.g. 88.2 m3 concrete + 1.8 m3 rebar in a 90 m3 foundation. BEAT "
                 "turns these into shares.\n"
                 "Area, material sold per m2: the NUMBER OF LAYERS, usually 1. Not "
                 "the area.\n"
                 "Area, other materials: the layer thickness in cm.\n"
                 "Pieces: the number of pieces.")
    # "Added Materials" moved one column right; re-merge it over the material
    # columns, now including Sourcing and Waste %.
    ws.merge_cells("J1:O1")
    for col, (head, note) in ((14, ("Sourcing (optional, blank = Auto)",
                                    "Transport (A4), as on the web form: Local (~50 km), "
                                    "National (~300 km) or Imported. Blank uses the "
                                    "country and material default.")),
                              (15, ("Waste % (optional, blank = auto)",
                                    "Construction waste (A5), as on the web form, in "
                                    "percent, e.g. 5. Blank uses the material default."))):
        c = ws.cell(row=2, column=col, value=head)
        _header_note(c, note)
        ws.column_dimensions[get_column_letter(col)].width = 20


def _add_boq_sheet(wb, refs):
    after = "Structural Components - By Comp"
    ws = wb.create_sheet(BOQ_SHEET, index=wb.sheetnames.index(after) + 1)
    widths = [26, 30, 24, 30, 48, 14, 12, 10, 20, 18]
    for col, ((title, note), width) in enumerate(zip(BOQ_HEADERS, widths), start=1):
        cell = ws.cell(row=1, column=col, value=title)
        cell.comment = Comment(note, "BEAT")
        ws.column_dimensions[get_column_letter(col)].width = width
    ws.row_dimensions[1].height = 32
    ws.freeze_panes = "A2"
    _structural_dropdowns(ws, refs, comp_col=4, tech_col=None, epd_col=5,
                          country_col=6, unit_cols=(8,), first_row=2, part_col=3,
                          sourcing_col=9)
    return ws


def _colour_headers(ws):
    rows = [1, 2] if ws.title == "Structural Components - By Comp" else [1]
    for r in rows:
        for cell in _header_cells(ws, r):
            if r == 1 and ws.title == "Structural Components - By Comp" \
                    and _norm(cell.value) == "added materials":
                _style_header(cell, "optional")
                continue
            if _is_calculated(cell.value):
                state = "calculated"
            elif _is_required(ws.title, cell.value):
                state = "required"
            else:
                state = "optional"
            _style_header(cell, state)


def _readme(wb, cat):
    """The first page: a short how-to, then every sheet with a link."""
    ws = wb.create_sheet(README_SHEET)
    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 26
    ws.column_dimensions["C"].width = 70
    carriers = SHEET_NAMES[CARRIER_SHEET]
    parts = SHEET_NAMES["Structural Components - By Comp"], SHEET_NAMES[BOQ_SHEET]
    lines = [
        ("BEAT import template", "title"),
        ("Fill this in and upload it with Import in BEAT. Download a new copy each "
         "time: the dropdown lists come from BEAT.", None),
        ("", None),
        ("How to fill it in", "head"),
        (f"1. Sheets 1, 2, 3 and {carriers.split()[0]} are required.", None),
        ("2. Fill only the system sheets the building has. Leave the rest empty.", None),
        ("3. Use the dropdowns. Hover over a header for a short note.", None),
        ("To jump to a sheet: click its name in the list below, or right-click "
         "the arrows at the bottom left, next to the tabs, for a list of all "
         "sheets.", None),
        ("4. Upload. BEAT names the row and column of anything it cannot read.", None),
        ("", None),
        ("Header colours", "head"),
        ("Required. If it says 'blank = ...', an empty cell takes that value.", "required"),
        ("Optional.", "optional"),
        ("Calculated by BEAT. Leave it empty.", "calculated"),
        ("", None),
        ("The example", "head"),
        (f"The sheets hold a made-up office, '{MOCK_NAME}'. Import it as it is to "
         "see a result, or type over it with your building and delete the rows "
         "you do not need.", None),
        ("", None),
        ("Good to know", "head"),
        (f"Sheet {carriers.split()[0]}: the energy carriers must be within 5% of "
         "what the system sheets add up to, or the import stops and shows both "
         "figures.", None),
        (f"{parts[0]}: a component is one row with its first material; its other "
         "materials go in the rows below, with the component columns empty. For "
         "Volume enter each material's volume (90 m3 foundation = 88.2 m3 "
         "concrete + 1.8 m3 rebar). For Area with a material sold per m2, enter "
         "the number of layers, usually 1.", None),
        (f"Put a material on {parts[0].split()[0]} or {parts[1].split()[0]}, not "
         "both, or it is counted twice.", "warn"),
        ("Pick the country before the EPD name: the EPD list follows the country.", None),
        ("Linking a fan coil to its cooling system is not possible in Excel. Do it "
         "on the web after the import.", None),
        ("", None),
        ("Sheets (click a name to open it)", "head"),
    ]
    row = 1
    for text, kind in lines:
        cell = ws.cell(row=row, column=1, value=text or None)
        if text and kind not in ("required", "optional", "calculated"):
            ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=3)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        if kind == "title":
            cell.font = Font(bold=True, size=14)
        elif kind == "head":
            cell.font = Font(bold=True, size=12)
        elif kind in ("required", "optional", "calculated"):
            ws.cell(row=row, column=1, value={"required": "Green", "optional": "Grey",
                                              "calculated": "Blue"}[kind])
            _style_header(ws.cell(row=row, column=1), kind)
            ws.cell(row=row, column=2, value=text)
            ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=3)
        elif kind == "warn":
            cell.font = Font(bold=True, color="C00000")
        if text and len(text) > 95:
            ws.row_dimensions[row].height = 15 * (len(text) // 95 + 1)
        row += 1

    for col, head in enumerate(("Sheet", "Required?", "What goes in it"), start=1):
        cell = ws.cell(row=row, column=col, value=head)
        cell.font = Font(bold=True)
        cell.fill = FILL_OPTIONAL
    row += 1
    for _section, colour, titles in SECTIONS[1:]:
        for old in titles:
            title = SHEET_NAMES.get(old, old)
            if title not in wb.sheetnames:
                continue
            need, purpose = SHEET_PURPOSE.get(old, ("Optional", SYSTEM_PURPOSE))
            ws.cell(row=row, column=1, value=title)
            _link(ws.cell(row=row, column=1), title)
            mark = ws.cell(row=row, column=2, value=need)
            if need.startswith("Required"):
                mark.fill = FILL_REQUIRED
                mark.font = Font(bold=True)
            ws.cell(row=row, column=3, value=purpose)
            row += 1
    return ws


# --- The mock example (decided 22.12.2026) ----------------------------------
#
# One invented building, filled in on the sheets a small office has, so the
# file imports as downloaded and shows what a finished sheet looks like. Every
# name in it was checked against production on 22.12.2026: Office / Grade A
# (all countries), Phnom Penh, the Office room list, the components and
# techniques, and these Cambodia EPDs. The figures are invented but plausible;
# none is data about a real building.
#
# The example it replaces mixed a worked example with leftover "No" values on
# empty rows, started a new component on every material row, and entered a
# ceramic tile as 240 *layers* on a 240 m2 floor. That pattern reached
# production: 37 materials in 5 buildings (22.12.2026, read-only count).

MOCK_NAME = "MOCK EXAMPLE - delete before use"

MOCK_ROWS = {
    "Building Name and Location": [
        [MOCK_NAME, "Mock address, not a real building", "Cambodia", "Phnom Penh",
         "Phnom Penh", 104.916, 11.5564],
    ],
    DETAILS_SHEET: [
        [MOCK_NAME, "Office", "Grade A", None, "Warm-Humid", 50, 2020, 2400, 2100, 3, 0,
         None, "No", "No", "No"],
    ],
    "Operational Schedule and Temperature": [
        # occupants, h/day, days/week, weeks/year, heating, unit, cooling, unit,
        # renewables %, smart system
        [120, 10, 5, 50, 20, "Celsius", 24, "Celsius", 0, "No"],
    ],
    "Cooling System - Split air cond": [
        # year, refrigerant, charge kg, capacity, unit, units, leakage (blank =
        # default), h, d, w, power kW, EER/COP, label, stars, energy, metric
        [2020, "R-32", 1.0, 3.5, "kW", 20, None, 10, 5, 50, 1.0, 3.5, None, None, None,
         "COP - full load (W/W)"],
        [2020, "R-32", 1.4, 5.0, "kW", 6, None, 8, 5, 50, 1.45, 3.45, None, None, None,
         "COP - full load (W/W)"],
    ],
    "Cooling System - Variable refri": [
        [2020, "R-410A", 12.0, 45, "kW", 2, None, 10, 5, 50, 12.5, 3.6, None, None, None,
         "COP - full load (W/W)"],
    ],
    "Ventilation System - AHU": [
        # units, W/CMH, VSD, DCV, h, d, w, airflow, unit
        [2, 0.6, "Yes", "No", 10, 5, 50, 6000, "CMH"],
    ],
    LIGHTING_SHEET: [
        # room, area, type, fixtures, tubes, W, h, d, w, sensors, label, stars
        ["Work room / Open plan", 1500, "LED Panel", 190, None, 36, 10, 5, 50, "No"],
        ["Meeting room", 200, "LED Downlight", 40, None, 12, 6, 5, 50, "Yes"],
        ["Corridor / Lobby", 450, "LED Tube", 60, None, 18, 12, 7, 52, "No"],
        ["Storage", 100, "Fluorescent T8", 10, 2, 18, 2, 5, 50, "No"],
    ],
    "Lift & Escalator System": [
        [1, None, "Yes"],
    ],
    HOT_WATER_SHEET: [
        # type, fuel, number, h, d, w, power kW, COP/eff, fuel use, unit,
        # heat recovery, efficiency level
        ["Water Heaters", "Electricity", 4, 2, 5, 50, 3.0, None, None, None, "No", 95],
    ],
    CARRIER_SHEET: [
        # The import refuses carriers more than 5 % away from what the system
        # sheets add up to (ENERGY_CARRIER_TOLERANCE). The mock's systems come
        # to 173,189 kWh/yr, so the carrier is set to agree with them.
        ["Electricity", "Grid electricity, whole building (mock figure)", 173000, "kWh/yr"],
    ],
    # Title, Part, Component, Technique, Dimension, Qty, Units, Comment, -,
    # EPD, Country, Qty, Units, Sourcing, Waste %. A component is one row with
    # its quantity; the rows below it with only a material are its other
    # materials. For Volume the material amounts are volumes (BEAT turns them
    # into shares); for Area with a per-m2 EPD it is the number of layers.
    "Structural Components - By Comp": [
        ["Foundations", "Substructure", "Foundations", "In-Situ Reinforced Concrete Foundations",
         "Volume", 90, "m³", None, None, "Ready-mix concrete C25/30", "Cambodia", 88.2, "m³",
         "Local", None],
        [None, None, None, None, None, None, None, None, None,
         "Steel reinforcement (steel rebar)", "Cambodia", 1.8, "m³", "Imported", None],
        ["Ground floor slab", "Superstructure", "Ground Floor", "Reinforced Concrete Slab",
         "Volume", 120, "m³", None, None, "Ready-mix concrete C25/30", "Cambodia", 118, "m³",
         "Local", None],
        [None, None, None, None, None, None, None, None, None,
         "Steel reinforcement (steel rebar)", "Cambodia", 2, "m³", "Imported", None],
        ["Columns", "Superstructure", "Columns", "In-Situ Reinforced Concrete Columns",
         "Volume", 45, "m³", None, None, "Ready-mix concrete C25/30", "Cambodia", 44, "m³",
         "Local", None],
        [None, None, None, None, None, None, None, None, None,
         "Steel reinforcement (steel rebar)", "Cambodia", 1, "m³", "Imported", None],
        ["Upper floor beams and slabs", "Superstructure", "Beams & Slabs",
         "In-Situ Reinforced Concrete Beams", "Volume", 240, "m³", None, None,
         "Ready-mix concrete C25/30", "Cambodia", 235.2, "m³", "Local", None],
        [None, None, None, None, None, None, None, None, None,
         "Steel reinforcement (steel rebar)", "Cambodia", 4.8, "m³", "Imported", None],
        ["Roof slab", "Superstructure", "Roof", "In-Situ Reinforced Concrete Slab",
         "Volume", 120, "m³", None, None, "Ready-mix concrete C25/30", "Cambodia", 117.6, "m³",
         "Local", None],
        [None, None, None, None, None, None, None, None, None,
         "Steel reinforcement (steel rebar)", "Cambodia", 2.4, "m³", "Imported", None],
        ["Floor tiles", "Finishes & Other", "Finishes", "Ceramic Tiles", "Area", 1800, "m²",
         "1 layer of tiles over 1,800 m2", None, "Glazed ceramic floor tiles", "Cambodia", 1,
         "layer", None, 5],
    ],
    BOQ_SHEET: [
        # The walls and windows, which the component sheet above does not
        # include, so nothing is counted twice.
        ["Envelope BoQ (mock)", "Walls and windows from a mock tender BoQ", "Envelope & Openings",
         "External Walls", "Brick (common/facing)", "Cambodia", 180, "t", "Local", 5],
        ["Envelope BoQ (mock)", None, "Envelope & Openings", "External Walls",
         "Cement based plaster", "Cambodia", 30, "t", "National", None],
        ["Envelope BoQ (mock)", None, "Envelope & Openings", "Windows",
         "Float glass", "Cambodia", 6000, "kg", "Imported", None],
        ["Envelope BoQ (mock)", None, "Envelope & Openings", "Windows",
         "Aluminum extruded profile (window frame)", "Cambodia", 1200, "m", "Imported", None],
    ],
}


def _fill_mock_example(wb):
    """Clear every data row, then write the mock building (MOCK_ROWS)."""
    skip = {LISTS_SHEET, EPD_SHEET, PLACES_SHEET, SYSTEM_LISTS_SHEET, "Read me", START_SHEET}
    for ws in wb.worksheets:
        if ws.title in skip or ws.sheet_state != "visible":
            continue
        first = 3 if ws.title == "Structural Components - By Comp" else 2
        for row in ws.iter_rows(min_row=first, max_row=ws.max_row):
            for cell in row:
                if cell.value is not None and not isinstance(cell, MergedCell):
                    cell.value = None
        rows = MOCK_ROWS.get(ws.title)
        if rows is None:
            match = [k for k in MOCK_ROWS if k.startswith(ws.title)]
            rows = MOCK_ROWS[match[0]] if match else []
        for r, values in enumerate(rows, start=first):
            for c, value in enumerate(values, start=1):
                if value is not None:
                    ws.cell(row=r, column=c, value=value)


def build_import_template():
    """Return the import template as xlsx bytes."""
    cat = _catalogue()
    wb = load_workbook(BASE_TEMPLATE)

    refs = _build_lists(wb, cat)

    # Cassette AC: cooling, not ventilation (Africus item 2.1.1).
    for old in ("Ventilation - Cassette AC", "Ventillation System - CeilingWa"):
        if old in wb.sheetnames:
            del wb[old]
    if CASSETTE_SHEET not in wb.sheetnames:
        _copy_sheet_layout(wb, "Cooling System - Split air cond", CASSETTE_SHEET,
                           after_title="Cooling System - Split air cond")

    _rebuild_building_details(wb[DETAILS_SHEET])

    # One layout for all six cooling sheets (Africus item 2.2.1).
    for title in ("Cooling System - Variable refri", "Chiller System - Water cooled c",
                  "Chiller System - Air cooled chi"):
        _drop_leading_type_column(wb[title])

    # The importer reads this column as watts per unit and multiplies by the
    # unit count (_vent_power_kw_from_watts). The header said "Total", so a
    # total typed in was multiplied again.
    for title in ("Ventilation System - Fan Coil", "Ventilation - Exhaust Fan"):
        col = _find_col(wb[title], "total ventilation system power input")
        if col:
            wb[title].cell(row=1, column=col, value=FAN_POWER_LABEL)

    _add_boq_sheet(wb, refs)
    _build_system_lists(wb, cat, refs)
    _align_system_sheets(wb)
    _add_building_part(wb["Structural Components - By Comp"])
    _rebuild_carrier_sheet(wb, refs)
    _fill_mock_example(wb)

    for ws in wb.worksheets:
        if ws.title in (LISTS_SHEET, EPD_SHEET, PLACES_SHEET, SYSTEM_LISTS_SHEET):
            continue
        if ws.title == "Structural Components - By Comp":
            _structural_dropdowns(ws, refs, comp_col=3, tech_col=4, epd_col=10,
                                  country_col=11, dim_col=5, unit_cols=(7, 13),
                                  part_col=2, sourcing_col=14)
        elif ws.title not in (BOQ_SHEET, CARRIER_SHEET):
            _apply_dropdowns(ws, refs)
        _colour_headers(ws)

    _rename_sheets(wb)
    _flag_type_not_in_country(wb)
    _tidy_headers(wb)
    _freeze_headers(wb)
    _readme(wb, cat)
    _order_and_colour(wb)
    _reset_tab_bar(wb)

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def template_filename():
    return f"BEAT_import_template_{datetime.date.today().isoformat()}.xlsx"
