# What a WinSW service launches (TD-slice-5 §1, §6). It records the settings files the service
# is about to read, for the local-only check, and then runs the program that the service's XML
# names in SERIATIM_PROGRAM. A record that can't be written stops the start.
# Windows PowerShell 5.1.
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][ValidateSet('seriatim-ollama', 'seriatim-node')][string]$Service,
    # The install directory (%ProgramFiles%\seriatim): by default, the one above this script's.
    [string]$Root,
    # The data directory (%ProgramData%\seriatim).
    [string]$DataRoot
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSScriptRoot 'common.psm1')

# $PSScriptRoot is empty in a parameter's default under `powershell -File` on 5.1.
if (-not $Root) { $Root = Split-Path -Parent $PSScriptRoot }
if (-not $DataRoot) { $DataRoot = Join-Path $env:ProgramData 'seriatim' }

# The check builds these paths the same way, and compares them as text.
$files = @(Join-Path $Root "winsw\$Service.xml")
if ($Service -eq 'seriatim-node') {
    if (-not $env:SERIATIM_NODE_CONFIG) { throw 'SERIATIM_NODE_CONFIG is not set' }
    $files += $env:SERIATIM_NODE_CONFIG
    $arguments = '-m seriatim_node'
} else {
    $arguments = 'serve'
}
if (-not $env:SERIATIM_PROGRAM) { throw 'SERIATIM_PROGRAM is not set' }

Write-SeriatimLoadedRecord -Record (Join-Path $DataRoot "logs\$Service\loaded") -Files $files

# Not the call operator, which would pass the program's output through this session. With no
# redirection the program writes straight to the handles WinSW logs.
$info = New-Object System.Diagnostics.ProcessStartInfo
$info.FileName = $env:SERIATIM_PROGRAM
$info.Arguments = $arguments
$info.UseShellExecute = $false
$process = [System.Diagnostics.Process]::Start($info)
$process.WaitForExit()
exit $process.ExitCode
