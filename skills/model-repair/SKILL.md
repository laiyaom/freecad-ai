---
name: model-repair
description: "Diagnose failed modeling steps and repair invalid geometry while retaining valid work."
---

# Recover a failed step

1. Stop on user cancellation. Otherwise capture the failing operation, error, object name and expected dimensions. Inspect get_document_state and undo_history. Check whether the failed transaction already rolled back. Never undo an unrelated previous step.
2. Identify the first invalid dependency. Check sketches for open loops, duplicates and conflicting constraints. Check booleans for coincident faces or zero-thickness contact. Check loft orientation and fillet radii against local features.
3. Within the requested edit scope, preserve the source and change one cause at a time. Prefer a constraint or placement correction over replacing a feature tree. Extend cutting tools past both faces without changing final dimensions. Test a smaller edge set before restoring rounds.
4. For child crashes or timeouts use a simplified isolated step only. Never replay live. If the same failure recurs, abandon that approach. Try an independent construction method or continue unaffected components. Confirm the target and user intent before restoring a backup over existing work.
5. Recheck the repaired object and dependents with geometry-validation. Report changes, retained parts and any unresolved issue.
