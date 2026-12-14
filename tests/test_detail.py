import re
import smtplib
from datetime import datetime, timedelta
from io import BytesIO
from math import ceil
from types import SimpleNamespace

import pytest
from flask import url_for
from flask_weasyprint import HTML
from openpyxl import load_workbook
from sqlalchemy import and_

from registry.donor.models import (
    AwardedMedals,
    AwardEligibilitySnapshot,
    Batch,
    DonationCenter,
    DonorsOverview,
    Note,
    Record,
)
from registry.extensions import db
from registry.list.models import Medals

from .fixtures import delete_note_if_exists, new_rc_if_ignored, sample_of_rc
from .helpers import login


class TestDetail:
    @pytest.mark.parametrize("rodne_cislo", sample_of_rc(50))
    def test_detail(self, user, testapp, rodne_cislo):
        """Just a simple test that the detail page loads for some random donors"""
        rodne_cislo = new_rc_if_ignored(rodne_cislo)
        login(user, testapp)
        res = testapp.get(url_for("donor.detail", rc=rodne_cislo))
        assert res.status_code == 200
        assert "<td></td>" not in res
        # Check that the sum of the donations is eqal to the total count
        donations_list = re.search(r">Počty darování</h[1-6]>.*?</b>", res.text, re.S)
        numbers = re.findall(r"(\d+)[\n<]{1}", donations_list.group())
        numbers = list(map(int, numbers))
        assert sum(numbers[:-1]) == numbers[-1]

    @pytest.mark.parametrize("rodne_cislo", sample_of_rc(5))
    def test_save_update_note(self, user, testapp, rodne_cislo):
        rodne_cislo = new_rc_if_ignored(rodne_cislo)
        # Make sure no note exists for this RC
        delete_note_if_exists(rodne_cislo)
        existing_notes = Note.query.count()
        login(user, testapp)
        res = testapp.get(url_for("donor.detail", rc=rodne_cislo))
        # New note
        form = res.forms["noteForm"]
        assert form.fields["note"][0].value == ""
        form.fields["note"][0].value = "Lorem ipsum"
        res = form.submit().follow()
        assert res.status_code == 200
        assert "Poznámka uložena." in res
        assert "Lorem ipsum</textarea>" in res.text
        assert Note.query.count() == existing_notes + 1
        # Update existing
        form = res.forms["noteForm"]
        assert form.fields["note"][0].value == "Lorem ipsum"
        form.fields["note"][0].value += " dolor sit amet,"
        res = form.submit().follow()
        assert res.status_code == 200
        assert "Poznámka uložena." in res
        assert "Lorem ipsum dolor sit amet,</textarea>" in res.text
        assert Note.query.count() == existing_notes + 1

    @pytest.mark.parametrize("rodne_cislo", sample_of_rc(5))
    def test_emails_in_notes(self, user, testapp, rodne_cislo):
        rodne_cislo = new_rc_if_ignored(rodne_cislo)
        login(user, testapp)
        res = testapp.get(url_for("donor.detail", rc=rodne_cislo))
        # No e-mail in the note
        assert "E-mail:" not in res.text
        assert '<a href="mailto:' not in res.text
        # Add first e-mail
        form = res.forms["noteForm"]
        form.fields["note"][0].value += "\nfoo@example.com"
        res = form.submit().follow()
        assert res.status_code == 200
        assert "Poznámka uložena." in res
        assert "E-mail:" in res.text
        assert '<a href="mailto:foo@example.com">foo@example.com</a>' in res.text
        # Add second e-mail
        form = res.forms["noteForm"]
        form.fields["note"][0].value += "\nbar@example.com"
        res = form.submit().follow()
        assert res.status_code == 200
        assert "Poznámka uložena." in res
        assert "E-mail:" in res.text
        assert '<a href="mailto:foo@example.com">foo@example.com</a>' in res.text
        assert '<a href="mailto:bar@example.com">bar@example.com</a>' in res.text

    @pytest.mark.parametrize("rodne_cislo", sample_of_rc(10))
    def test_manual_import_prepare(self, user, testapp, rodne_cislo):
        rodne_cislo = new_rc_if_ignored(rodne_cislo)
        login(user, testapp)

        donation_centers = DonationCenter.query.all()

        for dc in donation_centers + ["manual"]:
            dc_db_id = dc.id if dc != "manual" else None
            dc_id = dc.id if dc != "manual" else -1
            import_increments = dc.import_increments if dc != "manual" else True
            last_record = (
                Record.query.join(Batch)
                .filter(Record.rodne_cislo == rodne_cislo)
                .filter(Batch.donation_center_id == dc_db_id)
                .order_by(Batch.imported_at.desc())
                .first()
            )
            if last_record is None or not import_increments:
                last_record = (
                    Record.query.join(Batch)
                    .filter(Record.rodne_cislo == rodne_cislo)
                    .order_by(Batch.imported_at.desc())
                    .first()
                )
                expected_eol = ";_POČET_"
            else:
                expected_eol = f";{last_record.donation_count}+_POČET_"

            detail = testapp.get(url_for("donor.detail", rc=rodne_cislo))
            manual_import_form = detail.forms["manualImportForm"]
            manual_import_form.fields["donation_center"][0].select(dc_id)
            import_page = manual_import_form.submit()
            import_form = import_page.forms[0]
            assert import_form.fields["donation_center_id"][0].value == str(dc_id)
            input_data = import_form.fields["input_data"][0].value
            for field in (
                "rodne_cislo",
                "first_name",
                "last_name",
                "address",
                "city",
                "postal_code",
                "kod_pojistovny",
            ):
                assert getattr(last_record, field) + ";" in input_data
            assert expected_eol in input_data


