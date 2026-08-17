"""Adaptiveness audit: what still refuses to shrink, and where.

Run:  python ui_audit.py

Fixed widths and large minimum widths are what stop a settings page from
working on a small screen, so this lists them and checks that every table
declares a resize policy.

(This file did not parse at all until now: it had a backslash inside an
f-string expression, which is a syntax error on Python 3.10 and 3.11, so
`python ui_audit.py` died before printing a single line. The patterns are built
as plain strings first, which is legal everywhere and easier to read.)
"""

from __future__ import annotations

import pathlib
import re

FILES = ["settings_window.py", "test_panel.py", "question_editor.py",
         "widgets.py", "show_window.py", "wheel_widget.py"]

RE_FIXED = re.compile(r"setFixedWidth\((\d+)\)")
RE_MINW = re.compile(r"setMinimumWidth\((\d+)\)")
RE_ZERO_MARGIN = re.compile(r"setContentsMargins\(0, 0, 0, 0\)")
RE_TABLE = re.compile(r"QTableWidget\(\d")
RE_RESIZE_MODE = re.compile(r"setSectionResizeMode\(")
RE_SCROLL = re.compile(r"QScrollArea\(")


def main() -> int:
    fixed, tables, scrolls, margins, minw = [], [], [], [], []

    for name in FILES:
        path = pathlib.Path(__file__).parent / name
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        for n, line in enumerate(text.splitlines(), 1):
            s = line.strip()
            m = RE_FIXED.search(s)
            if m and int(m.group(1)) > 100:
                fixed.append(f"{name}:{n}  {s[:66]}")
            m = RE_MINW.search(s)
            if m and int(m.group(1)) >= 200:
                minw.append(f"{name}:{n}  {s[:66]}")
            if RE_ZERO_MARGIN.search(s):
                margins.append(f"{name}:{n}")
        n_tables = len(RE_TABLE.findall(text))
        n_modes = len(RE_RESIZE_MODE.findall(text))
        if n_tables:
            tables.append(f"{name}: {n_tables} table(s), "
                          f"{n_modes} resize-mode call(s)")
        scrolls.append(f"{name}: {len(RE_SCROLL.findall(text))} scroll area(s)")

    def block(title, rows, empty="none"):
        print(f"\n=== {title} ===")
        print("\n".join("  " + r for r in rows) if rows else f"  {empty}")

    block("WIDGETS THAT STILL CANNOT SHRINK (fixed width > 100)", fixed)
    block("LARGE MINIMUM WIDTHS (>= 200)", minw)
    block("TABLE RESIZE POLICY", tables)
    block("SCROLL AREAS PER MODULE", scrolls)
    print(f"\n=== ZERO-MARGIN LAYOUTS: {len(margins)} "
          f"(fine for nested holders) ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
