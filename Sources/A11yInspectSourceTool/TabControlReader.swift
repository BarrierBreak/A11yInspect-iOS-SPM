//
//  TabControlReader.swift
//  A11yInspectSourceTool
//
//  Swift port of `TabControlReader` in Scripts/a11y_source_indexer.py. Keep the two in step.
//

import Foundation

/// The tab controls written in one file: each segmented Picker, TabView or custom strip, with
/// its items in order and the literals that may be its identifier. A control is recognized by
/// its items (`.tag(...)`, `.tabItem {...}`, `Tab(...)`, or an array of views), because an app
/// often builds it with a helper of its own, `segmented(...) { ... }`.
struct TabControlReader {

    struct Item {
        var line: Int
        var image: Bool
        var symbol: String
        var isText: Bool
        var title: String
        var unnamedSymbol: Bool
        var emptyLabel: Bool
    }

    struct Group {
        var line: Int
        var kind: String
        var repeats: Bool
        var ids: [String]
        var items: [Item]
    }

    private typealias Span = (start: Int, end: Int)

    // MARK: Patterns

    /// A modifier that cannot give an SF Symbol a name. Anything else, such as an app's own
    /// modifier, might, so an item using it is not called unnamed.
    private static let namelessModifiers =
        #"(?:\s*\.\s*(?:tag|resizable|scaledToFit|scaledToFill|font|bold|fontWeight|imageScale|"#
        + #"foregroundStyle|foregroundColor|tint|renderingMode|symbolRenderingMode|symbolVariant|"#
        + #"frame|padding|opacity|accessibilityHint|accessibilityValue|accessibilityIdentifier|"#
        + #"accessibilityHidden|badge)\s*(?:\((?:[^(){}]|\([^()]*\))*\))?)*"#
    private static let symbolImage = #"Image\s*\(\s*systemName\s*:[^(){}]*\)"#
    private static let unnamedSymbolRE = regex(
        #"^\s*(?:"# + symbolImage
            + #"|(?:Label|Tab)\s*\(\s*"\s*"\s*,\s*systemImage\s*:[^(){}]*\)"#
            + #"|Label\s*\{\s*Text\s*\(\s*"\s*"\s*\)\s*\}\s*icon\s*:\s*\{\s*"# + symbolImage + #"\s*\}"#
            + ")" + namelessModifiers + #"\s*\z"#)
    private static let drawsImageRE = regex(#"\bImage\s*\(|\b(?:systemImage|image|icon)\s*:"#)
    private static let closureHeaderRE = regex(
        #"^\s*(?:\[[^\]]*\]\s*)?(?:\([^()]*\)|[A-Za-z_][A-Za-z0-9_, ]*)\s+in\b"#)
    private static let memberRE = regex(
        #"^\s*(?:@[A-Za-z]+(?:\([^()]*\))?\s*|(?:public|internal|private|fileprivate|final|open|static|lazy|"#
            + #"override|mutating|nonisolated)\s+)*(?:var|let|func|init|struct|class|enum|extension|actor)\b"#)
    private static let viewCallRE = regex(#"^\s*(?:AnyView|Text|Image|Label|Button)\s*\("#)
    private static let tabCallRE = regex(#"^\s*Tab\s*[({]"#)
    private static let forEachRE = regex(#"^\s*ForEach\b"#)
    private static let conditionRE = regex(#"^\s*(?:if|else|switch|guard)\b"#)
    private static let symbolNameRE = regex(#"\bsystem(?:Name|Image)\s*:\s*""#)
    private static let textRE = regex(#"^\s*Text\s*\(\s*"#)
    private static let modifierNameRE = regex(#"\.\s*([A-Za-z_][A-Za-z0-9_]*)"#)
    /// What a `Tab(...)` can be followed by without being given a name.
    private static let namelessTabModifiers: Set<String> = [
        "tag", "badge", "hidden", "disabled", "customizationID", "customizationBehavior", "defaultVisibility", "tabPlacement",
        "accessibilityIdentifier", "accessibilityHint", "accessibilityValue",
    ]
    private static let representableRE = regex(
        #"\b(?:struct|class)\s+([A-Za-z_][A-Za-z0-9_]*)[^{}:]*:[^{}]*\bUIView(?:Controller)?Representable\b"#)
    private static let wrapperRE = regex(#"^\s*(?:ForEach|if|else|switch|Group|Section)\b"#)
    private static let emptyLabelRE = regex(#"^\s*(?:"\s*"|Text\s*\(\s*"\s*"\s*\))\s*\z"#)
    private static let labelModifierRE = regex(#"\.\s*accessibilityLabel\s*\("#)
    private static let tagRE = regex(#"\.\s*tag\s*\("#)
    private static let tabItemRE = regex(#"\.\s*tabItem\s*\{"#)
    private static let labelBlockRE = regex(#"\blabel\s*:\s*\{"#)
    private static let accessibilityLabelRE = regex(#"\.\s*accessibilityLabel\b"#)

    private static func regex(_ pattern: String) -> NSRegularExpression {
        try! NSRegularExpression(pattern: pattern)
    }

    /// The end of the first match, counted in scalars, as every position here is.
    private static func matchEnd(_ re: NSRegularExpression, _ text: String) -> Int? {
        let ns = text as NSString
        guard let match = re.firstMatch(in: text, range: NSRange(location: 0, length: ns.length)) else { return nil }
        return ns.substring(to: match.range.location + match.range.length).unicodeScalars.count
    }

    private static func firstGroups(_ re: NSRegularExpression, _ text: String) -> [String] {
        let ns = text as NSString
        return re.matches(in: text, range: NSRange(location: 0, length: ns.length)).map { ns.substring(with: $0.range(at: 1)) }
    }

    /// The app's types in a file that wrap a UIKit view for SwiftUI.
    static func representableTypes(in text: String) -> [String] {
        text.contains("Representable") ? firstGroups(representableRE, text) : []
    }

    private static func matches(_ re: NSRegularExpression, _ text: String) -> Bool { matchEnd(re, text) != nil }

    // MARK: Reading the text

    /// The file with comments blanked and every character of a string but its quotes and
    /// spaces replaced by "x", so brackets match and a blank title still looks blank.
    private var text: [Unicode.Scalar] = []
    private var lineOf: [Int] = []
    /// Each literal with the position of its closing quote.
    private var literals: [(position: Int, text: String)] = []
    /// The same by the position of the opening quote.
    private var literalAt: [Int: String] = [:]
    private var opening: [Int: Int] = [:]
    /// The app's types that wrap a UIKit view, whose items are not written where they are used.
    private let representables: Set<String>
    private final class Cache { var parts: [Int: [Span]] = [:] }
    private let cache = Cache()
    private var closing: [Int: Int] = [:]
    private var parent: [Int: Int] = [:]

    init(lines: [String], representables: Set<String> = []) {
        self.representables = representables
        mask(lines)
        matchBrackets()
    }

    private mutating func mask(_ lines: [String]) {
        var inBlockComment = false
        var inMultiline = false
        for (offset, line) in lines.enumerated() {
            let raw = Array(line.unicodeScalars)
            let start = text.count
            var inString = false
            var escaped = false
            var opened = 0
            var literal = String.UnicodeScalarView()
            let triples = line.components(separatedBy: "\"\"\"").count - 1
            var i = 0
            scan: while i < raw.count {
                let ch = raw[i]
                let next: Unicode.Scalar? = i + 1 < raw.count ? raw[i + 1] : nil
                var out = ch
                if inMultiline || triples > 0 {
                    out = " "
                } else if inBlockComment {
                    out = " "
                    if ch == "*", next == "/" {
                        inBlockComment = false
                        text.append(" ")
                        i += 1
                    }
                } else if inString {
                    if escaped {
                        escaped = false
                        literal.append(ch)
                        out = "x"
                    } else if ch == "\"" {
                        inString = false
                        if !literal.isEmpty, !literal.contains("\\") {
                            literals.append((text.count, String(literal)))
                            literalAt[opened] = String(literal)
                        }
                    } else {
                        escaped = ch == "\\"
                        literal.append(ch)
                        out = ch == " " ? " " : "x"
                    }
                } else if ch == "\"" {
                    inString = true
                    opened = text.count
                    literal = String.UnicodeScalarView()
                } else if ch == "/", next == "/" {
                    break scan
                } else if ch == "/", next == "*" {
                    inBlockComment = true
                    out = " "
                }
                text.append(out)
                i += 1
            }
            if triples % 2 == 1 { inMultiline.toggle() }
            text.append("\n")
            lineOf.append(contentsOf: repeatElement(offset + 1, count: text.count - start))
        }
    }

    private mutating func matchBrackets() {
        let pairs: [Unicode.Scalar: Unicode.Scalar] = ["(": ")", "[": "]", "{": "}"]
        var stack: [Int] = []
        for (i, ch) in text.enumerated() {
            if pairs[ch] != nil {
                parent[i] = stack.last ?? -1
                stack.append(i)
            } else if ch == ")" || ch == "]" || ch == "}" {
                if let last = stack.last, pairs[text[last]] == ch {
                    closing[last] = i
                    opening[i] = last
                    stack.removeLast()
                }
            }
        }
    }

    private func slice(_ start: Int, _ end: Int) -> String {
        guard start < end else { return "" }
        var view = String.UnicodeScalarView()
        view.append(contentsOf: text[start..<min(end, text.count)])
        return String(view)
    }

    /// The text with everything inside brackets blanked; the brackets stay.
    private func outer(_ start: Int, _ end: Int) -> String {
        var out = String.UnicodeScalarView()
        var i = start
        while i < end {
            out.append(text[i])
            if let close = closing[i], close < end {
                out.append(contentsOf: repeatElement(" ", count: close - i - 1))
                i = close
                out.append(text[i])
            }
            i += 1
        }
        return String(out)
    }

    private static func isBlank(_ ch: Unicode.Scalar) -> Bool { ch == " " || ch == "\t" || ch == "\r" || ch == "\n" }

    private func trimmed(_ start: Int, _ end: Int) -> Span {
        var start = start, end = end
        while start < end, Self.isBlank(text[start]) { start += 1 }
        while end > start, Self.isBlank(text[end - 1]) { end -= 1 }
        return (start, end)
    }

    /// The statements of a block, or the elements of an array, as trimmed spans.
    private func parts(_ open: Int, _ separators: Set<Unicode.Scalar>) -> [Span] {
        if let known = cache.parts[open] { return known }
        let parts = split(open, separators)
        cache.parts[open] = parts
        return parts
    }

    private func split(_ open: Int, _ separators: Set<Unicode.Scalar>) -> [Span] {
        let end = closing[open]!
        var start = open + 1
        if text[open] == "{" {
            let firstLine = slice(start, end).components(separatedBy: "\n")[0]
            if let header = Self.matchEnd(Self.closureHeaderRE, firstLine) { start += header }
        }
        var spans: [Span] = []
        var i = start
        while i < end {
            let ch = text[i]
            if separators.contains(ch), !(ch == "\n" && continues(start, i, end)) {
                spans.append(trimmed(start, i))
                start = i + 1
            }
            i = (closing[i] ?? i) + 1
        }
        spans.append(trimmed(start, end))
        return spans.filter { $0.start < $0.end }
    }

    /// Whether a statement goes on after this line: a modifier follows, or it is unfinished.
    private func continues(_ start: Int, _ newline: Int, _ end: Int) -> Bool {
        var after = newline + 1
        while after < end, Self.isBlank(text[after]) { after += 1 }
        if after < end, text[after] == "." { return true }
        var before = newline - 1
        while before >= start, text[before] != "\n", Self.isBlank(text[before]) { before -= 1 }
        return before >= start && "=,?:&|+".unicodeScalars.contains(text[before])
    }

    /// The block around a bracket, and the statement of that block holding it.
    private func enclosingStatement(_ open: Int) -> (block: Int, statement: Span)? {
        var block = parent[open] ?? -1
        while block != -1, text[block] != "{" { block = parent[block] ?? -1 }
        guard block != -1, closing[block] != nil,
              let span = parts(block, ["\n", ";"]).first(where: { $0.start <= open && open < $0.end }) else { return nil }
        return (block, span)
    }

    // MARK: Items and controls

    /// One tagged item of a block, or nil.
    private func item(_ span: Span) -> (kind: String, item: Item)? {
        let outer = outer(span.start, span.end)
        var line = lineOf[span.start]
        var labelStart = span.start
        let kind: String
        var label: String
        var view: Span? = span  // the one view the item shows, when it is one
        let tabItem = Self.matchEnd(Self.tabItemRE, outer)
        if let tabItem {
            kind = "tab"
            let brace = span.start + tabItem - 1
            line = lineOf[brace]
            labelStart = brace + 1
            label = slice(brace + 1, closing[brace] ?? span.end)
            view = onlyPart(brace)
        } else if Self.matches(Self.tabCallRE, outer) {
            kind = "tab"
            label = slice(span.start, span.end)
            view = nil
            if let labelBlock = Self.matchEnd(Self.labelBlockRE, outer) {
                let brace = span.start + labelBlock - 1
                labelStart = brace + 1
                label = slice(brace + 1, closing[brace] ?? span.end)
                view = onlyPart(brace)
            } else if let paren = (span.start..<span.end).first(where: { text[$0] == "(" || text[$0] == "{" }), text[paren] == "(" {
                label = slice(span.start, (closing[paren] ?? span.end) + 1)
            }
        } else if Self.matches(Self.tagRE, outer) {
            kind = "picker"
            label = slice(span.start, span.end)
        } else {
            return nil
        }
        var namedOutside = false
        if tabItem != nil {
            namedOutside = Self.matches(Self.accessibilityLabelRE, outer)
        } else if kind == "tab" {
            namedOutside = !Self.namelessTabModifiers.isSuperset(of: Self.firstGroups(Self.modifierNameRE, outer))
        }
        let symbols = Self.symbolNameRE.numberOfMatches(in: label, range: NSRange(location: 0, length: (label as NSString).length))
        let symbol = symbols == 1 ? Self.matchEnd(Self.symbolNameRE, label).flatMap { literalAt[labelStart + $0 - 1] } : nil
        let text = Self.matchEnd(Self.textRE, label)
        return (kind, Item(line: line, image: Self.matches(Self.drawsImageRE, label), symbol: symbol ?? "",
                           isText: text != nil, title: text.flatMap { literalAt[labelStart + $0] } ?? "",
                           unnamedSymbol: !namedOutside && Self.matches(Self.unnamedSymbolRE, label),
                           emptyLabel: !namedOutside && view.map(hasEmptyLabel) == true))
    }

    private func onlyPart(_ open: Int) -> Span? {
        guard closing[open] != nil else { return nil }
        let parts = parts(open, ["\n", ";"])
        return parts.count == 1 ? parts[0] : nil
    }

    /// Whether a view's one `.accessibilityLabel` is an empty text, which wipes its name out.
    private func hasEmptyLabel(_ span: Span) -> Bool {
        let outer = outer(span.start, span.end)
        let count = Self.labelModifierRE.numberOfMatches(in: outer, range: NSRange(location: 0, length: (outer as NSString).length))
        guard count == 1, let end = Self.matchEnd(Self.labelModifierRE, outer) else { return false }
        let paren = span.start + end - 1
        return Self.matches(Self.emptyLabelRE, slice(paren + 1, closing[paren] ?? span.end))
    }

    /// The name of what a trailing closure is given to: "Picker" for `Picker(...) {`.
    private func called(_ open: Int) -> String {
        var i = open - 1
        while i >= 0, Self.isBlank(text[i]) { i -= 1 }
        if i >= 0, text[i] == ")" { i = (opening[i] ?? 0) - 1 }
        let end = i + 1
        while i >= 0, text[i] == "_" || text[i].isASCII && text[i].properties.isAlphabetic || ("0"..."9").contains(text[i]) { i -= 1 }
        return slice(i + 1, end)
    }

    /// The start of a statement, enough to tell what it is.
    private func openingText(_ span: Span) -> String { slice(span.start, min(span.end, span.start + 200)) }

    private func showsPagesOrRows(_ open: Int) -> Bool {
        var open = open
        while true {
            if ["TabView", "List", "Table"].contains(called(open)) { return true }
            guard let (block, statement) = enclosingStatement(open), Self.matches(Self.wrapperRE, openingText(statement)) else { return false }
            open = block
        }
    }

    /// Whether a block's items are all the control's: a ForEach or a Group around them has to be
    /// alone in the block it is in, and a condition shows some of them only.
    private func isWholeList(_ open: Int) -> Bool {
        var inner = open
        while let (block, statement) = enclosingStatement(inner) {
            let opening = openingText(statement)
            if !Self.matches(Self.wrapperRE, opening) { return true }
            if Self.matches(Self.conditionRE, opening) || parts(block, ["\n", ";"]).count != 1 { return false }
            inner = block
        }
        return true
    }

    private func isOuterArray(_ open: Int) -> Bool {
        var around = parent[open] ?? -1
        while around != -1, text[around] == "(" { around = parent[around] ?? -1 }
        return around != -1 && text[around] == "{"
    }

    /// The opening parentheses of the calls that make one of the app's UIKit wrappers.
    private func representableCalls() -> [Int] {
        guard !representables.isEmpty else { return [] }
        return closing.keys.filter { open in
            guard text[open] == "(" else { return false }
            let name = called(open)
            return representables.contains(name)
        }
    }

    func groups() -> [Group] {
        var found: [Int: (kind: String, items: [Item])] = [:]
        for open in closing.keys.sorted() {
            if text[open] == "{" {
                let parts = parts(open, ["\n", ";"])
                let items = parts.compactMap(item)
                guard !items.isEmpty, Set(items.map(\.kind)).count == 1 else { continue }
                let kind = items[0].kind
                // The pages of a TabView and the rows of a List have tags too.
                if kind == "picker", showsPagesOrRows(open) { continue }
                found[open] = (kind, items.count == parts.count && isWholeList(open) ? items.map(\.item) : [])
            } else if text[open] == "[", isOuterArray(open) {
                let parts = parts(open, [","])
                guard parts.count > 1, parts.allSatisfy({ Self.matches(Self.viewCallRE, openingText($0)) }) else { continue }
                found[open] = ("list", parts.map {
                    Item(line: lineOf[$0.start], image: Self.matches(Self.drawsImageRE, slice($0.start, $0.end)), symbol: "",
                         isText: false, title: "", unnamedSymbol: false, emptyLabel: false)
                })
            }
        }
        // A Picker whose items have no tag, which a ForEach's don't need: only that it is there.
        let known = Set(found.keys)
        for (open, close) in closing where text[open] == "{" && !known.contains(open) && called(open) == "Picker" {
            if !known.contains(where: { open < $0 && $0 < close }) { found[open] = ("picker", []) }
        }
        for open in representableCalls() { found[open] = ("uikit", []) }

        var groups: [Group] = []
        for open in found.keys.sorted() {
            let (kind, items) = found[open]!
            guard let (block, statement) = enclosingStatement(open) else { continue }
            let opening = openingText(statement)
            // Part of the control around it, whose own entry says it is not a plain list.
            if found[block] != nil, Self.matches(Self.wrapperRE, opening) { continue }
            let ids = identifiers(open, isControl: { found[$0] != nil })
            if kind == "list" || kind == "uikit", ids.isEmpty { continue }
            groups.append(Group(line: lineOf[open], kind: kind,
                                repeats: (kind == "picker" || kind == "tab") && Self.matches(Self.forEachRE, opening),
                                ids: ids, items: items))
        }
        return groups
    }

    /// The literals written around a control, outside any block or array, up to its member.
    private func identifiers(_ open: Int, isControl: (Int) -> Bool) -> [String] {
        var ids: [String] = []
        var inner = open
        while let (block, statement) = enclosingStatement(inner) {
            var hidden: [Span] = []
            var i = statement.start
            while i < statement.end {
                if i == inner && text[i] != "(" || text[i] == "{" || text[i] == "[" {
                    let close = closing[i] ?? i
                    hidden.append((i, close))
                    i = close
                }
                i += 1
            }
            // They are in order: skip to the statement's first.
            var low = 0, high = literals.count
            while low < high {
                let middle = (low + high) / 2
                if literals[middle].position < statement.start { low = middle + 1 } else { high = middle }
            }
            for literal in literals[low...].prefix(while: { $0.position < statement.end })
            where !ids.contains(literal.text)
                && !hidden.contains(where: { $0.start < literal.position && literal.position < $0.end }) {
                ids.append(literal.text)
            }
            if Self.matches(Self.memberRE, openingText(statement)) || isControl(block) { return ids }
            inner = block
        }
        return ids
    }
}
