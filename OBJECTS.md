# Editing Bambu Studio objects over MCP

Use `inspect_objects` and `edit_objects` on an editable Bambu Studio 3MF file. Both use a plain file name under `BAMBU_PROJECTS`. Pass a relative `folder` for nested projects. These tools run locally. They leave the open window, original file, AMS and printer unchanged. For unsaved work, use the existing Studio Save As workflow first.

## Short workflow

1. Call `inspect_objects` with `source`. Read the palette, revision, object indices and plates. Set `instance` to a zero-based index for its parts. The default page contains up to 30 rows. Pass `next_offset` as `offset` for the next page. The limit is 100.
2. Request `bounds: true` only when needed. XYZ origins and bounds are in world millimetres. They can differ after import or rotation. Request `analyze_mesh: true` with an instance for connected shell and painted triangle counts. `list_parts` also provides full local and world transforms.
3. Call `edit_objects` with the source, revision and 1–64 edits. Omit `output` to preview. Inspect the returned action results for created IDs, matched faces and new positions. The editor runs actions in order. Instance indices remain stable for the batch. A duplicate gets a new instance index. Editing shared geometry can give the detached part a new ID.
4. Send the same batch with a new `output` file name to save a single copy. The result includes its revision. If instances were removed, inspect the output to obtain its new indices. Failures before publication leave no partial output. A stale revision calls for a fresh inspection.
5. Use `open_studio` for the new file, check placement, slice and verify the actual nozzle groups in `read_slice`. The output has no cached slice. A successful edit does not certify printability, adhesion, support, purge volumes, hardware compatibility or collision clearance.

## Example

A model with one unmixed filament and automatic grouping can use this preview. Substitute the actual revision and part ID. The plane splits the part at world Z = 5 mm. The first piece lies on the positive side of the plane. The second gets an ID in `created_parts`. Painting applies to the upward-facing triangles of the first piece.

```json
{
  "source": "Panel.3mf",
  "revision": "<revision from inspect_objects>",
  "edits": [
    {"op":"palette","slot":1,"color":"#FFFFFF","add_colors":["#0086D6"]},
    {"op":"split","instance":0,"part_id":1,"normal":[0,0,1],"distance":5},
    {"op":"paint","instance":0,"part_id":1,"channel":"color","value":2,"normal":[0,0,1]}
  ]
}
```

## Actions

| Operation | Inputs and effect |
| --- | --- |
| `set` | Select `instance` and optionally `part_id`. Change `name`, `filament`, part `role`, whole-object `printable` or `settings`. Set an override to null to inherit. Filaments start at 1. Part slot 0 inherits. Setting the object filament resets solid parts to inherit and keeps face paint. |
| `palette` | Set a project-wide slot color with `slot` and `color` in #RRGGBB. Optional `add_colors` duplicates the sole unmixed preset up to three times with automatic grouping. Check purge volumes after changing colors. |
| `paint` | Select a solid part. Channel `color` uses a filament slot. For `supports` and `seam`, 1 enforces and 2 blocks. For `fuzzy_skin`, use 1. Value 0 erases that channel. Without filters all triangles match. |
| `transform` | Set world `position` or relative world `offset`. Optional local `scale` factors, relative XYZ `rotation` in degrees, local `mirror` axis x/y/z and whole-object `drop_to_bed`. Rotation acts around the stored origin. |
| `align` | Set `anchor` to min, center or max and give `xyz` in mm. Null axes stay fixed. For example, `[160,150,null]` aligns only X and Y. |
| `duplicate`, `delete` | Copy with world XYZ `offset`, or remove an object or part. Retain one object and one solid per object. |
| `merge` | Supply distinct `instances` on the same plate with matching object overrides. The first becomes the parent. Parts retain world placement. |
| `separate` | Extract existing solid parts into objects. Omit `part_ids` to leave the first on the original. Objects with modifiers or negative volumes require explicit handling of those volumes first. |
| `split` | With no plane, separate shells connected by indexed edges and preserve face annotations. With `normal` and signed `distance`, cut a closed solid and cap both halves. `into` defaults to parts and also accepts objects. Move separated pieces apart before printing. |
| `shape` | Attach a box, cylinder, cone or sphere with a world `center` and full XYZ `size`. Rounded shapes can be elliptical. |
| `import_part` | Attach a binary `stl` in the same folder at the specified world `position` of its source origin. |
| `union`, `subtract`, `intersect` | Combine two closed parts in the same object. The result uses the target settings. The operation consumes `other_part_id`. |
| `simplify` | Reduce a closed mesh using `tolerance_mm`. Fine features can disappear. |
| `tower` | Move an enabled prime tower's anchor to plate-local `x` and `y` on the one-based `plate`. Check the final footprint after slicing. |

Painting filters intersect. Use a world `box` as two XYZ corners for triangle centroids, a world `normal` with optional `angle` tolerance in degrees, or zero-based `faces`. These select entire triangles. Existing subtriangle paint on a selected triangle is replaced in the chosen channel. Use the Studio painting UI for freehand strokes within a triangle.

Part roles are `normal_part`, `negative_part`, `modifier_part`, `support_blocker` and `support_enforcer`. Local overrides include wall count, top and bottom shells, infill, seam position, wall generator, line width, selected speeds and whole-object support options. See `LOCAL_KEYS` in [object_settings.py](bambu_studio_mcp/object_settings.py). The editor validates overrides against the existing preset rules. It does not expose a generic machine script editor.

## Limits and verification

- Face, shell and solid operations require direct triangle meshes of up to 300,000 triangles in a model XML entry of up to 48 MiB. Position lookup, part assignments and project colors avoid reading external mesh XML. Large external mesh bounds use streaming. Rotated large boxes may overestimate extent. Check alignment and bed contact in Studio.
- Plane cuts, booleans and simplification require closed, consistently oriented solids without face annotations. The editor refuses those operations on painted faces. Shell splitting preserves annotations. Split results are limited to 64 shells. No cut connectors are generated.
- Restructuring refuses per-volume assembly transforms, active cut connectors and variable layer profiles. Independent instance assembly rows are copied or removed with their objects. Locked plates and ambiguous shared object edits are rejected. Duplicate a shared object first. Recheck assembly view after regrouping parts.
- These operations cover saved 3MF object editing. Live toolbar modes, freehand painting, automatic mesh repair, text embossing, connector design and other Studio-specific dialogs are outside this API.

## Design references

The [MCP tools specification](https://modelcontextprotocol.io/specification/2026-07-28/server/tools) and [OpenAI tool design guidance](https://developers.openai.com/plugins/plan/tools) informed the read/write split, typed batches, compact structured results and recoverable errors. Studio format behavior was checked against Bambu Studio 2.9.2.65 and the upstream [3MF reader and writer](https://github.com/bambulab/BambuStudio/blob/master/src/libslic3r/Format/bbs_3mf.cpp), [triangle selector](https://github.com/bambulab/BambuStudio/blob/master/src/libslic3r/TriangleSelector.cpp) and [model code](https://github.com/bambulab/BambuStudio/blob/master/src/libslic3r/Model.cpp).
