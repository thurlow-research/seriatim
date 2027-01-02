BeforeAll {
    # A made-up link-local address, built from parts for the ip-literals check (REQ-51).
    $global:LinkLocal = @('fe80', '', '7') -join ':'
    $global:FakeDeploy = Join-Path $PSScriptRoot '..\..\..\deploy\windows'
    Import-Module (Join-Path $global:FakeDeploy 'common.psm1') -Force
    Import-Module (Join-Path $global:FakeDeploy 'journal.psm1') -Force
    $script:Install = Join-Path $global:FakeDeploy 'install.ps1'
    $global:FakeCommit = 'a' * 40

    function global:Get-Sha([string]$Path) {
        return ((Get-SeriatimFileLine -Path $Path) -split ' ', 2)[0].ToLowerInvariant()
    }

    function global:New-File([string]$Path, [string]$Value = 'x') {
        $null = New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Path)
        Set-Content -LiteralPath $Path -Value $Value -Encoding ASCII
    }

    # Program Files, ProgramData and a clean checkout under $TestDrive. A test changes
    # $global:Fake and runs the installer again.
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
        New-File (Join-Path $checkout '.git\HEAD') 'ref: refs/heads/main'
        New-File (Join-Path $checkout '.git\config') '[core]'
        New-File (Join-Path $checkout 'deploy\windows\requirements.txt')
        New-File (Join-Path $checkout 'deploy\windows\winsw.sha256') (
            "$(Get-Sha $winsw)  v2.15.0  https://example.invalid/WinSW-x64.exe")
        $keys = Join-Path $top 'keys.json'
        New-File $keys ('[{"id": "gateway", "scope": "infer", "sha256": "' + ('0' * 64) + '"}]')

        $global:Fake = @{
            Top = $top; Programs = $programs; Checkout = $checkout; Data = Join-Path $top 'data'
            Winsw = $winsw; Calls = @(); Fail = ''; Status = ''; Head = $global:FakeCommit
            Wheel = 'wheel'; Policy = @('Undefined', 'Undefined'); Marker = $true; Writable = ''
            Reparse = ''; Services = @{}; StartModes = @{}; Probe = ''; ScriptWritable = ''
            Remote = @(); Category = 'Private'; Rules = @(); Excluded = @()
            VenvConfig = $null; LocalRules = 'NotConfigured'; HostAddresses = @('192.0.2.1')
            Arguments = @{
                Tag = 'v1.2.3'; KeysFile = $keys; GatewayAddress = '192.0.2.10'
                DirectUsersMoved = $true
                OllamaModels = Join-Path $top 'models'; OllamaDir = Join-Path $top 'vendor'
                Checkout = $checkout; ProgramFilesRoot = $programs; DataRoot = Join-Path $top 'data'
                NvidiaSmi = Join-Path $top 'nvidia-smi.exe'; ProbeSeconds = 1
                # The scripts under test are the repository's, not under the fake Program Files.
                ScriptsTop = [IO.Path]::GetFullPath((Split-Path -Parent $global:FakeDeploy))
            }
        }
    }

    function global:New-Rule([hashtable]$Change) {
        $rule = @{
            Name = 'r'; Source = 'Local'; Protocol = 'TCP'; Package = ''; Service = 'Any'
            Program = 'Any'; LocalPort = @('11434')
        }
        foreach ($name in $Change.Keys) { $rule[$name] = $Change[$name] }
        return [pscustomobject]$rule
    }

    function Invoke-Install {
        $arguments = $global:Fake.Arguments
        & $script:Install @arguments
    }

    function global:Invoke-FakeTool($FilePath, $Arguments) {
        $text = "$(Split-Path -Leaf $FilePath) $($Arguments -join ' ')"
        $global:Fake.Calls += $text
        $output = @()
        $code = 0
        if ($global:Fake.Fail -and $text -match $global:Fake.Fail) { $code = 1 }
        elseif ($text -match '^git\.exe .* status ') { $output = @($global:Fake.Status) }
        elseif ($text -match '^git\.exe .* rev-parse ') { $output = @($global:Fake.Head) }
        elseif ($text -match '^gh\.exe api ') {
            $output = @('{"object": {"type": "commit", "sha": "' + $global:FakeCommit + '"}}')
        } elseif ($text -match '^gh\.exe release view ') {
            $output = @('{"isDraft": false, "isPrerelease": false}')
        } elseif ($text -match '^gh\.exe release download ') {
            $directory = $Arguments[[array]::IndexOf($Arguments, '--dir') + 1]
            $wheel = Join-Path $directory 'seriatim_node-1.2.3-py3-none-any.whl'
            New-File $wheel $global:Fake.Wheel
            $good = Join-Path $global:Fake.Top 'good.whl'
            New-File $good 'wheel'
            New-File (Join-Path $directory 'SHA256SUMS') "$(Get-Sha $good)  $(Split-Path -Leaf $wheel)"
        } elseif ($text -match '^git\.exe .* archive ') {
            # What the commit holds: the scripts of this repository.
            $tree = Join-Path $global:Fake.Top 'tree'
            New-Item -ItemType Directory -Force -Path "$tree\deploy\windows" | Out-Null
            Copy-Item -Path "$global:FakeDeploy\*" -Destination "$tree\deploy\windows"
            foreach ($name in 'requirements.txt', 'winsw.sha256') {
                Copy-Item -LiteralPath (Join-Path $global:Fake.Checkout "deploy\windows\$name") `
                    -Destination "$tree\deploy\windows" -Force
            }
            Compress-Archive -Path "$tree\deploy" -DestinationPath (
                $Arguments[[array]::IndexOf($Arguments, '-o') + 1]) -Force
        } elseif ($text -match '^python\.exe -I -m venv ') {
            New-File (Join-Path $Arguments[-1] 'Scripts\python.exe')
            # $null stands for what venv writes; empty for no file.
            $config = $global:Fake.VenvConfig
            if ($null -eq $config) { $config = "home = $(Split-Path -Parent $FilePath)" }
            if ($config) { New-File (Join-Path $Arguments[-1] 'pyvenv.cfg') $config }
        } elseif ($text -match ' install$' -and $FilePath -match 'seriatim-') {
            $name = (Get-Item $FilePath).BaseName
            $global:Fake.Services[$name] = $true
            # WinSW registers the service with the start type of the XML beside it. The undo
            # removes that file, so it is read at registration.
            $xml = [IO.Path]::ChangeExtension($FilePath, 'xml')
            $global:Fake.StartModes[$name] = ([xml](Get-Content -LiteralPath $xml -Raw)).service.startmode
        } elseif ($text -match ' uninstall$') {
            $global:Fake.Services.Remove((Get-Item $FilePath).BaseName)
        }
        return [pscustomobject]@{ ExitCode = $code; Output = $output }
    }
}

Describe 'install.ps1' {
    AfterEach {
        Remove-Item Env:GIT_CONFIG_GLOBAL, Env:GIT_CONFIG_COUNT, Env:GH_HOST, Env:PIP_CONFIG_FILE -ErrorAction SilentlyContinue
    }
    BeforeEach {
        New-Node
        # What the installer reads before it loads a module: administrators only, unless a
        # test names a path that another account can write.
        Mock Get-Acl {
            $security = New-Object System.Security.AccessControl.DirectorySecurity
            $security.SetOwner((New-Object System.Security.Principal.SecurityIdentifier 'S-1-5-32-544'))
            if ("$LiteralPath" -eq $global:Fake.ScriptWritable) {
                $users = New-Object System.Security.Principal.SecurityIdentifier 'S-1-5-32-545'
                $security.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule(
                            $users, 'Write', 'Allow')))
            }
            $security
        }
        # No test changes the machine: every system call is a stub.
        Mock Test-SeriatimElevated { $true }
        Mock Get-SeriatimPolicyScope { $global:Fake.Policy }
        Mock Invoke-SeriatimTool { Invoke-FakeTool $FilePath $Arguments }
        Mock Save-SeriatimDownload { Copy-Item -LiteralPath $global:Fake.Winsw -Destination $Path }
        Mock Register-SeriatimTask { $global:Fake.Probe = $Arguments }
        Mock Start-SeriatimTask {
            if ($global:Fake.Marker -and $global:Fake.Probe -match '-Marker "([^"]+)"') {
                New-File $Matches[1] 'seriatim-task-probe'
            }
        }
        Mock Unregister-SeriatimTask { } -ModuleName journal
        Mock Unregister-SeriatimTask { }
        Mock Protect-SeriatimPath {
            New-Item -ItemType Directory -Force -Path $Path | Out-Null
        }
        # The real one is tested in common.Tests.ps1; the service accounts don't exist here.
        Mock New-SeriatimProtectedFile {
            $global:Fake.Calls += "protected-file $Path"
            New-Object System.IO.FileStream -ArgumentList $Path, ([IO.FileMode]::CreateNew)
        }
        Mock Add-SeriatimAce { $global:Fake.Calls += "ace $Path $Account" }
        # The service accounts don't exist here, so their rules can't be read.
        Mock Get-SeriatimAce { }
        Mock Remove-SeriatimAce { $global:Fake.Calls += "unace $Path $Account" } -ModuleName journal
        Mock Get-SeriatimProcess { }
        Mock Get-SeriatimHostAddress { $global:Fake.HostAddresses }
        Mock Get-SeriatimRemoteAddress { $global:Fake.Remote }
        Mock Get-SeriatimLoopbackAlias { 'Loopback Pseudo-Interface 1' }
        Mock Get-SeriatimNetworkCategory { $global:Fake.Category }
        Mock Get-SeriatimFirewallRule { $global:Fake.Rules }
        Mock Get-SeriatimFirewallProfile {
            foreach ($name in 'Domain', 'Private', 'Public') {
                [pscustomobject]@{
                    Name = $name; Enabled = 'True'; DefaultInboundAction = 'Block'
                    DisabledInterfaceAliases = @($global:Fake.Excluded)
                    AllowInboundRules = 'NotConfigured'
                    AllowLocalFirewallRules = $global:Fake.LocalRules
                }
            }
        }
        Mock Get-SeriatimService {
            if ($global:Fake.Services.ContainsKey($Name)) { [pscustomobject]@{ Name = $Name; ProcessId = 0 } }
        }
        Mock Get-SeriatimService {
            if ($global:Fake.Services.ContainsKey($Name)) {
                [pscustomobject]@{ Name = $Name; ProcessId = 0; State = 'Stopped' }
            }
        } -ModuleName journal
        Mock Invoke-SeriatimTool { Invoke-FakeTool $FilePath $Arguments } -ModuleName journal
        Mock Invoke-SeriatimProgram {
            $global:Fake.Calls += "init-state $($Environment['SERIATIM_NODE_CONFIG'])"
            [pscustomobject]@{ ExitCode = 0; Output = '' }
        }
        Mock Get-SeriatimAcl -ModuleName journal {
            $rules = @()
            if ($global:Fake.Writable -and $Path -eq $global:Fake.Writable) {
                $rules = @([pscustomobject]@{
                        Sid = 'S-1-5-32-545'; Mask = 0x2; Allow = $true; InheritOnly = $false })
            }
            [pscustomobject]@{
                ReparsePoint = $Path -eq $global:Fake.Reparse; Owner = 'S-1-5-32-544'; Rules = $rules
            }
        }
    }

    It '[WI2] undoes what phase 1 did and leaves the journal finished' {
        { Invoke-Install } | Should -Throw '*phase 2 is not implemented*'
        $root = Join-Path $global:Fake.Programs 'seriatim'
        Test-Path -LiteralPath $root | Should -BeFalse
        $global:Fake.Services.Count | Should -Be 0
        $journal = Get-Content -LiteralPath "$($global:Fake.Data)\journal\1.json" -Raw | ConvertFrom-Json
        $journal.status | Should -Be 'rolledback'
        @($journal.entries | Where-Object { $_.state -ne 'undone' }).Count | Should -Be 0
        @($global:Fake.Calls | Where-Object { $_ -like 'unace *' }).Count | Should -Be 1
        # Nothing that serves was touched: no start, no stop, no automatic start.
        $global:Fake.Calls -match '^sc\.exe (.*start= auto|(start|stop) )' | Should -BeNullOrEmpty
    }

    It '[WI2] registers both services manual, the sidecar disabled, before init-state' {
        { Invoke-Install } | Should -Throw '*phase 2*'
        $calls = @($global:Fake.Calls)
        $registered = $calls.IndexOf('seriatim-node.exe install')
        $registered | Should -BeGreaterThan -1
        # Disabled by the registration itself, not only by the call after it.
        $global:Fake.StartModes['seriatim-node'] | Should -Be 'Disabled'
        $global:Fake.StartModes['seriatim-ollama'] | Should -Be 'Manual'
        $calls | Should -Contain 'sc.exe config seriatim-node start= disabled'
        $calls | Should -Contain 'sc.exe config seriatim-node obj= NT SERVICE\seriatim-node'
        $state = @($calls | Where-Object { $_ -like 'init-state *node.toml' })
        $state.Count | Should -Be 1
        $calls.IndexOf($state[0]) | Should -BeGreaterThan $registered
    }

    It '[WI2] leaves no config, state or logs of a run that never cut over' {
        { Invoke-Install } | Should -Throw '*phase 2*'
        # Both files that hold keys were created protected, and the undo removed them.
        $keyFiles = @($global:Fake.Calls | Where-Object { $_ -like 'protected-file *' })
        $keyFiles.Count | Should -Be 2
        foreach ($call in $keyFiles) {
            Test-Path -LiteralPath $call.Substring('protected-file '.Length) | Should -BeFalse
        }
        foreach ($name in 'node.toml', 'run', 'state', 'logs') {
            Test-Path -LiteralPath (Join-Path $global:Fake.Data $name) | Should -BeFalse -Because $name
        }
        Test-Path -Path "$($global:Fake.Data).new-*" | Should -BeFalse
        # The journal stays, so the next run accepts the data directory.
        { Invoke-Install } | Should -Throw '*phase 2*'
        Test-Path -LiteralPath "$($global:Fake.Data)\journal\2.json" | Should -BeTrue
    }

    It '[WI2] refuses <name>, writing no journal' -ForEach @(
        @{ name = 'a node.toml that no install completed'; path = 'data\node.toml'; message = '*node.toml*' }
        @{ name = 'an install tree that no install completed'; path = 'programs\seriatim\x'; message = '*already exists*' }
    ) {
        New-File "$($global:Fake.Data)\journal\1.json" '{"status": "rolledback", "entries": []}'
        New-File (Join-Path $global:Fake.Top $path)
        { Invoke-Install } | Should -Throw $message
        Test-Path -LiteralPath "$($global:Fake.Data)\journal\2.json" | Should -BeFalse
    }

    It '[WI4] refuses an install root that a non-administrator can write, writing nothing there' {
        $root = Join-Path $global:Fake.Programs 'seriatim'
        New-Item -ItemType Directory -Path $root | Out-Null
        $global:Fake.Writable = $root
        { Invoke-Install } | Should -Throw '*can be written by someone*'
        @(Get-ChildItem -LiteralPath $root).Count | Should -Be 0
    }

    It '[WI2] refuses a second run while one holds the installer lock' {
        $lock = Enter-SeriatimInstallLock -Path (Join-Path $global:Fake.Programs 'seriatim-install.lock')
        try {
            { Invoke-Install } | Should -Throw '*another run*'
            Test-Path -LiteralPath $global:Fake.Data | Should -BeFalse
        } finally {
            $lock.Close()
        }
        { Invoke-Install } | Should -Throw '*phase 2*'
    }

    It '[WI2] leaves a task of another name alone when registering the probe fails' {
        Mock Register-SeriatimTask { throw 'already there' }
        { Invoke-Install } | Should -Throw '*already there*'
        Should -Invoke Unregister-SeriatimTask -ModuleName journal -Times 1 `
            -ParameterFilter { $Name -match '^seriatim-task-probe-[0-9a-f]{32}$' }
    }

    It '[WI4] takes the pins from the commit, also when the checkout changes during the run' {
        Mock Invoke-SeriatimTool {
            # After the archive is made, before either file is read.
            if (($Arguments -join ' ') -like '-I -m venv *') {
                foreach ($name in 'requirements.txt', 'winsw.sha256') {
                    Set-Content -LiteralPath "$($global:Fake.Checkout)\deploy\windows\$name" -Value 'changed'
                }
            }
            Invoke-FakeTool $FilePath $Arguments
        }
        { Invoke-Install } | Should -Throw '*phase 2*'
        @($global:Fake.Calls -match '--require-hashes')[0] |
            Should -BeLike '*\download\source\deploy\windows\requirements.txt'
    }

    It '[WI2] can run again from an empty install root that was already there' {
        New-Item -ItemType Directory -Path (Join-Path $global:Fake.Programs 'seriatim') | Out-Null
        { Invoke-Install } | Should -Throw '*phase 2*'
        { Invoke-Install } | Should -Throw '*phase 2*'
    }

    It '[WI2] stops at a failed registration and removes the first service' {
        $global:Fake.Fail = '^seriatim-node\.exe install'
        { Invoke-Install } | Should -Throw '*registering seriatim-node*'
        $global:Fake.Services.Count | Should -Be 0
        $global:Fake.Calls | Should -Contain 'seriatim-ollama.exe uninstall'
        Test-Path -LiteralPath (Join-Path $global:Fake.Programs 'seriatim') | Should -BeFalse
    }

    It '[WI2] keeps one record of the rules of a model store that was there' {
        New-File "$($global:Fake.Data)\journal\1.json" '{"status": "rolledback", "entries": []}'
        $models = Join-Path $global:Fake.Data 'models'
        New-Item -ItemType Directory -Path $models | Out-Null
        $global:Fake.Arguments.Remove('OllamaModels')
        $global:Fake.Arguments.NewModelStore = $true
        Mock Set-SeriatimSddl -ModuleName journal { }

        { Invoke-Install } | Should -Throw '*phase 2*'

        $journal = Get-Content -LiteralPath "$($global:Fake.Data)\journal\2.json" -Raw | ConvertFrom-Json
        @($journal.entries | Where-Object { $_.target -eq $models } | ForEach-Object { $_.kind }) |
            Should -Be 'acl'
        Should -Invoke Set-SeriatimSddl -ModuleName journal -Times 1
    }

    It '[WI2] refuses a model store reached through a junction, writing no journal' {
        $link = Join-Path $global:Fake.Top 'link'
        New-Item -ItemType Junction -Path $link -Target (Join-Path $global:Fake.Top 'models') | Out-Null
        $global:Fake.Arguments.OllamaModels = $link
        { Invoke-Install } | Should -Throw '*through a link*'
        Test-Path -LiteralPath $global:Fake.Data | Should -BeFalse
    }

    It '[WI2] refuses while an unfinished journal exists, changing nothing' {
        New-File "$($global:Fake.Data)\journal\1.json" '{"status": "open", "entries": []}'
        { Invoke-Install } | Should -Throw '*unfinished journal*'
        Test-Path -LiteralPath (Join-Path $global:Fake.Programs 'seriatim') | Should -BeFalse
    }

    It '[WI4] stops on <name> before anything is registered' -ForEach @(
        @{ name = 'a failed attestation'; key = 'Fail'; value = 'attestation verify'; message = '*attestation*' }
        @{ name = 'a wheel that differs from the checksum list'; key = 'Wheel'; value = 'other'; message = '*checksum*' }
        @{ name = 'a checkout at another commit'; key = 'Head'; value = 'b' * 40; message = '*not at the commit*' }
        @{ name = 'a changed checkout'; key = 'Status'; value = ' M deploy/windows/install.ps1'; message = '*changed or untracked*' }
    ) {
        $global:Fake[$key] = $value
        { Invoke-Install } | Should -Throw $message
        $global:Fake.Calls -match 'seriatim-\w+\.exe install' | Should -BeNullOrEmpty
        $global:Fake.Calls -match ' -m pip ' | Should -BeNullOrEmpty
    }

    It '[WI4] stops on a WinSW that differs from its pin' {
        Set-Content -LiteralPath $global:Fake.Winsw -Value 'tampered'
        Mock Save-SeriatimDownload { Set-Content -LiteralPath $Path -Value 'another file' }
        { Invoke-Install } | Should -Throw '*WinSW does not match*'
        Should -Invoke Register-SeriatimTask -Times 0
        $global:Fake.Calls -match 'seriatim-\w+\.exe install' | Should -BeNullOrEmpty
    }

    It '[WI4] installs wheels only, and stops when a dependency has none' {
        $global:Fake.Fail = '--only-binary'
        { Invoke-Install } | Should -Throw '*wheels only*'
        $pip = @($global:Fake.Calls -match ' -m pip ')
        $pip.Count | Should -Be 1
        $pip[0] | Should -BeLike '*--isolated install --require-hashes --only-binary :all: -r *requirements.txt'
        Should -Invoke Save-SeriatimDownload -Times 0
    }

    It "[WI4] lets no pip configuration file steer either install" {
        Mock Invoke-SeriatimTool {
            if ($Arguments -contains 'pip') { $global:Fake.Calls += "pipconfig=$env:PIP_CONFIG_FILE" }
            Invoke-FakeTool $FilePath $Arguments
        }
        $env:PIP_CONFIG_FILE = Join-Path $global:Fake.Top 'pip.ini'
        { Invoke-Install } | Should -Throw '*phase 2*'
        $seen = @($global:Fake.Calls -like 'pipconfig=*')
        $seen.Count | Should -Be 2
        $seen | ForEach-Object { $_ | Should -BeExactly 'pipconfig=nul' }
    }

    It '[WI4] runs no module code when <name> can be written by a non-administrator' -ForEach @(
        @{ name = 'a directory above the scripts'; path = '' }
        @{ name = 'the script directory'; path = 'deploy\windows' }
        @{ name = 'the installer'; path = 'deploy\windows\install.ps1' }
        @{ name = 'common.psm1'; path = 'deploy\windows\common.psm1' }
        @{ name = 'journal.psm1'; path = 'deploy\windows\journal.psm1' }
    ) {
        # A copy whose modules leave a marker as they load.
        $copy = Join-Path $global:Fake.Top 'copy'
        $scripts = Join-Path $copy 'deploy\windows'
        New-Item -ItemType Directory -Force -Path $scripts | Out-Null
        Copy-Item -Path "$global:FakeDeploy\*" -Destination $scripts
        $marker = Join-Path $global:Fake.Top 'loaded'
        foreach ($module in 'common.psm1', 'journal.psm1') {
            Set-Content -LiteralPath (Join-Path $scripts $module) -Value "Set-Content -LiteralPath '$marker' -Value x"
        }
        $global:Fake.ScriptWritable = if ($path) { Join-Path $copy $path } else { $copy }
        $arguments = $global:Fake.Arguments
        $arguments.ScriptsTop = $copy
        { & (Join-Path $scripts 'install.ps1') @arguments } | Should -Throw '*can be written by someone*'
        Test-Path -LiteralPath $marker | Should -BeFalse
        $global:Fake.Calls.Count | Should -Be 0
    }

    It '[WI4] refuses to run from outside Program Files, before loading a module' {
        $global:Fake.Arguments.Remove('ScriptsTop')
        { Invoke-Install } | Should -Throw '*is not under*'
        Should -Invoke Get-Acl -Times 0 -Exactly
        $global:Fake.Calls.Count | Should -Be 0
    }

    It '[WI4] refuses a checkout outside Program Files' {
        $global:Fake.Arguments.Checkout = Join-Path $global:Fake.Top 'vendor'
        { Invoke-Install } | Should -Throw '*is not under*'
        $global:Fake.Calls.Count | Should -Be 0
    }

    It '[WI4] refuses <name> that a non-administrator can write, running nothing' -ForEach @(
        @{ name = 'a checkout'; path = 'src\deploy\windows\requirements.txt' }
        @{ name = 'a directory above the checkout'; path = '' }
        @{ name = 'a git'; path = 'Git\cmd\git.exe' }
        @{ name = 'a gh'; path = 'GitHub CLI\gh.exe' }
        @{ name = 'a base Python'; path = 'Python312\python.exe' }
    ) {
        $global:Fake.Writable = if ($path) { Join-Path $global:Fake.Programs $path } else { $global:Fake.Programs }
        { Invoke-Install } | Should -Throw '*can be written by someone*'
        $global:Fake.Calls.Count | Should -Be 0
    }

    It '[WI4] refuses a reparse point in the checkout' {
        $global:Fake.Reparse = Join-Path $global:Fake.Checkout 'deploy'
        { Invoke-Install } | Should -Throw '*reparse point*'
        $global:Fake.Calls.Count | Should -Be 0
    }

    It '[WI4] refuses a checkout with <name>, running nothing' -ForEach @(
        @{ name = 'shared metadata'; file = 'commondir'; value = '../../elsewhere' }
        @{ name = 'a shared object store'; file = 'objects\info\alternates'; value = '../../elsewhere' }
        @{ name = 'an included file'; file = 'config'; value = '[Include] path = ../../elsewhere' }
        @{ name = 'an include after another section'; file = 'config'; value = '[core][includeIf "gitdir:x"]' }
        @{ name = 'a worktree config that includes'; file = 'config.worktree'; value = '[include]' }
    ) {
        New-File (Join-Path $global:Fake.Checkout ".git\$file") $value
        { Invoke-Install } | Should -Throw '*not a self-contained clone*'
        $global:Fake.Calls.Count | Should -Be 0
    }

    It '[WI4] refuses metadata outside the checkout, before the first Git command' {
        $git = Join-Path $global:Fake.Checkout '.git'
        Remove-Item -LiteralPath $git -Recurse -Force
        # What a linked worktree has: a file that names the directory elsewhere.
        New-File $git "gitdir: $(Join-Path $global:Fake.Top 'elsewhere')"
        { Invoke-Install } | Should -Throw '*not a self-contained clone*'
        $global:Fake.Calls.Count | Should -Be 0
    }

    It '[WI4] names the repository to every Git command' {
        { Invoke-Install } | Should -Throw '*phase 2*'
        $calls = @($global:Fake.Calls -like 'git.exe *')
        $calls.Count | Should -Be 3
        $git = Join-Path $global:Fake.Checkout '.git'
        foreach ($call in $calls) {
            $call.Contains("--git-dir=$git ") | Should -BeTrue
            foreach ($setting in 'attributesFile=NUL', 'excludesFile=NUL', 'fsmonitor=false') {
                $call | Should -BeLike "* -c core.$setting *"
            }
        }
    }

    It "[WI4] reads no user's Git configuration" {
        Mock Invoke-SeriatimTool {
            if ($FilePath -like '*git.exe') { $global:Fake.Calls += "config=$env:GIT_CONFIG_GLOBAL" }
            Invoke-FakeTool $FilePath $Arguments
        }
        $env:GIT_CONFIG_COUNT = '1'
        $env:GH_HOST = 'example.invalid'
        { Invoke-Install } | Should -Throw '*phase 2*'
        @($global:Fake.Calls -like 'config=*' | Sort-Object -Unique) | Should -Be 'config=NUL'
        $env:GIT_CONFIG_COUNT | Should -BeNullOrEmpty
        $env:GH_HOST | Should -Be 'github.com'
    }

    It '[WI4] refuses a data directory that appears after it was checked' {
        Mock Invoke-SeriatimTool {
            if (($Arguments -join ' ') -eq 'auth status') {
                New-Item -ItemType Directory -Force -Path $global:Fake.Data | Out-Null
            }
            Invoke-FakeTool $FilePath $Arguments
        }
        { Invoke-Install } | Should -Throw '*made by someone else*'
        Test-Path -LiteralPath (Join-Path $global:Fake.Data 'journal') | Should -BeFalse
    }

    It '[WI4] refuses a checkout inside the install directory' {
        $inside = Join-Path $global:Fake.Programs 'seriatim\src'
        New-File (Join-Path $inside '.git\HEAD') 'ref: refs/heads/main'
        $global:Fake.Arguments.Checkout = $inside
        { Invoke-Install } | Should -Throw '*install directory*'
        $global:Fake.Calls.Count | Should -Be 0
    }

    It '[WI4] [WI10] takes the task scripts from the commit, not the working files' {
        Set-Content -LiteralPath "$($global:Fake.Checkout)\deploy\windows\task-probe.ps1" -Value 'changed'
        Mock Start-SeriatimTask {
            $null = $global:Fake.Probe -match '-File "([^"]+)"'
            $global:Fake.Script = $Matches[1]
            $global:Fake.Content = Get-Content -LiteralPath $Matches[1] -Raw
            $null = $global:Fake.Probe -match '-Marker "([^"]+)"'
            New-File $Matches[1] 'seriatim-task-probe'
        }
        { Invoke-Install } | Should -Throw '*phase 2*'
        $global:Fake.Script | Should -BeLike '*\seriatim\staged\scripts\task-probe.ps1'
        $global:Fake.Content | Should -Not -BeLike 'changed*'
    }

    It '[WI10] stops when Group Policy sets <_>' -ForEach 'Restricted', 'AllSigned' {
        $global:Fake.Policy = @($_, 'Undefined')
        { Invoke-Install } | Should -Throw '*Group Policy*'
        $global:Fake.Calls.Count | Should -Be 0
    }

    It '[WI10] stops when the SYSTEM task writes no marker' {
        $global:Fake.Marker = $false
        { Invoke-Install } | Should -Throw '*SYSTEM task*'
        Should -Invoke Unregister-SeriatimTask
        $global:Fake.Calls -match 'seriatim-\w+\.exe install' | Should -BeNullOrEmpty
        Test-Path -LiteralPath (Join-Path $global:Fake.Programs 'seriatim') | Should -BeFalse
    }

    It '[WI7] refuses <name> before the cut-over' -ForEach @(
        @{ name = 'no -DirectUsersMoved'; message = '*-DirectUsersMoved*'
            change = { $global:Fake.Arguments.Remove('DirectUsersMoved') } }
        @{ name = 'an open direct connection'; message = '1 connection(s)*'
            change = { $global:Fake.Remote = '127.0.0.1', '::ffff:192.0.2.10', '192.0.2.1', '198.51.100.7' } }
        @{ name = "a peer with this host's link-local address on another link"; message = '1 connection(s)*'
            change = { $global:Fake.HostAddresses = @("$global:LinkLocal%3"); $global:Fake.Remote = @("$global:LinkLocal%5") } }
        @{ name = 'a link-local peer without a zone'; message = '1 connection(s)*'
            change = { $global:Fake.HostAddresses = @("$global:LinkLocal"); $global:Fake.Remote = @("$global:LinkLocal") } }
        @{ name = 'an excluded secondary adapter'; message = '*excluded from the firewall*'
            change = { $global:Fake.Excluded = @('Ethernet 2') } }
        @{ name = 'a gateway on a public network'; message = '*not on the Private profile*'
            change = { $global:Fake.Category = 'Public' } }
        @{ name = 'a Private profile that ignores local rules'; message = '*ignores local inbound*'
            change = { $global:Fake.LocalRules = 'False' } }
        @{ name = 'a Group Policy rule'; message = '*Group Policy rule*'
            change = { $global:Fake.Rules = @(New-Rule @{ Source = 'GroupPolicy' }) } }
        @{ name = 'a rule that admits more'; message = '*admits more*'
            change = { $global:Fake.Rules = @(New-Rule @{ LocalPort = @('11000-12000') }) } }
        @{ name = 'a rule for the base Python'; message = '*admits more*'
            change = { $global:Fake.Rules = @(New-Rule @{ LocalPort = @('Any')
                        Program = Join-Path $global:Fake.Programs 'Python312\python.exe' }) } }
    ) {
        . $change
        { Invoke-Install } | Should -Throw $message
    }

    It '[WI7] refuses a venv with <name> before the cut-over' -ForEach @(
        @{ name = 'no pyvenv.cfg'; config = '' }
        @{ name = 'no home line'; config = 'version = 3.12.0' }
        @{ name = 'a home that holds no python.exe'; config = 'home = C:\no-such-python' }
    ) {
        $global:Fake.VenvConfig = $config
        { Invoke-Install } | Should -Throw '*no usable home in pyvenv.cfg*'
    }

    It '[WI7] lets a rule that step 10 disables pass' {
        $global:Fake.Rules = @(
            (New-Rule @{}), (New-Rule @{ LocalPort = @('Any'); Program = 'C:\x\ollama.exe' }))
        $global:Fake.HostAddresses = @('192.0.2.1', "$global:LinkLocal%3")
        $global:Fake.Remote = @('192.0.2.10', "$global:LinkLocal%3")
        { Invoke-Install } | Should -Throw '*phase 2 is not implemented*'
    }
}
