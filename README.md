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

Pick version `1.2.10` or later, then add **A11yInspect_Accessibility_Framework** to your app target and/or
**A11yInspectTestCases** to your test target.

For Swift packages:

```swift
dependencies: [
    .package(url: "https://github.com/BarrierBreak/A11yInspect-iOS-SPM", from: "1.2.10")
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

## Line numbers and role/state rules (optional build phase)

The package ships the two scripts that generate `a11y_source_index.json` and
`source_lint_findings.json`. You don't copy them anywhere. Add **one** Run Script
phase to your app target, drag it above **Compile Sources**, and change `YourApp` to
your source folder:

```sh
SRC="$SRCROOT/YourApp"
A11Y=""
for d in "$SRCROOT/Scripts/A11yInspect" \
         "${BUILD_DIR%%/Build/*}"/SourcePackages/checkouts/*/Scripts/A11yInspect; do
  if [ -f "$d/a11y_source_indexer.py" ]; then A11Y="$d"; break; fi
done
if [ -z "$A11Y" ]; then
  echo "warning: A11yInspect scripts not found. Update the A11yInspect package (File > Packages > Update to Latest Package Versions)."
  exit 0
fi
for job in "a11y_source_indexer.py:a11y_source_index.json:" \
           "source_role_linter.py:source_lint_findings.json:--json"; do
  script="${job%%:*}"; rest="${job#*:}"; out="${rest%%:*}"; flag="${rest#*:}"
  if python3 "$A11Y/$script" $flag "$SRC" > "$SRC/$out.tmp"; then
    mv "$SRC/$out.tmp" "$SRC/$out"
  else
    rm -f "$SRC/$out.tmp"; echo "warning: A11yInspect $script failed; keeping the previous $out"
  fi
done
```

Then set **User Script Sandboxing** (`ENABLE_USER_SCRIPT_SANDBOXING`) to **NO** on that
target. The phase never fails your build: if the scripts or `python3` are missing, it prints
one warning and keeps going.

## Notes

- Each library stores scan results in its own SQLite database, created at runtime in the
  app's Documents folder (`AccessibilityDB.sqlite` and `A11yInspectTestCases.sqlite`);
  nothing needs to be added to your app.
- Optional source-analysis results are read from your app bundle if present:
  `a11y_source_index.json` and `source_lint_findings.json`.
- Show the floating scan button from one library only. Both libraries hook
  `UIViewController.viewDidAppear` for it, so enabling both buttons in the same process
  makes them interfere.
