# Africus template review: what was changed (22.12.2026)

Follows `docs/data_template_review_response_2026-11-11.md`, which checked each
finding in the review "ALCBT_Rev 261111_Data template review_AFR". This note
records what was built, what was deliberately not built, and why.

Branch `rohit-qa`, not yet merged or deployed. Tests:
`pages/tests/test_africus_template_review.py` (23 tests, all fail on the code
before this change).

## The template is now generated on download

`pages/import_template.py` builds the file from the live catalogue each time
someone clicks "download template" in the import dialog
(`/import-dialog/template.xlsx`, login required). The old static file
`static/docs/import-template.xlsx` is still the base: its sheets, headers and
worked example are kept, and edited on the way out.

Why: most findings were lists that had drifted from the database (EPD names,
room names, techniques removed by migration 0046). A static file drifts again
the next time the catalogue changes.

## Item by item

| Item | Finding | Change |
|---|---|---|
| 1.1 | Header colours meant nothing | Green = required, grey = optional, blue = calculated by BEAT. Required means what the import or the form actually refuses without. Legend on the new "Read me" sheet. |
| 1.2 | Room area 121.5 refused | `LightingSystem.area_of_room` is now a decimal (2 places). Migration 0067. Area only feeds the LPD benchmark, never the kWh. |
| 1.2 | Room names refused or misfiled | Room type is a strict dropdown of BEAT's 62 room types. A name not on the list is refused by name ("'Teachers room' is not one of BEAT's room types..."). Substring guessing removed: "Dining area and corridor" in a school had been saved as *residential dining*. The old template's six full labels still import. |
| 2.1.1 | Cassette AC on a ventilation sheet, so no refrigerant | New sheet "Cooling System - Cassette AC" with refrigerant columns; old ventilation cassette sheet removed. Old files with that sheet still import as before. |
| 2.2.1 | VRF and chillers had an extra first column | Removed from the template. The importer recognises both layouts (by header if sent, else by whether the first cell is a year). |
| (new) | Fan coil and exhaust fan power said "Total" | Relabelled "Power input per unit (W)". The importer has always multiplied it by the unit count, so a total was counted again. See the 24 records below. |
| 2.2.3 / §4.5 | Technique dropdown tied to row position | Now follows the component chosen on the same row, in any row. |
| 3.1 | No Bill of Quantities route | New sheet "Bill of Quantities (BoQ)": one material per row with its absolute quantity. Imported as a BoQ assembly (like the web BoQ editor). All or nothing: one bad row saves no row. Units must be ones the EPD can take; t is converted to kg exactly, anything else is refused with the units that would work. |
| 3.2 | EPD names did not match BEAT | Hidden "EPD list" sheet with BEAT's public EPDs per country; the EPD dropdown shows the chosen country's list. Private EPDs are left out: their names belong to their owners. |

The "Read me" sheet warns not to enter the same materials on both
"By Component" and "BoQ": both are imported and would be counted twice.

## Sheets 1 and 2 follow the web form

Added after review on 22.12.2026: the first two sheets did not ask what the
web form's "Building Name & Location" and "Building Details" pages ask.

