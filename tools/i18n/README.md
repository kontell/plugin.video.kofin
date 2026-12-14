# Translations

`resources/language/resource.language.en_gb/strings.po` is the English source, and the only language file edited in this repository.
Every other locale is translated on [Kodi's Weblate](https://kodi.weblate.cloud/), which sends its changes back as pull requests.
The 26 locales it started from were machine translations, and a native speaker has yet to review most of them.

Kodi shows a translation only while its `msgid` matches the English for the same id; otherwise it shows the English.
So an added or reworded English string needs nothing in the other files: Weblate offers it to translators and the add-on shows English until they have.

## Checks

```bash
python3 tools/i18n/pocheck.py            # every locale
python3 tools/i18n/pocheck.py de_de      # one locale
```

`pocheck.py` fails a file that is not well-formed PO, and a translation Kodi would show whose `%s`/`%d` specifiers (in order) or bbcode tags differ from the English.
It warns, without failing, when a help string no longer quotes the label it names (`QUOTES_VERBATIM`); fix those on Weblate.
`tests/unit/test_translations.py` runs it, so a Weblate pull request that breaks a placeholder fails CI.

Where gettext is installed, the authoritative syntax check is:

```bash
for f in resources/language/resource.language.*/strings.po; do
  msgfmt -c -o /dev/null "$f"; done
```

## Notes for translators

A `#.` comment above an entry in the English file is PO's note to translators.
Write one for anything a translator needs to know: a label another string quotes, a word with two senses.
A `#` comment is a note for developers and stays in the English file.

## addon.xml

The add-on's summary and description are in `addon.xml` for the repository listing, and in `strings.po` (`Addon Summary`, `Addon Description`) for an installed add-on.
The English copies must match, which the tests check.
After a Weblate pull request merges, copy the translated ones into `addon.xml` with Kodi's [sync tool](https://github.com/xbmc/sync_addon_metadata_translations):

```bash
pip install git+https://github.com/xbmc/sync_addon_metadata_translations.git
sync-addon-metadata-translations --po-to-xml
```
