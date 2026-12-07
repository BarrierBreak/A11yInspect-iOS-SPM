#!/usr/bin/env python3
"""
Builds the source-element index the framework uses to put a line number on every
finding WITHOUT the host app tagging its controls.

The problem this solves: nothing at runtime links a live view back to the code that
declared it. The framework's original answer was `.srcLine()` — one call on every
control, recording its own `#line`. That works, but it is far too much ceremony to ask
of a host app, and it silently rots (add a line above a control and the tag is wrong).

So the link is rebuilt from the other side. This walks the app's Swift sources and
writes, for each type, every UI element declared inside it:

    {"line": 42, "kind": "UIButton", "label": "Archive", "ordinal": 0}

At scan time the framework knows which screen class it is scanning, walks its live view
hierarchy, and matches each element back to one of these declarations — by the literal
name where the source has one, and by kind-and-order where it does not. See
A11ySourceIndex.swift.

Elements are indexed per TYPE, not per file, and a control built by a shared helper
class is therefore NOT attributed to that helper's internals — the helper's own
`UIButton(...)` lines belong to the helper, while the screen gets the line where it
writes `private let row = FailDisclosureRow(...)`. That is the line someone would
actually edit, which is the whole point of printing one.

Usage:
    a11y_source_indexer.py <directory-or-file> [...]        # writes JSON to stdout

Typically wired as a Run Script build phase, before Sources:

    python3 "$SRCROOT/../Scripts/a11y_source_indexer.py" "$SRCROOT/MyApp" \
        > "$SRCROOT/MyApp/a11y_source_index.json"

(and the target needs ENABLE_USER_SCRIPT_SANDBOXING = NO to write into $SRCROOT).
"""

import json
import os
import re
import sys

INDEX_VERSION = 1

# Element constructors worth indexing. UIKit and SwiftUI both, since a host app may
# contain either or both. The value is the "kind" recorded in the index; the framework
# normalises it against the live element's runtime class, so it does not have to match
# exactly — "Toggle" and "UISwitch" both resolve to the same family there.
ELEMENT_TYPES = [
    # UIKit controls
    "UIButton", "UISwitch", "UISlider", "UIStepper", "UISegmentedControl",
    "UITextField", "UITextView", "UISearchBar", "UIDatePicker", "UIColorWell",
    "UIPickerView", "UIPageControl", "UIProgressView", "UIActivityIndicatorView",
    "UILabel", "UIImageView", "UITableView", "UICollectionView", "UIScrollView",
    "UIBarButtonItem", "UIStackView",
    # SwiftUI controls
    "Button", "Toggle", "Slider", "Stepper", "Picker", "DatePicker", "ColorPicker",
    "TextField", "SecureField", "TextEditor", "Link", "NavigationLink", "Menu",
    "ShareLink", "ProgressView", "Text", "Image", "Label",
]

# A custom control is anything whose name ends in one of these and is instantiated like a
# type. This is what catches an app's own `FailDisclosureRow(...)`, `PrimaryButton(...)`,
# `RatingControl(...)` — the components a real app is mostly built from.
#
# Deliberately excludes "View": every container an app declares ends in it, and a
# container that happens to be an accessibility element would then consume the ordinal of
# a real control declared near it.
CUSTOM_SUFFIXES = (
    "Row", "Control", "Button", "Field", "Toggle", "Picker", "Card", "Cell", "Chip",
    "Bar", "Item", "Well", "Switch", "Slider", "Stepper", "Indicator", "Label",
    "Link", "Box", "Tile", "Badge", "Panel",
)

# Types that a suffix rule would otherwise sweep in, and must not: none of these is a
# view, so indexing one hands a real control the line of an image or a colour set
# somewhere in a setup method. `UIImage(systemName:)` inside `setImage(...)` is the case
# that bit — it matched the "Image" suffix and gave two buttons the wrong line each.
#
# SwiftUI's own `Image` and `Text` are NOT here: those genuinely are views, and are
# listed in ELEMENT_TYPES above. It is the UIKit `UIImage` that is not.
NON_VIEW_TYPES = {
    "UIImage", "UIColor", "UIFont", "UIAction", "UIMenu", "UIBarButtonItemGroup",
    "NSAttributedString", "NSMutableAttributedString", "UIImageSymbolConfiguration",
    "UIButtonConfiguration", "UIListContentConfiguration", "UIBackgroundConfiguration",
}