class TestAwardDocument:
    @pytest.mark.parametrize("medal_slug", ["br", "kr3"])
    def test_award_document_groups_match_spreadsheet(
        self, user, testapp, monkeypatch, medal_slug
    ):
        centers = DonationCenter.query.order_by(DonationCenter.slug.desc()).all()
        # Surname order deliberately interleaves centers, including manual-only donors.
        memberships = [[], [0], [1], [0, 1], [0], []]
        donors = []
        for index, membership in enumerate(memberships):
            counts = {
                f"donation_count_{dc.slug}": 10 if i in membership else 0
                for i, dc in enumerate(centers)
            }
            donors.append(
                SimpleNamespace(
                    first_name="Jan",
                    last_name=f"Donor{index}",
                    rodne_cislo=f"800101000{index}",
                    address="Ulice 1",
                    city="Město",
                    postal_code="73801",
                    kod_pojistovny="111",
                    note=None,
                    donation_count_manual=20 if not membership else 0,
                    **counts,
                )
            )
        monkeypatch.setattr(
            "registry.donor.views.get_eligible_donors_for_medal", lambda medal: donors
        )
        login(user, testapp)
        spreadsheet = testapp.get(
            url_for("donor.award_prep_download_table", medal_slug=medal_slug)
        )
        workbook = load_workbook(BytesIO(spreadsheet.body))
        expected_groups = {
            "roztridit": ["Donor0", "Donor3", "Donor5"],
            centers[0].title: ["Donor1", "Donor4"],
            centers[1].title: ["Donor2"],
        }
        assert workbook.sheetnames == ["roztridit", *(dc.title for dc in centers)]
        for sheet in workbook:
            assert [row[1] for row in sheet.iter_rows(min_row=2, values_only=True)] == (
                expected_groups.get(sheet.title, [])
            )

        letters = testapp.get(
            url_for(
                "donor.render_award_documents_for_award_prep", medal_slug=medal_slug
            )
        )
        pages = letters.html.select(".page")
        expected_pages = []
        for title, names in expected_groups.items():
            expected_pages.append((title, True))
            expected_pages.extend((name, False) for name in names)
        assert len(pages) == len(expected_pages)
        for page, (text, is_divider) in zip(pages, expected_pages):
            assert text in page.get_text()
            assert ("group-divider" in page["class"]) == is_divider

        document = HTML(string=letters.text).render()
        page_texts = [
            " ".join(
                box.text for box in page._page_box.descendants() if hasattr(box, "text")
            )
            for page in document.pages
        ]
        # Font metrics may push a letter's footer onto a second page.
        content_pages = [
            text
            for text in page_texts
            if any(expected in text for expected, _ in expected_pages)
        ]
        assert len(content_pages) == len(expected_pages)
        for text, (expected, is_divider) in zip(content_pages, expected_pages):
            assert expected in text
            if is_divider:
                assert text == expected

    def test_empty_award_documents_have_no_dividers(self, user, testapp, monkeypatch):
        monkeypatch.setattr(
            "registry.donor.views.get_eligible_donors_for_medal", lambda medal: []
        )
        login(user, testapp)
        letters = testapp.get(
            url_for("donor.render_award_documents_for_award_prep", medal_slug="br")
        )
        assert not letters.html.select(".page")

    @pytest.mark.parametrize("rodne_cislo", ("391105000", "9701037137", "151008110"))
    def test_award_doc_for_man(self, user, testapp, rodne_cislo):
        overview = db.session.get(DonorsOverview, rodne_cislo)
        medals = Medals.query.all()
        login(user, testapp)
        for medal in medals:
            doc = testapp.get(
                url_for(
                    "donor.render_award_document", rc=rodne_cislo, medal_slug=medal.slug
                )
            )

            assert f"{rodne_cislo[:6]}/{rodne_cislo[6:]}" in doc
            assert overview.first_name in doc
            assert overview.last_name in doc
            assert "pracovník" in doc
            assert "jeho" in doc
            assert "p." in doc
            assert medal.title not in doc
            assert medal.title_acc in doc
            assert medal.title_instr in doc
            assert re.search(r"<img src=\"/static/stamps/.*\.png\"", doc.text)

    @pytest.mark.parametrize("rodne_cislo", ("0457098862", "0552277759", "0160031652"))
    def test_award_doc_for_woman(self, user, testapp, rodne_cislo):
        overview = db.session.get(DonorsOverview, rodne_cislo)
        medals = Medals.query.all()
        login(user, testapp)
        for medal in medals:
            doc = testapp.get(
                url_for(
                    "donor.render_award_document", rc=rodne_cislo, medal_slug=medal.slug
                )
            )

            assert f"{rodne_cislo[:6]}/{rodne_cislo[6:]}" in doc
            assert overview.first_name in doc
            assert overview.last_name in doc
            assert "pracovnice" in doc
            assert "její" in doc
            assert "pí" in doc
            assert medal.title not in doc
            assert medal.title_acc in doc
            assert medal.title_instr in doc
            assert re.search(r"<img src=\"/static/stamps/.*\.png\"", doc.text)

    @pytest.mark.parametrize("rodne_cislo", sample_of_rc(5))
    def test_award_doc_dates(self, user, testapp, db, rodne_cislo):
        today = datetime.now().strftime("%-d. %-m. %Y")
        login(user, testapp)

        # Test medal from the old system, where the date is unknown
        awarded_at = None
        am = AwardedMedals.query.filter(
            AwardedMedals.rodne_cislo == rodne_cislo, AwardedMedals.medal_id == 1
        ).first()
        if am:
            am.awarded_at = awarded_at
        else:
            am = AwardedMedals(
                rodne_cislo=rodne_cislo, medal_id=1, awarded_at=awarded_at
            )
        db.session.add(am)
        db.session.commit()

        doc = testapp.get(
            url_for("donor.render_award_document", rc=rodne_cislo, medal_slug="br")
        )

        assert f"Ve Frýdku-Místku, dne {today}" in doc

        # Test medal from the new system, where the date is known
        awarded_at = datetime(1989, 11, 17, 12, 23, 12)
        am = AwardedMedals.query.filter(
            AwardedMedals.rodne_cislo == rodne_cislo, AwardedMedals.medal_id == 2
        ).first()
        if am:
            am.awarded_at = awarded_at
        else:
            am = AwardedMedals(
                rodne_cislo=rodne_cislo, medal_id=2, awarded_at=awarded_at
            )
        db.session.add(am)
        db.session.commit()

        doc = testapp.get(
            url_for("donor.render_award_document", rc=rodne_cislo, medal_slug="st")
        )

        assert "Ve Frýdku-Místku, dne 17. 11. 1989" in doc

    @pytest.mark.parametrize("rodne_cislo", sample_of_rc(5))
    def test_award_doc_today(self, user, testapp, db, rodne_cislo):
        """Test that if today is set in request arguments,
        document always content today's date"""
        today = datetime.now().strftime("%-d. %-m. %Y")
        login(user, testapp)
        medals = Medals.query.all()
        for medal in medals:
            doc = testapp.get(
                url_for(
                    "donor.render_award_document",
                    rc=rodne_cislo,
                    medal_slug=medal.slug,
                    today=1,
                )
            )

            assert f"Ve Frýdku-Místku, dne {today}" in doc

    @pytest.mark.parametrize("medal_id", range(1, 8))
    def test_award_prep_documents(self, user, testapp, medal_id):
        medal = db.session.get(Medals, medal_id)
        medal_kr3 = Medals.query.filter(Medals.slug == "kr3").first_or_404()
        today = datetime.now().strftime("%-d. %-m. %Y") if medal < medal_kr3 else ""

        # Create snapshot for medals that require it
        if medal.use_snapshot():
            current_year = datetime.now().year
            AwardEligibilitySnapshot.create_snapshot(medal, current_year)

        login(user, testapp)
        page = testapp.get(url_for("donor.award_prep", medal_slug=medal.slug))
        rows = page.text.count("<tr") - 1  # Minus 1 for table header
        documents = page.click(description="Potvrzení k medailím pro všechny")

        assert rows == documents.text.count('<div class="page">')
        assert rows == documents.text.count(f"Ve Frýdku-Místku, dne {today}")

    @pytest.mark.parametrize("rodne_cislo", sample_of_rc(3))
    def test_email_award_document_no_email(self, user, testapp, rodne_cislo):
        rodne_cislo = new_rc_if_ignored(rodne_cislo)
        login(user, testapp)
        res = testapp.get(url_for("donor.detail", rc=rodne_cislo))
        # Make sure the note is empty
        form = res.forms["noteForm"]
        form.fields["note"][0].value = ""
        res = form.submit().follow()
        assert res.status_code == 200
        assert "Poznámka uložena." in res
        # There should be no buttons to send e-mails now
        assert "/email_award_document/" not in res
        assert "📧" not in res
        # If called somehow anyway, proper error is displayed
        res = testapp.get(
            url_for("donor.email_award_document", rc=rodne_cislo, medal_slug="st")
        ).follow()
        assert "Dárce nemá v poznámce žádný e-mail." in res

    @pytest.mark.parametrize(
        "note,expected_to",
        [
            ("foo@bar.baz", "foo@bar.baz"),
            ("foo@bar.baz\nboss@example.com", "foo@bar.baz, boss@example.com"),
            ("Some random text foo@bar.baz", "foo@bar.baz"),
            ("foo@bar.baz and some random note", "foo@bar.baz"),
            (
                "heading email@example.com heading 2 email2@example.com",
                "email@example.com, email2@example.com",
            ),
        ],
    )
    @pytest.mark.parametrize("medal_id", range(1, 8))
    @pytest.mark.parametrize("rodne_cislo", sample_of_rc(2))
    def test_email_award_document(
        self, user, testapp, note, expected_to, medal_id, rodne_cislo, mock_smtp
    ):
        rodne_cislo = new_rc_if_ignored(rodne_cislo)
        medal = db.session.get(Medals, medal_id)
        # Make sure at least some medals are already awarded
        awarded_medals = (
            AwardedMedals.query.filter(AwardedMedals.rodne_cislo == rodne_cislo)
            .order_by(AwardedMedals.medal_id.asc())
            .all()
        )
        if len(awarded_medals) == 0 and medal_id % 2 == 0:
            am = AwardedMedals(
                rodne_cislo=rodne_cislo,
                medal_id=medal_id,
                awarded_at=datetime.now() - timedelta(weeks=1),
            )
            db.session.add(am)
            db.session.commit()
            DonorsOverview.refresh_overview()
        login(user, testapp)
        res = testapp.get(url_for("donor.detail", rc=rodne_cislo))
        # Make sure there is one e-mail in the note
        form = res.forms["noteForm"]
        form.fields["note"][0].value = note
        res = form.submit().follow()
        assert res.status_code == 200
        assert "Poznámka uložena." in res
        # There should be buttons to send e-mails present
        assert "/email_award_document/" in res
        assert "📧" in res
        # Click on the button
        res = res.click(
            description="📧", href=f"/email_award_document/{medal.slug}"
        ).follow()
        assert "E-mail odeslán." in res
        # Assert proper mail has been sent
        ctx_mngr = mock_smtp.__enter__.return_value
        ctx_mngr.login.assert_called_once()
        ctx_mngr.send_message.assert_called_once()
        message = ctx_mngr.send_message.call_args[0][0]
        assert message["to"] == expected_to
        assert message["cc"] == "foo@example.com"
        assert message["subject"] == "Ocenění za darování krve a krevních složek"
        for part in message.walk():
            content_type = part.get_content_type()
            content_disposition = str(part.get("Content-Disposition"))
            if content_type == "text/plain" and "attachment" not in content_disposition:
                charset = part.get_content_charset() or "utf-8"
                content = part.get_payload(decode=True).decode(
                    charset, errors="replace"
                )
                if medal.slug in ("br", "st"):
                    assert "si prosím vyzvedněte" in content
                elif medal.slug in ("zl", "kr3"):
                    assert "se uskuteční na podzim v Třinci a Frýdku-Místku" in content
                elif medal.slug in ("kr2", "kr1", "plk"):
                    assert "Pozvánku na slavnostní oceňování obdržíte" in content

    def test_email_award_document_smtp_error(self, user, testapp, mock_smtp):
        rodne_cislo = new_rc_if_ignored(next(sample_of_rc(1)))
        if not AwardedMedals.query.filter_by(rodne_cislo=rodne_cislo).first():
            db.session.add(
                AwardedMedals(
                    rodne_cislo=rodne_cislo,
                    medal_id=1,
                    awarded_at=datetime.now() - timedelta(weeks=1),
                )
            )
            db.session.commit()
            DonorsOverview.refresh_overview()
        awarded = AwardedMedals.query.filter_by(rodne_cislo=rodne_cislo).first()
        medal = db.session.get(Medals, awarded.medal_id)
        mock_smtp.__enter__.return_value.login.side_effect = (
            smtplib.SMTPAuthenticationError(535, b"bad")
        )
        login(user, testapp)
        res = testapp.get(url_for("donor.detail", rc=rodne_cislo))
        form = res.forms["noteForm"]
        form.fields["note"][0].value = "foo@bar.baz"
        res = form.submit().follow()
        res = res.click(
            description="📧", href=f"/email_award_document/{medal.slug}"
        ).follow()
        assert "E-mail nebyl odeslán" in res
        assert "E-mail odeslán." not in res
        mock_smtp.__enter__.return_value.send_message.assert_not_called()


