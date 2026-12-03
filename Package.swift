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
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.7/A11yInspect_Accessibility_Framework.xcframework.zip",
            checksum: "039601d629c804ea048b22e556f929991d19af39491b94c228731388b87941ce"
        ),
        .binaryTarget(
            name: "A11yInspectTestCases",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.7/A11yInspectTestCases.xcframework.zip",
            checksum: "bb8b0db5ccb3a3072190a115e449c95bbdf21caebf9b2664c2a029ce64f62ab8"
        )
    ]
)
