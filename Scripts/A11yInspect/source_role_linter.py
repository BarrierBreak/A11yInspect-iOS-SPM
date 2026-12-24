#!/usr/bin/env python3
"""
SwiftUI source-level accessibility role linter.

Four checks that a runtime accessibility scanner cannot do, because the
information they need exists only in the source code — never in the
accessibility tree the app publishes at runtime, which is all a live scanner
(A11yInspect's own SwiftUIAccessibilityElement-based workflows) can see:

1. TAP_WITHOUT_ROLE — `.onTapGesture` attached to a view whose modifier chain
   never adds `.isButton` / `.isLink` / `.isAdjustable` (and especially one
   that explicitly adds `.isStaticText` instead). SwiftUI does not expose
   "this view has a tap gesture" to the accessibility tree at all, so once a
   developer marks such a view `.isStaticText`, the published tree reads as
   genuinely non-interactive to VoiceOver and to any runtime scanner alike —
   the source is the only place this defect is still visible.

   When the control's nearby label reads as a link (a URL, or navigational
   wording like "view "/"learn more"/"documentation") this is reported as
   LINK_WITHOUT_ROLE instead of TAP_WITHOUT_ROLE, so the Swift side can route
   it to the link-specific technique IDs (BB40042 missing / BB60050 wrong)
   instead of the generic ones (BB60038/BB60039) — same FAIL/WARN split,
   just link-flavored. See reads_as_link() and check_tap_without_role() below.

2. ROLE_WITHOUT_ACTION — the mirror image: a view claims .isButton/.isLink/
   .isAdjustable, but its `.onTapGesture { ... }` closure is empty once
   comments are stripped (`.onTapGesture { /* hidden easter egg */ }`).
   VoiceOver announces it as activatable; double-tapping does nothing.
   SwiftUI never exposes a tap handler's CONTENT to the accessibility tree
   either way, so this is just as invisible to a runtime scan as check 1.

3. MISSING_GROUPING — a tappable container (HStack/VStack/etc. with
   `.onTapGesture` on the whole thing) with two or more Text/Image children
   and no `.accessibilityElement(children: .combine)` in its chain. VoiceOver
   swipes through the icon and label as separate, unrelated stops instead of
   one control. The accessibility tree has no "these were meant to be grouped"
   marker to read at runtime — only the source shows the container structure.

4. HEADERLESS_SECTION — a `Section { ... }` with no string title and no
   `header:` view. SwiftUI's accessibility tree has no per-section grouping
   at all (no "this content belongs to section N" marker), so a runtime scan
   can only ever say "this SCREEN has no heading anywhere" (see A11yInspect's
   BB41008) — it can't single out which specific section is missing one when
   other sections on the same screen do have headers. Only the source shows
   Section boundaries.

5. POSSIBLE_INVERTED_VALUE (heuristic — expect real false positives) — an
   `.accessibilityValue(ident ? "A" : "B")` ternary where `ident`'s own name
   carries no negation, but the TRUE-branch string contains "not"/"off" and
   the FALSE-branch string doesn't. This is a weak signal: `isExpired ? "Not
   valid" : "Valid"` is completely correct despite matching the exact same
   pattern, since "expired" is itself already a negative-flavored condition
   without literally containing "not"/"un"/"non" in its name. Flag for
   manual review, never as a confirmed defect.

6. The STATE family — whether an interactive control tells VoiceOver what
   condition it is currently IN, and keeps telling it after the user acts.
   Every check here reports one of exactly four outcomes, which the Swift
   consumer (ElementStateQualityWorkflow) routes to one of four technique
   IDs: the state is MISSING (`*_WITHOUT_VALUE`), present but INCORRECT
   (`*_INCORRECT` / STALE_VALUE_ON_TOGGLED_CONTROL / the inverted-wording
   checks), present but NEVER UPDATED on interaction
   (`*_NOT_UPDATED_ON_INTERACTION`), or present with an update path this
   scan cannot follow to the end (`*_UPDATE_UNCONFIRMED`, Validate rather
   than a guessed Fail).

   Those four outcomes are evaluated across every shape a stateful control
   takes in these apps, because each shape hides the same bug behind
   different syntax and needs its own anchor:
     - boolean toggle — `.onTapGesture { ident.toggle() }` or a real
       `Button { ident.toggle() } label: {...}` (SwiftUI), an addTarget-wired
       action calling `ident.toggle()` in a UIControl subclass (UIKit);
     - selection among many — a `ForEach`/`for (index, item) in
       items.enumerated()` group whose tap records WHICH sibling is current,
       where the state rides on `.isSelected` rather than a value string;
     - conditional enablement — `.disabled(...)` in SwiftUI, the real
       `isEnabled` property in UIKit, and the hand-written `.notEnabled`
       trait that contradicts it;
     - transient busy state — a flag flipped around an async block;
     - text validity — a field that computes an error and never announces it;
     - adjustable values — the `.adjustable` trait without a value that moves;
     - native controls — UIKit announces a UISwitch/UISlider/UIStepper/
       UISegmentedControl/UIPageControl/UIProgressView's own state for free,
       so these fire only once a hand-written `accessibilityValue` has
       REPLACED that live value and then gone stale. UIActivityIndicatorView
       is the exception: a spinner has no automatic state, so having none at
       all is itself the defect.

   None of this is visible to a live scan: a value read at one moment looks
   equally valid whether it is recomputed on every change or was frozen at
   launch, and a conditionally-set trait whose condition is false right now
   is indistinguishable from one that is never set at all. Only the source
   shows which.

Checks 1-4 and 6 report an active, source-verified defect (SEVERITY
"FAIL"/"WARN"). Check 5 is different in kind — it guesses at CONTENT
correctness from wording conventions, which the others never need to do — so
it always reports at reduced confidence; treat it as a lead for a human, not
a confirmed finding. Where check 6 would have to make the same kind of guess
(an update path that disappears into a helper, a ternary keyed on a computed
property this scan cannot open), it reports `*_UPDATE_UNCONFIRMED` instead
of a Fail, for the same reason.

Usage:
    python3 source_role_linter.py <directory-or-file> [...]
"""
import functools
import json
import re
import unicodedata
import sys
from pathlib import Path

INTERACTIVE_TRAITS = (".isButton", ".isLink", ".isAdjustable")

# Mirrors AccessibilityTraitsWorkflow.swift's containsURL/labelSuggestsNavigation — the live
# runtime signals validateSwiftUILinkRole uses for its button-present sub-case — so a
# TAP_WITHOUT_ROLE finding whose nearby label reads as a link can be reported as
# LINK_WITHOUT_ROLE instead, and routed to the link-specific technique IDs.
URL_RE = re.compile(r'(https?://|www\.)\S+|\b[a-z0-9-]+\.(?:com|org|net|io|dev|app)\b', re.IGNORECASE)
NAVIGATION_PHRASES = (
    "view ", "visit ", "learn more", "read more", "see more",
    "find out more", "documentation", "privacy policy",
)


def reads_as_link(text):
    if not text:
        return False
    if URL_RE.search(text):
        return True
    lowered = text.lower()
    return any(phrase in lowered for phrase in NAVIGATION_PHRASES)


def find_swift_files(paths):
    files = []
    for p in paths:
        path = Path(p)
        if path.is_dir():
            files.extend(sorted(path.rglob("*.swift")))
        elif path.suffix == ".swift":
            files.append(path)
    return files


def modifier_chain_window(lines, start_idx, max_lines=40):
    """
    Lines making up the modifier chain that starts at `start_idx` (the line
    containing .onTapGesture): the anchor line itself, plus every following
    line that is either a `.modifier(...)` continuation or nested inside a
    closure opened earlier in the chain (e.g. the tap gesture's own closure
    body, or a later modifier's own trailing closure).

    Tracks brace depth explicitly rather than indentation alone. Indentation-
    only tracking broke on the extremely common Swift style where a closure's
    closing brace lands at the SAME indent as the line that opened it
    (`.onTapGesture {` / matching `}` two lines down at that same column) —
    that brace was indistinguishable from the closing brace of the
    *enclosing* Section/HStack, so the scan stopped right there and never
    saw chained modifiers (like `.accessibilityAddTraits(.isButton)`) that
    followed a few lines later, misreporting a properly-labeled control as
    having no trait at all.

    While depth > 0 we are inside a closure body OR a still-open parenthesized
    argument list opened by this chain, where any code may legitimately
    appear — keep collecting unconditionally. Once depth returns to 0, only a
    further `.`-continuation extends the chain; a bare closing brace or
    anything else at that point closes the *enclosing* statement, ending the
    window.

    Depth counts BOTH braces and parens together. A call like
    `.gesture(\n    DragGesture(...).onChanged { ... }\n)` opens a paren, not
    a brace, on the `.gesture(` line itself — brace-only tracking saw depth 0
    there, so the very next line ("DragGesture(...)...", not "."-prefixed)
    looked like the end of the chain and the window stopped one line in,
    before ever reaching the `.accessibilityAdjustableAction` that follows.
    Counting parens the same way braces are counted keeps the window open
    until the `.gesture(...)` call's own closing paren is reached.
    """
    def depth_delta(text):
        return (text.count("{") - text.count("}")) + (text.count("(") - text.count(")"))

    window = [(start_idx, lines[start_idx])]
    depth = depth_delta(lines[start_idx])
    for i in range(start_idx + 1, min(start_idx + max_lines, len(lines))):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("//"):
            continue  # comment between modifiers — carries no code
        if depth > 0:
            window.append((i, line))
            depth += depth_delta(line)
            continue
        if depth < 0:
            break  # walked past our own statement's opening brace
        if stripped.startswith("."):
            window.append((i, line))
            depth += depth_delta(line)
            continue
        break
    return window


QUOTED_LABEL_RE = re.compile(r'"([^"]{1,60})"')


def nearby_label(lines, idx, lookback=15):
    """
    Best-effort human-readable name for the control at `idx`: the nearest
    quoted string on an EARLIER line in the same statement (a
    Text("Refresh"), Image(systemName: "..."), Label("...", ...), etc.) —
    purely for display; matching between the runtime scan and this linter's
    findings is done by file/line, never by this text. Deliberately starts
    at idx - 1, not idx itself: the anchor line is `.onTapGesture { ... }`,
    and its own closure body can contain unrelated quoted strings (a
    `print("click")` placeholder action, say) that read as the control's
    name but aren't — the control's identifying text is declared before the
    modifier chain starts, never inside the tap handler's own body.
    """
    for j in range(idx - 1, max(idx - lookback, -1), -1):
        m = QUOTED_LABEL_RE.search(lines[j])
        if m:
            return m.group(1)
    return ""


SRC_LINE_CALL_RE = re.compile(r'\.srcLine\s*\(')


def check_tap_without_role(files):
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if ".onTapGesture" not in line:
                continue
            if line.strip().startswith("//"):
                continue  # mentioned in prose (a doc comment), not actual code
            window = modifier_chain_window(lines, i)
            chain_text = "\n".join(w[1] for w in window)

            # Whether the tap handler does anything once comments are stripped — same
            # emptiness test ROLE_WITHOUT_ACTION uses, reused here so the runtime can tell
            # a decorative image whose tap is a comment-only placeholder (correctly left
            # alone) from one that genuinely does something (a real missing-role defect).
            body = extract_tap_gesture_body(lines, i)
            has_real_action = body is not None and bool(strip_comments_and_whitespace(body))
            element_label = nearby_label(lines, i)

            # Report the line .srcLine() itself sits on, not the .onTapGesture line —
            # that's the identifier ("src:<file>:<line>") the app actually tags this
            # control with at runtime (SourceLineTagging.swift uses #line at .srcLine()'s
            # own call site), and the two are frequently different lines: a multi-line
            # .onTapGesture { ... } closure can put several lines between the gesture and
            # the .srcLine() that follows its closing brace. Reporting the gesture's own
            # line here silently broke every runtime cross-reference by this linter's
            # bundled-JSON consumer (AccessibilityTraitsWorkflow.validateBundledSource-
            # TapFindings), which matches on this exact "<basename>:<line>" identity.
            reported_index = i
            for idx, w_line in window:
                if SRC_LINE_CALL_RE.search(w_line):
                    reported_index = idx
                    break

            if any(t in chain_text for t in INTERACTIVE_TRAITS):
                # Carries a discrete role already, so this is neither a missing- nor a
                # wrong-role defect — but .onTapGesture only ever appears on a hand-rolled
                # control (a real SwiftUI Button never has one), so having SOME role here
                # doesn't confirm it's the RIGHT one: nothing about .isButton being present
                # tells us the control doesn't actually behave like a link or an adjustable
                # value instead. Flag it for a human to confirm — the same VALIDATE-style
                # spot-check ElementNameQualityWorkflow already does for names that pass
                # every automated check. Two exclusions: a comment-only placeholder tap has
                # no real behavior yet to confirm the role against, and a link-shaped label
                # (reads_as_link) already gets a DEFINITIVE answer from LINK_WITHOUT_ROLE /
                # the live validateSwiftUILinkRole check — piling a generic "confirm this"
                # on top of an already-confirmed wrong-role finding would just be noise on
                # the same element.
                if has_real_action and not reads_as_link(element_label):
                    findings.append({
                        "check": "TAP_ROLE_PRESENT",
                        "severity": "VALIDATE",
                        "file": path,
                        "line": reported_index + 1,
                        "element": element_label,
                        "hasRealAction": True,
                        "detail": "carries a discrete role (.isButton/.isLink/.isAdjustable) and has a real tap action — confirm the chosen role matches what this hand-rolled control represents",
                    })
                continue

            if re.search(r'\.accessibilityHidden\s*\(\s*true\s*\)', chain_text):
                continue  # deliberately removed from the tree — not a mislabeled control

            # A comment-only placeholder tap (`/* open URL */`, `/* refresh action */`) is
            # not evidence the author intended real interactive behavior here — it's this
            # codebase's own convention for "not implemented yet". TAP_WITHOUT_ROLE's image
            # branch already gets this exemption on the Swift side (hasRealAction gates
            # BB41004); this applies the same reasoning here so a placeholder tap on
            # non-image text/shapes isn't reported as a missing or wrong role either. A
            # link-shaped label with a placeholder tap — Text("View documentation")
            # .onTapGesture { /* open URL */ } — was a confirmed false positive under the
            # old unconditional version of this check.
            if not has_real_action:
                continue

            has_static_text_trait = ".isStaticText" in chain_text

            check_name = "LINK_WITHOUT_ROLE" if reads_as_link(element_label) else "TAP_WITHOUT_ROLE"

            findings.append({
                "check": check_name,
                "severity": "FAIL" if has_static_text_trait else "WARN",
                "file": path,
                "line": reported_index + 1,
                "element": element_label,
                "hasRealAction": has_real_action,
                "detail": (
                    "explicitly marked .isStaticText despite the tap gesture right above it"
                    if has_static_text_trait
                    else "no .isButton / .isLink / .isAdjustable trait anywhere in its modifier chain"
                ),
            })
    return findings


DRAG_GESTURE_RE = re.compile(r'\.gesture\s*\(')


def check_drag_without_adjustable(files):
    """
    DRAG_WITHOUT_ADJUSTABLE — a view driven by a continuous DragGesture (a hand-built
    slider/dial the user drags to change a value) with no .accessibilityAdjustableAction
    anywhere in its modifier chain. Sighted users adjust it by dragging; a VoiceOver user's
    equivalent is the adjust gesture (swipe up/down), which only exists once
    .accessibilityAdjustableAction is supplied — no other trait substitutes for it.

    Two outcomes:
      - the chain also declares a discrete role (.isButton/.isLink) instead → actively
        wrong: the control is announced as a single-tap-and-done action when double-
        tapping it does nothing, which reads as broken rather than merely under-described.
      - no role at all → simply missing, same as TAP_WITHOUT_ROLE's un-marked case.

    Mirrors TAP_WITHOUT_ROLE's shape and reuses the same helpers, but keys on .gesture(
    with a DragGesture inside it instead of .onTapGesture, and on the presence of
    .accessibilityAdjustableAction instead of any INTERACTIVE_TRAITS member — a control
    can carry .isButton (wrong) or .isAdjustable (right) and still lack the actual
    adjustable ACTION that makes swipe up/down do anything, so trait presence alone
    isn't the right signal for this specific defect the way it is for TAP_WITHOUT_ROLE.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if not DRAG_GESTURE_RE.search(line):
                continue
            if line.strip().startswith("//"):
                continue
            # The gesture type is usually declared on the following line(s), not on the
            # same line as ".gesture(" itself.
            lookahead = "\n".join(lines[i:min(i + 4, len(lines))])
            if "DragGesture" not in lookahead:
                continue

            window = modifier_chain_window(lines, i)
            chain_text = "\n".join(w[1] for w in window)
            if ".accessibilityAdjustableAction" in chain_text:
                continue  # correctly wired — not a finding

            has_wrong_trait = any(t in chain_text for t in INTERACTIVE_TRAITS)

            reported_index = i
            for idx, w_line in window:
                if SRC_LINE_CALL_RE.search(w_line):
                    reported_index = idx
                    break

            findings.append({
                "check": "DRAG_WITHOUT_ADJUSTABLE",
                "severity": "FAIL" if has_wrong_trait else "WARN",
                "file": path,
                "line": reported_index + 1,
                "element": nearby_label(lines, i),
                "detail": (
                    "marked with a discrete role (.isButton/.isLink) despite responding to a "
                    "continuous drag gesture — should carry .accessibilityAdjustableAction "
                    "instead, not a single-tap role"
                    if has_wrong_trait
                    else "responds to a continuous drag gesture but has no "
                    ".accessibilityAdjustableAction — VoiceOver's swipe-up/down adjust "
                    "gesture does nothing"
                ),
            })
    return findings


SECTION_BARE_RE = re.compile(r'^Section\s*\{')
SECTION_HEADER_TRAILING_RE = re.compile(r'\}\s*header\s*:\s*\{')


def check_headerless_sections(files):
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("//"):
                continue  # mentioned in prose (a doc comment), not actual code
            # Only a completely bare `Section {` — `Section("Title") { }` gets
            # an automatic header from SwiftUI, and `Section(header: ...) { }`
            # supplies one via the parenthesized form; neither matches this.
            if not SECTION_BARE_RE.match(stripped):
                continue

            # Walk forward to this Section's own closing brace, watching for
            # a trailing `} header: { ... }` attached to it.
            depth = stripped.count("{") - stripped.count("}")
            has_trailing_header = False
            j = i + 1
            while j < len(lines) and depth > 0 and j < i + 400:
                depth += lines[j].count("{") - lines[j].count("}")
                if depth == 0 and SECTION_HEADER_TRAILING_RE.search(lines[j]):
                    has_trailing_header = True
                j += 1
            if has_trailing_header:
                continue

            findings.append({
                "check": "HEADERLESS_SECTION",
                "severity": "FAIL",
                "file": path,
                "line": i + 1,
                "detail": "Section { ... } has no string title and no header: view — nothing for the Headings rotor to land on for this section specifically",
            })
    return findings


def extract_tap_gesture_body(lines, start_idx, max_lines=15):
    """
    The exact source text inside .onTapGesture { ... }'s braces, character-
    accurate even when the closure spans multiple lines or shares a line
    with other code (`.onTapGesture { print("click")/* comment */ }`).
    Returns None if a balanced closing brace isn't found within the lookahead
    window (shouldn't happen for well-formed Swift, but guards against it).
    """
    joined = "\n".join(lines[start_idx:min(start_idx + max_lines, len(lines))])
    gesture_pos = joined.find(".onTapGesture")
    if gesture_pos == -1:
        return None
    brace_start = joined.find("{", gesture_pos)
    if brace_start == -1:
        return None
    depth = 0
    for idx in range(brace_start, len(joined)):
        ch = joined[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return joined[brace_start + 1:idx]
    return None


def strip_comments_and_whitespace(text):
    """
    Removes // line comments and /* ... */ block comments (non-nested, which
    is fine for the short one-line closure bodies these checks examine), then
    strips whitespace. Empty means the closure has no real statement at all.
    """
    text = re.sub(r'/\*.*?\*/', '', text, flags=re.DOTALL)
    text = re.sub(r'//[^\n]*', '', text)
    return text.strip()


def check_role_without_action(files):
    """
    ROLE_WITHOUT_ACTION — the mirror image of TAP_WITHOUT_ROLE: a view whose
    modifier chain claims .isButton/.isLink/.isAdjustable, backed by an
    .onTapGesture whose closure body is empty once comments are stripped out
    (`.onTapGesture { /* hidden easter egg */ }`). VoiceOver announces this as
    activatable and offers the double-tap hint — the role is genuinely
    present — but nothing happens when a user acts on it. That's invisible to
    a runtime scanner for the same root reason TAP_WITHOUT_ROLE's defect is:
    SwiftUI never exposes the CONTENT of a tap handler to the accessibility
    tree, only source code shows whether there's a real statement in there.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if ".onTapGesture" not in line:
                continue
            if line.strip().startswith("//"):
                continue
            window = modifier_chain_window(lines, i)
            chain_text = "\n".join(w[1] for w in window)
            if not any(t in chain_text for t in INTERACTIVE_TRAITS):
                continue  # no claimed role here — TAP_WITHOUT_ROLE's territory, not this one

            body = extract_tap_gesture_body(lines, i)
            if body is None or strip_comments_and_whitespace(body):
                continue  # unparsed, or a real statement is actually in there

            reported_index = i
            for idx, w_line in window:
                if SRC_LINE_CALL_RE.search(w_line):
                    reported_index = idx
                    break

            findings.append({
                "check": "ROLE_WITHOUT_ACTION",
                "severity": "FAIL",
                "file": path,
                "line": reported_index + 1,
                "element": nearby_label(lines, i),
                "detail": "carries an interactive trait (.isButton/.isLink/.isAdjustable) but its tap handler performs no real action — VoiceOver announces this as activatable, but double-tapping does nothing",
            })
    return findings


CHILD_VIEW_RE = re.compile(r'\b(?:Text|Image|Label)\s*\(')


def enclosing_block_lines(lines, anchor_idx, max_lookback=40):
    """
    Lines from (roughly) the start of the container/closure that directly
    encloses the modifier chain beginning at anchor_idx: walk backward
    tracking brace balance in reverse (a line's '}' increases the running
    depth, '{' decreases it), stopping once depth goes negative — that's the
    unmatched opening brace of whatever contains the anchor, whether that's
    an HStack a few lines up or the closing brace of the tappable container
    itself sitting directly above the modifier chain.
    """
    depth = 0
    collected = []
    for i in range(anchor_idx - 1, max(anchor_idx - max_lookback, -1), -1):
        line = lines[i]
        depth += line.count("}") - line.count("{")
        collected.append(line)
        if depth < 0:
            break
    collected.reverse()
    return collected


def container_close_immediately_precedes(lines, anchor_idx, lookback=5):
    """
    True when the nearest non-blank line before the modifier chain's anchor
    is a bare closing brace ("}" and nothing else) — meaning .onTapGesture
    attaches to the RESULT of a multi-line container expression
    (`HStack { ... }` / `.onTapGesture { ... }`) rather than being just
    another link in one individual view's own chain (`Text("+")
    .clipShape(Circle()).onTapGesture { ... }`). That distinction is what
    keeps this check off a stepper's separate "−" / count / "+" — each one's
    own .onTapGesture is preceded by that SAME view's own modifiers
    (`.clipShape(Circle())`, a `Text(...)` line, etc.), never a bare `}`, so
    enclosing_block_lines is never even consulted for them. A lone view has
    nothing to be grouped WITH regardless of how many siblings sit near it in
    the same container.
    """
    for i in range(anchor_idx - 1, max(anchor_idx - lookback, -1), -1):
        stripped = lines[i].strip()
        if not stripped:
            continue
        return stripped == "}"
    return False


def check_missing_grouping(files):
    """
    MISSING_GROUPING — a tappable container (HStack/VStack/ZStack with
    .onTapGesture applied to the whole thing) whose visible content includes
    two or more Text/Image views, with no .accessibilityElement(...) anywhere
    in its modifier chain to combine them. Without it, VoiceOver swipes
    through an icon and its label as separate, seemingly unrelated stops
    instead of treating the row as one control — same root cause as the
    other two checks: SwiftUI's accessibility tree has no per-container
    grouping marker to read at runtime, only the source shows the structure.

    Correctly stays quiet on a single child (nothing to group WITH) and on
    several individually-tappable siblings inside one shared container (e.g.
    a stepper's separate "−" / count / "+"): container_close_immediately_
    precedes gates the whole check on .onTapGesture attaching to a
    container's closing brace, not to one view's own modifier chain, so
    those per-child gestures never reach the backward child-counting scan at
    all — measured against these demo screens, without that gate every
    stepper button was misreported as a 3-child grouping defect, because the
    backward scan for "+"'s own .onTapGesture had no closing brace to stop
    it and walked all the way back through its "−" and count siblings too.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if ".onTapGesture" not in line:
                continue
            if line.strip().startswith("//"):
                continue
            if not container_close_immediately_precedes(lines, i):
                continue  # attached to one view's own chain, not a container — nothing to group

            window = modifier_chain_window(lines, i)
            chain_text = "\n".join(w[1] for w in window)
            if re.search(r'\.accessibilityElement\s*\(', chain_text):
                continue  # already grouped (or explicitly scoped) as one element

            container_text = "\n".join(enclosing_block_lines(lines, i))
            child_count = len(CHILD_VIEW_RE.findall(container_text))
            if child_count < 2:
                continue  # a single child has nothing to be grouped WITH

            reported_index = i
            for idx, w_line in window:
                if SRC_LINE_CALL_RE.search(w_line):
                    reported_index = idx
                    break

            findings.append({
                "check": "MISSING_GROUPING",
                "severity": "FAIL",
                "file": path,
                "line": reported_index + 1,
                "element": nearby_label(lines, i),
                "detail": f"tappable container has {child_count} child views (e.g. an icon and a label) but no .accessibilityElement(children: .combine) — VoiceOver reads them as separate, unrelated stops instead of one control",
            })
    return findings


def nearest_following_src_line(lines, anchor_idx, max_lines=40):
    """
    Line index of the first `.srcLine()` call at or after `anchor_idx`, within
    `max_lines` — the shared correlation mechanism checks 5-8 use so a Swift
    reader can attach a finding to the live element `.srcLine()` actually
    tags, the exact same "<basename>:<line>" identity scheme checks 1-4 use
    (see their own `reported_index` walks over `modifier_chain_window`, which
    this generalizes for findings that aren't anchored to a single modifier
    chain).
    """
    for i in range(anchor_idx, min(anchor_idx + max_lines, len(lines))):
        if SRC_LINE_CALL_RE.search(lines[i]):
            return i
    if 0 <= anchor_idx < len(lines) and not _file_tags_itself(lines):
        return anchor_idx
    return None


def references_identifier(text, ident):
    """
    True if `text` contains `ident` as a bare word — specifically NOT when
    preceded by a `.`, since a local variable named `isSelected` and the
    unrelated SwiftUI trait constant `.isSelected` share the same substring
    but are different tokens entirely. Without this distinction, checking a
    trait LIST like `[.isButton, .isSelected]` for the string "isSelected"
    always finds it — even when the actual per-item CONDITION next to it is
    hardcoded and never touches the local variable at all.
    """
    return re.search(r'(?<!\.)\b' + re.escape(ident) + r'\b', text) is not None


def extract_call_arguments(lines, start_idx, paren_idx, max_lines=10):
    """
    Character-accurate text inside a call's parentheses, given the exact
    index of its opening "(" on lines[start_idx] — mirrors
    extract_tap_gesture_body's brace-matching approach but for a
    paren-delimited call rather than a brace-delimited closure body.
    """
    joined = "\n".join(lines[start_idx:min(start_idx + max_lines, len(lines))])
    depth = 0
    for idx in range(paren_idx, len(joined)):
        ch = joined[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return joined[paren_idx + 1:idx]
    return joined[paren_idx + 1:]


VALUE_TERNARY_RE = re.compile(r'\.accessibilityValue\s*\(\s*(\w+)\s*\?\s*"([^"]*)"\s*:\s*"([^"]*)"\s*\)')
# "off" alongside "not": a switch/toggle's two most common wordings for its negative
# state are interchangeable for this heuristic's purposes — "On"/"Off" inverted reads
# exactly as wrong as "Checked"/"Not checked" inverted, and the same TRUE-branch-only
# asymmetry test (see check_possible_inverted_value's own comment) applies unchanged:
# a false branch of "Off" (`isExpired ? "Valid" : "Off"`... i.e. the normal, non-inverted
# shape) is unaffected, since only a NEGATIVE true branch paired with a non-negative
# false branch is flagged.
NEGATION_RE = re.compile(r'\bnot\b|\boff\b', re.IGNORECASE)
TOGGLE_TAP_RE = re.compile(r'\.onTapGesture\s*\{\s*(\w+)\.toggle\(\)\s*\}')
ACCESSIBILITY_VALUE_CALL_RE = re.compile(r'\.accessibilityValue\s*\(')
FLAT_STRING_ARG_RE = re.compile(r'^"[^"]*"$')
BUTTON_OPEN_RE = re.compile(r'^\s*Button\s*\{\s*$')


def toggle_tap_anchors(lines):
    """
    Yields (ident, window) for every construct whose whole purpose is flipping a boolean
    via `.toggle()` on interaction — both SwiftUI's typically-single-line `.onTapGesture {
    ident.toggle() }` (TOGGLE_TAP_RE) and a real `Button { ident.toggle() } label: { ... }`,
    which is essentially NEVER single-line in practice (the action and label are each their
    own trailing closure) and so needs its own multi-line scan rather than a per-line regex.
    Centralizing both anchor shapes here means every check built on this (
    STALE_VALUE_ON_TOGGLED_CONTROL, STATE_NOT_UPDATED_ON_INTERACTION, STATE_WITHOUT_VALUE)
    covers a real native Button toggle for free — a genuine, verified gap before this: a
    `Button { isPlaying.toggle() } label: { Image(...) }` was invisible to all three checks
    even though it is the exact same toggle-shaped bug they already catch for `.onTapGesture`.

    For the Button case, `window` starts right after the Button's own closing brace, since
    that is where a real modifier chain (`.accessibilityLabel(...)`, `.srcLine()`, ...) would
    attach. `class_body_lines`'s plain brace-counting naturally continues through the
    `} label: {` boundary in the middle (one closing, one opening brace on that line — net
    zero depth change) without any special-casing, so it correctly returns the WHOLE
    `Button { ... } label: { ... }` construct as one unit.
    """
    results = []
    for i, line in enumerate(lines):
        if line.strip().startswith("//"):
            continue
        m = TOGGLE_TAP_RE.search(line)
        if m:
            results.append((m.group(1), modifier_chain_window(lines, i)))
            continue
        if not BUTTON_OPEN_RE.match(line):
            continue
        body = class_body_lines(lines, i, max_lines=40)
        body_text = "\n".join(w[1] for w in body if not w[1].strip().startswith("//"))
        m2 = IDENT_TOGGLE_RE.search(body_text)
        if not m2:
            continue
        next_idx = body[-1][0] + 1
        if next_idx >= len(lines):
            continue
        results.append((m2.group(1), modifier_chain_window(lines, next_idx)))
    return results


def check_stale_value_on_toggled_control(files):
    """
    STALE_VALUE_ON_TOGGLED_CONTROL — a control whose own `.onTapGesture { ident.toggle() }`
    admits its entire purpose is flipping `ident`, but whose `.accessibilityValue(...)` in
    the same modifier chain is a flat string literal that never references `ident` at all —
    a hardcoded "Not checked" sitting right next to a live, toggling `agreedToTerms`.
    Unlike POSSIBLE_INVERTED_VALUE (which has to guess at wording), there is no guessing
    here: the value literally cannot ever change, which a runtime scan snapshot alone
    cannot show (the string it reads at scan time looks exactly as "valid" as a live one).
    Distinct from UNUSED_STATE_BOOLEAN: that check looks for a LOCAL `let isX = ...`
    computed nearby; this one looks for a `@State`-level property whose own tap handler
    toggles it directly, which never produces a local `let` to key off of at all.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for ident, window in toggle_tap_anchors(lines):
            for idx, w_line in window:
                if w_line.strip().startswith("//"):
                    continue
                m2 = ACCESSIBILITY_VALUE_CALL_RE.search(w_line)
                if not m2:
                    continue
                call_text = extract_call_arguments(lines, idx, m2.end() - 1).strip()
                if FLAT_STRING_ARG_RE.match(call_text):
                    reported_index = nearest_following_src_line(lines, idx)
                    if reported_index is None:
                        break  # no confirmed anchor — do not guess at an unverified line
                    findings.append({
                        "check": "STALE_VALUE_ON_TOGGLED_CONTROL",
                        "severity": "FAIL",
                        "file": path,
                        "line": reported_index + 1,
                        "element": ident,
                        "detail": f"this control's own tap handler toggles '{ident}', but accessibilityValue is the fixed string {call_text} — it can never change, so VoiceOver always announces the same value regardless of '{ident}''s actual state",
                    })
                break  # only the first accessibilityValue in this chain matters here
    return findings


COMPUTED_PROPERTY_RE = re.compile(r'\bvar\s+(\w+)\s*:\s*[\w<>\[\]?.]+\s*\{')


def computed_property_body(lines, name):
    """
    Body text of a computed property `var name: Type { … }` declared in this file, or None if
    there is no such declaration (a function call, a view-model property, anything whose
    implementation lives elsewhere). A stored property with an observer (`var x = 1 { didSet
    … }`) is deliberately not matched: the type annotation is what distinguishes a computed
    property's braces from an observer's.
    """
    if not re.fullmatch(r'\w+', name):
        return None
    for idx, line in enumerate(lines):
        if line.strip().startswith("//"):
            continue
        m = COMPUTED_PROPERTY_RE.search(line)
        if m and m.group(1) == name:
            return "\n".join(w[1] for w in class_body_lines(lines, idx, max_lines=40)
                             if not w[1].strip().startswith("//"))
    return None


def check_state_not_updated_on_interaction(files):
    """
    STATE_NOT_UPDATED_ON_INTERACTION — broader sibling of STALE_VALUE_ON_TOGGLED_CONTROL:
    that check only catches a FLAT STRING LITERAL value; this one catches the other way a
    value can fail to track the control it's attached to — an expression that is present
    and non-trivial, but simply never references the identifier the control's own tap
    handler toggles (e.g. `.accessibilityValue(someOtherFlag ? "On" : "Off")` next to
    `.onTapGesture { agreedToTerms.toggle() }` — a real ternary, just keyed on the wrong
    property). Reuses UNUSED_STATE_BOOLEAN's own `references_identifier` — dot-boundary
    aware, so `.isSelected` the trait constant is never confused with a bare `isSelected`
    local — for the same "is this identifier actually used" test, applied here to `ident`
    instead of a `let`-bound boolean. Deliberately mutually exclusive with
    STALE_VALUE_ON_TOGGLED_CONTROL: a flat string is also caught by
    `not references_identifier(...)`, so this only fires when that check's OWN stricter
    literal match did not, keeping each control's finding under exactly one of the two IDs.

    Two confidence levels share this shape, split by whether the value expression is one
    this scan can actually read in full:
    - A TERNARY that doesn't mention `ident` (`otherFlag ? "On" : "Off"`) is something this
      scan CAN fully evaluate — both branches are right there in the source, and neither
      touches `ident` — so it stays STATE_NOT_UPDATED_ON_INTERACTION, FAIL.
    - A bare reference — a computed property, a function call, another view's state
      (`.accessibilityValue(statusDescription)`) — hides its actual logic somewhere this
      scan does not follow. It may well read `ident` correctly inside its own
      implementation; a text search of this one line cannot tell. Confidently failing that
      would produce exactly the kind of false positive this project has repeatedly guarded
      against elsewhere (see the reverted ROLE_WITHOUT_ACTION attempt), so this case reports
      STATE_UPDATE_UNCONFIRMED, VALIDATE, instead — "verify by hand," not "this is wrong."

    Also gated on actually finding a `.srcLine()`-tagged anchor nearby: unlike
    STALE_VALUE_ON_TOGGLED_CONTROL's `or idx` fallback, a finding with no confirmed anchor
    is dropped rather than reported against an unverified raw line index, which risks
    silently attaching to whatever unrelated element happens to sit at that line number.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for ident, window in toggle_tap_anchors(lines):
            for idx, w_line in window:
                if w_line.strip().startswith("//"):
                    continue
                m2 = ACCESSIBILITY_VALUE_CALL_RE.search(w_line)
                if not m2:
                    continue
                call_text = extract_call_arguments(lines, idx, m2.end() - 1).strip()
                if FLAT_STRING_ARG_RE.match(call_text):
                    break  # STALE_VALUE_ON_TOGGLED_CONTROL's territory, not this one
                if not references_identifier(call_text, ident):
                    reported_index = nearest_following_src_line(lines, idx)
                    if reported_index is None:
                        break  # no confirmed anchor — do not guess at an unverified line
                    is_confident = "?" in call_text
                    if not is_confident:
                        # A bare reference is only unverifiable while its own body is out of
                        # reach. When the value is a computed property declared in this same
                        # file, that body IS readable, so resolve one level and answer
                        # properly instead of asking: a property that reads `ident` is
                        # correct (SwiftUI re-evaluates it on every render, so the announced
                        # value really does follow the toggle), and one that does not can
                        # never update, however plausible the call site looks. Same one-hop
                        # budget the UIKit checks spend on a helper method, and the same
                        # reason: one hop is the common idiom, and guessing past what was
                        # actually read is how false positives get shipped.
                        body = computed_property_body(lines, call_text)
                        if body is not None:
                            if references_identifier(body, ident):
                                break  # tracks the toggle through the property — correct
                            is_confident = True
                    findings.append({
                        "check": "STATE_NOT_UPDATED_ON_INTERACTION" if is_confident else "STATE_UPDATE_UNCONFIRMED",
                        "severity": "FAIL" if is_confident else "WARN",
                        "file": path,
                        "line": reported_index + 1,
                        "element": ident,
                        "detail": (
                            f"this control's own tap handler toggles '{ident}', but accessibilityValue({call_text}) never references '{ident}' — VoiceOver's announced state does not change when this control is actually interacted with"
                            if is_confident else
                            f"this control's own tap handler toggles '{ident}', but accessibilityValue({call_text}) is not a direct expression this scan can verify — if {call_text} does not itself reflect '{ident}''s current state, VoiceOver's announced value will not change when this control is interacted with"
                        ),
                    })
                break  # only the first accessibilityValue in this chain matters here
    return findings


def check_state_without_value(files):
    """
    STATE_WITHOUT_VALUE — the confidently-missing counterpart to
    STALE_VALUE_ON_TOGGLED_CONTROL: a control whose own `.onTapGesture { ident.toggle() }`
    admits its whole purpose is flipping `ident`'s boolean state, but there is no
    .accessibilityValue / .isSelected / .notEnabled ANYWHERE in its modifier chain — not
    even behind a condition that currently evaluates false.

    This is the gap ElementStateQualityWorkflow's own live-tree BB60040 check cannot close:
    that check only ever sees the CURRENT runtime snapshot, so it cannot tell "this control
    never communicates state" apart from "this control communicates state conditionally, and
    the condition just isn't true right now" — e.g. a filter chip correctly wired with
    `.isSelected` that simply isn't the selected one at scan time, or a busy-button value
    that is legitimately "" while idle. Both look identical to a value-less control in one
    live snapshot. Reading the SOURCE instead removes the ambiguity: a state-communicating
    call anywhere in the chain, even inside a ternary that is false right now, is still
    visible as code and correctly clears this check, while a control with NO such call
    anywhere is confidently, unconditionally missing one — hence FAIL, not the live check's
    Validate.

    Deliberately the same TOGGLE_TAP_RE anchor STALE_VALUE_ON_TOGGLED_CONTROL uses, so the
    two checks partition the exact same population of controls into "wrong" (a value exists
    but is provably stale) and "missing" (no value-communicating call exists at all) without
    overlapping — never both on the same control.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for ident, window in toggle_tap_anchors(lines):
            chain_text = "\n".join(w[1] for w in window if not w[1].strip().startswith("//"))
            if ACCESSIBILITY_VALUE_CALL_RE.search(chain_text):
                continue  # a value is set (possibly stale) — STALE_VALUE_ON_TOGGLED_CONTROL's territory
            if ".isSelected" in chain_text or ".notEnabled" in chain_text:
                continue  # already conveys state on its own
            hidden = bool(re.search(r'\.accessibilityHidden\s*\(\s*true\s*\)', chain_text))

            reported_index = window[0][0]
            for idx, w_line in window:
                if SRC_LINE_CALL_RE.search(w_line):
                    reported_index = idx
                    break

            findings.append({
                "check": "STATE_WITHOUT_VALUE",
                "severity": "FAIL",
                "file": path,
                "line": reported_index + 1,
                "element": ident,
                "detail": (
                    f"this control's own tap handler toggles '{ident}', and the control is also marked .accessibilityHidden(true) — it is removed from the accessibility tree entirely, so neither the control nor its state can ever reach VoiceOver"
                    if hidden else
                    f"this control's own tap handler toggles '{ident}', but no .accessibilityValue / .isSelected / .notEnabled anywhere in its modifier chain communicates that state to VoiceOver"
                ),
            })
    return findings


ASSIGN_TAP_RE = re.compile(r'\.onTapGesture\s*\{\s*(\w+)\s*=\s*(?!=)([^}]+?)\s*\}')
ACCESSIBILITY_ADD_TRAITS_CALL_RE = re.compile(r'\.accessibilityAddTraits\s*\(')
LET_ALIAS_RE = re.compile(r'^\s*let\s+(\w+)\s*=\s*(.+)$')
LITERAL_RHS_RE = re.compile(r'^(?:true|false|nil|"[^"]*"|\d+(?:\.\d+)?)$')
COMPOUND_CONDITION_RE = re.compile(r'==|!=|<|>|&&|\|\||\.contains\(')


def resolve_local_aliases(lines, anchor_idx, ident, lookback=12):
    """
    Names of local `let` bindings computed shortly BEFORE `anchor_idx` whose own right-hand
    side references `ident` — e.g. `let isSelected = selectedFilter == filter` sitting a few
    lines above `.onTapGesture { selectedFilter = filter }`.

    Needed because a selection group's CORRECT code reads the alias in its trait ternary,
    never the tracked property itself: `.accessibilityAddTraits(isSelected ? [.isButton,
    .isSelected] : .isButton)` mentions `isSelected`, not `selectedFilter`. A bare
    `references_identifier(chain, "selectedFilter")` test would therefore call the
    reference-correct Pass-tier code broken. Resolves exactly one level of local aliasing —
    the same single-hop budget check_uikit_state_not_updated_on_interaction already spends
    on one level of method-call indirection, and for the same reason: one hop is the common
    idiom, and guessing past what was actually read is how false positives get shipped.
    """
    aliases = set()
    for j in range(max(anchor_idx - lookback, 0), anchor_idx):
        if lines[j].strip().startswith("//"):
            continue
        m = LET_ALIAS_RE.match(lines[j])
        if not m:
            continue
        name, expr = m.group(1), m.group(2)
        if references_identifier(expr, ident):
            aliases.add(name)
    return aliases


def within_foreach(lines, anchor_idx, lookback=20):
    """
    Whether a `ForEach(` opens within `lookback` lines above `anchor_idx` — the marker that
    this control is one of several siblings, which is what makes "which one is selected"
    a meaningful question in the first place. Without this gate, an ordinary one-off
    `.onTapGesture { showSheet = true }` (a boolean set, not a selection) would be read as
    a selection group missing its `.isSelected`, on a control where no such trait belongs.
    """
    for j in range(max(anchor_idx - lookback, 0), anchor_idx):
        if lines[j].strip().startswith("//"):
            continue
        if "ForEach(" in lines[j]:
            return True
    return False


def check_selection_state(files):
    """
    SELECTION_STATE_* — the selection-among-many counterpart to the toggle-shaped state
    checks. A `ForEach`-generated row/chip whose own `.onTapGesture { selectedX = item }`
    records WHICH sibling is now current (an assignment, not a `.toggle()`) has the same
    four possible state outcomes as a boolean toggle, just expressed through
    `.accessibilityAddTraits`'s `.isSelected` rather than a value string:

      - no `.isSelected` anywhere in the chain, in any branch → the selection is
        communicated to nobody (SELECTION_STATE_WITHOUT_VALUE, Fail). A role-only
        `.accessibilityAddTraits(.isButton)` is exactly this: it names the control's kind
        and says nothing about which of the siblings is chosen.
      - `.isSelected` applied UNCONDITIONALLY inside the loop → every sibling claims to be
        selected simultaneously, which is not a state a single-select group can ever
        actually be in (SELECTION_STATE_INCORRECT, Fail). Provable from the loop context
        alone, the way STALE_VALUE_ON_TOGGLED_CONTROL's flat literal is provable from the
        `.toggle()` next to it.
      - a ternary whose condition this scan can read in full, referencing neither the
        assigned property nor any local alias derived from it (`filter == filters.first` —
        a real, readable comparison, just keyed on a constant instead of the live
        selection) → SELECTION_STATE_NOT_UPDATED_ON_INTERACTION, Fail.
      - a ternary on a bare identifier this scan could not resolve to a local alias (a
        computed property whose own body it does not open) → SELECTION_STATE_UPDATE_
        UNCONFIRMED, Validate. Same "verify, don't guess" split STATE_UPDATE_UNCONFIRMED
        draws between a fully-readable ternary and a bare reference.

    Mutually exclusive with the TOGGLE_TAP_RE family by construction: an assignment
    (`selectedFilter = filter`) and a `.toggle()` call are different syntax, so no control
    can ever match both anchors.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.strip().startswith("//"):
                continue
            m = ASSIGN_TAP_RE.search(line)
            if not m:
                continue
            ident, assigned = m.group(1), m.group(2).strip()
            if LITERAL_RHS_RE.match(assigned):
                continue  # setting a flag to a constant, not recording which sibling is current
            if not within_foreach(lines, i):
                continue  # a lone control has no siblings to be selected among

            linked = {ident} | resolve_local_aliases(lines, i, ident)
            window = modifier_chain_window(lines, i)
            chain_text = "\n".join(w[1] for w in window if not w[1].strip().startswith("//"))

            reported_index = None
            for idx, w_line in window:
                if SRC_LINE_CALL_RE.search(w_line):
                    reported_index = idx
                    break
            if reported_index is None and window and not _file_tags_itself(lines):
                reported_index = window[0][0]
            if reported_index is None:
                continue  # no confirmed anchor — do not guess at an unverified line

            trait_call = None
            for idx, w_line in window:
                if w_line.strip().startswith("//"):
                    continue
                m2 = ACCESSIBILITY_ADD_TRAITS_CALL_RE.search(w_line)
                if m2:
                    trait_call = extract_call_arguments(lines, idx, m2.end() - 1).strip()
                    break

            if trait_call is None:
                if ".isSelected" in chain_text:
                    continue  # conveyed some other way — not this check's shape
                check, severity, detail = (
                    "SELECTION_STATE_WITHOUT_VALUE", "FAIL",
                    f"tapping this control records the current selection in '{ident}', but nothing in its modifier chain ever adds .isSelected — every sibling in this group is announced identically, so which one is chosen is unknowable",
                )
            elif "?" not in trait_call:
                if ".isSelected" in trait_call:
                    check, severity, detail = (
                        "SELECTION_STATE_INCORRECT", "FAIL",
                        f"accessibilityAddTraits({trait_call}) applies .isSelected unconditionally to every sibling this loop builds, while tapping one records a single current selection in '{ident}' — a single-select group announcing all of its options as selected at once",
                    )
                else:
                    check, severity, detail = (
                        "SELECTION_STATE_WITHOUT_VALUE", "FAIL",
                        f"accessibilityAddTraits({trait_call}) is unconditional and carries no .isSelected, but tapping this control records the current selection in '{ident}' — the trait names the control's kind and never says which sibling is chosen",
                    )
            else:
                condition = trait_call.split("?", 1)[0].strip()
                if any(references_identifier(condition, name) for name in linked):
                    continue  # tracks the live selection, directly or through one local alias
                if COMPOUND_CONDITION_RE.search(condition):
                    check, severity, detail = (
                        "SELECTION_STATE_NOT_UPDATED_ON_INTERACTION", "FAIL",
                        f"accessibilityAddTraits({trait_call})'s condition references neither '{ident}' nor any local value derived from it, so .isSelected can never follow the selection this control's own tap handler records",
                    )
                else:
                    check, severity, detail = (
                        "SELECTION_STATE_UPDATE_UNCONFIRMED", "WARN",
                        f"accessibilityAddTraits({trait_call}) is keyed on '{condition}', which this scan cannot resolve to '{ident}' or to any local value derived from it — verify that '{condition}' really does track the selection this control records",
                    )

            findings.append({
                "check": check,
                "severity": severity,
                "file": path,
                "line": reported_index + 1,
                "element": ident,
                "detail": detail,
            })
    return findings


BUTTON_CONSTRUCT_RE = re.compile(r'^\s*Button\s*[\({]')
GUARD_FLAG_RE = re.compile(r'\bguard\s+!?(\w+)\s+else\b')
OPACITY_TERNARY_RE = re.compile(r'\.opacity\s*\(\s*!?(\w+)\s*\?')
DISABLED_CALL_RE = re.compile(r'\.disabled\s*\(')


def button_construct(lines, start_idx):
    """
    (construct_lines, chain_window) for a Button beginning at `start_idx` — the construct
    itself (action closure plus any `label: { ... }` closure, which plain brace-counting
    walks through as one unit) and the modifier chain that attaches after it closes. The
    two halves matter for different reasons: a Button's INTENT lives in its action body
    (a guard, a busy flag, an async block) while its accessibility state lives in the
    chain, and neither half alone is enough to judge the control.
    """
    body = class_body_lines(lines, start_idx, max_lines=40)
    construct_text = "\n".join(w[1] for w in body if not w[1].strip().startswith("//"))
    next_idx = body[-1][0] + 1
    window = modifier_chain_window(lines, next_idx) if next_idx < len(lines) else []
    return construct_text, window


def check_disabled_state(files):
    """
    DISABLED_STATE_WITHOUT_VALUE — a Button whose own code says its availability is
    conditional, with no `.disabled(...)` anywhere in its chain to say the same thing to
    VoiceOver. Two positive signals, both read from real code rather than guessed at:
      - `guard <flag> else { return }` as the action's own bail-out — the button politely
        does nothing while the form is invalid, and
      - `.opacity(<flag> ? ... : ...)` in the chain — dimming it visually, which is exactly
        the "disabled look without the disabled state" this check exists for.

    `.disabled(...)` is the only modifier that produces the .notEnabled trait, and nothing
    substitutes for it: a dimmed-but-enabled button is announced as a normal, actionable
    control, so a VoiceOver user activates it and gets silence back.

    Deliberately requires one of those two positive signals rather than firing on every
    Button lacking `.disabled(...)` — most buttons are unconditionally available and
    correctly say nothing about enablement, and flagging those would repeat the mistake
    the reverted ROLE_WITHOUT_ACTION attempt made. The cost is real and accepted: a button
    that is silently inert with no guard and no dimming (a comment-only action body) has
    no signal separating it from a decorative placeholder, so it is left alone.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.strip().startswith("//") or not BUTTON_CONSTRUCT_RE.match(line):
                continue
            construct_text, window = button_construct(lines, i)
            if not window:
                continue
            chain_text = "\n".join(w[1] for w in window if not w[1].strip().startswith("//"))
            if DISABLED_CALL_RE.search(chain_text):
                continue  # correctly wired — .disabled() carries .notEnabled for free

            guard_match = GUARD_FLAG_RE.search(construct_text)
            opacity_match = OPACITY_TERNARY_RE.search(chain_text)
            if not guard_match and not opacity_match:
                continue  # nothing says this control's availability is conditional
            flag = (guard_match or opacity_match).group(1)

            reported_index = None
            for idx, w_line in window:
                if SRC_LINE_CALL_RE.search(w_line):
                    reported_index = idx
                    break
            if reported_index is None and window and not _file_tags_itself(lines):
                reported_index = window[0][0]
            if reported_index is None:
                continue

            findings.append({
                "check": "DISABLED_STATE_WITHOUT_VALUE",
                "severity": "FAIL",
                "file": path,
                "line": reported_index + 1,
                "element": flag,
                "detail": (
                    f"this button's availability is conditional on '{flag}' — it "
                    + ("guards its own action against it" if guard_match else "is dimmed with .opacity() when it is false")
                    + ", but no .disabled(...) anywhere in its chain gives it the .notEnabled trait, so VoiceOver announces a fully available control and a user who activates it gets silence"
                ),
            })
    return findings


BUSY_FLAG_ASSIGN_RE = re.compile(
    r'\b(is(?:Submitting|Busy|Loading|Saving|Sending|Uploading|Downloading|Refreshing|Fetching)\w*)\s*=\s*true\b'
)
ASYNC_BLOCK_RE = re.compile(r'DispatchQueue\.main\.asyncAfter|DispatchQueue\.global|Task\s*\{|Task\.detached|\bawait\s')


def check_busy_state(files):
    """
    BUSY_STATE_* — a Button that kicks off asynchronous work and flips a busy flag while it
    runs, with nothing in its own chain tying that flag to an accessibility state. A
    spinner appearing does not move VoiceOver focus and carries no state of its own, so
    unless the flag reaches `.disabled(flag)` (which announces "dimmed" and blocks a second
    submit) or an `.accessibilityValue` that reads it, a VoiceOver user gets no signal that
    anything is in flight — the control announces exactly what it announced before the tap,
    and again when the work finishes.

    Anchored on the flag itself (`isSubmitting = true` and friends) plus an async block in
    the same action body, so it only ever fires on a control that genuinely has a transient
    busy state, never on an ordinary button. A value or disabled expression this scan cannot
    read in full reports BUSY_STATE_UPDATE_UNCONFIRMED, Validate, on the same principle as
    STATE_UPDATE_UNCONFIRMED.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.strip().startswith("//") or not BUTTON_CONSTRUCT_RE.match(line):
                continue
            construct_text, window = button_construct(lines, i)
            if not window:
                continue
            flag_match = BUSY_FLAG_ASSIGN_RE.search(construct_text)
            if not flag_match or not ASYNC_BLOCK_RE.search(construct_text):
                continue  # not a busy-state control at all
            flag = flag_match.group(1)

            chain_text = "\n".join(w[1] for w in window if not w[1].strip().startswith("//"))
            state_calls = []
            for idx, w_line in window:
                if w_line.strip().startswith("//"):
                    continue
                for regex in (DISABLED_CALL_RE, ACCESSIBILITY_VALUE_CALL_RE):
                    m2 = regex.search(w_line)
                    if m2:
                        state_calls.append(extract_call_arguments(lines, idx, m2.end() - 1).strip())

            if any(references_identifier(c, flag) for c in state_calls):
                continue  # the busy flag genuinely reaches an accessibility state

            reported_index = None
            for idx, w_line in window:
                if SRC_LINE_CALL_RE.search(w_line):
                    reported_index = idx
                    break
            if reported_index is None and window and not _file_tags_itself(lines):
                reported_index = window[0][0]
            if reported_index is None:
                continue

            unresolved = [c for c in state_calls if not FLAT_STRING_ARG_RE.match(c)]
            if unresolved:
                check, severity = "BUSY_STATE_UPDATE_UNCONFIRMED", "WARN"
                detail = (
                    f"this button sets '{flag}' while async work runs, and its chain does carry state "
                    f"({', '.join(unresolved)}) — but none of it references '{flag}', and this scan cannot read "
                    f"far enough to confirm the busy state ever reaches VoiceOver; verify by hand"
                )
            else:
                check, severity = "BUSY_STATE_WITHOUT_VALUE", "FAIL"
                detail = (
                    f"this button sets '{flag}' while async work runs, but no .disabled({flag}) and no "
                    f".accessibilityValue reading '{flag}' anywhere in its chain — the spinner is the only cue, "
                    f"and a spinner is invisible to VoiceOver, so nothing announces that work started or finished"
                )

            findings.append({
                "check": check,
                "severity": severity,
                "file": path,
                "line": reported_index + 1,
                "element": flag,
                "detail": detail,
            })
    return findings


TEXTFIELD_RE = re.compile(r'\bTextField\s*\(')
ON_CHANGE_RE = re.compile(r'\.onChange\s*\(\s*of:\s*(\w+)\s*\)')
ERROR_ASSIGN_RE = re.compile(r'^\s*(\w*[Ee]rror\w*)\s*=\s*(?!=)')


def check_text_validation_state(files):
    """
    TEXT_VALIDATION_STATE_* — a TextField that validates itself (an `.onChange(of:)` that
    computes an error) without exposing the result as accessibility state. The error text
    rendered below the field is a separate element a user reaches only by swiping PAST the
    field, and the red border around it is a colour-only cue, so the field itself has to
    carry its own validity: an `.accessibilityValue` that reads the error (or the entered
    text when there is none) is what gets re-read every time focus returns to the field.

      - no `.accessibilityValue` at all → TEXT_VALIDATION_STATE_WITHOUT_VALUE, Fail.
      - a flat string literal (`.accessibilityValue("Empty")`) → the value cannot ever
        reflect either the typed text or the error, and it OVERWRITES what the field would
        otherwise have announced → TEXT_VALIDATION_STATE_INCORRECT, Fail.
      - an expression reading the bound text or the error property → correct.
      - any other expression → Validate, not a confident Fail.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.strip().startswith("//") or not TEXTFIELD_RE.search(line):
                continue
            window = modifier_chain_window(lines, i)
            chain_text = "\n".join(w[1] for w in window if not w[1].strip().startswith("//"))
            m = ON_CHANGE_RE.search(chain_text)
            if not m:
                continue  # not a self-validating field — nothing to report state about
            tracked = {m.group(1)}
            for _, w_line in window:
                m2 = ERROR_ASSIGN_RE.match(w_line)
                if m2:
                    tracked.add(m2.group(1))

            reported_index = None
            for idx, w_line in window:
                if SRC_LINE_CALL_RE.search(w_line):
                    reported_index = idx
                    break
            if reported_index is None and window and not _file_tags_itself(lines):
                reported_index = window[0][0]
            if reported_index is None:
                continue

            value_call = None
            for idx, w_line in window:
                if w_line.strip().startswith("//"):
                    continue
                m3 = ACCESSIBILITY_VALUE_CALL_RE.search(w_line)
                if m3:
                    value_call = extract_call_arguments(lines, idx, m3.end() - 1).strip()
                    break

            if value_call is None:
                check, severity = "TEXT_VALIDATION_STATE_WITHOUT_VALUE", "FAIL"
                detail = (
                    f"this field validates itself on every change of '{m.group(1)}', but has no "
                    f".accessibilityValue — the error text below it is a separate element reachable only by "
                    f"swiping past the field, so the field itself announces nothing about its own validity"
                )
            elif FLAT_STRING_ARG_RE.match(value_call):
                check, severity = "TEXT_VALIDATION_STATE_INCORRECT", "FAIL"
                detail = (
                    f"accessibilityValue is the fixed string {value_call}, which replaces what this field would "
                    f"otherwise announce and can never reflect either the entered text or the validation error "
                    f"computed from '{m.group(1)}'"
                )
            elif any(references_identifier(value_call, name) for name in tracked):
                continue  # reads the entered text and/or the error — correct
            else:
                check, severity = "TEXT_VALIDATION_STATE_UPDATE_UNCONFIRMED", "WARN"
                detail = (
                    f"accessibilityValue({value_call}) references neither '{m.group(1)}' nor the error this "
                    f"field computes from it — verify it really does announce the field's own validity"
                )

            findings.append({
                "check": check,
                "severity": severity,
                "file": path,
                "line": reported_index + 1,
                "element": m.group(1),
                "detail": detail,
            })
    return findings


def class_body_lines(lines, start_idx, max_lines=400):
    """
    Lines of the type body starting at `start_idx` (a `class X ... {` / `func f() {` line)
    through its matching closing brace, tracked by brace depth — the forward-scanning
    counterpart to `enclosing_block_lines`'s backward walk. UIKit's imperative style has no
    modifier-chain window to anchor state checks on the way `.onTapGesture` does in SwiftUI:
    a control's initial accessibility setup commonly lives in `init()` while a later action
    method updates it, so the checks that use this scan a whole type or method body rather
    than a handful of chained lines.
    """
    depth = lines[start_idx].count("{") - lines[start_idx].count("}")
    body = [(start_idx, lines[start_idx])]
    i = start_idx + 1
    while i < len(lines) and i < start_idx + max_lines and depth > 0:
        body.append((i, lines[i]))
        depth += lines[i].count("{") - lines[i].count("}")
        i += 1
    return body


UIKIT_CONTROL_CLASS_RE = re.compile(r'\bclass\s+(\w+)\s*:\s*UI(?:Control|View)\b')
# No leading-dot requirement: a UIControl subclass commonly wires its OWN action on itself
# from inside init() — `addTarget(self, action: #selector(toggle), for: .touchUpInside)`,
# implicitly `self.addTarget(...)` with Swift's optional `self.` — which has no receiver
# before the call at all, unlike `button.addTarget(...)` wiring a CHILD control.
UIKIT_ADD_TARGET_RE = re.compile(r'(?:\w+\.)?addTarget\s*\(\s*self\s*,\s*action:\s*#selector\((\w+)')
IDENT_TOGGLE_RE = re.compile(r'\b(\w+)\.toggle\(\)')
# Naming heuristic for a second level of call indirection worth flagging as unconfirmed
# rather than silently treating as a dead end — same "trust the convention, don't
# simulate the code" approach POSSIBLE_INVERTED_VALUE and PREMATURE_COMPLETION_ANNOUNCEMENT
# already use elsewhere in this file.
UPDATE_HELPER_NAME_RE = re.compile(r'update|accessib|refresh|sync', re.IGNORECASE)


def instantiation_src_lines(lines, class_name):
    """
    Every `.srcLine()`-tagged instantiation of `class_name` in this file.

    A private helper control class is commonly instantiated more than once on one screen —
    `FailChipRow` builds both the filter chip and the favourite toggle — and each instance is
    its own live element that a VoiceOver user meets separately. A finding reported at only
    the first instantiation leaves every other instance of the same broken control invisible
    in the report, so all of them are reported. (Repeated ASSIGNMENTS inside one class body
    are still collapsed to a single finding by the checks themselves — that really is one bug
    written twice.)
    """
    pattern = re.compile(r'=\s*' + re.escape(class_name) + r'\s*\(')
    found = []
    for j, line in enumerate(lines):
        if line.strip().startswith("//"):
            continue
        if pattern.search(line):
            idx = nearest_following_src_line(lines, j, max_lines=15)
            if idx is not None:
                found.append(idx)
    return found


def check_uikit_state_without_value(files):
    """
    UIKIT_STATE_WITHOUT_VALUE — the UIKit counterpart to STATE_WITHOUT_VALUE. UIKit has no
    `.onTapGesture` modifier chain to anchor on; instead a custom UIControl subclass wires
    `addTarget(self, action: #selector(someAction), for: .touchUpInside)` to a method whose
    body calls `ident.toggle()`, admitting the control's whole purpose is flipping `ident`'s
    boolean state. This scans the WHOLE class body — not a short window, which doesn't exist
    in UIKit's imperative style, since the initial accessibility setup commonly lives in
    init() while the action method updates it later — for that combination, then checks
    whether `accessibilityValue = ...`, `.selected` (trait insert/remove), or `.notEnabled`
    appears anywhere in the class at all. None anywhere means confidently missing, the same
    FAIL-level confidence STATE_WITHOUT_VALUE has and for the same reason: reading the
    source sees a conditionally-set value even when its condition is false right now, which
    a live scan of the class's OWN accessibilityValue property cannot.

    The finding is reported where the class is actually INSTANTIATED and `.srcLine()`-tagged
    (e.g. `private let disclosureRow = FailDisclosureRow(...).srcLine()` in a view
    controller), not at the type definition itself — a private helper type's own body has
    nothing for `.srcLine()` to tag, and this app's own SourceLineTagging.swift documents
    that convention (tag the property declaration, not the type).
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            m = UIKIT_CONTROL_CLASS_RE.search(line)
            if not m or line.strip().startswith("//"):
                continue
            class_name = m.group(1)
            body = class_body_lines(lines, i)
            body_text = "\n".join(w[1] for w in body if not w[1].strip().startswith("//"))

            add_target_match = UIKIT_ADD_TARGET_RE.search(body_text)
            if not add_target_match:
                continue  # no wired action at all
            action_name = add_target_match.group(1)

            action_body = None
            for idx, w_line in body:
                if re.search(r'func\s+' + re.escape(action_name) + r'\s*\(', w_line):
                    action_body = "\n".join(w2[1] for w2 in class_body_lines(lines, idx))
                    break
            if action_body is None:
                continue  # couldn't locate the wired method's own body

            toggle_match = IDENT_TOGGLE_RE.search(action_body)
            if not toggle_match:
                continue  # this action doesn't toggle a boolean — not this check's shape

            if re.search(r'\baccessibilityValue\s*=', body_text):
                continue
            if ".selected" in body_text or ".notEnabled" in body_text:
                continue

            for report_index in instantiation_src_lines(lines, class_name):
                findings.append({
                    "check": "UIKIT_STATE_WITHOUT_VALUE",
                    "severity": "FAIL",
                    "file": path,
                    "line": report_index + 1,
                    "element": toggle_match.group(1),
                    "detail": f"this control's own action ({action_name}) toggles '{toggle_match.group(1)}', but no accessibilityValue / .selected / .notEnabled anywhere in {class_name} communicates that state to VoiceOver",
                })
    return findings


def check_uikit_state_not_updated_on_interaction(files):
    """
    UIKIT_STATE_NOT_UPDATED_ON_INTERACTION — the UIKit counterpart to
    STATE_NOT_UPDATED_ON_INTERACTION, and the broader sibling of
    UIKIT_STATE_WITHOUT_VALUE: that check requires NO accessibility state-setting code
    anywhere in the class; this one requires the OPPOSITE precondition — the class DOES set
    accessibilityValue/.selected/.notEnabled somewhere (commonly in init(), setting the
    control's initial appearance) — but the wired action method itself contains NONE of
    that. UIKit's imperative style makes this a distinct, common bug shape a modifier-chain
    check can't see: `accessibilityValue = "Not checked"` set once in init and never touched
    again in toggle() looks, from a live scan at any single moment, identical to a correctly
    wired control that simply hasn't been tapped yet — reading the source is what shows the
    action method never updates it at all, no matter how many times the control is tapped.

    Follows exactly one level of call indirection (the action method delegating the real
    update to a helper, e.g. `toggle() { isChecked.toggle(); updateAccessibility() }` — an
    idiomatic refactor, confirmed on AccessibleStatePassUIKit.swift's own PassDisclosureRow).
    If that ONE helper still doesn't touch accessibility state itself, but its own body
    delegates further to something with an update/accessibility/refresh/sync-sounding name
    this check does not also open — a second level of indirection — that further call may
    well be exactly where the real update happens; confidently asserting FAIL past what was
    actually read would risk the same kind of false positive the one-level-indirection fix
    itself was added to prevent. That case reports UIKIT_STATE_UPDATE_UNCONFIRMED, VALIDATE,
    instead — "verify by hand" rather than "this is wrong." Only a genuine dead end — no
    state-update code anywhere reachable within what this check actually opens — stays FAIL.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            m = UIKIT_CONTROL_CLASS_RE.search(line)
            if not m or line.strip().startswith("//"):
                continue
            class_name = m.group(1)
            body = class_body_lines(lines, i)
            body_text = "\n".join(w[1] for w in body if not w[1].strip().startswith("//"))

            add_target_match = UIKIT_ADD_TARGET_RE.search(body_text)
            if not add_target_match:
                continue
            action_name = add_target_match.group(1)

            action_body = None
            for idx, w_line in body:
                if re.search(r'func\s+' + re.escape(action_name) + r'\s*\(', w_line):
                    action_body = "\n".join(w2[1] for w2 in class_body_lines(lines, idx))
                    break
            if action_body is None:
                continue

            toggle_match = IDENT_TOGGLE_RE.search(action_body)
            if not toggle_match:
                continue

            class_has_state_update = (
                re.search(r'\baccessibilityValue\s*=', body_text)
                or ".selected" in body_text or ".notEnabled" in body_text
            )
            if not class_has_state_update:
                continue  # nothing anywhere — UIKIT_STATE_WITHOUT_VALUE's territory

            action_has_state_update = (
                re.search(r'\baccessibilityValue\s*=', action_body)
                or ".selected" in action_body or ".notEnabled" in action_body
            )
            inconclusive = False
            if not action_has_state_update:
                # One level of call indirection: delegating the actual update to a
                # dedicated helper (`toggle() { ...; updateAccessibility() }`) is an
                # idiomatic, common refactor, not a defect — confirmed on
                # AccessibleStatePassUIKit.swift's own PassDisclosureRow, which does
                # exactly this and must not be flagged.
                for called_name in set(re.findall(r'\b(\w+)\(\)', action_body)):
                    if called_name == action_name:
                        continue
                    for idx2, w_line2 in body:
                        if re.search(r'func\s+' + re.escape(called_name) + r'\s*\(', w_line2):
                            helper_body = "\n".join(w3[1] for w3 in class_body_lines(lines, idx2))
                            if (re.search(r'\baccessibilityValue\s*=', helper_body)
                                    or ".selected" in helper_body or ".notEnabled" in helper_body):
                                action_has_state_update = True
                            elif UPDATE_HELPER_NAME_RE.search(
                                " ".join(re.findall(r'\b(\w+)\(\)', helper_body))
                            ):
                                # The helper itself delegates further, to something
                                # named like an update/accessibility/refresh/sync
                                # step this check does not also open — a second level
                                # of indirection that may well be where the real
                                # update lives. Not confidently missing; verify by hand.
                                inconclusive = True
                            break
                    if action_has_state_update:
                        break
            if action_has_state_update:
                continue  # the action (directly or via a called helper) keeps it in sync

            for report_index in instantiation_src_lines(lines, class_name):
                findings.append({
                    "check": "UIKIT_STATE_UPDATE_UNCONFIRMED" if inconclusive else "UIKIT_STATE_NOT_UPDATED_ON_INTERACTION",
                    "severity": "WARN" if inconclusive else "FAIL",
                    "file": path,
                    "line": report_index + 1,
                    "element": toggle_match.group(1),
                    "detail": (
                        f"this control's own action ({action_name}) toggles '{toggle_match.group(1)}', but this scan could not confirm whether the state update actually happens — the update path goes through more than one level of helper calls, past what this check follows; verify manually that VoiceOver's announced state changes when the control is tapped"
                        if inconclusive else
                        f"this control's own action ({action_name}) toggles '{toggle_match.group(1)}', but never updates accessibilityValue / .selected / .notEnabled itself — {class_name} sets its accessibility state elsewhere (typically init) and never refreshes it on interaction, so VoiceOver keeps announcing the original state no matter how many times the control is tapped"
                    ),
                })
    return findings


def check_possible_inverted_value(files):
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.strip().startswith("//"):
                continue
            m = VALUE_TERNARY_RE.search(line)
            if not m:
                continue
            ident, true_str, false_str = m.group(1), m.group(2), m.group(3)
            if NEGATION_RE.search(ident):
                continue  # the boolean's own name already encodes negation — too ambiguous to guess
            # Only the TRUE branch reading negative is suspicious: a well-named boolean
            # being true corresponds to a positive outcome essentially always, so a
            # NEGATIVE string on the false branch (`agreedToTerms ? "Checked" : "Not
            # checked"`) is the normal, correct shape — checked here first with
            # `continue` was the original bug: it flagged that normal shape too, since
            # it only tested for asymmetry in EITHER direction rather than specifically
            # this one.
            true_neg = bool(NEGATION_RE.search(true_str))
            false_neg = bool(NEGATION_RE.search(false_str))
            if not (true_neg and not false_neg):
                continue

            reported_index = nearest_following_src_line(lines, i)
            if reported_index is None:
                continue  # no confirmed anchor — do not guess at an unverified line
            findings.append({
                "check": "POSSIBLE_INVERTED_VALUE",
                "severity": "WARN",
                "file": path,
                "line": reported_index + 1,
                "element": ident,
                "detail": f"accessibilityValue reads \"{true_str}\" when {ident} is true and \"{false_str}\" when false — verify the branches are not swapped (heuristic: manual confirmation needed)",
            })
    return findings


UIKIT_VALUE_TERNARY_RE = re.compile(r'\baccessibilityValue\s*=\s*(\w+)\s*\?\s*"([^"]*)"\s*:\s*"([^"]*)"')


def check_uikit_possible_inverted_value(files):
    """
    UIKIT_POSSIBLE_INVERTED_VALUE — the UIKit counterpart to POSSIBLE_INVERTED_VALUE, same
    wording heuristic (a TRUE branch that reads negative while the FALSE branch does not is
    consistent with the two branches being swapped, e.g. `isChecked ? "Not checked" :
    "Checked"`), applied to a plain `accessibilityValue = ident ? "..." : "..."` assignment
    instead of a SwiftUI `.accessibilityValue(...)` modifier call.

    UIKit's imperative style commonly repeats the identical assignment in two places — once
    in init() for the starting appearance, once in the action method that updates it — which
    is a DIFFERENT control shape from UIKIT_STATE_NOT_UPDATED_ON_INTERACTION's territory (that
    check fires when the action method DOESN'T repeat it; this one fires on the wording of
    whatever assignment IS there, however many times it appears). Scans the whole class body
    and reports at most once per class — the first matching assignment found — since a second,
    later occurrence of the exact same ternary is the same bug already reported, not a second
    one.

    Same confidence caveat as the SwiftUI version: a heuristic guess about wording. It is
    routed to BB60045 ("Incorrect State value provided") alongside the flat-literal check,
    since "a value is present but wrong" is one bucket regardless of how the wrongness was
    established — but the wording guess is what it is, so expect the occasional
    correct-but-oddly-worded control to land here.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            m = UIKIT_CONTROL_CLASS_RE.search(line)
            if not m or line.strip().startswith("//"):
                continue
            class_name = m.group(1)
            body = class_body_lines(lines, i)

            found = None
            for idx, w_line in body:
                if w_line.strip().startswith("//"):
                    continue
                m2 = UIKIT_VALUE_TERNARY_RE.search(w_line)
                if not m2:
                    continue
                ident, true_str, false_str = m2.group(1), m2.group(2), m2.group(3)
                if NEGATION_RE.search(ident):
                    continue  # the boolean's own name already encodes negation — too ambiguous to guess
                true_neg = bool(NEGATION_RE.search(true_str))
                false_neg = bool(NEGATION_RE.search(false_str))
                if not (true_neg and not false_neg):
                    continue
                found = (ident, true_str, false_str)
                break
            if found is None:
                continue
            ident, true_str, false_str = found

            for report_index in instantiation_src_lines(lines, class_name):
                findings.append({
                    "check": "UIKIT_POSSIBLE_INVERTED_VALUE",
                    "severity": "WARN",
                    "file": path,
                    "line": report_index + 1,
                    "element": ident,
                    "detail": f"accessibilityValue reads \"{true_str}\" when {ident} is true and \"{false_str}\" when false — verify the branches are not swapped (heuristic: manual confirmation needed)",
                })
    return findings


NATIVE_SWITCH_DECL_RE = re.compile(r'\b(?:private\s+)?(?:let|var)\s+(\w+)\s*=\s*UISwitch\s*\(')


def check_uikit_native_switch_state(files):
    """
    File-level counterpart to UIKIT_STATE_WITHOUT_VALUE/UIKIT_STATE_NOT_UPDATED_ON_
    INTERACTION/UIKIT_POSSIBLE_INVERTED_VALUE, for a native UISwitch used directly as a
    view-controller property instead of wrapped in a custom UIControl subclass — there is
    no class body for those checks to scan here, since the wiring and any manual override
    live in the view controller's own methods (`buildLayout()`, an `@objc` action).

    UISwitch already reports its own on/off state to VoiceOver automatically, so this
    check has nothing to say about a switch nobody has touched — it only fires once a
    developer has manually assigned `switchProperty.accessibilityValue = ...` somewhere,
    which REPLACES that automatic value, and only when the override itself is then
    provably wrong: never touched again by the switch's own valueChanged action (Fail,
    "doesn't update" — BB60053), or updated every time but with inverted wording (Warn,
    "possibly wrong" — folds into BB60045 same as UIKIT_POSSIBLE_INVERTED_VALUE).

    Deliberately scoped to UISwitch only, not UISlider/UIStepper/UISegmentedControl/
    UIPageControl/UIProgressView/UIActivityIndicatorView: those controls' state is not a
    boolean toggle, so they are not this ruleset's shape at all (see the module doc
    comment on why the toggle-shaped state rules don't extend to them).
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.strip().startswith("//"):
                continue
            m = NATIVE_SWITCH_DECL_RE.search(line)
            if not m:
                continue
            prop = m.group(1)

            value_re = re.compile(r'\b' + re.escape(prop) + r'\.accessibilityValue\s*=\s*(.+?)\s*$')
            add_target_re = re.compile(r'\b' + re.escape(prop) + r'\.addTarget\s*\(\s*self\s*,\s*action:\s*#selector\((\w+)')

            value_assignments = []
            action_name = None
            for j, line2 in enumerate(lines):
                if line2.strip().startswith("//"):
                    continue
                m2 = value_re.search(line2)
                if m2:
                    value_assignments.append(m2.group(1).strip())
                m3 = add_target_re.search(line2)
                if m3:
                    action_name = m3.group(1)

            if not value_assignments or action_name is None:
                continue  # no manual override, or no traceable wiring — nothing to say

            action_body = None
            for idx, line2 in enumerate(lines):
                if re.search(r'func\s+' + re.escape(action_name) + r'\s*\(', line2):
                    action_body = "\n".join(w[1] for w in class_body_lines(lines, idx))
                    break
            if action_body is None:
                continue

            reported_index = nearest_following_src_line(lines, i)
            if reported_index is None:
                continue  # no confirmed anchor — do not guess at an unverified line

            action_updates_it = bool(re.search(r'\b' + re.escape(prop) + r'\.accessibilityValue\s*=', action_body))
            if not action_updates_it:
                findings.append({
                    "check": "UIKIT_NATIVE_STATE_NOT_UPDATED_ON_INTERACTION",
                    "severity": "FAIL",
                    "file": path,
                    "line": reported_index + 1,
                    "element": prop,
                    "detail": f"{prop}.accessibilityValue is set, but its own valueChanged action ({action_name}) never updates it again — VoiceOver keeps announcing the value it had when this line first ran, no matter how many times the switch is flipped",
                })
                continue

            for rhs in value_assignments:
                m4 = (re.match(r'\w+\.isOn\s*\?\s*"([^"]*)"\s*:\s*"([^"]*)"', rhs)
                      or re.match(r'\w+\s*\?\s*"([^"]*)"\s*:\s*"([^"]*)"', rhs))
                if not m4:
                    continue
                true_str, false_str = m4.group(1), m4.group(2)
                if NEGATION_RE.search(true_str) and not NEGATION_RE.search(false_str):
                    findings.append({
                        "check": "UIKIT_NATIVE_POSSIBLE_INVERTED_VALUE",
                        "severity": "WARN",
                        "file": path,
                        "line": reported_index + 1,
                        "element": prop,
                        "detail": f"{prop}.accessibilityValue reads \"{true_str}\" when on and \"{false_str}\" when off — verify the branches are not swapped (heuristic: manual confirmation needed)",
                    })
                break
    return findings


SIBLING_LOOP_RE = re.compile(r'^\s*for\s*\(\s*(\w+)\s*,\s*\w+\s*\)\s+in\s+(\w+)\.enumerated\(\)\s*\{')
SELECTOR_WIRING_RE = re.compile(r'action:\s*#selector\((\w+)')
CLOSURE_CALL_RE = re.compile(r'self\??\.?\s*\??\.(\w+)\s*\(')
SELECTION_MUTATION_RE = re.compile(r'\b(selected\w*)\s*(?:=\s*(?!=)|\.(?:insert|remove|removeAll|formUnion|toggle)\s*\()')
TRAITS_ASSIGN_RE = re.compile(r'\b\w+\.accessibilityTraits\s*=\s*(.+?)\s*(?://.*)?$')
HIDDEN_FROM_TREE_RE = re.compile(r'\b(\w+)\.isAccessibilityElement\s*=\s*false')


def method_body_text(lines, name):
    """Body text of `func name(...)` anywhere in the file, or None."""
    for idx, line in enumerate(lines):
        if re.search(r'func\s+' + re.escape(name) + r'\s*\(', line):
            return "\n".join(w[1] for w in class_body_lines(lines, idx) if not w[1].strip().startswith("//")), idx
    return None, None


def trait_updates_in(lines, body_text, body_idx, prop):
    """
    (has_tracking_ternary, flat_values) for every `x.accessibilityTraits = ...` assignment in
    `body_text`: whether any of them is a ternary whose condition tracks `prop` — directly or
    through one local `let` alias, which is how correct UIKit code reads
    (`let isSelected = index == selectedShippingOption` / `row.accessibilityTraits = isSelected
    ? [.button, .selected] : .button`) — plus the raw text of any unconditional ones.
    """
    has_tracking_ternary = False
    flat_values = []
    for offset, line in enumerate(body_text.splitlines()):
        m = TRAITS_ASSIGN_RE.search(line)
        if not m:
            continue
        value = m.group(1).strip()
        if "?" not in value:
            flat_values.append(value)
            continue
        condition = value.split("?", 1)[0].strip()
        anchor = (body_idx or 0) + offset
        linked = {prop} | resolve_local_aliases(lines, anchor, prop)
        if any(references_identifier(condition, name) for name in linked):
            has_tracking_ternary = True
    return has_tracking_ternary, flat_values


def check_uikit_selection_state(files):
    """
    UIKIT_SELECTION_STATE_* — the UIKit counterpart to SELECTION_STATE_*, for a group of
    sibling rows/buttons built in a `for (index, item) in items.enumerated()` loop inside a
    view controller. None of the existing UIKit state checks can see these: they all anchor
    on `UIKIT_CONTROL_CLASS_RE` (a standalone `class X: UIControl`), and a loop-built row has
    no class of its own — its construction, its `#selector` wiring, and whatever refreshes
    its traits are three separate places in the enclosing view controller.

    The loop itself is the anchor, since it is what makes these siblings a group and what
    carries the `.srcLine()` tag they all share. From there:
      - the loop's wiring (`action: #selector(name)`, or an `addAction` closure calling a
        method) leads to the handler, and the handler's own `selectedX = ...` /
        `selectedX.insert(...)` names the property that records the selection;
      - trait updates are then looked for in the loop body, the handler, and one level of
        helper call from the handler (`shippingRowTapped` -> `refreshShippingRows`) — the
        same single-hop budget check_uikit_state_not_updated_on_interaction already spends.

    Outcomes mirror the SwiftUI selection check exactly: a ternary tracking the selection
    property (directly or via one local alias) is correct; an unconditional `.selected` on
    every sibling is INCORRECT; no `.selected` anywhere — including a row deliberately
    removed from the tree with `isAccessibilityElement = false` — is WITHOUT_VALUE; and a
    ternary this scan cannot resolve is UNCONFIRMED rather than a guessed Fail.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            m = SIBLING_LOOP_RE.match(line)
            if not m or line.strip().startswith("//"):
                continue
            loop = class_body_lines(lines, i, max_lines=40)
            loop_text = "\n".join(w[1] for w in loop if not w[1].strip().startswith("//"))

            report_index = None
            for idx, w_line in loop:
                if SRC_LINE_CALL_RE.search(w_line):
                    report_index = idx
                    break
            if report_index is None:
                continue  # not an element-building loop (a refresh loop, say) — nothing to tag

            handler = None
            m2 = SELECTOR_WIRING_RE.search(loop_text)
            if m2:
                handler = m2.group(1)
            else:
                for m3 in CLOSURE_CALL_RE.finditer(loop_text):
                    candidate, _ = method_body_text(lines, m3.group(1))
                    if candidate and SELECTION_MUTATION_RE.search(candidate):
                        handler = m3.group(1)
                        break
            if handler is None:
                continue

            handler_text, handler_idx = method_body_text(lines, handler)
            if handler_text is None:
                continue
            m4 = SELECTION_MUTATION_RE.search(handler_text)
            if not m4:
                continue  # this loop's handler records no selection — not this check's shape
            prop = m4.group(1)

            tracking, flats = trait_updates_in(lines, loop_text, i, prop)
            t2, f2 = trait_updates_in(lines, handler_text, handler_idx, prop)
            tracking, flats = tracking or t2, flats + f2
            for m5 in set(CLOSURE_CALL_RE.findall(handler_text)) | set(re.findall(r'\b(\w+)\(\)', handler_text)):
                if m5 == handler:
                    continue
                helper_text, helper_idx = method_body_text(lines, m5)
                if helper_text is None:
                    continue
                t3, f3 = trait_updates_in(lines, helper_text, helper_idx, prop)
                tracking, flats = tracking or t3, flats + f3
            if tracking:
                continue  # exactly one sibling carries .selected, and it follows the selection

            hidden = HIDDEN_FROM_TREE_RE.search(loop_text)
            selected_flats = [v for v in flats if ".selected" in v]
            if selected_flats:
                check, severity = "UIKIT_SELECTION_STATE_INCORRECT", "FAIL"
                detail = (
                    f"accessibilityTraits = {selected_flats[0]} is applied unconditionally to every sibling this "
                    f"loop builds, while tapping one records a single current selection in '{prop}' — the whole "
                    f"group is announced as selected at once, which is not a state it can ever actually be in"
                )
            elif hidden:
                check, severity = "UIKIT_SELECTION_STATE_WITHOUT_VALUE", "FAIL"
                detail = (
                    f"these rows record the current selection in '{prop}', but each one is built with "
                    f"isAccessibilityElement = false — the row never becomes an element at all, so its selected "
                    f"state has nowhere to live and splinters into an unlabeled checkmark image"
                )
            elif flats:
                check, severity = "UIKIT_SELECTION_STATE_WITHOUT_VALUE", "FAIL"
                detail = (
                    f"accessibilityTraits = {flats[0]} is unconditional and carries no .selected, while tapping "
                    f"one of these siblings records the current selection in '{prop}' — every option is announced "
                    f"identically, so which one is chosen is unknowable"
                )
            else:
                check, severity = "UIKIT_SELECTION_STATE_WITHOUT_VALUE", "FAIL"
                detail = (
                    f"tapping one of these siblings records the current selection in '{prop}', but neither the "
                    f"loop that builds them, nor the handler, nor any helper it calls ever sets .selected on one"
                )

            findings.append({
                "check": check,
                "severity": severity,
                "file": path,
                "line": report_index + 1,
                "element": prop,
                "detail": detail,
            })
    return findings


# Anchored at class-member indentation (at most 4 spaces in this codebase's style) so a
# loop-local `let button = UIButton(...)` built inside a selection group — whose state is
# the selection check's business, not a standalone toggle's — is never mistaken for a
# view-controller property. Without the indentation bound, one shared local name ("button")
# collects every trait assignment in the whole file, including the Pass tier's correct
# conditional one, and reports it as a defect.
UIBUTTON_DECL_RE = re.compile(r'^ {0,4}(?:private\s+)?(?:let|var)\s+(\w+)\s*=\s*UIButton\s*\(')


def strip_line_comment(line):
    """
    Line text with any trailing `// ...` comment removed (a `://` scheme is left alone).
    Necessary wherever a check searches for a token like `.selected`: this codebase
    annotates its own intentional defects in trailing comments ("Bug: .selected never
    added"), and a search over raw lines reads that prose as code.
    """
    for m in re.finditer(r'//', line):
        if m.start() == 0 or line[m.start() - 1] != ':':
            return line[:m.start()]
    return line


def check_uikit_disabled_state_incorrect(files):
    """
    UIKIT_DISABLED_STATE_INCORRECT — a UIButton carrying a hand-written `.notEnabled` trait
    while `isEnabled` is never actually set to false. UIKit derives `.notEnabled` from the
    real `isEnabled` property for free, so writing the trait by hand can only ever
    contradict it: the button is focusable, activatable and does real work, but VoiceOver
    announces it as dimmed, so a user skips a control that actually works.

    The reverse (a genuinely disabled `isEnabled = false` with no manual trait) is the
    correct pattern and must not fire. This deliberately says nothing about a button that
    is merely dimmed with `alpha` and never disabled: an alpha value carries no intent this
    scan can read — plenty of controls are translucent for unrelated visual reasons — so
    that shape is left to a human, the same way DISABLED_STATE_WITHOUT_VALUE's SwiftUI
    counterpart declines to guess from an empty action body alone.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            m = UIBUTTON_DECL_RE.search(line)
            if not m or line.strip().startswith("//"):
                continue
            prop = m.group(1)
            trait_line = None
            for j, line2 in enumerate(lines):
                if line2.strip().startswith("//"):
                    continue
                if re.search(r'\b' + re.escape(prop) + r'\.accessibilityTraits\b', line2) and ".notEnabled" in line2:
                    trait_line = line2.strip()
                    break
            if trait_line is None:
                continue
            if re.search(r'\b' + re.escape(prop) + r'\.isEnabled\s*=\s*false', text):
                continue  # genuinely disabled — the trait agrees with reality

            report_index = nearest_following_src_line(lines, i, max_lines=3)
            if report_index is None:
                continue

            findings.append({
                "check": "UIKIT_DISABLED_STATE_INCORRECT",
                "severity": "FAIL",
                "file": path,
                "line": report_index + 1,
                "element": prop,
                "detail": (
                    f"{prop} is announced as dimmed by a hand-written trait ({trait_line}) even though its "
                    f"isEnabled is never set to false — the button is fully enabled and functional, so VoiceOver "
                    f"users are told to skip a control that works"
                ),
            })
    return findings


ADJUSTABLE_TRAIT_RE = re.compile(r'\b(\w+)\.accessibilityTraits\s*(?:=\s*\.adjustable|\.insert\s*\(\s*\.adjustable)')


def check_uikit_adjustable_state(files):
    """
    UIKIT_ADJUSTABLE_STATE_* — a control that declares `.adjustable` (VoiceOver then offers
    swipe up/down to change it) without a value that follows what those swipes do. The trait
    is a promise about a RANGE of values, so it is only meaningful alongside an
    accessibilityValue that changes:
      - no accessibilityValue assigned anywhere → WITHOUT_VALUE, Fail. The swipe gesture is
        offered and the current position is never announced.
      - only flat string literals assigned → INCORRECT, Fail. `"5 out of 5 stars"` written
        once cannot track a rating that moves, and reads as wrong from the first focus.
      - an interpolated value (`"\\(view.rating) out of \\(view.maximumRating) stars"`) →
        correct: it is re-derived from the live properties every time it is assigned.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        seen = set()
        for i, line in enumerate(lines):
            m = ADJUSTABLE_TRAIT_RE.search(line)
            if not m or line.strip().startswith("//"):
                continue
            prop = m.group(1)
            if prop in seen:
                continue
            seen.add(prop)

            assignments = [
                m2.group(1).strip()
                for m2 in (re.search(r'\b' + re.escape(prop) + r'\.accessibilityValue\s*=\s*(.+?)\s*$', l)
                           for l in lines if not l.strip().startswith("//"))
                if m2
            ]
            if any("\\(" in a for a in assignments):
                continue  # re-derived from live properties on every assignment

            decl_index = None
            for j, line2 in enumerate(lines):
                if re.search(r'\b(?:let|var)\s+' + re.escape(prop) + r'\s*=', line2):
                    decl_index = j
                    break
            report_index = nearest_following_src_line(lines, decl_index, max_lines=3) if decl_index is not None else None
            if report_index is None:
                continue

            if not assignments:
                check, detail = (
                    "UIKIT_ADJUSTABLE_STATE_WITHOUT_VALUE",
                    f"{prop} is marked .adjustable, so VoiceOver offers swipe up/down to change it, but no "
                    f"accessibilityValue is ever assigned — the gesture is advertised and the current value is "
                    f"never announced",
                )
            else:
                check, detail = (
                    "UIKIT_ADJUSTABLE_STATE_INCORRECT",
                    f"{prop} is marked .adjustable but its accessibilityValue is only ever the fixed string "
                    f"{assignments[0]} — it cannot track a value the user is invited to adjust, so it is wrong "
                    f"from the first focus rather than merely absent",
                )

            findings.append({
                "check": check,
                "severity": "FAIL",
                "file": path,
                "line": report_index + 1,
                "element": prop,
                "detail": detail,
            })
    return findings


NATIVE_STATEFUL_DECL_RE = re.compile(
    r'\b(?:private\s+)?(?:let|var)\s+(\w+)\s*=\s*(UISlider|UIStepper|UISegmentedControl|UIPageControl|UIProgressView|UIActivityIndicatorView)\s*\('
)


def check_uikit_native_control_state(files):
    """
    UIKIT_NATIVE_RANGE_STATE_* / UIKIT_NATIVE_ACTIVITY_STATE_* — the non-boolean native
    controls check_uikit_native_switch_state deliberately left alone, on the same principle
    it applies to UISwitch: these controls announce their own state correctly for free, so
    there is nothing to say about one nobody has touched. What IS reportable is a manual
    `accessibilityValue` override, which REPLACES that live value with a string that then
    has to be maintained by hand — and in every case here, is not:

      - `isAccessibilityElement = false` on a stateful control → WITHOUT_VALUE, Fail. The
        element carrying the value is gone from the tree, so there is nothing to announce
        and no way to adjust it.
      - a manual value that no handler refreshes — either because the control's own
        `.valueChanged` action never touches it, or because no action is wired at all →
        NOT_UPDATED_ON_INTERACTION, Fail. Dragging the slider to 90% still announces the
        50% captured when that line first ran.
      - no manual value at all → correct, and reported as nothing.

    UIActivityIndicatorView is the one exception to that last rule: a spinner is purely
    visual and carries no automatic state whatsoever, so having no value is itself the
    defect (WITHOUT_VALUE) rather than the correct default. Its "interaction" is also
    indirect — a separate button starts and stops it — so its handler is found by looking
    for the closure that references the indicator, not one wired to the indicator itself.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            m = NATIVE_STATEFUL_DECL_RE.search(line)
            if not m or line.strip().startswith("//"):
                continue
            prop, kind = m.group(1), m.group(2)
            is_activity = kind == "UIActivityIndicatorView"
            family = "ACTIVITY" if is_activity else "RANGE"

            report_index = nearest_following_src_line(lines, i, max_lines=3)
            if report_index is None:
                continue

            code = "\n".join(l for l in lines if not l.strip().startswith("//"))
            hidden = re.search(r'\b' + re.escape(prop) + r'\.isAccessibilityElement\s*=\s*false', code)
            assigns_value = re.search(r'\b' + re.escape(prop) + r'\.accessibilityValue\s*=', code)

            if hidden:
                findings.append({
                    "check": f"UIKIT_NATIVE_{family}_STATE_WITHOUT_VALUE",
                    "severity": "FAIL",
                    "file": path,
                    "line": report_index + 1,
                    "element": prop,
                    "detail": (
                        f"{prop} is a {kind}, whose current value VoiceOver would announce and let the user adjust "
                        f"for free, but isAccessibilityElement = false removes it from the tree entirely — the "
                        f"state has no element to live on and the control cannot be reached at all"
                    ),
                })
                continue

            if not assigns_value:
                if not is_activity:
                    continue  # relies on the live native value — correct, nothing to report
                findings.append({
                    "check": "UIKIT_NATIVE_ACTIVITY_STATE_WITHOUT_VALUE",
                    "severity": "FAIL",
                    "file": path,
                    "line": report_index + 1,
                    "element": prop,
                    "detail": (
                        f"{prop} is a UIActivityIndicatorView — a purely visual busy state with no automatic "
                        f"accessibility value of its own — and nothing here gives it one, so a VoiceOver user "
                        f"hears nothing start and nothing finish"
                    ),
                })
                continue

            handler_bodies = []
            for j, line2 in enumerate(lines):
                if line2.strip().startswith("//"):
                    continue
                m2 = re.search(r'\b' + re.escape(prop) + r'\.addTarget\s*\(\s*self\s*,\s*action:\s*#selector\((\w+)', line2)
                if m2:
                    body, _ = method_body_text(lines, m2.group(1))
                    if body:
                        handler_bodies.append(body)
                if re.search(r'\baddAction\s*\(\s*UIAction\s*\{', line2):
                    closure = "\n".join(w[1] for w in class_body_lines(lines, j, max_lines=30)
                                        if not w[1].strip().startswith("//"))
                    if re.search(r'\b' + re.escape(prop) + r'\b', closure):
                        handler_bodies.append(closure)
                        for name in set(re.findall(r'\.(\w+)\s*\(', closure)):
                            helper, _ = method_body_text(lines, name)
                            if helper:
                                handler_bodies.append(helper)

            if any(re.search(r'\b' + re.escape(prop) + r'\.accessibilityValue\s*=', b) for b in handler_bodies):
                continue  # an interaction path does refresh it

            findings.append({
                "check": f"UIKIT_NATIVE_{family}_STATE_NOT_UPDATED_ON_INTERACTION",
                "severity": "FAIL",
                "file": path,
                "line": report_index + 1,
                "element": prop,
                "detail": (
                    f"{prop}.accessibilityValue is assigned by hand, which replaces the live value this {kind} "
                    f"would otherwise announce, and "
                    + ("no interaction path ever assigns it again"
                       if handler_bodies else "no action is wired to this control at all")
                    + " — VoiceOver keeps announcing the value captured when that line first ran, however far the "
                      "real state moves"
                ),
            })
    return findings


def check_uikit_native_toggle_button_state(files):
    """
    UIKIT_NATIVE_TOGGLE_STATE_* — a UIButton used as an on/off toggle. UIKit gives `.selected`
    for free from the REAL `isSelected` property, so the only correct way to build one is to
    flip that property; the two ways to get it wrong are both here:

      - the action flips a private shadow Bool (and swaps an image) while `isSelected` is
        never touched → WITHOUT_VALUE, Fail. The star visibly fills and VoiceOver announces
        exactly the same thing in both states.
      - the action toggles nothing at all, while `.selected` is written into
        accessibilityTraits by hand → INCORRECT, Fail. The trait is permanently on, so an
        empty star is announced as selected forever.

    A button whose action toggles its own `isSelected` is the correct pattern and reports
    nothing. Buttons that are not toggles at all (no `.toggle()` anywhere in their action,
    no hand-written `.selected`) are outside this check's shape and also report nothing.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            m = UIBUTTON_DECL_RE.search(line)
            if not m or line.strip().startswith("//"):
                continue
            prop = m.group(1)

            closure = None
            for j, line2 in enumerate(lines):
                if line2.strip().startswith("//"):
                    continue
                if re.search(r'\b' + re.escape(prop) + r'\.addAction\s*\(\s*UIAction\s*\{', line2):
                    closure = "\n".join(w[1] for w in class_body_lines(lines, j, max_lines=30)
                                        if not w[1].strip().startswith("//"))
                    break
            if closure is None:
                continue

            code = "\n".join(strip_line_comment(l) for l in lines if not l.strip().startswith("//"))
            if re.search(r'\b' + re.escape(prop) + r'\.isSelected\b', closure):
                continue  # flips the real property — .selected comes for free

            report_index = nearest_following_src_line(lines, i, max_lines=3)
            if report_index is None:
                continue

            shadow = IDENT_TOGGLE_RE.search(closure)
            manual_selected = re.search(
                r'\b' + re.escape(prop) + r'\.accessibilityTraits\s*=\s*([^?\n]*\.selected[^?\n]*?)\s*$',
                code, re.MULTILINE,
            )
            if shadow:
                if re.search(r'\b' + re.escape(prop) + r'\.(?:isSelected|accessibilityTraits)\b', code):
                    continue  # state reaches the button some other way — not confidently missing
                findings.append({
                    "check": "UIKIT_NATIVE_TOGGLE_STATE_WITHOUT_VALUE",
                    "severity": "FAIL",
                    "file": path,
                    "line": report_index + 1,
                    "element": prop,
                    "detail": (
                        f"{prop} is toggled by flipping '{shadow.group(1)}' and swapping its image, but its own "
                        f"isSelected is never set — UIKit derives the .selected trait from that property, so "
                        f"VoiceOver announces this button identically whether it is on or off"
                    ),
                })
            elif manual_selected:
                findings.append({
                    "check": "UIKIT_NATIVE_TOGGLE_STATE_INCORRECT",
                    "severity": "FAIL",
                    "file": path,
                    "line": report_index + 1,
                    "element": prop,
                    "detail": (
                        f"{prop}.accessibilityTraits is given .selected by hand ({manual_selected.group(1)}) while "
                        f"its action toggles nothing at all — the trait is permanently on, so this button is "
                        f"announced as selected in a state it is never actually in"
                    ),
                })
    return findings


SWIFTUI_STATE_WIRING = (
    (ACCESSIBILITY_VALUE_CALL_RE.pattern, "an accessibilityValue"),
    (r'\.isSelected', "the .isSelected trait"),
    (r'\.notEnabled', "the .notEnabled trait"),
    (r'\.disabled\s*\(', "a .disabled(…) modifier"),
    (r'\.isAdjustable', "the .isAdjustable trait"),
)


def describe_wiring(chain_text, table):
    """Human-readable list of the state-communicating calls present in `chain_text`."""
    found = [label for pattern, label in table if re.search(pattern, chain_text)]
    if not found:
        return None
    if len(found) == 1:
        return found[0]
    return ", ".join(found[:-1]) + " and " + found[-1]


def check_state_update_verify(files):
    """
    STATE_UPDATE_VERIFY — the positive counterpart to every check above: a control whose
    state IS wired, with no defect any of them can prove. Source analysis has now said
    everything it can about it, and what remains is the one thing only a person can do —
    use the control and confirm VoiceOver's announcement actually changes.

    This is the same manual-confirmation tier TAP_ROLE_PRESENT already occupies for roles
    ("carries a discrete role and a real action — confirm the chosen role fits"), applied to
    state. It matters most where the source looks perfect: a value ternary reading the right
    property still cannot show that the property is bound to the control the user touches, an
    `.isSelected` on a re-rendered row cannot show the row is the one that re-renders, and a
    native control's automatic value cannot show anything is driving the real property at all.

    Deliberately reported for EVERY correctly-wired control rather than a sample: a Validate
    row that appears only sometimes is worse than useless in a report, because its absence
    then means either "correct" or "not looked at" and there is no way to tell which.

    Findings here are suppressed for any element that already carries a state DEFECT — see
    `resolve_state_verify_findings`, which drops them rather than letting a control report
    both "this is broken" and "confirm this works".
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        seen = set()

        def add(report_index, element, wiring):
            if report_index is None or report_index in seen:
                return
            seen.add(report_index)
            findings.append({
                "check": "STATE_UPDATE_VERIFY",
                "severity": "VALIDATE",
                "file": path,
                "line": report_index + 1,
                "element": element,
                "detail": (
                    f"this control communicates its state through {wiring}, and no source-level "
                    f"defect was found in it — interact with it and confirm VoiceOver's announced "
                    f"state actually changes, which is the one thing reading the source cannot show"
                ),
            })

        def src_line_in(window):
            for idx, w_line in window:
                if SRC_LINE_CALL_RE.search(w_line):
                    return idx
            if window and not _file_tags_itself(lines):
                return window[0][0]
            return None

        # Boolean toggles, including the `Button { ident.toggle() }` form.
        for ident, window in toggle_tap_anchors(lines):
            chain = "\n".join(w[1] for w in window if not w[1].strip().startswith("//"))
            wiring = describe_wiring(chain, SWIFTUI_STATE_WIRING)
            if wiring:
                add(src_line_in(window), ident, wiring)

        # Selection groups — the state rides on .isSelected rather than a value.
        for i, line in enumerate(lines):
            if line.strip().startswith("//"):
                continue
            m = ASSIGN_TAP_RE.search(line)
            if not m or LITERAL_RHS_RE.match(m.group(2).strip()) or not within_foreach(lines, i):
                continue
            window = modifier_chain_window(lines, i)
            chain = "\n".join(w[1] for w in window if not w[1].strip().startswith("//"))
            if ".isSelected" in chain:
                add(src_line_in(window), m.group(1), "the .isSelected trait")

        # Buttons whose availability or busy state is wired, and self-validating text fields.
        for i, line in enumerate(lines):
            if line.strip().startswith("//"):
                continue
            if BUTTON_CONSTRUCT_RE.match(line):
                _, window = button_construct(lines, i)
                if not window:
                    continue
                chain = "\n".join(w[1] for w in window if not w[1].strip().startswith("//"))
                wiring = describe_wiring(chain, SWIFTUI_STATE_WIRING)
                if wiring:
                    add(src_line_in(window), nearby_label(lines, i), wiring)
            elif TEXTFIELD_RE.search(line):
                window = modifier_chain_window(lines, i)
                chain = "\n".join(w[1] for w in window if not w[1].strip().startswith("//"))
                if not ON_CHANGE_RE.search(chain):
                    continue
                wiring = describe_wiring(chain, SWIFTUI_STATE_WIRING)
                if wiring:
                    add(src_line_in(window), nearby_label(lines, i), wiring)
    return findings


UIKIT_STATE_WIRING = (
    (r'\baccessibilityValue\s*=', "an accessibilityValue"),
    (r'\.selected\b', "the .selected trait"),
    (r'\.notEnabled\b', "the .notEnabled trait"),
    (r'\.adjustable\b', "the .adjustable trait"),
    (r'\bisSelected\b', "the real isSelected property"),
    (r'\bisEnabled\s*=\s*false', "the real isEnabled property"),
)


def check_uikit_state_update_verify(files):
    """
    UIKIT_STATE_UPDATE_VERIFY — the UIKit half of STATE_UPDATE_VERIFY, over the same four
    populations the UIKit defect checks scan: a custom UIControl subclass with a wired action,
    a native control used directly, a UIButton driven by its real isSelected/isEnabled, and a
    loop-built group of sibling rows.

    A native control with no hand-written accessibility state at all is included on purpose,
    and is the most valuable row here rather than the least: it is correct BECAUSE nothing
    overrides UIKit's own live value, but nothing in the source shows that the real property
    (`isOn`, `value`, `selectedSegmentIndex`, …) is actually being driven by anything.
    """
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        code = "\n".join(strip_line_comment(l) for l in lines if not l.strip().startswith("//"))
        seen = set()

        def add(report_index, element, wiring, group=None):
            if report_index is None or report_index in seen:
                return
            seen.add(report_index)
            findings.append({
                "check": "UIKIT_STATE_UPDATE_VERIFY",
                "severity": "VALIDATE",
                "file": path,
                "line": report_index + 1,
                "element": element,
                # Sibling instances of one shared class. A defect on ANY of them condemns the
                # class, so none of them may be reported as looking fine — see
                # resolve_state_verify_findings. Stripped before serialization.
                "_group": [i + 1 for i in (group or [report_index])],
                "detail": (
                    f"this control communicates its state through {wiring}, and no source-level "
                    f"defect was found in it — interact with it and confirm VoiceOver's announced "
                    f"state actually changes, which is the one thing reading the source cannot show"
                ),
            })

        for i, line in enumerate(lines):
            if line.strip().startswith("//"):
                continue

            # A custom UIControl subclass with a wired action and state code in its body.
            m = UIKIT_CONTROL_CLASS_RE.search(line)
            if m:
                body = class_body_lines(lines, i)
                body_text = "\n".join(strip_line_comment(w[1]) for w in body
                                      if not w[1].strip().startswith("//"))
                if UIKIT_ADD_TARGET_RE.search(body_text):
                    wiring = describe_wiring(body_text, UIKIT_STATE_WIRING)
                    if wiring:
                        instances = instantiation_src_lines(lines, m.group(1))
                        for idx in instances:
                            add(idx, m.group(1), wiring, group=instances)
                continue

            # A native control used directly — its state is automatic unless overridden.
            m = NATIVE_STATEFUL_DECL_RE.search(line) or NATIVE_SWITCH_DECL_RE.search(line)
            if m:
                prop = m.group(1)
                if re.search(r'\b' + re.escape(prop) + r'\.isAccessibilityElement\s*=\s*false', code):
                    continue  # not in the tree at all — the defect checks own this
                overridden = re.search(r'\b' + re.escape(prop) + r'\.accessibilityValue\s*=', code)
                add(
                    nearest_following_src_line(lines, i, max_lines=3),
                    prop,
                    "a hand-written accessibilityValue" if overridden
                    else "UIKit's own automatic value for this control type",
                )
                continue

            # A control that declares `.adjustable` — a custom rating/slider whose value the
            # user is invited to change with a swipe.
            m = ADJUSTABLE_TRAIT_RE.search(line)
            if m:
                prop = m.group(1)
                decl_index = next(
                    (j for j, l in enumerate(lines)
                     if re.search(r'\b(?:let|var)\s+' + re.escape(prop) + r'\s*=', l)),
                    None,
                )
                if decl_index is not None:
                    add(nearest_following_src_line(lines, decl_index, max_lines=3),
                        prop, "the .adjustable trait and an accessibilityValue")
                continue

            # A UIButton driven by the real isSelected / isEnabled property.
            m = UIBUTTON_DECL_RE.search(line)
            if m:
                prop = m.group(1)
                own_state = "\n".join(l for l in code.splitlines()
                                      if re.search(r'\b' + re.escape(prop) + r'\b', l))
                wiring = describe_wiring(own_state, UIKIT_STATE_WIRING)
                if wiring:
                    add(nearest_following_src_line(lines, i, max_lines=3), prop, wiring)
                continue

            # A loop-built group of sibling rows whose handler records a selection.
            m = SIBLING_LOOP_RE.match(line)
            if m:
                loop = class_body_lines(lines, i, max_lines=40)
                loop_text = "\n".join(w[1] for w in loop if not w[1].strip().startswith("//"))
                report_index = None
                for idx, w_line in loop:
                    if SRC_LINE_CALL_RE.search(w_line):
                        report_index = idx
                        break
                if report_index is None:
                    continue
                m2 = SELECTOR_WIRING_RE.search(loop_text)
                handler = m2.group(1) if m2 else next(
                    (name for name in CLOSURE_CALL_RE.findall(loop_text)
                     if (method_body_text(lines, name)[0] or "") and
                     SELECTION_MUTATION_RE.search(method_body_text(lines, name)[0])),
                    None,
                )
                if handler is None:
                    continue
                handler_text, _ = method_body_text(lines, handler)
                if handler_text is None or not SELECTION_MUTATION_RE.search(handler_text):
                    continue
                add(report_index, SELECTION_MUTATION_RE.search(handler_text).group(1),
                    "the .selected trait")
    return findings


def resolve_state_verify_findings(defects, verifies):
    """
    Drops every VERIFY finding that lands on an element already carrying a state defect, and
    collapses duplicates. Two checks can legitimately reach the same correctly-wired control
    from different angles (a busy button is both "has a value" and "has .disabled"), and a
    control with a real defect must never also be told it looks fine — the suppression lives
    here, once, rather than in each check's own exit paths.
    """
    defect_keys = {(str(f["file"]), f["line"]) for f in defects}
    kept, seen = [], set()
    for f in verifies:
        key = (str(f["file"]), f["line"])
        # A shared class is condemned by a defect on any ONE of its instances: the buggy code
        # is the class, so no instance of it may be reported as looking fine.
        group = {(str(f["file"]), line) for line in f.pop("_group", [f["line"]])}
        if group & defect_keys or key in seen:
            continue
        seen.add(key)
        kept.append(f)
    return kept



# ---------------------------------------------------------------------------
# SwiftUI text resize — WCAG 1.4.4 (BB40031 / BB40032)
# ---------------------------------------------------------------------------
#
# The runtime scan cannot answer this one for SwiftUI. DynamicTypeWorkflow reads
# `adjustsFontForContentSizeCategory` off a UILabel, and a SwiftUI `Text` is not a UILabel —
# it never appears in that traversal at all, so a SwiftUI screen reported nothing either way.
# The accessibility tree carries a label, a value and a frame, but no font, so there is
# nothing to read there either.
#
# Source is where the answer actually lives, and it is unambiguous:
#
#   .font(.system(size: 17))                      fixed   — does NOT scale
#   .font(.custom("Helvetica", size: 15))         fixed   — does NOT scale
#   .font(.body) / .font(.system(.body))          scales
#   .font(.custom("Helvetica", size: 15, relativeTo: .body))   scales
#
# `relativeTo:` is the whole distinction for the custom form, and `.system(size:)` has no
# scaling form at all — which is why a fixed point size is reported as a defect rather than a
# thing to confirm by hand.

FONT_MODIFIER_RE = re.compile(r'\.font\s*\(')
# The leading dot matters: the usual spelling is `.font(.system(size: 17))`, where the
# argument itself starts with a dot. An earlier version of these patterns allowed only
# `system(` and `Font.system(`, so every real fixed-size font fell through to the scalable
# branch and the Fail tier reported five passes.
FIXED_SYSTEM_FONT_RE = re.compile(r'\.font\s*\(\s*(?:Font\s*)?\.\s*system\s*\(\s*size\s*:')
CUSTOM_FONT_RE = re.compile(r'\.font\s*\(\s*(?:Font\s*)?\.\s*custom\s*\(')
RELATIVE_TO_RE = re.compile(r'relativeTo\s*:')


def check_swiftui_text_resize(files):
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "import SwiftUI" not in text:
            continue
        lines = text.splitlines()

        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("//"):
                continue                      # prose in a doc comment, not code
            if not FONT_MODIFIER_RE.search(stripped):
                continue

            # The call can wrap, so judge the modifier plus a couple of following lines —
            # `relativeTo:` in particular is usually pushed onto its own line.
            window = " ".join(lines[i:min(i + 3, len(lines))])

            fixed = False
            if FIXED_SYSTEM_FONT_RE.search(window):
                fixed = True                  # .system(size:) has no scaling form
            elif CUSTOM_FONT_RE.search(window) and not RELATIVE_TO_RE.search(window):
                fixed = True                  # .custom(size:) scales only with relativeTo:

            # Attach the finding to the element `.srcLine()` tags, so the Swift side can
            # match it to a live element by the same "<basename>:<line>" identity every other
            # source check uses.
            anchor = nearest_following_src_line(lines, i)
            if anchor is None:
                continue

            findings.append({
                "check": "SWIFTUI_FIXED_FONT_SIZE" if fixed else "SWIFTUI_SCALABLE_FONT",
                "severity": "FAIL" if fixed else "PASS",
                "file": path,
                "line": anchor + 1,
                "detail": (
                    "text is set at a fixed point size, so it does not grow when the reader raises their text size"
                    if fixed else
                    "text uses a Dynamic Type text style, so it grows with the reader's text size"
                ),
            })
    return findings



# ---------------------------------------------------------------------------
# SwiftUI text clipping — WCAG 1.4.4 (BB40033 / BB40030)
# ---------------------------------------------------------------------------
#
# Source again, and for a harder reason than the font check. `_UIHostingView` has no
# subviews at all — SwiftUI draws its text directly rather than into a UILabel — so there is
# no view to measure, no contentSize to compare against bounds, and nothing the runtime
# clipping check can read. Measured, not assumed: a UIHostingController holding two Text
# views reports exactly one view in its hierarchy, the host itself.
#
# WHAT THIS CHECK MEANS, AND HOW IT DIFFERS FROM THE UIKIT RULE
#
# The UIKit rule measures: it asks whether this label's text, at this font, exceeds these
# bounds right now. Source cannot answer that — the string, the font and the container width
# only meet at layout time.
#
# So the SwiftUI verdict is about configuration instead: text pinned to a fixed width with a
# single line and an explicit truncation mode exists to be cut, and text left free to grow
# cannot be. Both are provable from the modifier chain, and neither depends on guessing how
# wide a string renders.
#
# That is a real difference in meaning between the two platforms, and it is why the FAIL
# shape below requires all three modifiers rather than firing on `.lineLimit(1)` alone — a
# one-line title that fits is not a defect, and flagging it would bury the rows that matter.

TRUNCATION_MODE_RE = re.compile(r'\.truncationMode\s*\(')
LINE_LIMIT_RE = re.compile(r'\.lineLimit\s*\(\s*([0-9]+)\s*\)')
FIXED_FRAME_RE = re.compile(r'\.frame\s*\([^)]*\b(?:width|height)\s*:\s*[0-9]')
GROWTH_RE = re.compile(r'\.minimumScaleFactor\s*\(|\.fixedSize\s*\(')
TEXT_VIEW_RE = re.compile(r'\bText\s*\(')


def check_swiftui_text_clipping(files):
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "import SwiftUI" not in text:
            continue
        lines = text.splitlines()

        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("//"):
                continue
            if not TEXT_VIEW_RE.search(stripped):
                continue

            anchor = nearest_following_src_line(lines, i)
            if anchor is None:
                continue
            if _file_tags_itself(lines):
                chain = " ".join(lines[i:anchor + 1])
            else:  # untagged file: the anchor is the Text line itself, so read its whole chain
                chain = " ".join(l for _, l in modifier_chain_window(lines, i))

            # Free to grow, explicitly: a scale factor or fixedSize means the text is never
            # cut, whatever else the chain says.
            if GROWTH_RE.search(chain):
                clipped = False
            else:
                line_limit = LINE_LIMIT_RE.search(chain)
                capped = line_limit is not None and int(line_limit.group(1)) <= 2
                clipped = (capped
                           and TRUNCATION_MODE_RE.search(chain) is not None
                           and FIXED_FRAME_RE.search(chain) is not None)

            findings.append({
                "check": "SWIFTUI_TEXT_CLIPPED" if clipped else "SWIFTUI_TEXT_NOT_CLIPPED",
                "severity": "FAIL" if clipped else "PASS",
                "file": path,
                "line": anchor + 1,
                "detail": (
                    "text is pinned to a fixed frame with a line limit and an explicit truncation mode — it is configured to be cut off"
                    if clipped else
                    "text is free to grow to the size it needs, so it is not cut off"
                ),
            })
    return findings


# MARK: - Hidden from screen reader (BB40046 / BB40057)
#
# A SwiftUI view marked .accessibilityHidden(true) is never handed to the hosting view's
# accessibility tree, so there is nothing at runtime to inspect — the verdict can only come
# from the source. The finding is keyed to the control's `.srcLine()` like every other check,
# but no live element will carry that tag; the framework reports it from the screen's other
# elements in the same file (see ScreenReaderHiddenWorkflow).
#
#   SWIFTUI_HIDDEN_INTERACTIVE  Button/Toggle/Slider/... hidden — unreachable, a Fail
#   SWIFTUI_HIDDEN_CONTENT      Text/Label/described Image hidden — may be right, a Validate
#   SWIFTUI_TAB_HIDDEN          a segmented Picker hidden — a tab control, so a person confirms it
#
# Only a literal `true` counts; `.accessibilityHidden(someFlag)` is decided at runtime.

HIDDEN_TRUE_RE = re.compile(r'\.accessibilityHidden\s*\(\s*true\s*\)')
STRING_LITERAL_RE = re.compile(r'"(?:\\.|[^"\\])*"')
INTERACTIVE_VIEW_RE = re.compile(
    r'^\s*(?:Button|Toggle|Slider|Stepper|Picker|TextField|SecureField|TextEditor|DatePicker|'
    r'ColorPicker|Link|Menu|NavigationLink|ShareLink)\b')
CONTENT_VIEW_RE = re.compile(r'^\s*(?:Text|Label|Image)\b')
CONTAINER_VIEW_RE = re.compile(
    r'^\s*(?:VStack|HStack|ZStack|Group|Section|LazyVStack|LazyHStack|ScrollView|List|Form)\b')
SEGMENTED_PICKER_RE = re.compile(r'\.pickerStyle\s*\(\s*(?:\.segmented|SegmentedPickerStyle\s*\(\s*\))\s*\)')
ACCESSIBILITY_LABEL_RE = re.compile(r'\.accessibilityLabel\s*\(\s*"([^"]*)"')


def modifiers_at_depth_zero(window_lines):
    """The window's text with every closure body blanked out, so a modifier on a child view
    written inside `{ ... }` is never mistaken for one on the construct itself. Parenthesised
    arguments are kept — `.accessibilityHidden(true)` is one."""
    text = STRING_LITERAL_RE.sub('""', "\n".join(l for _, l in window_lines))
    out, depth = [], 0
    for ch in text:
        if ch == "{":
            if depth == 0:
                out.append(ch)
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                out.append(ch)
        elif depth == 0:
            out.append(ch)
    return "".join(out)


# The tabs of a TabView or segmented Picker, read from its content closure, so that each hidden
# tab is its own BB40036 row. Only what the source spells out is counted: tabs built by a
# condition, or by a ForEach over data that is not written as literals here, are unknown.
TAB_TITLE_RE = re.compile(r'\b(?:Text|Label)\s*\(\s*(?:verbatim:\s*)?"((?:\\.|[^"\\])*)"')
TAB_INIT_TITLE_RE = re.compile(r'Tab\s*\(\s*"((?:\\.|[^"\\])*)"')
TAB_UNKNOWN_RE = re.compile(r'(?:if|switch|for|let|var|Section|Group|TabSection|Divider)\b|#if')
FOREACH_HEAD_RE = re.compile(r'ForEach\s*\(\s*(\[[^\]]*\]|[A-Za-z_]\w*)\s*(?:,\s*id:\s*\\\.self\s*)?\)')


def _blank_strings_and_comments(text):
    """`text` at the same length with comments and the insides of strings blanked."""
    return re.sub(r'"(?:\\.|[^"\\\n])*"|//[^\n]*', lambda m: " " * len(m.group(0)), text)


def _content_closure(text, start=0):
    """(open, close) of the first `{ ... }` from `start` that is outside any parentheses."""
    mask, depth, opened = _blank_strings_and_comments(text), 0, None
    for i in range(start, len(mask)):
        c = mask[i]
        if c == "{" and depth == 0 and opened is None:
            opened = i
        if c in "({[":
            depth += 1
        elif c in ")}]":
            depth -= 1
            if opened is not None and depth == 0:
                return opened, i
    return None


def _statements(body):
    """The views written one after another in a closure body, each with its modifiers."""
    mask, depth, out = _blank_strings_and_comments(body).splitlines(), 0, []
    for line, code in zip(body.splitlines(), mask):
        if code.strip() or '"' in line.split("//")[0]:
            if depth == 0 and not code.strip().startswith((".", "}", ")")) or not out:
                out.append(line)
            else:
                out[-1] += "\n" + line
        depth += sum(code.count(c) for c in "({[") - sum(code.count(c) for c in ")}]")
    return [s.strip() for s in out]


def _literal_strings(name_or_array, text):
    """The strings of `["A", "B"]`, or of the one array in this file called by that name."""
    if not name_or_array.startswith("["):
        found = re.findall(r'\b(?:let|var)\s+' + name_or_array + r'\b[^=\n]*=\s*(\[[^\]]*\])', text)
        if len(found) != 1 or len(re.findall(r'\b(?:let|var)\s+' + name_or_array + r'\b', text)) != 1:
            return None
        name_or_array = found[0]
    inner = re.sub(r'//[^\n]*', '', name_or_array[1:-1])
    if re.sub(r'"(?:\\.|[^"\\])*"|[\s,]', '', inner):
        return None
    return re.findall(r'"((?:\\.|[^"\\])*)"', inner) or None


def tab_titles(construct, text):
    """One title per tab ("" when it has none), or None when the tabs cannot be counted."""
    is_picker = construct.lstrip().startswith("Picker")
    closure = _content_closure(construct)
    if closure is None:
        return None
    titles = []
    for view in _statements(construct[closure[0] + 1:closure[1]]):
        if TAB_UNKNOWN_RE.match(view):
            return None
        if view.startswith("ForEach"):
            head, body = FOREACH_HEAD_RE.match(view), _content_closure(view)
            names = _literal_strings(head.group(1), text) if head and is_picker and body else None
            if names is None or len(_statements(re.sub(r'^\s*\w+\s+in\b', '', view[body[0] + 1:body[1]]))) != 1:
                return None
            titles += names
            continue
        if is_picker:
            match = TAB_TITLE_RE.match(view) or ACCESSIBILITY_LABEL_RE.search(view)
        elif re.match(r'Tab\b', view):
            match = TAB_INIT_TITLE_RE.match(view)
            label = re.search(r'\}\s*label:\s*', view)
            if not match and label:
                inner = _content_closure(view, label.end())
                match = inner and TAB_TITLE_RE.search(view[inner[0]:inner[1]])
        else:
            item = re.search(r'\.tabItem\s*(?=\{)', view)
            inner = item and _content_closure(view, item.end())
            match = inner and TAB_TITLE_RE.search(view[inner[0]:inner[1]])
        title = match.group(1) if match else ""
        titles.append("" if "\\(" in title else title)
    return titles or None


def hidden_tab_rows(kind, window, text, where, name):
    """(element, detail) for each hidden tab of the control in `window`; a single row for the
    control itself when its tabs cannot be counted."""
    after = "confirm a screen-reader user can switch tabs another way"
    titles = tab_titles("\n".join(l for _, l in window), text)
    if titles is None:
        return [(name, f"tab control is {where} — {after}")]
    return [(title or f"{kind} tab {n}",
             f"{kind} tab {n} of {len(titles)} ({title or 'no title'}) is {where} — {after}")
            for n, title in enumerate(titles, 1)]


def check_swiftui_hidden_from_screen_reader(files):
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "import SwiftUI" not in text:
            continue
        lines = text.splitlines()

        # Pass 1: containers hidden as a whole — everything inside them goes with them.
        hidden_ranges = []
        for i, line in enumerate(lines):
            if line.strip().startswith("//") or not CONTAINER_VIEW_RE.search(line):
                continue
            window = modifier_chain_window(lines, i, max_lines=200)
            if HIDDEN_TRUE_RE.search(modifiers_at_depth_zero(window)):
                hidden_ranges.append((window[0][0], window[-1][0]))

        # Pass 2: each control or piece of content, hidden by itself or by a container.
        claimed = []
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("//"):
                continue
            interactive = INTERACTIVE_VIEW_RE.search(line) is not None
            content = not interactive and CONTENT_VIEW_RE.search(line) is not None
            if not (interactive or content):
                continue
            if any(a <= i <= b for a, b in claimed):
                continue

            window = modifier_chain_window(lines, i, max_lines=60)
            chain = "\n".join(l for _, l in window)
            own = HIDDEN_TRUE_RE.search(modifiers_at_depth_zero(window)) is not None
            by_container = any(a < i <= b for a, b in hidden_ranges)
            if not (own or by_container):
                continue

            src = [idx for idx, l in window if SRC_LINE_CALL_RE.search(l)]
            if not src and window and not _file_tags_itself(lines):
                src = [window[0][0]]
            if not src:
                continue
            anchor = src[-1]

            label_match = ACCESSIBILITY_LABEL_RE.search(chain)
            named = label_match.group(1) if label_match else ""
            if content and stripped.startswith("Image") and not named:
                continue  # an undescribed image is decoration — hiding it is correct
            if not named:
                m = QUOTED_LABEL_RE.search(chain)
                named = m.group(1) if m else ""

            where = ("marked .accessibilityHidden(true)" if own
                     else "inside a container marked .accessibilityHidden(true)")
            if stripped.startswith("Picker") and SEGMENTED_PICKER_RE.search(modifiers_at_depth_zero(window)):
                claimed.append((window[0][0], window[-1][0]))
                for element, detail in hidden_tab_rows("segmented Picker", window, text, where, named):
                    findings.append({
                        "check": "SWIFTUI_TAB_HIDDEN",
                        "severity": "VALIDATE",
                        "file": path,
                        "line": anchor + 1,
                        "element": element,
                        "detail": detail,
                    })
            elif interactive:
                claimed.append((window[0][0], window[-1][0]))
                findings.append({
                    "check": "SWIFTUI_HIDDEN_INTERACTIVE",
                    "severity": "FAIL",
                    "file": path,
                    "line": anchor + 1,
                    "element": named,
                    "detail": f"control is {where}, so VoiceOver and Switch Control cannot reach it",
                })
            else:
                findings.append({
                    "check": "SWIFTUI_HIDDEN_CONTENT",
                    "severity": "VALIDATE",
                    "file": path,
                    "line": anchor + 1,
                    "element": named,
                    "detail": f"content is {where} — confirm a screen-reader user gets it another way",
                })
    return findings


# MARK: - Focus ring and inline links (BB40117 / BB40119 / BB40306)
#
# SwiftUI draws a focus ring in a display list: there is no layer to read at runtime, so the ring
# is judged where it is written. A control is `.focused(...)` / `.focusable(...)` and draws its
# ring as `.overlay(<shape>.stroke(<colour>, lineWidth: N))`.
#
#   SWIFTUI_FOCUS_RING_CONTRAST     the stroke colour is under 3:1 against the background
#   SWIFTUI_FOCUS_RING_COLOR_ONLY   the ring is a hairline (<= 1pt) with no shadow or scale cue
#   SWIFTUI_INLINE_LINK_COLOR_ONLY  a link inside running text with no underline
#
# Colours are read from `Color(hex: "#RRGGBB")` and a few system names; anything else cannot be
# measured from source and is left alone rather than guessed at.

FOCUS_CONTROL_RE = re.compile(
    r'^\s*(?:TextField|SecureField|TextEditor|Button|Toggle|Picker|Stepper|Slider|DatePicker|Link|Menu)\b')
FOCUSED_RE = re.compile(r'\.focused\s*\(|\.focusable\s*\(')
HEX_COLOR_RE = re.compile(r'Color\s*\(\s*hex\s*:\s*"#?([0-9A-Fa-f]{6})"\s*\)')
SYSTEM_COLORS = {
    "black": (0, 0, 0), "white": (255, 255, 255), "gray": (142, 142, 147),
    "blue": (0, 122, 255), "red": (255, 59, 48), "green": (52, 199, 89),
    "orange": (255, 149, 0), "yellow": (255, 204, 0), "purple": (175, 82, 222),
}


def relative_luminance_rgb(rgb):
    def linear(c):
        c = c / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = rgb
    return 0.2126 * linear(r) + 0.7152 * linear(g) + 0.0722 * linear(b)


def contrast_ratio_rgb(a, b):
    la, lb = relative_luminance_rgb(a), relative_luminance_rgb(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def first_measurable_color(expr):
    """The first colour in `expr` that is neither clear nor unmeasurable, as (r, g, b)."""
    candidates = []
    for m in HEX_COLOR_RE.finditer(expr):
        h = m.group(1)
        candidates.append((m.start(), (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))))
    for m in re.finditer(r'(?:Color)?\.(black|white|gray|blue|red|green|orange|yellow|purple)\b', expr):
        candidates.append((m.start(), SYSTEM_COLORS[m.group(1)]))
    candidates.sort(key=lambda c: c[0])
    return candidates[0][1] if candidates else None


def balanced_call_body(text, open_paren_idx):
    depth = 0
    for k in range(open_paren_idx, len(text)):
        if text[k] == "(":
            depth += 1
        elif text[k] == ")":
            depth -= 1
            if depth == 0:
                return text[open_paren_idx + 1:k]
    return None


def source_label(chain):
    m = QUOTED_LABEL_RE.search(chain)
    return m.group(1) if m else ""


def check_swiftui_focus_ring(files):
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "import SwiftUI" not in text:
            continue
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.strip().startswith("//") or not FOCUS_CONTROL_RE.search(line):
                continue
            window = modifier_chain_window(lines, i, max_lines=60)
            chain = "\n".join(l for _, l in window)
            if not FOCUSED_RE.search(chain):
                continue
            src = [idx for idx, l in window if SRC_LINE_CALL_RE.search(l)]
            if not src and window and not _file_tags_itself(lines):
                src = [window[0][0]]
            if not src:
                continue
            anchor = src[-1]

            overlay_at = chain.find(".overlay(")
            if overlay_at < 0:
                continue
            body = balanced_call_body(chain, overlay_at + len(".overlay"))
            stroke_at = body.find(".stroke(") if body else -1
            if stroke_at < 0:
                continue
            stroke = balanced_call_body(body, stroke_at + len(".stroke"))
            if stroke is None:
                continue

            width_match = re.search(r'lineWidth\s*:\s*([0-9.]+)', stroke)
            width = float(width_match.group(1)) if width_match else 1.0
            ring = first_measurable_color(stroke)

            # What the ring sits on: the control's own opaque fill if it says so, else white.
            background = (255, 255, 255)
            bg_match = re.search(r'\.background\s*\(([^)]*(?:\([^)]*\)[^)]*)*)\)', chain)
            if bg_match:
                bg = first_measurable_color(bg_match.group(1))
                if bg:
                    background = bg

            name = source_label(chain)
            if ring is not None:
                ratio = contrast_ratio_rgb(ring, background)
                if ratio < 3.0:
                    findings.append({
                        "check": "SWIFTUI_FOCUS_RING_CONTRAST", "severity": "FAIL",
                        "file": path, "line": anchor + 1, "element": name,
                        "detail": f"focus ring contrast ratio {ratio:.2f}:1 is below 3:1 minimum — focus indicator may be difficult to perceive",
                    })
            has_weight_cue = width >= 2.0 or re.search(r'\.shadow\s*\(|\.scaleEffect\s*\(', chain)
            if not has_weight_cue:
                findings.append({
                    "check": "SWIFTUI_FOCUS_RING_COLOR_ONLY", "severity": "FAIL",
                    "file": path, "line": anchor + 1, "element": name,
                    "detail": f"focus indicator is a {width:g}pt line with no shadow — only its colour tells it apart; add weight (2pt or more) or a shadow",
                })
    return findings


# MARK: - Focus indicator contrast (BB40117) and colour alone (BB40119) — SwiftUI and UIKit source
#
# A ring is judged only when its colour is tied to focus in the source; a plain static border is
# not a focus indicator and is not judged. Ported from the A11yLinter rule
# `focus_indicator_color_contrast` (FocusIndicatorAnalyzer), same decisions:
#
#   ring slots   SwiftUI  .stroke( / .strokeBorder( / .border(
#                UIKit    <receiver>.borderColor / shadowColor / strokeColor = <colour>
#   focus gating the slot's colour is the focused branch of `cond ? a : b`, or sits inside
#                `if <focused> { ... }` (the `else` when negated), inside
#                `.overlay(<focused> ? ring : nil)`, or the stroke carries a focus-gated argument
#                (`lineWidth: isFocused ? 2 : 0`)
#   focused      isFocused / hasFocus / isFocusing, any `@FocusState var x`, any
#                `@Environment(\.isFocused) var x`, `focus == .field`, `x != nil`, and
#                `context.nextFocusedView === self` / `previouslyFocusedView !== self`
#   surface      SwiftUI: the ring chain's own `.background(...)`, else white.
#                UIKit: the owner's `backgroundColor =` (or the class's own), else the page's.
#   contrast     ring against surface under 3:1 -> FOCUS_RING_CONTRAST. A fully transparent colour
#                is "no indicator", not a failure. Colours that cannot be read from source
#                (asset names, computed values) are left alone.
#   colour only  a focused ring that is a hairline (<= 1pt) with no shadow -> FOCUS_RING_COLOR_ONLY
#
# Checks: SWIFTUI_FOCUS_RING_CONTRAST / SWIFTUI_FOCUS_RING_COLOR_ONLY (anchored at the control's
# `.srcLine()`), UIKIT_FOCUS_RING_CONTRAST / UIKIT_FOCUS_RING_COLOR_ONLY (anchored at the
# `.srcLine()` of the control the ring belongs to, or of each instantiation of the class that
# draws it).

FOCUS_DEFAULT_NAMES = ("isFocused", "hasFocus", "isFocusing")
FOCUS_STATE_RE = re.compile(r'@FocusState\b[^\n]*?\bvar\s+(\w+)')
FOCUS_ENV_RE = re.compile(r'@Environment\s*\(\s*\\\.isFocused\s*\)[^\n]*?\bvar\s+(\w+)')
NEXT_FOCUSED_RE = re.compile(r'\bnextFocused(?:View|Item)\s*(===?|!==?)\s*self\b')
PREV_FOCUSED_RE = re.compile(r'\bpreviouslyFocused(?:View|Item)\s*(===?|!==?)\s*self\b')
FOCUS_IF_RE = re.compile(r'\bif\s+([^{}]+?)\s*\{')
FOCUS_SWIFTUI_RING_RE = re.compile(r'\.(?:stroke|strokeBorder|border)\s*\(')
FOCUS_UIKIT_RING_RE = re.compile(r'(?<!\w)((?:\w+\s*\.\s*)*?)(?:borderColor|shadowColor|strokeColor)\s*=(?!=)\s*')
FOCUS_CLEAR_COLOR_RE = re.compile(r'(?:UIColor\.|Color\.|(?<![\w)\]]))\.?clear\b')
FOCUS_NAMED_COLORS = dict(SYSTEM_COLORS)
FOCUS_NAMED_COLORS.update({
    "systemBlue": (0, 122, 255), "systemRed": (255, 59, 48), "systemGreen": (52, 199, 89),
    "systemGray": (142, 142, 147), "systemOrange": (255, 149, 0), "systemPurple": (175, 82, 222),
})


def _focus_names_alternation(text):
    names = list(FOCUS_DEFAULT_NAMES)
    for regex in (FOCUS_STATE_RE, FOCUS_ENV_RE):
        names.extend(m.group(1) for m in regex.finditer(text))
    return "|".join(re.escape(n) for n in sorted(set(names)))


def focus_polarity(condition, alternation):
    """'focused' / 'unfocused' for a condition that is true while focused / unfocused, else None."""
    cond = condition.strip()
    if "||" in cond:
        return None
    m = NEXT_FOCUSED_RE.search(cond)
    if m:
        return "unfocused" if m.group(1).startswith("!") else "focused"
    m = PREV_FOCUSED_RE.search(cond)
    if m:
        return "focused" if m.group(1).startswith("!") else "unfocused"
    m = re.search(r'(!?)\s*(?:self\s*\.\s*)?\b(?:' + alternation +
                  r')\b(?:\s*(==|!=)\s*(nil|true|false|\.?\w+))?', cond)
    if not m:
        return None
    flip = {"focused": "unfocused", "unfocused": "focused"}
    result = "focused"
    if m.group(1):
        result = flip[result]
    if m.group(2):
        is_equals = m.group(2) == "=="
        means_unfocused = m.group(3) in ("nil", "false")
        if is_equals == means_unfocused:
            result = flip[result]
    return result


def matching_close(text, open_idx):
    """Index of the bracket closing the one at `open_idx` (strings and comments skipped)."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack = []
    i = open_idx
    while i < len(text):
        c = text[i]
        if c == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif text.startswith("//", i):
            nl = text.find("\n", i)
            i = len(text) if nl < 0 else nl
            continue
        elif c in pairs:
            stack.append(pairs[c])
        elif c in ")]}":
            if not stack or stack.pop() != c:
                return None
            if not stack:
                return i
        i += 1
    return None


def _continues_ternary(text, nl):
    before = nl - 1
    while before >= 0 and text[before] in " \t\r\n":
        before -= 1
    after = nl + 1
    while after < len(text) and text[after] in " \t\r\n":
        after += 1
    ends_with_op = before >= 0 and text[before] in "?:"
    starts_with_op = (after + 1 < len(text) and text[after] in "?:" and text[after + 1] in " \t\r\n")
    return ends_with_op or starts_with_op


def find_ternary(text, start, stop_at_newline):
    """`condition ? a : b` starting at `start` as (condition, (true_lo, true_hi), (false_lo, false_hi)).
    Ends at the enclosing `,` / `)` or, for a statement, the line end. `?.`, `??`, `x?` are not ternaries."""
    depth, question, colon, i = 0, None, None, start
    while i < len(text):
        c = text[i]
        if c == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif c == "\n" and stop_at_newline and depth == 0:
            if not _continues_ternary(text, i):
                break
        elif c == "," and depth == 0:
            break
        elif c == "?" and depth == 0 and question is None:
            before = text[i - 1] if i > start else " "
            after = text[i + 1] if i + 1 < len(text) else " "
            if before in " \t\r\n" and after in " \t\r\n":
                question = i
        elif c == ":" and depth == 0 and question is not None and colon is None:
            colon = i
        i += 1
    if question is None or colon is None:
        return None

    def skip_ws(j):
        while j < i and text[j] in " \t\r\n":
            j += 1
        return j

    true_lo, false_lo = skip_ws(question + 1), skip_ws(colon + 1)
    return (text[start:question], (true_lo, max(true_lo, colon)), (false_lo, max(false_lo, i)))


def _focused_bodies(text, alternation):
    bodies = []
    for m in FOCUS_IF_RE.finditer(text):
        cond = m.group(1)
        if "let " in cond:
            continue
        polarity = focus_polarity(cond, alternation)
        if polarity is None:
            continue
        open_idx = m.end() - 1
        close = matching_close(text, open_idx)
        if close is None:
            continue
        if polarity == "focused":
            bodies.append((open_idx + 1, close))
            continue
        j = close + 1
        while j < len(text) and text[j] in " \t\r\n":
            j += 1
        if text.startswith("else", j):
            j += 4
            while j < len(text) and text[j] in " \t\r\n":
                j += 1
            if j < len(text) and text[j] == "{":
                end = matching_close(text, j)
                if end is not None:
                    bodies.append((j + 1, end))
    return bodies


def _scope_head(text, open_idx):
    """The token just before a bracket: `.overlay` for `.overlay(`."""
    j = open_idx - 1
    while j >= 0 and text[j] in " \t\r\n":
        j -= 1
    k = j
    while k >= 0 and (text[k].isalnum() or text[k] in "_."):
        k -= 1
    return text[k + 1:j + 1]


def _enclosing_parens(text, offset):
    """(open, close) of every `(` pair around `offset`, innermost first."""
    found, stack, i = [], [], 0
    pairs = []
    while i < len(text):
        c = text[i]
        if c == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif text.startswith("//", i):
            nl = text.find("\n", i)
            i = len(text) if nl < 0 else nl
            continue
        elif c == "(":
            stack.append(i)
        elif c == ")" and stack:
            pairs.append((stack.pop(), i))
        i += 1
    for o, cl in pairs:
        if o < offset < cl:
            found.append((o, cl))
    return sorted(found, key=lambda p: -p[0])


def parse_focus_color(text, lo, hi):
    """First colour expression in text[lo:hi] as (rgb, alpha); (None, 0) when it is `.clear`;
    None when nothing measurable is there."""
    seg = text[lo:hi]
    candidates = []
    for m in re.finditer(r'(?:Color|UIColor)\s*\(\s*hex\s*:\s*"#?([0-9A-Fa-f]{6})"\s*\)', seg):
        h = m.group(1)
        candidates.append((m.start(), m.end(), (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)), 1.0))
    for m in re.finditer(r'(?:Color|UIColor)\s*\(\s*red\s*:\s*([\d.]+)\s*,\s*green\s*:\s*([\d.]+)\s*,\s*blue\s*:\s*([\d.]+)'
                         r'(?:\s*,\s*(?:alpha|opacity)\s*:\s*([\d.]+))?', seg):
        rgb = tuple(round(float(m.group(k)) * 255) for k in (1, 2, 3))
        candidates.append((m.start(), m.end(), rgb, float(m.group(4)) if m.group(4) else 1.0))
    names = "|".join(sorted(FOCUS_NAMED_COLORS, key=len, reverse=True))
    for m in re.finditer(r'(?:UIColor\.|Color\.|(?<![\w)\]]\s)(?<![\w)\]]))\.?(' + names + r')\b', seg):
        candidates.append((m.start(), m.end(), FOCUS_NAMED_COLORS[m.group(1)], 1.0))
    for m in re.finditer(r'(?:UIColor\.|Color\.|(?<![\w)\]]))\.clear\b|\bUIColor\.clear\b|\bColor\.clear\b', seg):
        candidates.append((m.start(), m.end(), None, 0.0))
    if not candidates:
        return None
    candidates.sort(key=lambda c: c[0])
    start, end, rgb, alpha = candidates[0]
    tail = seg[end:end + 40]
    mod = re.match(r'\s*\.(?:opacity|withAlphaComponent)\s*\(\s*([\d.]+)\s*\)', tail)
    if mod:
        alpha *= float(mod.group(1))
    return rgb, alpha


class _FocusFile:
    """One source file's focus context: conditions, bodies and the colour/width readers."""

    def __init__(self, text):
        self.text = text
        self.alternation = _focus_names_alternation(text)
        self.bodies = _focused_bodies(text, self.alternation)

    def in_focused_body(self, offset):
        return any(lo <= offset < hi for lo, hi in self.bodies)

    def in_focused_overlay_branch(self, offset):
        for o, _cl in _enclosing_parens(self.text, offset):
            if _scope_head(self.text, o) != ".overlay":
                continue
            tern = find_ternary(self.text, o + 1, False)
            if not tern:
                continue
            polarity = focus_polarity(tern[0], self.alternation)
            if polarity is None:
                continue
            lo, hi = tern[1] if polarity == "focused" else tern[2]
            if lo <= offset < hi:
                return True
        return False

    def gated_range(self, value_start, call_lo, args, stop_at_newline, value_end=None):
        """The (lo, hi) of the text that shows while focused, or None when not focus-tied."""
        tern = find_ternary(self.text, value_start, stop_at_newline)
        if tern:
            polarity = focus_polarity(tern[0], self.alternation)
            if polarity is None:
                return None
            return tern[1] if polarity == "focused" else tern[2]
        end = value_end if value_end is not None else (args[1] if args else value_start)
        if self.in_focused_body(call_lo) or self.in_focused_overlay_branch(call_lo):
            return (value_start, end)
        if args:
            gated = re.search(r'(!?)\s*(?:self\s*\.\s*)?\b(?:' + self.alternation + r')\b\s+\?\s',
                              self.text[args[0]:args[1]])
            if gated and not gated.group(1):
                return (value_start, end)
        return None

    def number_after(self, label, lo, hi, polarity_range=None):
        """A numeric `label: N` / `label = N` in text[lo:hi], following a focus ternary."""
        seg = self.text[lo:hi]
        m = re.search(label + r'\s*[:=](?!=)\s*', seg)
        if not m:
            return None
        start = lo + m.end()
        tern = find_ternary(self.text, start, True)
        if tern:
            polarity = focus_polarity(tern[0], self.alternation)
            if polarity is None:
                return None
            r = tern[1] if polarity == "focused" else tern[2]
            n = re.match(r'\s*([0-9.]+)', self.text[r[0]:r[1]])
        else:
            n = re.match(r'\s*([0-9.]+)', self.text[start:start + 20])
        return float(n.group(1)) if n else None


def _page_background(text):
    m = re.search(r'\bview\s*\.\s*backgroundColor\s*=\s*', text)
    if m:
        parsed = parse_focus_color(text, m.end(), min(len(text), m.end() + 80))
        if parsed and parsed[0] is not None:
            return parsed[0]
    return (255, 255, 255)


def _statement_range(text, start):
    i = start
    depth = 0
    while i < len(text):
        c = text[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif c == "\n" and depth == 0 and not _continues_ternary(text, i):
            break
        i += 1
    return i


def check_focus_ring_contrast(files):
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        swiftui = "import SwiftUI" in text
        uikit = "import UIKit" in text
        if not (swiftui or uikit):
            continue
        ff = _FocusFile(text)
        if not ff.bodies and not re.search(r'\?\s', text):
            continue
        lines = text.splitlines()
        offsets = [0]
        for ln in lines:
            offsets.append(offsets[-1] + len(ln) + 1)

        def line_of(offset):
            lo, hi = 0, len(lines) - 1
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if offsets[mid] <= offset:
                    lo = mid
                else:
                    hi = mid - 1
            return lo

        seen = set()

        def add(check, severity, anchor_line, element, detail):
            key = (check, anchor_line)
            if key in seen:
                return
            seen.add(key)
            findings.append({"check": check, "severity": severity, "file": path,
                             "line": anchor_line + 1, "element": element, "detail": detail})

        if swiftui:
            for m in FOCUS_SWIFTUI_RING_RE.finditer(text):
                if text[:m.start()].rstrip().endswith("//") or lines[line_of(m.start())].strip().startswith("//"):
                    continue
                arg_start = m.end()
                close = matching_close(text, arg_start - 1)
                if close is None:
                    continue
                args = (arg_start, close)
                gated = ff.gated_range(arg_start, m.start(), args, False)
                if gated is None:
                    continue
                parsed = parse_focus_color(text, gated[0], gated[1])
                if not parsed or parsed[0] is None or parsed[1] <= 0:
                    continue
                ring_rgb = parsed[0]

                # The chain this ring belongs to, and the `.srcLine()` that names its control.
                idx = line_of(m.start())
                head = idx
                while head > 0:
                    prev = lines[head].strip()
                    if prev.startswith(("TextField", "SecureField", "TextEditor", "Button", "Toggle", "Picker",
                                        "Stepper", "Slider", "DatePicker", "Link", "Menu")):
                        break
                    head -= 1
                    if head == 0:
                        break
                window = modifier_chain_window(lines, head, max_lines=80)
                if not any(w[0] == idx for w in window) and not (window[0][0] <= idx <= window[-1][0]):
                    continue
                src = [i for i, l in window if SRC_LINE_CALL_RE.search(l)]
                if not src and window and not _file_tags_itself(lines):
                    src = [window[0][0]]
                if not src:
                    continue
                anchor = src[-1]
                chain_lo, chain_hi = offsets[window[0][0]], offsets[window[-1][0] + 1]
                chain = text[chain_lo:chain_hi]

                background = (255, 255, 255)
                for bm in re.finditer(r'\.background\s*\(', chain):
                    abs_pos = chain_lo + bm.start()
                    if args[0] <= abs_pos <= args[1]:
                        continue  # a background drawn inside the ring is not what is behind it
                    bg = first_measurable_color(balanced_call_body(chain, bm.end() - 1) or "")
                    if bg:
                        background = bg
                        break
                else:
                    background = _page_background(text) if "view." in text else (255, 255, 255)

                name = source_label(chain)
                ratio = contrast_ratio_rgb(ring_rgb, background)
                if ratio < 3.0:
                    add("SWIFTUI_FOCUS_RING_CONTRAST", "FAIL", anchor, name,
                        f"focus ring contrast ratio {ratio:.2f}:1 is below 3:1 minimum — focus indicator may be difficult to perceive")
                width = ff.number_after(r'(?:lineWidth|width)', args[0], args[1])
                width = 1.0 if width is None else width
                has_cue = width >= 2.0 or re.search(r'\.shadow\s*\(|\.scaleEffect\s*\(', chain)
                if not has_cue:
                    add("SWIFTUI_FOCUS_RING_COLOR_ONLY", "FAIL", anchor, name,
                        f"focus indicator is a {width:g}pt line with no shadow — only its colour tells it apart; add weight (2pt or more) or a shadow")

        if uikit and not swiftui:
            class_spans = [(cm.start(), matching_close(text, text.find("{", cm.end())), cm.group(1))
                           for cm in re.finditer(r'\bclass\s+(\w+)\s*:[^{]*\{', text)]
            for m in FOCUS_UIKIT_RING_RE.finditer(text):
                if lines[line_of(m.start())].strip().startswith("//"):
                    continue
                value_start = m.end()
                stmt_end = _statement_range(text, value_start)
                gated = ff.gated_range(value_start, m.start(), None, True, value_end=stmt_end)
                if gated is None:
                    continue
                parsed = parse_focus_color(text, gated[0], gated[1])
                if not parsed or parsed[0] is None or parsed[1] <= 0:
                    continue
                ring_rgb = parsed[0]

                receiver = m.group(1)
                parts = [p.strip() for p in receiver.split(".") if p.strip()]
                owner = parts[0] if parts and parts[0] not in ("self", "layer") else None

                # Which control the ring belongs to, and where its `.srcLine()` is.
                anchors, element = [], owner or ""
                if owner:
                    for j, ln in enumerate(lines):
                        if re.search(r'\b(?:let|var)\s+' + re.escape(owner) + r'\b', ln) and SRC_LINE_CALL_RE.search(ln):
                            anchors.append(j)
                            break
                else:
                    for lo, hi, cname in class_spans:
                        if hi is not None and lo < m.start() < hi:
                            anchors = instantiation_src_lines(lines, cname)
                            element = cname
                            break
                if not anchors:
                    continue

                # Surface: the owner's own fill, else the page's.
                page = _page_background(text)
                bg_re = (r'\b' + re.escape(owner) + r'\s*\.\s*backgroundColor\s*=\s*') if owner \
                    else r'(?<![\w.])(?:self\s*\.\s*)?backgroundColor\s*=\s*'
                background = page
                bm = re.search(bg_re, text)
                if bm:
                    p = parse_focus_color(text, bm.end(), _statement_range(text, bm.end()))
                    if p and p[0] is not None and p[1] > 0:
                        background = p[0]

                ratio = contrast_ratio_rgb(ring_rgb, background)
                # The scope the ring is written in: widths and shadows are read from the same function.
                scope_lo, scope_hi = 0, len(text)
                for o, cl in sorted(((o, matching_close(text, o)) for o in
                                     [i for i, ch in enumerate(text) if ch == "{" and i < m.start()]),
                                    key=lambda p: -p[0]):
                    if cl is not None and o < m.start() < cl and re.search(r'\bfunc\b', text[max(0, o - 160):o]):
                        scope_lo, scope_hi = o, cl
                        break
                recv = re.escape(receiver) if receiver else ""
                width = None
                for wm in re.finditer(r'(?<!\w)' + recv + r'borderWidth\s*=(?!=)\s*', text[scope_lo:scope_hi]):
                    pos = scope_lo + wm.end()
                    g = ff.gated_range(pos, scope_lo + wm.start(), None, True, value_end=_statement_range(text, pos))
                    if g is None:
                        continue
                    n = re.match(r'\s*([0-9.]+)', text[g[0]:g[1]])
                    if n:
                        width = float(n.group(1))
                        break
                width = 1.0 if width is None else width
                shadow = False
                for sm in re.finditer(r'(?<!\w)' + recv + r'shadowOpacity\s*=(?!=)\s*', text[scope_lo:scope_hi]):
                    pos = scope_lo + sm.end()
                    g = ff.gated_range(pos, scope_lo + sm.start(), None, True, value_end=_statement_range(text, pos))
                    if g is None:
                        continue
                    n = re.match(r'\s*([0-9.]+)', text[g[0]:g[1]])
                    if n and float(n.group(1)) > 0:
                        shadow = True

                for anchor in anchors:
                    if ratio < 3.0:
                        add("UIKIT_FOCUS_RING_CONTRAST", "FAIL", anchor, element,
                            f"focus ring contrast ratio {ratio:.2f}:1 is below 3:1 minimum — focus indicator may be difficult to perceive")
                    if width < 2.0 and not shadow:
                        add("UIKIT_FOCUS_RING_COLOR_ONLY", "FAIL", anchor, element,
                            f"focus indicator is a {width:g}pt line with no shadow — only its colour tells it apart; add weight (2pt or more) or a shadow")
    return findings


MARKDOWN_LINK_RE = re.compile(r'\[[^\]]+\]\(https?://[^)]+\)')
TEXT_IDENT_RE = re.compile(r'^\s*Text\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)')
TEXT_LITERAL_RE = re.compile(r'^\s*Text\s*\(\s*"')
TEXT_OPEN_RE = re.compile(r'^\s*Text\s*\(\s*$')          # `Text(` with its argument on the next line
TEXT_HELPER_CALL_RE = re.compile(r'Text\s*\(\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\(')


def function_body(text, name):
    """The body of `func <name>(...) -> ... { ... }`, if the file defines it."""
    m = re.search(r'func\s+' + re.escape(name.split(".")[-1]) + r'\s*\(', text)
    if not m:
        return None
    start = text.find("{", m.end())
    if start < 0:
        return None
    depth = 0
    for k in range(start, len(text)):
        if text[k] == "{":
            depth += 1
        elif text[k] == "}":
            depth -= 1
            if depth == 0:
                return text[start:k]
    return None


def attributed_definition(text, name):
    """The body of `var/let <name>: AttributedString { ... }` (or `= { ... }()`), if present."""
    m = re.search(r'(?:var|let)\s+' + re.escape(name) + r'\s*(?::\s*AttributedString)?\s*(?:=|\{)', text)
    if not m:
        return None
    start = text.find("{", m.end() - 1)
    if start < 0:
        return text[m.start():m.start() + 800]
    depth = 0
    for k in range(start, len(text)):
        if text[k] == "{":
            depth += 1
        elif text[k] == "}":
            depth -= 1
            if depth == 0:
                return text[start:k]
    return None


def check_swiftui_inline_link_colour(files):
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "import SwiftUI" not in text:
            continue
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.strip().startswith("//"):
                continue
            literal = TEXT_LITERAL_RE.search(line)
            ident = TEXT_IDENT_RE.search(line)
            opened = TEXT_OPEN_RE.search(line)
            call = TEXT_HELPER_CALL_RE.search(line)
            if not literal and not ident and not opened and not call:
                continue
            window = modifier_chain_window(lines, i, max_lines=30)
            chain = "\n".join(l for _, l in window)
            if not literal and not ident:
                call = TEXT_HELPER_CALL_RE.search(re.sub(r'\s+', ' ', chain))
                if not call:
                    continue
            src = [idx for idx, l in window if SRC_LINE_CALL_RE.search(l)]
            if not src and window and not _file_tags_itself(lines):
                src = [window[0][0]]
            if not src:
                continue

            link_words = None
            underlined = bool(re.search(r'\.underline\s*\(', chain))
            if literal:
                m = MARKDOWN_LINK_RE.search(line)
                if m:
                    link_words = re.match(r'\[([^\]]+)\]', m.group(0)).group(1)
                    before = line[:m.start()].split('"', 1)[-1]
                    after = line[m.end():].rsplit('"', 1)[0]
                    if not (before.strip() or after.strip()):
                        link_words = None  # the whole text is the link: nothing to tell it from
            elif call and not ident:
                body = function_body(text, call.group(1))
                if body and re.search(r'\.link\s*=', body):
                    link_words = "link"
                    m = re.search(r'link:\s*"([^"]+)"', chain)
                    if m:
                        link_words = m.group(1)
                    underlined = underlined or bool(re.search(r'\.underlineStyle\s*=|inlinePresentationIntent\s*=\s*\.stronglyEmphasized', body))
            elif ident:
                body = attributed_definition(text, ident.group(1))
                if body and re.search(r'\.link\s*=', body):
                    link_words = "link"
                    underlined = underlined or bool(re.search(r'\.underlineStyle\s*=|inlinePresentationIntent\s*=\s*\.stronglyEmphasized', body))
            if link_words is None or underlined:
                continue
            findings.append({
                "check": "SWIFTUI_INLINE_LINK_COLOR_ONLY", "severity": "VALIDATE",
                "file": path, "line": src[-1] + 1, "element": link_words,
                "detail": f"link '{link_words}' is set apart from the text around it by colour only — it has no underline (3:1 against the text is needed)",
            })
    return findings


# MARK: - State trait, button, form label, custom action, pointer cancellation
#
# BB40277 / BB40001 / BB40034 / BB40093 / BB40094 / BB40190 / BB40191 / BB40136 / BB40137 for SwiftUI.
# Every finding is anchored at the construct's `.srcLine()` and consumed by SourceRuleFindingsWorkflow.
#
#   SWIFTUI_NATIVE_STATE_OK          PASS      BB40277
#   SWIFTUI_BUTTON_NOT_INTERACTIVE   VALIDATE  BB40001
#   SWIFTUI_BUTTON_STATE_NOT_DEFINED FAIL      BB40079
#   SWIFTUI_FIELD_NO_VISIBLE_LABEL   FAIL      BB40093
#   SWIFTUI_FIELD_VISIBLE_LABEL      PASS      BB40094
#   SWIFTUI_GESTURE_NO_CUSTOM_ACTION FAIL      BB40190
#   SWIFTUI_GESTURE_CUSTOM_ACTION    PASS      BB40191
#   SWIFTUI_TOUCH_DOWN_ACTION        FAIL      BB40136
#   SWIFTUI_TOUCH_UP_ACTION          PASS      BB40137

NATIVE_CONTROL_RE = re.compile(
    r'^\s*(Button|Toggle|Slider|Stepper|TextField|SecureField|ProgressView|Picker|Link)\s*[\(\{]')
INTERACTIVE_KINDS = ("Button", "Toggle", "Slider", "Stepper", "Picker", "Link", "TextField", "SecureField")
GESTURE_TRIGGER_RE = re.compile(
    r'\.(?:gesture|simultaneousGesture|highPriorityGesture)\s*\(|\.onLongPressGesture\b')
COMPLEX_GESTURE_RE = re.compile(r'\b(?:DragGesture|MagnificationGesture|RotationGesture|LongPressGesture)\b')
ZERO_DURATION_RE = re.compile(r'minimumDuration\s*:\s*0(?:\.0*)?\s*[,)]')
ZERO_DISTANCE_RE = re.compile(r'minimumDistance\s*:\s*0(?:\.0*)?\s*[,)]')
TOUCH_UP_RE = re.compile(r'\.onTapGesture\b|\bTapGesture\s*\(')


# XCTest-only rules, switched on by `--xctest`. Off (the default) the output is exactly what
# the overlay framework has always read; on, it adds what only the XCTest framework consumes:
# untagged SwiftUI files anchored on each control's line, and the wider loading-indicator rule.
XCTEST_RULES = False

_TAGS_ITSELF = {}


def _file_tags_itself(lines):
    """Whether this file uses `.srcLine()` anywhere. A SwiftUI file that never does is anchored
    on each control's own line instead, so a screen needs no `.srcLine()` to be checked."""
    if lines is None or not XCTEST_RULES:
        return True
    hit = _TAGS_ITSELF.get(id(lines))
    if hit is None or hit[0] is not lines:
        # Only SwiftUI files fall back: UIKit screens are tagged at run time by the auto-tagger.
        swiftui = any(l.strip() == "import SwiftUI" for l in lines)
        tagged = any(SRC_LINE_CALL_RE.search(l) for l in lines if not l.lstrip().startswith("//"))
        hit = (lines, not swiftui or tagged)
        _TAGS_ITSELF[id(lines)] = hit
    return hit[1]


def _first_src(window, lines=None):
    for idx, l in window:
        if SRC_LINE_CALL_RE.search(l):
            return idx
    if window and not _file_tags_itself(lines):
        return window[0][0]
    return None


def _chain_before(lines, i, max_back=12):
    """Modifier lines written directly above line i (a `.x(` continuation chain), joined."""
    out = []
    j = i - 1
    while j >= 0 and i - j <= max_back:
        st = lines[j].strip()
        if st.startswith("."):
            out.append(lines[j])
            j -= 1
            continue
        if st == "" or st.startswith("//"):
            j -= 1
            continue
        break
    return "\n".join(out)


FORM_FIELD_RE = re.compile(r'^\s*(TextField|SecureField|TextEditor|Toggle|Slider)\s*[\(\{]')
FORM_CONTROL_RE = re.compile(
    r'^\s*(?:TextField|SecureField|TextEditor|Toggle|Slider|Stepper|Picker|DatePicker|ColorPicker)\s*[\(\{]')
# A field of the app's own: MyField(text: $email)
OWN_FIELD_RE = re.compile(r'^\s*[A-Z]\w*\s*\(.*\b(?:text|value)\s*:\s*\$')
VISIBLE_TEXT_RE = re.compile(r'\b(?:Text|Label)\s*\((?!\s*"")')


def _code(line):
    """The line without its string literals and trailing comment, so braces in them don't count."""
    return re.sub(r'//.*', '', STRING_LITERAL_RE.sub('""', line))


@functools.lru_cache(maxsize=200_000)
def _net_depth(line):
    code = _code(line)
    return sum(code.count(c) for c in "{(") - sum(code.count(c) for c in "})")


def _enclosing_opener(lines, i):
    """Index of the line that opens the block line i sits directly in, or None."""
    depth = 0
    for j in range(i - 1, -1, -1):
        depth += _net_depth(lines[j])
        if depth > 0:
            return j
    return None


def _without_prose(text):
    """The source with block comments emptied and multi-line strings shortened, line numbers
    kept: neither is code, so a brace in one must not count."""
    def blank(m):
        # Every character str.splitlines() breaks at, not only a newline, or the lines shift.
        breaks = "".join(c for c in m.group(0) if c in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")
        return ('"text"' if m.group(0).startswith('"') else "") + breaks
    return re.sub(r'""".*?"""|(?m:^[ \t]*)/\*.*?\*/', blank, text, flags=re.S)


def _view_block_end(lines, start):
    depth = 0
    for j in range(start, len(lines)):
        depth += _net_depth(lines[j])
        if depth <= 0:
            return j
    return len(lines) - 1


def _is_row(lines, opener):
    return opener is not None and re.match(r'\s*HStack\b', lines[opener]) is not None


def _says_something(source):
    """Whether the first string literal in `source` has words of its own, not only a value put
    in with `\\(...)`: "Font size \\(n)" names a slider, "\\(n)" only shows its value."""
    start = source.find('"')
    if start < 0:
        return False
    k, words = start + 1, ""
    while k < len(source) and source[k] != '"':
        if source.startswith("\\(", k):
            depth, k = 1, k + 2
            while k < len(source) and depth:
                depth += {"(": 1, ")": -1}.get(source[k], 0)
                k += 1
            continue
        words += source[k]
        k += 1
    return re.search(r'[^\W\d_]', PRINTF_RE.sub("", words)) is not None


PRINTF_RE = re.compile(r'%[-+0#]*\d*(?:\.\d+)?(?:l{0,2}[dufegxX]|@)')
NUMERIC_VALUE_RE = re.compile(r'\b(?:Int|Double|Float)\s*\(|\.count\b|specifier:|format:|\.rounded\b|\.formatted\b')
ON_OFF_RE = re.compile(r'\?\s*"(?:on|off|yes|no|enabled|disabled)"\s*:\s*"(?:on|off|yes|no|enabled|disabled)"', re.I)


def _only_a_value(source):
    """Whether the Text in `source` shows a number or a state ("50%", "12/280", On/Off) and so
    does not say what the field beside it is. Anything unclear is taken for a label."""
    m = re.search(r'\b(?:Text|Label)\s*\(', source)
    if not m:
        return False
    args, depth = source[m.end():], 1
    for k, c in enumerate(STRING_LITERAL_RE.sub(lambda s: "x" * len(s.group(0)), args)):
        depth += {"(": 1, ")": -1}.get(c, 0)
        if depth == 0:
            args = args[:k]
            break
    if ON_OFF_RE.search(args):
        return True
    if '"' not in args:
        return re.search(r',\s*format:|\.formatted\b', args) is not None
    if _says_something(args):
        return False
    return "\\(" not in args or NUMERIC_VALUE_RE.search(args) is not None or "%" in args


def _names_something(block):
    """Whether the lines of a block show text that could name a field: not a value, and not the
    title of a button in it."""
    k = 0
    while k < len(block):
        if re.match(r'\s*(?:Button|Link|NavigationLink|Menu)\s*[\(\{]', block[k]):
            k = _view_block_end(block, k) + 1
            while k < len(block) and re.match(r'\s*\}?\s*label:', block[k]):
                k = _view_block_end(block, k) + 1
            continue
        if not block[k].strip().startswith("//") and VISIBLE_TEXT_RE.search(block[k]) \
                and not _only_a_value("\n".join(block[k:_view_block_end(block, k) + 1])):
            return True
        k += 1
    return False


def _is_text_group(block):
    """Whether a block holds nothing but text: a title with a subtitle under it."""
    inner, k, found = block[1:-1], 0, False
    while k < len(inner):
        st = inner[k].strip()
        if st.startswith("Text"):
            found = True
        elif st and not st.startswith((".", "//")):
            return False
        k = _view_block_end(inner, k) + 1
    return found and _names_something(inner)


BRANCH_RE = re.compile(r'(?:\}\s*else\b.*\{|case\b.*:|default\s*:)\s*$')
OWN_ROW_TITLE_RE = re.compile(
    r'([A-Z]\w*)\s*\(\s*(?:"[^"]+"|(?:.*?[\s,(])?(?:title|label|name|text)\s*:\s*"[^"]+")')
CONTROL_TYPE_TITLES = {"text editor", "texteditor", "slider", "sliders", "toggle", "toggles"}


def _stays_in_the_stack(lines, j, i):
    """Whether the Text at line j of a ZStack is still seen once the field at line i is filled
    in: it is moved out of the way, or the field is moved down to leave room for it."""
    text = "\n".join(lines[j:i])
    if re.search(r'\.opacity\s*\([^)\n]*\.isEmpty\s*\?\s*(?!0\b)[\d.]+\s*:\s*0(?:\.0)?\s*\)', text):
        return False
    if re.search(r'\.(?:offset|position)\s*\(', text) \
            or re.search(r'\.padding\s*\(\s*\.(?:top|bottom)\s*,[^)\n]*\?', text):
        return True
    below = re.search(r'\.padding\s*\(\s*\.top\s*,\s*(\d+)',
                      modifiers_at_depth_zero(modifier_chain_window(lines, i, max_lines=60)))
    return below is not None and int(below.group(1)) >= 14 \
        and re.search(r'\.padding\s*\(\s*(?:\)|\d|\.(?:top|vertical|all)\b|\[)', text) is None


def _labelled_above(lines, i, name="", max_back=8):
    """Whether a text label is on screen before the field at line i: a sibling written above or
    beside it, a row of text above it, LabeledContent, or the title of a Section holding
    nothing else to fill in, when that title says what the field is called. Follows the view
    structure, so a label belonging to another field, or a placeholder laid over this one in a
    ZStack, does not count."""
    text_input = re.match(r'\s*(?:TextField|SecureField)\b', lines[i]) is not None
    parent = _enclosing_opener(lines, i)
    j, visited = i - 1, 0
    while j >= 0 and visited < max_back:
        line, st = lines[j], lines[j].strip()
        if st == "" or st.startswith("//"):
            j -= 1
            continue
        visited += 1
        if j != parent and parent is not None and BRANCH_RE.match(st):
            j = parent  # the other branch is never on screen together with this one
        if j == parent:
            line, st = lines[j], lines[j].strip()
            if st.startswith("LabeledContent"):
                return True
            if st.startswith("Section"):
                block = lines[j:_view_block_end(lines, j) + 1]
                titled = re.match(r'\s*Section\s*\(\s*(?:header\s*:\s*Text\s*\(\s*)?"([^"]+)"', "\n".join(block)) \
                    or re.search(r'header:\s*\{\s*(?:Text|Label)\s*\(\s*"([^"]+)"', "\n".join(block))
                if not titled or sum(1 for l in block if FORM_CONTROL_RE.match(l)) != 1:
                    return False
                # "Invalid" over an email field is a heading, not its label.
                title, name = titled.group(1).lower(), name.lower()
                if re.match(r'\s*(?:TextEditor|Slider)\b', lines[i]):
                    # Neither shows a name of its own to compare with; "Slider" only says what it is.
                    return title.strip() not in CONTROL_TYPE_TITLES
                if text_input and re.search(r'@|://|\d{3}', name):
                    return True  # an example of what to type, not another name
                return not text_input if name == "" else name in title or title in name
            # A row of the app's own, given its title: SettingRow(title: "Wi-Fi") { Toggle… }
            own_row = OWN_ROW_TITLE_RE.match(st)
            if own_row and (not text_input or (
                    re.search(r'(?:Row|Field)$', own_row.group(1))
                    and sum(1 for l in lines[j:_view_block_end(lines, j) + 1] if FORM_CONTROL_RE.match(l)) == 1)):
                return True
            if re.match(r'(?:(?:private|public|static|fileprivate|internal)\s+)*(?:var|func|struct)\b|@ViewBuilder', st):
                return False
            parent = _enclosing_opener(lines, j)
            j -= 1
            continue
        if _net_depth(line) < 0:
            # The end of something written over several lines: step over it as one sibling.
            depth, k = _net_depth(line), j
            while depth < 0 and k > 0:
                k -= 1
                depth += _net_depth(lines[k])
            block = lines[k:j + 1]
            opener = lines[k].strip()
            j = k - 1
            if opener.startswith("."):
                continue  # a modifier of the sibling above
            if any(FORM_CONTROL_RE.match(l) or OWN_FIELD_RE.match(l) for l in block):
                return False  # what is above belongs to that field
            if re.match(r'(?:if|switch)\b', opener):
                continue  # not always there, so neither a label nor the end of the search
            if NATIVE_CONTROL_RE.match(lines[k]):
                if _is_row(lines, parent):
                    continue  # a button in the same row does not take the label away
                return False
            if re.match(r'Text\s*\(|Label\s*[\(\{]', opener):
                if _only_a_value("\n".join(block)):
                    continue
                return True
            if opener.startswith("HStack") or (re.match(r'[VZ]Stack', opener) and _is_row(lines, parent)):
                if _names_something(block):
                    return True
                if any(_only_a_value(l) for l in block):
                    continue
            if opener.startswith("VStack") and _is_text_group(block):
                return True
            if not st.startswith("}"):
                continue  # a shape or image written over several lines
            return False
        if FORM_CONTROL_RE.match(line) or OWN_FIELD_RE.match(line):
            return False
        if NATIVE_CONTROL_RE.match(line):
            if not _is_row(lines, parent):
                return False
            j -= 1
            continue
        if re.match(r'(?:Text|Label)\s*\((?!\s*"")|Label\s*\{', st) and not _only_a_value(line):
            # Directly in a ZStack it is drawn over the field: a placeholder, gone once you type.
            # Moved out of the way, it is a floating label and stays.
            if parent is None or not lines[parent].strip().startswith("ZStack"):
                return True
            return _stays_in_the_stack(lines, j, i)
        j -= 1
    return False


def _labelled_after(lines, window_end, parent):
    """Whether the next thing in the same row is text — a switch with its label to the right."""
    if not _is_row(lines, parent):
        return False
    for j in range(window_end + 1, len(lines)):
        st = lines[j].strip()
        if st == "" or st.startswith("//"):
            continue
        if re.match(r'(?:Text|Label)\s*\((?!\s*"")', st):
            return not _only_a_value("\n".join(lines[j:_view_block_end(lines, j) + 1]))
        if st.startswith("VStack"):
            block = lines[j:_view_block_end(lines, j) + 1]
            return _names_something(block) \
                and not any(FORM_CONTROL_RE.match(l) for l in block)
        return False
    return False


def _captioned_below(lines, window_end):
    """Whether the next thing after a slider is text that names it, and not the label of a
    field that follows."""
    def next_code(j):
        while j < len(lines) and (lines[j].strip() == "" or lines[j].strip().startswith("//")):
            j += 1
        return j
    j = next_code(window_end + 1)
    if j >= len(lines) or not re.match(r'\s*(?:Text|Label)\s*\(', lines[j]):
        return False
    end = _view_block_end(lines, j)
    if not _says_something("\n".join(lines[j:end + 1])):
        return False
    after = next_code(end + 1)
    while after < len(lines) and lines[after].strip().startswith("."):
        after = next_code(_view_block_end(lines, after) + 1)
    return after >= len(lines) or not FORM_CONTROL_RE.match(lines[after])


def _labels_hidden_around(lines, i):
    """Whether a view around line i hides the labels of all controls in it with .labelsHidden()."""
    j = _enclosing_opener(lines, i)
    while j is not None and not re.match(
            r'\s*(?:@\w+\s+)*(?:(?:private|public|static|fileprivate|internal)\s+)*(?:var|func|struct)\b', lines[j]):
        window = modifier_chain_window(lines, j, max_lines=len(lines))
        if re.search(r'\.labelsHidden\s*\(\s*\)', modifiers_at_depth_zero(window)):
            return True
        j = _enclosing_opener(lines, j)
    return False


def _own_src(window, lines):
    """The .srcLine() on the control itself, not one on a field inside its sheet or label."""
    depth = 0
    for idx, l in window:
        closers = re.match(r'\s*([)}\s]*)', l).group(1)
        if SRC_LINE_CALL_RE.search(l) and depth - sum(closers.count(c) for c in ")}") <= 0:
            return idx
        depth += _net_depth(l)
    return window[0][0] if window and not _file_tags_itself(lines) else None


def _draws_no_text(head, whole):
    """Whether a Toggle's label is an icon, or a view of the app's own: no text to read here."""
    if re.search(r'\.labelStyle\s*\(\s*(?:\.iconOnly\b|IconOnlyLabelStyle\b)', whole):
        return True
    shown = re.sub(r'\.accessibility\w+\s*\(\s*Text\s*\(', "(", whole)
    return re.match(r'\s*Toggle\s*(?:\(\s*isOn\b|\{)', head) is not None and not VISIBLE_TEXT_RE.search(shown)


def _missing_visible_label(lines, i, kind, window, name=""):
    """Why the form field at line i, called `name`, has no label people can see, or None when
    it has one."""
    if kind == "Toggle":
        # A Toggle draws its own label unless that is hidden or empty.
        if re.search(r'\.labelsHidden\s*\(\s*\)', modifiers_at_depth_zero(window)) or _labels_hidden_around(lines, i):
            reason = "Toggle's label is hidden with .labelsHidden(), and it"
        elif re.match(r'\s*Toggle\s*\(\s*"\s*"\s*,', "\n".join(l for _, l in window)):
            reason = "Toggle's label is empty, and it"
        else:
            return None
        if _labelled_after(lines, window[-1][0], _enclosing_opener(lines, i)):
            return None
    elif kind == "Slider":
        reason = "Slider does not show its own label on iOS, and it"
        if _captioned_below(lines, window[-1][0]):
            return None
    else:
        reason = kind
    if _labelled_above(lines, i, name):
        return None
    return f"{reason} has no visible text label above or beside it"


# MARK: - BB40079 for SwiftUI: disabled state of a button not defined
#
#   SWIFTUI_BUTTON_STATE_NOT_DEFINED   FAIL   BB40079   (WCAG 4.1.2 Name, Role, Value, A)
#
# A Button that LOOKS disabled but is never put in the disabled state still reads as an enabled
# button to VoiceOver and Switch Control: the user hears a plain "Submit, button" and gets no
# response. This is a port of the SwiftSyntax ButtonDisabledStateRule, so the two agree.
#
# Looks disabled (anywhere in the Button, its label closure or its modifiers):
#   - `.opacity(...)` holding a conditional dim: `.opacity(valid ? 1 : 0.5)`;
#   - `.foregroundColor` / `.foregroundStyle` / `.background` / `.tint` / `.accentColor` / `.fill`
#     holding a ternary with a gray, `.secondary` or `disabled` branch;
#   - `.allowsHitTesting(false)`, or any condition other than a literal `true`.
# Accepted as defined: `.disabled(...)` on the button or on any container around it, or
# `.notEnabled` in an `.accessibilityAddTraits`.
# Not a disabled look: a ternary whose condition is about another state (pressed, highlighted,
# selected, focused, hovered, colour scheme, scene phase, or an existing isEnabled).
# A fixed `.opacity(0.4)` with no condition is NOT reported by this rule, and neither is a
# custom ButtonStyle that ignores isEnabled.

DIM_COLOR_RE = re.compile(
    r'\.(?:gray|grey|lightGray|darkGray|systemGray[2-6]?|secondary|tertiary|quaternary|'
    r'secondaryLabel|tertiaryLabel|quaternaryLabel|placeholderText)\b|[dD]isabled')
DIM_NOISE_WORDS = ("pressed", "highlight", "select", "focus", "hover", "colorscheme",
                   "dark", "scenephase", "isenabled")
DIM_COLOR_MODIFIERS = {"foregroundColor", "foregroundStyle", "background", "tint", "accentColor", "fill"}
PARTIAL_ALPHA_RE = re.compile(r'^\d[\d_]*\.\d[\d_]*$')
MODIFIER_CALL_RE = re.compile(r'\.([A-Za-z_]\w*)\s*\(')
BUTTON_CALL_RE = re.compile(r'(?<![\w.])Button\s*[({]')
TYPE_KEYWORD_BEFORE_RE = re.compile(r'(?:struct|class|enum|extension|func|protocol|typealias)\s+$')


def _scan_text(text):
    """(source, mask) of equal length. `source` has comments blanked; `mask` also has every string
    literal replaced by filler, so brackets, `?` and `:` found in `mask` are real code."""
    src, mask = list(text), list(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                src[k] = mask[k] = " "
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if text[k] != "\n":
                    src[k] = mask[k] = " "
            i = j
        elif c == '"':
            j = i + 1
            while j < n and text[j] != '"' and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            j = min(j + 1, n)
            for k in range(i, j):
                if text[k] != "\n":
                    mask[k] = "S"
            i = j
        else:
            i += 1
    return "".join(src), "".join(mask)


def _is_ternary_mark(mask, i):
    """`?` written as the ternary operator, with space on both sides (not `x?.y`, `x ?? y`)."""
    return (mask[i] == "?" and i > 0 and mask[i - 1].isspace()
            and i + 1 < len(mask) and mask[i + 1].isspace())


def _ternary_spans(mask):
    """(cond_start, question, colon, end) for every ternary in `mask`, nested ones included."""
    spans, n = [], len(mask)
    for q in range(n):
        if not _is_ternary_mark(mask, q):
            continue
        depth, j = 0, q - 1
        while j >= 0:
            c = mask[j]
            if c in ")]}":
                depth += 1
            elif c in "([{":
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0 and c in ",:":
                break
            j -= 1
        cond_start = j + 1
        depth, nest, k = 0, 0, q + 1
        while k < n:
            c = mask[k]
            if c in "([{":
                depth += 1
            elif c in ")]}":
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0:
                if _is_ternary_mark(mask, k):
                    nest += 1
                elif c == ":":
                    if nest == 0:
                        break
                    nest -= 1
            k += 1
        colon = k
        depth, e = 0, colon + 1
        while e < n:
            c = mask[e]
            if c in "([{":
                depth += 1
            elif c in ")]}":
                if depth == 0:
                    break
                depth -= 1
            elif c == "," and depth == 0:
                break
            e += 1
        if colon < n:
            spans.append((cond_start, q, colon, e))
    return spans


def _is_partial_alpha(expr):
    expr = expr.strip()
    if not PARTIAL_ALPHA_RE.match(expr):
        return False
    return 0 < float(expr.replace("_", "")) < 1


def _call_arguments(src, mask, open_idx):
    close = matching_close(mask, open_idx)
    return (None, None) if close is None else (close, src[open_idx + 1:close])


def _expr_dims(expr, numeric):
    """A dimmed look: a partial alpha (numeric slots), a gray / disabled colour, or a colour made
    translucent with `.opacity(0.5)` / `.withAlphaComponent(0.5)`."""
    if numeric and _is_partial_alpha(expr):
        return True
    if DIM_COLOR_RE.search(expr):
        return True
    _, expr_mask = _scan_text(expr)
    for m in MODIFIER_CALL_RE.finditer(expr_mask):
        if m.group(1) in ("opacity", "withAlphaComponent"):
            close, args = _call_arguments(expr, expr_mask, m.end() - 1)
            if close is not None and _is_partial_alpha(args.split(",")[0]):
                return True
    return False


def has_dimming_ternary(src, mask, numeric):
    """A ternary in the text with a dimmed branch and a condition about something other than
    another state."""
    for cs, q, colon, end in _ternary_spans(mask):
        condition = src[cs:q].lower()
        if any(word in condition for word in DIM_NOISE_WORDS):
            continue
        if _expr_dims(src[q + 1:colon], numeric) or _expr_dims(src[colon + 1:end], numeric):
            return True
    return False


def _chain_calls(src, mask, start):
    """(name, args, end) for each `.name(...)` modifier written straight after `start`."""
    calls, i, n = [], start, len(mask)
    while True:
        m = re.match(r'\s*\.([A-Za-z_]\w*)', mask[i:])
        if not m:
            return calls, i
        j, args = i + m.end(), ""
        if j < n and mask[j] == "(":
            close, args = _call_arguments(src, mask, j)
            if close is None:
                return calls, i
            j = close + 1
        t = re.match(r'[ \t]*\{', mask[j:])
        if t:
            close = matching_close(mask, j + t.end() - 1)
            if close is None:
                return calls, i
            j = close + 1
        calls.append((m.group(1), args, j))
        i = j


def _button_construct_end(mask, start):
    """End of `Button(...)` plus its trailing closures (action, `label: { }`)."""
    n = len(mask)
    i = start + len("Button")
    while i < n and mask[i].isspace():
        i += 1
    if i < n and mask[i] == "(":
        close = matching_close(mask, i)
        if close is None:
            return None
        i = close + 1
    while True:
        m = re.match(r'\s*(?:[A-Za-z_]\w*\s*:\s*)?\{', mask[i:])
        if not m:
            return i
        close = matching_close(mask, i + m.end() - 1)
        if close is None:
            return None
        i = close + 1


def _container_disables(src, mask, start):
    """`.disabled(...)` on any container the button sits in: `VStack { Button }.disabled(x)`."""
    depth = 0
    for j in range(start - 1, -1, -1):
        c = mask[j]
        if c == "}":
            depth += 1
        elif c == "{":
            if depth:
                depth -= 1
                continue
            close = matching_close(mask, j)
            if close is not None and any(name == "disabled"
                                         for name, _, _ in _chain_calls(src, mask, close + 1)[0]):
                return True
    return False


def check_swiftui_button_disabled_state(files):
    findings = []
    for path in files:
        raw = path.read_text(encoding="utf-8", errors="ignore")
        if "import SwiftUI" not in raw or "Button" not in raw:
            continue
        src, mask = _scan_text(raw)
        lines = raw.splitlines()
        seen = set()
        for m in BUTTON_CALL_RE.finditer(mask):
            if TYPE_KEYWORD_BEFORE_RE.search(mask[max(0, m.start() - 12):m.start()]):
                continue
            construct_end = _button_construct_end(mask, m.start())
            if construct_end is None:
                continue
            calls, span_end = _chain_calls(src, mask, construct_end)
            span_src, span_mask = src[m.start():span_end], mask[m.start():span_end]

            reason = None
            defined = False
            for cm in MODIFIER_CALL_RE.finditer(span_mask):
                name = cm.group(1)
                close, args = _call_arguments(span_src, span_mask, cm.end() - 1)
                if close is None:
                    continue
                args_mask = span_mask[cm.end():close]
                if name == "disabled" or (name == "accessibilityAddTraits" and "notEnabled" in args):
                    defined = True
                elif reason is None and name == "allowsHitTesting":
                    if args.split(",")[0].strip() != "true":
                        reason = f"touches are blocked with .allowsHitTesting({args.strip()})"
                elif reason is None and name == "opacity" and has_dimming_ternary(args, args_mask, True):
                    reason = f"it is dimmed conditionally with .opacity({' '.join(args.split())})"
                elif reason is None and name in DIM_COLOR_MODIFIERS and \
                        has_dimming_ternary(args, args_mask, False):
                    reason = f"its .{name}(...) switches to a gray colour conditionally"
            if reason is None or defined or _container_disables(src, mask, m.start()):
                continue

            src_hit = re.search(r'\.srcLine\s*\(', span_src)
            if src_hit:
                anchor = src[:m.start() + src_hit.start()].count("\n")
            elif not _file_tags_itself(lines):
                anchor = src[:m.start()].count("\n")
            else:
                continue
            if anchor in seen:
                continue
            seen.add(anchor)
            first = lines[src[:m.start()].count("\n")]
            label = QUOTED_LABEL_RE.search(first) or ACCESSIBILITY_LABEL_RE.search(span_src)
            findings.append({
                "check": "SWIFTUI_BUTTON_STATE_NOT_DEFINED", "severity": "FAIL", "file": path,
                "line": anchor + 1, "element": label.group(1) if label else "",
                "detail": f"the button looks disabled ({reason}) but has no .disabled(...), so VoiceOver "
                          "and Switch Control still treat it as an enabled button",
            })
    return findings


# MARK: - BB40079 for UIKit: disabled state of a UIButton not defined
#
#   UIKIT_BUTTON_STATE_NOT_DEFINED   FAIL   BB40079   (WCAG 4.1.2 Name, Role, Value, A)
#
# The UIKit half of the same SwiftSyntax ButtonDisabledStateRule the SwiftUI check ports. A
# `UIButton` (or a subclass declared in the file) that LOOKS disabled without `isEnabled`:
#   - `alpha = 0.5`, or a gray / dimmed `backgroundColor`, `tintColor` or
#     `setTitleColor(_, for: .normal)`, when conditional (inside an `if`, or a ternary);
#   - `isUserInteractionEnabled = false` (or any value other than `true`).
# Accepted as defined, anywhere in the same type: `button.isEnabled = ...` (also `$0.isEnabled`
# in a forEach, or through a `for` loop over the button), `.notEnabled` in its
# `accessibilityTraits`, a `configurationUpdateHandler`, or an `isEnabled` override in a button
# subclass. Conditions about pressed / highlighted / selected / focused / hovered / colour scheme /
# an existing isEnabled are state styling, not a disabled look.
#
# The finding is anchored where the button is declared (`.srcLine()`-tagged, or the declaration
# line in a file that tags nothing), the identity a live UIButton carries as "src:<file>:<line>".

SCOPE_RE = re.compile(r'\b(class|struct|enum|extension)\s+([A-Za-z_][\w.]*)([^{;]*)\{')
NOT_A_TYPE_NAME = {"func", "var", "let", "init", "subscript", "deinit", "typealias", "protocol"}
FUNC_RE = re.compile(r'\bfunc\s+[^\s(<{]+\s*(?:<[^>{]*>)?\s*\(')
INIT_RE = re.compile(r'\binit\s*[?!]?\s*\(')
BINDING_RE = re.compile(r'\b(?:let|var)\s+([A-Za-z_]\w*)\s*(?::\s*([^=\n{;]+))?')
CONSTRUCTION_RE = re.compile(r'\s*=\s*([A-Za-z_]\w*)\s*(?:\(|\.\s*[A-Za-z_]\w*\s*\()')
ASSIGNMENT_RE = re.compile(r'(?<![\w.$])([A-Za-z_$][\w$]*(?:\s*\.\s*[A-Za-z_]\w*)*)\s*=(?!=)')
SET_TITLE_COLOR_RE = re.compile(r'(?<![\w.])((?:self\s*\.\s*)?[A-Za-z_]\w*)\s*\.\s*setTitleColor\s*\(')
FOR_IN_RE = re.compile(r'\bfor\s+([A-Za-z_]\w*)\s+in\s+([^{]*)\{')
IF_RE = re.compile(r'(?<![\w.#])if\b')
DECL_KEYWORD_BEFORE_RE = re.compile(r'\b(?:let|var)\s+$')
UIKIT_COLOR_MEMBERS = {"backgroundColor", "tintColor"}


def _strip_optional(type_text):
    type_text = type_text.strip()
    while type_text[-1:] in ("?", "!"):
        type_text = type_text[:-1].rstrip()
    return type_text


def _type_scopes(mask):
    """(kind, name, parents, open, close) for every class / struct / enum / extension body."""
    scopes = []
    for m in SCOPE_RE.finditer(mask):
        name = m.group(2)
        if name in NOT_A_TYPE_NAME:
            continue
        rest = re.sub(r'\bwhere\b.*', "", m.group(3))
        rest = re.sub(r'<[^<>]*>', "", rest)
        parents = [p.strip() for p in rest.split(":", 1)[1].split(",")] if ":" in rest else []
        close = matching_close(mask, m.end() - 1)
        if close is not None:
            scopes.append((m.group(1), name, parents, m.end() - 1, close))
    return scopes


def _innermost(spans, pos):
    best = None
    for span in spans:
        if span[-2] < pos < span[-1] and (best is None or span[-2] > best[-2]):
            best = span
    return best


def _if_extent(mask, start):
    """(condition text, end offset) of the `if` chain at `start`, else-if / else branches included."""
    i, depth, n = start + 2, 0, len(mask)
    while i < n:
        c = mask[i]
        if c in "([":
            depth += 1
        elif c in ")]":
            depth -= 1
        elif c == "{" and depth <= 0:
            break
        i += 1
    if i >= n:
        return None
    condition = mask[start + 2:i]
    close = matching_close(mask, i)
    if close is None:
        return None
    end = close + 1
    while True:
        m = re.match(r'\s*else\b\s*', mask[end:])
        if not m:
            return condition, end
        j = end + m.end()
        if mask.startswith("{", j):
            close = matching_close(mask, j)
            return condition, (end if close is None else close + 1)
        if re.match(r'if\b', mask[j:]):
            nested = _if_extent(mask, j)
            return condition, (end if nested is None else nested[1])
        return condition, end


def _statement_end(mask, start):
    """End of the expression that begins at `start`: the first newline at depth 0 that does not
    continue it (a leading `?`, `:`, `.`, `&&`, `||` or operator on the next line, or a trailing one)."""
    depth, i, n = 0, start, len(mask)
    while i < n:
        c = mask[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                return i
            depth -= 1
        elif c == ";" and depth == 0:
            return i
        elif c == "\n" and depth == 0:
            tail = mask[start:i].rstrip()
            following = mask[i:].lstrip()
            if tail[-1:] in ("?", ":", "&", "|", "+", ",") or \
                    (following[:1] in ("?", ":", ".", "&", "|") and not following.startswith("//")):
                i += 1
                continue
            return i
        i += 1
    return n


def _split_top_level(text, sep=","):
    parts, depth, cur = [], 0, []
    for ch in text:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


class _UIKitButtonScan:
    """One file's UIKit button facts: which symbols are buttons, which assignments make one look
    disabled, and which define its state. Offsets are into the comment-blanked source."""

    def __init__(self, raw):
        self.src, self.mask = _scan_text(raw)
        self.scopes = _type_scopes(self.mask)
        self.button_types = self._button_types()
        self.funcs = self._function_bodies()
        self.ifs = self._ifs()
        self.symbols = {}            # name -> offset of its declaration
        self._collect_symbols()
        self.looks = {}              # (type, symbol) -> (offset, reason)
        self.defined = set()
        self.defined_for_all = set()
        self._walk()

    # -- declarations ------------------------------------------------------------------------
    def _button_types(self):
        types = {"UIButton"}
        classes = [(n, ps) for kind, n, ps, _, _ in self.scopes if kind == "class"]
        changed = True
        while changed:
            changed = False
            for name, parents in classes:
                if name not in types and types.intersection(parents):
                    types.add(name)
                    changed = True
        return types

    def _function_bodies(self):
        bodies = []
        for m in FUNC_RE.finditer(self.mask):
            close = matching_close(self.mask, m.end() - 1)
            if close is None:
                continue
            gap_end = self.mask.find("{", close)
            if gap_end < 0:
                continue
            if re.search(r'\bfunc\b|\bvar\b|\blet\b|;|\}', self.mask[close:gap_end]):
                continue
            body_close = matching_close(self.mask, gap_end)
            if body_close is not None:
                bodies.append((gap_end, body_close))
        return bodies

    def _ifs(self):
        found = []
        for m in IF_RE.finditer(self.mask):
            extent = _if_extent(self.mask, m.start())
            if extent:
                found.append((extent[0], m.start(), extent[1]))
        return found

    def _collect_symbols(self):
        for m in BINDING_RE.finditer(self.mask):
            name, annotation = m.group(1), m.group(2)
            if annotation and _strip_optional(annotation) in self.button_types:
                self.symbols.setdefault(name, m.start())
                continue
            construction = CONSTRUCTION_RE.match(self.mask, m.end())
            if construction and construction.group(1) in self.button_types:
                self.symbols.setdefault(name, m.start())
        for rx in (FUNC_RE, INIT_RE):
            for m in rx.finditer(self.mask):
                close = matching_close(self.mask, m.end() - 1)
                if close is None:
                    continue
                for param in _split_top_level(self.mask[m.end():close]):
                    pm = re.match(r'\s*([A-Za-z_]\w*)(?:\s+([A-Za-z_]\w*))?\s*:\s*(?:inout\s+)?([^=]+)', param)
                    if pm and _strip_optional(pm.group(3)) in self.button_types:
                        self.symbols.setdefault(pm.group(2) or pm.group(1), m.start())

    # -- scope helpers -----------------------------------------------------------------------
    def type_name(self, pos):
        scope = _innermost(self.scopes, pos)
        return scope[1] if scope else ""

    def in_button_subclass(self, pos):
        scope = _innermost(self.scopes, pos)
        return bool(scope) and scope[0] == "class" and scope[1] in self.button_types

    def symbols_for(self, base, pos, aliases):
        """Button symbol(s) that `base` (list of dotted parts, or None) names at `pos`."""
        if base is None:
            return ["self"] if self.in_button_subclass(pos) else []
        if len(base) == 1:
            name = base[0]
            if name == "self":
                return ["self"] if self.in_button_subclass(pos) else []
            if name in aliases:
                return sorted(aliases[name])
            return [name] if name in self.symbols else []
        if len(base) == 2 and base[0] == "self" and base[1] in self.symbols:
            return [base[1]]
        return []

    def looks_dimmed(self, rhs_src, rhs_mask, pos, numeric):
        if has_dimming_ternary(rhs_src, rhs_mask, numeric):
            return True
        if not _expr_dims(rhs_src, numeric):
            return False
        func = _innermost([(o, c) for o, c in self.funcs], pos)
        floor = func[0] if func else -1
        return any(start > floor and start < pos < end
                   and not any(w in condition.lower() for w in DIM_NOISE_WORDS)
                   for condition, start, end in self.ifs)

    # -- the walk ------------------------------------------------------------------------------
    def _walk(self):
        events = []
        for m in FOR_IN_RE.finditer(self.mask):
            events.append((m.start(), "for", m))
        for m in ASSIGNMENT_RE.finditer(self.mask):
            if DECL_KEYWORD_BEFORE_RE.search(self.mask[max(0, m.start() - 8):m.start()]):
                continue
            events.append((m.start(), "assign", m))
        for m in SET_TITLE_COLOR_RE.finditer(self.mask):
            events.append((m.start(), "title", m))
        events.sort(key=lambda e: e[0])

        aliases = {}
        for pos, kind, m in events:
            if kind == "for":
                mentioned = {s for s in self.symbols
                             if re.search(r'\b' + re.escape(s) + r'\b', self.src[m.start(2):m.end(2)])}
                if mentioned:
                    aliases[m.group(1)] = mentioned
            elif kind == "assign":
                self._assignment(pos, m, aliases)
            else:
                self._title_color(pos, m, aliases)

        for decl in re.finditer(r'\b(?:let|var)\s+isEnabled\b', self.mask):
            scope = _innermost(self.scopes, decl.start())
            if scope and scope[1] in self.button_types:
                self.defined.add((scope[1], "self"))

    def _assignment(self, pos, m, aliases):
        parts = [p.strip() for p in m.group(1).split(".")]
        member, base = parts[-1], (parts[:-1] or None)
        rhs_start = m.end()
        rhs_end = _statement_end(self.mask, rhs_start)
        rhs_src, rhs_mask = self.src[rhs_start:rhs_end], self.mask[rhs_start:rhs_end]
        type_name = self.type_name(pos)

        if member == "isEnabled" and base and len(base) == 1 and base[0].startswith("$"):
            self.defined_for_all.add(type_name)
            return
        for symbol in self.symbols_for(base, pos, aliases):
            key = (type_name, symbol)
            if member in ("isEnabled", "configurationUpdateHandler"):
                self.defined.add(key)
            elif member == "accessibilityTraits":
                if "notEnabled" in rhs_src:
                    self.defined.add(key)
            elif member == "isUserInteractionEnabled":
                if rhs_src.strip() != "true":
                    self._look(key, pos, f"isUserInteractionEnabled is set to {' '.join(rhs_src.split())}")
            elif member == "alpha":
                if self.looks_dimmed(rhs_src, rhs_mask, pos, True):
                    self._look(key, pos, f"alpha is set to a dimmed value ({' '.join(rhs_src.split())})")
            elif member in UIKIT_COLOR_MEMBERS:
                if self.looks_dimmed(rhs_src, rhs_mask, pos, False):
                    self._look(key, pos, f"{member} is set to a dimmed colour ({' '.join(rhs_src.split())})")

    def _title_color(self, pos, m, aliases):
        open_idx = m.end() - 1
        close = matching_close(self.mask, open_idx)
        if close is None:
            return
        args = _split_top_level(self.src[open_idx + 1:close])
        if not args:
            return
        if any(re.match(r'\s*for\s*:', a) and "disabled" in a for a in args[1:]):
            return
        color_src = args[0]
        color_mask = self.mask[open_idx + 1:open_idx + 1 + len(color_src)]
        if not self.looks_dimmed(color_src, color_mask, pos, False):
            return
        base = [p.strip() for p in m.group(1).split(".")]
        for symbol in self.symbols_for(base, pos, aliases):
            self._look((self.type_name(pos), symbol), pos,
                       f"its title colour is set to a dimmed colour ({' '.join(color_src.split())})")

    def _look(self, key, pos, reason):
        if key not in self.looks or pos < self.looks[key][0]:
            self.looks[key] = (pos, reason)

    def undefined_looks(self):
        return [(key, pos, reason) for key, (pos, reason) in self.looks.items()
                if key not in self.defined and key[0] not in self.defined_for_all]


def check_uikit_button_disabled_state(files):
    findings = []
    for path in files:
        raw = path.read_text(encoding="utf-8", errors="ignore")
        if "UIButton" not in raw:
            continue
        scan = _UIKitButtonScan(raw)
        lines = raw.splitlines()
        tags_itself = any(SRC_LINE_CALL_RE.search(l) for l in lines if not l.lstrip().startswith("//"))
        seen = set()
        for (type_name, symbol), pos, reason in sorted(scan.undefined_looks(), key=lambda r: r[1]):
            if symbol == "self":
                anchors = instantiation_src_lines(lines, type_name)
            else:
                decl_line = scan.src[:scan.symbols[symbol]].count("\n")
                # Only a tag on this declaration's own statement: the next declaration's
                # `.srcLine()` a line below belongs to a different button.
                anchor = next((idx for idx, l in modifier_chain_window(lines, decl_line)
                               if SRC_LINE_CALL_RE.search(l)), None)
                if anchor is None and not tags_itself:
                    anchor = decl_line
                anchors = [] if anchor is None else [anchor]
            name = symbol if symbol != "self" else type_name
            for anchor in anchors:
                if anchor in seen:
                    continue
                seen.add(anchor)
                findings.append({
                    "check": "UIKIT_BUTTON_STATE_NOT_DEFINED", "severity": "FAIL", "file": path,
                    "line": anchor + 1, "element": name,
                    "detail": f"{name} looks disabled ({reason}) but its isEnabled is never set and "
                              ".notEnabled is never assigned, so VoiceOver and Switch Control still treat it "
                              "as an enabled button",
                })
    return findings


# MARK: - SwiftUI button names read from source (XCTest and overlay frameworks)
#
# Two things about a SwiftUI button's name the accessibility tree cannot show, because SwiftUI
# collapses a button into one node that carries only the final label:
#
#   SWIFTUI_BUTTON_LABEL_MISMATCH  FAIL  BB40088  Button("Next") with .accessibilityLabel that
#                                                 does not contain "Next" (WCAG 2.5.3)
#   SWIFTUI_BUTTON_LABEL_MATCH     PASS  BB40089  a button named by the text it shows, or whose
#                                                 .accessibilityLabel shares a word with it
#   SWIFTUI_CONTROL_LABEL_MISMATCH FAIL  BB40121  a Toggle, Slider, Picker, TextField or custom
#                                                 control whose accessible name does not include
#                                                 the label people see (WCAG 2.5.3)
#   SWIFTUI_CONTROL_SHOWS_IMAGE    INFO  —        the control draws an image (an Image, a Label
#                                                 icon, an `.icon(` helper). Not a row: the XCTest
#                                                 name rule files a nameless button that draws one
#                                                 as BB40004 instead of BB40003.

BUTTON_TITLE_HEAD_RE = re.compile(r'\bButton\s*\(\s*"((?:\\.|[^"\\])*)"')
BUTTON_HEAD_RE = re.compile(r'\bButton\s*(?:\(|\{)')
IMAGE_CONTENT_RE = re.compile(
    r'\bImage\s*\(|\bAsyncImage\b|\bsystemImage\s*:|\bicon\s*:\s*\{|\.icon\s*\(|\bLabel\s*\{')
IMAGE_HEAD_RE = re.compile(r'^\s*(?:Image\s*\(|AsyncImage\b|[A-Z]\w*\.icon\s*\()')


def _spoken_words(text):
    """`text` as its words only, for comparing a name with what the button shows: "🛒 Cart" named
    "Cart" and "Sign-In" named "Sign in" match. Text of symbols alone has no words, so it asks
    nothing of the name."""
    text = re.sub(r'\\u\{([0-9A-Fa-f]{1,6})\}',
                  lambda m: chr(int(m.group(1), 16)) if int(m.group(1), 16) <= 0x10FFFF else " ", text)
    out = []
    for ch in unicodedata.normalize("NFKC", text).casefold():
        kind = unicodedata.category(ch)[0]
        if kind in "LN":
            out.append(ch)
        elif kind == "M":
            # A vowel sign belongs to its letter; an emoji's style mark is no word.
            if out and out[-1] != " " and ch not in "\ufe0e\ufe0f\u20e3":
                out.append(ch)
        elif ch not in "\u200c\u200d":
            out.append(" ")
    return " ".join("".join(out).split())


_CJK_RE = re.compile(r'[\u3040-\u30ff\u3400-\u9fff]')


def _one_letter_apart(a, b):
    if abs(len(a) - len(b)) > 1:
        return False
    i = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    return a[i + 1:] == b[i + 1:] or a[i:] == b[i + 1:] or a[i + 1:] == b[i:]


def _words_match(a, b):
    """Equal, or one is the other plus an ending (share / sharing), or one letter apart (color /
    colour). Chinese and Japanese have no spaces, so two characters in a row are a word there."""
    if a == b:
        return True
    if _CJK_RE.search(a) and _CJK_RE.search(b):
        size = min(2, len(a), len(b))
        return any(a[i:i + size] in b for i in range(len(a) - size + 1))
    short = min(len(a), len(b))
    common = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), short)
    return ((common == short and short >= 3) or (common >= 4 and common >= 0.8 * short)
            or (short >= 4 and _one_letter_apart(a, b)))


def _shares_a_word(visible, name):
    """True when the name has at least one word of the visible text, or there are none to have.
    Same comparison as LabelInNameWorkflow.isMismatch, for SwiftUI."""
    words, name_words = _spoken_words(visible).split(), _spoken_words(name).split()
    return not words or any(_words_match(w, n) for w in words for n in name_words)


def _button_label_part(window):
    """The text of a Button's own head and label closure — up to the first modifier at depth 0,
    so an image inside a later `.confirmationDialog { }` or `.overlay { }` does not count."""
    out, depth = [], 0
    for _, l in window:
        if depth <= 0 and out and l.strip().startswith("."):
            break
        out.append(l)
        depth += (l.count("{") - l.count("}")) + (l.count("(") - l.count(")"))
    return "\n".join(out)


# Names that say what a control is, not what it does. They are a defect of their own (BB40124),
# so they are not compared with the visible label. Same words as ButtonNameRules.genericWords.
GENERIC_NAMES = {"button", "image", "icon", "untitled", "label", "view",
                 "control", "item", "element", "widget", "cell", "row"}
ICON_ONLY_RE = re.compile(r'\.labelStyle\s*\(\s*(?:\.iconOnly\b|IconOnlyLabelStyle\b)')
AX_HIDDEN_RE = re.compile(r'\.accessibilityHidden\s*\(\s*true\s*\)')


def _button_visible_text(line, window):
    """The words a Button shows: its title, or the literal text in its label closure. "" when it
    shows none, or none that can be read here."""
    if ICON_ONLY_RE.search("\n".join(l for _, l in window)):
        return ""
    title = BUTTON_TITLE_HEAD_RE.search(line)
    if title:
        return title.group(1).strip()
    return " ".join(TAB_TITLE_RE.findall(_button_label_part(window))).strip()


# Controls that draw their own title on iOS. A Picker shows its only in some styles, and a
# Slider or text field never does.
TITLED_CONTROL_RE = re.compile(r'^\s*(Toggle|Stepper|DatePicker|ColorPicker|Link)\s*[\(\{]')
LABELLED_CONTROL_RE = re.compile(
    r'^\s*(Toggle|Stepper|DatePicker|ColorPicker|Link|Picker|Slider|TextField|SecureField|TextEditor)\s*[\(\{]')
HEADING_TEXT_RE = re.compile(r'\.isHeader\b|\.font\s*\(\s*\.(?:largeTitle|title\d?|headline)\b')
SMALL_PRINT_RE = re.compile(r'\.font\s*\(\s*\.(?:footnote|caption2?)\b')
LABELS_HIDDEN_RE = re.compile(r'\.labelsHidden\s*\(\s*\)')
WHEEL_PICKER_RE = re.compile(r'\.pickerStyle\s*\(\s*(?:\.wheel\b|WheelPickerStyle\b)')
SEARCH_FIELD_RE = re.compile(r'\.accessibilityAddTraits\s*\([^)\n]*\.isSearchField\b')
REPRESENTATION_RE = re.compile(r'\.accessibilityRepresentation\s*\{')
VIEW_STRUCT_RE = re.compile(r'^\s*(?:(?:private|fileprivate|public|internal)\s+)*struct\s+(\w+)(?:<[^>]*>)?\s*:[^{]*\bView\b')
OWN_VIEW_RE = re.compile(r'^\s*([A-Z]\w*)\s*\(')
CUSTOM_CONTROL_RE = re.compile(
    r'\.accessibilityAdjustableAction\b|\.accessibilityAction\b|\.onTapGesture\b|\.onLongPressGesture\b'
    r'|\.(?:gesture|highPriorityGesture|simultaneousGesture)\s*\(')
ONE_ELEMENT_RE = re.compile(r'\.accessibilityElement\s*\(\s*(?:children\s*:\s*\.ignore\s*)?\)')
NOT_A_CONTROL_NAME_RE = re.compile(
    r'\.accessibilityLabel\b|\.accessibilityRepresentation\b|\.accessibilityHidden\b'
    r'|\.accessibilityAddTraits\s*\([^)\n]*\.is(?:Button|Link|Image|StaticText|Header)\b')


def _text_before(lines, i):
    """The words of the Text or Label written just before the control at line i, or of the
    LabeledContent it is in. "" for a heading, a value, small print screen readers skip, or
    anything that is not a literal."""
    j = i - 1
    while j >= 0 and (not lines[j].strip() or lines[j].strip().startswith((".", "//"))):
        j -= 1
    m = re.match(r'\s*(?:Text|Label|LabeledContent)\s*\(\s*"((?:\\.|[^"\\])*)"', lines[j]) if j >= 0 else None
    styling = "\n".join(lines[j:i]) if m else ""
    if not m or _only_a_value(lines[j]) or HEADING_TEXT_RE.search(styling) \
            or (SMALL_PRINT_RE.search(styling) and AX_HIDDEN_RE.search(styling)):
        return ""
    return m.group(1).strip()


def _without_interpolations(text):
    """The words of a string literal's source without its `\\(value)` parts."""
    out, k = "", 0
    while k < len(text):
        if text.startswith("\\(", k):
            depth, k = 1, k + 2
            while k < len(text) and depth:
                depth += {"(": 1, ")": -1}.get(text[k], 0)
                k += 1
            out += " "
            continue
        out += text[k]
        k += 1
    return out


# Words a name can leave out of the visible text and still say all of it: "I agree to the Terms"
# named "Agree to Terms". LabelInNameWorkflow has the same list.
FILLER_WORDS = {"a", "an", "and", "at", "by", "for", "i", "in", "is", "it", "me", "my", "of", "on",
                "or", "our", "the", "this", "to", "we", "with", "you", "your"}


def _name_includes(name, visible):
    """Whether the visible text is in the name, whatever the case, spacing and punctuation, or
    all its words are, in any order ("Birth date" named "Date of birth"). A remark in parentheses
    is not part of the label ("Phone (optional)"), and neither is a number it shows ("Volume 50").
    LabelInNameWorkflow.includes(_:in:) compares the same way."""
    def words(text):
        return _spoken_words(text.replace("&", " and "))
    name, visible = words(name), _without_interpolations(visible)
    if not words(visible):
        return True
    for label in (words(visible), words(re.sub(r'\([^)]*\)', " ", visible)),
                  " ".join(w for w in words(visible).split() if not w.isdigit())):
        # "Wi-Fi" and "WiFi" sound the same.
        if label and (label in name or label.replace(" ", "") in name.replace(" ", "")):
            return True
        needed = [w for w in label.split() if w not in FILLER_WORDS]
        if needed and all(any(_words_match(w, n) for n in name.split()) for w in needed):
            return True
    return False


# Text that says which kind of control follows, not what the control is for.
# FormFieldLabelWorkflow has the same list.
CONTROL_KINDS = {
    "checkbox", "color picker", "date picker", "page control", "picker", "search bar", "search field", "secure field",
    "segmented control", "slider", "stepper", "switch", "text area", "text editor", "text field", "text view",
    "time picker", "toggle", "wheel picker",
}


def _reads_as_label(text):
    """Text worded like a control's label, not a sentence, a unit ("USD") or a localization key.
    Same test as FormFieldLabelWorkflow.readsAsLabel."""
    text = _without_interpolations(text).strip()
    stripped = text[:-1] if text.endswith(":") else text
    return len(text) <= 60 and len(stripped) > 2 and any(c.isalpha() for c in stripped) \
        and not re.search(r'[:—–\n]', stripped) and stripped[-1] not in ".!?…" and not stripped.isupper() \
        and stripped.lower() not in CONTROL_KINDS \
        and re.match(r'\w+(?:[._]\w+)+$', text) is None


def _own_views(files):
    """The views each file declares: {path: {name: (is a control with no name of its own, the
    properties it shows as text)}}, and the same for all files together."""
    by_file, everywhere = {}, {}
    for path in files:
        lines = _without_prose(path.read_text(encoding="utf-8", errors="ignore")).splitlines()
        found = {}
        for i, line in enumerate(lines):
            m = VIEW_STRUCT_RE.match(line)
            if not m:
                continue
            block = "\n".join(lines[i:_view_block_end(lines, i) + 1])
            is_control = CUSTOM_CONTROL_RE.search(block) is not None and ONE_ELEMENT_RE.search(block) is not None \
                and NOT_A_CONTROL_NAME_RE.search(block) is None
            found[m.group(1)] = (is_control, set(re.findall(r'\bText\s*\(\s*(?:self\.)?([a-z]\w*)\s*\)', block)))
        by_file[path] = found
        everywhere.update(found)
    return by_file, everywhere


def _shown_by(lines, i, views):
    """The text the view at line i draws itself: a literal given to a view of the app's own that
    shows it (`CheckboxView(isOn: $a, text: "Gift wrap")`), or the one text written inside it."""
    window = modifier_chain_window(lines, i, max_lines=80)
    m = OWN_VIEW_RE.match(lines[i])
    if m and m.group(1) in views:
        head, shown = _button_label_part(window), views[m.group(1)][1]
        texts = [t for name, t in re.findall(r'(\w+)\s*:\s*"((?:\\.|[^"\\])*)"', head) if name in shown]
    else:
        texts = TAB_TITLE_RE.findall(_button_label_part(window))
    return texts[0].strip() if len(texts) == 1 else ""


def _represented_by(lines, code_lines, i):
    """The line of the view the control at line i stands in for: `CheckboxView(…)` in
    `CheckboxView(…).accessibilityRepresentation { Toggle(…) }`. None for any other control."""
    j = _enclosing_opener(code_lines, i)
    if j is None or not REPRESENTATION_RE.search(code_lines[j]):
        return None
    while j > 0 and re.match(r'\s*(?:\.|//|$|[})])', lines[j]):
        if re.match(r'\s*[})]', lines[j]):
            # The end of a closure of the same view: go to the line that opened it.
            depth = _net_depth(code_lines[j])
            while depth < 0 and j > 0:
                j -= 1
                depth += _net_depth(code_lines[j])
            if not lines[j].strip().startswith("."):
                break
        j -= 1
    return j


def _alone_with_its_label(code_lines, i, window_end, is_control):
    """Whether the view at line i and the text before it are a row or group of their own: no
    other control beside them (a text above two fields is a heading), no text above that text
    and no text or image after the control ("Low", slider, "High")."""
    opener = _enclosing_opener(code_lines, i)
    if opener is None or re.match(r'\s*ZStack\b', code_lines[opener]):
        return False
    end = _view_block_end(code_lines, opener)
    if any(is_control(code_lines[k]) for k in range(opener, end) if not i <= k <= window_end):
        return False
    after = next((l for l in code_lines[window_end + 1:end] if l.strip() and not l.strip().startswith("//")), "")
    if re.match(r'\s*(?:Text|Image|Label)\s*\(', after) and not _only_a_value(after):
        return False
    texts, j = 0, opener + 1
    while j < i:
        stop = modifier_chain_window(code_lines, j, max_lines=i - j)[-1][0] if code_lines[j].strip() else j
        if re.match(r'\s*Text\s*\(', code_lines[j]) and not AX_HIDDEN_RE.search("\n".join(code_lines[j:stop + 1])):
            texts += 1
        j = max(stop, j) + 1
    return texts <= 1


def check_swiftui_control_label_mismatch(files):
    findings = []
    swiftui = [p for p in files if "import SwiftUI" in p.read_text(encoding="utf-8", errors="ignore")]
    views_by_file, all_views = _own_views(swiftui)
    for path in swiftui:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        code_lines = _without_prose(text).splitlines()
        views = {**all_views, **views_by_file[path]}

        def is_control(line):
            own = OWN_VIEW_RE.match(line)
            return FORM_CONTROL_RE.match(line) is not None or OWN_FIELD_RE.match(line) is not None \
                or (own is not None and views.get(own.group(1), (False,))[0])

        seen = set()
        for i, line in enumerate(lines):
            m = LABELLED_CONTROL_RE.match(line)
            own_view = None if m else OWN_VIEW_RE.match(line)
            if not m and not (own_view and views.get(own_view.group(1), (False,))[0]):
                continue
            kind = m.group(1) if m else own_view.group(1)
            window = modifier_chain_window(lines, i, max_lines=60)
            chain = modifiers_at_depth_zero_keep_strings(window)
            if AX_HIDDEN_RE.search(chain) or SEGMENTED_PICKER_RE.search(chain):
                continue
            anchor = _own_src(window, lines)
            if anchor is None or anchor in seen:
                continue

            own = ""
            if m:
                head = line + (lines[i + 1].strip() if line.rstrip().endswith("(") and i + 1 < len(lines) else "")
                title = re.match(r'\s*\w+\s*\(\s*"((?:\\.|[^"\\])*)"', head)
                own = title.group(1).strip() if title else ""
                if not own and TITLED_CONTROL_RE.match(line):
                    own = " ".join(TAB_TITLE_RE.findall(_button_label_part(window))).strip()
            represented = _represented_by(lines, code_lines, i)
            is_field = kind in ("TextField", "SecureField")
            title_hidden = LABELS_HIDDEN_RE.search(chain) is not None or _labels_hidden_around(code_lines, i) \
                or (kind == "Picker" and WHEEL_PICKER_RE.search(chain) is not None)

            # The name is the label the app sets, or else a title that is read but not drawn.
            label = ACCESSIBILITY_LABEL_RE.search(chain)
            if label:
                name = label.group(1).strip()
            elif ".accessibilityLabel" in chain or is_field or not (title_hidden or represented is not None) \
                    or "\\(" in own:
                continue
            else:
                name = own
            if not name or name.lower() in GENERIC_NAMES:
                continue

            strict = True
            if represented is not None:
                visible, place = _shown_by(lines, represented, views), represented
            else:
                draws_title = TITLED_CONTROL_RE.match(line) is not None and not ICON_ONLY_RE.search(chain) \
                    and not title_hidden
                visible, place = own if draws_title else _shown_by(lines, i, views) if own_view else "", i
            if not visible and _labelled_above(code_lines, place, name):
                visible = _text_before(lines, place)
                end = window[-1][0] if represented is None \
                    else modifier_chain_window(lines, represented, max_lines=80)[-1][0]
                strict = _alone_with_its_label(code_lines, place, end, is_control)
            # What a search field shows is its placeholder. In any other field that is often an
            # example of what to type.
            if not visible and is_field and SEARCH_FIELD_RE.search(chain):
                visible = own
            if not visible or _name_includes(name, visible):
                continue
            # A text that shares the group with other controls, or is not worded like a label, may
            # not be this control's: only a name with none of its words is reported.
            if not (strict and _reads_as_label(visible)) and _shares_a_word(visible, name):
                continue
            # A field's own title is its placeholder: also on screen, so a name that has it is fine.
            if own and visible != own and not title_hidden and represented is None and _shares_a_word(own, name):
                continue
            seen.add(anchor)
            findings.append({"check": "SWIFTUI_CONTROL_LABEL_MISMATCH", "severity": "FAIL", "file": path,
                             "line": anchor + 1, "element": name,
                             "detail": f"{kind} shows '{visible}' but its accessible name is '{name}' — "
                                       f"the name does not include the visible text"})
    return findings


def check_swiftui_button_name_source(files):
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "import SwiftUI" not in text:
            continue
        lines = text.splitlines()
        seen = set()

        def add(check, severity, anchor, element, detail):
            if (check, anchor) in seen:
                return
            seen.add((check, anchor))
            findings.append({"check": check, "severity": severity, "file": path,
                             "line": anchor + 1, "element": element, "detail": detail})

        for i, line in enumerate(lines):
            if line.strip().startswith("//"):
                continue
            is_button = BUTTON_HEAD_RE.search(line) is not None
            if not is_button and not IMAGE_HEAD_RE.match(line):
                continue
            window = modifier_chain_window(lines, i, max_lines=60)
            anchor = _own_src(window, lines)
            if anchor is None:
                continue
            whole = "\n".join(l for _, l in window)
            own_label = ACCESSIBILITY_LABEL_RE.search(modifiers_at_depth_zero_keep_strings(window))

            if is_button:
                title = BUTTON_TITLE_HEAD_RE.search(line)
                visible = title.group(1).strip() if title else ""
                label = own_label.group(1).strip() if own_label else ""
                if visible and label and not _shares_a_word(visible, label):
                    add("SWIFTUI_BUTTON_LABEL_MISMATCH", "FAIL", anchor, label,
                        f"Button shows '{visible}' but its accessible name is '{label}' — "
                        f"they have no word in common")
                shown = _button_visible_text(line, window)
                chain = modifiers_at_depth_zero_keep_strings(window)
                if shown and _spoken_words(shown) and not AX_HIDDEN_RE.search(chain):
                    if ".accessibilityLabel" not in chain:
                        add("SWIFTUI_BUTTON_LABEL_MATCH", "PASS", anchor, shown,
                            f"Button shows '{shown}' and uses it as its accessible name")
                    elif label and label.lower() not in GENERIC_NAMES and _shares_a_word(shown, label):
                        add("SWIFTUI_BUTTON_LABEL_MATCH", "PASS", anchor, label,
                            f"Button shows '{shown}' and its accessible name '{label}' has a word of it")
                if IMAGE_CONTENT_RE.search(_button_label_part(window)):
                    add("SWIFTUI_CONTROL_SHOWS_IMAGE", "INFO", anchor, label, "button draws an image")
            elif IMAGE_CONTENT_RE.search(whole) or IMAGE_HEAD_RE.match(line):
                add("SWIFTUI_CONTROL_SHOWS_IMAGE", "INFO", anchor, "", "control draws an image")
    return findings


def modifiers_at_depth_zero_keep_strings(window_lines):
    """Like `modifiers_at_depth_zero`, but string literals are kept, so a modifier's own
    argument ("Continue to payment") can still be read."""
    out, depth = [], 0
    for ch in "\n".join(l for _, l in window_lines):
        if ch == "{":
            if depth == 0:
                out.append(ch)
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                out.append(ch)
        elif depth == 0:
            out.append(ch)
    return "".join(out)


def check_swiftui_new_rules(files):
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "import SwiftUI" not in text:
            continue
        lines = text.splitlines()
        code_lines = _without_prose(text).splitlines()
        seen = set()

        def add(check, severity, anchor, element, detail):
            key = (check, anchor)
            if key in seen:
                return
            seen.add(key)
            findings.append({"check": check, "severity": severity, "file": path,
                             "line": anchor + 1, "element": element, "detail": detail})

        for i, line in enumerate(lines):
            if line.strip().startswith("//"):
                continue

            m = FORM_FIELD_RE.match(line)
            if m:
                window = modifier_chain_window(lines, i, max_lines=60)
                anchor = _own_src(window, lines)
                if anchor is not None:
                    whole = "\n".join(l for _, l in window)
                    head = line
                    if line.rstrip().endswith("(") and i + 1 < len(lines):
                        head += lines[i + 1].strip()  # the title is on the next line
                    own = QUOTED_LABEL_RE.search(head) or ACCESSIBILITY_LABEL_RE.search(whole) \
                        or re.search(r'\b(?:Text|Label)\s*\(\s*"([^"]+)"', whole)
                    name = own.group(1) if own else ""
                    # An .accessibilityLabel names the field for VoiceOver only, so it does not
                    # count as a visible label, and neither does a placeholder.
                    problem = _missing_visible_label(code_lines, i, m.group(1), window, name)
                    if problem:
                        add("SWIFTUI_FIELD_NO_VISIBLE_LABEL", "FAIL", anchor, name, problem)
                    elif m.group(1) != "Toggle" or not _draws_no_text(head, whole):
                        # A Toggle whose label closure has no text in it (an icon, a view of the
                        # app's own) cannot be called labelled from here, so it gets no row.
                        add("SWIFTUI_FIELD_VISIBLE_LABEL", "PASS", anchor, name,
                            f"{m.group(1)} has a visible text label")

            m = NATIVE_CONTROL_RE.match(line)
            if m:
                kind = m.group(1)
                window = modifier_chain_window(lines, i, max_lines=60)
                anchor = _first_src(window, lines)
                if anchor is not None:
                    chain = modifiers_at_depth_zero(window)
                    own_q = QUOTED_LABEL_RE.search(line)
                    own_l = ACCESSIBILITY_LABEL_RE.search("\n".join(l for _, l in window))
                    name = (own_q.group(1) if own_q else (own_l.group(1) if own_l else ""))
                    if kind in INTERACTIVE_KINDS and (
                            (kind == "Toggle" and "isOn" in line + (lines[i + 1] if i + 1 < len(lines) else ""))
                            or re.search(r'\.disabled\s*\(', chain)):
                        add("SWIFTUI_NATIVE_STATE_OK", "PASS", anchor, name,
                            f"{kind} state is reported by SwiftUI itself (value or dimmed trait)")

                    if kind == "Button" and re.search(r'\.allowsHitTesting\s*\(\s*false\s*\)', chain):
                        add("SWIFTUI_BUTTON_NOT_INTERACTIVE", "VALIDATE", anchor, name,
                            "button ignores touches (.allowsHitTesting(false)) — confirm it is meant to do nothing")

                    if kind == "Button" and re.search(r'\bButton\s*(?:\(|\{)', line) and \
                            not re.search(r'\.allowsHitTesting\s*\(\s*false', chain):
                        add("SWIFTUI_TOUCH_UP_ACTION", "PASS", anchor, name,
                            "button action runs when the touch is released, so it can be cancelled")
                continue

            if TOUCH_UP_RE.search(line):
                window = modifier_chain_window(lines, i, max_lines=60)
                anchor = _first_src(window, lines)
                if anchor is not None:
                    add("SWIFTUI_TOUCH_UP_ACTION", "PASS", anchor, nearby_label(lines, i),
                        "tap action runs when the touch is released, so it can be cancelled")

            if GESTURE_TRIGGER_RE.search(line):
                window = modifier_chain_window(lines, i, max_lines=60)
                anchor = _first_src(window, lines)
                if anchor is None:
                    continue
                chain = "\n".join(l for _, l in window)
                before = _chain_before(lines, i)
                whole = before + "\n" + chain
                name = nearby_label(lines, i)
                down = False
                if ".onLongPressGesture" in line and ZERO_DURATION_RE.search(chain):
                    down = True
                if "DragGesture" in chain and ZERO_DISTANCE_RE.search(chain):
                    down = True
                if down:
                    add("SWIFTUI_TOUCH_DOWN_ACTION", "FAIL", anchor, name,
                        "action fires the moment the finger touches down (zero-length press), before it can be cancelled")
                    continue
                complex_ = COMPLEX_GESTURE_RE.search(chain) is not None or \
                    (".onLongPressGesture" in line and not ZERO_DURATION_RE.search(chain))
                if not complex_:
                    continue
                if re.search(r'\.accessibilityAction\s*\(', whole):
                    add("SWIFTUI_GESTURE_CUSTOM_ACTION", "PASS", anchor, name,
                        "complex gesture has an .accessibilityAction alternative")
                else:
                    add("SWIFTUI_GESTURE_NO_CUSTOM_ACTION", "FAIL", anchor, name,
                        "complex gesture (drag, pinch, rotate or long press) has no .accessibilityAction alternative")
    return findings



# MARK: - Batch 2: error message, non-text contrast, modal, tab control, screen title
#
#   SWIFTUI_ERROR_NOT_ANNOUNCED    BB40095  see the BB40095 section below
#   SWIFTUI_FIELD_BORDER_CONTRAST  BB40062  a text field's drawn border under 3:1
#   SWIFTUI_LOADING_CONTRAST       BB40064  a ProgressView tint under 3:1
#   SWIFTUI_CONTROL_CONTRAST       BB40060  a Toggle/Slider tint or an icon colour under 3:1
#   SWIFTUI_CONTROL_CONTRAST_OK    BB40061  the same colours at 3:1 or better (PASS)
#   SWIFTUI_MODAL_NO_CONTROLS      BB40244  an .isModal view with nothing to operate
#   SWIFTUI_MODAL_NO_ESCAPE        BB40115  an .isModal view with no dismiss button or escape action
#   SWIFTUI_TAB_HIDDEN             BB40036  each tab of a TabView marked .accessibilityHidden(true)
#   SWIFTUI_SCREEN_TITLE           BB40099  a screen that declares .navigationTitle
#
# Contrast is judged only for colours written as Color(hex:) or a few system names, against the
# nearest .background colour on the same view, else white. Anything unmeasurable is left alone.

ERROR_WORDING_RE = re.compile(r'\b(error|invalid|required|must|cannot|failed|incorrect)\b', re.IGNORECASE)
TEXT_CALL_RE = re.compile(r'^\s*Text\s*\(\s*"([^"]*)"')
TEXT_VAR_RE = re.compile(r'^\s*Text\s*\(\s*([A-Za-z_]\w*)\s*\)')


# MARK: - BB40095: an error message that is never announced
#
#   SWIFTUI_ERROR_NOT_ANNOUNCED   BB40095  error text beside a field that is hidden from VoiceOver,
#                                          or that appears later with nothing announcing it
#   UIKIT_ERROR_NOT_ANNOUNCED     BB40095  an error label filled in or shown by code that announces
#                                          nothing (hidden labels are judged on the live screen)
#
# An error is announced when its text is posted to VoiceOver, when VoiceOver focus is moved, when
# the text is a live region, or when the field itself says it. A post that cannot be tied to one
# error counts for all of them; a post of one error counts for that one only.

ERROR_PHRASE_RE = re.compile(
    r"\b(?:errors?|invalid|required|must|cannot|can['’]t|failed|incorrect|wrong|missing|expired|mismatch|not valid|"
    r"(?:do|does|did)(?: not|n['’]t) match|not (?:found|recogni[sz]ed|available|allowed)|already (?:in use|taken|registered|exists)|"
    r"too (?:short|long|weak)|(?:enter|provide|choose|select) a valid|could(?: not|n['’]t)|unable to|declined|unsuccessful)\b", re.IGNORECASE)
ERROR_NAME_RE = re.compile(r'(?:error|invalid)(?!Color|Colour|Font|Style|Icon|Image|View\b|Count|Code)|validationMessage', re.IGNORECASE)
# Words that state a rule as often as an error ("Password must be 8 characters"), and captions
# that only mark a field as required.
WEAK_ERROR_RE = re.compile(r"\b(?:required|must|cannot|can['’]t|missing|expired)\b", re.IGNORECASE)
REQUIRED_CAPTION_RE = re.compile(r'^\W*required\W*$|\(\s*required\s*\)|\*\s*required\b', re.IGNORECASE)
ERROR_CONDITION_RE = re.compile(r'error|valid|fail|wrong|incorrect|mismatch|missing|expired|submit|attempt|tapped|touched|'
                                r'warning|problem|message|isEmpty|!=|\.count\s*<', re.IGNORECASE)
ALERT_RE = re.compile(r'\.(?:alert|confirmationDialog|actionSheet)\s*\(')
ERROR_TEXT_RE = re.compile(r'^\s*(?:Text|Label)\s*\(\s*(?:verbatim:\s*)?(.*)$')
ERROR_FIELD_RE = re.compile(r'^\s*(?:(?:[HVZ]Stack|Group|Section)\s*(?:\([^(){}]*\)\s*)?\{\s*)?(?:[A-Z]\w*(?:TextField|SecureField)|TextField|SecureField|TextEditor|Toggle|Picker|DatePicker|'
                            r'MultiDatePicker|ColorPicker|PhotosPicker|Stepper|Slider)\s*[\(\{]')
# Views that take a binding and are not form fields.
NOT_A_FIELD_RE = re.compile(r'^(?:TabView|List|Table|ForEach|Group|Section|Form|DisclosureGroup|OutlineGroup|ScrollView|ScrollViewReader|'
                            r'Navigation\w*|(?:Filter|Sort)\w*|\w*(?:Sheet|Tab|TabBar|Tabs|Toolbar|Navigation|Sidebar|SideMenu|Map|Player|Carousel|Pager|'
                            r'Header|Banner|Alert|Toast|Screen|Page|Web|Chart|(?<=\w)Image|Container)(?:View)?)$')
# A slider that shows or moves playback.
PLAYBACK_RE = re.compile(r'\$(?:\w+\.)*\w*(?:position|progress|currentTime|elapsed|playback|volume|seek|scrub)\w*', re.IGNORECASE)
_BOUND = r'(?:(?:self\.)?\$(?!\w*(?:[pP]resented|[eE]xpanded|[sS]how|[eE]rror|[fF]ocus|[tT]ab\b))\w|(?:SwiftUI\.)?Binding\s*(?:<[^>()]*>)?\s*\()'
FIELD_BINDING_RE = re.compile(r'^\s*' + _BOUND + r'|\b(?!isPresented|isExpanded|isShow|isActive|is(?:Loading|Refreshing|Playing|Paused|Muted|Recording|Open|Visible)\b|currentIndex\b|show|path\b|column|scroll|offset|page(?![a-z])|tab(?![a-z])|error|message|alert|focus)'
                              r'\w+\s*:\s*' + _BOUND)
# In a view called a field, a binding of any name but an error's or a flag's is its value.
NAMED_FIELD_RE = re.compile(r'(?:Field|Input|Box|Editor|Entry)$')
NAMED_BINDING_RE = re.compile(r'\b(?!isPresented|isExpanded|isShow|isActive|show|error|alert|focus)\w+\s*:\s*' + _BOUND)
# State that picks what a screen shows, not an answer in a form.
VIEW_STATE_RE = r'(?!\w*(?:[tT]ab|[pP]age|[fF]ilter|[sS]ort|[cC]ategory|[sS]egment|[sS]creen|[sS]ection|[iI]ndex|[sS]tep|[vV]iewMode|[mM]onth|[wW]eek|[yY]ear|[zZ]oom|[sS]cale|[rR]oute|[eE]xpanded|[sS]how\w*|[pP]resented)\b)'
TAP_TICK_RE = re.compile(r'\.toggle\s*\(|(?:\.|\b)(?:insert|remove)\s*\(|(?<![\w.])(?:self\.)?' + VIEW_STATE_RE + r'[a-z][\w.]*\s*=(?!=)')
CHOICE_ROW_RE = re.compile(r'Radio|Check|Consent|Choice|Option|Answer|Agree|Terms')
CHECKBOX_NAME_RE = re.compile(r'"checkmark\.square(?:\.fill)?"|"[^"\n]*(?:check_?box|radio_?button)[^"\n]*"', re.IGNORECASE)


def _draws_checkbox(code):
    """Whether the code draws a box or circle both ticked and empty: a checkbox or radio button
    made from a button or image. One symbol alone is an icon."""
    if CHECKBOX_NAME_RE.search(code):
        return True
    names = set(re.findall(r'"([a-z][a-z.]*)"', code))
    return any(shape in names and names & {shape + ".fill", shape + ".inset.filled", "checkmark." + shape, "checkmark." + shape + ".fill",
                                           "large" + shape + ".fill." + shape} for shape in ("square", "circle"))

ERROR_STRING_RE = re.compile(r'"((?:\\.|[^"\\])*)"')
ANNOUNCE_CALL_RE = re.compile(
    r'\bUIAccessibility\.post\s*\(|\bUIAccessibilityPostNotification\s*\(|\bAccessibilityNotification\.\w+\s*\(|\b\w*[Aa]nnounce\w*\s*\(')
LIVE_TRAIT_RE = re.compile(r'\.updatesFrequently\b')
VO_FOCUS_RE = re.compile(r'\.accessibilityFocused\s*\(|@AccessibilityFocusState\b')


def _err_args(text, start):
    """The argument text of the call whose `(` is just before `start`."""
    depth, k, quoted = 1, start, False
    while k < len(text):
        c = text[k]
        if quoted:
            if c == "\\":
                k += 1
            elif c == '"':
                quoted = False
        elif c == '"':
            quoted = True
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[start:k]
        k += 1
    return text[start:]


def _err_without_comments(text):
    """The source with its comments emptied, at the same line numbers."""
    return re.sub(r'"(?:\\.|[^"\\\n])*"|//[^\n]*|/\*.*?\*/',
                  lambda m: m.group(0) if m.group(0).startswith('"') else "\n" * m.group(0).count("\n"), text, flags=re.S)


_SCANNED = {}


def _scanned_code(files):
    """Every scanned file without its comments, as (path, code), and the names of the functions
    that post one of their own parameters to VoiceOver."""
    key = tuple(files)
    if key not in _SCANNED:
        _SCANNED.clear()
        code = [(p, _err_without_comments(p.read_text(encoding="utf-8", errors="ignore"))) for p in files]
        helpers = set()
        for _, text in code:
            _announced_texts(text, found=helpers)
        _SCANNED[key] = (code, helpers)
    return _SCANNED[key]


def _braced(text, start):
    """The text of the block whose `{` is just before `start`."""
    depth = 1
    for m in re.compile(r'"(?:\\.|[^"\\\n])*"|[{}]').finditer(text, start):
        depth += {"{": 1, "}": -1}.get(m.group(0), 0)
        if depth == 0:
            return text[start:m.start()]
    return text[start:]


def _source_of(name, files, kinds="class|struct|actor|extension|func"):
    """The bodies of every type, extension or function called `name` in the scanned files."""
    out = []
    for _, code in _scanned_code(files)[0]:
        if name in code:
            for m in re.finditer(r'\b(?:' + kinds + r')\s+' + re.escape(name) + r'\b[^{}]*\{', code):
                out.append(_braced(code, m.end()))
    return "\n".join(out)


def _is_silent(name, files):
    """Whether the source of `name` was scanned and tells VoiceOver nothing."""
    body = _source_of(name, files)
    return bool(body) and not any(r.search(body) for r in (ANNOUNCE_CALL_RE, LIVE_TRAIT_RE, VO_FOCUS_RE))


def _announced_texts(code, known=(), found=None):
    """What the code posts to VoiceOver, one string of source per post. A post of a function's own
    parameter stands for whatever that function is called with. `known` names such functions
    declared elsewhere; `found` collects the ones declared here."""
    posts, helpers = [], {}
    funcs = [(m.start(), m.group(1), set(re.findall(r'(\w+)\s*:', m.group(2))))
             for m in re.finditer(r'\bfunc\s+(\w+)\s*\(([^)]*)\)', code)]
    for m in ANNOUNCE_CALL_RE.finditer(code):
        if re.search(r'\bfunc\s+$', code[:m.start()][-12:]):
            continue
        args = _err_args(code, m.end())
        if "UIAccessibility" in m.group(0):
            if re.search(r'pageScrolled', args):
                continue
            am = re.search(r'\bargument\s*:\s*(.*)$', args, re.S)
            args = am.group(1).strip() if am else args.split(",")[-1].strip()
            if args == "nil":
                continue
        owner = next((f for f in reversed(funcs) if f[0] < m.start()), None)
        first = re.match(r'\w+', args)
        if owner and first and first.group(0) in owner[2]:
            helpers[owner[1]] = args
            continue
        posts.append(args)
    if found is not None:
        found |= set(helpers)
        return posts
    for name in set(helpers) | (set(known) - {f[1] for f in funcs}):
        calls = [_err_args(code, m.end()) for m in re.finditer(r'(?<!func )\b' + re.escape(name) + r'\s*\(', code)]
        # Called from somewhere else: what it speaks is unknown, so it counts for every error.
        posts += calls or ([helpers[name]] if name in helpers else [])
    return posts


def _is_announced(name, wording, posts, others):
    """Whether one of `posts` speaks the error held in `name` (a variable or label)."""
    for post in posts:
        if name and re.search(r'\b' + re.escape(name) + r'\b', post):
            return True
        if wording and wording in post:
            return True
        if not any(re.search(r'\b' + re.escape(o) + r'\b', post) for o in others if o != name):
            return True
    return False


def _opener_above(lines, i):
    """Index of the line opening the block line i sits in, or None."""
    depth = 0
    for j in range(i - 1, -1, -1):
        code = re.sub(r'//.*', '', ERROR_STRING_RE.sub('""', lines[j]))
        depth += sum(code.count(c) for c in "{(") - sum(code.count(c) for c in "})")
        if depth > 0:
            return j
    return None


def _blocks_above(lines, i):
    """The lines opening the blocks line i sits in, innermost first, up to its property."""
    j = _opener_above(lines, i)
    while j is not None and not re.search(r'\b(?:var|func|struct)\s+\w', lines[j]):
        yield j
        j = _opener_above(lines, j)


def _is_if(line):
    return re.match(r'\s*(?:\}\s*else\s+)?if\b', line) is not None and "#available" not in line


def _is_field(lines, k):
    """Whether a form control starts at line k: a control of SwiftUI's own, a view of the app's
    that is given a value to edit, a checkbox made from a button, or a menu that sets a value."""
    if ERROR_FIELD_RE.match(lines[k]):
        near = "\n".join(lines[k:k + 3])
        return not (re.match(r'\s*Slider\b', near) and PLAYBACK_RE.search(near)
                    or re.match(r'\s*Picker\b', near) and re.search(r'selection\s*:\s*\$(?:\w+\.)*\w*(?:filter|sort)', near, re.I))
    if re.match(r'\s*\.(?:fileImporter|photosPicker)\s*\(', lines[k]):
        return True  # an upload button
    m = re.match(r'\s*(?:[A-Z]\w*\.)?([A-Z]\w*)(?:<[^()>]*>)?\s*([({])', lines[k])
    if not m or NOT_A_FIELD_RE.match(m.group(1)):
        return False
    near = "\n".join(lines[k:k + 25])
    if m.group(1) in ("Button", "Menu"):
        block = "\n".join(lines[k:min(_close_of(lines, k), k + 25) + 1])
        if m.group(1) == "Menu":
            # Sorting, filtering, reloading and clearing a list set no form value.
            block = re.sub(r'\b(?:\w+\.)*(?:\w*(?:sort|filter)\w*|order(?:By)?|layout|viewMode)\s*=(?!=)|'
                           r'[\w.]+\s*=\s*(?:(?:try[?!]?\s+)?await\b|\[\s*\]|nil\b)', '', block, flags=re.I)
            return re.search(r'\b(?:self\.)?\w+(?:\.\w+)*\s*=(?!=)\s*[^=]', re.sub(r'\b(?:let|var)\s+\w+\s*=|\w*(?:show|present)\w*\s*=|=\s*(?:true|false)\b', '', block, flags=re.I)) is not None
        if _is_choice_button(lines, k, block):
            return True
        return _draws_checkbox(block) and re.search(r'\.toggle\s*\(|\?|(?:\.|\b)(?:insert|remove)\s*\(|\w\s*=(?!=)', block) is not None
    name = m.group(1)
    if name in ("Image", "Label", "HStack", "VStack", "ZStack"):
        chain = "\n".join(l for _, l in modifier_chain_window(lines, k, max_lines=40))
        own = re.search(r'\.onTapGesture\b', modifiers_at_depth_zero([(0, chain)]))
        tap = own and re.search(r'\.onTapGesture\s*(?:\([^)]*\)\s*)?\{', chain[chain.rindex(".onTapGesture"):])
        if not tap:
            return False
        done = _braced(chain, chain.rindex(".onTapGesture") + tap.end())
        return (_draws_checkbox(chain) and "?" in chain and TAP_TICK_RE.search(done) is not None) or _is_choice(done, chain)
    if m.group(2) != "(":
        return False
    args = _err_args(near, m.end())
    if re.search(r'(?:Row|Cell|Card|Item)(?:View)?$', name):
        # A row given its whole model, from `ForEach($items) { $item in`.
        for model in re.findall(r'\{\s*\$(\w+)\s+in\b', "\n".join(lines[max(0, k - 10):k + 1])):
            args = re.sub(r'(?:\w+\s*:\s*)?\$' + model + r'\b(?!\.)', '', args)
    if FIELD_BINDING_RE.search(args) or (NAMED_FIELD_RE.search(name) and NAMED_BINDING_RE.search(args)):
        return True
    # A checkbox or radio row told its state and what to do when tapped.
    if re.search(r'\b(?:isChecked|checked|isOn)\s*:', args) or (CHOICE_ROW_RE.search(name) and re.search(r'\b(?:isSelected|selected)\s*:', args)):
        block = "\n".join(lines[k:min(_close_of(lines, k), k + 25) + 1])
        return any(TAP_TICK_RE.search(_braced(block, b.end())) for b in re.finditer(r'\{', block))
    return False


def _is_choice(action, whole):
    """Whether `action` sets a value that `whole` also draws as the chosen one: a star up to the
    rating, a ticked row."""
    for v in re.finditer(r'(?<![\w.])(?:self\.)?(' + VIEW_STATE_RE + r'[a-z][\w.]*)\s*=(?!=)\s*(?!true\b|false\b|nil\b)', action):
        name = re.escape(v.group(1))
        # With no tick or star, `chosen == item` is as likely a tab bar or a filter.
        if re.search(r'"(?:checkmark|star)\b|\b\w*(?:Radio|Check[bB]ox)\w*\s*\(', whole) is None and not _draws_checkbox(whole):
            continue
        if re.search(r'(?<![\w.])(?:self\.)?' + name + r'\s*(?:==|<=?|>=?)|(?:==|<=?|>=?)\s*(?:self\.)?' + name + r'\b(?!\s*\()', whole):
            return True
    return False


def _is_choice_button(lines, k, block):
    whole = "\n".join(l for _, l in modifier_chain_window(lines, k, max_lines=40))
    if _is_choice(block, whole):
        return True
    step = re.search(r'(?<![\w.])(?:self\.)?(' + VIEW_STATE_RE + r'[a-z][\w.]*)\s*([+-])=\s*1\b', block)
    other = step and re.compile(r'(?<![\w.])(?:self\.)?' + re.escape(step.group(1)) + r'\s*' + ("-" if step.group(2) == "+" else r'\+') + r'=\s*1\b')
    return bool(other and other.search("\n".join(lines[max(0, k - 15):k + 16])))


def _case_above(lines, i, j):
    return next((lines[k] for k in range(i, j, -1) if re.match(r'\s*case\b', lines[k])), "")


def _bound_error(lines, i, name):
    """The error the local `name` was unwrapped from: `if let name = vm.errorMessage` or
    `case .error(let name)`."""
    for j in _blocks_above(lines, i):
        m = re.search(r'\b(?:let|var)\s+' + re.escape(name) + r'\s*=\s*([^,{]+)', lines[j])
        if m:
            return next((w for w in reversed(re.findall(r'\w+', m.group(1))) if ERROR_NAME_RE.search(w)), None)
        if re.match(r'\s*switch\b', lines[j]):
            m = re.search(r'\.(\w+)\s*\([^)]*\b' + re.escape(name) + r'\b', _case_above(lines, i, j))
            if m:
                return m.group(1) if re.search(r'error|invalid|fail', m.group(1), re.I) else None
    return None


def _swiftui_errors(lines, code, files=(), any_view=False):
    """(line, name, wording, shown) of every Text or Label that shows an error. `name` is the
    variable it shows, `wording` the words when they are written out, `shown` whether an error is
    on screen from the start."""
    out = []
    for i, line in enumerate(lines):
        view = re.match(r'\s*([A-Z]\w*)\s*\(', line)
        if view and re.search(r'Error|Validation', view.group(1)) and not view.group(1).endswith("Field") \
                and any(_is_if(lines[j]) for j in _blocks_above(lines, i)) and (_is_silent(view.group(1), files) or (any_view and _source_of(view.group(1), files, "struct"))):
            words = re.findall(r'\w+', ERROR_STRING_RE.sub("", line[view.end():]))
            name = next((w for w in words if ERROR_NAME_RE.search(w)), "")
            out.append((i, name, "" if name else view.group(1), False))
            continue
        m = ERROR_TEXT_RE.match(line)
        if not m or line.strip().startswith("//"):
            continue
        arg = m.group(1).strip() or (lines[i + 1].strip() if i + 1 < len(lines) else "")
        literal = re.match(r'"((?:\\.|[^"\\])*)"', arg)
        if literal:
            inner = re.findall(r'\\\(\s*([\w.]+)', literal.group(1))
            words = re.sub(r'\\\([^)]*\)', '', literal.group(1))
            if ERROR_PHRASE_RE.search(words):
                out.append((i, next((v.split(".")[-1] for v in inner if ERROR_NAME_RE.search(v)), ""), literal.group(1), True))
                continue
            shown_name = next((v for v in inner if ERROR_NAME_RE.search(v)), None)
            if shown_name is None:
                continue
        else:
            vm = re.match(r'([A-Za-z_][\w.]*)[!?]?', arg)
            if not vm:
                continue
            shown_name = vm.group(1)
        name = next((p for p in reversed(shown_name.split(".")) if ERROR_NAME_RE.search(p)), shown_name.split(".")[-1])
        init = re.search(r'\bvar\s+' + re.escape(name) + r'\s*(?::\s*String\??)?\s*=\s*"([^"]*)"', code)
        if init and ERROR_PHRASE_RE.search(init.group(1)):
            out.append((i, name, init.group(1), True))
        else:
            # A local is called by the error it was unwrapped from, the name the rest of the code uses.
            bound = _bound_error(lines, i, name) if "." not in shown_name else None
            if bound and (ERROR_NAME_RE.search(bound) or not ERROR_NAME_RE.search(name)):
                name = bound
            if bound or ERROR_NAME_RE.search(name) or _holds_error(code, shown_name, files):
                out.append((i, name, "", False))
    return out


def _holds_error(code, shown_name, files):
    """Whether code puts an error in a variable not named for one, such as a status line or toast."""
    *owner, name = shown_name.split(".")
    kind = _model_type(code, owner[-1]) if owner and owner[-1] != "self" else None
    source = _source_of(kind, files, "class|struct|actor|extension") if kind else code
    return any(ERROR_PHRASE_RE.search(WEAK_ERROR_RE.sub("", w))
               for m in re.finditer(r'(?<![\w])' + re.escape(name) + r'[?!]?\s*=(?!=)', source)
               if not re.search(r'\b(?:let|var)\s+$', source[:m.start()][-12:])
               for w in ERROR_STRING_RE.findall(_expression(source, m.end())))


def _says_error(source, name, wording):
    """Whether a label, value or hint in `source` speaks the error."""
    for m in re.finditer(r'\.accessibility(?:Label|Value|Hint)\s*\(', source):
        args = _err_args(source, m.end())
        if (name and re.search(r'\b' + re.escape(name) + r'\b', args)) or (wording and wording in args):
            return True
    return False


def _hidden_reason(lines, i, window, name, wording):
    """Why VoiceOver cannot reach the error at line i, or None."""
    chain = modifiers_at_depth_zero(window)
    if re.search(r'\.accessibilityHidden\s*\(\s*true\s*\)', chain):
        return "error message is marked .accessibilityHidden(true), so a screen-reader user is never told what went wrong"
    if re.search(r'\.accessibilityLabel\s*\(\s*(?:Text\s*\(\s*)?"\s*"', "\n".join(l for _, l in window)):
        return "error message has an empty .accessibilityLabel, so a screen-reader user is never told what went wrong"
    j = _opener_above(lines, i)
    while j is not None and not re.search(r'\b(?:var|func|struct)\s+\w', lines[j]):
        outer = modifier_chain_window(lines, j, max_lines=200)
        chain = modifiers_at_depth_zero(outer)
        if re.search(r'\.accessibilityHidden\s*\(\s*true\s*\)', chain):
            return "error message is inside a view marked .accessibilityHidden(true), so a screen-reader user is never told what went wrong"
        if re.search(r'\.accessibilityElement\s*\(\s*(?:children\s*:\s*\.ignore\s*)?\)', chain):
            closed = "\n".join(l for k, l in outer if k > _close_of(lines, j))
            if not _says_error(closed, name, wording):
                return "error message is inside a view that VoiceOver reads as one element without it, so a screen-reader user is never told what went wrong"
            return None
        j = _opener_above(lines, j)
    return None


def _close_of(lines, j):
    depth = 0
    for k in range(j, len(lines)):
        code = re.sub(r'//.*', '', ERROR_STRING_RE.sub('""', lines[k]))
        depth += sum(code.count(c) for c in "{(") - sum(code.count(c) for c in "})")
        if depth <= 0:
            return k
    return len(lines) - 1


def _model_type(code, receiver):
    """The type name of the property `receiver`, or None."""
    m = re.search(r'\b(?:var|let)\s+' + re.escape(receiver) + r'\s*(?::\s*(\w+)|=\s*(\w+)\s*\()', code)
    return m and (m.group(1) or m.group(2))


def _is_filled_in(code, name):
    """Whether the code assigns `name` after declaring it, or computes it and may leave it empty."""
    computed = re.search(r'\bvar\s+' + re.escape(name) + r'\s*:\s*String\??\s*\{', code)
    if computed and re.search(r'""|\bnil\b', _braced(code, computed.end())):
        return True
    return re.search(r'(?<![.\w])(?:self\.|\w+\.)?' + re.escape(name) + r'\s*=(?!=)', re.sub(
        r'\b(?:var|let)\s+' + re.escape(name) + r'\b[^\n]*', '', code)) is not None


def _appears_later(lines, code, i, name, shown, files=()):
    """Whether the error at line i comes on screen after the user acts: it is inside an `if` or an
    error `case` on the screen's state, is faded in, or is empty until code fills it in."""
    for j in _blocks_above(lines, i):
        if _is_if(lines[j]):
            return True
        if re.match(r'\s*switch\b', lines[j]) and re.search(r'error|invalid|fail', _case_above(lines, i, j), re.I):
            end = _close_of(lines, j)  # a field in another case is gone when the error shows
            return any(_is_field(lines, k) for k in range(max(0, i - 30), min(len(lines), i + 13)) if not j < k < end)
    chain = modifiers_at_depth_zero(modifier_chain_window(lines, i, max_lines=40))
    if re.search(r'\.opacity\s*\([^\n]*\?\s*(?:0(?:\.0)?\s*:|[\d.]+\s*:\s*0(?:\.0)?\s*\))', chain):
        return True
    if shown or not name:
        return False
    owner = re.search(r'\b(\w+)[?!]?\.' + re.escape(name) + r'\b', lines[i])
    kind = owner and _model_type(code, owner.group(1))
    return _is_filled_in(code, name) or bool(kind and _is_filled_in(_source_of(kind, files), name))


def _is_rule_or_caption(lines, i, name, wording):
    """Whether the text states a rule or marks a required field, and is not an error."""
    if name or ERROR_PHRASE_RE.search(WEAK_ERROR_RE.sub("", wording)):
        return False
    conditions = [lines[j] for j in _blocks_above(lines, i) if _is_if(lines[j])]
    if any(ERROR_CONDITION_RE.search(c) for c in conditions):
        return False
    return bool(conditions) or REQUIRED_CAPTION_RE.search(wording) is not None


def swiftui_unannounced_errors(lines, text, files=()):
    """(line, window, element, detail) of each error a screen-reader user is not told about."""
    return [(i, window, wording or name, reason) for i, window, name, wording, reason in _judged_errors(lines, text, files) if reason]


def _judged_errors(lines, text, files=(), any_view=False):
    """(line, window, name, wording, reason) of each error beside a field: `reason` says why a
    screen-reader user is not told about it, and is None when they are. `any_view` adds errors
    shown by a view of the app's that announces them itself."""
    code = _err_without_comments(text)
    errors = _swiftui_errors(lines, code, files, any_view)
    if not errors:
        return []
    scanned, helpers = _scanned_code(files)
    posts = _announced_texts(code, helpers)
    names = {e[1] for e in errors if e[1]}
    # The view model may do the announcing, usually from its own file.
    for owner in set(re.findall(r'\b(\w+)[?!]?\.(?:' + "|".join(map(re.escape, sorted(names))) + r')\b', code)) if names else ():
        kind = _model_type(code, owner)
        model = _source_of(kind, files, "class|struct|actor|extension") if kind else ""
        if model:
            posts += _announced_texts(model, helpers)
        elif kind:  # behind a protocol: any file's post that names one of these errors
            posts += [p for _, other in scanned for p in _announced_texts(other, helpers)
                      if any(re.search(r'\b' + re.escape(n) + r'\b', p) for n in names)]
    # VoiceOver reads an alert when it opens.
    alerts = ["\n".join(lines[j:_close_of(lines, j) + 1]) for j, l in enumerate(lines) if ALERT_RE.search(l)]
    moves_focus = VO_FOCUS_RE.search(code) is not None
    out = []
    for i, name, wording, shown in errors:
        near = list(range(max(0, i - 30), min(len(lines), i + 13)))
        fields = [k for k in near if _is_field(lines, k)]
        if not fields:
            continue
        if any(ALERT_RE.search(lines[j]) for j in _blocks_above(lines, i)) or _is_rule_or_caption(lines, i, name, wording) \
                or (name and any(re.search(r'\b' + re.escape(name) + r'\b', a) for a in alerts)):
            continue
        if name and any(re.search(r'\w\s*\(.*\b\w+\s*:[^,]*\b' + re.escape(name) + r'\b', lines[k]) for k in fields):
            continue  # a custom field given the error shows it itself
        window = modifier_chain_window(lines, i, max_lines=40)
        reason = None
        view = re.match(r'\s*([A-Z]\w*)', lines[i]).group(1)
        announces_itself = view not in ("Text", "Label") and not _is_silent(view, files)
        if not announces_itself and not _is_announced(name, wording if name == "" else "", posts, names) and not any(
                _says_error("\n".join(l for _, l in modifier_chain_window(lines, k, max_lines=40)), name, wording) for k in fields):
            reason = _hidden_reason(lines, i, window, name, wording)
            if reason is None and not moves_focus and not LIVE_TRAIT_RE.search("\n".join(l for _, l in window)) \
                    and _appears_later(lines, code, i, name, shown, files):
                reason = "error message appears after the user acts and nothing announces it, so a screen-reader user is not told what went wrong"
        out.append((i, window, name, wording, reason))
    return out


# MARK: - BB40097: an error message that says how to fix it
#
#   SWIFTUI_ERROR_SUGGESTION   PASS  BB40097  error text beside a field that a screen-reader user is
#   UIKIT_ERROR_SUGGESTION     PASS  BB40097  told about, with how to put it right. Errors held in a
#                                             variable or label are judged by the messages put in it.

# An instruction: a verb that opens a clause or follows "please" or "must". "Check failed",
# "Failed to use the code" and "Please try again" name no fix.
SUGGESTION_RE = re.compile(
    r"(?:^|[.:;,!?\n•–—(]\s*|\s-\s+|\b(?:please|kindly|must|should|need to|needs to|have to|has to|then|instead)\s+(?:also\s+|only\s+)?)"
    r"(?:(?:re-?)?enter|type|use|(?:double-?|re-?)?check|verify|confirm|choose|select|pick|add|include|provide|remove|shorten|fill (?:in|out)|"
    r"update|accept|agree to|tick|upload|create|make sure|ensure|sign in|log in|try(?!\s+(?:again|later)(?:\s+(?:later|soon|shortly))?\s*(?:[.!,;]|in\b|after\b|$)))"
    r"\b(?!-|\s+(?:failed|failure|error|invalid|is|was|has|did|does|key|could|cannot|can['’]t)\b)", re.IGNORECASE)
# What the value has to be, or an example of it.
SUGGESTED_RULE_RE = re.compile(
    r"\bat (?:least|most)\b.*\d|\b(?:minimum|maximum|no more than|between|exactly)\b[^.]{0,25}\d|"
    r"\b\d+\s*(?:or more\s+|(?:to|-|–)\s*\d+\s+)?(?:characters?|digits?|letters?)\b|"
    r"\bmust (?:contain|include|start with|end with|match|be (?:\d|in the|after|before|a number|the same|numeric|less|greater|more|over|under))\b|"
    r"\b(?:do not|don['’]t|avoid|must not|should not|cannot|can['’]t) (?:use|contain|include|start|end)\b|"
    r"\be\.?g\.?(?=\W)|\bfor example\b|\bsuch as\b|\blike \S+@|\bin the format\b|\bformat:|\b(?:dd|mm)/(?:mm|dd|yy)", re.IGNORECASE)
ERROR_STYLE_RE = re.compile(r'\b(?:foreground\w*|tint|fill)\s*\([^\n]*(?:\bred\b|systemRed|error|danger|destructive|invalid)', re.IGNORECASE)


def _suggests(words):
    """Whether an error message tells the user how to put it right."""
    words = re.sub(r'\\\((?:[^()]|\([^()]*\))*\)', '0', words).replace("\\n", "\n")
    return " " in words.strip() and (SUGGESTION_RE.search(words) is not None or SUGGESTED_RULE_RE.search(words) is not None)


def _reads_as_error(words, lines, i):
    """Whether words written out at line i are an error and not help for filling in the field."""
    if SUGGESTION_RE.search(words) and ERROR_WORDING_RE.search(words):
        return True
    plain = re.sub(r'(?i)\b(?:enter|provide|choose|select) a valid\b', '', WEAK_ERROR_RE.sub("", words))
    if ERROR_PHRASE_RE.search(plain):
        return True
    above = list(_blocks_above(lines, i))
    if any(_is_if(lines[j]) and ERROR_CONDITION_RE.search(lines[j]) for j in above):
        return True
    chains = [modifier_chain_window(lines, i, max_lines=40)] + [modifier_chain_window(lines, j, max_lines=200) for j in above[:1]
                                                               if not re.match(r'\s*(?:VStack|Form|Section|ScrollView|List)\b', lines[j])]
    return any(ERROR_STYLE_RE.search("\n".join(l for _, l in c)) for c in chains)


def _expression(code, start):
    """The source of the expression that starts at `start`, over the lines it runs on to."""
    out, depth = [], 0
    for line in code[start:start + 4000].split("\n")[:40]:
        if out and depth <= 0 and not re.match(r'\s*(?:[?:+.]|\|\||&&)', line) and not re.search(r'(?:[=?:+(,]|return)\s*$', out[-1]):
            break
        out.append(line)
        bare = ERROR_STRING_RE.sub('""', line)
        depth += sum(bare.count(c) for c in "{([") - sum(bare.count(c) for c in "})]")
        if depth < 0:
            break
    return "\n".join(out)


def _strings_of(expression, files, code=""):
    """The messages an expression can give: its own, and those of the functions and error types it uses."""
    found = ERROR_STRING_RE.findall(expression)
    bare = ERROR_STRING_RE.sub('""', expression)
    for called in set(re.findall(r'(?<![\w])([a-z]\w*)\s*\(', bare)) - {"if", "switch", "guard", "return", "map", "filter", "first"}:
        found += ERROR_STRING_RE.findall(_source_of(called, files, "func"))
    for kind in set(re.findall(r'\b([A-Z]\w*(?:Error|Validation\w*))\b', bare)):
        found += ERROR_STRING_RE.findall(_source_of(kind, files, "enum|struct|extension"))
    return found


def _messages_in(name, code, files):
    """Every message the code puts in `name`: assigned, computed, appended, or given to the state
    case of that name."""
    found = []
    n = re.escape(name)
    for m in re.finditer(r'(?<![\w])' + n + r'[?!]?(?:\[[^\]\n]*\])?\s*=(?!=)', code):
        found += _strings_of(_expression(code, m.end()), files)
    for m in re.finditer(r'(?:\.' + n + r'|\b' + n + r'\.(?:append|insert))\s*\(', code):
        found += _strings_of(_err_args(code, m.end()), files)
    for m in re.finditer(r'\bvar\s+' + n + r'\s*:\s*\[?([A-Z]\w*)[^\n={]*(\{)?', code):
        if m.group(2):
            found += _strings_of(_braced(code, m.end()), files)
        if m.group(1) not in ("String", "Bool", "Error", "Text", "LocalizedStringKey", "Int"):
            found += ERROR_STRING_RE.findall(_source_of(m.group(1), files, "enum|struct|extension"))
    return found


def _unique(items):
    return list(dict.fromkeys(items))


def swiftui_error_suggestions(lines, text, files=()):
    """(line, window, message) of each error message that a screen-reader user is told and that
    says how to fix the error. An error that can read several ways gives each such message."""
    code = _err_without_comments(text)
    out = []
    for i, window, name, wording, reason in _judged_errors(lines, text, files, any_view=True):
        if reason:
            continue
        own = OWN_LABEL_RE.search(_own_chain(window))
        if own and not (name and re.search(r'\b' + re.escape(name) + r'\b', own.group(1))):
            messages = [own.group(1)]  # what VoiceOver says in place of the text
            if not name and not _reads_as_error(wording, lines, i):
                continue
        elif wording and not name:
            messages = [wording] if _reads_as_error(wording, lines, i) else []
        else:
            messages = [wording] if wording else []
            messages += _messages_in(name, code, files)
            for owner in set(re.findall(r'\b(\w+)[?!]?\.' + re.escape(name) + r'\b', code)):
                kind = _model_type(code, owner)
                if kind:
                    messages += _messages_in(name, _source_of(kind, files, "class|struct|actor|extension"), files)
            if not ERROR_NAME_RE.search(name):  # a status line has ordinary messages too
                messages = [m for m in messages if ERROR_PHRASE_RE.search(m)]
        out += [(i, window, m) for m in _unique(messages) if _suggests(m)]
    return out


# Functions that build a screen before anyone uses it: text set there is not a new error.
UIKIT_SETUP_FUNC_RE = re.compile(r'(?i)^(?:init|loadView|viewDidLoad|viewWillAppear|viewDidLayoutSubviews|layoutSubviews|awakeFromNib|'
                                 r'(?:set[uU]p|setUp|configure|build|make|create|layout|add|style|clear|hide|reset|place)\w*)$')


# A closure that a set-up function hands over to run when something happens later.
LATER_CLOSURE_RE = re.compile(r'(?:\bUIAction\b[^\n{]*|\.(?:sink|bind|subscribe|drive|observe)\b[^\n{]*|\bon[A-Z]\w*\s*=\s*)\{')
# Calls that take a label to style or place it, not to show it.
STYLING_CALL_RE = re.compile(r'spacing|priority|colou?r|font|theme|style|appearance|constraint|layout|reset|offset|inset|frame|hidden', re.I)


UIKIT_FIELD_RE = re.compile(r'\b(?:UITextField|UITextView|UISearchTextField|UISearchBar|UISwitch|UISlider|UIStepper|UISegmentedControl|UIPickerView|'
                            r'UIDatePicker|UIColorWell)\b|[:=]\s*\[?\s*(?=[A-Z])\w*(?:TextField|TextView|Check[bB]ox|Check[bB]ox(?:Button|View|Control)|RadioButton|RadioGroup)\b')
UIKIT_CONTROL_BASES = r'UITextField|UITextView|UISlider|UISwitch|UIStepper|UISegmentedControl\b'
UIKIT_TICK_RE = re.compile(r'\.isSelected\b|\.toggle\s*\(|\b((?:self\.)?\w+)\s*=\s*!\s*\1\b')


VALUE_CONTROL_RE = re.compile(r'\.(?:valueChanged|editingChanged)\b|\bvar\s+(?:\w*[vV]alue|\w*[rR]ating|isOn|isChecked|text|selected\w+)\b|'
                              r'\bclass\s+\w*(?:Rating|Stepper|Slider|Switch|Toggle|Check|Radio|Picker|Field|Input|Segment|Dial)')


def _without_non_fields(code):
    """`code` without the controls that take no form value: read-only text views, playback
    sliders, and the search bar or filter of a list."""
    if not re.search(r'\.isEditable\s*=(?!\s*false)', code):
        code = re.sub(r':\s*UITextView\s*=\s*\{[^{}]*\.isEditable\s*=\s*false[^{}]*\}', '', code)
        for name in set(re.findall(r'(\w+)[?!]?\.isEditable\s*=\s*false', code)):
            code = re.sub(r'\b(?:let|var)\s+' + name + r'\s*[:=]\s*UITextView\b', '', code)
    code = re.sub(r'\b(?:let|var)\s+\w*(?:scrub|seek|progress|playback|volume|position|timeline)\w*\s*[:=]\s*UISlider\b(?:[!?]|\s*=\s*UISlider\b)?', '', code, flags=re.I)
    if re.search(r'\bUI(?:Table|Collection)View\b', code):
        code = re.sub(r'\b(?:UISearchBar|UISegmentedControl)\b', '', code)
    return code


def _header_of(kind, files):
    """What the class `kind` inherits from and conforms to, or ''."""
    for _, code in _scanned_code(files)[0]:
        m = kind in code and re.search(r'\bclass\s+' + kind + r'\b(?:\s*<[^>{]*>)?\s*:\s*([^{]*)\{', code)
        if m:
            return m.group(1)
    return ""


def _is_view_class(header, files, depth=0):
    """Whether a class with this inheritance list is a view, directly or through the app's own."""
    base = re.match(r'\s*([A-Z]\w*)', header)
    if not base or depth > 5:
        return False
    if base.group(1).startswith("UI"):
        return "Controller" not in base.group(1)
    return _is_view_class(_header_of(base.group(1), files), files, depth + 1)


def _has_uikit_field(body, files, header="", seen=None):
    """Whether a class holds a form control: one of UIKit's, a checkbox or rating made from
    buttons or images, a menu that shows its choice, or a view of the app's that is or holds one."""
    seen = set() if seen is None else seen
    if UIKIT_FIELD_RE.search(_without_non_fields(body)):
        return True
    button = "UIButton" in body or "UIButton" in header
    if _draws_checkbox(body) and UIKIT_TICK_RE.search(body) and (button or ("UIImageView" in body and "UITapGestureRecognizer" in body)):
        return True
    if button and re.search(r'changesSelectionAsPrimaryAction\s*=\s*true', body) and (_draws_checkbox(body) or re.search(r'\.menu\s*=|\bUIMenu\s*\(', body)):
        return True
    if re.search(r'\bshowsMenuAsPrimaryAction\s*=\s*true', body) and any(
            re.search(r'\b(?:self[?!]?\.)?(?!\w*(?:[sS]ort|[fF]ilter))[a-z]\w*\s*=(?!=)\s*(?!true\b|false\b|nil\b)[\w.]|\.setTitle\s*\(', _braced(body, a.end()))
            for a in re.finditer(r'\bUIAction\s*\([^{}]*\{', body)):
        return True
    if button and re.search(r'"star(?:\.fill)?"', body) and re.search(r'\b\w*[rR]ating\w*\s*=(?!=)|\[UIButton\]', body):
        return True
    kinds = set(re.findall(r'\b(?:let|var)\s+\w+\s*(?::\s*|=\s*)\[?([A-Z]\w*)', body)) | set(re.findall(r'\bas[!?]\s*([A-Z]\w*Cell)\b|', body)) \
        | set(re.findall(r'\b([A-Z]\w*Cell)\.self\b', body)) | set(re.findall(r'^\s*([A-Z]\w*)', header))
    for kind in kinds:
        if not kind or kind in seen or kind.startswith("UI") or (kind.endswith(("Controller", "VC", "ViewModel", "Coordinator")) and not header.startswith(kind)):
            continue
        seen.add(kind)
        above = _header_of(kind, files)
        if re.match(r'\s*(?:' + UIKIT_CONTROL_BASES + r')\b', above) or re.search(r'\b(?:UIKeyInput|UITextInput)\b', above):
            return True
        source = _source_of(kind, files, "class")
        # A control of the app's own is a field when it holds a value; a card only takes taps.
        root = above
        for _ in range(5):
            up = re.match(r'\s*([A-Z]\w*)', root)
            if not up or up.group(1).startswith("UI"):
                break
            root = _header_of(up.group(1), files)
        if re.match(r'\s*UIControl\b', root) and VALUE_CONTROL_RE.search(source + " class " + kind):
            return True
        if re.search(r'Rating|Stepper|Check|Radio|OTP|Pin(?=[A-Z]|$)|Code(?:Entry|Input)', kind) \
                and re.search(r'\bvar\s+(?:\w*[vV]alue|\w*[rR]ating|\w*[cC]ode|\w*[pP]in|isOn|isChecked|selected\w*)\b', source):
            return True
        # Only a view, or the class this one extends, can put a field on the screen.
        if not header.startswith(kind) and not _is_view_class(above, files):
            continue
        if (source or above) and _has_uikit_field(source, files, above, seen):
            return True
    return False


def _field_says(part, label, value):
    """Whether the code also gives `value`, the label's new text, to another view to speak."""
    value = value.strip().rstrip("}").strip()
    if not re.fullmatch(r'"(?:\\.|[^"\\])+"|[A-Za-z_][\w.]*', value):
        return False
    return any(m.group(1) != label and re.search(r'(?<![\w.])' + re.escape(value) + r'(?![\w.])', m.group(2))
               for m in re.finditer(r'(\w+)[?!]?\.accessibility(?:Value|Hint|Label)\s*=\s*([^\n;]*)', part))


def _label_messages(label, texts, parts, body, files, shared):
    """Every message a label can show: written out where its text is set, held in what the text is
    set from, or handed to the function that sets it. `shared` is for a field view of the app's,
    which is given its messages by other classes."""
    everywhere = "\n".join(code for _, code in _scanned_code(files)[0]) if shared else body
    found = ERROR_STRING_RE.findall(texts)
    for m in re.finditer(r'(?<![\w.])(?:self[?!]?\.)?' + re.escape(label) + r'[?!]?\.(?:text|attributedText)\s*=(?!=)', body):
        found += _strings_of(_expression(body, m.end()), files)
    for value in set(re.findall(r'(?<![\w.])(?:\w+[?!]?\.)*([a-z]\w*)', ERROR_STRING_RE.sub('', texts))):
        if not ERROR_NAME_RE.search(value) and value not in ("message", "text"):
            continue
        found += _messages_in(value, everywhere, files)
        for owner in set(re.findall(r'\b(\w+)[?!]?\.\$?' + value + r'\b', body)):
            kind = _model_type(body, owner)
            if kind:
                found += _messages_in(value, _source_of(kind, files, "class|struct|actor|extension"), files)
    for part in parts:
        f = re.match(r'[^\n]*?\bfunc\s+(\w+)\s*\(([^)]*)\)', part)
        sets = f and re.search(re.escape(label) + r'[?!]?\.(?:text|attributedText)\s*=\s*([a-z]\w*)\b', part)
        if sets and re.search(r'\b' + sets.group(1) + r'\s*:', f.group(2)):
            for m in re.finditer(r'(?<!func )\b' + f.group(1) + r'\s*\(', everywhere):
                found += _strings_of(_err_args(everywhere, m.end()), files)
    # Handed over together with the label: showError("…", on: emailErrorLabel).
    for m in re.finditer(r'(?<!func )\b\w*(?:[sS]how|[dD]isplay|[pP]resent|[sS]et|[mM]ark|[uU]pdate)\w*\s*\(', body):
        args = _err_args(body, m.end())
        if re.search(r'(?<![\w.])' + re.escape(label) + r'\b', args):
            found += ERROR_STRING_RE.findall(args)
    if not ERROR_NAME_RE.search(label):  # a status line has ordinary messages too
        found = [m for m in found if ERROR_PHRASE_RE.search(m)]
    return [m for m in _unique(found) if _suggests(m)]


def _later_code(body):
    """The parts of a class that run after its screen is built: functions, property observers, and
    in set-up functions only the closures that run later."""
    lines = body.split("\n")
    for f in re.finditer(r'\bfunc\s+(\w+)\s*(?=[(<])|\b(init)\s*(?=\()|\b(?:didSet|willSet|set)\s*(?:\(\s*\w+\s*\)\s*)?\{', body):
        name = f.group(1) or f.group(2)
        if name is None:
            # An outlet's own observer styles the view when the screen loads.
            if not re.search(r'\bvar\s+\w+\s*:\s*UI\w+[!?]?\s*\{\s*$', body[max(0, f.start() - 200):f.start()]):
                yield _braced(body, f.end())
            continue
        at = body.count("\n", 0, f.start())
        part = "\n".join(lines[at:_func_close(lines, at) + 1])
        if UIKIT_SETUP_FUNC_RE.match(name):
            part = "\n".join(_braced(part, m.end()) for m in LATER_CLOSURE_RE.finditer(part))
        yield part


def _label_is_told(label, texts, shown, sources, posts, body, lines, labels):
    """Whether a screen-reader user hears what code puts in the label."""
    mine = set(re.findall(r'\b[a-z]\w*', ERROR_STRING_RE.sub('', texts)))
    others = (set(shown) | sources) - mine - {label}
    if any(_is_announced(n, "", posts, others | {n}) for n in {label} | (mine & sources)):
        return True
    if any(s and s in p for p in posts for s in ERROR_STRING_RE.findall(texts)):
        return True
    declared = "\n".join(lines[labels[label]:_close_of(lines, labels[label]) + 1])
    if LIVE_TRAIT_RE.search(declared) or re.search(re.escape(label) + r'[?!]?\.accessibilityTraits[^\n]*\.updatesFrequently', body):
        return True
    return re.search(r'\.accessibility(?:Value|Hint|Label)\s*=\s*[^\n]*\b' + re.escape(label) + r'\b', body) is not None


def check_uikit_error_not_announced(files):
    """UIKit error labels that code fills in or shows, in a class that never announces them. The
    row carries the class and the property, which the framework finds on the live screen."""
    findings = []
    scanned, helpers = _scanned_code(files)
    for path, code in scanned:
        if "import UIKit" not in code or "Label" not in code:
            continue
        lines = code.split("\n")
        for c in re.finditer(r'\bclass\s+(\w+)(?:\s*<[^>{]*>)?\s*(?:(?::|where\b)[^{]*)?\{', code):
            first = code.count("\n", 0, c.end() - 1)
            last = _close_of(lines, first)
            labels = {}
            for k in range(first, last + 1):
                d = re.search(r'\b(?:let|var)\s+(\w+)\s*(?::\s*UILabel\b|=\s*UILabel\s*\()', lines[k])
                if not d:
                    # A label of the app's own type, or made by a function: judged when its source is here.
                    d = re.search(r'\b(?:let|var)\s+(\w*[eE]rror\w*)\s*(?::\s*([A-Z]\w*Label)\b|=\s*(?:\w+\.)?(\w*Label)\s*\()', lines[k])
                    if d and not _is_silent(d.group(2) or d.group(3), files):
                        continue
                if d and _opener_above(lines, k) == first:
                    labels[d.group(1)] = k
            if not labels:
                continue
            body = "\n".join(lines[first:last + 1])
            if not _has_uikit_field(body, files, _header_of(c.group(1), files)):
                continue
            body += "\n" + _source_of(c.group(1), files, "extension")
            shown, spoken = {}, {}
            parts = list(_later_code(body))
            for part in parts:
                checks = " ".join(re.findall(r'\b(?:if|guard|case)\b[^\n{]*|[^\n]*\?[^\n]*:', part))
                for label in labels:
                    own = r'(?<![\w.])(?:self[?!]?\.)?' + re.escape(label) + r'[?!]?'
                    texts = re.findall(own + r'\.(?:text|attributedText)\s*=(?!=)\s*([^\n;]*)', part)
                    texts = [t for t in texts if t.strip() not in ('""', "nil", "")]
                    reveals = re.search(own + r'\.(?:isHidden\s*=(?!=|\s*true\b)|alpha\s*=(?!=|\s*0(?:\.0)?\s*(?:$|[;}\n])))', part)
                    # Handed to a function of the app that shows it.
                    passed = any(not STYLING_CALL_RE.search(p) and any(re.search(r'\bfunc\s+' + p + r'\b', o) for _, o in scanned)
                                 for p in re.findall(r'(?<!func )\b(\w*(?:show|display|present|set|mark|update)\w*)\s*\([^\n]*(?<![\w.])'
                                                     + re.escape(label) + r'\b', part, re.I))
                    words = [w for t in texts for w in ERROR_STRING_RE.findall(t) if ERROR_PHRASE_RE.search(w)]
                    worded = any(ERROR_PHRASE_RE.search(WEAK_ERROR_RE.sub("", w)) for w in words) or (words and ERROR_CONDITION_RE.search(checks))
                    if any(_field_says(part, label, t) for t in texts):
                        spoken.setdefault(label, "\n".join(texts))
                        continue
                    # Written when the screen is set up and shown later: an error by its words, whatever its name.
                    written = reveals and any(ERROR_PHRASE_RE.search(WEAK_ERROR_RE.sub("", w))
                                              for t in re.findall(own + r'\.text\s*=(?!=)\s*([^\n;]*)', body) for w in ERROR_STRING_RE.findall(t))
                    if worded or written or (ERROR_NAME_RE.search(label) and (texts or reveals or passed)):
                        shown[label] = "\n".join(([shown[label]] if label in shown else []) + texts)
            if not shown and not spoken:
                continue
            posts = _announced_texts(body, helpers)
            sources = {w for t in shown.values() for w in re.findall(r'\b[a-z]\w*', ERROR_STRING_RE.sub('', t)) if ERROR_NAME_RE.search(w)}
            for label, texts in {**spoken, **shown}.items():
                if label not in shown or _label_is_told(label, texts, shown, sources, posts, body, lines, labels):
                    if not ERROR_NAME_RE.search(label) and label not in shown:
                        continue
                    declared = "\n".join(lines[labels[label]:_close_of(lines, labels[label]) + 1])
                    said = re.search(r'\.text\s*=\s*("(?:\\.|[^"\\])*")', declared)
                    shared = re.search(r'\bUI(?!\w*Controller)\w*(?:View|Control|Cell|Field)\b', _header_of(c.group(1), files)) is not None
                    messages = _label_messages(label, texts + ("\n" + said.group(1) if said else ""), parts, body, files, shared)
                    if messages:
                        findings.append({"check": "UIKIT_ERROR_SUGGESTION", "severity": "PASS", "file": path,
                                         "line": labels[label] + 1, "element": label, "owner": c.group(1),
                                         "detail": f"{label} is announced when it appears and tells the user how to fix the error: {messages[0]}"})
                    continue
                findings.append({"check": "UIKIT_ERROR_NOT_ANNOUNCED", "severity": "FAIL", "file": path,
                                 "line": labels[label] + 1, "element": label, "owner": c.group(1),
                                 "detail": f"{label} is shown after the user acts and nothing announces it, so a screen-reader user is not told what went wrong"})
    return findings


def _func_close(lines, at):
    """The last line of the function declared at line `at`, whose `{` may be lines below."""
    depth, opened = 0, False
    for k in range(at, len(lines)):
        code = ERROR_STRING_RE.sub('""', lines[k])
        opened = opened or "{" in code
        depth += code.count("{") - code.count("}")
        if opened and depth <= 0:
            return k
    return len(lines) - 1


FIELD_RE = re.compile(r'^\s*(TextField|SecureField)\s*\(')
PROGRESS_RE = re.compile(r'^\s*ProgressView\b')

# Loading indicators beyond a bare ProgressView: a spinner drawn on a button's fill, and a
# custom indicator built from shapes (a ring, bouncing dots, skeleton bars). A custom one is
# recognised only when its stack says it is loading — a label with loading wording, or the
# .updatesFrequently trait — so ordinary decorative shapes are never judged as indicators.
LOADING_WORDS_RE = re.compile(
    r'\b(?:loading|refreshing|submitting|in progress|please wait|busy|saving|uploading|'
    r'downloading|syncing|processing)\b', re.I)
LOADING_STACK_RE = re.compile(r'^\s*(ZStack|HStack|VStack)\b')
LOADING_SHAPE_RE = re.compile(r'^\s*(?:Circle|Capsule|Ellipse|Rectangle|RoundedRectangle)\b')
SHAPE_PAINT_CALLS = (".stroke", ".fill", ".foregroundStyle", ".foregroundColor")
A11Y_LABEL_TEXT_RE = re.compile(r'\.accessibilityLabel\s*\(\s*(?:Text\s*\(\s*)?"([^"]{1,60})"')
BUTTON_OPEN_RE = re.compile(r'^\s*Button\b')


def _block_end(lines, i, limit=40):
    """Index of the line closing the block line i leaves open (`Button(action: {}) {` leaves
    one open: the label's), or None when line i opens nothing."""
    depth = lines[i].count("{") - lines[i].count("}")
    if depth <= 0:
        return None
    for j in range(i + 1, min(i + limit, len(lines))):
        depth += lines[j].count("{") - lines[j].count("}")
        if depth <= 0:
            return j
    return None


def _trailing_chain(lines, end, limit=20):
    """The `.modifier(...)` lines written after the brace on line `end`, as (idx, line) pairs."""
    out, depth = [], 0
    for k in range(end + 1, min(end + 1 + limit, len(lines))):
        st = lines[k].strip()
        if not st or st.startswith("//"):
            continue
        if depth <= 0 and not st.startswith("."):
            break
        out.append((k, lines[k]))
        depth += (st.count("(") - st.count(")")) + (st.count("{") - st.count("}"))
    return out


def _loading_label(chain):
    m = A11Y_LABEL_TEXT_RE.search(chain)
    return m.group(1) if m else source_label(chain)


def _enclosing_button_fill(lines, i):
    """The fill of the Button whose label holds line i: its .background colour, or its .tint
    when the style paints the tint (.borderedProminent). None when line i is not in one."""
    for j in range(i - 1, max(-1, i - 10), -1):
        if not BUTTON_OPEN_RE.match(lines[j]):
            continue
        end = _block_end(lines, j)
        if end is None or end < i:
            return None
        chain = "\n".join(l for _, l in _trailing_chain(lines, end))
        fill = _call_color(chain, ".background")
        if fill is not None:
            return fill
        if "borderedProminent" in chain:
            return _call_color(chain, ".tint")
        return None
    return None


def loading_indicators(lines):
    """Every loading indicator in a file whose colours can be read, as
    (window, label, foreground, surface): `window` holds the (idx, line) pairs that
    `_first_src` anchors on."""
    out = []
    for i, line in enumerate(lines):
        if line.strip().startswith("//"):
            continue
        if PROGRESS_RE.match(line):
            window = modifier_chain_window(lines, i, max_lines=40)
            chain = "\n".join(l for _, l in window)
            tint = _call_color(chain, ".tint")
            if tint is None:
                continue
            if not XCTEST_RULES:
                out.append((window, source_label(chain), tint, _surface_color(chain)))
                continue
            surface = _surface_color(chain) if ".background" in chain else (
                _enclosing_button_fill(lines, i) or _surface_color(chain))
            out.append((window, _loading_label(chain), tint, surface))
            continue
        if not XCTEST_RULES:
            continue
        stack = LOADING_STACK_RE.match(line)
        if not stack or "{" not in line:
            continue
        end = _block_end(lines, i)
        if end is None or end == i:
            continue
        trailing = _trailing_chain(lines, end)
        chain = "\n".join(l for _, l in trailing)
        named = A11Y_LABEL_TEXT_RE.search(chain)
        if not ((named and LOADING_WORDS_RE.search(named.group(1))) or ".updatesFrequently" in chain):
            continue
        body = lines[i + 1:end]
        if any(re.search(r'\b(?:Text|ProgressView|Button|Image|TextField|Toggle)\b', b) for b in body):
            continue
        colours = []
        for k in range(i + 1, end):
            if not LOADING_SHAPE_RE.match(lines[k]):
                continue
            shape = "\n".join(l for _, l in modifier_chain_window(lines, k, max_lines=10))
            for call in SHAPE_PAINT_CALLS:
                c = _call_color(shape, call)
                if c is not None:
                    colours.append(c)
                    break
        if not colours:
            continue
        fg = colours[-1]
        # Layered (ZStack): the indicator is drawn on the shape beneath it, e.g. a ring's track.
        behind = next((c for c in colours[:-1] if c != fg), None) if stack.group(1) == "ZStack" else None
        out.append(([(i, line)] + trailing, named.group(1) if named else "", fg, behind or _surface_color(chain)))
    return out

TINT_CONTROL_RE = re.compile(r'^\s*(Toggle|Slider)\s*[\(\{]')
ICON_RE = re.compile(r'^\s*Image\s*\(\s*systemName\s*:')
# A control whose label is an icon: `Button { } label: { Image(systemName: ...) }`. The control
# carries the `.srcLine()` tag, so it is the control that is judged — not the Image inside it.
ICON_HOST_RE = re.compile(r'^\s*(Button|Menu|NavigationLink|Link)\s*[\(\{]')
LABEL_CLOSURE_RE = re.compile(r'\blabel\s*:\s*\{')
TEXT_VIEW_RE = re.compile(r'\bText\s*\(')


def host_modifier_text(window):
    """The modifiers written directly on the control `window` describes — `.accessibilityLabel`,
    `.foregroundStyle`, `.background` after its closing brace — with string literals kept, so a
    `Color(hex: "#...")` stays readable. Modifiers inside the control's closures are left out."""
    def delta(text):
        return (text.count("{") - text.count("}")) + (text.count("(") - text.count(")"))
    out, depth, capturing = [], 0, False
    for _, text in window:
        starts_modifier = depth == 0 and text.strip().startswith(".")
        if starts_modifier:
            capturing = True
        if capturing:
            out.append(text)
        depth += delta(text)
        if depth <= 0:
            capturing = False
    return "\n".join(out)


def icon_surface(icon_chain, host_chain):
    """What an icon is drawn on: its own `.background`, else the control's, else the white page."""
    return (_call_color(icon_chain, ".background")
            or _call_color(host_chain, ".background")
            or (255, 255, 255))


def icon_host_icons(lines, window):
    """The icon-only label of the control `window` describes, as [(image_line_index, chain_text)].

    Empty when the control's label shows text — the text is judged for contrast as text, and an
    icon beside it is not what the control is understood by. For `NavigationLink { destination }
    label: { icon }` only the `label:` closure is read, never the destination screen."""
    start = 0
    for pos, (_, text) in enumerate(window):
        if LABEL_CLOSURE_RE.search(text):
            start = pos
            break
    region = window[start:]
    if any(TEXT_VIEW_RE.search(text) for _, text in region):
        return []
    icons = []
    for idx, text in region:
        if ICON_RE.match(text) and not text.strip().startswith("//"):
            chain = "\n".join(l for _, l in modifier_chain_window(lines, idx, max_lines=40))
            icons.append((idx, chain))
    return icons
TAB_RE = re.compile(r'^\s*TabView\b')
MODAL_TRAIT_RE = re.compile(r'\.accessibilityAddTraits\s*\([^)]*\.isModal')
MODAL_CONTAINER_RE = re.compile(
    r'^\s*(?:VStack|HStack|ZStack|Group|Form|List|ScrollView|NavigationStack|Section)\b')
OPERABLE_RE = re.compile(r'\b(?:Button|Toggle|TextField|SecureField|Slider|Stepper|Picker|Link)\s*[\(\{]')
DISMISS_WORDS_RE = re.compile(r'\b(?:dismiss|cancel|close|done|back)\b', re.IGNORECASE)
NAV_TITLE_RE = re.compile(r'\.navigationTitle\s*\(\s*(?:Text\s*\(\s*)?(?:"([^"]*)"|([A-Za-z_][\w.]*))')


def _call_color(chain, call):
    """The first measurable colour inside `.call(...)`, or None."""
    at = chain.find(call + "(")
    if at < 0:
        return None
    body = balanced_call_body(chain, at + len(call))
    return first_measurable_color(body) if body else None


def _surface_color(chain):
    # Read the whole `.background(...)` call: `Color(hex: "#F0F0F0")` nests parentheses, and
    # the shortcut below stops at the first `)`, so it never saw a hex background.
    bg = _call_color(chain, ".background")
    if bg is not None:
        return bg
    bg_match = re.search(r'\.background\s*\(([^)]*(?:\([^)]*\)[^)]*)*)\)', chain)
    if bg_match:
        bg = first_measurable_color(bg_match.group(1))
        if bg:
            return bg
    return (255, 255, 255)


def check_swiftui_batch2_rules(files):
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "import SwiftUI" not in text:
            continue
        lines = text.splitlines()
        seen = set()
        icon_done = set()   # Image lines already judged through the control that holds them

        def add(check, severity, anchor, element, detail):
            key = (check, anchor)
            if key in seen:
                return
            seen.add(key)
            findings.append({"check": check, "severity": severity, "file": path,
                             "line": anchor + 1, "element": element, "detail": detail})

        # Loading indicator contrast: ProgressView, a spinner on a button, custom indicators.
        for window, element, fg, surface in loading_indicators(lines):
            anchor = _first_src(window, lines)
            ratio = contrast_ratio_rgb(fg, surface)
            if anchor is not None and ratio < 3.0:
                add("SWIFTUI_LOADING_CONTRAST", "FAIL", anchor, element,
                    f"loading indicator contrast ratio {ratio:.2f}:1 is below the 3:1 minimum")

        # Error text a screen-reader user is not told about.
        for at, window, element, detail in swiftui_unannounced_errors(lines, text, files):
            anchor = _first_src(window, lines)
            add("SWIFTUI_ERROR_NOT_ANNOUNCED", "FAIL", at if anchor is None else anchor, element, detail)

        titled = False
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("//"):
                continue

            # Screen title — once per file.
            nt = NAV_TITLE_RE.search(line)
            if nt and not titled and ((nt.group(1) or "").strip() or nt.group(2)):
                titled = True
                add("SWIFTUI_SCREEN_TITLE", "PASS", i, nt.group(1) or nt.group(2),
                    "the screen declares a title with .navigationTitle")

            # Text field border contrast.
            if FIELD_RE.match(line):
                window = modifier_chain_window(lines, i, max_lines=40)
                anchor = _first_src(window, lines)
                if anchor is not None:
                    chain = "\n".join(l for _, l in window)
                    border = _call_color(chain, ".border")
                    if border is None:
                        ov = chain.find(".overlay(")
                        if ov >= 0:
                            body = balanced_call_body(chain, ov + len(".overlay"))
                            if body and ".stroke(" in body:
                                st = balanced_call_body(body, body.find(".stroke(") + len(".stroke"))
                                border = first_measurable_color(st) if st else None
                    if border is not None:
                        ratio = contrast_ratio_rgb(border, _surface_color(chain))
                        if ratio < 3.0:
                            add("SWIFTUI_FIELD_BORDER_CONTRAST", "FAIL", anchor, source_label(chain),
                                f"field border contrast ratio {ratio:.2f}:1 is below the 3:1 minimum")


            # An icon-only Button / Menu / NavigationLink / Link: the icon colour against the
            # surface it is drawn on. The control holds the source tag, so it anchors the finding.
            if ICON_HOST_RE.match(line):
                window = modifier_chain_window(lines, i, max_lines=60)
                anchor = _first_src(window, lines)
                if anchor is not None:
                    host_chain = host_modifier_text(window)
                    for icon_idx, icon_chain in icon_host_icons(lines, window):
                        icon_done.add(icon_idx)
                        colour = (_call_color(icon_chain, ".foregroundStyle")
                                  or _call_color(icon_chain, ".foregroundColor")
                                  or _call_color(host_chain, ".foregroundStyle")
                                  or _call_color(host_chain, ".foregroundColor")
                                  or _call_color(host_chain, ".tint"))
                        if colour is None:
                            continue
                        ratio = contrast_ratio_rgb(colour, icon_surface(icon_chain, host_chain))
                        if ratio < 3.0:
                            add("SWIFTUI_CONTROL_CONTRAST", "FAIL", anchor, source_label(icon_chain),
                                f"control colour contrast ratio {ratio:.2f}:1 is below the 3:1 minimum")
                        else:
                            add("SWIFTUI_CONTROL_CONTRAST_OK", "PASS", anchor, source_label(icon_chain),
                                f"control colour contrast ratio {ratio:.2f}:1 meets the 3:1 minimum")

            # Other non-text controls: switch / slider tint, icon colour.
            if TINT_CONTROL_RE.match(line) or (ICON_RE.match(line) and i not in icon_done):
                window = modifier_chain_window(lines, i, max_lines=40)
                anchor = _first_src(window, lines)
                if anchor is not None:
                    chain = "\n".join(l for _, l in window)
                    colour = _call_color(chain, ".tint")
                    if colour is None:
                        colour = _call_color(chain, ".foregroundColor") or _call_color(chain, ".foregroundStyle")
                    if colour is not None:
                        ratio = contrast_ratio_rgb(colour, _surface_color(chain))
                        if ratio < 3.0:
                            add("SWIFTUI_CONTROL_CONTRAST", "FAIL", anchor, source_label(chain),
                                f"control colour contrast ratio {ratio:.2f}:1 is below the 3:1 minimum")
                        else:
                            add("SWIFTUI_CONTROL_CONTRAST_OK", "PASS", anchor, source_label(chain),
                                f"control colour contrast ratio {ratio:.2f}:1 meets the 3:1 minimum")

            # Tab control hidden from VoiceOver.
            if TAB_RE.match(line):
                window = modifier_chain_window(lines, i, max_lines=120)
                anchor = _first_src(window, lines)
                if anchor is not None and re.search(r'\.accessibilityHidden\s*\(\s*true\s*\)',
                                                    modifiers_at_depth_zero(window)):
                    for element, detail in hidden_tab_rows("TabView", window, text,
                                                           "marked .accessibilityHidden(true)", "TabView"):
                        # Not add(): that keeps one row per line, and these share theirs.
                        findings.append({"check": "SWIFTUI_TAB_HIDDEN", "severity": "VALIDATE", "file": path,
                                         "line": anchor + 1, "element": element, "detail": detail})

            # Modals: a view carrying .isModal.
            if MODAL_CONTAINER_RE.match(line):
                window = modifier_chain_window(lines, i, max_lines=120)
                chain0 = modifiers_at_depth_zero(window)
                anchor = _first_src(window, lines)
                if anchor is None or not MODAL_TRAIT_RE.search(chain0):
                    continue
                body = "\n".join(l for _, l in window)
                name = source_label(body)
                if not OPERABLE_RE.search(body):
                    add("SWIFTUI_MODAL_NO_CONTROLS", "FAIL", anchor, name,
                        "dialog has no control a keyboard or switch user can operate")
                has_escape = re.search(r'\.accessibilityAction\s*\(\s*\.escape', body) is not None
                has_dismiss = False
                for idx, l in window:
                    if re.match(r'\s*Button\s*[\(\{]', l):
                        btn = "\n".join(x for _, x in modifier_chain_window(lines, idx, max_lines=12))
                        if DISMISS_WORDS_RE.search(btn):
                            has_dismiss = True
                if not (has_escape or has_dismiss):
                    add("SWIFTUI_MODAL_NO_ESCAPE", "FAIL", anchor, name,
                        "dialog has no dismiss button and no escape action, so a screen-reader user cannot leave it")
    return findings


# MARK: - Batch 3: gesture-only control, autocomplete, modal close, focus order
#
#   SWIFTUI_GESTURE_ONLY_NO_ACTION       FAIL      BB40071  tap-driven view, declared a button, no .accessibilityAction
#   SWIFTUI_GESTURE_ONLY_ACTION          PASS      BB40072  the same, with an .accessibilityAction
#   SWIFTUI_LINK_NOT_KEYBOARD_OPERABLE   FAIL      BB41067  a tap-driven .isLink view a keyboard cannot reach or press
#   SWIFTUI_CONTROL_NOT_FOCUSABLE        FAIL      BB41036  a Toggle/Slider/Stepper switched off with .focusable(false)
#   SWIFTUI_AUTOCOMPLETE_SPECIFIED       VALIDATE  BB40091  a field that declares .textContentType
#   SWIFTUI_MODAL_DISMISSIBLE            PASS      BB40114  an .isModal view with a dismiss button or escape action
#   SWIFTUI_FOCUS_ORDER_CHANGED          VALIDATE  BB40053  .accessibilitySortPriority puts a control ahead of one above it
#                                                  also: .onChange(of: <focus state>) that reassigns that focus state
#   SWIFTUI_FOCUS_ORDER_OK               PASS      BB40054  .accessibilitySortPriority keeps the layout order
#
# BB40107 (a change of language in one text) is read from the accessibility tree at run time,
# not from the source.

KB_FOCUS_CONTROL_RE = re.compile(
    r'^\s*(?:Toggle|Slider|Stepper|Picker|DatePicker|ColorPicker|TextField|SecureField)\s*\(')
TAP_HOST_RE = re.compile(r'\.onTapGesture\b|\.gesture\s*\(\s*TapGesture\b')
SORT_PRIORITY_RE = re.compile(r'\.accessibilitySortPriority\s*\(\s*(-?\d+(?:\.\d+)?)\s*\)')


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def check_swiftui_batch3_rules(files):
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "import SwiftUI" not in text:
            continue
        lines = text.splitlines()
        seen = set()

        def add(check, severity, anchor, element, detail):
            key = (check, anchor)
            if key in seen:
                return
            seen.add(key)
            findings.append({"check": check, "severity": severity, "file": path,
                             "line": anchor + 1, "element": element, "detail": detail})

        sorted_controls = []
        for i, line in enumerate(lines):
            if line.strip().startswith("//"):
                continue

            # A view that only a tap drives, declared a button.
            if TAP_HOST_RE.search(line):
                window = modifier_chain_window(lines, i, max_lines=60)
                anchor = _first_src(window, lines)
                if anchor is not None:
                    whole = _chain_before(lines, i) + "\n" + "\n".join(l for _, l in window)
                    if COMPLEX_GESTURE_RE.search(whole) is None and re.search(r'\.accessibilityAddTraits\s*\([^)]*\.isButton', whole):
                        name = nearby_label(lines, i)
                        if re.search(r'\.accessibilityAction\s*[\(\{]', whole):
                            add("SWIFTUI_GESTURE_ONLY_ACTION", "PASS", anchor, name,
                                "tap-driven view also exposes an .accessibilityAction, so it can be activated without a touch")
                        else:
                            add("SWIFTUI_GESTURE_ONLY_NO_ACTION", "FAIL", anchor, name,
                                "view is driven only by .onTapGesture and has no .accessibilityAction, so it cannot be activated without a touch")

            # A link built from a tap gesture. A `Link` is focusable and keyboard-operable by
            # itself; this one is only as reachable as its own modifiers make it.
            if TAP_HOST_RE.search(line):
                window = modifier_chain_window(lines, i, max_lines=60)
                anchor = _first_src(window, lines)
                if anchor is not None:
                    whole = _chain_before(lines, i) + "\n" + "\n".join(l for _, l in window)
                    if re.search(r'\.accessibilityAddTraits\s*\([^)]*\.isLink', whole):
                        # `.focusable(false)` and `.accessibilityRespondsToUserInteraction(false)`
                        # take the view out of keyboard focus; they are not "focusable".
                        opted_out = re.search(r'\.focusable\s*\(\s*false\s*\)|\.accessibilityRespondsToUserInteraction\s*\(\s*false\s*\)', whole)
                        focusable = re.search(r'\.focusable\s*\(', whole) and not opted_out
                        operable = re.search(r'\.onKeyPress\s*\(|\.accessibilityAction\s*[\(\{]', whole)
                        if not (focusable and operable):
                            why = ("it cannot receive keyboard focus (no .focusable())" if not focusable
                                   else "it takes focus, but a keyboard press has no .onKeyPress or .accessibilityAction to trigger")
                            add("SWIFTUI_LINK_NOT_KEYBOARD_OPERABLE", "FAIL", anchor, nearby_label(lines, i),
                                "link is driven only by .onTapGesture — " + why)

            # A control that has been taken out of the keyboard focus order (BB40066). Read from
            # the control's own modifiers at depth zero, so a child's .focusable(false) inside a
            # closure is not taken for the control's. A disabled control is skipped: being
            # passed over by Tab is what disabled means.
            if KB_FOCUS_CONTROL_RE.match(line) or ADJUSTABLE_ACTION_RE.search(line):
                if ADJUSTABLE_ACTION_RE.search(line):
                    window = modifier_chain_window(lines, i, max_lines=40)
                    chain0 = _chain_before(lines, i) + "\n" + modifiers_at_depth_zero(window)
                    anchor = _src_in(window, lines)
                else:
                    window = modifier_chain_window(lines, i, max_lines=40)
                    chain0 = modifiers_at_depth_zero(window)
                    anchor = _src_in(window, lines)
                if anchor is not None and re.search(r'\.focusable\s*\(\s*false\s*\)', chain0) \
                        and not re.search(r'\.disabled\s*\(\s*true\s*\)', chain0):
                    add("SWIFTUI_CONTROL_NOT_FOCUSABLE", "FAIL", anchor, source_label(lines[i] + "\n" + "\n".join(l for _, l in window)) or nearby_label(lines, i),
                        "control is switched off with .focusable(false), so Tab and Full Keyboard Access skip it")

            # Input purpose of a text field.
            fm = FIELD_RE.match(line)
            if fm:
                window = modifier_chain_window(lines, i, max_lines=40)
                anchor = _first_src(window, lines)
                if anchor is not None:
                    chain = "\n".join(l for _, l in window)
                    name = source_label(chain)
                    if re.search(r'\.textContentType\s*\(', chain):
                        add("SWIFTUI_AUTOCOMPLETE_SPECIFIED", "PASS", anchor, name,
                            "field declares its purpose with .textContentType")

            # A modal that can be closed.
            if MODAL_CONTAINER_RE.match(line):
                window = modifier_chain_window(lines, i, max_lines=120)
                anchor = _first_src(window, lines)
                if anchor is not None and MODAL_TRAIT_RE.search(modifiers_at_depth_zero(window)):
                    body = "\n".join(l for _, l in window)
                    has_escape = re.search(r'\.accessibilityAction\s*\(\s*\.escape', body) is not None
                    has_dismiss = False
                    for idx, l in window:
                        if re.match(r'\s*Button\s*[\(\{]', l):
                            btn = "\n".join(x for _, x in modifier_chain_window(lines, idx, max_lines=12))
                            if DISMISS_WORDS_RE.search(btn):
                                has_dismiss = True
                    if has_escape or has_dismiss:
                        add("SWIFTUI_MODAL_DISMISSIBLE", "PASS", anchor, source_label(body),
                            "dialog has a dismiss button or an escape action, so it can be closed without a touch")

            # A control whose focus position the app set with a sort priority.
            cm = NATIVE_CONTROL_RE.match(line)
            if cm and cm.group(1) in INTERACTIVE_KINDS:
                window = modifier_chain_window(lines, i, max_lines=60)
                anchor = _first_src(window, lines)
                pm = SORT_PRIORITY_RE.search(modifiers_at_depth_zero(window))
                if anchor is not None and pm:
                    sorted_controls.append({"line": i, "indent": _indent(line), "anchor": anchor,
                                            "priority": float(pm.group(1)),
                                            "name": source_label("\n".join(l for _, l in window)) or cm.group(1)})

        # Controls in one container: same indent, nothing shallower between them. Source order
        # is layout order, and a higher priority is focused first.
        groups = []
        for c in sorted_controls:
            if groups:
                last = groups[-1][-1]
                between = [l for l in lines[last["line"] + 1:c["line"]] if l.strip()]
                if c["indent"] == last["indent"] and all(_indent(l) >= c["indent"] for l in between):
                    groups[-1].append(c)
                    continue
            groups.append([c])
        for group in groups:
            if len(group) < 2:
                continue
            overtaken = next((a for n, a in enumerate(group)
                              if any(b["priority"] > a["priority"] for b in group[n + 1:])), None)
            if overtaken is not None:
                add("SWIFTUI_FOCUS_ORDER_CHANGED", "VALIDATE", overtaken["anchor"], overtaken["name"],
                    "an .accessibilitySortPriority makes a control below this one get focus first")
            else:
                add("SWIFTUI_FOCUS_ORDER_OK", "PASS", group[0]["anchor"], group[0]["name"],
                    f"the {len(group)} controls with an .accessibilitySortPriority are focused in layout order")

    return findings


# MARK: - Batch 4: map text alternative, adjustable value, error suggestion
#
#   SWIFTUI_MAP_NO_LABEL          FAIL  BB40140  a Map with no .accessibilityLabel, or an empty one
#   SWIFTUI_MAP_LABELLED          PASS  BB40141  a Map with a non-empty .accessibilityLabel
#   SWIFTUI_ADJUSTABLE_NO_VALUE   FAIL  BB40278  a Slider whose .accessibilityValue was blanked, or a
#                                                custom view with .accessibilityAdjustableAction and
#                                                no (or an empty) .accessibilityValue
#   SWIFTUI_ADJUSTABLE_VALUE      PASS  BB40279  a Slider left to the system's value or given one, or a
#                                                custom adjustable view with a non-empty value
#   SWIFTUI_ERROR_SUGGESTION      PASS  BB40097  error wording beside a field, reachable by VoiceOver,
#                                                that also says how to fix it
#
# A SwiftUI Map is backed by an MKMapView that never receives the SwiftUI label, and a SwiftUI
# Slider is not a UISlider, so these are read from the source like the other SwiftUI rules.
# A Stepper is not adjustable (VoiceOver gives it increment / decrement buttons), so it is not
# judged. Suggestion words match ErrorIdentificationWorkflow's list, as whole words.

MAP_RE = re.compile(r'^\s*Map\s*[\(\{]')
SLIDER_RE = re.compile(r'^\s*Slider\s*\(')
ADJUSTABLE_ACTION_RE = re.compile(r'\.accessibilityAdjustableAction\s*[\(\{]')
EMPTY_LABEL_RE = re.compile(r'\.accessibilityLabel\s*\(\s*(?:Text\s*\(\s*)?"\s*"\s*\)')
EMPTY_VALUE_RE = re.compile(r'\.accessibilityValue\s*\(\s*(?:Text\s*\(\s*)?"\s*"\s*\)')
HIDDEN_TRUE_RE = re.compile(r'\.accessibilityHidden\s*\(\s*true\s*\)')


def _src_in(window, lines=None):
    """The `.srcLine()` line of a chain, searched from its end so a child view's tag inside
    a closure is not taken for the construct's own."""
    for idx, l in reversed(window):
        if SRC_LINE_CALL_RE.search(l):
            return idx
    if window and not _file_tags_itself(lines):
        return window[0][0]
    return None


OWN_LABEL_RE = re.compile(r'\.accessibilityLabel\s*\(\s*(?:Text\s*\(\s*)?"([^"]*)"')


def _own_chain(window):
    """The lines of a modifier chain that are outside every closure body, string literals kept,
    so a Map's own label is not confused with its Marker("Store") or an annotation's label."""
    own, depth = [], 0
    for _, l in window:
        if depth == 0:
            own.append(l)
        depth += l.count("{") - l.count("}")
    return "\n".join(own)


def check_swiftui_batch4_rules(files):
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "import SwiftUI" not in text:
            continue
        lines = text.splitlines()
        seen = set()
        judged_adjustable = set()

        def add(check, severity, anchor, element, detail):
            key = (check, anchor)
            if key in seen:
                return
            seen.add(key)
            findings.append({"check": check, "severity": severity, "file": path,
                             "line": anchor + 1, "element": element, "detail": detail})

        for i, line in enumerate(lines):
            if line.strip().startswith("//"):
                continue

            # Map text alternative.
            if MAP_RE.match(line):
                window = modifier_chain_window(lines, i, max_lines=60)
                anchor = _src_in(window, lines)
                if anchor is None:
                    continue
                chain0 = modifiers_at_depth_zero(window)
                if HIDDEN_TRUE_RE.search(chain0):
                    continue  # hidden from VoiceOver — the hidden-content rules' finding
                own = _own_chain(window)
                if ".accessibilityLabel(" in chain0.replace(" ", "") and not EMPTY_LABEL_RE.search(own):
                    own_label = OWN_LABEL_RE.search(own)
                    add("SWIFTUI_MAP_LABELLED", "PASS", anchor, own_label.group(1) if own_label else "Map",
                        "map has an .accessibilityLabel describing what it shows")
                else:
                    add("SWIFTUI_MAP_NO_LABEL", "FAIL", anchor, "Map",
                        "map has no .accessibilityLabel (or an empty one), so VoiceOver users are not told what it shows")

            # Native slider: the system supplies its value unless the app blanks it.
            if SLIDER_RE.match(line):
                window = modifier_chain_window(lines, i, max_lines=40)
                anchor = _src_in(window, lines)
                if anchor is None or anchor in judged_adjustable:
                    continue
                chain0 = modifiers_at_depth_zero(window)
                if HIDDEN_TRUE_RE.search(chain0):
                    continue
                judged_adjustable.add(anchor)
                raw = "\n".join(l for _, l in window)
                name = source_label(raw) or "Slider"
                if EMPTY_VALUE_RE.search(raw):
                    add("SWIFTUI_ADJUSTABLE_NO_VALUE", "FAIL", anchor, name,
                        "slider's .accessibilityValue is set to an empty string, replacing the system value with silence")
                elif re.search(r'\.accessibilityValue\s*\(', raw):
                    add("SWIFTUI_ADJUSTABLE_VALUE", "PASS", anchor, name,
                        "slider exposes the value the app gives it with .accessibilityValue")
                else:
                    add("SWIFTUI_ADJUSTABLE_VALUE", "PASS", anchor, name,
                        "slider's current value is supplied by the system")

            # Custom adjustable view.
            if ADJUSTABLE_ACTION_RE.search(line):
                before = _chain_before(lines, i)
                window = modifier_chain_window(lines, i, max_lines=40)
                anchor = _src_in(window, lines)
                if anchor is None:
                    anchor = next((i - k for k in range(1, 13)
                                   if i - k >= 0 and SRC_LINE_CALL_RE.search(lines[i - k])
                                   and lines[i - k] in before), None)
                if anchor is None or anchor in judged_adjustable:
                    continue
                whole = before + "\n" + "\n".join(l for _, l in window)
                if HIDDEN_TRUE_RE.search(whole):
                    continue
                judged_adjustable.add(anchor)
                labels = re.findall(r'\.accessibilityLabel\s*\(\s*(?:Text\s*\(\s*)?"([^"]*)"', whole)
                name = labels[0] if labels else nearby_label(lines, i)
                if re.search(r'\.accessibilityValue\s*\(', whole) and not EMPTY_VALUE_RE.search(whole):
                    add("SWIFTUI_ADJUSTABLE_VALUE", "PASS", anchor, name,
                        "adjustable view exposes its current value with .accessibilityValue")
                else:
                    add("SWIFTUI_ADJUSTABLE_NO_VALUE", "FAIL", anchor, name,
                        "view has .accessibilityAdjustableAction but no .accessibilityValue, so VoiceOver offers swipe up/down and never says the current value")

        # Error message that suggests a fix.
        told = set()
        for i, window, message in swiftui_error_suggestions(lines, text, files):
            anchor = _first_src(window, lines)
            anchor = i if anchor is None else anchor
            if (anchor, message) not in told:
                told.add((anchor, message))
                findings.append({"check": "SWIFTUI_ERROR_SUGGESTION", "severity": "PASS", "file": path, "line": anchor + 1, "element": message,
                                 "detail": "error message is read by VoiceOver and tells the user how to fix the error"})
    return findings


def check_swiftui_focus_redirect(files):
    """SWIFTUI_FOCUS_ORDER_CHANGED (BB40053) for focus moved by code."""
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "import SwiftUI" not in text:
            continue
        lines = text.splitlines()
        seen = set()

        def add(check, severity, anchor, element, detail):
            key = (check, anchor)
            if key in seen:
                return
            seen.add(key)
            findings.append({"check": check, "severity": severity, "file": path,
                             "line": anchor + 1, "element": element, "detail": detail})

        # Focus moved by code: an `.onChange(of: <focus state>)` that assigns the same focus state
        # sends focus somewhere other than where the user took it, so the order the user gets is the
        # code's, not the layout's. One finding per focus state, on its first src-tagged control.
        focus_vars = re.findall(r'@(?:Accessibility)?FocusState\b[^\n]*?\bvar\s+(\w+)', text)
        for var in focus_vars:
            redirected = False
            for i, line in enumerate(lines):
                if re.search(r'\.onChange\s*\(\s*of\s*:\s*' + var + r'\b', line):
                    depth, body = 0, []
                    for later in lines[i:]:
                        body.append(later)
                        depth += later.count("{") - later.count("}")
                        if depth <= 0 and len(body) > 1:
                            break
                    if re.search(r'\b' + var + r'\s*=[^=]', "\n".join(body[1:])):
                        redirected = True
                    break
            if not redirected:
                continue
            for i, line in enumerate(lines):
                if re.search(r'\.(?:focused|accessibilityFocused)\s*\(\s*\$' + var + r'\b', line):
                    window = modifier_chain_window(lines, i, max_lines=20)
                    anchor = _first_src(window, lines)
                    if anchor is not None:
                        add("SWIFTUI_FOCUS_ORDER_CHANGED", "VALIDATE", anchor,
                            source_label("\n".join(l for _, l in window)) or var,
                            f"an .onChange of the focus state '{var}' moves focus to another control, so the focus order does not follow the layout")
                        break
    return findings

# MARK: - Batch 5: modal pass rules, loading-indicator pass, live region
#
#   SWIFTUI_MODAL_ACCESSIBLE     PASS  BB40116  an .isModal view with a dismiss button or escape action
#   SWIFTUI_MODAL_KEYBOARD       PASS  BB40245  an .isModal view holding a control a keyboard can reach
#   SWIFTUI_LOADING_CONTRAST_OK  PASS  BB40065  a ProgressView tint at 3:1 or better
#   SWIFTUI_LIVE_REGION_MISSING  FAIL  BB40103  a status Text with no .updatesFrequently trait
#   SWIFTUI_LIVE_REGION          PASS  BB40104  a status Text carrying .updatesFrequently
#
# The Fail sides of the first three are SWIFTUI_MODAL_NO_ESCAPE, SWIFTUI_MODAL_NO_CONTROLS and
# SWIFTUI_LOADING_CONTRAST above. A status Text is a short line of status wording — loading,
# saved, updated, failed, error, complete — that is not a heading, link or button, and not
# hidden from VoiceOver. A file that posts an announcement is left without a Fail: the message
# may be spoken by that post, which a source reader cannot match to one Text.

STATUS_WORDS_RE = re.compile(r'\b(?:loading|errors?|success|successful|successfully|saved|updated|failed|complete|completed)\b',
                             re.IGNORECASE)
MAX_STATUS_WORDS = 7
ANNOUNCE_POST_RE = re.compile(r'AccessibilityNotification\.Announcement\s*\(|UIAccessibility\.post\s*\(\s*notification\s*:\s*\.announcement')


def _is_status_text(text):
    words = text.split()
    return 0 < len(words) <= MAX_STATUS_WORDS and STATUS_WORDS_RE.search(text) is not None


def _status_wording_of(line, text):
    """The status wording a `Text(...)` line shows, or None. A variable counts only when it
    starts out holding status wording (`@State var status = "Saved"`)."""
    tm = TEXT_CALL_RE.match(line)
    if tm:
        return tm.group(1) if _is_status_text(tm.group(1)) else None
    vm = TEXT_VAR_RE.match(line)
    if vm:
        init = re.search(r'\bvar\s+' + re.escape(vm.group(1)) + r'\s*(?::\s*String)?\s*=\s*"([^"]*)"', text)
        if init and _is_status_text(init.group(1)):
            return init.group(1)
    return None


def check_swiftui_batch5_rules(files):
    findings = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "import SwiftUI" not in text:
            continue
        lines = text.splitlines()
        seen = set()
        announces = ANNOUNCE_POST_RE.search(text) is not None

        def add(check, severity, anchor, element, detail):
            key = (check, anchor)
            if key in seen:
                return
            seen.add(key)
            findings.append({"check": check, "severity": severity, "file": path,
                             "line": anchor + 1, "element": element, "detail": detail})

        # A loading indicator drawn clearly.
        for window, element, fg, surface in loading_indicators(lines):
            anchor = _first_src(window, lines)
            ratio = contrast_ratio_rgb(fg, surface)
            if anchor is not None and ratio >= 3.0:
                add("SWIFTUI_LOADING_CONTRAST_OK", "PASS", anchor, element,
                    f"loading indicator contrast ratio {ratio:.2f}:1 meets the 3:1 minimum")

        for i, line in enumerate(lines):
            if line.strip().startswith("//"):
                continue

            # A modal: the passing side of the escape and keyboard rules.
            if MODAL_CONTAINER_RE.match(line):
                window = modifier_chain_window(lines, i, max_lines=120)
                anchor = _first_src(window, lines)
                if anchor is not None and MODAL_TRAIT_RE.search(modifiers_at_depth_zero(window)):
                    body = "\n".join(l for _, l in window)
                    name = source_label(body)
                    if OPERABLE_RE.search(body):
                        add("SWIFTUI_MODAL_KEYBOARD", "PASS", anchor, name,
                            "dialog holds a control a keyboard or switch user can operate")
                    has_escape = re.search(r'\.accessibilityAction\s*\(\s*\.escape', body) is not None
                    has_dismiss = False
                    for idx, l in window:
                        if re.match(r'\s*Button\s*[\(\{]', l):
                            btn = "\n".join(x for _, x in modifier_chain_window(lines, idx, max_lines=12))
                            if DISMISS_WORDS_RE.search(btn):
                                has_dismiss = True
                    if has_escape or has_dismiss:
                        add("SWIFTUI_MODAL_ACCESSIBLE", "PASS", anchor, name,
                            "dialog has a dismiss button or an escape action, so a screen-reader user can leave it")


            # A status message and whether it is a live region.
            wording = _status_wording_of(line, text)
            if wording is not None:
                window = modifier_chain_window(lines, i, max_lines=20)
                anchor = _first_src(window, lines)
                if anchor is None:
                    continue
                chain = modifiers_at_depth_zero(window)
                if re.search(r'\.accessibilityHidden\s*\(\s*true\s*\)', chain):
                    continue
                if re.search(r'\.accessibilityAddTraits\s*\([^)]*\.(?:isHeader|isButton|isLink)', chain):
                    continue
                if re.search(r'\.accessibilityAddTraits\s*\([^)]*\.updatesFrequently', chain):
                    add("SWIFTUI_LIVE_REGION", "PASS", anchor, wording,
                        "status message carries .updatesFrequently, so VoiceOver announces it without focus")
                elif not announces:
                    add("SWIFTUI_LIVE_REGION_MISSING", "FAIL", anchor, wording,
                        "status message has no .updatesFrequently trait and nothing posts an announcement, so VoiceOver does not speak it unless focus moves to it")
    return findings




# MARK: - The control's own accessibility identifier

IDENTIFIER_LITERAL_RE = re.compile(r'^\s*\.accessibilityIdentifier\s*\(\s*"([^"\\]+)"\s*\)')
_file_lines_cache = {}


def own_identifier(file, line):
    """The `.accessibilityIdentifier("…")` literal on the control a finding is about, or None.

    A finding is anchored on the control's `.srcLine()` line or its head; the identifier sits
    in the same modifier chain, a few lines up or down. An app that sets its own identifier
    (UI tests do) replaces the `src:` tag on the running element, so this is how the
    frameworks still tell which element the finding describes. `src:` tags are skipped:
    those already name the line.
    """
    if file not in _file_lines_cache:
        try:
            _file_lines_cache[file] = Path(file).read_text(encoding="utf-8").splitlines()
        except OSError:
            _file_lines_cache[file] = []
    lines = _file_lines_cache[file]
    index = line - 1
    if not 0 <= index < len(lines):
        return None

    def chain(step):
        """Indexes of the modifier lines next to the anchor, walking by `step`."""
        i = index + step
        while 0 <= i < len(lines) and lines[i].lstrip().startswith("."):
            yield i
            i += step

    for i in [index, *chain(-1), *chain(1)]:
        match = IDENTIFIER_LITERAL_RE.match(lines[i])
        if match and not match.group(1).startswith("src:"):
            return match.group(1)
    return None


def main():
    args = sys.argv[1:]
    emit_json = "--json" in args
    global XCTEST_RULES
    XCTEST_RULES = "--xctest" in args
    paths = [a for a in args if a not in ("--json", "--xctest")]
    if not paths:
        print("Usage: source_role_linter.py [--json] <directory-or-file> [...]")
        sys.exit(1)

    files = find_swift_files(paths)
    state_defects = (
        check_possible_inverted_value(files)
        + check_stale_value_on_toggled_control(files)
        + check_state_not_updated_on_interaction(files)
        + check_state_without_value(files)
        + check_selection_state(files)
        + check_disabled_state(files)
        + check_busy_state(files)
        + check_text_validation_state(files)
        + check_uikit_state_without_value(files)
        + check_uikit_state_not_updated_on_interaction(files)
        + check_uikit_possible_inverted_value(files)
        + check_uikit_native_switch_state(files)
        + check_uikit_selection_state(files)
        + check_uikit_disabled_state_incorrect(files)
        + check_uikit_adjustable_state(files)
        + check_uikit_native_control_state(files)
        + check_uikit_native_toggle_button_state(files)
    )
    # Every correctly-wired control gets a manual-confirmation row, except where one of the
    # defect checks above already has something to say about that same element.
    state_verifies = resolve_state_verify_findings(
        state_defects,
        check_state_update_verify(files) + check_uikit_state_update_verify(files),
    )
    findings = (
        check_tap_without_role(files)
        + check_role_without_action(files)
        + check_drag_without_adjustable(files)
        + check_headerless_sections(files)
        + check_swiftui_text_resize(files)
        + check_swiftui_text_clipping(files)
        + check_swiftui_hidden_from_screen_reader(files)
        + check_focus_ring_contrast(files)
        + check_swiftui_inline_link_colour(files)
        + check_swiftui_new_rules(files)
        + check_swiftui_button_disabled_state(files)
        + check_uikit_button_disabled_state(files)
        + check_uikit_error_not_announced(files)
        + check_swiftui_batch2_rules(files)
        + check_swiftui_batch3_rules(files)
        + check_swiftui_batch4_rules(files)
        + check_swiftui_batch5_rules(files)
        + check_swiftui_focus_redirect(files)
        + check_swiftui_button_name_source(files)
        + check_swiftui_control_label_mismatch(files)
        + state_defects
        + state_verifies
    )
    findings.sort(key=lambda f: (str(f["file"]), f["line"]))

    if emit_json:
        # basename + line together are the same identity the runtime side's
        # own .srcLine() tag carries ("src:<basename>:<line>"), so a Swift
        # reader can match a finding to a live-scanned element with a plain
        # string comparison — no path normalization or fuzzy matching needed.
        # "file" is written relative to the folder that was scanned, never as an absolute
        # path: the JSON is committed to the app's repo, and an absolute path would change
        # it on every teammate's machine although no finding did.
        roots = [Path(p).resolve() for p in paths]
        roots = [r if r.is_dir() else r.parent for r in roots]

        def relative_file(file):
            resolved = Path(file).resolve()
            for root in roots:
                try:
                    return resolved.relative_to(root).as_posix()
                except ValueError:
                    continue
            return resolved.name

        serializable = [
            {
                **({"identifier": ident} if (ident := own_identifier(f["file"], f["line"])) else {}),
                "check": f["check"],
                "severity": f["severity"],
                "file": relative_file(f["file"]),
                "basename": Path(f["file"]).name,
                "line": f["line"],
                "element": f.get("element", ""),
                "hasRealAction": f.get("hasRealAction", False),
                "detail": f["detail"],
                **({"owner": f["owner"]} if "owner" in f else {}),
            }
            for f in findings
        ]
        print(json.dumps(serializable, indent=2))
        return

    if not findings:
        print("No issues found.")
        return

    for f in findings:
        print(f"[{f['severity']}] {f['check']}")
        print(f"  {f['file']}:{f['line']}")
        print(f"  {f['detail']}")
        print()
    print(f"Total: {len(findings)} finding(s)")


if __name__ == "__main__":
    main()
