//
//  A11yInspectSourceIndex.swift
//  A11yInspectSourceIndex (build-tool plugin)
//
//  Gives A11yInspect findings their source line numbers with no code in the client app.
//  Enable it once on the app target:
//
//    Target > Build Phases > Run Build Tool Plug-ins > + > A11yInspectSourceIndex
//
//  On every build it runs A11yInspectSourceTool over the target's Swift files and adds
//  a11y_source_index.json, a11y_source_index_plugin.json (the same index, under a name an old
//  Run Script phase does not overwrite), source_lint_findings.json and source_lint_findings_xctest.json
//  (XCTest framework only) to the app bundle, which is where
//  the framework looks for them. It replaces the old Run Script phase, so it needs no
//  python3 for line numbers and no change to User Script Sandboxing.
//

import Foundation
import PackagePlugin

@main
struct A11yInspectSourceIndex: BuildToolPlugin {
    func createBuildCommands(context: PluginContext, target: Target) async throws -> [Command] {
        guard let sourceTarget = target as? SourceModuleTarget else { return [] }
        let files = sourceTarget.sourceFiles(withSuffix: "swift").map(\.url)
        return try makeCommands(tool: context.tool(named: "A11yInspectSourceTool").url,
                                workDirectory: context.pluginWorkDirectoryURL,
                                files: files)
    }
}

#if canImport(XcodeProjectPlugin)
import XcodeProjectPlugin

extension A11yInspectSourceIndex: XcodeBuildToolPlugin {
    func createBuildCommands(context: XcodePluginContext, target: XcodeTarget) throws -> [Command] {
        let files = target.inputFiles
            .filter { $0.type == .source && $0.url.pathExtension == "swift" }
            .map(\.url)
        return try makeCommands(tool: context.tool(named: "A11yInspectSourceTool").url,
                                workDirectory: context.pluginWorkDirectoryURL,
                                files: files)
    }
}
#endif

/// The linter script ships in the package, at Scripts/A11yInspect/. The plugin is built
/// from its source in the package checkout, so its own file path leads back to the
/// package root. That works for an Xcode target too, where the context has no package.
private func linterScript() -> URL {
    URL(fileURLWithPath: #filePath)
        .deletingLastPathComponent()   // A11yInspectSourceIndex/
        .deletingLastPathComponent()   // Plugins/
        .deletingLastPathComponent()   // package root
        .appendingPathComponent("Scripts/A11yInspect/source_role_linter.py")
}

private func makeCommands(tool: URL, workDirectory: URL, files: [URL]) throws -> [Command] {
    guard !files.isEmpty else { return [] }
    let indexOut = workDirectory.appendingPathComponent("a11y_source_index.json")
    let pluginIndexOut = workDirectory.appendingPathComponent("a11y_source_index_plugin.json")
    let lintOut = workDirectory.appendingPathComponent("source_lint_findings.json")
    // Read only by the XCTest framework; the overlay keeps reading source_lint_findings.json.
    let xctestLintOut = workDirectory.appendingPathComponent("source_lint_findings_xctest.json")
    let linter = linterScript()
    var inputs = files
    if FileManager.default.fileExists(atPath: linter.path) { inputs.append(linter) }
    return [
        .buildCommand(
            displayName: "A11yInspect: index source lines",
            executable: tool,
            arguments: ["build",
                        "--index-out", indexOut.path,
                        "--plugin-index-out", pluginIndexOut.path,
                        "--lint-out", lintOut.path,
                        "--xctest-lint-out", xctestLintOut.path,
                        "--linter", linter.path,
                        "--"] + files.map(\.path),
            inputFiles: inputs,
            outputFiles: [indexOut, pluginIndexOut, lintOut, xctestLintOut])
    ]
}