class TestConfirmationdDocument:
    @pytest.mark.parametrize("rodne_cislo", ("391105000", "9701037137", "151008110"))
    def test_confirmation_doc_for_man(self, user, testapp, rodne_cislo):
        overview = db.session.get(DonorsOverview, rodne_cislo)
        login(user, testapp)
        doc = testapp.get(url_for("donor.render_confirmation_document", rc=rodne_cislo))

        assert f"{rodne_cislo[:6]}/{rodne_cislo[6:]}" in doc
        assert f"p. {overview.first_name} {overview.last_name}" in doc
        assert f" {overview.donation_count_total} bezpříspěvkových odběrů" in doc
        assert re.search(r"<img src=\"/static/stamps/.*\.png\"", doc.text)
        assert re.search(r"<img src=\"/static/signatures/.*\.png\"", doc.text)

        awarded_medals = (
            AwardedMedals.query.filter(AwardedMedals.rodne_cislo == rodne_cislo)
            .order_by(AwardedMedals.medal_id.asc())
            .all()
        )
        if len(awarded_medals):
            assert "Dárce je držitelem" in doc
        else:
            assert "Dárce je držitelem" not in doc

        for awarded_medal in awarded_medals:
            assert awarded_medal.medal.title in doc

    @pytest.mark.parametrize("rodne_cislo", ("0457098862", "0552277759", "0160031652"))
    def test_confirmation_doc_for_woman(self, user, testapp, rodne_cislo):
        overview = db.session.get(DonorsOverview, rodne_cislo)
        login(user, testapp)
        doc = testapp.get(url_for("donor.render_confirmation_document", rc=rodne_cislo))

        assert f"{rodne_cislo[:6]}/{rodne_cislo[6:]}" in doc
        assert f"pí {overview.first_name} {overview.last_name}" in doc
        assert f" {overview.donation_count_total} bezpříspěvkových odběrů" in doc
        assert re.search(r"<img src=\"/static/stamps/.*\.png\"", doc.text)
        assert re.search(r"<img src=\"/static/signatures/.*\.png\"", doc.text)

        awarded_medals = (
            AwardedMedals.query.filter(AwardedMedals.rodne_cislo == rodne_cislo)
            .order_by(AwardedMedals.medal_id.asc())
            .all()
        )
        if len(awarded_medals):
            assert "Dárkyně je držitelkou" in doc
        else:
            assert "Dárkyně je držitelkou" not in doc

        for awarded_medal in awarded_medals:
            assert awarded_medal.medal.title in doc


