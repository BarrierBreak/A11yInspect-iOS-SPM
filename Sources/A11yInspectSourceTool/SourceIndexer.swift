//
//  SourceIndexer.swift
//  A11yInspectSourceTool
//
//  Swift port of Scripts/a11y_source_indexer.py. It builds a11y_source_index.json: for each
//  type in the app's sources, every UI element declared in it, with its line, its kind and
//  any literal name written next to it. The framework (A11ySourceIndex.swift) loads that file
//  at scan time and matches each live element back to its declaration, so a finding carries
//  "<file>:<line>" without the app calling `.srcLine()` on its controls.
//
//  It runs inside the A11yInspectSourceIndex build-tool plugin, so a client app gets line
//  numbers by enabling the plugin once. No Run Script phase, no python3, no change to script
//  sandboxing.
//
//  Keep this in step with the Python script: the rules, the regular expressions and the
//  output are meant to be identical, byte for byte. To compare the two on a folder:
//    A11yInspectSourceTool index <folder>  vs  python3 Scripts/a11y_source_indexer.py <folder>
//

import Foundation

enum SourceIndexer {

    static let indexVersion = 1

    /// Element constructors worth indexing, UIKit and SwiftUI both. The value is the "kind"
    /// recorded in the index; the framework normalises it against the live element's class.
    static let elementTypes: Set<String> = [
        // UIKit controls
        "UIButton", "UISwitch", "UISlider", "UIStepper", "UISegmentedControl",
        "UITextField", "UITextView", "UISearchBar", "UIDatePicker", "UIColorWell",
        "UIPickerView", "UIPageControl", "UIProgressView", "UIActivityIndicatorView",
        "UILabel", "UIImageView", "UITableView", "UICollectionView", "UIScrollView",
        "UIBarButtonItem", "UIStackView",
        // SwiftUI controls
        "Button", "Toggle", "Slider", "Stepper", "Picker", "DatePicker", "ColorPicker",
        "TextField", "SecureField", "TextEditor", "Link", "NavigationLink", "Menu",
        "ShareLink", "ProgressView", "Text", "Image", "Label",
    ]

    /// A custom control is anything whose name ends in one of these: an app's own
    /// `FailDisclosureRow(...)`, `PrimaryButton(...)`. "View" is left out on purpose: every
    /// container ends in it, and a container would take the ordinal of a real control.
    static let customSuffixes = [
        "Row", "Control", "Button", "Field", "Toggle", "Picker", "Card", "Cell", "Chip",
        "Bar", "Item", "Well", "Switch", "Slider", "Stepper", "Indicator", "Label",
        "Link", "Box", "Tile", "Badge", "Panel",
    ]

    /// Types a suffix rule would sweep in that are not views.
    static let nonViewTypes: Set<String> = [
        "UIImage", "UIColor", "UIFont", "UIAction", "UIMenu", "UIBarButtonItemGroup",
        "NSAttributedString", "NSMutableAttributedString", "UIImageSymbolConfiguration",
        "UIButtonConfiguration", "UIListContentConfiguration", "UIBackgroundConfiguration",
    ]

