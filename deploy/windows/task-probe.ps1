# Write a marker file, so that install.ps1 can prove that a SYSTEM task can run a script
# (TD-slice-5 §4 step 5). It runs as §7 runs every script. Windows PowerShell 5.1.
[CmdletBinding()]
param([Parameter(Mandatory = $true)][string]$Marker)

$ErrorActionPreference = 'Stop'
Set-Content -LiteralPath $Marker -Value 'seriatim-task-probe' -Encoding ASCII
