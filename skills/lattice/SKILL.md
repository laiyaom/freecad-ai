---
name: lattice
description: "Generate a 3D lattice or infill pattern inside a bounding region. Useful for lightweight structural parts."
---

# Lattice / Infill Pattern

Generate a 3D lattice or infill pattern inside a bounding region. Useful for lightweight structural parts.

## Pattern types
- **Grid**: rectangular grid of holes or beams
- **Honeycomb**: hexagonal pattern (strongest weight-to-strength ratio)
- **Diagonal**: 45-degree crosshatch
- **Gyroid** (advanced): triply periodic minimal surface

## Parameters
Use the selected region and defaults where applicable. Ask only if the target or functional requirements remain ambiguous.

- **Pattern type**: grid / honeycomb / diagonal
- **Region**: existing object to fill, or bounding box dimensions
- **Cell size**: distance between pattern centers (default 10mm)
- **Wall thickness**: thickness of lattice walls/beams (default 1.5mm)
- **Height/depth**: extrusion height of the pattern

## Execution
Estimate the cell count from the envelope and pitch. Require positive height and 0 < wall_thickness < cell_size. Check a small patch before scaling. Use structured patterns for editable features. For a standalone Python build use execute_code with isolated_label and assign the connected trimmed solid to result_shape. Split large patterns into manageable connected components and verify each. Never retry a timeout live.

## Construction approach

### Grid pattern
1. Create a sketch with a closed outer boundary and an array of inner closed cutouts
2. Use spacing = cell_size, hole diameter = cell_size - wall_thickness
3. Pad to height, then boolean-intersect with the bounding shape

### Honeycomb
1. Use closed hexagonal cutouts inside an outer boundary, leaving the specified web between cells
2. For center pitch cell_size use circumradius (cell_size - wall_thickness) / sqrt(3)
3. For point-up hexagons offset alternate rows by cell_size / 2 horizontally and space rows by cell_size * sqrt(3)/2 vertically
4. Pad and intersect with bounding shape

### Diagonal crosshatch
1. Create parallel lines at 45 degrees, spaced by cell_size
2. Create second set at -45 degrees
3. Turn centerlines into closed strips of width wall_thickness and merge overlaps
4. Pad and intersect

## Important
- Always create the lattice larger than the target region, then use boolean intersection to trim
- Label clearly: "Lattice Grid 10mm" etc.
- For 3D printing, ensure wall_thickness >= 2x nozzle diameter (typically >= 0.8mm)
- Verify the new feature and its dimensions. Hide only sketches created by this operation, using their returned internal names. Leave pre-existing visibility untouched. If ownership is unclear, skip cleanup.
