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
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.5/A11yInspect_Accessibility_Framework.xcframework.zip",
            checksum: "1f93a08c4bd4677476b610a070662deb7dfc44772cabaeaa30d213f2ed41316c"
        ),
        .binaryTarget(
            name: "A11yInspectTestCases",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.5/A11yInspectTestCases.xcframework.zip",
            checksum: "b2c9d57ca3367951ded08e77afdbb17aeb128d3ca05d774b4d49a35bee97aaea"
        )
    ]
)
