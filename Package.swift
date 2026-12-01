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
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.4/A11yInspect_Accessibility_Framework.xcframework.zip",
            checksum: "5340ba4087ed07793eb90cfdbd71c03581f6a5e14e7437ef2aaf2fbb05ad991d"
        ),
        .binaryTarget(
            name: "A11yInspectTestCases",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.4/A11yInspectTestCases.xcframework.zip",
            checksum: "3ce441d721c3386facff48d1564335529ebf7cdbd8bc4922b8d80b8eaa94676e"
        )
    ]
)
