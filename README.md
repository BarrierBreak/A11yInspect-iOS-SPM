# A11yInspect Accessibility Framework

On-device accessibility scanner for iOS apps (UIKit and SwiftUI), distributed as a
binary Swift package. Requires iOS 18.5 or later.

The package has two libraries:

| Library | Use it for |
|---|---|
| `A11yInspect_Accessibility_Framework` | The in-app overlay: a floating scan button and results popup. Add it to your **app** target. |
| `A11yInspectTestCases` | Running accessibility scans from XCTest. Add it to your **unit test** target. |

## Installation

In Xcode: **File > Add Package Dependencies…** and enter:

    https://github.com/BarrierBreak/A11yInspect-iOS-SPM

Pick version `1.3.7` or later, then add **A11yInspect_Accessibility_Framework** to your app target and/or
**A11yInspectTestCases** to your test target.

For Swift packages:

```swift
dependencies: [
    .package(url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM", from: "1.3.7")
],
targets: [
    .target(
        name: "MyApp",
        dependencies: [.product(name: "A11yInspect_Accessibility_Framework", package: "A11yInspect-iOS-SPM")]
    ),
    .testTarget(
        name: "MyAppTests",
        dependencies: [.product(name: "A11yInspectTestCases", package: "A11yInspect-iOS-SPM")]
    )
]
```

Then in your code:

```swift
import A11yInspect_Accessibility_Framework   // app
import A11yInspectTestCases                 // tests
```

## Line numbers on every finding

Turn on the package's build-tool plugin once, on your **app** target:

1. Select the app target > **Build Phases** > **Run Build Tool Plug-ins** > **+**.
2. Pick **A11yInspectSourceIndex** and click **Add**.
3. Build. The first time, Xcode asks you to trust the plugin: click **Trust & Enable**.

That's all. On every build the plugin reads the target's Swift files and puts
`a11y_source_index.json` (line numbers), `source_lint_findings.json` (role and state
rules) and `source_lint_findings_xctest.json` (the same rules for **A11yInspectTestCases**, which also
covers SwiftUI screens that use no `.srcLine()`) into the app bundle, where the frameworks
read them. You don't call `.srcLine()`, add
a Run Script phase or change **User Script Sandboxing**. Line numbers need nothing else
installed; the role and state rules also need `python3`, and are skipped with one build
warning when it is missing.

For a Swift package target, add the plugin in `Package.swift`:

```swift
.target(
    name: "MyApp",
    dependencies: [.product(name: "A11yInspect_Accessibility_Framework", package: "A11yInspect-iOS-SPM")],
    plugins: [.plugin(name: "A11yInspectSourceIndex", package: "A11yInspect-iOS-SPM")]
)
```

On a CI machine, pass `-skipPackagePluginValidation` to `xcodebuild`, since there is
nobody to click **Trust & Enable**.

### Moving from the Run Script phase

If your target already has the older Run Script phase that ran `a11y_source_indexer.py`
and `source_role_linter.py`:

1. Delete that Run Script phase.
2. Delete `a11y_source_index.json` and `source_lint_findings.json` from your source folder
   (and from **Copy Bundle Resources**, if they are listed there). The plugin generates them
   now, and Xcode stops with "Multiple commands produce" if both copies are in the bundle.
3. You can set **User Script Sandboxing** back to **YES**.

## Notes

- Each library stores scan results in its own SQLite database, created at runtime in the
  app's Documents folder (`AccessibilityDB.sqlite` and `A11yInspectTestCases.sqlite`);
  nothing needs to be added to your app.
- Optional source-analysis results are read from your app bundle if present:
  `a11y_source_index.json`, `source_lint_findings.json` and (by **A11yInspectTestCases** only)
  `source_lint_findings_xctest.json`.
- Show the floating scan button from one library only. Both libraries hook
  `UIViewController.viewDidAppear` for it, so enabling both buttons in the same process
  makes them interfere.
