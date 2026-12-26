# Bambu Studio MCP

Control Bambu Studio on Windows from an MCP client or PowerShell. Both interfaces use the same Python operations. Studio handles slicing and G-code generation.

## Install

Use 64-bit Windows, [uv](https://docs.astral.sh/uv/), Codex CLI and Bambu Studio 2.9.2.65 in its default location. Live controls require English, Advanced mode and Global process settings. Preset selection supports H2C and A2L.

```powershell
$env:BAMBU_PROJECTS = Join-Path $HOME 'BambuProjects'
New-Item -ItemType Directory -Force -Path $env:BAMBU_PROJECTS | Out-Null
.\install.ps1 -ProjectsDirectory $env:BAMBU_PROJECTS
codex mcp get bambu-studio
```

The installer creates a Python 3.13 environment, installs hash-locked wheels and registers an optional stdio server with a fixed working directory. Use `-SkipRegister` for CLI only. To unregister, run `codex mcp remove bambu-studio`.

The server opens no port. Discovery reads no Studio windows or printer state. The SDK supports MCP 2026-07-28 discovery and legacy initialization. Process reuse depends on the client.

## CLI

Run from the repository directory. Set `BAMBU_PROJECTS` in each shell if you use a custom project directory. Pass plain filenames inside that folder.

```powershell
$python = '.\.venv\Scripts\python.exe'
& $python -I -B run.py list
& $python -I -B run.py studio_windows
'{"pid":1234}' | & $python -I -B run.py read_process -
```

Replace `1234` with the project PID. Each command returns one JSON object. Check `ok` and `result.status`. If Studio needs input, follow the [dialog guide](DIALOGS.md).

## Workflow

| Task | Operations |
| --- | --- |
| Open or create | `open_studio`, `build_project` from STL, `select_workspace`, `close_studio` |
| Inspect, color, split or edit objects | [Object editing guide](OBJECTS.md) · `inspect_objects`, `edit_objects` |
| Full matrices, local coordinates and file utilities | `list_instances`, `list_parts`, `edit_placements`, `add_stl`, `remove_instance`, `transform_instance`, `arrange_plate`, `export_stl` |
| Configure | `search_presets`, `read_preset`, `inspect_templates`, `configure_project`, `set_project_filament` |
| Edit live | `select_process_mode`, `read_process`, `update_process`, `move_on_plate` in Prepare, `save_as`, `check_project` |
| Check material | On Device, use `inspect_device`, `read_ams`, `read_slot`, `check_slot`, `assign_filament`, `set_slot_color` |
| Review visible warnings | `inspect_viewport` captures the named Studio window. `inspect_preset_warning` shows the current preset prompt. `inspect_overhangs` locates horizontal downward faces above the bed. |
| Slice | `slice_plate`, `wait_for_event`, `read_slice`, `export_slice` |
| Start and stop an H2C print | [Print workflow](PRINTING.md) · `get_camera_snapshot`, `open_print_dialog`, `select_printer`, `read_print_dialog`, `set_ams_mapping`, `set_print_options`, `validate_print_job`, `send_print_job`, `verify_print_started`, `cancel_print_job` |

Read the current revision before editing. Review changes with `preview=true` where available. Repeat with `preview=false` to apply them. Recheck the result after interruptions. File edits and Save As require a new output name. Open trusted files only.

The server asks connected assistants to call `log_missing_feature` whenever a needed capability is missing. Each call appends a dated line to `Bambu-Studio-MCP-Feature-Log.md` in `BAMBU_PROJECTS`. Configure the same synced folder on each PC to share the log.

## Exact placements in saved projects

Start with `inspect_objects` for compact, paginated results. Use `edit_objects` to combine operations and preview their effects before saving a single copy. Use the lower-level placement tools below when you need full transformation matrices or parent-relative coordinates. Existing installs can update the locked dependencies with `./install.ps1 -SkipRegister`. Reconnect the stdio client after updating.

The geometry tools, `read_project` and `open_studio` accept an optional relative `folder` under `BAMBU_PROJECTS`. Keep file names separate from the folder. For a fast position check, set `include_bounds` to false on `list_instances`, then use the zero-based instance index with `list_parts`. Request bounds on `list_parts` to compare a negative part with the solid envelope. All coordinates refer to saved project space in millimetres. Origins can differ from bounding-box centres.

```powershell
$project = @{folder='Panels/2026';source='Panel.3mf'}
$query = $project + @{instance=0}
$report = $query | ConvertTo-Json | & $python -I -B run.py list_parts - | ConvertFrom-Json
if (-not $report.ok) { throw $report.error }
$report.result.parts | Format-Table part_id,name,subtype,world_position
```

For example, move instance 0 and place its cutter at an absolute XYZ origin in one new file. Replace the sample part ID and coordinates with values for your model.

```powershell
$batch = $project + @{
    output='Aligned.3mf'
    revision=$report.result.revision
    edits=@(
        @{instance=0;position=@(150,150,0)}
        @{instance=0;part_id=6;position=@(150,150,1.35);space='world'}
    )
}
$batch | ConvertTo-Json -Depth 6 | & $python -I -B run.py edit_placements -
```

The batch applies instance edits first. Part positions default to world space. Use `space="local"` for parent-relative positions. Each target accepts relative XYZ rotation in degrees and local XYZ scale factors. Direct parts can switch between `normal_part` and `negative_part`. Part edits reject shared objects. Editing rejects locked plates, separate assembly transforms, duplicate targets and stale revisions. Reopen the output, check the placement and slice again.

Large external mesh entries are streamed once per file per operation for bounds. For these entries rotated boxes can overestimate the envelope. Solid bounds exclude negative parts and modifiers and do not simulate boolean subtraction. The archive limits are 256 MiB compressed, 768 MiB expanded and 256 MiB expanded outside external meshes. Triangle export and overhang analysis retain their original limits.

## Live checks

Use the PID and exact title from `studio_windows` for `select_process_mode` (`Global` or `Objects`) and `inspect_device` (`Filament` or `Hotends` on Device > Status). These tools switch visible panels without assigning materials or changing hardware. The H2C rack report follows the numbered slots. The filament panel reports visible labels. Use `read_slice` after slicing to check actual filament colours, weights and `filament_map` when available. On H2C, 1 means left and 2 means right. Automatic grouping can change between slices.

## Limits

- Live process editing covers selected numeric controls across all five tabs. Preset changes and model transforms use saved copies. Material replacement requires a single unmixed filament and matching templates.
- Create, duplicate, update and delete local filament presets with Studio closed. Account presets are read-only. `restart_for_filament` requires a confirmed file for every open project and stops on unsaved work.
- `read_slot` and `check_slot` also work with read-only spools. AMS edits affect the selected printer. Check the physical spool first. Verify the AMS mapping in Studio's print dialog.
- Slices are local. Export copies the verified Studio output unchanged. Raw commands and machine script changes are unsupported.
- H2C submission supports a single PLA filament on plate 1, right 0.4 mm nozzle, textured PEI and AMS A2. A live camera review, current validation revision and explicit confirmation are required. The MCP assigns a unique job name for verification and targeted cancellation. See [Print workflow](PRINTING.md) for limitations and recovery.
- `read_job` inspects Device status. Legacy `control_job` requires a visible printer job ID, a supported control, a fresh revision and explicit confirmation. Its pause, resume and cancel actions remain untested on hardware. Use `cancel_print_job` for MCP submissions.

## Verify

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover
uv pip check --python .\.venv\Scripts\python.exe
```

The suite includes local project exports when Studio is installed. To measure process sharing, run `checks/desktop.py` with the bundled Codex executable path as its argument. It uses a temporary Codex home, two ephemeral threads and read-only Studio calls.
