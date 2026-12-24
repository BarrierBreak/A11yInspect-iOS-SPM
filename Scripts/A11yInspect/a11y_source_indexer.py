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

import bisect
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


# MARK: tab controls

# A modifier that cannot give an SF Symbol a name. Anything else, such as an app's own
# modifier, might, so an item using it is not called unnamed.
NAMELESS_MODIFIERS = (
    r"(?:\s*\.\s*(?:tag|resizable|scaledToFit|scaledToFill|font|bold|fontWeight|imageScale|"
    r"foregroundStyle|foregroundColor|tint|renderingMode|symbolRenderingMode|symbolVariant|"
    r"frame|padding|opacity|accessibilityHint|accessibilityValue|accessibilityIdentifier|"
    r"accessibilityHidden|badge)\s*(?:\((?:[^(){}]|\([^()]*\))*\))?)*"
)
SYMBOL_IMAGE = r"Image\s*\(\s*systemName\s*:[^(){}]*\)"
UNNAMED_SYMBOL_RE = re.compile(
    r"\s*(?:" + SYMBOL_IMAGE
    + r'|(?:Label|Tab)\s*\(\s*"\s*"\s*,\s*systemImage\s*:[^(){}]*\)'
    + r'|Label\s*\{\s*Text\s*\(\s*"\s*"\s*\)\s*\}\s*icon\s*:\s*\{\s*' + SYMBOL_IMAGE + r"\s*\}"
    + r")" + NAMELESS_MODIFIERS + r"\s*"
)
DRAWS_IMAGE_RE = re.compile(r"\bImage\s*\(|\b(?:systemImage|image|icon)\s*:")
CLOSURE_HEADER_RE = re.compile(r"\s*(?:\[[^\]]*\]\s*)?(?:\([^()]*\)|[A-Za-z_][A-Za-z0-9_, ]*)\s+in\b")
MEMBER_RE = re.compile(
    r"\s*(?:@[A-Za-z]+(?:\([^()]*\))?\s*|(?:public|internal|private|fileprivate|final|open|static|lazy|"
    r"override|mutating|nonisolated)\s+)*(?:var|let|func|init|struct|class|enum|extension|actor)\b"
)
# A UIKit segment that is nothing but an SF Symbol: `UIImage(systemName: "map")!`, or a call
# of a helper that does only that: `symbol("map")`.
SYMBOL_CONFIGURATION = r'(?:,\s*withConfiguration\s*:(?:[^(){}"]|\([^(){}"]*\))*)?\)\s*!?\s*'
SYMBOL_SEGMENT_RE = re.compile(r'\s*UIImage\s*\(\s*systemName\s*:\s*"[^" ]+"\s*' + SYMBOL_CONFIGURATION)
HELPER_SEGMENT_RE = re.compile(
    r'\s*(?:self\s*\.\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*(?:[A-Za-z_][A-Za-z0-9_]*\s*:\s*)?"[^" ]+"\s*\)\s*'
)
HELPER_BODY_RE = re.compile(
    r"\s*(?:return\s+)?UIImage\s*\(\s*systemName\s*:\s*([A-Za-z_][A-Za-z0-9_]*)\s*" + SYMBOL_CONFIGURATION
)
HELPER_PARAMETER_RE = re.compile(r"\s*(?:[A-Za-z_][A-Za-z0-9_]*\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*:\s*String\s*")
FUNCTION_RE = re.compile(r"\bfunc\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")
FUNCTION_RESULT_RE = re.compile(r"\s*(?:->[^{}()=;]*)?\{")
LOCAL_RE = re.compile(r"\s*(?:let|var)\b")
EMPTY_SEGMENTS_RE = re.compile(r"\bUISegmentedControl\s*(\()\s*\)")
CALLED_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\Z")
MAKES_SEGMENTS_RE = re.compile(r"\bUISegmentedControl\s*\(\s*items\s*:\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)")
WORD_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\b(?!\s*:)")
# Code that may name or change a segment once it is made: all but reading an image's label.
CHANGES_SEGMENT_RE = re.compile(
    r"\b(?:subviews|accessibilityElements?|setImage|setAction|insertSegment\b(?!\s*\(\s*withTitle\b)|removeSegment|removeAllSegments)\b"
    r"|\bimageForSegment\b(?!\s*\([^()]*\)\s*[?!]?\s*\.\s*accessibilityLabel\b(?!\s*=(?!=)))"
)
UIKIT_TABS_RE = re.compile(r"\b(?:UISegmentedControl|UITabBar)\b")
VIEW_CALL_RE = re.compile(r"\s*(?:AnyView|Text|Image|Label|Button)\s*\(")
TAB_CALL_RE = re.compile(r"\s*Tab\s*[({]")
FOR_EACH_RE = re.compile(r"\s*ForEach\b")
CONDITION_RE = re.compile(r"\s*(?:if|else|switch|guard)\b")
SYMBOL_NAME_RE = re.compile(r'\bsystem(?:Name|Image)\s*:\s*"')
TEXT_RE = re.compile(r"\s*Text\s*\(\s*")
MODIFIER_NAME_RE = re.compile(r"\.\s*([A-Za-z_][A-Za-z0-9_]*)")
# What a `Tab(...)` can be followed by without being given a name.
NAMELESS_TAB_MODIFIERS = {
    "tag", "badge", "hidden", "disabled", "customizationID", "customizationBehavior", "defaultVisibility", "tabPlacement",
    "accessibilityIdentifier", "accessibilityHint", "accessibilityValue",
}
CAPITALIZED_CALL_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*)\s*\(")
REPRESENTABLE_RE = re.compile(
    r"\b(?:struct|class)\s+([A-Za-z_][A-Za-z0-9_]*)[^{}:]*:[^{}]*\bUIView(?:Controller)?Representable\b")
WRAPPER_RE = re.compile(r"\s*(?:ForEach|if|else|switch|Group|Section)\b")
EMPTY_LABEL_RE = re.compile(r'\s*(?:"\s*"|Text\s*\(\s*"\s*"\s*\))\s*')
LABEL_MODIFIER_RE = re.compile(r"\.\s*accessibilityLabel\s*\(")
TAG_RE = re.compile(r"\.\s*tag\s*\(")
TAB_ITEM_RE = re.compile(r"\.\s*tabItem\s*\{")


class TabControlReader:
    """
    The tab controls written in one file: each segmented Picker, TabView or custom strip, with
    its items in order and the literals that may be its identifier. A control is recognized by
    its items (`.tag(...)`, `.tabItem {...}`, `Tab(...)`, or an array of views), because an app
    often builds it with a helper of its own, `segmented(...) { ... }`. In a file that uses
    UISegmentedControl or UITabBar, an array given to a call is also read, as "segments".
    """

    def __init__(self, lines, representables=frozenset()):
        # The app's types that wrap a UIKit view, whose items are not written where they are used.
        self.representables = representables
        # The file with comments blanked and every character of a string but its quotes and
        # spaces replaced by "x", so brackets match and a blank title still looks blank.
        self.text = []
        self.line_of = []
        self.functions = None
        self.changes_segments = None
        self.literals = []  # (position of the closing quote, text)
        self.literal_at = {}  # position of the opening quote: text
        self.parts_of = {}
        self.closing = {}
        self.opening = {}
        self.parent = {}
        self._mask(lines)
        self._match()

    def _mask(self, lines):
        in_block_comment = False
        in_multiline = False
        for number, raw in enumerate(lines, start=1):
            start = len(self.text)
            in_string = False
            escaped = False
            literal = []
            has_triple = '"""' in raw
            i = 0
            while i < len(raw):
                ch = raw[i]
                two = raw[i:i + 2]
                out = ch
                if in_multiline or has_triple:
                    out = " "
                elif in_block_comment:
                    out = " "
                    if two == "*/":
                        in_block_comment = False
                        self.text.append(" ")
                        i += 1
                elif in_string:
                    if escaped:
                        escaped = False
                        literal.append(ch)
                        out = "x"
                    elif ch == '"':
                        in_string = False
                        value = "".join(literal)
                        if value and "\\" not in value:
                            self.literals.append((len(self.text), value))
                            self.literal_at[opening] = value
                    else:
                        escaped = ch == "\\"
                        literal.append(ch)
                        out = " " if ch == " " else "x"
                elif ch == '"':
                    in_string = True
                    opening = len(self.text)
                    literal = []
                elif two == "//":
                    break
                elif two == "/*":
                    in_block_comment = True
                    out = " "
                self.text.append(out)
                i += 1
            if has_triple and raw.count('"""') % 2 == 1:
                in_multiline = not in_multiline
            self.text.append("\n")
            self.line_of.extend([number] * (len(self.text) - start))

    def _match(self):
        pairs = {"(": ")", "[": "]", "{": "}"}
        stack = []
        for i, ch in enumerate(self.text):
            if ch in pairs:
                self.parent[i] = stack[-1] if stack else -1
                stack.append(i)
            elif ch in ")]}":
                if stack and pairs[self.text[stack[-1]]] == ch:
                    self.opening[i] = stack[-1]
                    self.closing[stack.pop()] = i

    def _slice(self, start, end):
        return "".join(self.text[start:end])

    def _outer(self, start, end):
        """The text with everything inside brackets blanked; the brackets stay."""
        out = []
        i = start
        while i < end:
            out.append(self.text[i])
            close = self.closing.get(i)
            if close is not None and close < end:
                out.extend(" " * (close - i - 1))
                i = close
                out.append(self.text[i])
            i += 1
        return "".join(out)

    def _trimmed(self, start, end):
        while start < end and self.text[start] in " \t\r\n":
            start += 1
        while end > start and self.text[end - 1] in " \t\r\n":
            end -= 1
        return (start, end)

    def _parts(self, open_, separators):
        """The statements of a block, or the elements of an array, as trimmed spans."""
        if open_ not in self.parts_of:
            self.parts_of[open_] = self._split(open_, separators)
        return self.parts_of[open_]

    def _split(self, open_, separators):
        end = self.closing[open_]
        start = open_ + 1
        if self.text[open_] == "{":
            header = CLOSURE_HEADER_RE.match(self._slice(start, end).split("\n")[0])
            if header:
                start += header.end()
        spans = []
        i = start
        while i < end:
            ch = self.text[i]
            if ch in separators and not (ch == "\n" and self._continues(start, i, end)):
                spans.append(self._trimmed(start, i))
                start = i + 1
            i = self.closing.get(i, i) + 1
        spans.append(self._trimmed(start, end))
        return [span for span in spans if span[0] < span[1]]

    def _continues(self, start, newline, end):
        """Whether a statement goes on after this line: a modifier follows, or it is unfinished."""
        after = newline + 1
        while after < end and self.text[after] in " \t\r\n":
            after += 1
        if after < end and self.text[after] == ".":
            return True
        before = newline - 1
        while before >= start and self.text[before] in " \t\r":
            before -= 1
        return before >= start and self.text[before] in "=,?:&|+"

    def _enclosing_statement(self, open_):
        """The block around a bracket, and the statement of that block holding it."""
        block = self.parent[open_]
        while block != -1 and self.text[block] != "{":
            block = self.parent[block]
        if block == -1 or block not in self.closing:
            return (-1, None)
        for span in self._parts(block, "\n;"):
            if span[0] <= open_ < span[1]:
                return (block, span)
        return (block, None)

    def _item(self, start, end):
        """One tagged item of a block, or None: (kind, item)."""
        outer = self._outer(start, end)
        view = (start, end)  # the one view the item shows, when it is one
        tab_item = TAB_ITEM_RE.search(outer)
        line = self.line_of[start]
        label_start = start
        if tab_item:
            kind = "tab"
            brace = start + tab_item.end() - 1
            line = self.line_of[brace]
            label_start = brace + 1
            label = self._slice(brace + 1, self.closing.get(brace, end))
            view = self._only_part(brace)
        elif TAB_CALL_RE.match(outer):
            kind = "tab"
            label = self._slice(start, end)
            view = None
            label_block = re.search(r"\blabel\s*:\s*\{", outer)
            if label_block:
                brace = start + label_block.end() - 1
                label_start = brace + 1
                label = self._slice(brace + 1, self.closing.get(brace, end))
                view = self._only_part(brace)
            elif outer.lstrip()[3:].lstrip().startswith("("):
                paren = start + outer.index("(")
                label = self._slice(start, self.closing.get(paren, end) + 1)
        elif TAG_RE.search(outer):
            kind = "picker"
            label = self._slice(start, end)
        else:
            return None
        named_outside = False
        if tab_item:
            named_outside = re.search(r"\.\s*accessibilityLabel\b", outer) is not None
        elif kind == "tab":
            named_outside = not NAMELESS_TAB_MODIFIERS.issuperset(MODIFIER_NAME_RE.findall(outer))
        symbols = list(SYMBOL_NAME_RE.finditer(label))
        text = TEXT_RE.match(label)
        return (kind, {
            "line": line,
            "image": DRAWS_IMAGE_RE.search(label) is not None,
            "symbol": self.literal_at.get(label_start + symbols[0].end() - 1, "") if len(symbols) == 1 else "",
            "isText": text is not None,
            "title": self.literal_at.get(label_start + text.end(), "") if text else "",
            "unnamedSymbol": not named_outside and UNNAMED_SYMBOL_RE.fullmatch(label) is not None,
            "emptyLabel": not named_outside and view is not None and self._has_empty_label(*view),
        })

    def _only_part(self, open_):
        parts = self._parts(open_, "\n;") if open_ in self.closing else []
        return parts[0] if len(parts) == 1 else None

    def _has_empty_label(self, start, end):
        """Whether a view's one `.accessibilityLabel` is an empty text, which wipes its name out."""
        labels = list(LABEL_MODIFIER_RE.finditer(self._outer(start, end)))
        if len(labels) != 1:
            return False
        paren = start + labels[0].end() - 1
        return EMPTY_LABEL_RE.fullmatch(self._slice(paren + 1, self.closing.get(paren, end))) is not None

    def _called(self, open_):
        """The name of what a trailing closure is given to: "Picker" for `Picker(...) {`."""
        i = open_ - 1
        while i >= 0 and self.text[i] in " \t\r\n":
            i -= 1
        if i >= 0 and self.text[i] == ")":
            i = self.opening.get(i, 0) - 1
        end = i + 1
        while i >= 0 and (self.text[i] == "_" or self.text[i].isascii() and self.text[i].isalnum()):
            i -= 1
        return self._slice(i + 1, end)

    def _opening_text(self, span):
        """The start of a statement, enough to tell what it is."""
        return self._slice(span[0], min(span[1], span[0] + 200))

    def _shows_pages_or_rows(self, open_):
        while True:
            if self._called(open_) in ("TabView", "List", "Table"):
                return True
            block, statement = self._enclosing_statement(open_)
            if statement is None or not WRAPPER_RE.match(self._opening_text(statement)):
                return False
            open_ = block

    def _is_whole_list(self, open_):
        """
        Whether a block's items are all the control's: a ForEach or a Group around them has to
        be alone in the block it is in, and a condition shows some of them only.
        """
        inner = open_
        while True:
            block, statement = self._enclosing_statement(inner)
            if statement is None:
                return True
            opening = self._opening_text(statement)
            if not WRAPPER_RE.match(opening):
                return True
            if CONDITION_RE.match(opening) or len(self._parts(block, "\n;")) != 1:
                return False
            inner = block

    def _functions(self):
        """(parameters, body) of each function in the file, by name; None for one not understood."""
        if self.functions is None:
            self.functions = {}
            text = "".join(self.text)
            for match in FUNCTION_RE.finditer(text):
                paren = match.end() - 1
                close = self.closing.get(paren)
                result = FUNCTION_RESULT_RE.match(text, close + 1) if close is not None else None
                body = self.closing.get(result.end() - 1) if result else None
                self.functions.setdefault(match.group(1), []).append(
                    (text[paren + 1:close], text[result.end():body]) if body is not None else None)
        return self.functions

    def _leaves_unnamed(self, open_):
        """
        Whether an array of images goes into a segmented control as it is, and nothing touches
        them after: `UISegmentedControl(items: [...])`, or a function that only passes them on.
        """
        if self.changes_segments is None:
            self.changes_segments = CHANGES_SEGMENT_RE.search("".join(self.text)) is not None
        close, paren = self.closing[open_], self.parent[open_]
        if self.changes_segments or not self._slice(close + 1, close + 200).lstrip().startswith((",", ")")):
            return False
        called = CALLED_RE.search(self._slice(max(0, paren - 200), paren))
        if not called:
            return False
        if called.group(1) == "UISegmentedControl":
            return True
        functions = self._functions().get(called.group(1), [])
        return bool(functions) and all(f and self._only_makes_segments(*f) for f in functions)

    @staticmethod
    def _only_makes_segments(parameters, body):
        made = MAKES_SEGMENTS_RE.findall(body)
        return (len(made) == 1 and parameters.count("[") == 1
                and re.search(r"\b" + made[0] + r"\s*:\s*\[", parameters) is not None
                and WORD_RE.findall(body).count(made[0]) == 1)

    def _bare_symbol(self, part):
        """The SF Symbol a segment shows with no label, or "" when that is not certain."""
        written = self._slice(*part)
        if not SYMBOL_SEGMENT_RE.fullmatch(written):
            helper = HELPER_SEGMENT_RE.fullmatch(written)
            functions = self._functions().get(helper.group(1), []) if helper else []
            if not functions:
                return ""
            for function in functions:
                parameter = HELPER_PARAMETER_RE.fullmatch(function[0]) if function else None
                body = HELPER_BODY_RE.fullmatch(function[1]) if function else None
                if not parameter or not body or parameter.group(1) != body.group(1):
                    return ""
        return self.literal_at.get(part[0] + written.index('"'), "")

    def groups(self):
        found = {}
        # Kept apart: one inside a Picker's ForEach must not hide the Picker.
        segments = {}
        uses_uikit_tabs = UIKIT_TABS_RE.search("".join(self.text)) is not None
        for open_ in sorted(self.closing):
            if self.text[open_] == "{":
                parts = self._parts(open_, "\n;")
                items = [item for item in (self._item(*part) for part in parts) if item]
                if not items or len({kind for kind, _ in items}) != 1:
                    continue
                kind = items[0][0]
                # The pages of a TabView and the rows of a List have tags too.
                if kind == "picker" and self._shows_pages_or_rows(open_):
                    continue
                complete = len(items) == len(parts) and self._is_whole_list(open_)
                found[open_] = (kind, [item for _, item in items] if complete else [])
            elif self.text[open_] == "[" and self._is_outer_array(open_):
                parts = self._parts(open_, ",")
                if len(parts) < 2:
                    continue
                is_list = all(VIEW_CALL_RE.match(self._opening_text(part)) for part in parts)
                if is_list or uses_uikit_tabs and self.text[self.parent[open_]] == "(":
                    bare = not is_list and self._leaves_unnamed(open_)
                    symbols = [self._bare_symbol(part) if bare else "" for part in parts]
                    (found if is_list else segments)[open_] = ("list" if is_list else "segments", [{
                        "line": self.line_of[part[0]],
                        "image": DRAWS_IMAGE_RE.search(self._slice(*part)) is not None,
                        "symbol": symbol,
                        "isText": False,
                        "title": "",
                        "unnamedSymbol": symbol != "",
                        "emptyLabel": False,
                    } for part, symbol in zip(parts, symbols)])
        # A Picker whose items have no tag, which a ForEach's don't need: only that it is there.
        known = sorted(found)
        for open_, close in self.closing.items():
            if self.text[open_] == "{" and open_ not in found and self._called(open_) == "Picker":
                following = bisect.bisect_left(known, open_)
                if following == len(known) or known[following] > close:
                    found[open_] = ("picker", [])
        for match in CAPITALIZED_CALL_RE.finditer("".join(self.text)) if self.representables else ():
            if match.group(1) in self.representables and match.end() - 1 in self.closing:
                found[match.end() - 1] = ("uikit", [])

        # A control whose segments are added later: only that it is there.
        empty = {match.start(1) for match in EMPTY_SEGMENTS_RE.finditer("".join(self.text))}
        for open_ in empty:
            segments[open_] = ("segments", [])

        groups = []
        empty_groups = []
        for open_ in sorted({**found, **segments}):
            kind, items = found.get(open_) or segments[open_]
            block, statement = self._enclosing_statement(open_)
            if statement is None:
                continue
            opening = self._opening_text(statement)
            # Part of the control around it, whose own entry says it is not a plain list.
            if block in found and WRAPPER_RE.match(opening):
                continue
            ids = self._identifiers(open_, found)
            if kind in ("list", "segments", "uikit") and not ids:
                continue
            (empty_groups if open_ in empty else groups).append({
                "line": self.line_of[open_], "kind": kind,
                "repeats": kind in ("picker", "tab") and FOR_EACH_RE.match(opening) is not None,
                "ids": ids, "items": items,
            })
        known_ids = {i for group in groups for i in group["ids"]}
        return groups + [group for group in empty_groups if known_ids.isdisjoint(group["ids"])]

    def _is_outer_array(self, open_):
        around = self.parent[open_]
        while around != -1 and self.text[around] == "(":
            around = self.parent[around]
        return around != -1 and self.text[around] == "{"

    def _identifiers(self, open_, found):
        """The literals written around a control, outside any block or array, up to its member."""
        ids = []
        inner = open_
        while True:
            block, statement = self._enclosing_statement(inner)
            if statement is None:
                return ids
            # One of an array of cases, `[Case(id: "a", build: { ... }), ...]`: only its own.
            element = self._array_element(inner, block)
            statement = element or statement
            i = statement[0]
            hidden = []
            while i < statement[1]:
                if i == inner and self.text[i] != "(" or self.text[i] in "{[":
                    close = self.closing.get(i, i)
                    hidden.append((i, close))
                    i = close
                i += 1
            first = bisect.bisect_left(self.literals, (statement[0], ""))
            for position, value in self.literals[first:]:
                if position >= statement[1]:
                    break
                if value not in ids \
                        and not any(a < position < b for a, b in hidden):
                    ids.append(value)
            opening = self._opening_text(statement)
            # A local constant with no literal of its own may be the one thing a closure makes.
            is_member = MEMBER_RE.match(opening) and (ids or not LOCAL_RE.match(opening))
            if element or is_member or block in found:
                return ids
            inner = block

    def _array_element(self, open_, block):
        """The element holding a bracket of the outermost array between it and the block around it."""
        element = None
        around = self.parent[open_]
        while around not in (-1, block):
            if self.text[around] == "[":
                element = next((part for part in self._parts(around, ",") if part[0] <= open_ < part[1]), None)
            around = self.parent[around]
        return element


def index_file(path, representables=frozenset()):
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
    type_of_line = {}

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
            type_of_line[number] = current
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

    # The tab controls, for the framework to match a segment or tab with where it is written.
    # The key is left out when a type has none.
    for group in TabControlReader(lines, representables).groups():
        entry = results.get(type_of_line.get(group["line"]))
        if entry is not None:
            entry.setdefault("tabControls", []).append(group)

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


def representable_types(files):
    """The app's types that wrap a UIKit view for SwiftUI, in any file."""
    names = set()
    for path in files:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                text = handle.read()
        except (OSError, UnicodeDecodeError):
            continue
        if "Representable" in text:
            names.update(REPRESENTABLE_RE.findall(text))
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
    files = collect_swift_files(paths)
    representables = representable_types(files)
    for path in files:
        types.extend(index_file(path, representables))

    # A type declared across several files (a class plus its extensions) merges into one
    # entry, with its elements in line order per file — the framework looks a screen up by
    # class name and expects one list back.
    merged = {}
    # Tab controls of a private type another file has one of the same name: only their file counts.
    others = []
    for entry in types:
        existing = merged.get(entry["type"])
        if existing is None:
            merged[entry["type"]] = entry
        else:
            existing["elements"].extend(entry["elements"])
            # Names print with the entry's file, so only the same file's can join.
            if existing["file"] == entry["file"]:
                existing["names"].extend(entry["names"])
                if "tabControls" in entry:
                    existing.setdefault("tabControls", []).extend(entry["tabControls"])
            elif "tabControls" in entry:
                others.append(entry)
    for entry in others:
        host = next((e for _, e in sorted(merged.items()) if e["file"] == entry["file"]), None)
        if host is not None:
            host.setdefault("tabControls", []).extend(entry["tabControls"])

    output = {
        "version": INDEX_VERSION,
        "types": sorted(merged.values(), key=lambda e: e["type"]),
    }
    print(json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
