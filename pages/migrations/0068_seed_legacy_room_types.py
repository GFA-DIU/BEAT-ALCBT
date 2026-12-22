"""Make sure the six original room types exist everywhere.

LightingSystem.room_type stores a LightingSpaceType code, and from 22.12.2026
LightingSystemForm refuses a code that is not in that table (it used to save
any text). The six original codes are kept in the table as `legacy` rows so
the ~490 records that hold them still resolve - but nothing created those rows
except a one-off load on the live database. A fresh install, a staging copy or
a test database had none, so every legacy record there would now be refused on
edit.

get_or_create only: on a database that already has them (production does) this
changes nothing. The 62 national room types still come from
`pages/data/lighting_space_types.csv` through its management command.
"""
from django.db import migrations

LEGACY = [
    ("OFFICE_CONFERENCE", "Office: Conference Room"),
    ("HOSPITAL_PATIENT", "Hospital: Patient Room"),
    ("RESIDENTIAL_KITCHEN", "Residential: Kitchen"),
    ("RESIDENTIAL_DINING", "Residential: Dining Room"),
    ("COMMERCIAL_GENERAL", "Commercial: General Office/Retail"),
    ("COMMERCIAL_MALL", "Commercial: Mall / Department Store"),
]


def seed(apps, schema_editor):
    LightingSpaceType = apps.get_model("pages", "LightingSpaceType")
    for code, name in LEGACY:
        LightingSpaceType.objects.get_or_create(
            code=code, defaults={"name": name, "legacy": True})


class Migration(migrations.Migration):

    dependencies = [
        ("pages", "0067_lighting_area_of_room_decimal"),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
