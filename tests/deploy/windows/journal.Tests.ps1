BeforeAll {
    $script:deploy = Join-Path $PSScriptRoot '..\..\..\deploy\windows'
    Import-Module (Join-Path $script:deploy 'common.psm1') -Force
    Import-Module (Join-Path $script:deploy 'journal.psm1') -Force

    function global:New-Acl($Owner = 'S-1-5-32-544', $Rules = @(), $Reparse = $false) {
        return [pscustomobject]@{ ReparsePoint = $Reparse; Owner = $Owner; Rules = $Rules }
    }
    function global:New-Rule($Mask, $Sid = 'S-1-5-32-545', $Allow = $true, $InheritOnly = $false) {
        return [pscustomobject]@{ Sid = $Sid; Mask = $Mask; Allow = $Allow; InheritOnly = $InheritOnly }
    }
}

Describe 'Test-SeriatimProtected' {
    It 'passes <name>' -ForEach @(
        @{ name = 'a user who can read and run'; mask = 0x1200A9; sid = 'S-1-5-32-545'; only = $false }
        @{ name = 'an administrator who can write'; mask = 0x1F01FF; sid = 'S-1-5-32-544'; only = $false }
        @{ name = 'an inherit-only rule'; mask = 0x10000000; sid = 'S-1-3-0'; only = $true }
    ) {
        $global:FakeAcl = New-Acl -Rules @(New-Rule $mask $sid $true $only)
        Mock Get-SeriatimAcl -ModuleName journal { $global:FakeAcl }
        Test-SeriatimProtected -Path 'x' | Should -BeNullOrEmpty
    }

    It 'fails a user right <_>' -ForEach 0x2, 0x4, 0x40, 0x10000, 0x40000, 0x80000, 0x40000000 {
        $global:FakeAcl = New-Acl -Rules @(New-Rule $_)
        Mock Get-SeriatimAcl -ModuleName journal { $global:FakeAcl }
        Test-SeriatimProtected -Path 'x' | Should -BeLike '*can be written*'
    }

    It 'fails a user as owner' {
        Mock Get-SeriatimAcl -ModuleName journal { New-Acl -Owner 'S-1-5-21-1-2-3-1001' }
        Test-SeriatimProtected -Path 'x' | Should -BeLike '*owner*'
    }
}

