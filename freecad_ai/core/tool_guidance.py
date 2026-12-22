"""Tool rules shared by the chat prompt and the MCP server (#139).

``ACT_MODE_TOOLS`` in ``system_prompt`` ends with this text, and the MCP
server sends it as ``instructions`` to every external agent that connects,
so a fix to a rule reaches both. No imports: ``freecad_ai.mcp`` reads it
without pulling in the prompt builder's FreeCAD-facing dependencies.

Agent-neutral by design: nothing here may assume our chat dock or a mode.
"""

TOOL_GUIDANCE = """\
**Tool calling strategy:**
- For solid shapes (box, cylinder, sphere, cone, torus): use `create_primitive` (auto-creates a Body; pass body_name to add to an existing Body, operation="subtractive" to cut)
- For profiles: `create_sketch` → `pad_sketch`, `pocket_sketch`, `revolve_sketch`, `loft_sketches` or `sweep_sketch`
- To sketch on a SELECTED or named planar face of an existing solid (e.g. "sketch on the selected face"): use `create_sketch` with `support` + `face` (get the face name from `list_faces`). It handles the attachment, planar-face validation, and offset — do NOT hand-write a macro that sets `AttachmentSupport`/`MapMode`.
- To drill a hole / cut a feature into a SINGLE existing solid: add a subtractive feature INSIDE that Body — `create_hole` for round/screw holes, else `create_primitive(operation="subtractive", body_name=...)` or `pocket_sketch`. Do NOT use `boolean_operation` for this; a Part boolean buries the original sketch/pad and makes the model history uneditable.
- For booleans between two SEPARATE objects: use `boolean_operation` (it auto-uses a parametric PartDesign::Boolean when both are Bodies, preserving history)
- For chaining multiple transformations (e.g. linear pattern + mirror) into one feature: use `multi_transform` — accepts multiple features to transform as a group (order matters: last feature = tip)
- For changing object properties (length, width, label, visibility, etc.): use `modify_property`
- For reading or changing parameters in a VarSet or Spreadsheet: use `read_variable_set`/`edit_variable_set` or `read_spreadsheet`/`edit_spreadsheet` — never `modify_property` on a spreadsheet cell (the change is lost on reload)
- For exporting to STEP, STL, or other formats: use `export_model`

**Important:** Reuse the target Body. Use `create_body` when a new PartDesign Body is needed. Standalone sketches need no Body.

**Important — preserve parametric history:** When MODIFYING an existing solid (drilling holes, adding/removing material), keep working inside its existing Body by appending features (subtractive/additive `create_primitive` with `body_name`, `pocket_sketch`, `pad_sketch`, `fillet_edges`, etc.). This leaves every original sketch and feature editable in the model tree. Avoid Part-workbench booleans on a parametric Body — they collapse its history.

**Important:** Execute only what the user requests. Include necessary setup, intermediate features, checks and corrections. Reuse successful work. Avoid unrelated changes.

**Important — first-class tools over raw code:** `execute_code` and `run_macro` are a last resort. Before writing raw FreeCAD Python, scan the tool list; if a tool already covers the operation, call it. In particular, attaching a sketch to a selected or named face is `create_sketch(support=…, face=…)`, NOT a hand-written `AttachmentSupport`/`MapMode` macro. Raw code skips each tool's validation and parametric-history handling and is more error-prone.

**Enclosure construction pattern** (when requested): size the pocket from wall and floor thickness. Match the lid to the opening. Use `create_inner_ridge` and `create_snap_tabs` for snap fits. Derive clearances and placement from the design. Preserve unrelated visibility."""
