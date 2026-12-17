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
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.5.2/A11yInspect_Accessibility_Framework.xcframework.zip",
            checksum: "7a83ca00333f1a5ec354e70d5c8cf1c4a9050819dcf60dfca236c0886bb2a53a"
        ),
        .binaryTarget(
            name: "A11yInspectTestCases",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.5.2/A11yInspectTestCases.xcframework.zip",
            checksum: "fd0a630d302506c56b3fe8dc85c9725a21816958e1b5318d335d45c961319580"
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
