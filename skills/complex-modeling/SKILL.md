---
name: complex-modeling
description: "Stage multi-part models such as game controllers, housings and assemblies."
---

# Multi-part modeling

1. Inspect get_document_state. For a new model create a document only if needed. Establish units, envelope, origin, symmetry plane and interfaces. Distinguish a visual model from a functional assembly. State any assumed dimensions.
2. Map components to stable names and coordinates. For a controller, block out the housing and grips first, then locate sticks, buttons and triggers from the same datums. Keep moving parts separate. Leave cosmetic rounds and details until interfaces fit.
3. For editable components use PartDesign features. For a standalone solid needing heavy Python operations follow isolated-modeling via use_skill. Build one component per step. Keep a record of returned internal names and the last verified step.
4. Check each component with describe_model and measure before starting dependents. Check clearances at interfaces and mirrored positions against the layout. If a step fails, retain verified components and diagnose only that step. Stop on cancellation.
5. Summarize completed parts, dimensions, fit checks and remaining approximations. Never claim working motion from a static model.
