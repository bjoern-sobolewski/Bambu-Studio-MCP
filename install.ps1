[CmdletBinding()]
param(
    [string]$ProjectsDirectory = (Join-Path $HOME 'BambuProjects'),
    [switch]$SkipRegister
)

$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$launcher = Join-Path $PSScriptRoot 'run.py'
$requirements = Join-Path $PSScriptRoot 'requirements.txt'

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    & uv venv --python 3.13 (Join-Path $PSScriptRoot '.venv')
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the Python 3.13 environment.' }
}
& $python -I -c 'import sys; sys.exit(sys.version_info[:2] != (3, 13))'
if ($LASTEXITCODE -ne 0) { throw 'The existing .venv must use Python 3.13.' }
& uv pip sync --python $python --require-hashes --only-binary ':all:' $requirements
if ($LASTEXITCODE -ne 0) { throw 'Could not install the locked dependencies.' }
if ($SkipRegister) { return }

$projects = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ProjectsDirectory)
$previousCodexDirectory = $env:CODEX_HOME
$codexDirectory = if ($previousCodexDirectory) { $previousCodexDirectory } else { Join-Path $HOME '.codex' }
$config = Join-Path $codexDirectory 'config.toml'
$stagingDirectory = Join-Path ([System.IO.Path]::GetTempPath()) ('bambu-mcp-' + [guid]::NewGuid().ToString('N'))
$stagedConfig = Join-Path $stagingDirectory 'config.toml'
New-Item -ItemType Directory -Path $stagingDirectory | Out-Null
try {
    # Let Codex generate its registration, then add the stdio settings unavailable in mcp add.
    try {
        $env:CODEX_HOME = $stagingDirectory
        & codex mcp add bambu-studio --env "BAMBU_PROJECTS=$projects" -- $python -I -B -u -X utf8 $launcher | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Could not generate the Codex MCP registration.' }
    } finally {
        $env:CODEX_HOME = $previousCodexDirectory
    }

    @'
import json
from pathlib import Path
import sys
import tempfile
import tomllib

config, staged, working_directory = sys.argv[1:]
config_path = Path(config).resolve()
table = "[mcp_servers.bambu-studio]"
registration = Path(staged).read_text(encoding="utf-8")
settings = (
    f"cwd = {json.dumps(working_directory, ensure_ascii=False)}\n"
    "required = false\n"
    'env_vars = ["APPDATA", "LOCALAPPDATA", "ProgramFiles", "SystemRoot", "USERPROFILE"]'
)
registration = registration.replace(table, f"{table}\n{settings}", 1)
original = config_path.read_bytes() if config_path.exists() else b""
existing = tomllib.loads(original.decode("utf-8")).get("mcp_servers", {}).get("bambu-studio")
desired = tomllib.loads(registration)["mcp_servers"]["bambu-studio"]
if existing == desired:
    print("Bambu Studio MCP is already registered.")
    sys.exit(0)
if existing is not None:
    sys.exit("A different bambu-studio registration already exists. Review it before replacing it.")

updated = original + (b"\n\n" if original else b"") + registration.encode("utf-8")
tomllib.loads(updated.decode("utf-8"))
config_path.parent.mkdir(parents=True, exist_ok=True)
with tempfile.NamedTemporaryFile(dir=config_path.parent, delete=False) as pending:
    pending.write(updated)
    pending_path = Path(pending.name)
try:
    current = config_path.read_bytes() if config_path.exists() else b""
    if current != original:
        sys.exit("Codex configuration changed during registration. Run install.ps1 again.")
    pending_path.replace(config_path)
finally:
    pending_path.unlink(missing_ok=True)
print("Registered Bambu Studio MCP with Codex.")
'@ | & $python -I - $config $stagedConfig $PSScriptRoot
    if ($LASTEXITCODE -ne 0) { throw 'Could not register Bambu Studio MCP.' }
} finally {
    if (Test-Path -LiteralPath $stagedConfig) { Remove-Item -LiteralPath $stagedConfig }
    [System.IO.Directory]::Delete($stagingDirectory)
}
