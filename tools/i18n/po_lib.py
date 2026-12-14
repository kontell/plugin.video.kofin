"""Reading Kodi strings.po files for the translation checks.

resources/language/resource.language.en_gb/strings.po is the English source;
every other locale file is Weblate's.
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]  # <repo>/tools/i18n/po_lib.py -> <repo>
LANG_DIR = REPO / "resources/language"
EN = LANG_DIR / "resource.language.en_gb/strings.po"

_quoted = re.compile(r'"((?:[^"\\]|\\.)*)"')


def po_unescape(s: str) -> str:
    return s.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")


def locales():
    """Every locale with a strings.po, English excluded."""
    return sorted(
        path.parent.name[len("resource.language.") :]
        for path in LANG_DIR.glob("resource.language.*/strings.po")
        if path != EN
    )


def locale_path(locale: str) -> Path:
    return LANG_DIR / ("resource.language.%s/strings.po" % locale)


def parse_entries(path: Path = EN):
    """Parse a Kodi strings.po. Return a list of {ctx, msgid, msgstr}.

    The PO header (the msgid "" block, which carries no msgctxt) is skipped, and
    so are comment lines, which covers obsolete (#~) and previous (#|) entries.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    entries = []
    ctx = None
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if line.startswith("msgctxt"):
            ctx = po_unescape(_quoted.search(line).group(1))
            i += 1
        elif line.startswith("msgid"):
            msgid = po_unescape(_quoted.search(line).group(1))
            i += 1
            while i < n and lines[i].startswith('"'):
                msgid += po_unescape(_quoted.search(lines[i]).group(1))
                i += 1
            pending = ctx
            ctx = None
            msgstr = ""
            if i < n and lines[i].startswith("msgstr"):
                msgstr = po_unescape(_quoted.search(lines[i]).group(1))
                i += 1
                while i < n and lines[i].startswith('"'):
                    msgstr += po_unescape(_quoted.search(lines[i]).group(1))
                    i += 1
            if pending is not None:  # header msgid "" has no msgctxt -> skipped
                entries.append({"ctx": pending, "msgid": msgid, "msgstr": msgstr})
        else:
            i += 1
    return entries