Describe 'the journal' {
    BeforeEach {
        $script:data = Join-Path $TestDrive ([guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path "$script:data\journal" | Out-Null
        Mock Get-SeriatimAcl -ModuleName journal { New-Acl }
    }

    It 'numbers journals and reads them back, oldest first' {
        1..10 | ForEach-Object { $null = New-SeriatimJournal -DataRoot $script:data }
        $list = @(Get-SeriatimJournalList -DataRoot $script:data)
        $list.Count | Should -Be 10
        Split-Path -Leaf $list[-1].Path | Should -Be '10.json'
    }

    It '[WI2] writes an entry before the change, and keeps a failed undo pending' {
        $journal = New-SeriatimJournal -DataRoot $script:data
        $made = Join-Path $script:data 'made'
        New-Item -ItemType Directory -Path $made | Out-Null
        Add-SeriatimJournalEntry -Journal $journal -Kind path -Target $made
        Add-SeriatimJournalEntry -Journal $journal -Kind task -Target 'a-task'
        @((Get-SeriatimJournalList -DataRoot $script:data).Entries).Count | Should -Be 2
        Mock Unregister-SeriatimTask -ModuleName journal { throw 'busy' }

        $pending = @(Undo-SeriatimJournal -Journal $journal -WarningAction SilentlyContinue)

        $pending.Count | Should -Be 1
        Test-Path -LiteralPath $made | Should -BeFalse
        $read = Get-SeriatimJournalList -DataRoot $script:data
        $read.Status | Should -Be 'open'
        @($read.Entries.state) | Should -Be @('undone', 'pending') -Because 'the path was undone'
    }

    It '[WI2] keeps what a failed removal needs, and finishes on a later run' {
        $journal = New-SeriatimJournal -DataRoot $script:data
        $wrappers = Join-Path $script:data 'winsw'
        New-Item -ItemType Directory -Path $wrappers | Out-Null
        Add-SeriatimJournalEntry -Journal $journal -Kind path -Target $wrappers
        Add-SeriatimJournalEntry -Journal $journal -Kind service -Target 'a-service' `
            -Detail (Join-Path $wrappers 'a-service.exe')
        Add-SeriatimJournalEntry -Journal $journal -Kind ace -Target $script:data `
            -Detail 'NT SERVICE\a-service'
        $global:Gone = $false
        Mock Get-SeriatimService -ModuleName journal {
            if (-not $global:Gone) { [pscustomobject]@{ Name = $Name; ProcessId = 0; State = 'Stopped' } }
        }
        Mock Invoke-SeriatimTool -ModuleName journal { [pscustomobject]@{ ExitCode = 0; Output = @() } }
        Mock Remove-SeriatimAce -ModuleName journal { throw 'busy' }

        # The account has a name only while its service exists, and the service its files.
        @(Undo-SeriatimJournal -Journal $journal -WarningAction SilentlyContinue).Count | Should -Be 3
        Should -Invoke Invoke-SeriatimTool -ModuleName journal -Times 0

        Mock Remove-SeriatimAce -ModuleName journal { }
        Mock Invoke-SeriatimTool -ModuleName journal { [pscustomobject]@{ ExitCode = 1; Output = @() } }
        @(Undo-SeriatimJournal -Journal $journal -WarningAction SilentlyContinue).Count | Should -Be 2
        Test-Path -LiteralPath $wrappers | Should -BeTrue

        Mock Invoke-SeriatimTool -ModuleName journal {
            $global:Gone = $true
            [pscustomobject]@{ ExitCode = 0; Output = @() }
        }
        @(Undo-SeriatimJournal -Journal $journal).Count | Should -Be 0
        Test-Path -LiteralPath $wrappers | Should -BeFalse
    }

    It '[WI3] stops a running Ollama before it removes it' {
        $global:Ollama = @{ Calls = @(); State = 'Running' }
        Mock Get-SeriatimService -ModuleName journal {
            if ($global:Ollama.State) {
                [pscustomobject]@{ Name = $Name; ProcessId = 0; State = $global:Ollama.State }
            }
        }
        Mock Invoke-SeriatimTool -ModuleName journal {
            $global:Ollama.Calls += "$($Arguments -join ' ')"
            $global:Ollama.State = if ($Arguments[0] -eq 'stop') { 'Stopped' } else { '' }
            [pscustomobject]@{ ExitCode = 0; Output = @() }
        }
        $journal = New-SeriatimJournal -DataRoot $script:data
        Add-SeriatimJournalEntry -Journal $journal -Kind service -Target 'seriatim-ollama' `
            -Detail 'seriatim-ollama.exe'

        @(Undo-SeriatimJournal -Journal $journal -StopSeconds 0).Count | Should -Be 0

        $global:Ollama.Calls | Should -Be @('stop seriatim-ollama', 'uninstall')
    }

    It '[WI3] keeps a service and its files when <name>' -ForEach @(
        @{ name = 'it does not stop'; state = 'Running'; uninstalls = 0 }
        @{ name = 'it is still registered after the uninstall'; state = 'Stopped'; uninstalls = 1 }
    ) {
        $global:Ollama = @{ State = $state }
        Mock Get-SeriatimService -ModuleName journal {
            [pscustomobject]@{ Name = $Name; ProcessId = 0; State = $global:Ollama.State }
        }
        Mock Invoke-SeriatimTool -ModuleName journal { [pscustomobject]@{ ExitCode = 0; Output = @() } }
        $files = Join-Path $script:data 'winsw'
        New-Item -ItemType Directory -Path $files | Out-Null
        $journal = New-SeriatimJournal -DataRoot $script:data
        Add-SeriatimJournalEntry -Journal $journal -Kind path -Target $files
        Add-SeriatimJournalEntry -Journal $journal -Kind service -Target 'seriatim-ollama' `
            -Detail (Join-Path $files 'seriatim-ollama.exe')

        @(Undo-SeriatimJournal -Journal $journal -StopSeconds 0 -WarningAction SilentlyContinue).Count |
            Should -Be 2

        Test-Path -LiteralPath $files | Should -BeTrue
        Should -Invoke Invoke-SeriatimTool -ModuleName journal -Times $uninstalls -Exactly `
            -ParameterFilter { $Arguments[0] -eq 'uninstall' }
    }

    It 'refuses a data directory with no journal' {
        { Get-SeriatimJournalList -DataRoot $script:data } | Should -Throw '*no journal*'
    }

    It 'gives nothing for a data directory that does not exist' {
        @(Get-SeriatimJournalList -DataRoot (Join-Path $script:data 'absent')).Count | Should -Be 0
    }

    It 'reads no journal that someone else can write' {
        $null = New-SeriatimJournal -DataRoot $script:data
        Mock Get-SeriatimAcl -ModuleName journal {
            if ($Path -like '*.json') { New-Acl -Rules @(New-Rule 0x2) } else { New-Acl }
        }
        { Get-SeriatimJournalList -DataRoot $script:data } | Should -Throw '*can be written*'
    }
}

Describe 'the system wrappers' {
    It '[WI2] puts back the rules an account had before one was added' {
        $directory = Join-Path $TestDrive ([guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $directory | Out-Null
        $users = 'S-1-5-32-545'
        Add-SeriatimAce -Path $directory -Account $users -Rights 'Read'
        $before = @(Get-SeriatimAce -Path $directory -Account $users)
        $before.Count | Should -Be 1

        Add-SeriatimAce -Path $directory -Account $users -Rights 'Modify'
        @(Get-SeriatimAce -Path $directory -Account $users) | Should -Not -Be $before
        Remove-SeriatimAce -Path $directory -Account $users -Previous $before
        @(Get-SeriatimAce -Path $directory -Account $users) | Should -Be $before

        Remove-SeriatimAce -Path $directory -Account $users
        @(Get-SeriatimAce -Path $directory -Account $users).Count | Should -Be 0
    }

    It 'gives no exit code for a program that did not start' {
        (Invoke-SeriatimTool -FilePath "$env:SystemRoot\System32\cmd.exe" -Arguments '/c', 'exit 0').ExitCode |
            Should -Be 0
        { Invoke-SeriatimTool -FilePath (Join-Path $TestDrive 'absent.exe') -Arguments 'x' } |
            Should -Throw '*could not be started*'
    }
}

Describe 'rules go back only to the directory they came from' {
    BeforeEach {
        $script:data = Join-Path $TestDrive ([guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path "$script:data\journal", "$script:data\models", "$script:data\other" |
            Out-Null
        $script:models = [IO.Path]::GetFullPath("$script:data\models")
        Mock Get-SeriatimAcl -ModuleName journal { New-Acl }
        Mock Remove-SeriatimAce -ModuleName journal { }
        $script:journal = New-SeriatimJournal -DataRoot $script:data
        Add-SeriatimJournalEntry -Journal $script:journal -Kind ace -Target $script:models -Detail 'an-account'
    }

    It '[WI2] leaves the undo pending when <name> took the path' -ForEach @(
        @{ name = 'a junction to another directory'; junction = $true }
        @{ name = 'another directory'; junction = $false }
    ) {
        Rename-Item -LiteralPath $script:models -NewName 'moved'
        if ($junction) {
            New-Item -ItemType Junction -Path $script:models -Target "$script:data\other" | Out-Null
        } else {
            New-Item -ItemType Directory -Path $script:models | Out-Null
        }

        @(Undo-SeriatimJournal -Journal $script:journal -WarningAction SilentlyContinue).Count | Should -Be 1
        Should -Invoke Remove-SeriatimAce -ModuleName journal -Times 0
    }

    It '[WI2] undoes on the directory that was changed' {
        @(Undo-SeriatimJournal -Journal $script:journal).Count | Should -Be 0
        Should -Invoke Remove-SeriatimAce -ModuleName journal -Times 1
    }

    It '[WI2] records no rule change on a path that goes through a junction' {
        New-Item -ItemType Junction -Path "$script:data\link" -Target "$script:data\other" | Out-Null
        { Add-SeriatimJournalEntry -Journal $script:journal -Kind acl -Target "$script:data\link" } |
            Should -Throw '*through a link*'
    }
}

Describe 'firewall rules are undone only behind a sidecar that cannot run' {
    BeforeEach {
        $script:data = Join-Path $TestDrive ([guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path "$script:data\journal" | Out-Null
        $global:Node = @{
            Calls = @(); Registered = $true; State = 'Running'; StartMode = 'Manual'
            Stops = $true; Removes = $true; ConfigCode = 0; Process = $null; Pending = 0
        }
        Mock Get-SeriatimAcl -ModuleName journal { New-Acl }
        Mock Get-SeriatimService -ModuleName journal {
            if ($Name -eq 'seriatim-node' -and $global:Node.State -eq 'Stop Pending') {
                if ($global:Node.Pending -gt 0) { $global:Node.Pending-- }
                else { $global:Node.State = 'Stopped'; $global:Node.Calls += 'stopped' }
            }
            if ($Name -eq 'seriatim-node' -and $global:Node.Registered) {
                [pscustomobject]@{
                    Name = $Name; ProcessId = 0
                    State = $global:Node.State; StartMode = $global:Node.StartMode
                }
            }
        }
        Mock Get-SeriatimProcess -ModuleName journal {
            if ($global:Node.Process) { [pscustomobject]$global:Node.Process }
        }
        Mock Invoke-SeriatimTool -ModuleName journal {
            $global:Node.Calls += "$($Arguments -join ' ')"
            $code = 0
            if ($Arguments[0] -eq 'config') {
                $code = $global:Node.ConfigCode
                if ($code -eq 0) { $global:Node.StartMode = 'Disabled' }
            } elseif ($Arguments[0] -eq 'stop') {
                if ($global:Node.Stops) {
                    $global:Node.State = if ($global:Node.Pending) { 'Stop Pending' } else { 'Stopped' }
                }
            } elseif ($global:Node.Removes) {
                $global:Node.Registered = $false
            } else { $code = 1 }
            [pscustomobject]@{ ExitCode = $code; Output = @() }
        }
        Mock Enable-SeriatimFirewallRule -ModuleName journal { $global:Node.Calls += "enable $Name" }
        Mock Remove-SeriatimFirewallRule -ModuleName journal { $global:Node.Calls += "remove $Name" }
        $script:journal = New-SeriatimJournal -DataRoot $script:data
    }

    It '[WI3] disables and stops the sidecar, then undoes the rules newest first' {
        Add-SeriatimJournalEntry -Journal $script:journal -Kind rule-disabled -Target 'old'
        Add-SeriatimJournalEntry -Journal $script:journal -Kind rule-added -Target 'new'

        @(Undo-SeriatimJournal -Journal $script:journal -StopSeconds 0).Count | Should -Be 0

        $global:Node.Calls | Should -Be @(
            'config seriatim-node start= disabled', 'stop seriatim-node', 'remove new', 'enable old')
    }

    It '[WI3] removes a service it registered before it touches a rule' {
        Add-SeriatimJournalEntry -Journal $script:journal -Kind service -Target 'seriatim-node' `
            -Detail 'seriatim-node.exe'
        Add-SeriatimJournalEntry -Journal $script:journal -Kind rule-disabled -Target 'old'

        @(Undo-SeriatimJournal -Journal $script:journal -StopSeconds 0).Count | Should -Be 0

        $global:Node.Calls[-2..-1] | Should -Be @('uninstall', 'enable old')
    }

    It '[WI3] removes nothing until a stopping sidecar has stopped' {
        $global:Node.Pending = 2
        Add-SeriatimJournalEntry -Journal $script:journal -Kind service -Target 'seriatim-node' `
            -Detail 'seriatim-node.exe'
        Add-SeriatimJournalEntry -Journal $script:journal -Kind rule-disabled -Target 'old'

        @(Undo-SeriatimJournal -Journal $script:journal -StopSeconds 30).Count | Should -Be 0

        $global:Node.Calls[-3..-1] | Should -Be @('stopped', 'uninstall', 'enable old')
    }

    It '[WI3] keeps the service and its files under a sidecar that does not stop' {
        $global:Node.Stops = $false
        $made = Join-Path $script:data 'made'
        New-Item -ItemType Directory -Path $made | Out-Null
        Add-SeriatimJournalEntry -Journal $script:journal -Kind path -Target $made
        Add-SeriatimJournalEntry -Journal $script:journal -Kind service -Target 'seriatim-node' `
            -Detail 'seriatim-node.exe'
        Add-SeriatimJournalEntry -Journal $script:journal -Kind rule-added -Target 'new'

        $pending = @(Undo-SeriatimJournal -Journal $script:journal -StopSeconds 0 `
                -WarningAction SilentlyContinue)

        $pending.Count | Should -Be 3
        Test-Path -LiteralPath $made | Should -BeTrue
        $global:Node.Calls | Should -Not -Contain 'uninstall'
    }

    It '[WI3] undoes only the task under a sidecar that does not stop' {
        $global:Node.Stops = $false
        $models = Join-Path $script:data 'models'
        New-Item -ItemType Directory -Path $models | Out-Null
        Mock Remove-SeriatimAce -ModuleName journal { $global:Node.Calls += 'ace' }
        Mock Unregister-SeriatimTask -ModuleName journal { $global:Node.Calls += 'task' }
        Add-SeriatimJournalEntry -Journal $script:journal -Kind service -Target 'seriatim-ollama' `
            -Detail 'seriatim-ollama.exe'
        Add-SeriatimJournalEntry -Journal $script:journal -Kind ace -Target $models `
            -Detail 'NT SERVICE\seriatim-node'
        Add-SeriatimJournalEntry -Journal $script:journal -Kind task -Target 'weekly'
        Add-SeriatimJournalEntry -Journal $script:journal -Kind rule-added -Target 'new'

        $pending = @(Undo-SeriatimJournal -Journal $script:journal -StopSeconds 0 `
                -WarningAction SilentlyContinue)

        $pending.kind | Should -Be @('service', 'ace', 'rule-added')
        $global:Node.Calls | Should -Be @(
            'config seriatim-node start= disabled', 'stop seriatim-node', 'task')
    }

    It '[WI3] leaves the rules pending when <name>' -ForEach @(
        @{ name = 'the sidecar cannot be disabled'; change = @{ ConfigCode = 5 }; registered = $false }
        @{ name = 'the sidecar does not stop'; change = @{ Stops = $false }; registered = $false }
        @{ name = 'a sidecar process is left'; registered = $false
            change = @{ Process = @{ Name = 'python.exe'; CommandLine = 'python.exe -m seriatim_node' } } }
        @{ name = 'a quoted module name is left'; registered = $false
            change = @{ Process = @{ Name = 'python.exe'; CommandLine = 'python.exe -m "seriatim_node"' } } }
        @{ name = 'the launcher is left'; registered = $false
            change = @{ Process = @{ Name = 'powershell.exe'
                    CommandLine = 'powershell -File "C:\s\start-service.ps1" -Service seriatim-node' } } }
        @{ name = 'a Python process cannot be read'; registered = $false
            change = @{ Process = @{ Name = 'python.exe'; CommandLine = $null } } }
        @{ name = 'the service removal fails'; change = @{ Removes = $false }; registered = $true }
    ) {
        foreach ($key in $change.Keys) { $global:Node[$key] = $change[$key] }
        if ($registered) {
            Add-SeriatimJournalEntry -Journal $script:journal -Kind service -Target 'seriatim-node' `
                -Detail 'seriatim-node.exe'
        }
        Add-SeriatimJournalEntry -Journal $script:journal -Kind rule-disabled -Target 'old'

        $pending = @(Undo-SeriatimJournal -Journal $script:journal -StopSeconds 0 `
                -WarningAction SilentlyContinue)

        $pending.kind | Should -Contain 'rule-disabled'
        Should -Invoke Enable-SeriatimFirewallRule -ModuleName journal -Times 0
        (Get-SeriatimJournalList -DataRoot $script:data).Status | Should -Be 'open'
    }
}

Describe 'the firewall rule wrappers' {
    BeforeEach {
        Mock Get-NetFirewallRule -ModuleName common { [pscustomobject]@{ Name = 'a[1]' } }
        Mock Enable-NetFirewallRule -ModuleName common { }
        Mock Remove-NetFirewallRule -ModuleName common { }
    }

    It 'changes only the rule of exactly that name' {
        Enable-SeriatimFirewallRule -Name 'a[1]'
        Remove-SeriatimFirewallRule -Name 'a[1]'
        Should -Invoke Enable-NetFirewallRule -ModuleName common -Times 1 -Exactly
        Should -Invoke Remove-NetFirewallRule -ModuleName common -Times 1 -Exactly
    }

    It '[WI7] reads <count> rule(s) from a policy with <name>' -ForEach @(
        @{ name = 'no enabled inbound allow rule'; enabled = 'False'; count = 0 }
        @{ name = 'one enabled inbound allow rule'; enabled = 'True'; count = 1 }
    ) {
        $global:Third = $enabled
        Mock Get-NetFirewallRule -ModuleName common {
            # The provider answers a filtered query that matches nothing with an error.
            foreach ($filter in 'Direction', 'Enabled', 'Action') {
                if ($PesterBoundParameters.ContainsKey($filter)) { throw 'no matching rules' }
            }
            [pscustomobject]@{ InstanceID = 'a'; Direction = 'Inbound'; Enabled = 'False'; Action = 'Allow' }
            [pscustomobject]@{ InstanceID = 'b'; Direction = 'Outbound'; Enabled = 'True'; Action = 'Allow' }
            [pscustomobject]@{
                InstanceID = 'c'; Name = 'third'; PolicyStoreSourceType = 'Local'; Profile = 'Private'
                Direction = 'Inbound'; Enabled = $global:Third; Action = 'Allow'
            }
        }
        Mock Get-NetFirewallPortFilter -ModuleName common {
            [pscustomobject]@{ InstanceID = 'c'; Protocol = 'TCP'; LocalPort = '11434'; RemotePort = 'Any' }
        }
        Mock Get-NetFirewallApplicationFilter -ModuleName common {
            [pscustomobject]@{ InstanceID = 'c'; Program = 'Any'; Package = '' }
        }
        Mock Get-NetFirewallServiceFilter -ModuleName common {
            [pscustomobject]@{ InstanceID = 'c'; Service = 'Any' }
        }
        Mock Get-NetFirewallAddressFilter -ModuleName common {
            [pscustomobject]@{ InstanceID = 'c'; LocalAddress = 'Any'; RemoteAddress = 'Any' }
        }

        $rules = @(Get-SeriatimFirewallRule)

        $rules.Count | Should -Be $count
        if ($count) {
            $rules[0].Name | Should -Be 'third'
            $rules[0].LocalPort | Should -Be '11434'
        }
    }

    It 'leaves a rule that is gone' {
        Enable-SeriatimFirewallRule -Name 'a1'
        Remove-SeriatimFirewallRule -Name 'a*'
        Should -Invoke Enable-NetFirewallRule -ModuleName common -Times 0
        Should -Invoke Remove-NetFirewallRule -ModuleName common -Times 0
    }
}

Describe 'Get-SeriatimExporterSetting' {
    It 'keeps the root of a drive absolute' {
        $setting = Get-SeriatimExporterSetting -CommandLine (
            'exporter.exe --collector.textfile.directories=D:\')
        $setting.Directories | Should -Be 'D:\'
    }

    It 'does not turn the current directory of a drive into its root' {
        $setting = Get-SeriatimExporterSetting -CommandLine (
            'exporter.exe --collector.textfile.directories=D:')
        $setting.Directories | Should -Be 'D:'
        Test-SeriatimFullPath -Path $setting.Directories[0] | Should -BeFalse
    }

    It 'reads the collector and its directory' {
        $setting = Get-SeriatimExporterSetting -CommandLine (
            'exporter.exe --collectors.enabled "cpu,textfile" --collector.textfile.directories="C:\m\"')
        $setting.Enabled | Should -BeTrue
        $setting.Directories | Should -Be 'C:\m'
    }
}
