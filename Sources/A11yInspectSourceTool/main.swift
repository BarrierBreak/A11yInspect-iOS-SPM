//
//  main.swift
//  A11yInspectSourceTool
//
//  The command the A11yInspectSourceIndex plugin runs on every build of a client app. It
//  writes the files the framework reads from the app bundle:
//
//    a11y_source_index.json     line numbers for findings (SourceIndexer.swift, native Swift)
//    a11y_source_index_plugin.json
//                               the same index again. An app that kept its old Run Script
//                               phase overwrites the first with that script's older index,
//                               so the framework reads this one when it is there
//    source_lint_findings.json  role/state source rules (Scripts/source_role_linter.py)
//    source_lint_findings_xctest.json
//                               the same, run with `--xctest`: read only by the XCTest
//                               framework (A11yInspectTestCases), never by the overlay
//
//  The linter is still Python. If python3 or the script cannot run, the tool writes an
//  empty findings list (`[]`), which the framework treats the same as no file, prints one
//  warning and keeps going. A build never fails because of this tool.
//
//  Usage:
//    A11yInspectSourceTool index <directory-or-file> [...]       index JSON to stdout
//    A11yInspectSourceTool build --index-out <file> --lint-out <file>
//                                [--xctest-lint-out <file>] [--plugin-index-out <file>]
//                                [--linter <source_role_linter.py>] -- <swift files...>
//

import Foundation

func warn(_ message: String) {
    // "warning: " at the start of a line is what Xcode shows in the issue navigator.
    FileHandle.standardError.write(Data("warning: A11yInspect: \(message)\n".utf8))
}

func write(_ text: String, to path: String) -> Bool {
    do {
        try Data(text.utf8).write(to: URL(fileURLWithPath: path), options: .atomic)
        return true
    } catch {
        FileHandle.standardError.write(Data("error: A11yInspect: could not write \(path): \(error)\n".utf8))
        return false
    }
}

/// Runs the Python linter over `files` and returns its JSON, or nil with a warning.
func runLinter(script: String, files: [String], xctest: Bool = false) -> String? {
    guard FileManager.default.fileExists(atPath: script) else {
        warn("source_role_linter.py not found at \(script); role/state source rules are skipped.")
        return nil
    }
    let python = "/usr/bin/python3"
    guard FileManager.default.isExecutableFile(atPath: python) else {
        warn("python3 not found; role/state source rules are skipped. Line numbers are not affected.")
        return nil
    }
    let process = Process()
    process.executableURL = URL(fileURLWithPath: python)
    process.arguments = ["-I", script, "--json"] + (xctest ? ["--xctest"] : []) + files
    var environment = ProcessInfo.processInfo.environment
    // The script lives in the package checkout, which the build must not write to.
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    process.environment = environment
    let output = Pipe()
    let errors = Pipe()
    process.standardOutput = output
    process.standardError = errors
    do {
        try process.run()
    } catch {
        warn("could not start python3 (\(error.localizedDescription)); role/state source rules are skipped.")
        return nil
    }
    // Read both pipes before waiting, or a large report fills the pipe and never exits.
    final class Collected: @unchecked Sendable { var data = Data() }
    let collected = Collected()
    let errorRead = DispatchGroup()
    errorRead.enter()
    DispatchQueue.global().async {
        collected.data = errors.fileHandleForReading.readDataToEndOfFile()
        errorRead.leave()
    }
    let data = output.fileHandleForReading.readDataToEndOfFile()
    process.waitUntilExit()
    errorRead.wait()
    let errorData = collected.data

    guard process.terminationStatus == 0,
          let text = String(data: data, encoding: .utf8),
          (try? JSONSerialization.jsonObject(with: data)) is [Any] else {
        let detail = String(data: errorData, encoding: .utf8)?
            .split(separator: "\n").last.map(String.init) ?? "exit \(process.terminationStatus)"
        warn("source_role_linter.py failed (\(detail)); role/state source rules are skipped.")
        return nil
    }
    return text
}

func build(_ args: [String]) -> Int32 {
    var indexOut: String?
    var pluginIndexOut: String?
    var lintOut: String?
    var xctestLintOut: String?
    var linter: String?
    var files: [String] = []
    var i = 0
    while i < args.count {
        switch args[i] {
        case "--index-out" where i + 1 < args.count: indexOut = args[i + 1]; i += 2
        case "--plugin-index-out" where i + 1 < args.count: pluginIndexOut = args[i + 1]; i += 2
        case "--lint-out" where i + 1 < args.count: lintOut = args[i + 1]; i += 2
        case "--xctest-lint-out" where i + 1 < args.count: xctestLintOut = args[i + 1]; i += 2
        case "--linter" where i + 1 < args.count: linter = args[i + 1]; i += 2
        case "--": files = Array(args[(i + 1)...]); i = args.count
        default:
            FileHandle.standardError.write(Data("error: A11yInspect: unknown argument \(args[i])\n".utf8))
            return 2
        }
    }
    guard let indexOut, let lintOut else {
        FileHandle.standardError.write(Data("error: A11yInspect: --index-out and --lint-out are required\n".utf8))
        return 2
    }

    let swiftFiles = SourceIndexer.walkOrder(
        files.filter { $0.hasSuffix(".swift") }.map { URL(fileURLWithPath: $0) })
    let index = SourceIndexer.index(files: swiftFiles)
    guard write(index, to: indexOut) else { return 1 }
    if let pluginIndexOut, !write(index, to: pluginIndexOut) { return 1 }

    var lint = "[]\n"
    if let linter, !swiftFiles.isEmpty,
       let found = runLinter(script: linter, files: swiftFiles.map(\.path)) {
        lint = found
    }
    guard write(lint, to: lintOut) else { return 1 }

    if let xctestLintOut {
        var xctestLint = "[]\n"
        if let linter, !swiftFiles.isEmpty,
           let found = runLinter(script: linter, files: swiftFiles.map(\.path), xctest: true) {
            xctestLint = found
        }
        guard write(xctestLint, to: xctestLintOut) else { return 1 }
    }
    return 0
}

let arguments = Array(CommandLine.arguments.dropFirst())
switch arguments.first {
case "index" where arguments.count > 1:
    let files = SourceIndexer.collectSwiftFiles(Array(arguments.dropFirst()))
    FileHandle.standardOutput.write(Data(SourceIndexer.index(files: files).utf8))
    exit(0)
case "build":
    exit(build(Array(arguments.dropFirst())))
default:
    FileHandle.standardError.write(Data("""
        usage: A11yInspectSourceTool index <directory-or-file> [...]
               A11yInspectSourceTool build --index-out <file> --lint-out <file> [--linter <script>] -- <files...>

        """.utf8))
    exit(2)
}
