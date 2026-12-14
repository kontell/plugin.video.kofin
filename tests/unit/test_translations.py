"""Check the locale files Weblate writes.

Only what breaks at runtime fails: a malformed file, and a translation Kodi
would show whose format specifiers or bbcode differ from the English. A string
Weblate has not caught up with is shown in English and fails nothing.
"""

import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest


def _repo_root():
    return Path(__file__).resolve().parents[2]


sys.path.insert(0, str(_repo_root() / "tools/i18n"))

import po_lib
import pocheck


@pytest.fixture(scope="module")
def source():
    return po_lib.parse_entries()


def test_every_locale_folder_has_a_strings_file():
    assert po_lib.locales()


@pytest.mark.parametrize("locale", po_lib.locales())
def test_locale_preserves_placeholders_and_markup(locale, source):
    """kofin formats with a plain % tuple and has no positional form, so a
    reordered pair of %s swaps the arguments and nothing else would notice."""
    path = po_lib.locale_path(locale)
    errors = []
    assert pocheck.check_lines(path, errors) is not None
    pocheck.check_entries(po_lib.parse_entries(path), source, errors)
    assert errors == []


def test_check_skips_what_kodi_shows_in_english(source):
    """An entry translated from older English, or not translated, is shown in
    English, so its specifiers are not the translation's to keep."""
    ctx, msgid = _with_specifier(source)
    stale = [{"ctx": ctx, "msgid": "older English", "msgstr": "no specifier"}]
    empty = [{"ctx": ctx, "msgid": msgid, "msgstr": ""}]
    for entries in (stale, empty):
        errors = []
        pocheck.check_entries(entries, source, errors)
        assert errors == []


def test_check_fails_a_shown_translation_that_drops_a_specifier(source):
    ctx, msgid = _with_specifier(source)
    errors = []
    pocheck.check_entries(
        [{"ctx": ctx, "msgid": msgid, "msgstr": "no specifier"}], source, errors
    )
    assert errors


def test_addon_xml_english_summary_and_description_match_the_source(source):
    """The repository listing reads addon.xml and an installed add-on reads
    strings.po, so the English is one text. The other languages' copies are
    synced from Weblate's files after they merge."""
    metadata = (
        ET.parse(_repo_root() / "addon.xml")
        .getroot()
        .find("extension[@point='xbmc.addon.metadata']")
    )
    english = {entry["ctx"]: entry["msgid"] for entry in source}
    for ctx, tag in (
        ("Addon Summary", "summary"),
        ("Addon Description", "description"),
    ):
        assert metadata.find("%s[@lang='en_GB']" % tag).text == english[ctx]


def _with_specifier(source):
    entry = next(e for e in source if pocheck.SPEC.search(e["msgid"]))
    return entry["ctx"], entry["msgid"]
