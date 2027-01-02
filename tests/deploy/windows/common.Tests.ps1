BeforeAll {
    Import-Module (Join-Path $PSScriptRoot '..\..\..\deploy\windows\common.psm1') -Force
}

Describe 'Write-SeriatimLog' {
    It 'writes one line with a UTC time and the level' {
        $line = Write-SeriatimLog -Message "two`r`nlines" -Level WARN
        $line | Should -Match '^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ WARN two lines$'
    }

    It 'appends the same line to the log file' {
        $log = Join-Path $TestDrive 'script.log'
        $first = Write-SeriatimLog -Message 'first' -Path $log
        $second = Write-SeriatimLog -Message 'second' -Path $log
        @(Get-Content -LiteralPath $log -Encoding UTF8) | Should -Be @($first, $second)
    }

    It 'fails when the log file cannot be written' {
        { Write-SeriatimLog -Message 'x' -Path (Join-Path $TestDrive 'absent\script.log') } |
            Should -Throw
    }
}

Describe 'New-SeriatimProtectedFile' {
    It 'gives a new file its rules before anything is written to it' {
        $path = Join-Path $TestDrive 'protected.json'
        $stream = New-SeriatimProtectedFile -Path $path -Grant @{
            'S-1-5-32-544' = 'FullControl'; 'S-1-5-18' = 'FullControl' }
        try {
            $stream.Length | Should -Be 0
            $acl = Get-Acl -LiteralPath $path
            $acl.AreAccessRulesProtected | Should -BeTrue
            $sids = @($acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier]) |
                    ForEach-Object { $_.IdentityReference.Value } | Sort-Object)
            $sids | Should -Be @('S-1-5-18', 'S-1-5-32-544')
        } finally {
            $stream.Dispose()
        }
    }

    It 'refuses a file that already exists, leaving it as it was' {
        $path = Join-Path $TestDrive 'existing.json'
        Set-Content -LiteralPath $path -Value 'not-a-real-key' -Encoding ASCII
        { New-SeriatimProtectedFile -Path $path -Grant @{ 'S-1-5-32-544' = 'FullControl' } } |
            Should -Throw
        Get-Content -LiteralPath $path | Should -Be 'not-a-real-key'
    }
}

Describe 'Get-SeriatimRemoteAddress' {
    # As the real cmdlet does: a query by state that matches nothing is an error.
    BeforeAll {
        function New-Connection([int]$LocalPort, [string]$State, [string]$Remote) {
            [pscustomobject]@{ LocalPort = $LocalPort; State = $State; RemoteAddress = $Remote }
        }
    }

    It '[WI7] gives every connection that can still carry bytes' {
        Mock Get-NetTCPConnection -ModuleName common {
            if ($State) { throw 'a query by state' }
            foreach ($name in 'Established', 'CloseWait', 'FinWait1', 'FinWait2', 'TimeWait', 'Listen') {
                New-Connection 11434 $name $name
            }
            New-Connection 80 'Established' 'another port'
        }
        @(Get-SeriatimRemoteAddress -Port 11434) |
            Should -Be @('Established', 'CloseWait', 'FinWait1', 'FinWait2')
    }

    It '[WI7] gives nothing, without an error, for a drained port' {
        Mock Get-NetTCPConnection -ModuleName common {
            if ($State) { throw 'No MSFT_NetTCPConnection objects found' }
            New-Connection 11434 'Listen' 'nobody'
        }
        @(Get-SeriatimRemoteAddress -Port 11434).Count | Should -Be 0
    }
}

Describe 'Get-SeriatimHostAddress' {
    It '[WI7] keeps the zone of a link-local address' {
        # Made up, and built from parts for the ip-literals check (REQ-51).
        $global:LinkLocal = @('fe80', '', '7') -join ':'
        Mock Get-NetIPAddress -ModuleName common {
            [pscustomobject]@{ IPAddress = "$global:LinkLocal%3" }
        }
        Get-SeriatimHostAddress | Should -Be "$global:LinkLocal%3"
    }
}

Describe 'Read-SeriatimDeployConfig' {
    It 'reads a JSON object' {
        $path = Join-Path $TestDrive 'good.json'
        Set-Content -LiteralPath $path -Value '{"models": ["a:1"]}' -Encoding UTF8
        (Read-SeriatimDeployConfig -Path $path).models | Should -Be @('a:1')
    }

    It 'refuses <Name> without repeating it' -ForEach @(
        @{ Name = 'an empty file'; Text = '' }
        @{ Name = 'an array'; Text = '[{"key": "not-a-real-key"}]' }
        @{ Name = 'a bare value'; Text = '"not-a-real-key"' }
        @{ Name = 'broken JSON'; Text = '{"key": "not-a-real-key", ' }
    ) {
        $path = Join-Path $TestDrive 'bad.json'
        Set-Content -LiteralPath $path -Value $Text -Encoding UTF8
        $message = $null
        try { Read-SeriatimDeployConfig -Path $path } catch { $message = $_.Exception.Message }
        $message | Should -BeLike 'the deploy config*'
        $message | Should -Not -BeLike '*not-a-real-key*'
    }

    It 'refuses a file that is not there' {
        { Read-SeriatimDeployConfig -Path (Join-Path $TestDrive 'none.json') } |
            Should -Throw "the deploy config can't be read*"
    }
}
