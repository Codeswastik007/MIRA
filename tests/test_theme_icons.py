"""Item 18: custom CSS must never override Streamlit's icon font, or icons
render as their ligature names ("_arrow_right", "uploadUpload")."""

import re

from ui import theme

ICON = '[data-testid="stIconMaterial"]'


def _rules(css):
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    return [(sel.strip(), body) for sel, body in
            re.findall(r"([^{}]+)\{([^{}]*)\}", css)]


def test_icon_font_is_restored_with_important():
    rules = _rules(theme._css())
    icon_rules = [b for s, b in rules if s.startswith(ICON)]
    assert icon_rules, "no rule targets Streamlit's icon element"
    assert re.search(r'font-family:\s*"Material Symbols Rounded"\s*'
                     r'!important', icon_rules[0])


def test_broad_font_rules_exclude_icons():
    """Any rule that sets font-family on a selector broad enough to reach an
    icon span (span, *, [class*="st-"], button span, ...) must exclude it."""
    broad = re.compile(r'(^|[\s,>])(span|\*|\[class\*="st-"\])($|[\s,:.\[])')
    for sel, body in _rules(theme._css()):
        if "font-family" not in body or sel.startswith(ICON):
            continue
        for part in sel.split(","):
            part = part.strip()
            if broad.search(part):
                assert f":not({ICON})" in part, \
                    f"'{part}' sets font-family and can reach icon spans"


def test_icon_rule_comes_after_the_broad_rule():
    css = theme._css()
    assert css.index("span:not(") < css.index(f"{ICON}, {ICON} *")
