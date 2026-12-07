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
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.3.2/A11yInspect_Accessibility_Framework.xcframework.zip",
            checksum: "5bef6e9fcc6e08aa49b1c81e051cbd6550011b679006a70a899d63098532c343"
        ),
        .binaryTarget(
            name: "A11yInspectTestCases",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.3.2/A11yInspectTestCases.xcframework.zip",
            checksum: "d21ff8e5fa6b27c1fdb2f6b577fb73f4fc6d4e0fd1550ce5b77c4e6ab3972468"
        ),
        // Runs on the build machine, never in the app: writes a11y_source_index.json
        // (line numbers) and source_lint_findings.json (role/state rules) into the bundle.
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
