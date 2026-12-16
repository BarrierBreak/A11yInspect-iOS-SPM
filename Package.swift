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
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.4.7/A11yInspect_Accessibility_Framework.xcframework.zip",
            checksum: "0e7e9886632adef5987bc4b99e93eca2044914ef1436236c29015a1b2a02eba3"
        ),
        .binaryTarget(
            name: "A11yInspectTestCases",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.4.7/A11yInspectTestCases.xcframework.zip",
            checksum: "f254f0412ddf0c85e9324ca482b00db9b109c6233d51a408c09d42d63074a034"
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