| Web form | Before | Now |
|---|---|---|
| Region or State (required) | free text, optional in the import only | dropdown that follows the country; required |
| City (follows region) | free text, matched across the whole country (54 names occur twice in one country) | dropdown that follows the region; matched within it |
| Building type + Building sub-type | one combined column, every country's types mixed | two columns that follow the country (India has its own 26); only that country's types accepted. Old combined column still imports |
| Seismic Zone / Risk Level | missing | dropdown (India: Zone II-V; others: Low-Very High), stored as the web form stores it |
| Floors above ground | missing | added |
| Total annual energy from bills | missing | added; stored where the web form stores it (EnergySummary.total_override_kwh) |
| Construction year, conditioned floor area | required by the import dialog | optional, as on the web form |
| Certification / design drawings / BoQ | one question for drawings and BoQ together; BoQ "Yes" refused without files | three questions; on "Yes" the dialog offers an upload, and skipping it saves "available, upload pending" (the web form's "upload later") |

The dialog (`import_building_details`) and the admin API
(`BuildingImportDetailsView`) were two copies of the same sheet 2 code. Both
now call `apply_building_details`.

`pages/tests/test_import_building.py`: three location tests sent a city with
no region. They now send region "Jakarta", because region is required by
decision of 22.12.2026. Nothing else in them changed.

Not changed: in production 1,650 of 2,386 buildings have no seismic zone, and 81 stored values
are spelled differently from the web form ("zone_iii", "moderate"). The import
accepts those spellings but the stored rows were left alone.

## Appliance sheets follow the web dialogs

Decided 22.12.2026: add "What this electricity figure covers", narrow room
types by building type like the web form, and leave the fan coil link to the
web form.

| Sheet | What changed |
|---|---|
| All 7 cooling and chiller sheets | Refrigerant type is a dropdown of the web form's 92 refrigerants (from `RefrigerantType`). Energy label A to G and stars 1 to 5 are dropdowns. New last column "What this electricity figure covers" with the web form's three choices; blank is Not specified. Capacity, schedule, EER/COP (AC) and baseline efficiency (chiller) are now green, as they are starred on the web |
| Window, split, cassette, VRF, packaged | Efficiency metric is a dropdown of the web labels ("ISEER - seasonal (W/W)"). VRF says "Number of outdoor units". Packaged sub-type is a dropdown (Rooftop Unit, Floor-standing, Ductable). Packaged column N, which nothing read, says "Not used (leave blank)" |
| Ventilation | AHU's energy header said "cooling system"; now ventilation. Exhaust fan stars is a dropdown. A note on the fan coil sheet says to link it to its cooling system in the web form |
| Lighting (5 sheets) | "Type of lighting system" is a dropdown of the web form's types for that sheet (LED sheet: LED Panel, Tube, Downlight, Bulb, Strip). Energy label (BEE Star Rating, EGAT Label No, ESDM decree, Others) and stars are dropdowns. Room type follows the building type on sheet 2, the web form's rule |
| Lift | New optional "Annual lift system energy consumption"; blank keeps the 7.5 % estimate |
| Hot water | Fuel type is a dropdown of what the web form offers for that system. Boiler and water heater get "Baseline efficiency (COP)". The boiler's fuel unit is filled in from the fuel, as on the web |

New columns are appended at the end of a sheet, because the importer reads
these sheets by position and older files must keep importing.

Importer changes that go with it (dialog and admin API share the code):

- Dropdown labels are translated to the stored codes: refrigerant
  ("R-290 (Propane)" or "R410A" to R-290 / R-410A), metric, energy boundary,
  packaged sub-type, lighting type, lighting label, fuel.
- **Bug fixed: "BTU/hr" capacity was read as kW.** The template's dropdown
  says "BTU/hr", the form only knew "btu_hr", and an unknown unit fell back to
  a factor of 1. A 12,000 BTU/hr split unit was saved as 12,000 kW. Now all
  spellings convert, and an unknown unit is refused by name.
- **Bug fixed: blank boiler fuel became electricity.** Fuel matching used
  substrings, and an empty cell matched the first entry. Now exact names
  only; blank is refused, except on the heat pump sheet where electricity is
  the only choice. A fuel the web form does not offer for that system is
  refused.
- Boiler and water heater "Baseline efficiency (COP)": blank uses the
  efficiency level as a fraction (85 % gives 0.85). It used to copy 85 into a
  field the web form fills with 0.85. Display only; energy uses the level.
- A lighting type placed on the wrong sheet is refused (the sheet's columns
  belong to its type). Lighting type used to be matched by any shared word
  and otherwise replaced by the sheet's default.
- Rows missing what the web dialog requires (AC capacity, schedule, EER/COP;
  chiller schedule and baseline efficiency; ventilation schedule, power or
  airflow and efficiency) are refused instead of saved with no energy. A
  boiler's total fuel consumption is starred on the web but not used in any
  calculation, so it stays optional here.
- `CoolingSystemChillerForm` now saves `energy_boundary`. The web dialog
  showed it for chillers but the form dropped it.
- An unrecognised efficiency metric still becomes COP. A test by an earlier
  session (`test_import_metric_and_country.py`) pins that, so it was left; the
  dropdown makes it rare.

### Found while doing this: implausible cooling capacities in production

Read-only check of `pages_coolingsystemairconditioner`: 35 records store
more than 100 kW per unit. Some of the 7 VRF ones may be real large outdoor
units; the 27 split, window and cassette ones and the packaged one are not,
reaching 168,768 kW for one split unit. Most are a BTU/hr figure entered with the unit "Ton" (12,000 x 3.516 =
42,192) or as kW (9,000, 12,000, 36,000). Their annual energy runs to
hundreds of millions of kWh. Some may come from the BTU/hr import bug above,
some from the web form. Not changed; they need the data owners, like the
fan records.

## Colours, layout and energy carriers (second round, 22.12.2026)

Decided 22.12.2026: starred fields with a web default are green and say
their default; remove the unused packaged column; carriers like the web form
(annual only); Read me and a Start here sheet first; tabs coloured by section;
required sheets marked.

- **Green now means "starred on the web form".** Where the web form fills a
  default (leakage 2 % under 7 years old else 10 %, COP, kW, CMH, No, the
  sheet's lighting type), the header says "blank = ..." and a blank still
  imports with that default.
- **Packaged sheet**: the unread "Total annual energy consumption (kWh/yr)"
  column is removed. The importer tells old and new files apart by that
  header and reads both the same.
- **Operational Energy Carriers**: Energy carrier (dropdown of the 13 the web
  form offers), Description (optional), Annual quantity, Unit (kWh/yr, m³/yr,
  kg/yr, liter/yr, as the web form shows them). Same column positions, so old
  files import. Construction site energy (A5.2) stays a web step.
- **Workbook order**: Read me, Start here (every sheet with a link, required or
  optional, and the rule that empty system sheets are skipped), then the
  sheets in the web form's order, each section with its own tab colour. The
  import dialog now finds the first three building sheets by name, falling
  back to position for older files.
- **Bug fixed: CFM airflow on AHU and DOAS.** The web form multiplies CFM by
  1.699 before working out fan power; the importer did not, so fan power and
  energy came out 1.7x too low. Production has 4 AHU/DOAS records stored as
  CFM (read-only check); whether they came from Excel is not known, so they
  were left.
- Fluorescent rows without "Number of tubes per fixture" are refused, as on
  the web form. Blank used to count as one tube.
- An empty system sheet is skipped by every importer; a building with one
  cooling sheet and one fan sheet imports (tested).
- Hot water rows without a power input are refused, as on the web form
  (starred for all three types, and the energy is worked out from it).

## One lighting sheet and one hot water sheet (22.12.2026)

Decided 22.12.2026: merge lighting and hot water only; cooling and
ventilation keep a sheet per type for now. 27 visible sheets became 22.

- **"Lighting System"**: every lighting type on one sheet, with "Type of
  lighting system" per row (all 13 web form types). Columns: room, area,
  type, fixtures, tubes (fluorescent only), wattage, schedule, sensors (not
  read for metal halide or sodium, which the web form does not ask), label,
  stars. Room type still follows the building type.
- **"Hot water System"**: every type on one sheet, with "Type of hot water
  system" per row; the fuel dropdown follows the type. Columns: type, fuel,
  number, schedule, power per equipment, COP or baseline efficiency, fuel use
  (boiler only), fuel unit (calculated), heat recovery, efficiency level.
- **How it is read**: `expand_merged_tabs` rewrites each merged row into
  its type's old per-type layout, so the same parsers, checks and
  calculations run as for an old file. A row with a blank or unknown type is
  refused, named by its row on the merged sheet. The dialog and the admin
  API both use it. Tests check that a merged row and the same row on the old
  sheet parse identically, for all five lighting and three hot water layouts.
- Files from older templates, with a sheet per type, import unchanged.

## Deliberately not built

- **A fan coil to cooling system link column.** Excel cannot point at a row
  on another sheet. Linking stays a web-UI step, and the fan coil sheet says
  so.
- **A fan power unit column (W or kW).** The sheet stays in watts per unit, the
  fix for Africus item on fan power.
- **Fixing the 24 suspect fan and fan coil records.** Listed for review in
  `BEAT_suspect_fan_records_2026-12-22.csv` (not in the repo: it names live
  buildings). Production was not changed. The column
  `watts_per_unit_if_total_was_entered` shows what each would be if the
  person typed a total. Several are plainly that (Engineering Institute:
  1,072 fans at 70 kW each, 94.5 GWh/yr; at 65 W each it is plausible). Others,
  like a single 694 kW "fan", need the data owner.

## Things to know before deploying

- Migration 0067 changes a column type on 833 live rows; integer areas convert
  without loss.
- Migration 0068 makes sure the six legacy room codes exist as
  `LightingSpaceType` rows. The form now refuses unknown codes, and a database
  without those rows would refuse every legacy record on edit. Production
  already has them, so it changes nothing there.
- The template takes about 4 to 5 seconds to build (about 5,000 EPD names).

## Structural, BoQ and energy carriers follow the web form (22.12.2026, third round)

Decisions by Rohit, 22.12.2026.

- **Building Part** (Substructure, Superstructure, Envelope & Openings,
  Finishes & Other) is now column B of "Structural Components - By Comp",
  before the component, as on the web form. It is required. The component
  dropdown follows the part (named ranges PARTS and COMP_1..4). The import
  refuses a component under the wrong part and names the right one
  (`resolve_building_part`). Example rows carry their real part.
- **Sourcing and Waste %** per material ("Transport & waste (A4-A5)" on the
  web form) are optional columns on both structural sheets. Blank means Auto,
  the country and material default, exactly as on the web. They are stored as
  the web stores them: sourcing as local / national / imported, waste as a
  fraction (5 % -> 0.05). Anything else is refused.
- **BoQ sheet** now matches the web "Bill of Quantity (BOQ)" dialog: BoQ name
  (required; rows with the same name are one BoQ), Comment (saved on the
  BoQ), Building Part, Building Component, EPD name, Country, Quantity, Unit,
  Sourcing, Waste %. Work description and Construction technique are gone, as
  the web dialog does not ask them.
- **Old files still import.** The dialog now sends the sheet's header row; the
  importers read the new layout only when the header says so
  ("Building Part" in column B, "BoQ name" in column A).
- **Energy carriers, grid country:** not added (Rohit's choice). BEAT uses the
  building's own country; the header now says so, and the note says to change
  the carrier in the web form if another country's grid is meant.
- The admin API's structural import reads the same columns. It has no BoQ
  endpoint.

### Admin API structural import: one implementation (fixed 22.12.2026)

The admin API's structural import (`api/views/buildings.py`) was a separate
copy of the dialog's importer and had drifted from it: it did not turn mass
and volume material amounts into percentage shares (so it stored raw amounts
as percentages), did not skip "No insulation" rows, did not map renamed
techniques, and refused cross-country EPDs the dialog accepts with a warning.
Both now call `parse_structural_rows` and `save_structural_assemblies` in
`import_building.py`. A test fails if the API grows its own copy again.

## The mock example (22.12.2026)

Decided by Rohit: one invented building, filled in, marked MOCK; a small
office in Cambodia; only the sheets such an office needs.

- "MOCK EXAMPLE - delete before use", a 3-storey, 2,400 m2 office in Phnom
  Penh: 2 split AC rows, 1 VRF, 1 AHU row, 4 lighting rows (one fluorescent,
  to show tubes per fixture), 1 lift, electric water heaters, grid
  electricity, a concrete frame of six components with concrete and rebar,
  and a short envelope BoQ (walls and windows, so nothing is counted twice).
- Every name was checked against production on 22.12.2026 (read-only):
  Office / Grade A, Phnom Penh, the Office room list, components, techniques,
  Building Parts and all eight Cambodia EPDs, which have the densities the
  units need.
- Built by `_fill_mock_example` in `pages/import_template.py`, which first
  clears every data row. That removes the old example's leftover "No" values
  (15 schedule rows, 12 on each chiller, AHU, DOAS and lift sheet).
- The electricity figure (173,000 kWh/yr) is set to agree with what the
  mock's systems add up to (173,189 kWh/yr). The import refuses carriers more
  than 5 % away from the systems; the Read me now says so.
- A test drives the generated mock through every import endpoint, read as
  the dialog reads it, and checks the results (six components; the
  foundation is 98 % concrete and 2 % rebar by volume; one BoQ of four
  materials).

### The old example's tile row, and what it shows in production

The old example entered "Ceramic Tile" on a 240 m2 Area component with 240
as the material amount. For an Area component and a per-m2 material that
amount is the **number of layers**, so it meant 240 layers of tile, and the
tile carbon was 240 times too high.

Production, read-only, 22.12.2026: 107 materials in 61 buildings are on an
Area component with a per-m2 EPD and more than 5 layers:

| Pattern | Materials | Buildings |
|---|---|---|
| layers = 100 (a percentage typed) | 55 | 45 |
| layers = the component's area (the old example's pattern) | 37 | 5 |
| other | 15 | 12 |

They include "Example Office, Phnom Penh", an import of the old example.
Not changed: production data needs the owners. The template now explains the
material amount per dimension, the mock enters 1 layer, and the import warns
when a per-m2 material on an Area component has more than 5 layers
(⚠️ ASSUMPTION: the threshold of 5 is a judgement, not a published value).
BoQ materials stored in m2 (1,666 rows) are real areas and are not affected.

## Navigation and the Read me (22.12.2026, last round)

Decided by Rohit: short numbered tab names; one first page (Read me with the
sheet list, no separate Start here); a short how-to Read me; frozen headers,
no extra link cells.

- **Broken links fixed.** The contents links were saved as `target="#Sheet!A1"`,
  which openpyxl writes as an EXTERNAL link, so Excel tried to open a file and
  nothing happened. They are now in-workbook links (`location`). Checked in
  Excel 16: all 20 open the right sheet.
- **Tab names** (`SHEET_NAMES` in `pages/import_template.py`): 1 Location,
  2 Building details, 3 Schedule, 4a-4g Cooling, 5a-5d Ventilation,
  6 Lighting, 7 Lift and escalator, 8 Hot water, 9 Energy carriers,
  10a Structural - Components, 10b Structural - BoQ. None is cut by Excel's
  31-character limit any more. The builder renames at the end and repoints
  every dropdown and named range (openpyxl does not follow a rename).
- **The dialog accepts both** the new and the old names: it drops a leading
  step number before matching, and "6 Lighting", "8 Hot water" and a name
  with "BoQ" are recognised. Error messages name the new tabs
  ("6 Lighting row 2").
- **Headers** stay in view (frozen) on every sheet, and stray line breaks
  and trailing spaces in 40 headers are gone.
- **Read me** is a short how-to: 4 steps, colour key, the mock example, 5
  rules people get wrong, then the clickable sheet list with Required marks.
  No "generated on" date line and no change log (that is this document).