    // The same patterns as the Python script. `match` there is anchored at the start of the
    // line, which is what `.anchored` does here.
    private static let constructorRE = regex(#"\b([A-Z][A-Za-z0-9_]*)\s*\("#)
    private static let typeDeclRE = regex(
        #"^\s*(?:public\s+|internal\s+|private\s+|fileprivate\s+|final\s+|open\s+)*"#
            + #"(class|struct|extension|enum)\s+([A-Za-z_][A-Za-z0-9_]*)"#)
    private static let stringRE = regex(#""((?:[^"\\]|\\.)*)""#)
    private static let propertyDeclRE = regex(
        #"^\s*(?:@\w+\s+)*(?:public\s+|internal\s+|private\s+|fileprivate\s+|final\s+|static\s+|lazy\s+|weak\s+)*"#
            + #"(?:let|var)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?::[^=]+)?=\s*"#)
    private static let namedAssignmentRE = regex(
        #"\b([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*"#
            + #"(?:setTitle|accessibilityLabel|text|title|placeholder|setImage)"#
            + #"\s*(?:\(\s*|=\s*)"#
            + #""((?:[^"\\]|\\.)*)""#)
    private static let labelHintRE = regex(
        #"(?:accessibilityLabel\s*[=:]\s*|\.accessibilityLabel\(\s*|"#
            + #"setTitle\(\s*|title\s*:\s*|text\s*:\s*|placeholder\s*:\s*|"#
            + #"\.setTitle\(\s*)["']"#)

    private static func regex(_ pattern: String) -> NSRegularExpression {
        // The patterns are fixed, so a failure here is a programming error.
        try! NSRegularExpression(pattern: pattern)
    }

    // MARK: - Model

    struct Element {
        var line: Int
        var kind: String
        var label: String
        var property: String?
        var ordinal: Int = 0
    }

    /// A string literal written inside a type, and its line. Not a declaration: the framework
    /// uses these only to print a line for a finding the declarations cannot place, such as a
    /// label built by a helper (`makeLabel("Welcome")`) or named by a modifier
    /// (`.accessibilityLabel("Rating")`).
    struct Name {
        var line: Int
        var text: String
    }

    struct TypeEntry {
        var type: String
        var file: String
        /// Line the type is declared on: where a finding about the whole screen points.
        var line: Int
        var elements: [Element]
        var names: [Name] = []
        /// The type's tab controls, for the framework to match a segment or tab with where it is written.
        var tabControls: [TabControlReader.Group] = []
    }

    // MARK: - Line helpers

    /// Removes a trailing `//` comment, without cutting one inside a string literal.
    static func stripComments(_ line: String) -> String {
        var out = String.UnicodeScalarView()
        var inString = false
        var escaped = false
        let scalars = Array(line.unicodeScalars)
        var i = 0
        while i < scalars.count {
            let ch = scalars[i]
            if escaped {
                escaped = false
            } else if ch == "\\" {
                escaped = true
            } else if ch == "\"" {
                inString.toggle()
            } else if !inString, ch == "/", i + 1 < scalars.count, scalars[i + 1] == "/" {
                break
            }
            out.append(ch)
            i += 1
        }
        return String(out)
    }

    /// Net brace depth change on this line, ignoring braces inside string literals.
    static func braceDelta(_ line: String) -> Int {
        var depth = 0
        var inString = false
        var escaped = false
        for ch in line.unicodeScalars {
            if escaped {
                escaped = false
            } else if ch == "\\" {
                escaped = true
            } else if ch == "\"" {
                inString.toggle()
            } else if !inString {
                if ch == "{" { depth += 1 } else if ch == "}" { depth -= 1 }
            }
        }
        return depth
    }

    private static func firstMatch(_ re: NSRegularExpression, in line: NSString, from location: Int = 0,
                                   anchored: Bool = false) -> NSTextCheckingResult? {
        guard location <= line.length else { return nil }
        return re.firstMatch(in: line as String, options: anchored ? [.anchored] : [],
                             range: NSRange(location: location, length: line.length - location))
    }

    private static func group(_ match: NSTextCheckingResult, _ index: Int, in line: NSString) -> String {
        let range = match.range(at: index)
        return range.location == NSNotFound ? "" : line.substring(with: range)
    }

    /// The name a person would see on this control, read from the source: the declaration
    /// line first, then up to three lines after it. Only the first literal is taken.
    static func literalLabel(_ lines: [String], _ index: Int) -> String {
        for offset in 0..<4 {
            let i = index + offset
            if i >= lines.count { break }
            let line = stripComments(lines[i]) as NSString
            // A hinted label (setTitle:, accessibilityLabel =, title:) wins over a bare
            // first argument, even further down.
            if let hint = firstMatch(labelHintRE, in: line) {
                let hintEnd = hint.range.location + hint.range.length
                if let match = firstMatch(stringRE, in: line, from: hintEnd - 1) {
                    return group(match, 1, in: line)
                }
            }
            if offset == 0, let match = firstMatch(stringRE, in: line) {
                // `Button("Save")`, `Text("Total")`: the constructor's first argument.
                return group(match, 1, in: line)
            }
            // Stop at the next statement, so a following control's title is not taken.
            if offset > 0, firstMatch(constructorRE, in: line) != nil { break }
        }
        return ""
    }

    /// The plain string literals on one line, each once. A literal with a backslash (an
    /// escape or `\(interpolation)`) can never equal a name read at runtime, so it is left
    /// out, and so is every line of a `"""` block, which the quote pattern cannot read.
    static func literalNames(_ line: String, _ number: Int) -> [Name] {
        if line.contains("\"\"\"") { return [] }
        let nsLine = line as NSString
        var seen = Set<String>()
        var names: [Name] = []
        for match in stringRE.matches(in: line, range: NSRange(location: 0, length: nsLine.length)) {
            let text = group(match, 1, in: nsLine)
            if text.isEmpty || text.contains("\\") || seen.contains(text) { continue }
            seen.insert(text)
            names.append(Name(line: number, text: text))
        }
        return names
    }

    static func isIndexable(_ typeName: String) -> Bool {
        if nonViewTypes.contains(typeName) { return false }
        if elementTypes.contains(typeName) { return true }
        return customSuffixes.contains { typeName.hasSuffix($0) }
    }

    // MARK: - Indexing

    /// Every type declared in one file, with the elements declared inside each.
    static func indexFile(at url: URL, representables: Set<String> = []) -> [TypeEntry] {
        guard let data = try? Data(contentsOf: url),
              let text = String(data: data, encoding: .utf8) else {
            return []
        }
        // Python reads in text mode, which turns "\r\n" and "\r" into "\n".
        let normalized = text.replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
        let lines = normalized.components(separatedBy: "\n")
        let basename = url.lastPathComponent

        var order: [String] = []
        var results: [String: TypeEntry] = [:]
        // (type name, brace depth at its declaration), so a nested helper type's elements
        // go to the helper, not to the screen around it.
        var typeStack: [(name: String, depth: Int)] = []
        var depth = 0
        // First declaration line of each type in this file, and the literals written in it.
        var declLines: [String: Int] = [:]
        var namesByType: [String: [Name]] = [:]
        var typeOfLine: [Int: String] = [:]

        for (offset, raw) in lines.enumerated() {
            let number = offset + 1
            let line = stripComments(raw)
            let nsLine = line as NSString

            // Close any type whose body has ended before reading this line's elements.
            while let last = typeStack.last, depth <= last.depth { typeStack.removeLast() }

            if let decl = firstMatch(typeDeclRE, in: nsLine, anchored: true) {
                let name = group(decl, 2, in: nsLine)
                typeStack.append((name, depth))
                if declLines[name] == nil { declLines[name] = number }
                depth += braceDelta(line)
                continue
            }

            if let current = typeStack.last?.name {
                typeOfLine[number] = current
                namesByType[current, default: []].append(contentsOf: literalNames(line, number))
                let propertyName = firstMatch(propertyDeclRE, in: nsLine, anchored: true)
                    .map { group($0, 1, in: nsLine) }
                var seenOnLine = Set<String>()
                let matches = constructorRE.matches(in: line, range: NSRange(location: 0, length: nsLine.length))
                for match in matches {
                    let name = group(match, 1, in: nsLine)
                    if seenOnLine.contains(name) || !isIndexable(name) { continue }
                    seenOnLine.insert(name)
                    if results[current] == nil {
                        results[current] = TypeEntry(type: current, file: basename,
                                                     line: declLines[current] ?? 0, elements: [])
                        order.append(current)
                    }
                    results[current]!.elements.append(Element(
                        line: number,
                        kind: name,
                        label: literalLabel(lines, number - 1),
                        // Only the FIRST constructor on the line owns the property: in
                        // `let row = Row(icon: UIImageView())` the image view is an argument.
                        property: seenOnLine.count == 1 ? propertyName : nil))
                }
            }

            depth += braceDelta(line)
        }

        // A control built bare and titled later (the norm in UIKit) gets its name from
        // wherever the code sets it, through the property it is stored in. First one wins.
        var namesByProperty: [String: String] = [:]
        for raw in lines {
            let line = stripComments(raw) as NSString
            for match in namedAssignmentRE.matches(in: line as String, range: NSRange(location: 0, length: line.length)) {
                let prop = group(match, 1, in: line)
                let value = group(match, 2, in: line)
                if !value.isEmpty, namesByProperty[prop] == nil { namesByProperty[prop] = value }
            }
        }

        for group in TabControlReader(lines: lines, representables: representables).groups() {
            if let type = typeOfLine[group.line] { results[type]?.tabControls.append(group) }
        }

        var entries: [TypeEntry] = []
        for name in order {
            var entry = results[name]!
            var counters: [String: Int] = [:]
            for i in entry.elements.indices {
                if entry.elements[i].label.isEmpty, let prop = entry.elements[i].property {
                    entry.elements[i].label = namesByProperty[prop] ?? ""
                }
                // Position among same-kind declarations in the type: the fallback identity
                // when a control has no literal name.
                let kind = entry.elements[i].kind
                entry.elements[i].ordinal = counters[kind, default: 0]
                counters[kind] = entry.elements[i].ordinal + 1
            }
            entry.names = namesByType[name] ?? []
            entries.append(entry)
        }
        return entries
    }

    /// Indexes the files in the order given, merging a type declared across several files
    /// (a class plus its extensions) into one entry, and returns the JSON document.
    static func index(files: [URL]) -> String {
        var order: [String] = []
        var merged: [String: TypeEntry] = [:]
        // Tab controls of a private type another file has one of the same name: only their file counts.
        var others: [TypeEntry] = []
        let representables = Set(files.flatMap { file in
            (try? String(contentsOf: file, encoding: .utf8)).map(TabControlReader.representableTypes) ?? []
        })
        for file in files {
            for entry in indexFile(at: file, representables: representables) {
                if merged[entry.type] == nil {
                    merged[entry.type] = entry
                    order.append(entry.type)
                } else {
                    merged[entry.type]!.elements.append(contentsOf: entry.elements)
                    // Names print with the entry's file, so only the same file's can join.
                    if merged[entry.type]!.file == entry.file {
                        merged[entry.type]!.names.append(contentsOf: entry.names)
                        merged[entry.type]!.tabControls.append(contentsOf: entry.tabControls)
                    } else if !entry.tabControls.isEmpty {
                        others.append(entry)
                    }
                }
            }
        }
        var types = order.map { merged[$0]! }.sorted {
            $0.type.unicodeScalars.lexicographicallyPrecedes($1.type.unicodeScalars)
        }
        for entry in others {
            guard let host = types.firstIndex(where: { $0.file == entry.file }) else { continue }
            types[host].tabControls.append(contentsOf: entry.tabControls)
        }
        return render(types)
    }

    // MARK: - Files

    /// Swift files under the given paths, in the order Python's os.walk gives them with
    /// sorted directories: a folder's own files first (sorted), then each subfolder.
    static func collectSwiftFiles(_ paths: [String]) -> [URL] {
        let skipped: Set<String> = [".build", "build", "DerivedData", "Pods", "Carthage", ".git"]
        let skippedSuffixes = [".xcframework", ".framework", ".xcodeproj", ".xcworkspace"]
        let fm = FileManager.default
        var found: [URL] = []

        func walk(_ dir: URL) {
            guard let names = try? fm.contentsOfDirectory(atPath: dir.path) else { return }
            var files: [String] = []
            var dirs: [String] = []
            for name in names {
                var isDir: ObjCBool = false
                fm.fileExists(atPath: dir.appendingPathComponent(name).path, isDirectory: &isDir)
                if isDir.boolValue { dirs.append(name) } else { files.append(name) }
            }
            for name in files.sorted(by: scalarOrder) where name.hasSuffix(".swift") {
                found.append(dir.appendingPathComponent(name))
            }
            for name in dirs.sorted(by: scalarOrder)
            where !skipped.contains(name) && !skippedSuffixes.contains(where: { name.hasSuffix($0) }) {
                walk(dir.appendingPathComponent(name))
            }
        }

        for path in paths {
            var isDir: ObjCBool = false
            guard fm.fileExists(atPath: path, isDirectory: &isDir) else { continue }
            if isDir.boolValue {
                walk(URL(fileURLWithPath: path, isDirectory: true))
            } else if path.hasSuffix(".swift") {
                found.append(URL(fileURLWithPath: path))
            }
        }
        return found
    }

    /// Puts a flat list of files (what a build system hands the plugin) in the same order
    /// `collectSwiftFiles` would walk them, so both routes write the same index.
    static func walkOrder(_ files: [URL]) -> [URL] {
        func key(_ url: URL) -> [(Int, String)] {
            let parts = url.standardizedFileURL.pathComponents
            return parts.enumerated().map { ($0.offset == parts.count - 1 ? 0 : 1, $0.element) }
        }
        return files.sorted { a, b in
            let ka = key(a), kb = key(b)
            for (x, y) in zip(ka, kb) where x != y {
                if x.0 != y.0 { return x.0 < y.0 }
                return scalarOrder(x.1, y.1)
            }
            return ka.count < kb.count
        }
    }

    static func scalarOrder(_ a: String, _ b: String) -> Bool {
        a.unicodeScalars.lexicographicallyPrecedes(b.unicodeScalars)
    }

    // MARK: - Output

    /// The JSON exactly as Python's `json.dumps(output, indent=2)` writes it: same key
    /// order, same indentation, non-ASCII escaped as \uXXXX.
    static func render(_ types: [TypeEntry]) -> String {
        var out = "{\n  \"version\": \(indexVersion),\n  \"types\": "
        if types.isEmpty {
            out += "[]"
        } else {
            out += "[\n"
            out += types.map { entry in
                var s = "    {\n"
                s += "      \"type\": \(jsonString(entry.type)),\n"
                s += "      \"file\": \(jsonString(entry.file)),\n"
                s += "      \"line\": \(entry.line),\n"
                s += "      \"elements\": "
                if entry.elements.isEmpty {
                    s += "[]"
                } else {
                    s += "[\n" + entry.elements.map { e in
                        var fields = [
                            "\"line\": \(e.line)",
                            "\"kind\": \(jsonString(e.kind))",
                            "\"label\": \(jsonString(e.label))",
                        ]
                        if let p = e.property { fields.append("\"property\": \(jsonString(p))") }
                        fields.append("\"ordinal\": \(e.ordinal)")
                        return "        {\n" + fields.map { "          " + $0 }.joined(separator: ",\n") + "\n        }"
                    }.joined(separator: ",\n") + "\n      ]"
                }
                s += ",\n      \"names\": "
                if entry.names.isEmpty {
                    s += "[]"
                } else {
                    s += "[\n" + entry.names.map { n in
                        "        {\n          \"line\": \(n.line),\n          \"text\": \(jsonString(n.text))\n        }"
                    }.joined(separator: ",\n") + "\n      ]"
                }
                if !entry.tabControls.isEmpty {
                    s += ",\n      \"tabControls\": [\n" + entry.tabControls.map(render).joined(separator: ",\n") + "\n      ]"
                }
                s += "\n    }"
                return s
            }.joined(separator: ",\n")
            out += "\n  ]"
        }
        out += "\n}\n"
        return out
    }

    private static func render(_ control: TabControlReader.Group) -> String {
        func list(_ values: [String]) -> String {
            values.isEmpty ? "[]" : "[\n" + values.joined(separator: ",\n") + "\n          ]"
        }
        let items = control.items.map { item in
            "            {\n              \"line\": \(item.line),\n              \"image\": \(item.image),\n"
                + "              \"symbol\": \(jsonString(item.symbol)),\n"
                + "              \"isText\": \(item.isText),\n              \"title\": \(jsonString(item.title)),\n"
                + "              \"unnamedSymbol\": \(item.unnamedSymbol),\n              \"emptyLabel\": \(item.emptyLabel)\n            }"
        }
        return "        {\n          \"line\": \(control.line),\n          \"kind\": \(jsonString(control.kind)),\n"
            + "          \"repeats\": \(control.repeats),\n"
            + "          \"ids\": \(list(control.ids.map { "            " + jsonString($0) })),\n"
            + "          \"items\": \(list(items))\n        }"
    }

    static func jsonString(_ value: String) -> String {
        var s = "\""
        for unit in value.utf16 {
            switch unit {
            case 0x22: s += "\\\""
            case 0x5C: s += "\\\\"
            case 0x0A: s += "\\n"
            case 0x0D: s += "\\r"
            case 0x09: s += "\\t"
            case 0x08: s += "\\b"
            case 0x0C: s += "\\f"
            case 0x20..<0x7F: s.unicodeScalars.append(Unicode.Scalar(unit)!)
            default: s += String(format: "\\u%04x", unit)
            }
        }
        return s + "\""
    }
}
