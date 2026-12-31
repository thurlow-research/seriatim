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

Describe 'the acceptance probe' {
    # Removed before review: shows that a failing Pester test turns `test` red (#686).
    It 'fails on purpose' {
        $true | Should -BeFalse
    }
}
