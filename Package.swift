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
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.8/A11yInspect_Accessibility_Framework.xcframework.zip",
            checksum: "671fc7b8a4879cfcb1ccbeb0be72c1fa6531e736f4de254f6e3f02df627e03ab"
        ),
        .binaryTarget(
            name: "A11yInspectTestCases",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.8/A11yInspectTestCases.xcframework.zip",
            checksum: "c36f9c938f0e69ae157fc2d97ff6e5dcb62c311b3234136dae5cb66003b30580"
        )
    ]
)