# `Type(` — a constructor call. Requires an uppercase initial so `print(`, `min(` and
# every other lowercase function call are excluded.
CONSTRUCTOR_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*)\s*\(")

# `class Foo`, `struct Foo`, `extension Foo` — where a type's elements start.
TYPE_DECL_RE = re.compile(
    r"^\s*(?:public\s+|internal\s+|private\s+|fileprivate\s+|final\s+|open\s+)*"
    r"(class|struct|extension|enum)\s+([A-Za-z_][A-Za-z0-9_]*)"
)

# A double-quoted literal, ignoring escaped quotes.
STRING_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')

# `private let submitButton = UIButton(...)` — the property a control is stored in. UIKit
# apps almost never name a control where they build it; they build it bare and title it
# later in a setup method, so the property name is the thread connecting the two.
PROPERTY_DECL_RE = re.compile(
    r"^\s*(?:@\w+\s+)*(?:public\s+|internal\s+|private\s+|fileprivate\s+|final\s+|static\s+|lazy\s+|weak\s+)*"
    r"(?:let|var)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?::[^=]+)?=\s*"
)

# `submitButton.setTitle("Submit", for: .normal)`, `titleLabel.text = "Total"`,
# `saveButton.accessibilityLabel = "Save draft"` — a name given to a named property.
NAMED_ASSIGNMENT_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*"
    r"(?:setTitle|accessibilityLabel|text|title|placeholder|setImage)"
    r"\s*(?:\(\s*|=\s*)"
    r'"((?:[^"\\]|\\.)*)"'
)

# Where a label is written when it is not the constructor's first argument.
LABEL_HINT_RE = re.compile(
    r"""(?:accessibilityLabel\s*[=:]\s*|\.accessibilityLabel\(\s*|
         setTitle\(\s*|title\s*:\s*|text\s*:\s*|placeholder\s*:\s*|
         \.setTitle\(\s*)["']""",
    re.VERBOSE,
)


def strip_comments(line):
    """Removes a trailing `//` comment, without cutting one inside a string literal."""
    out = []
    in_string = False
    escaped = False
    i = 0
    while i < len(line):
        ch = line[i]
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == '"':
            in_string = not in_string
        elif not in_string and ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
            break
        out.append(ch)
        i += 1
    return "".join(out)


def literal_label(lines, index):
    """
    The name a person would see on this control, read from the source.

    Looked for on the declaration line first, then on the few lines after it — a UIKit
    control is routinely built on one line and titled on the next, and a SwiftUI control
    carries its label as the first argument. Only the first literal is taken: a later one
    is as likely to be a hint, an image name or a format string.
    """
    for offset in range(0, 4):
        i = index + offset
        if i >= len(lines):
            break
        line = strip_comments(lines[i])
        # A hinted label (setTitle:, accessibilityLabel =, title:) is the most reliable,
        # so it wins over a bare first argument even when it appears further down.
        hint = LABEL_HINT_RE.search(line)
        if hint:
            match = STRING_RE.search(line, hint.end() - 1)
            if match:
                return match.group(1)
        if offset == 0:
            # `Button("Save")`, `Text("Total")` — the first argument of the constructor
            # on the declaration line itself.
            match = STRING_RE.search(line)
            if match:
                return match.group(1)
        # Stop at the next statement so a following, unrelated control's title is not
        # attributed to this one.
        if offset > 0 and CONSTRUCTOR_RE.search(line):
            break
    return ""


def is_indexable(type_name):
    if type_name in NON_VIEW_TYPES:
        return False
    if type_name in ELEMENT_TYPES:
        return True
    return type_name.endswith(CUSTOM_SUFFIXES)


def brace_delta(line):
    """Net brace depth change on this line, ignoring braces inside string literals."""
    depth = 0
    in_string = False
    escaped = False
    for ch in line:
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == '"':
            in_string = not in_string
        elif not in_string:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
    return depth


