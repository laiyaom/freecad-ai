---
name: surface-modeling
description: "Shape curved shells and grips with lofts, sweeps and continuity checks."
---

# Curved profiles and shells

- Define the spine, section stations, wall thickness and required continuity at seams. Start with few sections at changes of curvature. Align section normals, vertex order and seam points to avoid twisted lofts.
- For editable solids use closed sketches on parallel datum planes with loft_sketches, or sweep_sketch along a smooth path. Verify the first span before adding sections. Avoid zero-area end profiles and bends tighter than the swept section.
- For complex static geometry use isolated-modeling. Stitch patches into a closed shell and form a solid before export. An open surface is not an isolated solid. Preserve intentionally open surfaces with suitable surface tools if available.
- Check cross-sections for self-intersection, wall collapse and abrupt changes. Compare matching seam positions for G0, oriented normals for G1 and normal curvature for G2 at multiple stations. Report sampled deviations and tolerances or mark continuity unverified. A valid solid alone does not establish smoothness.
