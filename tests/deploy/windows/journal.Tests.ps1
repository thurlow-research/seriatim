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
        Mock Get-SeriatimService -ModuleName journal { [pscustomobject]@{ Name = $Name; ProcessId = 0 } }
        Mock Invoke-SeriatimTool -ModuleName journal { [pscustomobject]@{ ExitCode = 0; Output = @() } }
        Mock Remove-SeriatimAce -ModuleName journal { throw 'busy' }

        # The account has a name only while its service exists, and the service its files.
        @(Undo-SeriatimJournal -Journal $journal -WarningAction SilentlyContinue).Count | Should -Be 3
        Should -Invoke Invoke-SeriatimTool -ModuleName journal -Times 0

        Mock Remove-SeriatimAce -ModuleName journal { }
        Mock Invoke-SeriatimTool -ModuleName journal { [pscustomobject]@{ ExitCode = 1; Output = @() } }
        @(Undo-SeriatimJournal -Journal $journal -WarningAction SilentlyContinue).Count | Should -Be 2
        Test-Path -LiteralPath $wrappers | Should -BeTrue

        Mock Invoke-SeriatimTool -ModuleName journal { [pscustomobject]@{ ExitCode = 0; Output = @() } }
        @(Undo-SeriatimJournal -Journal $journal).Count | Should -Be 0
        Test-Path -LiteralPath $wrappers | Should -BeFalse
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
