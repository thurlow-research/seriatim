# Run the Pester tests under -Path and write each test's result to -Results as JSON, for
# tools/ci/pester_td.py (TD-slice-5 §9). Pester's own JUnit report joins block and test names
# with dots, so it can't say where an `It` name starts. A failed test, block or file throws,
# after the results are written.
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Path,
    [Parameter(Mandatory = $true)][string]$Results,
    # 'None' keeps an expected failure from annotating the job.
    [string]$CIFormat = 'Auto'
)

$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $env:RUNNER_TEMP 'Pester\Pester.psd1')
$config = New-PesterConfiguration
$config.Run.Path = $Path
$config.Run.PassThru = $true
$config.Output.Verbosity = 'Detailed'
$config.Output.CIFormat = $CIFormat
$run = Invoke-Pester -Configuration $config
if ($null -eq $run) { throw 'Pester returned no result' }

# `name` is the `It` name as written, before any <template> is expanded.
$cases = @(foreach ($test in $run.Tests) {
        [pscustomobject]@{
            name   = [string]$test.Name
            path   = [string]$test.ExpandedPath
            file   = [string]$test.ScriptBlock.File
            result = [string]$test.Result
        }
    })
ConvertTo-Json -InputObject $cases | Set-Content -LiteralPath $Results -Encoding UTF8
if ($run.Result -ne 'Passed') { throw "Pester run: $($run.Result)" }
