import json
import shutil
from datetime import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import requests
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from ludia.contacts.imports import candle, cit, fmfi, vupch
from ludia.contacts.models import (
    Contact,
    ContactType,
    Lesson,
    Person,
    Publication,
    Relation,
    Source,
    Workplace,
)
from ludia.contacts.rendering import normalize_room

DATA = Path(__file__).with_name("test_data")


class ImportTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.person = Person.objects.create(
            university_id=1001, login="novak", first_name="Jana", last_name="Nováková"
        )
        for identifier in ("phone", "email", "room", "website"):
            ContactType.objects.create(
                identifier=identifier, name_sk=identifier, name_en=identifier
            )

    def stale_contact(self, source_identifier):
        source, _ = Source.objects.get_or_create(identifier=source_identifier)
        return Contact.objects.create(
            person=self.person,
            source=source,
            contact_type=ContactType.objects.get(identifier="email"),
            source_identifier="stale",
            value="stale@example.test",
        )


class CITImportTests(ImportTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Path(directory.name)
        shutil.copytree(DATA / "cit", self.store, dirs_exist_ok=True)

    def change_export(self, name, transform):
        path = self.store / f"{name}.json"
        data = json.loads(path.read_text())
        transform(data)
        path.write_text(json.dumps(data))

    def import_all(self):
        cit.import_people(self.store)
        cit.import_workplaces(self.store)
        cit.import_relations(self.store)
        cit.import_contacts(self.store)

    def test_import_is_repeatable_and_maps_workplace_ancestors(self):
        self.import_all()
        self.import_all()
        self.person.refresh_from_db()
        self.assertEqual(Person.objects.count(), 1)
        self.assertEqual(self.person.first_name, "Jana")
        self.assertEqual(self.person.middle_name, "")
        self.assertEqual(Workplace.objects.count(), 2)
        department = Workplace.objects.get(cit_id=507)
        self.assertEqual(department.parent.cit_id, cit.FMFI_CIT_ID)
        relation = Relation.objects.get(person=self.person)
        self.assertEqual(relation.workplace, department)
        self.assertEqual(relation.job_title_sk, "doktorand")
        self.assertEqual(relation.job_title_en, "PhD student")
        self.assertEqual(Contact.objects.count(), 2)
        email = Contact.objects.get(contact_type__identifier="email")
        self.assertEqual(email.value, "jana@example.test")
        self.assertEqual(email.language, "SK")

    def test_all_phd_categories_override_study_program_title(self):
        cit.import_workplaces(self.store)
        for job_type in ("5", "6", "7"):
            with self.subTest(job_type=job_type):
                self.change_export(
                    "relations", lambda data: data["201"].update(job_type_id=job_type)
                )
                cit.import_relations(self.store)
                relation = Relation.objects.get(cit_id=201)
                self.assertEqual(relation.job_title_sk, "doktorand")
                self.assertEqual(relation.job_title_en, "PhD student")

    def test_non_phd_title_and_existing_person_are_updated(self):
        self.import_all()
        self.change_export(
            "relations", lambda data: data["201"].update(job_type_id="4")
        )
        self.change_export(
            "users", lambda data: data["101"].update(last_name="Updated")
        )
        self.import_all()
        self.person.refresh_from_db()
        self.assertEqual(self.person.last_name, "Updated")
        self.assertEqual(Person.objects.count(), 1)
        self.assertEqual(Relation.objects.get(cit_id=201).job_title_sk, "1.dINF")

    def test_workplace_name_override_is_preserved(self):
        cit.import_workplaces(self.store)
        workplace = Workplace.objects.get(cit_id=507)
        workplace.name_sk = "Custom department"
        workplace.is_overriden = True
        workplace.save()
        cit.import_workplaces(self.store)
        workplace.refresh_from_db()
        self.assertEqual(workplace.name_sk, "Custom department")

    def test_missing_relations_and_contacts_are_removed_only_from_cit(self):
        self.import_all()
        other_contact = self.stale_contact("fmfi")
        self.change_export("relations", lambda data: data.clear())
        self.change_export("contacts", lambda data: data.update(text={}, varchar={}))
        cit.import_relations(self.store)
        cit.import_contacts(self.store)
        self.assertFalse(Relation.objects.exists())
        self.assertFalse(Contact.objects.filter(source__identifier="cit").exists())
        self.assertTrue(Contact.objects.filter(pk=other_contact.pk).exists())

    def test_cit_relation_cleanup_keeps_fmfi_relations(self):
        self.import_all()
        fmfi_relation = Relation.objects.create(
            person=self.person, workplace=Workplace.objects.get(cit_id=507)
        )
        self.change_export("relations", lambda data: data.clear())
        cit.import_relations(self.store)
        self.assertEqual(list(Relation.objects.all()), [fmfi_relation])

    def test_fmfi_only_person_is_taken_over_by_cit(self):
        cit.import_workplaces(self.store)
        fmfi_person = Person.objects.create(login="horak", last_name="FMFI")
        Relation.objects.create(
            person=fmfi_person, workplace=Workplace.objects.get(cit_id=507)
        )
        self.change_export(
            "users",
            lambda data: data.update(
                {
                    "102": {
                        "id": 102,
                        "uoc": "1002",
                        "login": "horak",
                        "first_name": "Peter",
                        "middle_name": None,
                        "last_name": "Horák",
                        "title_before": "",
                        "title_after": "",
                    }
                }
            ),
        )
        cit.import_people(self.store)
        fmfi_person.refresh_from_db()
        self.assertEqual(fmfi_person.university_id, 1002)
        self.assertEqual(fmfi_person.last_name, "Horák")
        self.assertEqual(Person.objects.count(), 2)
        self.assertFalse(Relation.objects.filter(person=fmfi_person).exists())

    def test_unknown_contact_type_and_unmapped_person_are_skipped(self):
        self.change_export(
            "contacts",
            lambda data: data["varchar"]["501"].update(contact_type_id="999"),
        )
        self.change_export(
            "contacts",
            lambda data: data["varchar"]["502"].update(workplace_user_id="999"),
        )
        cit.import_contacts(self.store)
        self.assertFalse(Contact.objects.exists())


class FMFIImportTests(ImportTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.faculty = Workplace.objects.create(
            cit_id=cit.FMFI_CIT_ID, name_sk="Fakulta"
        )
        cls.department = Workplace.objects.create(
            cit_id=fmfi.DEPARTMENT_CIT_IDS["KAI"],
            parent=cls.faculty,
            name_sk="Katedra aplikovanej informatiky",
        )

    def read_fixture(self):
        with (DATA / "fmfi.csv").open(encoding="utf-8") as reader:
            return fmfi.read_rows(reader)

    def import_contacts_fixture(self):
        fmfi.import_contacts(self.read_fixture())

    def import_fixture(self, rows=None):
        if rows is None:
            rows = self.read_fixture()
        fmfi.import_people(rows)
        fmfi.import_relations(rows)
        fmfi.import_contacts(rows)

    def test_read_rows_strips_values_and_skips_rows_without_login(self):
        rows = self.read_fixture()
        self.assertEqual([row["log"] for row in rows], ["novak", "horak", "kral"])

    def test_contacts_import_is_repeatable_and_skips_unknown_people(self):
        self.import_contacts_fixture()
        self.import_contacts_fixture()
        self.assertEqual(Contact.objects.count(), 4)
        self.assertEqual(Person.objects.count(), 1)
        self.assertEqual(
            Contact.objects.get(contact_type__identifier="room").value, "A 123"
        )
        self.assertEqual(
            Contact.objects.get(contact_type__identifier="phone").value, "1234"
        )

    def test_stale_contacts_are_removed_without_affecting_other_sources(self):
        stale = self.stale_contact("fmfi")
        other = self.stale_contact("cit")
        self.import_contacts_fixture()
        self.assertFalse(Contact.objects.filter(pk=stale.pk).exists())
        self.assertTrue(Contact.objects.filter(pk=other.pk).exists())

    def test_import_is_repeatable_and_creates_fmfi_only_people(self):
        self.import_fixture()
        self.import_fixture()
        self.assertEqual(Person.objects.count(), 3)
        horak = Person.objects.get(login="horak")
        self.assertIsNone(horak.university_id)
        self.assertEqual(horak.first_name, "Peter")
        self.assertEqual(horak.last_name, "Horák")
        self.assertEqual(horak.title_before, "doc. RNDr.")
        self.assertEqual(horak.title_after, "PhD.")
        self.assertEqual(Person.objects.get(login="kral").title_before, "prof.")

    def test_cit_people_are_not_overwritten(self):
        self.import_fixture()
        self.person.refresh_from_db()
        self.assertEqual(self.person.university_id, 1001)
        self.assertEqual(self.person.first_name, "Jana")
        self.assertEqual(self.person.last_name, "Nováková")
        self.assertEqual(self.person.title_before, "")

    def test_relations_are_created_only_for_fmfi_only_people(self):
        self.import_fixture()
        self.import_fixture()
        self.assertEqual(Relation.objects.count(), 2)
        self.assertFalse(Relation.objects.filter(person=self.person).exists())

        horak = Relation.objects.get(person__login="horak")
        self.assertIsNone(horak.cit_id)
        self.assertEqual(horak.workplace, self.department)
        self.assertEqual(horak.job_title_sk, "externý učiteľ")
        self.assertEqual(horak.job_title_en, "external teacher")

        kral = Relation.objects.get(person__login="kral")
        self.assertEqual(kral.workplace, self.faculty)
        self.assertEqual(kral.job_title_sk, "emeritný profesor")
        self.assertEqual(kral.job_title_en, "professor emeritus")

    def test_job_title_fallbacks(self):
        cases = [
            ({"PZ_naz": "doktorandi", "dce": "D"}, ("doktorand", "PhD student")),
            (
                {"PZ_naz": "doktorandi", "dce": "E"},
                ("externý doktorand", "external PhD student"),
            ),
            ({"PZ_naz": "ostatní pracovníci", "dce": "E"}, ("", "")),
            ({"funkc": "Tajomník pre IT"}, ("tajomník pre IT", "Tajomník pre IT")),
        ]
        for row, expected in cases:
            with self.subTest(row=row):
                self.assertEqual(fmfi._get_job_title(row), expected)

    def test_contacts_are_imported_for_fmfi_only_people(self):
        self.import_fixture()
        horak = Person.objects.get(login="horak")
        self.assertEqual(
            {contact.value for contact in horak.contact_set.all()},
            {"5678", "horak@example.test", "B 456"},
        )
        self.assertFalse(Person.objects.get(login="kral").contact_set.exists())

    def test_people_missing_from_sheet_are_removed_with_their_data(self):
        cit_relation = Relation.objects.create(
            cit_id=1, person=self.person, workplace=self.department
        )
        self.import_fixture()
        rows = [row for row in self.read_fixture() if row["log"] != "horak"]
        self.import_fixture(rows)
        self.assertFalse(Person.objects.filter(login="horak").exists())
        self.assertFalse(Contact.objects.filter(value="horak@example.test").exists())
        fmfi_relations = Relation.objects.filter(cit_id__isnull=True)
        self.assertEqual(
            list(fmfi_relations.values_list("person__login", flat=True)), ["kral"]
        )
        self.assertTrue(Relation.objects.filter(pk=cit_relation.pk).exists())
        self.assertTrue(Person.objects.filter(pk=self.person.pk).exists())

    def test_fmfi_only_people_are_listed_under_faculty(self):
        self.import_fixture()
        response = self.client.get(reverse("index"))
        logins = [person.login for person in response.context["page_obj"]]
        self.assertIn("horak", logins)
        self.assertIn("kral", logins)
        self.assertNotIn("novak", logins)

        response = self.client.get(reverse("profile", args=["horak"]))
        self.assertContains(response, "Katedra aplikovanej informatiky")
        self.assertContains(response, "externý učiteľ")


class CandleImportTests(ImportTestCase):
    def response(self, contents):
        return Mock(content=contents)

    @patch("ludia.contacts.imports.candle.requests.get")
    def test_import_is_repeatable_and_skips_unknown_teachers(self, get):
        get.return_value = self.response((DATA / "candle.xml").read_bytes())
        candle.import_timetables()
        candle.import_timetables()
        lesson = Lesson.objects.get()
        self.assertEqual(lesson.person, self.person)
        self.assertEqual(lesson.candle_id, 601)
        self.assertEqual(lesson.day_of_week, 3)
        self.assertEqual(lesson.start_time, time(9))
        self.assertEqual(lesson.end_time, time(10, 30))
        self.assertEqual(lesson.subject_code, "INF101")
        self.assertEqual(lesson.teachers, "Jana Nováková, Unknown Teacher")

    @patch("ludia.contacts.imports.candle.requests.get")
    def test_updates_lessons_and_removes_missing_lessons(self, get):
        contents = (DATA / "candle.xml").read_bytes()
        get.return_value = self.response(contents)
        candle.import_timetables()
        original_id = Lesson.objects.get().pk
        get.return_value = self.response(contents.replace(b"A - 123", b"B - 456"))
        candle.import_timetables()
        self.assertEqual(Lesson.objects.get().pk, original_id)
        self.assertEqual(Lesson.objects.get().room, "B - 456")
        get.return_value = self.response(b"<timetable />")
        candle.import_timetables()
        self.assertFalse(Lesson.objects.exists())


class VUPCHImportTests(ImportTestCase):
    url = vupch.REPO_ROOT + "FMFI/SK/novak.uniba.sk.xml"

    def test_parse_selected_publications_and_orcid(self):
        data = vupch.parse_vupch((DATA / "vupch.xml").read_text())
        self.assertEqual(data.orcid, "0000-0002-1825-0097")
        self.assertEqual(
            data.publications,
            [
                "Nováková, J. A sample paper. https://doi.org/10.1234/example.",
                "A second paper without a DOI.",
            ],
        )

    def test_parse_falls_back_to_vi2_and_handles_missing_sections(self):
        contents = (DATA / "vupch.xml").read_text().replace("VI.3", "VI.4")
        self.assertEqual(
            vupch.parse_vupch(contents).publications, ["Not a selected publication"]
        )
        self.assertEqual(vupch.parse_vupch("<osoba />"), vupch.VUPCHData("", []))

    @patch("ludia.contacts.imports.vupch.requests.get")
    def test_file_import_updates_person_and_synchronizes_publications(self, get):
        get.return_value = Mock(text=(DATA / "vupch.xml").read_text())
        vupch._import_vupch_file(self.url)
        publication = Publication.objects.get(doi="10.1234/example")
        publication.display_text = "Editorial correction"
        publication.save()
        vupch._import_vupch_file(self.url)
        self.person.refresh_from_db()
        publication.refresh_from_db()
        self.assertEqual(self.person.orcid, "0000-0002-1825-0097")
        self.assertEqual(self.person.vupch_url, self.url.removesuffix(".xml") + ".html")
        self.assertEqual(Publication.objects.count(), 2)
        self.assertEqual(publication.display_text, "Editorial correction")
        get.return_value = Mock(text="<osoba />")
        vupch._import_vupch_file(self.url)
        self.assertFalse(Publication.objects.exists())
        self.person.refresh_from_db()
        self.assertEqual(self.person.orcid, "")

    @patch("ludia.contacts.imports.vupch.requests.get")
    def test_unknown_person_is_not_downloaded(self, get):
        vupch._import_vupch_file(self.url.replace("novak", "unknown"))
        get.assert_not_called()

    @patch("ludia.contacts.imports.vupch.requests.get")
    def test_failed_download_or_invalid_xml_preserves_existing_data(self, get):
        publication = Publication.objects.create(
            person=self.person, raw_text="Existing"
        )
        for response in (Mock(text="not XML"), Mock()):
            with self.subTest(response=response):
                get.return_value = response
                if response.text != "not XML":
                    response.raise_for_status.side_effect = requests.HTTPError(
                        "Unavailable"
                    )
                with self.assertLogs(vupch.logger, level="ERROR"):
                    vupch._import_vupch_file(self.url)
                self.assertTrue(Publication.objects.filter(pk=publication.pk).exists())

    @patch("ludia.contacts.imports.vupch.requests.get")
    def test_repository_discovery_and_duplicate_files(self, get):
        faculty_url = vupch.REPO_ROOT + "FMFI/"
        sk_url = faculty_url + "SK/"
        pages = {
            vupch.REPO_ROOT: '<a href="../">..</a><a href="FMFI/">FMFI</a>',
            faculty_url: '<a href="SK/">SK</a><a href="EN/">EN</a>',
            sk_url: '<a href="novak.uniba.sk.xml">XML</a>'
            '<a href="novak.uniba.sk.xml">Duplicate</a>'
            '<a href="novak.uniba.sk.html">HTML</a>',
            self.url: (DATA / "vupch.xml").read_text(),
        }
        get.side_effect = lambda url, **kwargs: Mock(text=pages[url])
        vupch.import_vupch()
        self.assertEqual(Publication.objects.count(), 2)
        self.assertEqual(get.call_count, 4)


class NormalizeRoomTests(SimpleTestCase):
    def test_normalize_room(self):
        cases = {
            "F1-123": "F1 123",
            "F2 - 123": "F2 123",
            "M-X": "M X",
            "M 123": "M 123",
            "F1 -123": "F1 -123",
            "F1 - -123": "F1 -123",
            "F1--123": "F1 -123",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(normalize_room(value), expected)
