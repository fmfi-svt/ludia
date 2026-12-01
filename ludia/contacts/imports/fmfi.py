import csv
import logging
import re
from collections.abc import Iterable
from typing import TextIO

from ludia.contacts.imports.cit import FMFI_CIT_ID
from ludia.contacts.models import (
    Contact,
    ContactType,
    Person,
    Relation,
    Source,
    Workplace,
)

logger = logging.getLogger(__name__)

Row = dict[str, str]

# FMFI department codes (column `kated`) mapped to CIT workplace IDs.
# Codes without a CIT counterpart (e.g. AKUK, SB) fall back to the faculty.
DEPARTMENT_CIT_IDS = {
    "CENAM": 1171,
    "CPP": 583,
    "CPS": 23,
    "DEK": 518,
    "KAFZM": 568,
    "KAG": 564,
    "KAI": 555,
    "KAMS": 551,
    "KDMFI": 573,
    "KEC": 580,
    "KEF": 537,
    "KI": 546,
    "KJFB": 530,
    "KJP": 579,
    "KMANM": 541,
    "KTF": 561,
    "KTVS": 578,
    "VC": 574,
}
# Employee group (column `PZ_naz`) mapped to job titles (sk, en).
GROUP_JOB_TITLES = {
    "učitelia": ("učiteľ", "teacher"),
    "doktorandi": ("doktorand", "PhD student"),
    "postdoktorandi": ("postdoktorand", "postdoctoral researcher"),
    "vedeckí pracovníci": ("vedecký pracovník", "researcher"),
}
FUNCTION_TRANSLATIONS = {
    "Emeritný profesor": "professor emeritus",
    "Emeritný učiteľ": "teacher emeritus",
}


def read_rows(reader: TextIO) -> list[Row]:
    """Read FMFI rows with a login from an open CSV text stream."""
    rows = []
    for row in csv.DictReader(reader):
        row = {key: (value or "").strip() for key, value in row.items() if key}
        if row.get("log"):
            rows.append(row)
    return rows


def import_people(rows: Iterable[Row]) -> None:
    """Create or update people known only from FMFI data (without a UOČ)."""
    cit_logins = set(
        Person.objects.filter(university_id__isnull=False).values_list(
            "login", flat=True
        )
    )
    present_ids = set()

    for row in rows:
        login = row["log"]
        if login in cit_logins:
            continue

        title_before = " ".join(
            filter(None, (row.get("ATitul", ""), row.get("TitulP", "")))
        )
        person, _ = Person.objects.update_or_create(
            login=login,
            university_id__isnull=True,
            defaults={
                "first_name": row.get("Meno", ""),
                "last_name": row.get("Priezv", ""),
                "middle_name": "",
                "title_before": title_before,
                "title_after": row.get("TitulZ", ""),
            },
        )
        present_ids.add(person.id)

    to_delete = Person.objects.filter(university_id__isnull=True).exclude(
        id__in=present_ids
    )
    if count := to_delete.count():
        logger.info(f"Deleting {count} orphaned FMFI-only Person objects.")
        to_delete.delete()


def _get_job_title(row: Row) -> tuple[str, str]:
    if function := row.get("funkc"):
        title_en = FUNCTION_TRANSLATIONS.get(function, function)
        # CIT job titles are lowercase.
        return function[0].lower() + function[1:], title_en

    title_sk, title_en = GROUP_JOB_TITLES.get(row.get("PZ_naz", ""), ("", ""))
    if title_sk and row.get("dce") == "E":
        return f"externý {title_sk}", f"external {title_en}"
    return title_sk, title_en


def import_relations(rows: Iterable[Row]) -> None:
    """Create relations for FMFI-only people (CIT provides the rest)."""
    people = {
        person.login: person
        for person in Person.objects.filter(university_id__isnull=True)
    }
    workplaces = {w.cit_id: w.id for w in Workplace.objects.all()}
    present_ids = set()

    for row in rows:
        if (person := people.get(row["log"])) is None:
            continue

        department = row.get("kated", "")
        cit_id = DEPARTMENT_CIT_IDS.get(department, FMFI_CIT_ID)
        if department not in DEPARTMENT_CIT_IDS:
            logger.info(
                "Unknown FMFI department %r for %s; using the faculty.",
                department,
                person.login,
            )
        workplace_id = workplaces.get(cit_id)
        if workplace_id is None:
            logger.warning(f"Workplace {cit_id} not found in our database.")
            continue

        title_sk, title_en = _get_job_title(row)
        relation, _ = Relation.objects.update_or_create(
            person=person,
            cit_id__isnull=True,
            defaults={
                "workplace_id": workplace_id,
                "job_title_sk": title_sk,
                "job_title_en": title_en,
            },
        )
        present_ids.add(relation.id)

    Relation.objects.filter(cit_id__isnull=True).exclude(id__in=present_ids).delete()


def import_contacts(rows: Iterable[Row]) -> None:
    """Import FMFI contacts for known people."""
    people = Person.objects.in_bulk(field_name="login")
    contact_types = {
        contact_type.identifier: contact_type.id
        for contact_type in ContactType.objects.filter(
            identifier__in=("phone", "email", "room", "website")
        )
    }
    source, _ = Source.objects.get_or_create(identifier="fmfi")
    present_ids = set()

    for row in rows:
        login = (row["log"] or "").strip()
        if not login or (person := people.get(login)) is None:
            continue

        pavilion = (row["pavil"] or "").strip()
        room_number = (row["miestn"] or "").strip()
        direct_phone = (row.get("pr_lin") or "").strip()
        # Excel may drop the trunk prefix when treating a phone number as numeric.
        if re.fullmatch(r"[1-9][0-9]{8}", re.sub(r"\s+", "", direct_phone)):
            direct_phone = f"0{direct_phone}"
        values = [
            ("phone", (row["klapka"] or "").strip()),
            ("phone", direct_phone),
            ("email", (row["email"] or "").strip()),
            ("room", f"{pavilion} - {room_number}" if pavilion and room_number else ""),
            ("website", (row["web"] or "").strip()),
        ]
        for identifier, value in values:
            if not value:
                continue
            contact, _ = Contact.objects.update_or_create(
                person=person,
                source=source,
                source_identifier=f"{identifier}:{value}",
                defaults={"contact_type_id": contact_types[identifier], "value": value},
            )
            present_ids.add(contact.id)

    Contact.objects.filter(source=source).exclude(id__in=present_ids).delete()
