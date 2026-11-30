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
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.3/A11yInspect_Accessibility_Framework.xcframework.zip",
            checksum: "0ad1cc8af2715ded87e9fc03d6abb5c426ca5cb4c8603fd6f0c51d7bf6777476"
        ),
        .binaryTarget(
            name: "A11yInspectTestCases",
            url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM/releases/download/1.2.3/A11yInspectTestCases.xcframework.zip",
            checksum: "1e109bc602042cfbdc733e62e2cb66b2fb3a1124e2f8082ffa3c5067f81de925"
        )
    ]
)