class TestEnvelopeLabels:
    @pytest.mark.parametrize("medal_id", range(1, 8))
    def test_envelope_labels(self, user, testapp, medal_id):
        medal = db.session.get(Medals, medal_id)

        # Create snapshot for medals that require it
        if medal.use_snapshot():
            current_year = datetime.now().year
            AwardEligibilitySnapshot.create_snapshot(medal, current_year)

        login(user, testapp)
        page = testapp.get(url_for("donor.award_prep", medal_slug=medal.slug))
        labels = page.forms["printEnvelopeLabelsForm"].submit()
        eligible_donors = DonorsOverview.query.filter(
            and_(
                DonorsOverview.donation_count_total >= medal.minimum_donations,
                getattr(DonorsOverview, "awarded_medal_" + medal.slug).is_(False),
            )
        ).count()

        pages_count = labels.text.count('<div class="page">')
        assert ceil(eligible_donors / 16) == pages_count

        labels_count = labels.text.count('<div class="label">')
        assert labels_count == eligible_donors

    def test_envelope_labels_detail(self, user, testapp):
        medal = db.session.get(Medals, 1)
        login(user, testapp)
        page = testapp.get(url_for("donor.award_prep", medal_slug=medal.slug))
        labels = page.forms["printEnvelopeLabelsForm"].submit()
        eligible_donors = DonorsOverview.query.filter(
            and_(
                DonorsOverview.donation_count_total >= medal.minimum_donations,
                getattr(DonorsOverview, "awarded_medal_" + medal.slug).is_(False),
            )
        ).all()

        for donor in eligible_donors:
            assert f"<p>{donor.first_name} {donor.last_name}</p>" in labels.text
            assert f"<p>{donor.address}</p>" in labels.text
            assert f"<p>{donor.postal_code} {donor.city}</p>" in labels.text

    @pytest.mark.parametrize("skip", (1, 3, 9, 13))
    @pytest.mark.parametrize("medal_id", range(1, 8))
    def test_envelope_labels_skip(self, user, testapp, medal_id, skip):
        medal = db.session.get(Medals, medal_id)

        # Create snapshot for medals that require it
        if medal.use_snapshot():
            current_year = datetime.now().year
            AwardEligibilitySnapshot.create_snapshot(medal, current_year)

        login(user, testapp)
        page = testapp.get(url_for("donor.award_prep", medal_slug=medal.slug))
        page.forms["printEnvelopeLabelsForm"].fields["skip"][0].value = skip
        labels = page.forms["printEnvelopeLabelsForm"].submit()
        eligible_donors = DonorsOverview.query.filter(
            and_(
                DonorsOverview.donation_count_total >= medal.minimum_donations,
                getattr(DonorsOverview, "awarded_medal_" + medal.slug).is_(False),
            )
        ).count()

        labels_count = labels.text.count('<div class="label">')
        assert labels_count == eligible_donors + skip

        pages_count = labels.text.count('<div class="page">')
        assert ceil((eligible_donors + skip) / 16) == pages_count

        empty_p = labels.text.count("<p></p>")  # for address
        space_p = labels.text.count("<p> </p>")  # for name and city

        assert empty_p == skip
        assert space_p == skip * 2

    @pytest.mark.parametrize("skip", (-1, -33, 99, 16))
    def test_envelope_labels_invalid_skip(self, user, testapp, skip):
        medal = db.session.get(Medals, 1)
        login(user, testapp)
        page = testapp.get(url_for("donor.award_prep", medal_slug=medal.slug))
        page.forms["printEnvelopeLabelsForm"].fields["skip"][0].value = skip
        labels = page.forms["printEnvelopeLabelsForm"].submit().follow()

        assert "Vynechat lze 0 až 15 štítků." in labels.text

    def test_envelope_labels_empty_skip(self, user, testapp):
        medal = db.session.get(Medals, 1)
        login(user, testapp)
        page = testapp.get(url_for("donor.award_prep", medal_slug=medal.slug))
        page.forms["printEnvelopeLabelsForm"].fields["skip"][0].value = ""
        labels = page.forms["printEnvelopeLabelsForm"].submit()
        eligible_donors = DonorsOverview.query.filter(
            and_(
                DonorsOverview.donation_count_total >= medal.minimum_donations,
                getattr(DonorsOverview, "awarded_medal_" + medal.slug).is_(False),
            )
        ).count()

        labels_count = labels.text.count('<div class="label">')
        assert labels_count == eligible_donors

        pages_count = labels.text.count('<div class="page">')
        assert ceil(eligible_donors / 16) == pages_count

        empty_p = labels.text.count("<p></p>")  # for address
        space_p = labels.text.count("<p> </p>")  # for name and city

        assert empty_p == 0
        assert space_p == 0

    @pytest.mark.parametrize("medal_id", (-1, -33, 99, 16))
    def test_envelope_labels_invalid_medal(self, user, testapp, medal_id):
        medal = db.session.get(Medals, 1)
        login(user, testapp)
        page = testapp.get(url_for("donor.award_prep", medal_slug=medal.slug))
        page.forms["printEnvelopeLabelsForm"].fields["medal_id"][0].value = medal_id
        labels = page.forms["printEnvelopeLabelsForm"].submit().follow()

        assert "Odeslána nevalidní data." in labels.text

    def test_envelope_detail(self, user, testapp):
        medal = db.session.get(Medals, 1)
        login(user, testapp)
        page = testapp.get(url_for("donor.award_prep", medal_slug=medal.slug))
        labels = page.forms["printEnvelopeForm"].submit()
        eligible_donors = DonorsOverview.query.filter(
            and_(
                DonorsOverview.donation_count_total >= medal.minimum_donations,
                getattr(DonorsOverview, "awarded_medal_" + medal.slug).is_(False),
            )
        ).all()

        for donor in eligible_donors:
            assert f"{donor.first_name} {donor.last_name}" in labels.text
            assert f"{donor.address}" in labels.text
            assert f"{donor.postal_code} {donor.city}" in labels.text

    @pytest.mark.parametrize("medal_id", (-1, -33, 99, 16))
    def test_envelope_invalid_medal(self, user, testapp, medal_id):
        medal = db.session.get(Medals, 1)
        login(user, testapp)
        page = testapp.get(url_for("donor.award_prep", medal_slug=medal.slug))
        page.forms["printEnvelopeForm"].fields["medal_id"][0].value = medal_id
        labels = page.forms["printEnvelopeForm"].submit().follow()

        assert "Odeslána nevalidní data." in labels.text


