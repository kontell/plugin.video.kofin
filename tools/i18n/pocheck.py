"""Checks on the locale files Weblate writes.

Stands in for `msgfmt -c` where gettext is not installed, and adds the checks a
Python add-on needs that msgfmt does not do:

  * every %s/%d specifier survives translation, in the same order -- kofin
    formats with a plain % tuple and has no positional (%1$s) form anywhere, so
    a reordered pair swaps the arguments silently;
  * Kodi bbcode tags survive ([B]%s[/B] in #30015).

Kodi shows a translation only while its msgid is the English file's msgid for
the same id, whatever its fuzzy flag says, so those are the entries checked. A
string that is missing, empty or translated from older English is shown in
English and fails nothing.

A help string that quotes another string's label (QUOTES_VERBATIM) is reported
as a warning: the pair is a translator's to keep together, and a mismatch is
fixed on Weblate, not by holding back every other language.

    python3 tools/i18n/pocheck.py            # every locale
    python3 tools/i18n/pocheck.py de_de      # one locale
"""

import re
import sys

from po_lib import EN, locale_path, locales, parse_entries

QUOTED = re.compile(r'^(?:msgctxt |msgid |msgstr |)"(.*)"\s*$')
ESC_OK = set('"\\nt')
SPEC = re.compile(r"%[sd]")
BBCODE = re.compile(r"\[/?[A-Za-z][^\]]*\]")

# Help strings that quote another string's label, so the user can match what
# the help says against what is on screen.
QUOTES_VERBATIM = {
    "#30794": ["#30618"],  # account caveat -> the default-tracks setting label
    "#30080": ["#30817"],  # shortlist help -> the "All" row of its own dialog
    "#30826": ["#30052"],  # discovery help -> the field it fills in
}


def check_lines(path, errs):
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        errs.append("not valid UTF-8: %s" % exc)
        return None
    for n, line in enumerate(text.splitlines(), 1):
        if not (line.startswith(("msgctxt ", "msgid ", "msgstr ", '"'))):
            continue
        m = QUOTED.match(line)
        if not m:
            errs.append("line %d: malformed quoted string" % n)
            continue
        body = m.group(1)
        i = 0
        while i < len(body):
            c = body[i]
            if c == "\\":
                if i + 1 >= len(body):
                    errs.append("line %d: trailing backslash" % n)
                    break
                if body[i + 1] not in ESC_OK:
                    errs.append("line %d: illegal escape \\%s" % (n, body[i + 1]))
                i += 2
                continue
            if c == '"':
                errs.append("line %d: unescaped quote" % n)
            i += 1
    return text


def shown(entries, source):
    """ctx -> msgstr for the entries Kodi would show instead of the English."""
    english = {entry["ctx"]: entry["msgid"] for entry in source}
    return {
        entry["ctx"]: entry["msgstr"]
        for entry in entries
        if entry["msgstr"] and english.get(entry["ctx"]) == entry["msgid"]
    }


def check_entries(entries, source, errs, warnings=None):
    translated = shown(entries, source)
    for entry in source:
        ctx = entry["ctx"]
        if ctx not in translated:
            continue
        got = translated[ctx]
        want_spec = SPEC.findall(entry["msgid"])
        got_spec = SPEC.findall(got)
        if want_spec != got_spec:
            errs.append(
                "%s: format specifiers %s became %s"
                % (ctx, want_spec or "[]", got_spec or "[]")
            )
        want_tags = sorted(BBCODE.findall(entry["msgid"]))
        got_tags = sorted(BBCODE.findall(got))
        if want_tags != got_tags:
            errs.append("%s: bbcode %s became %s" % (ctx, want_tags, got_tags))
    if warnings is None:
        return
    for quoting, quoted_ids in QUOTES_VERBATIM.items():
        help_text = translated.get(quoting)
        if not help_text:
            continue
        for quoted in quoted_ids:
            label = translated.get(quoted)
            if label and ('"%s"' % label) not in help_text:
                warnings.append(
                    "%s does not quote %s (%r), the label it names"
                    % (quoting, quoted, label)
                )


def main(argv):
    source = parse_entries(EN)
    known = locales()
    unknown = [a for a in argv if a not in known]
    if unknown:
        raise SystemExit("unknown locale(s): %s" % ", ".join(unknown))
    failed = 0
    for locale in argv or known:
        path = locale_path(locale)
        errs = []
        warnings = []
        if check_lines(path, errs) is not None:
            check_entries(parse_entries(path), source, errs, warnings)
        if errs:
            failed += 1
            print("FAIL %s (%d issue(s))" % (locale, len(errs)))
            for line in errs[:20]:
                print("    %s" % line)
            if len(errs) > 20:
                print("    ... and %d more" % (len(errs) - 20))
        else:
            print("OK %s" % locale)
        for line in warnings:
            print("    warning: %s" % line)
    if failed:
        raise SystemExit("%d locale(s) failed" % failed)
    print("ALL GOOD (%d locale(s))" % len(argv or known))


if __name__ == "__main__":
    main(sys.argv[1:])
