BeforeAll {
    $script:Deploy = Join-Path $PSScriptRoot '..\..\..\deploy\windows'
    Import-Module (Join-Path $script:Deploy 'common.psm1') -Force
    Import-Module (Join-Path $script:Deploy 'journal.psm1') -Force
    $script:Install = Join-Path $script:Deploy 'install.ps1'
    $script:Commit = 'a' * 40

    function Get-Sha([string]$Path) {
        return ((Get-SeriatimFileLine -Path $Path) -split ' ', 2)[0].ToLowerInvariant()
    }

    function New-File([string]$Path, [string]$Value = 'x') {
        $null = New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Path)
        Set-Content -LiteralPath $Path -Value $Value -Encoding ASCII
    }

    # Program Files, ProgramData and a clean checkout under $TestDrive. A test changes
    # $script:Fake and runs the installer again.
    function New-Node {
        $top = Join-Path $TestDrive ([guid]::NewGuid().ToString('N'))
        $programs = Join-Path $top 'programs'
        $checkout = Join-Path $programs 'src'
        foreach ($file in 'Git\cmd\git.exe', 'GitHub CLI\gh.exe', 'Python312\python.exe') {
            New-File (Join-Path $programs $file)
        }
        New-File (Join-Path $top 'vendor\ollama.exe')
        New-File (Join-Path $top 'nvidia-smi.exe')
        New-Item -ItemType Directory -Path (Join-Path $top 'models') | Out-Null
        # TEMP can be a short 8.3 name, which the installer's full paths are not.
        $top = [IO.Path]::GetFullPath($top)
        $programs = Join-Path $top 'programs'
        $checkout = Join-Path $programs 'src'
        $winsw = Join-Path $top 'winsw-download'
        New-File $winsw 'winsw'
        New-File (Join-Path $checkout 'deploy\windows\requirements.txt')
        New-File (Join-Path $checkout 'deploy\windows\winsw.sha256') (
            "$(Get-Sha $winsw)  v2.15.0  https://example.invalid/WinSW-x64.exe")
        $keys = Join-Path $top 'keys.json'
        New-File $keys ('[{"id": "gateway", "scope": "infer", "sha256": "' + ('0' * 64) + '"}]')

        $script:Fake = @{
            Top = $top; Programs = $programs; Checkout = $checkout; Data = Join-Path $top 'data'
            Winsw = $winsw; Calls = @(); Fail = ''; Status = ''; Head = $script:Commit
            Wheel = 'wheel'; Policy = @('Undefined', 'Undefined'); Marker = $true; Writable = ''
            Reparse = ''; Services = @{}; Probe = ''
            Arguments = @{
                Tag = 'v1.2.3'; KeysFile = $keys; GatewayAddress = '192.0.2.10'
                OllamaModels = Join-Path $top 'models'; OllamaDir = Join-Path $top 'vendor'
                Checkout = $checkout; ProgramFilesRoot = $programs; DataRoot = Join-Path $top 'data'
                NvidiaSmi = Join-Path $top 'nvidia-smi.exe'; ProbeSeconds = 1
            }
        }
    }

    function Invoke-Install {
        $arguments = $script:Fake.Arguments
        & $script:Install @arguments
    }

    function Invoke-FakeTool($FilePath, $Arguments) {
        $text = "$(Split-Path -Leaf $FilePath) $($Arguments -join ' ')"
        $script:Fake.Calls += $text
        $output = @()
        $code = 0
        if ($script:Fake.Fail -and $text -match $script:Fake.Fail) { $code = 1 }
        elseif ($text -match '^git\.exe .* status ') { $output = @($script:Fake.Status) }
        elseif ($text -match '^git\.exe .* rev-parse ') { $output = @($script:Fake.Head) }
        elseif ($text -match '^gh\.exe api ') {
            $output = @('{"object": {"type": "commit", "sha": "' + $script:Commit + '"}}')
        } elseif ($text -match '^gh\.exe release view ') {
            $output = @('{"isDraft": false, "isPrerelease": false}')
        } elseif ($text -match '^gh\.exe release download ') {
            $directory = $Arguments[[array]::IndexOf($Arguments, '--dir') + 1]
            $wheel = Join-Path $directory 'seriatim_node-1.2.3-py3-none-any.whl'
            New-File $wheel $script:Fake.Wheel
            $good = Join-Path $script:Fake.Top 'good.whl'
            New-File $good 'wheel'
            New-File (Join-Path $directory 'SHA256SUMS') "$(Get-Sha $good)  $(Split-Path -Leaf $wheel)"
        } elseif ($text -match '^git\.exe .* archive ') {
            # What the commit holds: the scripts of this repository.
            $tree = Join-Path $script:Fake.Top 'tree'
            New-Item -ItemType Directory -Force -Path "$tree\deploy\windows" | Out-Null
            Copy-Item -Path "$script:Deploy\*" -Destination "$tree\deploy\windows"
            Compress-Archive -Path "$tree\deploy" -DestinationPath (
                $Arguments[[array]::IndexOf($Arguments, '-o') + 1]) -Force
        } elseif ($text -match '^python\.exe -I -m venv ') {
            New-File (Join-Path $Arguments[-1] 'Scripts\python.exe')
        } elseif ($text -match ' install$' -and $FilePath -match 'seriatim-') {
            $script:Fake.Services[(Get-Item $FilePath).BaseName] = $true
        } elseif ($text -match ' uninstall$') {
            $script:Fake.Services.Remove((Get-Item $FilePath).BaseName)
        }
        return [pscustomobject]@{ ExitCode = $code; Output = $output }
    }
}

