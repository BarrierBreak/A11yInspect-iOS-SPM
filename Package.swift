// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "A11yInspect",
    platforms: [
        .iOS("18.5")
    ],
    products: [
        .library(
            name: "A11yInspect_Accessibility_Framework",
            targets: ["A11yInspect_Accessibility_Framework"]
        ),
        .library(
            name: "A11yInspectTestCases",
            targets: ["A11yInspectTestCases"]
        ),
        .plugin(
            name: "A11yInspectSourceIndex",
            targets: ["A11yInspectSourceIndex"]
        )
    ],
    targets: [
        .binaryTarget(
            name: "A11yInspect_Accessibility_Framework",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.5.0/A11yInspect_Accessibility_Framework.xcframework.zip",
            checksum: "d74be0bbcbb3e36dcf14f5ad9944fff9bfe9ea348cc03fccbc20e65d03267468"
        ),
        .binaryTarget(
            name: "A11yInspectTestCases",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.5.0/A11yInspectTestCases.xcframework.zip",
            checksum: "a6dc725bc0967420c5a454d452fbbc666484a464f4cf18e5a1764c9dbc31b45b"
        ),
        // Runs on the build machine, never in the app: writes a11y_source_index.json
        // (line numbers), source_lint_findings.json (role/state rules) and
        // source_lint_findings_xctest.json (the same for A11yInspectTestCases) into the bundle.
        .executableTarget(
            name: "A11yInspectSourceTool",
            path: "Sources/A11yInspectSourceTool"
        ),
        .plugin(
            name: "A11yInspectSourceIndex",
            capability: .buildTool(),
            dependencies: ["A11yInspectSourceTool"],
            path: "Plugins/A11yInspectSourceIndex"
        )
    ]
)
