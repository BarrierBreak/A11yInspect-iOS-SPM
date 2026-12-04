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
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.10/A11yInspect_Accessibility_Framework.xcframework.zip",
            checksum: "f006d3035f5a008dd2d8061f3f8373a437de6d42edd345dbf20bc6df748fd6b7"
        ),
        .binaryTarget(
            name: "A11yInspectTestCases",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.10/A11yInspectTestCases.xcframework.zip",
            checksum: "84bad2442c81ca4a9f393f80402764e18bd69f6263b183b137d3119758b13ccc"
        )
    ]
)
