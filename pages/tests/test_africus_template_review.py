"""The fixes for the Africus review of the import template (Rev. 2026-11-11).

One test group per item, named after the item, so a failure says which
finding came back. See docs/data_template_review_response_2026-11-11.md.
"""
import io
import json
import warnings
from decimal import Decimal

import openpyxl
import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.urls import reverse

from pages.models.building import Building

pytestmark = pytest.mark.django_db


# --- fixtures --------------------------------------------------------------

@pytest.fixture
def user(db):
    u = get_user_model().objects.create_user("afr", "afr@example.com", "testpass123")
    EmailAddress.objects.create(user=u, email="afr@example.com", verified=True, primary=True)
    return u


@pytest.fixture
def cambodia(db):
    from cities_light.models import Country
    return Country.objects.get_or_create(
        code2="KH", defaults={"name": "Cambodia", "continent": "AS", "slug": "cambodia"})[0]


@pytest.fixture
def building(db, user, cambodia):
    return Building.objects.create(
        name="Africus review test", total_floor_area=1000.0, created_by=user, country=cambodia)


@pytest.fixture
def rooms(db):
    """BEAT's real room list, loaded the way its management command does."""
    import csv
    from pages.models.building_operation.lighting import LightingSpaceType
    with open("pages/data/lighting_space_types.csv", newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            LightingSpaceType.objects.get_or_create(
                code=row["code"].strip(),
                defaults={"name": row["name"].strip(),
                          "sort_order": int(row["sort_order"] or 100)})
    return {s.name: s.code for s in LightingSpaceType.objects.all()}


@pytest.fixture
def catalogue(db, cambodia):
    """The smallest catalogue the template builder and the BoQ import need."""
    from pages.models.assembly import (
        AssemblyCategory, AssemblyCategoryTechnique, AssemblyTechnique)
    from pages.models.epd import EPD, EPDType, Unit

    beams = AssemblyCategory.objects.get_or_create(name="Beams & Slabs", defaults={"tag": "bs"})[0]
    found = AssemblyCategory.objects.get_or_create(name="Foundations", defaults={"tag": "fd"})[0]
    slab = AssemblyTechnique.objects.get_or_create(name="Reinforced Concrete Slab")[0]
    AssemblyCategoryTechnique.objects.get_or_create(category=beams, technique=slab)
    AssemblyCategoryTechnique.objects.get_or_create(category=beams, technique=None)
    AssemblyCategoryTechnique.objects.get_or_create(category=found, technique=None)

    def epd(name, unit, public=True, conversions=()):
        return EPD.objects.create(
            name=name, names=[{"value": name, "lang": "en"}], country=cambodia,
            UUID="afr-%s" % abs(hash(name)), declared_unit=unit,
            conversions=list(conversions), type=EPDType.GENERIC,
            public=public, draft=False, declared_amount=1)

    return {
        "beams": beams, "found": found, "slab": slab,
        "concrete": epd("Ready-mix concrete C25/30", Unit.M3,
                        conversions=[{"unit": "kg/m^3", "value": "2400"}]),
        "rebar": epd("Steel reinforcement (steel rebar)", Unit.KG),
        "secret": epd("Private supplier mix XYZ", Unit.M3, public=False),
    }


def _post(client, url_name, payload):
    return client.post(reverse(url_name), data=json.dumps(payload),
                       content_type="application/json")


def _built_workbook():
    from pages.import_template import build_import_template
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return openpyxl.load_workbook(io.BytesIO(build_import_template()))


def _rows(ws, first=2):
    return [[None if v is None else str(v).strip() for v in r]
            for r in ws.iter_rows(min_row=first, values_only=True)
            if any(v not in (None, "") for v in r)]


# --- 1.1 required fields are marked ------------------------------------------

def test_1_1_header_colour_says_required_or_not(catalogue, rooms):
    from pages.import_template import FILL_OPTIONAL, FILL_REQUIRED
    wb = _built_workbook()
    loc = {c.value: c.fill.fgColor.rgb for c in wb["1 Location"][1] if c.value}
    assert loc["Country"] == FILL_REQUIRED.fgColor.rgb
    # Was green, like every required column, in the shipped template.
    assert loc["Longitude (Optional)"] == FILL_OPTIONAL.fgColor.rgb
    assert "Read me" in wb.sheetnames


# --- 1.2 room area and room names --------------------------------------------

def test_1_2_a_room_area_with_decimals_is_accepted(rooms):
    from pages.forms.lighting_system_form import LightingSystemForm
    form = LightingSystemForm({
        "room_type": rooms["Classroom"], "area_of_room": "121.5",
        "lighting_bulb_type": "led_bulb", "number_of_bulbs": "18",
        "light_bulb_power_rating_w": "40", "operation_hours_per_workday": "9",
        "workdays_per_week": "5", "workweeks_per_year": "52",
    })
    assert "area_of_room" not in form.errors, form.errors
    assert form.cleaned_data["area_of_room"] == Decimal("121.5")


def test_1_2_an_unknown_room_is_refused_by_name(client, user, building, rooms):
    """Africus's own rows. They used to fail as 'room_type: This field is
    required', which does not say which room or why."""
    client.force_login(user)
    resp = _post(client, "import_lighting_systems", {
        "building_uuid": str(building.uuid),
        "systems": [{"tab": "led", "rows": [
            ["Teachers room", "20.25", "LED (Light emitting diode)", "4", "40", "9", "5", "52", "No"],
        ]}],
    })
    assert resp.status_code == 400
    msg = json.dumps(resp.json()["errors"])
    assert "Teachers room" in msg and "not one of BEAT's room types" in msg


def test_1_2_a_partial_name_is_no_longer_guessed(rooms):
    """'Dining area and corridor' in a school was filed as residential dining."""
    from pages.views.building.import_building import _resolve_room_type
    assert _resolve_room_type("dining area and corridor") is None
    assert _resolve_room_type("room") is None
    assert _resolve_room_type("classroom") == rooms["Classroom"]
    assert _resolve_room_type("office: conference room") == "OFFICE_CONFERENCE"


def test_1_2_the_template_offers_beats_room_types(catalogue, rooms):
    wb = _built_workbook()
    lists = wb["Lists"]
    offered = {lists.cell(r, 7).value for r in range(2, lists.max_row + 1)} - {None}
    assert {"Classroom", "Corridor / Lobby"} <= offered
    assert "Office: Conference Room" not in offered, "legacy types are not offered for new rows"
    # Narrowed to the building type since 22.12.2026, and still strict.
    dvs = [d for d in wb["6 Lighting"].data_validations.dataValidation
           if "ROOMS_ALL" in d.formula1]
    assert dvs and dvs[0].showErrorMessage


# --- 2.1.1 cassette AC is cooling, with refrigerant --------------------------

def test_2_1_1_cassette_rows_import_as_cooling_with_refrigerant(client, user, building):
    from pages.models.building_operation import CoolingSystemAirConditioner
    client.force_login(user)
    resp = _post(client, "import_cooling_systems", {
        "building_uuid": str(building.uuid),
        "systems": [{"tab": "cassette ac", "rows": [
            ["2020", "R-32", "1.2", "5", "kW", "6", "", "10", "6", "50", "1.6", "3.2"],
        ]}],
    })
    assert resp.status_code == 200, resp.content[:400]
    ac = CoolingSystemAirConditioner.objects.get(building=building)
    assert ac.ac_type == "cassette"
    assert ac.refrigerant_quantity_kg == Decimal("1.2")


def test_2_1_1_the_template_has_a_cooling_cassette_sheet(catalogue, rooms):
    wb = _built_workbook()
    assert "4c Cooling - Cassette AC" in wb.sheetnames
    assert "Ventilation - Cassette AC" not in wb.sheetnames
    headers = [str(c.value).strip() for c in wb["4c Cooling - Cassette AC"][1] if c.value]
    assert headers[0].startswith("Year of installation"), headers
    assert any(h.startswith("Refrigerant quantity") for h in headers), headers
    assert not _rows(wb["4c Cooling - Cassette AC"]), "no example rows: they would import twice"


# --- 2.2.1 one layout for all six cooling sheets ------------------------------

def test_2_2_1_vrf_and_chillers_start_with_the_year(catalogue, rooms):
    wb = _built_workbook()
    for title in ("4d Cooling - VRF", "4f Cooling - Water chiller",
                  "4g Cooling - Air chiller"):
        first = str(wb[title].cell(1, 1).value).strip().lower()
        assert first.startswith("year of installation"), (title, first)


@pytest.mark.parametrize("header,row,expected", [
    (["Type of cooling system", "Year of installation"], ["VRF", "2019"], True),
    (["Year of installation", "Type of refrigerants"], ["2019", "R-410A"], False),
    (None, ["VRF", "2019", "R-410A"], True),          # old file, no header sent
    (None, ["2019", "R-410A", "6.5"], False),         # new file, no header sent
    (None, [None, "2019", "R-410A"], True),           # old file, blank type cell
])
def test_2_2_1_both_layouts_are_recognised(header, row, expected):
    from pages.views.building.import_building import _has_leading_type_column
    assert _has_leading_type_column("vrf", header, row) is expected
    assert _has_leading_type_column("split ac", header, row) is False


def test_2_2_1_new_vrf_layout_reads_the_right_columns(client, user, building):
    from pages.models.building_operation import CoolingSystemAirConditioner
    client.force_login(user)
    resp = _post(client, "import_cooling_systems", {
        "building_uuid": str(building.uuid),
        "systems": [{"tab": "vrf", "header": ["Year of installation", "Type of refrigerants"],
                     "rows": [["2019", "R-410A", "6.5", "45", "kW", "3", "", "10", "6", "50", "", "4.0"]]}],
    })
    assert resp.status_code == 200, resp.content[:400]
    ac = CoolingSystemAirConditioner.objects.get(building=building)
    assert ac.year_of_installation == 2019
    assert ac.refrigerant_quantity_kg == Decimal("6.5")


# --- fan coil / exhaust fan power is per unit ---------------------------------

def test_fan_power_column_says_per_unit_in_watts(catalogue, rooms):
    from pages.import_template import FAN_POWER_LABEL
    wb = _built_workbook()
    for title in ("5b Ventilation - Fan coil", "5d Ventilation - Exhaust fan"):
        headers = [str(c.value).strip() for c in wb[title][1] if c.value]
        assert FAN_POWER_LABEL in headers, (title, headers)
        assert not any(h.startswith("Total ventilation system power input") for h in headers)


# --- 2.2.3 / 4.5 technique dropdown follows the component ---------------------

def test_technique_dropdown_follows_the_component_not_the_row(catalogue, rooms):
    wb = _built_workbook()
    ws = wb["10a Structural - Components"]
    tech = [d for d in ws.data_validations.dataValidation if "TECH_" in d.formula1]
    assert tech and str(tech[0].sqref).startswith("D3:"), "one rule for the whole column"
    assert "TECH_1" in wb.defined_names


# --- 3.1 Bill of Quantities ---------------------------------------------------

def test_3_1_boq_rows_become_a_boq_component(client, user, building, catalogue):
    from pages.models.assembly import StructuralProduct
    from pages.models.building import BuildingAssembly
    client.force_login(user)
    resp = _post(client, "import_boq", {"building_uuid": str(building.uuid), "rows": [
        ["Superstructure", "Concrete C25/30 for slab", "Beams & Slabs", "Reinforced Concrete Slab",
         "Ready-mix concrete C25/30", "Cambodia", "158", "m3"],
        ["Superstructure", "Rebar", "Beams & Slabs", "", "Steel reinforcement (steel rebar)",
         "Cambodia", "12.5", "t"],
    ]})
    assert resp.status_code == 200, resp.content[:500]
    ba = BuildingAssembly.objects.get(building=building)
    assert ba.assembly.is_boq and ba.assembly.name == "Superstructure"
    assert ba.quantity == 1
    products = {p.epd.name: p for p in StructuralProduct.objects.filter(assembly=ba.assembly)}
    assert products["Ready-mix concrete C25/30"].quantity == Decimal("158")
    assert products["Ready-mix concrete C25/30"].classification.technique == catalogue["slab"]
    # 12.5 t of a per-kg EPD is stored as 12,500 kg: exact, no density needed.
    assert products["Steel reinforcement (steel rebar)"].input_unit == "kg"
    assert products["Steel reinforcement (steel rebar)"].quantity == Decimal("12500")


def test_3_1_a_unit_the_epd_cannot_take_is_refused_with_the_options(client, user, building, catalogue):
    client.force_login(user)
    resp = _post(client, "import_boq", {"building_uuid": str(building.uuid), "rows": [
        ["", "", "Foundations", "", "Steel reinforcement (steel rebar)", "Cambodia", "40", "m2"],
    ]})
    assert resp.status_code == 400
    msg = json.dumps(resp.json()["errors"])
    assert "cannot be given in m2" in msg and "kg" in msg


def test_3_1_one_bad_row_saves_nothing(client, user, building, catalogue):
    from pages.models.building import BuildingAssembly
    client.force_login(user)
    resp = _post(client, "import_boq", {"building_uuid": str(building.uuid), "rows": [
        ["", "", "Foundations", "", "Ready-mix concrete C25/30", "Cambodia", "20", "m3"],
        ["", "", "Not a component", "", "Ready-mix concrete C25/30", "Cambodia", "20", "m3"],
    ]})
    assert resp.status_code == 400
    assert not BuildingAssembly.objects.filter(building=building).exists()


def test_3_1_the_template_has_a_boq_sheet(catalogue, rooms):
    wb = _built_workbook()
    assert "10b Structural - BoQ" in wb.sheetnames
    headers = [c.value for c in wb["10b Structural - BoQ"][1]]
    # The web form's BoQ dialog layout, decided 22.12.2026.
    assert headers[0] == "BoQ name" and headers[3] == "Building Component"
    assert headers[6] == "Quantity"


# --- 3.2 EPD list from the catalogue ------------------------------------------

def test_3_2_the_epd_dropdown_lists_public_epds_of_the_chosen_country(catalogue, rooms):
    wb = _built_workbook()
    epds = wb["EPD list"]
    assert epds.cell(1, 1).value == "Cambodia"
    names = {epds.cell(r, 1).value for r in range(2, epds.max_row + 1)}
    assert "Ready-mix concrete C25/30" in names
    # A private EPD's name belongs to its owner.
    assert "Private supplier mix XYZ" not in names
    ws = wb["10a Structural - Components"]
    assert any("EPD_" in d.formula1 and "$K3" in d.formula1
               for d in ws.data_validations.dataValidation)


def test_3_2_download_needs_a_login_and_serves_xlsx(client, user, catalogue, rooms):
    url = reverse("import_template_download")
    assert client.get(url).status_code == 302
    client.force_login(user)
    resp = client.get(url)
    assert resp.status_code == 200
    assert resp["Content-Type"].startswith("application/vnd.openxmlformats")
    assert "BEAT_import_template_" in resp["Content-Disposition"]


# --- the generated example still imports --------------------------------------

def test_the_generated_examples_import(client, user, building, catalogue, rooms):
    """The worked example people type over must be one BEAT accepts."""
    wb = _built_workbook()
    client.force_login(user)

    def sheet(title, first=2):
        ws = wb[title]
        return [[None if v is None else str(v).strip() for v in r]
                for r in ws.iter_rows(min_row=first, values_only=True)
                if any(v not in (None, "") and str(v).strip().lower() not in ("no", "yes")
                       for v in r)]

    for title, key in (("4b Cooling - Split AC", "split ac"),
                       ("4d Cooling - VRF", "vrf")):
        rows = sheet(title)
        if not rows:
            continue
        header = [c.value for c in wb[title][1]]
        resp = _post(client, "import_cooling_systems", {
            "building_uuid": str(building.uuid),
            "systems": [{"tab": key, "rows": rows, "header": header}]})
        assert resp.status_code == 200, (title, resp.content[:400])

    rows = sheet("6 Lighting")
    resp = _post(client, "import_lighting_systems", {
        "building_uuid": str(building.uuid), "systems": [{"tab": "all", "rows": rows}]})
    assert resp.status_code == 200, resp.content[:400]

    rows = sheet("8 Hot water")
    resp = _post(client, "import_hot_water_systems", {
        "building_uuid": str(building.uuid), "systems": [{"tab": "all", "rows": rows}]})
    assert resp.status_code == 200, resp.content[:400]


# =============================================================================
# Sheets 1 and 2 follow the web form's "Building Name & Location" and
# "2 Building details" pages (22.12.2026). Before, the template lacked seismic
# zone, floors above ground, the bill total, a separate sub-type and separate
# drawings and BoQ questions, and region was optional only in the import.
# =============================================================================

@pytest.fixture
def india(db):
    from cities_light.models import Country
    return Country.objects.get_or_create(
        code2="IN", defaults={"name": "India", "continent": "AS", "slug": "india"})[0]


@pytest.fixture
def places(db, cambodia):
    """Two regions of Cambodia that both have a town called 'Kampong'."""
    from cities_light.models import City, Region
    pp = Region.objects.get_or_create(name="Phnom Penh", country=cambodia,
                                      defaults={"slug": "pp-r"})[0]
    kd = Region.objects.get_or_create(name="Kandal", country=cambodia,
                                      defaults={"slug": "kd-r"})[0]
    return {
        "pp": pp, "kd": kd,
        "pp_city": City.objects.get_or_create(name="Phnom Penh", country=cambodia, region=pp,
                                              defaults={"slug": "pp-c"})[0],
        "kampong_pp": City.objects.get_or_create(name="Kampong", country=cambodia, region=pp,
                                                 defaults={"slug": "kampong-pp"})[0],
        "kampong_kd": City.objects.get_or_create(name="Kampong", country=cambodia, region=kd,
                                                 defaults={"slug": "kampong-kd"})[0],
    }


@pytest.fixture
def building_types(db, india):
    """The shared Office list, and India's own list that lacks it."""
    from pages.models.building import BuildingCategory, BuildingSubcategory, CategorySubcategory
    office = BuildingCategory.objects.get_or_create(name="Office")[0]
    grade_a = BuildingSubcategory.objects.get_or_create(name="Grade A")[0]
    ob = BuildingCategory.objects.get_or_create(name="Office/Business")[0]
    day = BuildingSubcategory.objects.get_or_create(name="Day time use")[0]
    CategorySubcategory.objects.get_or_create(category=office, subcategory=grade_a, country=None)
    CategorySubcategory.objects.get_or_create(category=ob, subcategory=day, country=india)


@pytest.fixture
def climate(db):
    from pages.models.climate_type import ClimateType
    return ClimateType.objects.get_or_create(name="warm-humid")[0]


def _details(client, building, **fields):
    data = {"building_uuid": str(building.uuid), "building_type": "Office",
            "building_subtype": "Grade A", "climate_type": "warm-humid",
            "assessment_period": "50", "total_floor_area": "5673"}
    data.update(fields)
    return client.post(reverse("import_building_details"), data=data)


def test_location_region_is_required_like_the_web_form(client, user, places):
    client.force_login(user)
    resp = _post(client, "import_building_name_location", {
        "building_name": "A", "address": "B", "country": "Cambodia", "city": "Phnom Penh"})
    assert resp.status_code == 400
    assert "Region or State is required" in json.dumps(resp.json()["errors"])


def test_location_city_is_found_within_its_region(client, user, places):
    """'Kampong' is in both regions. A country-wide match took the first."""
    client.force_login(user)
    resp = _post(client, "import_building_name_location", {
        "building_name": "A", "address": "B", "country": "Cambodia",
        "region": "Kandal", "city": "Kampong"})
    assert resp.status_code == 200, resp.content
    b = Building.objects.get(uuid=resp.json()["building_uuid"])
    assert b.city_id == places["kampong_kd"].id and b.region_id == places["kd"].id


def test_details_saves_every_web_form_field(client, user, building, building_types, climate):
    from pages.models.building_operation.energy_summary import EnergySummary
    client.force_login(user)
    resp = _details(client, building, seismic_zone="moderate", construction_year="2018",
                    conditioned_floor_area="2269", floors_above_ground="4",
                    floors_below_ground="1", bill_total_kwh="250000")
    assert resp.status_code == 200, resp.content
    building.refresh_from_db()
    assert building.category.subcategory.name == "Grade A"
    assert building.seismic_zone == "Moderate", "stored as the web form stores it"
    assert building.floors_above_ground == 4 and building.floors_below_ground == 1
    assert EnergySummary.objects.get(building=building).total_override_kwh == Decimal("250000")


def test_details_old_combined_building_type_still_imports(client, user, building, building_types, climate):
    client.force_login(user)
    resp = _details(client, building, building_type="Office – Grade A", building_subtype="")
    assert resp.status_code == 200, resp.content


def test_details_building_type_must_be_one_the_country_offers(client, user, india, building_types, climate):
    """India has its own list; the shared 'Office - Grade A' is not on it."""
    b = Building.objects.create(name="Pune", total_floor_area=100, created_by=user, country=india)
    client.force_login(user)
    resp = _details(client, b)
    assert resp.status_code == 400
    assert "for India" in json.dumps(resp.json()["errors"])
    assert _details(client, b, building_type="Office/Business",
                    building_subtype="Day time use").status_code == 200


def test_details_seismic_zone_outside_the_countrys_list_is_refused(client, user, building, building_types, climate):
    client.force_login(user)
    resp = _details(client, building, seismic_zone="Zone III")   # an Indian zone, building in Cambodia
    assert resp.status_code == 400
    assert "Low, Moderate, High, Very High" in json.dumps(resp.json()["errors"])


def test_details_yes_without_files_is_upload_later(client, user, building, building_types, climate):
    """BoQ 'Yes' without a file used to stop the import. The web form saves it
    as available, upload pending; so does the import now."""
    client.force_login(user)
    resp = _details(client, building, has_certification="Yes",
                    has_design_drawings="Yes", has_boq="Yes")
    assert resp.status_code == 200, resp.content
    building.refresh_from_db()
    assert building.has_certification
    assert building.design_drawings_status == "available_pending"
    assert building.boq_status == "available_pending"


def test_details_drawing_files_are_saved_as_drawings(client, user, building, building_types, climate, settings, tmp_path):
    from django.core.files.uploadedfile import SimpleUploadedFile
    settings.MEDIA_ROOT = str(tmp_path)
    client.force_login(user)
    pdf = SimpleUploadedFile("plan.pdf", b"%PDF-1.4 test", content_type="application/pdf")
    resp = _details(client, building, has_design_drawings="Yes", design_drawing_files=pdf)
    assert resp.status_code == 200, resp.content
    building.refresh_from_db()
    assert building.design_drawings_status == "uploaded"
    assert building.boq_files.get().file_type == "drawing"
    assert building.boq_status == "not_available"


def test_api_and_dialog_share_one_building_details_implementation():
    """They were two copies of the same 150 lines (AGENTS.md rule 3)."""
    import inspect
    from api.views.buildings import BuildingImportDetailsView
    src = inspect.getsource(BuildingImportDetailsView.post)
    assert "apply_building_details(" in src
    assert "_resolve_building_type(" not in src


def test_template_sheet_2_matches_the_web_form(catalogue, rooms):
    from pages.import_template import DETAILS_COLUMNS
    wb = _built_workbook()
    ws = wb["2 Building details"]
    headers = [c.value for c in ws[1] if c.value]
    assert headers == [h for h, _ in DETAILS_COLUMNS]
    row = {h: ws.cell(2, i + 1).value for i, h in enumerate(headers)}
    assert row["Building type"] == "Office" and row["Building sub-type"] == "Grade A", \
        "the example's combined 'Office – Grade A' is split into the two columns"


def test_template_location_dropdowns_follow_each_other(catalogue, rooms, places):
    wb = _built_workbook()
    f = {str(d.sqref): d.formula1 for d in wb["1 Location"].data_validations.dataValidation}
    assert "REG_" in f["D2"] and "$C2" in f["D2"]
    assert "CITY_" in f["E2"] and "$D2" in f["E2"]
    d = {str(x.sqref): x.formula1 for x in wb["2 Building details"].data_validations.dataValidation}
    assert "BT_" in d["B2"] and "ST_" in d["C2"] and "SEIS_IN" in d["D2"]


def test_template_example_building_imports_through_sheets_1_and_2(client, user, catalogue, rooms, places,
                                                                    building_types, climate):
    """The worked example on the first two sheets must be one BEAT accepts."""
    wb = _built_workbook()

    def row(title):
        ws = wb[title]
        return {str(c.value).lower(): ("" if ws.cell(2, c.column).value is None
                                       else str(ws.cell(2, c.column).value))
                for c in ws[1] if c.value}

    def get(r, word):
        return next((v for k, v in r.items() if word in k), "")

    client.force_login(user)
    t1 = row("1 Location")
    resp = _post(client, "import_building_name_location", {
        "building_name": get(t1, "building name"), "address": get(t1, "address"),
        "country": get(t1, "country"), "region": get(t1, "region"), "city": get(t1, "city")})
    assert resp.status_code == 200, resp.content
    b = Building.objects.get(uuid=resp.json()["building_uuid"])

    t2 = row("2 Building details")
    resp = client.post(reverse("import_building_details"), data={
        "building_uuid": str(b.uuid),
        "building_type": get(t2, "building type"), "building_subtype": get(t2, "building sub-type"),
        "seismic_zone": get(t2, "seismic"), "climate_type": get(t2, "climate"),
        "assessment_period": get(t2, "assessment period"), "total_floor_area": get(t2, "total floor area"),
        "conditioned_floor_area": get(t2, "conditioned floor area"),
        "construction_year": get(t2, "construction year"),
        "floors_below_ground": get(t2, "floors below ground"),
        "has_certification": get(t2, "certification"),
        "has_design_drawings": get(t2, "design drawings"), "has_boq": get(t2, "bill of quantities")})
    assert resp.status_code == 200, resp.content


# =============================================================================
# Appliance sheets follow the web dialogs (22.12.2026): refrigerant type and
# every other select is a dropdown with the web form's choices, and the
# fields the dialogs ask for are on the sheets.
# =============================================================================

COOLING_TITLES = (
    "4a Cooling - Window AC", "4b Cooling - Split AC",
    "4c Cooling - Cassette AC", "4d Cooling - VRF",
    "4e Cooling - Packaged", "4f Cooling - Water chiller",
    "4g Cooling - Air chiller",
)
# 0-based column the importer reads "What this electricity figure covers" from.
BOUNDARY_COLUMN = {
    "4a Cooling - Window AC": 16, "4b Cooling - Split AC": 16,
    "4c Cooling - Cassette AC": 16, "4d Cooling - VRF": 16,
    # 17 in the template (its unused column 13 was removed); the importer puts
    # a blank back and reads 18.
    "4e Cooling - Packaged": 17, "4f Cooling - Water chiller": 19,
    "4g Cooling - Air chiller": 18,
}


def _dropdowns(ws):
    """{0-based column: formula} of a sheet's dropdowns."""
    out = {}
    for dv in ws.data_validations.dataValidation:
        for rng in dv.sqref.ranges:
            out[rng.min_col - 1] = dv.formula1
    return out


def _col(ws, prefix):
    for c in ws[1]:
        if c.value and str(c.value).strip().lower().startswith(prefix):
            return c.column - 1
    return None


def test_every_cooling_sheet_offers_the_web_forms_refrigerants(catalogue, rooms):
    from pages.models.building_operation.chilling import RefrigerantType
    wb = _built_workbook()
    listed = [c.value for c in wb["System lists"]["A"][1:] if c.value]
    assert listed == [str(label) for _, label in RefrigerantType.choices]
    for title in COOLING_TITLES:
        ws = wb[title]
        assert _dropdowns(ws).get(_col(ws, "type of refrigerants")) == "REFRIGERANTS", title


def test_cooling_sheets_carry_every_web_select(catalogue, rooms):
    wb = _built_workbook()
    for title in COOLING_TITLES:
        ws = wb[title]
        dv = _dropdowns(ws)
        assert dv.get(_col(ws, "energy efficiency label")) == "AC_LABELS", title
        assert dv.get(_col(ws, "number of stars")) == "STARS", title
        assert _col(ws, "what this electricity figure covers") == BOUNDARY_COLUMN[title], title
        assert dv.get(BOUNDARY_COLUMN[title]) == "BOUNDARY", title
        if title.startswith("Cooling"):
            assert dv.get(_col(ws, "efficiency metric")) == "METRICS", title
    pk = wb["4e Cooling - Packaged"]
    assert _dropdowns(pk).get(0) == "PACKAGED"
    assert wb["4d Cooling - VRF"].cell(row=1, column=6).value == "Number of outdoor units"


def test_lighting_hot_water_and_fan_sheets_carry_their_selects(catalogue, rooms):
    wb = _built_workbook()
    ws = wb["6 Lighting"]
    dv = _dropdowns(ws)
    assert dv.get(_col(ws, "type of lighting system")) == "LIGHT_ALL"
    assert dv.get(_col(ws, "energy efficiency label")) == "LIGHT_LABELS"
    assert dv.get(_col(ws, "number of stars")) == "STARS"
    hw = wb["8 Hot water"]
    hdv = _dropdowns(hw)
    assert hdv.get(_col(hw, "type of hot water system")) == "HWS_TYPES"
    assert "FUEL_ALL" in hdv.get(_col(hw, "fuel type")) and "HWS_TYPES" in hdv.get(_col(hw, "fuel type"))
    assert _col(hw, "cop / baseline efficiency") is not None
    assert _col(wb["7 Lift and escalator"], "annual lift system energy") == 3
    fan = wb["5d Ventilation - Exhaust fan"]
    assert _dropdowns(fan).get(_col(fan, "number of stars")) == "STARS"


def test_room_dropdown_follows_the_building_type(catalogue, rooms):
    wb = _built_workbook()
    formula = _dropdowns(wb["6 Lighting"])[0]
    assert "'2 Building details'!$B$2" in formula
    assert "ROOMS_ALL" in formula and '"ROOM_"' in formula


def test_hot_water_fuels_and_boiler_units_match_the_web_form():
    """The importer's copy of the web form's fuel lists cannot drift."""
    import re
    from pages.views.building.import_building import BOILER_FUEL_UNITS, HWS_FUELS
    html = open("templates/pages/add-building/components/operational-details/"
                "hot-water-system.html", encoding="utf-8").read()
    js = re.search(r"BOILER_FUEL_UNITS = \{(.*?)\};", html, re.S).group(1)
    assert dict(re.findall(r"'([\w-]+)':\s*'([^']+)'", js)) == BOILER_FUEL_UNITS
    # The three fuel selects, in the order the templates appear.
    selects = re.findall(r'name="fuel_type".*?</select>', html, re.S)
    found = [re.findall(r'<option value="([\w-]+)"', sel) for sel in selects]
    assert found == [HWS_FUELS["heat-pump"], HWS_FUELS["boiler"], HWS_FUELS["solar"]]


# --- the importer accepts what the dropdowns offer --------------------------

def _split_row(**over):
    row = ["2018", "R-410A", "1.8", "5", "kW", "4", "6", "10", "6", "50", "1.5", "3.3",
           "", "", "", "", ""]
    for i, v in over.items():
        row[int(i[1:])] = v
    return row


@pytest.mark.parametrize("text,code", [
    ("R-290 (Propane)", "R-290"), ("R-410A", "R-410A"), ("r410a", "R-410A"), ("R-32", "R-32"),
])
def test_refrigerant_labels_and_nameplate_spellings_import(text, code):
    from pages.views.building.import_building import _parse_cooling_rows
    row = _split_row(c1=text)
    assert _parse_cooling_rows("split ac", [row])[0]["type_of_refrigerants"] == code


def test_web_labels_import_for_metric_and_energy_boundary(client, user, building):
    from pages.models.building_operation import CoolingSystemAirConditioner
    client.force_login(user)
    row = _split_row(c15="ISEER - seasonal (W/W)",
                     c16="Complete system, including indoor fans")
    resp = _post(client, "import_cooling_systems", {
        "building_uuid": str(building.uuid), "systems": [{"tab": "split ac", "rows": [row]}]})
    assert resp.status_code == 200, resp.content[:400]
    ac = CoolingSystemAirConditioner.objects.get(building=building)
    assert ac.efficiency_metric == "iseer"
    assert ac.energy_boundary == "complete_system"


def test_chiller_energy_boundary_is_saved():
    """The web dialog shows it for chillers; the form used to drop it."""
    from pages.forms.cooling_system_form import CoolingSystemChillerForm
    assert "energy_boundary" in CoolingSystemChillerForm().fields


@pytest.mark.parametrize("unit,kw", [("BTU/hr", "3.516"), ("btu_hr", "3.516"),
                                      ("Ton", "42192.000"), ("kW", "12000.000")])
def test_cooling_capacity_unit_as_the_dropdown_spells_it(unit, kw):
    """'BTU/hr' (the dropdown's text) used to fall back to a factor of 1, so a
    12,000 BTU/hr unit was saved as 12,000 kW."""
    from pages.forms.cooling_system_form import CoolingSystemAirConditionerForm
    from pages.views.building.import_building import _parse_cooling_rows
    row = _parse_cooling_rows("split ac", [_split_row(c3="12000", c4=unit)])[0]
    row.pop("cooling_system_type")
    form = CoolingSystemAirConditionerForm(row)
    assert form.is_valid(), form.errors
    assert form.cleaned_data["cooling_capacity_per_unit_kw"] == Decimal(kw)


def test_an_unknown_capacity_unit_is_refused():
    from pages.forms.cooling_system_form import CoolingSystemAirConditionerForm
    from pages.views.building.import_building import _parse_cooling_rows
    row = _parse_cooling_rows("split ac", [_split_row(c4="MBH")])[0]
    row.pop("cooling_system_type")
    form = CoolingSystemAirConditionerForm(row)
    assert not form.is_valid()
    assert "MBH" in str(form.errors)


def test_a_cooling_row_without_what_the_web_form_requires_is_refused(client, user, building):
    client.force_login(user)
    row = _split_row(c7="", c11="")   # no hours, no EER/COP
    resp = _post(client, "import_cooling_systems", {
        "building_uuid": str(building.uuid), "systems": [{"tab": "split ac", "rows": [row]}]})
    assert resp.status_code == 400
    errors = json.dumps(resp.json()["errors"])
    assert "Hours/Day" in errors and "EER/ISEER/COP" in errors


@pytest.mark.parametrize("text,expected", [
    ("LED Panel", "LED_PANEL"), ("LED Bulb", "LED_BULB"), ("", "LED_BULB"),
    ("LED (Light emitting diode)", "LED_BULB"),
])
def test_lighting_type_labels_import(text, expected, rooms):
    from pages.views.building.import_building import _parse_lighting_rows
    row = ["Work room / Open plan", "100", text, "10", "18", "10", "5", "50", "No", "", ""]
    assert _parse_lighting_rows("led", [row])[0]["lighting_bulb_type"] == expected


def test_a_lighting_type_on_the_wrong_sheet_is_refused(rooms):
    from pages.forms.lighting_system_form import LightingSystemForm
    from pages.views.building.import_building import _parse_lighting_rows
    row = ["Work room / Open plan", "100", "Fluorescent T5", "10", "18", "10", "5", "50", "No", "", ""]
    parsed = _parse_lighting_rows("led", [row])[0]
    assert parsed["lighting_bulb_type"] not in ("FLUORESCENT_T5",)
    assert not LightingSystemForm(parsed).is_valid()


def test_lighting_energy_label_web_text_imports(rooms):
    from pages.views.building.import_building import _parse_lighting_rows
    row = ["Work room / Open plan", "100", "LED Bulb", "10", "18", "10", "5", "50", "No",
           "EGAT Label No", "5"]
    assert _parse_lighting_rows("led", [row])[0]["energy_efficiency_label"] == "EGAT"


def _hws(client, building, tab, row):
    return _post(client, "import_hot_water_systems", {
        "building_uuid": str(building.uuid), "systems": [{"tab": tab, "rows": [row]}]})


def test_a_boiler_without_a_fuel_is_refused_not_made_electric(client, user, building):
    client.force_login(user)
    resp = _hws(client, building, "boiler",
                ["Boiler", "", "1", "8", "5", "50", "100", "1000", "", "No", "85"])
    assert resp.status_code == 400
    assert "Fuel type is required" in json.dumps(resp.json())


def test_a_fuel_the_web_form_does_not_offer_is_refused(client, user, building):
    client.force_login(user)
    resp = _hws(client, building, "boiler",
                ["Boiler", "Solar", "1", "8", "5", "50", "100", "1000", "", "No", "85"])
    assert resp.status_code == 400
    assert "not offered" in json.dumps(resp.json())


def test_boiler_unit_follows_the_fuel_and_cop_comes_from_the_level(client, user, building):
    from pages.models.building_operation import HotWaterSystem
    client.force_login(user)
    resp = _hws(client, building, "boiler",
                ["Boiler", "Natural Gas", "1", "8", "5", "50", "100", "1000", "litres", "No", "85"])
    assert resp.status_code == 200, resp.content[:400]
    hws = HotWaterSystem.objects.get(building=building)
    assert hws.fuel_type == "natural-gas"
    assert hws.fuel_consumption_unit == "m³/year"
    assert hws.baseline_efficiency == Decimal("0.85")


def test_a_given_water_heater_cop_is_kept(client, user, building):
    from pages.models.building_operation import HotWaterSystem
    client.force_login(user)
    resp = _hws(client, building, "water-heater",
                ["Water Heaters", "Electricity", "6", "2", "6", "50", "3.5", "No", "95", "0.9"])
    assert resp.status_code == 200, resp.content[:400]
    assert HotWaterSystem.objects.get(building=building).baseline_efficiency == Decimal("0.9")


def test_a_heat_pump_with_no_fuel_is_electric(client, user, building):
    from pages.models.building_operation import HotWaterSystem
    client.force_login(user)
    resp = _hws(client, building, "heat-pump",
                ["", "", "2", "8", "5", "50", "3.5", "5", "No", "90"])
    assert resp.status_code == 200, resp.content[:400]
    assert HotWaterSystem.objects.get(building=building).fuel_type == "electricity"


def test_a_boiler_without_fuel_consumption_still_imports(client, user, building):
    """Display only, so not refused (test_import_building relies on it)."""
    client.force_login(user)
    resp = _hws(client, building, "boiler",
                ["Boiler", "Diesel", "1", "8", "5", "50", "100", "", "", "No", "85"])
    assert resp.status_code == 200, resp.content[:400]


def test_the_lift_sheet_takes_a_metered_figure(client, user, building):
    from pages.models.building_operation import LiftEscalatorSystem
    client.force_login(user)
    resp = _post(client, "import_lift_escalator", {
        "building_uuid": str(building.uuid), "rows": [["2", "No", "Yes", "12000"]]})
    assert resp.status_code == 200, resp.content[:400]
    lift = LiftEscalatorSystem.objects.get(building=building)
    assert lift.annual_energy_consumption_kwh == Decimal("12000")


def test_api_imports_use_the_same_checks():
    """The admin API's importers must refuse what the dialog refuses."""
    import inspect
    from api.views import buildings
    src = inspect.getsource(buildings)
    assert src.count("web_required_errors(") >= 3
    assert "'annual_energy_consumption': _str(row[3])" in src



# =============================================================================
# Colours, layout and energy carriers follow the web form (22.12.2026, second
# round): defaulted starred fields are green, the unused packaged column is
# gone, Read me and Start here come first, carriers use the web form's words.
# =============================================================================

GREEN = ("FF92D050", "0092D050")


def _is_green(ws, prefix):
    for c in ws[1]:
        if c.value and str(c.value).strip().lower().startswith(prefix):
            return c.fill.fgColor.rgb in GREEN
    raise AssertionError(f"{prefix!r} not on {ws.title}")


def test_defaulted_starred_fields_are_green_and_say_their_default(catalogue, rooms):
    wb = _built_workbook()
    for title in COOLING_TITLES:
        ws = wb[title]
        assert _is_green(ws, "baseline leakage factor"), title
        col = _col(ws, "baseline leakage factor")
        assert "blank = 2%" in ws.cell(row=1, column=col + 1).value
    assert _is_green(wb["4b Cooling - Split AC"], "efficiency metric")
    assert _is_green(wb["4g Cooling - Air chiller"], "installation of variable speed")
    assert _is_green(wb["6 Lighting"], "installation of sensors")
    assert _is_green(wb["8 Hot water"], "hot water system power input")
    assert _is_green(wb["7 Lift and escalator"], "installation of vvvf")


def test_the_unused_packaged_column_is_gone(catalogue, rooms):
    wb = _built_workbook()
    headers = [str(c.value or "").lower() for c in wb["4e Cooling - Packaged"][1]]
    assert not any(h.startswith("total annual energy consumption (kwh/yr)") for h in headers)
    assert not any("not used" in h for h in headers)


def test_both_packaged_layouts_read_the_same():
    from pages.views.building.import_building import _parse_cooling_rows
    old_header = ["System sub-type", "Year", "Ref", "Qty", "Cap", "Unit", "Units", "Leak",
                  "H", "D", "W", "Power", "EER", "Total annual energy consumption (kWh/yr)",
                  "Label", "Stars", "Total annual energy consumption of cooling system",
                  "Efficiency metric", "What this electricity figure covers"]
    new_header = old_header[:13] + old_header[14:]
    core = ["Rooftop Unit", "2019", "R-410A", "5", "30", "kW", "2", "", "10", "6", "50", "", "3.2"]
    tail = ["B", "4", "", "EER (W/W)", "Outdoor unit / chiller only"]
    old = _parse_cooling_rows("packagedductab", [core + [""] + tail], old_header)[0]
    new = _parse_cooling_rows("packagedductab", [core + tail], new_header)[0]
    assert old == new
    assert new["packaged_subtype"] == "rooftop"
    assert new["energy_efficiency_label"] == "B" and new["number_of_stars"] == "4"
    assert new["efficiency_metric"] == "eer_ww"
    assert new["energy_boundary"] == "equipment_only"


def test_carrier_sheet_asks_what_the_web_form_asks(catalogue, rooms):
    wb = _built_workbook()
    ws = wb["9 Energy carriers"]
    assert [c.value for c in ws[1]][:4] == [
        "Energy carrier (factor of the building's country)", "Description (optional)",
        "Annual quantity", "Unit"]
    dv = _dropdowns(ws)
    assert dv.get(0) == "CARRIERS" and dv.get(3) == "CARRIER_UNITS"


@pytest.mark.parametrize("unit,stored", [("kWh/yr", "kwh"), ("liter/yr", "liter"),
                                          ("m³/yr", "m3"), ("kg/yr", "kg")])
def test_carrier_units_as_the_web_form_spells_them(client, user, building, unit, stored):
    from pages.models.building import OperationalProduct
    from pages.models.epd import EPD, EPDType, MaterialCategory, Unit
    root = MaterialCategory.objects.get_or_create(
        category_id="9", defaults={"name_en": "Others", "name_de": "Others", "level": 1})[0]
    parent = MaterialCategory.objects.get_or_create(
        category_id="9.2", defaults={"name_en": "Energy carrier", "name_de": "E",
                                     "level": 2, "parent": root})[0]
    child = MaterialCategory.objects.get_or_create(
        category_id="9.2.d", defaults={"name_en": "Diesel", "name_de": "Diesel",
                                       "level": 3, "parent": parent})[0]
    EPD.objects.create(name="Diesel", names=[{"value": "Diesel", "lang": "en"}],
                       country=building.country, UUID="afr-diesel", declared_unit=Unit.KWH,
                       type=EPDType.GENERIC, public=True, draft=False, declared_amount=1,
                       category=child, created_by=user,
                       conversions=[{"unit": "kg", "value": "11.9"},
                                    {"unit": "kg/m^3", "value": "840"}])
    client.force_login(user)
    resp = _post(client, "import_energy_carriers", {
        "building_uuid": str(building.uuid), "rows": [["Diesel", "", "100", unit]]})
    assert resp.status_code == 200, resp.content[:400]
    assert OperationalProduct.objects.get(building=building).input_unit == stored


def test_cfm_airflow_is_converted_like_the_web_form():
    from pages.views.building.import_building import _parse_ventilation_rows
    from pages.models.building_operation.ventilation import VentilationType
    cmh = _parse_ventilation_rows(VentilationType.AHU,
                                  [["1", "1.0", "No", "No", "10", "5", "50", "1000", "CMH"]])[0]
    cfm = _parse_ventilation_rows(VentilationType.AHU,
                                  [["1", "1.0", "No", "No", "10", "5", "50", "1000", "CFM"]])[0]
    assert float(cfm["power_input"]) == pytest.approx(float(cmh["power_input"]) * 1.699, rel=1e-3)


def test_a_fluorescent_row_without_tubes_is_refused(client, user, building, rooms):
    client.force_login(user)
    row = ["Work room / Open plan", "100", "Fluorescent T8", "10", "", "36",
           "10", "5", "50", "No", "", ""]
    resp = _post(client, "import_lighting_systems", {
        "building_uuid": str(building.uuid), "systems": [{"tab": "fluorescent", "rows": [row]}]})
    assert resp.status_code == 400
    assert "tubes per fixture is required" in json.dumps(resp.json())


def test_a_building_with_one_cooling_and_one_fan_sheet_imports(client, user, building):
    """Every other system sheet empty: each importer skips an empty sheet."""
    client.force_login(user)
    resp = _post(client, "import_cooling_systems", {
        "building_uuid": str(building.uuid),
        "systems": [{"tab": "split ac", "rows": [_split_row()]},
                    {"tab": "window ac", "rows": []}]})
    assert resp.status_code == 200, resp.content[:400]
    resp = _post(client, "import_ventilation_systems", {
        "building_uuid": str(building.uuid),
        "systems": [{"tab": "exhaust fan", "rows": [["4", "", "10", "5", "50", "60", "", "", ""]]},
                    {"tab": "ahu", "rows": []}]})
    assert resp.status_code == 200, resp.content[:400]
    for name in ("import_lighting_systems", "import_hot_water_systems"):
        resp = _post(client, name, {"building_uuid": str(building.uuid), "systems": []})
        assert resp.status_code == 200, (name, resp.content[:200])



# =============================================================================
# One lighting sheet and one hot water sheet (22.12.2026): each merged row is
# rewritten into its type's old layout, so it must import exactly like the
# same row on the old per-type sheet.
# =============================================================================

def _merged_light(type_label, tubes="", sensors="No"):
    return ["Work room / Open plan", "100", type_label, "10", tubes, "36",
            "10", "5", "50", sensors, "BEE Star Rating", "4"]


@pytest.mark.parametrize("type_label,tab,old_row", [
    ("LED Panel", "led",
     ["Work room / Open plan", "100", "LED Panel", "10", "36", "10", "5", "50", "No", "BEE Star Rating", "4"]),
    ("Fluorescent T8", "fluorescent",
     ["Work room / Open plan", "100", "Fluorescent T8", "10", "2", "36", "10", "5", "50", "No", "BEE Star Rating", "4"]),
    ("CFL", "cfl",
     ["Work room / Open plan", "100", "CFL", "10", "36", "10", "5", "50", "No", "BEE Star Rating", "4"]),
    ("Halogen", "incandescent",
     ["Work room / Open plan", "100", "Halogen", "10", "36", "10", "5", "50", "No", "BEE Star Rating", "4"]),
    ("High-Pressure Sodium", "hid",
     ["Work room / Open plan", "100", "High-Pressure Sodium", "10", "36", "10", "5", "50", "BEE Star Rating", "4"]),
])
def test_a_merged_lighting_row_reads_like_its_old_sheet(type_label, tab, old_row, rooms):
    from pages.views.building.import_building import _parse_lighting_rows, expand_merged_tabs
    tubes = "2" if tab == "fluorescent" else ""
    entries, errors = expand_merged_tabs(
        "lighting", [{"tab": "all", "rows": [_merged_light(type_label, tubes)]}], "6 Lighting")
    assert not errors
    assert entries[0]["tab"] == tab and entries[0]["label"] == "6 Lighting row 1"
    assert _parse_lighting_rows(tab, entries[0]["rows"]) == _parse_lighting_rows(tab, [old_row])


@pytest.mark.parametrize("merged,tab,old_row", [
    (["Heat Pump Water Heater", "Electricity", "2", "8", "5", "50", "5", "3.5", "", "", "No", "90"],
     "heat-pump", ["Heat Pump Water Heater", "Electricity", "2", "8", "5", "50", "3.5", "5", "No", "90"]),
    (["Boiler", "Diesel", "1", "8", "5", "50", "100", "", "1000", "", "No", "85"],
     "boiler", ["Boiler", "Diesel", "1", "8", "5", "50", "100", "1000", "", "No", "85", ""]),
    (["Water Heaters", "LPG", "6", "2", "6", "50", "3.5", "0.9", "", "", "No", "95"],
     "water-heater", ["Water Heaters", "LPG", "6", "2", "6", "50", "3.5", "No", "95", "0.9"]),
])
def test_a_merged_hot_water_row_reads_like_its_old_sheet(merged, tab, old_row):
    from pages.views.building.import_building import (
        HOT_WATER_TAB_MAP, _parse_hot_water_rows, expand_merged_tabs)
    entries, errors = expand_merged_tabs(
        "hot_water", [{"tab": "all", "rows": [merged]}], "8 Hot water")
    assert not errors and entries[0]["tab"] == tab
    hws_type = HOT_WATER_TAB_MAP[tab]
    assert _parse_hot_water_rows(hws_type, entries[0]["rows"]) == _parse_hot_water_rows(hws_type, [old_row])


def test_merged_sheets_import_through_both_endpoints(client, user, building, rooms):
    from pages.models.building_operation import HotWaterSystem, LightingSystem
    client.force_login(user)
    resp = _post(client, "import_lighting_systems", {
        "building_uuid": str(building.uuid),
        "systems": [{"tab": "all", "rows": [_merged_light("LED Panel"),
                                            _merged_light("Fluorescent T5", tubes="2")]}]})
    assert resp.status_code == 200, resp.content[:400]
    assert sorted(LightingSystem.objects.filter(building=building)
                  .values_list("lighting_bulb_type", flat=True)) == ["FLUORESCENT_T5", "LED_PANEL"]
    resp = _post(client, "import_hot_water_systems", {
        "building_uuid": str(building.uuid),
        "systems": [{"tab": "all", "rows": [
            ["Boiler", "Natural Gas", "1", "8", "5", "50", "100", "", "1000", "", "No", "85"],
            ["Heat Pump Water Heater", "", "2", "8", "5", "50", "5", "3.5", "", "", "No", "90"]]}]})
    assert resp.status_code == 200, resp.content[:400]
    assert sorted(HotWaterSystem.objects.filter(building=building)
                  .values_list("type_of_hot_water_system", flat=True)) == ["boiler", "heat-pump"]


def test_a_merged_row_without_a_type_is_refused_by_row(client, user, building, rooms):
    client.force_login(user)
    resp = _post(client, "import_lighting_systems", {
        "building_uuid": str(building.uuid),
        "systems": [{"tab": "all", "rows": [_merged_light("LED Panel"), _merged_light("")]}]})
    assert resp.status_code == 400
    errors = resp.json()["errors"]
    assert "6 Lighting row 2" in errors and "Type is required" in json.dumps(errors)
    resp = _post(client, "import_hot_water_systems", {
        "building_uuid": str(building.uuid),
        "systems": [{"tab": "all", "rows": [["Geyser", "Electricity", "1", "2", "5", "50", "3",
                                             "", "", "", "No", "90"]]}]})
    assert resp.status_code == 400
    assert "'Geyser' is not a type BEAT knows" in json.dumps(resp.json())


def test_api_reads_merged_sheets_too():
    import inspect
    from api.views import buildings
    assert inspect.getsource(buildings).count("expand_merged_tabs(") == 2


# --- Building Part, sourcing and waste, as the web form asks (22.12.2026) ----

@pytest.fixture
def parts(catalogue):
    """Give the two test components their web form Building Part."""
    catalogue["beams"].family = "superstructure"
    catalogue["beams"].save()
    catalogue["found"].family = "substructure"
    catalogue["found"].save()
    return catalogue


STRUCT_HEADER = ["Title (blank = the component's name)", "Building Part", "Building Component",
                 "Construction Technique", "Dimension", "Quantity", "Units", "Comment", None,
                 "Added Materials"]


def _struct_row(part="Superstructure", comp="Beams & Slabs", sourcing="", waste=""):
    # Title, Part, Component, Technique, Dimension, Qty, Units, Comment, gap,
    # EPD, Country, Qty, Units, Sourcing, Waste %
    return ["Slab", part, comp, "Reinforced Concrete Slab", "Volume", "10", "m3", "", None,
            "Ready-mix concrete C25/30", "Cambodia", "10", "m3", sourcing, waste]


def test_building_part_must_match_the_component(parts):
    from pages.views.building.import_building import resolve_building_part
    beams = parts["beams"]
    assert resolve_building_part("Superstructure", beams) is None
    assert resolve_building_part("superstructure", beams) is None
    wrong = resolve_building_part("Substructure", beams)
    assert "belongs to 'Superstructure'" in wrong
    assert "required" in resolve_building_part("", beams)
    assert "not a Building Part" in resolve_building_part("Walls", beams)


@pytest.mark.parametrize("text, code", [
    ("", None), ("Auto", None), ("Local", "local"), ("national", "national"),
    ("Imported", "imported")])
def test_sourcing_as_the_web_form_offers_it(text, code):
    from pages.views.building.import_building import parse_sourcing
    assert parse_sourcing(text) == (code, None)


def test_sourcing_and_waste_outside_the_web_options_are_refused():
    from pages.views.building.import_building import parse_sourcing, parse_waste_percent
    assert parse_sourcing("Regional")[1]
    assert parse_waste_percent("5") == (Decimal("0.05"), None)
    assert parse_waste_percent("5%") == (Decimal("0.05"), None)
    assert parse_waste_percent("") == (None, None)
    assert parse_waste_percent("150")[1] and parse_waste_percent("lots")[1]


def test_structural_rows_with_building_part_save_sourcing_and_waste(client, user, building, parts):
    from pages.models.assembly import StructuralProduct
    client.force_login(user)
    resp = _post(client, "import_structural_components", {
        "building_uuid": str(building.uuid), "header": STRUCT_HEADER,
        "rows": [_struct_row(sourcing="Imported", waste="7.5")]})
    assert resp.status_code == 200, resp.content[:500]
    sp = StructuralProduct.objects.get(assembly__buildingassembly__building=building)
    # Stored exactly as the web form stores them: code, and a fraction.
    assert sp.sourcing_scenario == "imported"
    assert sp.waste_rate == Decimal("0.0750")


def test_structural_blank_sourcing_and_waste_keep_the_defaults(client, user, building, parts):
    from pages.models.assembly import StructuralProduct
    client.force_login(user)
    resp = _post(client, "import_structural_components", {
        "building_uuid": str(building.uuid), "header": STRUCT_HEADER, "rows": [_struct_row()]})
    assert resp.status_code == 200, resp.content[:500]
    sp = StructuralProduct.objects.get(assembly__buildingassembly__building=building)
    assert sp.sourcing_scenario is None and sp.waste_rate is None


def test_structural_component_under_the_wrong_part_is_refused(client, user, building, parts):
    from pages.models.building import BuildingAssembly
    client.force_login(user)
    resp = _post(client, "import_structural_components", {
        "building_uuid": str(building.uuid), "header": STRUCT_HEADER,
        "rows": [_struct_row(part="Substructure")]})
    assert resp.status_code == 400
    assert "belongs to 'Superstructure'" in json.dumps(resp.json()["errors"])
    assert not BuildingAssembly.objects.filter(building=building).exists()


def test_structural_file_without_building_part_still_imports(client, user, building, parts):
    """Files made from older templates have no Building Part column."""
    client.force_login(user)
    old = _struct_row()
    old = [old[0]] + old[2:13]
    resp = _post(client, "import_structural_components", {
        "building_uuid": str(building.uuid), "rows": [old]})
    assert resp.status_code == 200, resp.content[:500]
    assert resp.json()["saved_count"] == 1


def test_api_structural_reads_building_part_and_sourcing(client, user, building, parts):
    from rest_framework.test import APIClient
    from pages.models.assembly import StructuralProduct
    from accounts.models import UserProfile
    user.is_staff = True
    user.save()
    user.userprofile.role = UserProfile.Role.ADMIN
    user.userprofile.save()
    client = APIClient()
    client.force_authenticate(user)
    resp = _post(client, "api_building_import_structural_components", {
        "building_uuid": str(building.uuid), "header": STRUCT_HEADER,
        "rows": [_struct_row(sourcing="Local", waste="3")]})
    assert resp.status_code == 200, resp.content[:500]
    sp = StructuralProduct.objects.get(assembly__buildingassembly__building=building)
    assert sp.sourcing_scenario == "local" and sp.waste_rate == Decimal("0.0300")
    bad = _post(client, "api_building_import_structural_components", {
        "building_uuid": str(building.uuid), "header": STRUCT_HEADER,
        "rows": [_struct_row(part="Envelope & Openings")]})
    assert bad.status_code == 400


BOQ_HEADER = ["BoQ name", "Comment (optional)", "Building Part", "Building Component",
              "EPD name", "Country", "Quantity", "Unit", "Sourcing (optional, blank = Auto)",
              "Waste % (optional, blank = auto)"]


def test_boq_web_layout_groups_by_name_with_comment_sourcing_and_waste(client, user, building, parts):
    from pages.models.assembly import StructuralProduct
    from pages.models.building import BuildingAssembly
    client.force_login(user)
    resp = _post(client, "import_boq", {"building_uuid": str(building.uuid), "header": BOQ_HEADER,
        "rows": [
            ["Main Structure BOQ", "From the tender BoQ", "Superstructure", "Beams & Slabs",
             "Ready-mix concrete C25/30", "Cambodia", "158", "m3", "National", "5"],
            ["Main Structure BOQ", "", "Substructure", "Foundations",
             "Steel reinforcement (steel rebar)", "Cambodia", "12.5", "t", "", ""],
        ]})
    assert resp.status_code == 200, resp.content[:500]
    ba = BuildingAssembly.objects.get(building=building)
    assert ba.assembly.is_boq and ba.assembly.name == "Main Structure BOQ"
    assert ba.assembly.comment == "From the tender BoQ"
    products = {p.epd.name: p for p in StructuralProduct.objects.filter(assembly=ba.assembly)}
    concrete = products["Ready-mix concrete C25/30"]
    assert concrete.sourcing_scenario == "national" and concrete.waste_rate == Decimal("0.0500")
    assert concrete.classification.category == parts["beams"]
    rebar = products["Steel reinforcement (steel rebar)"]
    assert rebar.sourcing_scenario is None and rebar.waste_rate is None


def test_boq_web_layout_needs_a_name_and_the_right_part(client, user, building, parts):
    from pages.models.building import BuildingAssembly
    client.force_login(user)
    resp = _post(client, "import_boq", {"building_uuid": str(building.uuid), "header": BOQ_HEADER,
        "rows": [
            ["", "", "Superstructure", "Beams & Slabs", "Ready-mix concrete C25/30", "Cambodia",
             "10", "m3", "", ""],
            ["BoQ", "", "Superstructure", "Foundations", "Ready-mix concrete C25/30", "Cambodia",
             "10", "m3", "", ""],
        ]})
    assert resp.status_code == 400
    errors = resp.json()["errors"]
    assert "boq_name" in errors["BoQ row 1"]
    assert "belongs to 'Substructure'" in json.dumps(errors["BoQ row 2"])
    assert not BuildingAssembly.objects.filter(building=building).exists()


def test_template_structural_sheet_asks_building_part_first(parts, rooms):
    wb = _built_workbook()
    ws = wb["10a Structural - Components"]
    head = [c.value for c in ws[1]]
    assert head[1] == "Building Part" and head[2].strip() == "Building Component"
    sub = [c.value for c in ws[2]]
    assert sub[13].startswith("Sourcing") and sub[14].startswith("Waste %")
    rules = {str(dv.sqref).split(":")[0]: dv.formula1 for dv in ws.data_validations.dataValidation}
    assert rules["B3"] == "PARTS" and "COMP_" in rules["C3"] and rules["N3"] == "SOURCING"
    # Each example row names its component's real part.
    from pages.models.assembly import AssemblyCategory, AssemblyFamily
    family = {c.name: str(AssemblyFamily(c.family).label)
              for c in AssemblyCategory.objects.exclude(family="")}
    for row in ws.iter_rows(min_row=3, values_only=True):
        if row[2] in family:
            assert row[1] == family[row[2]], row[:3]


def test_template_boq_sheet_matches_the_web_dialog(parts, rooms):
    from pages.import_template import BOQ_HEADERS
    wb = _built_workbook()
    ws = wb["10b Structural - BoQ"]
    assert [c.value for c in ws[1]] == [h for h, _ in BOQ_HEADERS]
    assert not any("technique" in h.lower() for h, _ in BOQ_HEADERS)
    rules = {str(dv.sqref).split(":")[0]: dv.formula1 for dv in ws.data_validations.dataValidation}
    assert rules["C2"] == "PARTS" and "COMP_" in rules["D2"] and rules["I2"] == "SOURCING"
    names = wb.defined_names
    lists = wb["System lists"]
    part_col = names["PARTS"].attr_text.split("!")[1].split(":")[0].replace("$", "")
    parts_listed = [lists[part_col[:-1] + str(r)].value for r in range(2, 6)]
    assert parts_listed == ["Substructure", "Superstructure", "Envelope & Openings",
                            "Finishes & Other"]


def test_dialog_sends_the_structural_and_boq_headers():
    html = open("templates/pages/home/import-dialog/import-dialog.html", encoding="utf8").read()
    assert "header: window.importState.structuralHeader" in html
    assert "header: window.importState.boqHeader" in html


def test_carrier_header_says_whose_grid_factor_is_used(catalogue, rooms):
    wb = _built_workbook()
    head = wb["9 Energy carriers"]["A1"].value
    assert "building's country" in head


# =============================================================================
# The mock example (22.12.2026): one invented office that imports, sheet by
# sheet, through every endpoint the dialog calls, read the way the dialog
# reads it. Before, the example carried leftover "No" rows, a new component
# on every material row, and tiles entered as 240 layers.
# =============================================================================

@pytest.fixture
def mock_catalogue(db, catalogue, cambodia, user):
    """What the mock names, as production has it (checked 22.12.2026)."""
    from pages.models.assembly import (
        AssemblyCategory, AssemblyCategoryTechnique, AssemblyTechnique)
    from pages.models.epd import EPD, EPDType, MaterialCategory, Unit

    def comp(name, family, techniques):
        cat = AssemblyCategory.objects.get_or_create(name=name, defaults={"tag": name[:8]})[0]
        cat.family = family
        cat.save()
        AssemblyCategoryTechnique.objects.get_or_create(category=cat, technique=None)
        for t in techniques:
            tech = AssemblyTechnique.objects.get_or_create(name=t)[0]
            AssemblyCategoryTechnique.objects.get_or_create(category=cat, technique=tech)

    comp("Foundations", "substructure", ["In-Situ Reinforced Concrete Foundations"])
    comp("Ground Floor", "superstructure", ["Reinforced Concrete Slab"])
    comp("Columns", "superstructure", ["In-Situ Reinforced Concrete Columns"])
    comp("Beams & Slabs", "superstructure", ["In-Situ Reinforced Concrete Beams"])
    comp("Roof", "superstructure", ["In-Situ Reinforced Concrete Slab"])
    comp("Finishes", "finishes", ["Ceramic Tiles"])
    comp("External Walls", "envelope", [])
    comp("Windows", "envelope", [])

    def epd(name, unit, conversions):
        if EPD.objects.filter(name=name).exists():
            return
        EPD.objects.create(name=name, names=[{"value": name, "lang": "en"}], country=cambodia,
                           UUID="mock-%s" % abs(hash(name)), declared_unit=unit,
                           conversions=conversions, type=EPDType.GENERIC,
                           public=True, draft=False, declared_amount=1)

    epd("Steel reinforcement (steel rebar)", Unit.KG, [{"unit": "kg/m^3", "value": "7850"}])
    epd("Glazed ceramic floor tiles", Unit.M2, [{"unit": "kg/m^2", "value": "18"}])
    epd("Brick (common/facing)", Unit.KG, [{"unit": "kg/m^3", "value": "1760"}])
    epd("Cement based plaster", Unit.KG, [{"unit": "kg/m^3", "value": "2200"}])
    epd("Float glass", Unit.KG, [{"unit": "kg/m^3", "value": "2500"}])
    epd("Aluminum extruded profile (window frame)", Unit.M, [{"unit": "kg/m", "value": "2"}])

    root = MaterialCategory.objects.get_or_create(
        category_id="9", defaults={"name_en": "Others", "name_de": "Others", "level": 1})[0]
    parent = MaterialCategory.objects.get_or_create(
        category_id="9.2", defaults={"name_en": "Energy carrier", "name_de": "E",
                                     "level": 2, "parent": root})[0]
    child = MaterialCategory.objects.get_or_create(
        category_id="9.2.e", defaults={"name_en": "Electricity", "name_de": "Strom",
                                       "level": 3, "parent": parent})[0]
    EPD.objects.create(name="Electricity", names=[{"value": "Electricity", "lang": "en"}],
                       country=cambodia, UUID="mock-electricity", declared_unit=Unit.KWH,
                       type=EPDType.GENERIC, public=True, draft=False, declared_amount=1,
                       category=child, created_by=user)
    return catalogue


def _dialog_rows(ws, first=2):
    """sheet_to_json({header: 1, defval: null}).slice(first - 1), as strings."""
    return [[None if v is None else str(v).strip() for v in r]
            for r in ws.iter_rows(min_row=first, values_only=True)]


def test_the_mock_example_is_marked_and_has_no_leftover_rows(mock_catalogue, rooms):
    from pages.import_template import MOCK_NAME
    wb = _built_workbook()
    assert wb["1 Location"]["A2"].value == MOCK_NAME
    assert wb["2 Building details"]["A2"].value == MOCK_NAME
    assert "MOCK" in " ".join(str(c.value) for c in wb["Read me"]["A"] if c.value)
    for title in ("4f Cooling - Water chiller", "5c Ventilation - DOAS",
                  "4a Cooling - Window AC", "5d Ventilation - Exhaust fan"):
        assert not any(v not in (None, "") for r in _dialog_rows(wb[title]) for v in r), title
    sched = [r for r in _dialog_rows(wb["3 Schedule"])
             if any(v not in (None, "") for v in r)]
    assert len(sched) == 1, "one schedule row, no leftover 'No' rows"


def test_the_mock_tiles_are_one_layer_not_the_area(mock_catalogue, rooms):
    wb = _built_workbook()
    ws = wb["10a Structural - Components"]
    tiles = [r for r in _dialog_rows(ws, 3) if r[9] == "Glazed ceramic floor tiles"][0]
    assert tiles[4] == "Area" and float(tiles[11]) == 1


def test_the_mock_example_imports_through_every_endpoint(client, user, building, mock_catalogue,
                                                         rooms):
    from pages.models.assembly import StructuralProduct
    from pages.models.building import BuildingAssembly, OperationalProduct
    wb = _built_workbook()
    client.force_login(user)
    uuid = str(building.uuid)

    def ok(resp, what):
        assert resp.status_code == 200, (what, resp.content[:600])
        body = resp.json()
        assert body.get("success", True) and not body.get("errors"), (what, body)
        return body

    s3 = _dialog_rows(wb["3 Schedule"])[0]
    keys = ["num_residents", "hours_per_workday", "workdays_per_week", "weeks_per_year",
            "heating_temp", "heating_temp_unit", "cooling_temp", "cooling_temp_unit",
            "renewable_energy_percent", "building_smart_system"]
    ok(_post(client, "import_operational_schedule",
             dict({"building_uuid": uuid}, **{k: (s3[i] or "") for i, k in enumerate(keys)})),
       "schedule")

    def filled(rows):
        return [r for r in rows if any(v not in (None, "") for v in r)]

    cooling = []
    for title, key in (("4b Cooling - Split AC", "split ac"),
                       ("4d Cooling - VRF", "vrf")):
        cooling.append({"tab": key, "rows": filled(_dialog_rows(wb[title])),
                        "header": [c.value for c in wb[title][1]]})
    ok(_post(client, "import_cooling_systems", {"building_uuid": uuid, "systems": cooling}),
       "cooling")
    ok(_post(client, "import_ventilation_systems", {"building_uuid": uuid, "systems": [
        {"tab": "ahu", "rows": filled(_dialog_rows(wb["5a Ventilation - AHU"]))}]}),
       "ventilation")
    ok(_post(client, "import_lighting_systems", {"building_uuid": uuid, "systems": [
        {"tab": "all", "rows": filled(_dialog_rows(wb["6 Lighting"]))}]}), "lighting")
    ok(_post(client, "import_lift_escalator", {
        "building_uuid": uuid, "rows": filled(_dialog_rows(wb["7 Lift and escalator"]))}),
       "lift")
    ok(_post(client, "import_hot_water_systems", {"building_uuid": uuid, "systems": [
        {"tab": "all", "rows": filled(_dialog_rows(wb["8 Hot water"]))}]}), "hot water")
    ok(_post(client, "import_energy_carriers", {
        "building_uuid": uuid, "rows": filled(_dialog_rows(wb["9 Energy carriers"]))}),
       "carriers")

    st = wb["10a Structural - Components"]
    body = ok(_post(client, "import_structural_components", {
        "building_uuid": uuid, "header": [c.value for c in st[1]],
        "rows": filled(_dialog_rows(st, 3))}), "structural")
    assert body["saved_count"] == 6, "six components, each with its materials"
    assert not body.get("warnings"), body.get("warnings")
    bq = wb["10b Structural - BoQ"]
    ok(_post(client, "import_boq", {
        "building_uuid": uuid, "header": [c.value for c in bq[1]],
        "rows": filled(_dialog_rows(bq))}), "boq")

    # The foundation is one component with concrete and rebar as shares of
    # its volume: 88.2 + 1.8 m3 of 90 m3.
    found = BuildingAssembly.objects.get(building=building, assembly__name="Foundations")
    shares = {p.epd.name: p.quantity
              for p in StructuralProduct.objects.filter(assembly=found.assembly)}
    assert shares == {"Ready-mix concrete C25/30": Decimal("98.00"),
                      "Steel reinforcement (steel rebar)": Decimal("2.00")}
    boq = BuildingAssembly.objects.get(building=building, assembly__is_boq=True)
    assert boq.assembly.name == "Envelope BoQ (mock)"
    assert StructuralProduct.objects.filter(assembly=boq.assembly).count() == 4
    assert OperationalProduct.objects.filter(building=building).count() == 1


def test_a_layer_count_that_looks_like_an_area_is_warned(client, user, building, mock_catalogue):
    client.force_login(user)
    row = ["Tiles", "Finishes & Other", "Finishes", "Ceramic Tiles", "Area", "240", "m2", "",
           None, "Glazed ceramic floor tiles", "Cambodia", "240", "m2", "", ""]
    resp = _post(client, "import_structural_components", {
        "building_uuid": str(building.uuid), "header": STRUCT_HEADER, "rows": [row]})
    assert resp.status_code == 200
    assert "240 layers" in json.dumps(resp.json()["warnings"])


def test_api_and_dialog_share_one_structural_implementation():
    import inspect
    from api.views.buildings import BuildingImportStructuralComponentsView
    src = inspect.getsource(BuildingImportStructuralComponentsView.post)
    assert "parse_structural_rows(" in src and "save_structural_assemblies(" in src
    assert "_lookup_structural_epd(" not in src


# =============================================================================
# Navigation (22.12.2026): numbered tab names, one first page with working
# links, frozen headers. The contents links were saved as external links,
# so clicking one in Excel tried to open a file and went nowhere.
# =============================================================================

def test_read_me_comes_first_and_lists_every_sheet(catalogue, rooms):
    from pages.import_template import SHEET_NAMES
    wb = _built_workbook()
    visible = [ws.title for ws in wb.worksheets if ws.sheet_state == "visible"]
    assert visible[0] == "Read me" and "Start here" not in visible
    assert visible[1:] == [n for n in SHEET_NAMES.values() if n in visible]
    assert all(len(n) <= 31 for n in visible)
    readme = wb["Read me"]
    rows = {r[0]: r[1] for r in readme.iter_rows(values_only=True) if r[0] in visible}
    assert set(rows) == set(visible[1:]), "every sheet is listed"
    required = {n for n, need in rows.items() if str(need).startswith("Required")}
    assert required == {"1 Location", "2 Building details", "3 Schedule", "9 Energy carriers"}
    text = " ".join(str(c.value) for c in readme["A"] if c.value)
    assert "Generated by" not in text and "2026" not in text


def test_read_me_links_stay_inside_the_workbook(catalogue, rooms):
    """A link stored as a target is external: Excel looks for a file."""
    wb = _built_workbook()
    links = [c for c in wb["Read me"]["A"] if c.hyperlink is not None]
    assert len(links) == 20
    for cell in links:
        assert cell.hyperlink.location == "'%s'!A1" % cell.value, cell.value
        assert not cell.hyperlink.target, cell.value
    raw = io.BytesIO()
    from pages.import_template import build_import_template
    raw.write(build_import_template())
    import zipfile
    with zipfile.ZipFile(raw) as z:
        rels = " ".join(z.read(n).decode() for n in z.namelist() if n.endswith(".rels"))
    assert 'TargetMode="External"' not in rels


def test_every_sheet_keeps_its_header_in_view(catalogue, rooms):
    from pages.import_template import SHEET_NAMES
    wb = _built_workbook()
    for name in SHEET_NAMES.values():
        expected = "A3" if name.startswith("10a") else "A2"
        assert wb[name].freeze_panes == expected, name
        assert all(not isinstance(c.value, str) or c.value == " ".join(c.value.split())
                   for c in wb[name][1]), name


def test_no_formula_still_names_an_old_sheet(catalogue, rooms):
    """openpyxl does not follow a rename; a dropdown naming the old sheet breaks."""
    from pages.import_template import SHEET_NAMES
    wb = _built_workbook()
    texts = [dv.formula1 for ws in wb.worksheets for dv in ws.data_validations.dataValidation]
    texts += [d.attr_text for d in wb.defined_names.values()]
    for old in SHEET_NAMES:
        assert not any(old + "'!" in t for t in texts if t), old
    assert any("'2 Building details'!$B$2" in t for t in texts if t), "room list follows sheet 2"


def test_the_dialog_reads_new_and_old_sheet_names():
    html = open("templates/pages/home/import-dialog/import-dialog.html", encoding="utf-8").read()
    assert "replace(/^\\d+[a-z]? /, '')" in html, "the step number is dropped before matching"
    assert "readFirstRow(0, ['building name and location', 'location'])" in html
    assert "readFirstRow(1, 'building details')" in html
    assert "readFirstRow(2, ['operational schedule', 'schedule'])" in html
    # The merged lighting and hot water sheets, old name or new.
    assert "else                                         lightingKey = 'all';" in html
    assert "else                                                                                                 hwKey = 'all';" in html
    assert "nameLower.includes('boq')" in html


def test_the_template_has_one_lighting_and_one_hot_water_sheet(catalogue, rooms):
    wb = _built_workbook()
    names = [ws.title for ws in wb.worksheets if ws.sheet_state == "visible"]
    assert [n for n in names if "lighting" in n.lower()] == ["6 Lighting"]
    assert [n for n in names if "hot water" in n.lower()] == ["8 Hot water"]


def test_the_workbook_opens_on_read_me_with_the_tab_bar_at_the_start(catalogue, rooms):
    """The base file's view started the tab bar at a hidden sheet and marked
    another sheet selected than the active one, so tabs misbehaved."""
    wb = _built_workbook()
    view = wb.views[0]
    assert view.firstSheet == 0 and view.activeTab == 0
    assert wb.active.title == "Read me"
    assert [ws.title for ws in wb.worksheets if ws.sheet_view.tabSelected] == ["Read me"]


def test_every_header_has_room_to_show_in_full(catalogue, rooms):
    """Headers wrap; a one-line header row hid everything after the first words."""
    import math
    from pages.import_template import SHEET_NAMES
    wb = _built_workbook()
    for name in SHEET_NAMES.values():
        ws = wb[name]
        row = 2 if name.startswith("10a") else 1
        for cell in ws[row]:
            if not cell.value:
                continue
            width = ws.column_dimensions[cell.column_letter].width
            needed = math.ceil(len(str(cell.value)) * 1.15 / width)
            assert ws.row_dimensions[row].height >= 15 * needed, (name, cell.value)


def test_every_sheet_opens_at_the_top_left_with_its_header_frozen(catalogue, rooms):
    """The base file saved Building details scrolled to row 6. With a frozen
    header that saved spot became the frozen area, so the headers vanished."""
    from pages.import_template import SHEET_NAMES
    wb = _built_workbook()
    for name in SHEET_NAMES.values():
        view = wb[name].sheet_view
        assert view.topLeftCell in (None, "A1"), (name, view.topLeftCell)
        assert view.pane.topLeftCell == ("A3" if name.startswith("10a") else "A2"), name


def test_a_building_type_outside_the_countrys_list_turns_red(catalogue, rooms):
    """India has its own building types. Excel keeps a picked type when the
    country changes, so the type and sub-type cells flag a mismatch, using
    the same list as their dropdown."""
    wb = _built_workbook()
    ws = wb["2 Building details"]
    dvs = {str(d.sqref): d.formula1 for d in ws.data_validations.dataValidation}
    for cell in ("B2", "C2"):
        rules = [r for rng in ws.conditional_formatting if str(rng.sqref) == cell for r in rng.rules]
        assert len(rules) == 1, cell
        assert dvs[cell] in rules[0].formula[0]
        assert rules[0].dxf.fill.bgColor.rgb.endswith("FFC7CE")   # Excel reads bgColor
