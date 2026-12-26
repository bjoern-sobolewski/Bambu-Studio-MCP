# Printing one plate on a Bambu H2C

The MCP uses the installed Windows Bambu Studio client. No CUA, OCR engine, MakerWorld integration or printer credentials are required. Reconnect the stdio client after updating the server.

## Supported setup

Use English Studio 2.9.2.65 at 100% scaling. The tested layout uses the dark theme and a single printer named `Bambu H2C`. On Device > Status select this printer and the Filament panel. Confirm the physical spool, nozzle and plate. Keep Studio restored and avoid manual input during each action.

The supported job is plate 1, a single PLA filament, right 0.4 mm nozzle, AMS A2 and textured PEI. Use one completed slice in the Studio process. For a saved sliced 3MF, launch the trusted file with `open_studio` from the configured projects folder. The adapter compares the extracted plate against the launched archive. Unresolved preset or script warnings still require [review](DIALOGS.md).

## MCP sequence

Use the current PID from `studio_windows` on every call. Replace the sample PID below. Keep the same Studio process throughout.

| Tool | Example arguments or step |
| --- | --- |
| `get_camera_snapshot` | `{"pid":1234}` returns a live PNG and a `snapshot_id`. Inspect the plate visually. Stop if anything is present or the view is unclear. The adapter does not infer that the bed is clear. |
| `open_print_dialog` | `{"pid":1234,"plate":1}` checks Device status and AMS before switching to Preview and opening Print plate. Check the job name, slice, material and advisories. |
| `select_printer` | `{"pid":1234,"printer":"Bambu H2C"}`. Selecting a printer can reset options. |
| `set_ams_mapping` | `{"pid":1234,"ams_mapping":{"1":"A2"}}` changes the print dialog only. |
| `set_print_options` | `{"pid":1234,"bed_leveling":true,"flow_calibration":true,"timelapse":false}`. Studio can remember these options. Nozzle offset remains unchanged. |
| `read_print_dialog` | `{"pid":1234}` reads the displayed settings, grouping, time, weight and warnings. An unrecognized slot is returned as null and blocks submission. |
| `validate_print_job` | `{"pid":1234}`. Proceed only with `status=ready`. Review the returned information before requesting confirmation. |
| `send_print_job` | Only after explicit user approval pass `{"pid":1234,"revision":"<validation revision>","snapshot_id":"<reviewed image ID>","plate_clear":true,"confirmed":true}`. This physically starts a print. |
| `verify_print_started` | `{"pid":1234,"job_id":"<MCP job ID>","timeout_seconds":10}`. Checks the matching name and active Stop control on Device. A start can mean preparation at layer zero. |
| `cancel_print_job` | After explicit approval pass `{"pid":1234,"job_id":"<MCP job ID>","confirmed":true}`. The adapter rechecks the same active job immediately before confirming the stop. |

## Warnings and recovery

- A printer or filament warning, unknown layout, incompatible material, changed job or disabled Send stops the workflow. Review any `Pre-print check` in Studio. The MCP cannot detect warnings previously suppressed in Studio or inspect physical conditions outside the camera view.
- HMS advisories block validation by default. Only the known rod and rail maintenance reminders and a low video storage advisory with timelapse off can be reviewed. After explicit user approval for this job, repeat validation with the exact approved strings in `reviewed_advisories`. This does not suppress Studio warnings. New or unrelated conditions remain blocking.
- The snapshot expires after 120 seconds. Close the print dialog without sending and repeat from the camera if necessary. Device status is sampled before opening the dialog. Studio's current Send availability and warning controls are checked during validation and immediately before dispatch.
- The `job_id` is an MCP-generated name assigned in the dialog. Studio does not expose a firmware job ID on this H2C status page. If the printer changes the displayed name, automatic verification and cancellation cannot establish identity. Inspect Device directly.
- A response of `unverified`, `input_required`, timeout or lost connection can follow a successful upload. **Never send again automatically.** Check the same job ID with `verify_print_started` and inspect Device. A cancellation response of `cancel_requested` still needs verification. `canceled` indicates Studio reported cancellation. Wait for all motion to stop before handling the plate.
- The server reserves each slice SHA-256 before Send in `%LOCALAPPDATA%\BambuStudioMCP\prints`. A second process or a restarted server on this Windows account cannot dispatch identical G-code again, including after a cancellation. A deliberate new print requires a different slice. The record is local to this account and PC. Submissions from other PCs and manual actions are outside its scope.

## Implementation notes

The AMS inventory comes from the Filament WebView accessibility tree. The dialog uses native window handles for the printer combo, the AMS tile, switches, Send and Stop. Studio paints some values without accessible text. The adapter checks small rendered regions for the Device printer name, A1/A2 and the selected options. A layout or theme change can require new checks.

A live H2C test verified image retrieval, the selected printer, A1 to A2 reassignment, both calibrations enabled, timelapse off, single dispatch, matching active status and automatic cancellation at layer zero. Switching between multiple connected printers was not exercised. Unit tests use simulated controls and do not send prints.
