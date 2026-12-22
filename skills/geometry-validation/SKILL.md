---
name: geometry-validation
description: "Check solid validity, volume, dimensions and clearances without edits."
---

# Geometry checks

Reuse fresh tool results. Resolve unknown names with get_document_state. Capture the expected units, dimensions and tolerances. Fill gaps using describe_model and measure (bbox, volume, area or distance with target2). Use the same frame for comparisons. Axis-aligned bounds of a rotated part differ from its local dimensions.

For a solid check recompute state, null shape, validity, solid count and positive volume. If structured results omit these and read-only inspection is available, inspect State, Shape.isNull(), Shape.isValid(), len(Shape.Solids) and Shape.Volume on the named object. Do not enforce solid tests on sketches or intentionally open surfaces.

Compare measured values against the requested tolerance. For a through bore subtract pi times radius squared times traversed thickness from the blank volume. Check wall thickness and mating gaps at critical sections. Zero distance alone cannot distinguish contact from interference.

Report expected, measured and deviation with units for each check. Mark missing evidence unchecked. Do not repair during an inspection request.