class TestAwardPrepExport:
    @pytest.mark.parametrize("medal_id", range(1, 8))
    def test_award_prep_xlsx_table(self, user, testapp, medal_id):
        medal = db.session.get(Medals, medal_id)
        donation_centers = DonationCenter.query.all()
        dc_names = [dc.title for dc in donation_centers]

        # Create snapshot for medals that require it
        if medal.use_snapshot():
            current_year = datetime.now().year
            count = AwardEligibilitySnapshot.create_snapshot(medal, current_year)
            if count == 0:
                # Skip test for empty snapshots
                pytest.skip(f"No eligible donors for {medal.slug}")

        login(user, testapp)
        page = testapp.get(url_for("donor.award_prep", medal_slug=medal.slug))
        table_data = page.click(description="Stáhnout tabulku pro odběrná místa").body
        workbook = load_workbook(BytesIO(table_data))

        for sheetname in workbook.sheetnames:
            assert "roztridit" == sheetname or sheetname in dc_names
            assert workbook[sheetname]["A1"].value == "Jméno"
            assert workbook[sheetname]["B1"].value == "Příjmení"

            for x in range(2, 11):
                first_name = workbook[sheetname][f"A{x}"].value
                if first_name:
                    assert first_name in page
                else:
                    break
                last_name = workbook[sheetname][f"B{x}"].value
                assert last_name in page