def index_file(path):
    """Every type declared in one file, with the elements declared inside each."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.read().split("\n")
    except (OSError, UnicodeDecodeError):
        return []

    basename = os.path.basename(path)
    results = {}
    # Stack of (type_name, brace_depth_at_declaration) so a nested helper type's elements
    # are attributed to the helper, not to the screen that encloses it.
    type_stack = []
    depth = 0
    # First declaration line of each type in this file, and the literals written in it.
    decl_lines = {}
    names_by_type = {}

    for number, raw in enumerate(lines, start=1):
        line = strip_comments(raw)

        # Close any type whose body has ended before reading this line's own elements.
        while type_stack and depth <= type_stack[-1][1]:
            type_stack.pop()

        decl = TYPE_DECL_RE.match(line)
        if decl:
            type_stack.append((decl.group(2), depth))
            decl_lines.setdefault(decl.group(2), number)
            depth += brace_delta(line)
            continue

        if type_stack:
            current = type_stack[-1][0]
            names_by_type.setdefault(current, []).extend(literal_names(line, number))
            property_decl = PROPERTY_DECL_RE.match(line)
            property_name = property_decl.group(1) if property_decl else None
            seen_on_line = set()
            for match in CONSTRUCTOR_RE.finditer(line):
                name = match.group(1)
                if name in seen_on_line or not is_indexable(name):
                    continue
                seen_on_line.add(name)
                entry = results.setdefault(current, {
                    "type": current, "file": basename,
                    "line": decl_lines.get(current, 0), "elements": [],
                })
                entry["elements"].append({
                    "line": number,
                    "kind": name,
                    "label": literal_label(lines, number - 1),
                    # Only the FIRST constructor on the line owns the property: in
                    # `let row = Row(icon: UIImageView())` the image view is an argument,
                    # not the thing `row` names.
                    "_property": property_name if len(seen_on_line) == 1 else None,
                })

        depth += brace_delta(line)

    # A control built bare and titled later — the norm in UIKit — has no literal on its
    # declaration line. Its name is wherever the code sets it, reached through the
    # property it is stored in: `private let submitButton = UIButton(...)` up here,
    # `submitButton.setTitle("Submit", …)` down in a setup method. Collect those names
    # once for the whole file and fill in every declaration that still has none.
    names_by_property = {}
    for raw in lines:
        for match in NAMED_ASSIGNMENT_RE.finditer(strip_comments(raw)):
            prop, value = match.group(1), match.group(2)
            # First assignment wins: a later one is usually a state update
            # ("Saved…", "Try again") rather than the control's resting name.
            if value and prop not in names_by_property:
                names_by_property[prop] = value

    for entry in results.values():
        for element in entry["elements"]:
            prop = element.pop("_property", None)
            if not element["label"] and prop:
                element["label"] = names_by_property.get(prop, "")
            # The stored property a control lives in — lets the framework name the exact
            # declaration of a view it finds inside a cell, where position cannot.
            if prop:
                element["property"] = prop

    # Ordinal is position among same-kind declarations inside the type — the fallback
    # identity the framework uses when a control has no literal name to match on.
    for entry in results.values():
        counters = {}
        for element in entry["elements"]:
            kind = element["kind"]
            element["ordinal"] = counters.get(kind, 0)
            counters[kind] = element["ordinal"] + 1
        # Every literal written in the type, with its line. Not declarations: the framework
        # uses them only to print a line for a finding the declarations cannot place — a
        # label built by a helper (`makeLabel("Welcome")`) or named by a modifier
        # (`.accessibilityLabel("Rating")`).
        entry["names"] = names_by_type.get(entry["type"], [])

    return list(results.values())


def literal_names(line, number):
    """
    The plain string literals on one line, each once. A literal with a backslash (an
    escape or `\\(interpolation)`) can never equal a name read at runtime, so it is left
    out, and so is every line of a triple-quoted block, which STRING_RE cannot read.
    """
    if '"""' in line:
        return []
    seen = set()
    names = []
    for match in STRING_RE.finditer(line):
        text = match.group(1)
        if not text or "\\" in text or text in seen:
            continue
        seen.add(text)
        names.append({"line": number, "text": text})
    return names


def collect_swift_files(paths):
    found = []
    for path in paths:
        if os.path.isfile(path) and path.endswith(".swift"):
            found.append(path)
            continue
        for root, dirs, files in os.walk(path):
            # Build output and dependencies are not the app's own source.
            dirs[:] = [d for d in dirs if d not in
                       (".build", "build", "DerivedData", "Pods", "Carthage", ".git")
                       and not d.endswith((".xcframework", ".framework", ".xcodeproj", ".xcworkspace"))]
            for name in sorted(files):
                if name.endswith(".swift"):
                    found.append(os.path.join(root, name))
    return found


def main():
    paths = sys.argv[1:]
    if not paths:
        print("Usage: a11y_source_indexer.py <directory-or-file> [...]", file=sys.stderr)
        return 2

    types = []
    for path in collect_swift_files(paths):
        types.extend(index_file(path))

    # A type declared across several files (a class plus its extensions) merges into one
    # entry, with its elements in line order per file — the framework looks a screen up by
    # class name and expects one list back.
    merged = {}
    for entry in types:
        existing = merged.get(entry["type"])
        if existing is None:
            merged[entry["type"]] = entry
        else:
            existing["elements"].extend(entry["elements"])
            # Names print with the entry's file, so only the same file's can join.
            if existing["file"] == entry["file"]:
                existing["names"].extend(entry["names"])

    output = {
        "version": INDEX_VERSION,
        "types": sorted(merged.values(), key=lambda e: e["type"]),
    }
    print(json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