Describe 'install.ps1' {
    AfterEach {
        Remove-Item Env:GIT_CONFIG_GLOBAL -ErrorAction SilentlyContinue
    }
    BeforeEach {
        New-Node
        # No test changes the machine: every system call is a stub.
        Mock Test-SeriatimElevated { $true }
        Mock Get-SeriatimPolicyScope { $script:Fake.Policy }
        Mock Invoke-SeriatimTool { Invoke-FakeTool $FilePath $Arguments }
        Mock Save-SeriatimDownload { Copy-Item -LiteralPath $script:Fake.Winsw -Destination $Path }
        Mock Register-SeriatimTask { $script:Fake.Probe = $Arguments }
        Mock Start-SeriatimTask {
            if ($script:Fake.Marker -and $script:Fake.Probe -match '-Marker "([^"]+)"') {
                New-File $Matches[1] 'seriatim-task-probe'
            }
        }
        Mock Unregister-SeriatimTask { } -ModuleName journal
        Mock Unregister-SeriatimTask { }
        Mock Protect-SeriatimPath {
            if (-not $File) { New-Item -ItemType Directory -Force -Path $Path | Out-Null }
        }
        Mock Add-SeriatimAce { $script:Fake.Calls += "ace $Path $Account" }
        Mock Remove-SeriatimAce { $script:Fake.Calls += "unace $Path $Account" } -ModuleName journal
        Mock Get-SeriatimProcess { }
        Mock Get-SeriatimService {
            if ($script:Fake.Services.ContainsKey($Name)) { [pscustomobject]@{ Name = $Name; ProcessId = 0 } }
        }
        Mock Get-SeriatimService {
            if ($script:Fake.Services.ContainsKey($Name)) { [pscustomobject]@{ Name = $Name; ProcessId = 0 } }
        } -ModuleName journal
        Mock Invoke-SeriatimTool { Invoke-FakeTool $FilePath $Arguments } -ModuleName journal
        Mock Invoke-SeriatimProgram {
            $script:Fake.Calls += "init-state $($Environment['SERIATIM_NODE_CONFIG'])"
            [pscustomobject]@{ ExitCode = 0; Output = '' }
        }
        Mock Get-SeriatimAcl -ModuleName journal {
            $rules = @()
            if ($script:Fake.Writable -and $Path -eq $script:Fake.Writable) {
                $rules = @([pscustomobject]@{
                        Sid = 'S-1-5-32-545'; Mask = 0x2; Allow = $true; InheritOnly = $false })
            }
            [pscustomobject]@{
                ReparsePoint = $Path -eq $script:Fake.Reparse; Owner = 'S-1-5-32-544'; Rules = $rules
            }
        }
    }

    It '[WI2] undoes what phase 1 did and leaves the journal finished' {
        { Invoke-Install } | Should -Throw '*phase 2 is not implemented*'
        $root = Join-Path $script:Fake.Programs 'seriatim'
        Test-Path -LiteralPath $root | Should -BeFalse
        $script:Fake.Services.Count | Should -Be 0
        $journal = Get-Content -LiteralPath "$($script:Fake.Data)\journal\1.json" -Raw | ConvertFrom-Json
        $journal.status | Should -Be 'rolledback'
        @($journal.entries | Where-Object { $_.state -ne 'undone' }).Count | Should -Be 0
        @($script:Fake.Calls | Where-Object { $_ -like 'unace *' }).Count | Should -Be 1
        # Nothing that serves was touched: no start, no stop, no automatic start.
        $script:Fake.Calls -match '^sc\.exe (.*start= auto|(start|stop) )' | Should -BeNullOrEmpty
    }

    It '[WI2] registers both services manual, the sidecar disabled, before init-state' {
        { Invoke-Install } | Should -Throw '*phase 2*'
        $calls = @($script:Fake.Calls)
        $registered = $calls.IndexOf('seriatim-node.exe install')
        $registered | Should -BeGreaterThan -1
        $calls | Should -Contain 'sc.exe config seriatim-node start= disabled'
        $calls | Should -Contain 'sc.exe config seriatim-node obj= NT SERVICE\seriatim-node'
        $state = @($calls | Where-Object { $_ -like 'init-state *node.toml' })
        $state.Count | Should -Be 1
        $calls.IndexOf($state[0]) | Should -BeGreaterThan $registered
    }

    It '[WI2] stops at a failed registration and removes the first service' {
        $script:Fake.Fail = '^seriatim-node\.exe install'
        { Invoke-Install } | Should -Throw '*registering seriatim-node*'
        $script:Fake.Services.Count | Should -Be 0
        $script:Fake.Calls | Should -Contain 'seriatim-ollama.exe uninstall'
        Test-Path -LiteralPath (Join-Path $script:Fake.Programs 'seriatim') | Should -BeFalse
    }

    It '[WI2] refuses while an unfinished journal exists, changing nothing' {
        New-File "$($script:Fake.Data)\journal\1.json" '{"status": "open", "entries": []}'
        { Invoke-Install } | Should -Throw '*unfinished journal*'
        Test-Path -LiteralPath (Join-Path $script:Fake.Programs 'seriatim') | Should -BeFalse
    }

    It '[WI4] stops on <name> before anything is registered' -ForEach @(
        @{ name = 'a failed attestation'; key = 'Fail'; value = 'attestation verify'; message = '*attestation*' }
        @{ name = 'a wheel that differs from the checksum list'; key = 'Wheel'; value = 'other'; message = '*checksum*' }
        @{ name = 'a checkout at another commit'; key = 'Head'; value = 'b' * 40; message = '*not at the commit*' }
        @{ name = 'a changed checkout'; key = 'Status'; value = ' M deploy/windows/install.ps1'; message = '*changed or untracked*' }
    ) {
        $script:Fake[$key] = $value
        { Invoke-Install } | Should -Throw $message
        $script:Fake.Calls -match 'seriatim-\w+\.exe install' | Should -BeNullOrEmpty
        $script:Fake.Calls -match ' -m pip ' | Should -BeNullOrEmpty
    }

    It '[WI4] stops on a WinSW that differs from its pin' {
        Set-Content -LiteralPath $script:Fake.Winsw -Value 'tampered'
        Mock Save-SeriatimDownload { Set-Content -LiteralPath $Path -Value 'another file' }
        { Invoke-Install } | Should -Throw '*WinSW does not match*'
        Should -Invoke Register-SeriatimTask -Times 0
        $script:Fake.Calls -match 'seriatim-\w+\.exe install' | Should -BeNullOrEmpty
    }

    It '[WI4] installs wheels only, and stops when a dependency has none' {
        $script:Fake.Fail = '--only-binary'
        { Invoke-Install } | Should -Throw '*wheels only*'
        $pip = @($script:Fake.Calls -match ' -m pip ')
        $pip.Count | Should -Be 1
        $pip[0] | Should -BeLike '*--isolated install --require-hashes --only-binary :all: -r *requirements.txt'
        Should -Invoke Save-SeriatimDownload -Times 0
    }

    It '[WI4] refuses a checkout outside Program Files' {
        $script:Fake.Arguments.Checkout = Join-Path $script:Fake.Top 'vendor'
        { Invoke-Install } | Should -Throw '*is not under*'
        $script:Fake.Calls.Count | Should -Be 0
    }

    It '[WI4] refuses <name> that a non-administrator can write, running nothing' -ForEach @(
        @{ name = 'a checkout'; path = 'src\deploy\windows\requirements.txt' }
        @{ name = 'a directory above the checkout'; path = '' }
        @{ name = 'a git'; path = 'Git\cmd\git.exe' }
        @{ name = 'a gh'; path = 'GitHub CLI\gh.exe' }
        @{ name = 'a base Python'; path = 'Python312\python.exe' }
    ) {
        $script:Fake.Writable = if ($path) { Join-Path $script:Fake.Programs $path } else { $script:Fake.Programs }
        { Invoke-Install } | Should -Throw '*can be written by someone*'
        $script:Fake.Calls.Count | Should -Be 0
    }

    It '[WI4] refuses a reparse point in the checkout' {
        $script:Fake.Reparse = Join-Path $script:Fake.Checkout 'deploy'
        { Invoke-Install } | Should -Throw '*reparse point*'
        $script:Fake.Calls.Count | Should -Be 0
    }

    It "[WI4] reads no user's Git configuration" {
        Mock Invoke-SeriatimTool {
            if ($FilePath -like '*git.exe') { $script:Fake.Calls += "config=$env:GIT_CONFIG_GLOBAL" }
            Invoke-FakeTool $FilePath $Arguments
        }
        { Invoke-Install } | Should -Throw '*phase 2*'
        @($script:Fake.Calls -like 'config=*' | Sort-Object -Unique) | Should -Be 'config=NUL'
    }

    It '[WI4] [WI10] takes the task scripts from the commit, not the working files' {
        Set-Content -LiteralPath "$($script:Fake.Checkout)\deploy\windows\task-probe.ps1" -Value 'changed'
        Mock Start-SeriatimTask {
            $null = $script:Fake.Probe -match '-File "([^"]+)"'
            $script:Fake.Script = $Matches[1]
            $script:Fake.Content = Get-Content -LiteralPath $Matches[1] -Raw
            $null = $script:Fake.Probe -match '-Marker "([^"]+)"'
            New-File $Matches[1] 'seriatim-task-probe'
        }
        { Invoke-Install } | Should -Throw '*phase 2*'
        $script:Fake.Script | Should -BeLike '*\seriatim\staged\scripts\task-probe.ps1'
        $script:Fake.Content | Should -Not -BeLike 'changed*'
    }

    It '[WI10] stops when Group Policy sets <_>' -ForEach 'Restricted', 'AllSigned' {
        $script:Fake.Policy = @($_, 'Undefined')
        { Invoke-Install } | Should -Throw '*Group Policy*'
        $script:Fake.Calls.Count | Should -Be 0
    }

    It '[WI10] stops when the SYSTEM task writes no marker' {
        $script:Fake.Marker = $false
        { Invoke-Install } | Should -Throw '*SYSTEM task*'
        Should -Invoke Unregister-SeriatimTask
        $script:Fake.Calls -match 'seriatim-\w+\.exe install' | Should -BeNullOrEmpty
        Test-Path -LiteralPath (Join-Path $script:Fake.Programs 'seriatim') | Should -BeFalse
    }
}
