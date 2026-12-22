---
name: isolated-modeling
description: "Build a complex standalone solid in a separate FreeCAD process."
---

# Isolated solid

Use for a new static component requiring Python. Preserve editable models with structured features. In Plan mode describe the operation without running it. In Act mode use structured tools when suitable. If isolated_label is unavailable, use structured alternatives or continue unaffected work. Never run the isolated script live.

1. Read needed dimensions before execution. Pass a meaningful nonempty isolated_label and self-contained code in one execute_code call. The child has App, Part and math, with an empty document. Supply dimensions and placement explicitly.
2. Assign exactly one valid positive-volume solid to result_shape. No GUI commands, document mutations, file writes or imports of live objects. For example, for a drilled plate use isolated_label "Plate" and this code.

```python
blank = Part.makeBox(60, 40, 6)
bore = Part.makeCylinder(4, 8, App.Vector(30, 20, -1))
result_shape = blank.cut(bore)
```

3. Let the tool validate and import the BREP. Verify the returned internal name and dimensions with measure. Do not create a duplicate. Split disconnected pieces into separate calls.
4. On timeout or crash, keep the last verified state. Simplify suspect operations only in isolation. Never replay the script live or bypass validation. Stop on cancellation.
