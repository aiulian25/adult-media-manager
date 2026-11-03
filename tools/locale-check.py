#!/usr/bin/env python3
"""Regression guard: every product string the UI asks for exists, in every language (F26).

    python3 tools/locale-check.py

The six dictionaries always had the same keys, which hid the real gaps: the
manual editor's labels were hard-coded English next to unused translations, a
key the code asked for (`error.browse_failed`) existed nowhere, so `t()`
returned the key itself, and a translation could name a placeholder English
never fills. This checks the dictionaries against each other and against what
the page and scripts actually use.
"""

import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
STATIC = REPOSITORY / "app" / "static"
LOCALES = ("en", "de", "es", "fr", "ja", "pt")
REFERENCE = "en"
PLACEHOLDER = re.compile(r"\{(\w+)\}")
LITERAL_KEY = re.compile(r"""\bt\(\s*['"]([a-z0-9_]+\.[a-z0-9_.]+)['"]""")
MARKUP_KEY = re.compile(r'data-i18n="([^"]+)"')
# Families built at runtime from a value, e.g. t('embed.stage_' + stage).
DYNAMIC_FAMILY = re.compile(r"""\bt\(\s*['"]([a-z0-9_]+\.[a-z0-9_]+_)['"]\s*\+""")
# Dialogs whose every visible word must come from the dictionaries.
FULLY_TRANSLATED = ("manual-edit-modal",)
WORD = re.compile(r"[^\W\d_]{2}")
VOID_TAGS = {"br", "img", "input", "meta", "link", "hr", "source", "col", "area", "base", "embed", "param", "track", "wbr"}


class UntranslatedText(HTMLParser):
    """Visible words and placeholders inside FULLY_TRANSLATED that no data-i18n covers."""

    def __init__(self):
        super().__init__()
        self.stack = []
        self.found = []

    def inside(self):
        return any(attributes.get("id") in FULLY_TRANSLATED for _, attributes in self.stack)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        placeholder = attributes.get("placeholder")
        translated_placeholder = attributes.get("data-i18n-attr") == "placeholder"
        if placeholder and not translated_placeholder and (self.inside() or attributes.get("id") in FULLY_TRANSLATED):
            self.found.append(f"line {self.getpos()[0]}: placeholder {placeholder!r}")
        if tag not in VOID_TAGS:
            self.stack.append((tag, attributes))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                return

    def handle_data(self, data):
        text = data.strip()
        if not text or not WORD.search(text) or not self.stack or not self.inside():
            return
        tag, attributes = self.stack[-1]
        if "data-i18n" not in attributes:
            self.found.append(f"line {self.getpos()[0]}: <{tag}> {text[:60]!r}")


def main():
    dictionaries = {name: json.loads((STATIC / "locales" / f"{name}.json").read_text(encoding="utf-8"))
                    for name in LOCALES}
    reference = dictionaries[REFERENCE]
    problems = []

    for name, dictionary in dictionaries.items():
        missing = sorted(set(reference) - set(dictionary))
        extra = sorted(set(dictionary) - set(reference))
        if missing or extra:
            problems.append(f"{name}.json: missing {missing[:5]} extra {extra[:5]}")
        for key, text in dictionary.items():
            if not str(text).strip():
                problems.append(f"{name}.json: {key} is empty")
            unknown = set(PLACEHOLDER.findall(str(text))) - set(PLACEHOLDER.findall(str(reference.get(key, ""))))
            if unknown:
                problems.append(f"{name}.json: {key} uses {sorted(unknown)}, which English never fills")

    sources = sorted((STATIC / "js").glob("*.js")) + [STATIC / "index.html"]
    for source in sources:
        text = source.read_text(encoding="utf-8")
        families = set(DYNAMIC_FAMILY.findall(text))
        for key in sorted((set(LITERAL_KEY.findall(text)) | set(MARKUP_KEY.findall(text))) - families):
            if key not in reference:
                problems.append(f"{source.name} asks for {key}, which no dictionary has")
        for family in sorted(families):
            if not any(key.startswith(family) for key in reference):
                problems.append(f"{source.name} builds keys from {family}…, and no dictionary has one")

    page = UntranslatedText()
    page.feed((STATIC / "index.html").read_text(encoding="utf-8"))
    problems += [f"index.html {item} is not translated" for item in page.found]

    for problem in problems:
        print(f"  FAIL  {problem}")
    if problems:
        print(f"\nFAILED ({len(problems)})")
        sys.exit(1)
    print("OK — every string the UI asks for exists in all six languages.")


if __name__ == "__main__":
    main()
