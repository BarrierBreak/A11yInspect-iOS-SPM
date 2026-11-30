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
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.2/A11yInspect_Accessibility_Framework.xcframework.zip",
            checksum: "d2d020ef1f15af58fc7dee000673db87a015d2a1e9b88e93968327687f3ada87"
        ),
        .binaryTarget(
            name: "A11yInspectTestCases",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.2/A11yInspectTestCases.xcframework.zip",
            checksum: "912a9c7a18ae3aea53de0760f8b109a1e1bdecf43c6dd5f4c420cfdb9f937133"
        )
    ]
)
