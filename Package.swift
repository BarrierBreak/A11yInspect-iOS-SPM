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
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.6/A11yInspect_Accessibility_Framework.xcframework.zip",
            checksum: "832690f94fb2ccba93d82d8a2fa96ca1e21d8e6ebec71571fdf0175c675c2247"
        ),
        .binaryTarget(
            name: "A11yInspectTestCases",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.6/A11yInspectTestCases.xcframework.zip",
            checksum: "9386f98a53d907ed6bbd883a7332fce5739c0b33deb0d51b8a1548f2c0517c10"
        )
    ]
)
