BeforeAll {
    $script:probe = Join-Path $PSScriptRoot '..\..\..\deploy\windows\task-probe.ps1'

    function Invoke-Probe {
        # Run as TD-slice-5 §7 runs a script, and return the exit code.
        param([string]$Marker)
        $arguments = '-NoProfile -ExecutionPolicy Bypass -File "{0}" -Marker "{1}"' -f
            $script:probe, $Marker
        $process = Start-Process -FilePath 'powershell.exe' -ArgumentList $arguments -Wait -PassThru `
            -NoNewWindow -RedirectStandardError (Join-Path $TestDrive 'probe.err')
        return $process.ExitCode
    }
}

Describe 'task-probe.ps1' {
    It 'writes the marker and exits 0' {
        $marker = Join-Path $TestDrive 'a marker'
        Invoke-Probe -Marker $marker | Should -Be 0
        Get-Content -LiteralPath $marker | Should -Be 'seriatim-task-probe'
    }

    It 'exits non-zero when the marker cannot be written' {
        Invoke-Probe -Marker (Join-Path $TestDrive 'absent\marker') | Should -Not -Be 0
    }
}
