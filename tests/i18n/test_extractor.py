# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from pathlib import Path

from babel.messages import Catalog
from babel.messages.pofile import read_po, write_po

from fastedgy.i18n.extractor import I18nExtractor


def test_post_processing_keeps_a_long_first_message(tmp_path: Path) -> None:
    long = "A sentence long enough to be wrapped over several lines, so that its msgid opens on an empty string."
    catalog = Catalog(locale="fr")
    catalog.add(long, "Une phrase assez longue pour être coupée sur plusieurs lignes.")
    catalog.add("Short", "Court")
    po_file = tmp_path / "fr.po"

    with po_file.open("wb") as f:
        write_po(f, catalog)

    I18nExtractor.__new__(I18nExtractor)._post_process_po_file(str(po_file), "fr")

    with po_file.open("rb") as f:
        ids = [message.id for message in read_po(f, locale="fr") if message.id]

    assert ids == [long, "Short"]


def _clean(tmp_path: Path, catalog: Catalog) -> str:
    po_file = tmp_path / "fr.po"

    with po_file.open("wb") as f:
        write_po(f, catalog)

    I18nExtractor.__new__(I18nExtractor)._post_process_po_file(str(po_file), "fr")

    return po_file.read_text(encoding="utf-8")


def test_post_processing_writes_the_header_once(tmp_path: Path) -> None:
    catalog = Catalog(locale="fr")
    catalog.add("Short", "Court")

    content = _clean(tmp_path, catalog)

    assert content.count('"Content-Type: ') == 1
    assert content.count('msgid "Short"') == 1


def test_post_processing_ends_each_header_line_with_one_line_break(tmp_path: Path) -> None:
    catalog = Catalog(locale="fr")
    catalog.add("Short", "Court")

    content = _clean(tmp_path, catalog)

    assert "\\n\\n" not in content


def test_post_processing_names_the_plural_forms(tmp_path: Path) -> None:
    catalog = Catalog(locale="fr")
    catalog.add("Short", "Court")

    content = _clean(tmp_path, catalog)

    assert '"Plural-Forms: nplurals=2; plural=(n > 1);\\n"' in content


def test_a_message_keeps_the_apostrophes_and_quotes_its_other_delimiter_holds(tmp_path: Path) -> None:
    (tmp_path / "views.py").write_text(
        '_t("Ce lien n\'est plus valide")\n'
        "_ts('Il dit \"bonjour\"', name=1)\n"
        "_t(\"L'objet est requis\", field='subject')\n"
        "_('Plain')\n",
        encoding="utf-8",
    )

    messages = I18nExtractor.__new__(I18nExtractor)._extract_messages(str(tmp_path))

    assert messages == {"Ce lien n'est plus valide", 'Il dit "bonjour"', "L'objet est requis", "Plain"}


def test_a_message_is_read_as_python_reads_it(tmp_path: Path) -> None:
    (tmp_path / "views.py").write_text(
        '_ts(\n    "Ton paiement n\'a pas abouti. "\n    "Mets-le à jour.",\n)\n'
        '_ts("Partagé\\n{note}", note=1)\n'
        '_t(f"{name}")\n'
        "_t(label)\n",
        encoding="utf-8",
    )

    messages = I18nExtractor.__new__(I18nExtractor)._extract_messages(str(tmp_path))

    assert messages == {"Ton paiement n'a pas abouti. Mets-le à jour.", "Partagé\n{note}"}
