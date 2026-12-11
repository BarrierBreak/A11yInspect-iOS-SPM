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
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.3.9/A11yInspect_Accessibility_Framework.xcframework.zip",
            checksum: "7cec2c37e18c0ad16030a5d977c16765a981ffb81ac0fd75c33da8357f7fda51"
        ),
        .binaryTarget(
            name: "A11yInspectTestCases",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.3.9/A11yInspectTestCases.xcframework.zip",
            checksum: "16f2f9f0994055f4896392298ade7b692aa8d60ded3a05374f1c16e982977283"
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
