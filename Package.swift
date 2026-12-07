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
        )
    ],
    targets: [
        .binaryTarget(
            name: "A11yInspect_Accessibility_Framework",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.3.1/A11yInspect_Accessibility_Framework.xcframework.zip",
            checksum: "73f9bd905c068d8713250c9ff31202c1a322d0841dc96e0dd9368043d578469b"
        ),
        .binaryTarget(
            name: "A11yInspectTestCases",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.3.1/A11yInspectTestCases.xcframework.zip",
            checksum: "5120dcb8cd1284e6c3031e521d75dff662c297eb9dc46f0c84c31f7d1ce04d0c"
        )
    ]
)
