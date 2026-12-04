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
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.9/A11yInspect_Accessibility_Framework.xcframework.zip",
            checksum: "42c61835b866f9b206501d79426aef57c8e88dd1d19308d14e94559b43f5fb97"
        ),
        .binaryTarget(
            name: "A11yInspectTestCases",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.9/A11yInspectTestCases.xcframework.zip",
            checksum: "1de1bd225925eb6ecf6ed50942d6adf34ab3882a07bb920da3aa80f077a44f4c"
        )
    ]
)
