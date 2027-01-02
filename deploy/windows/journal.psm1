# The installer's journal and the trust checks on what it reads (TD-slice-5 §2, §5). An entry is
# written before the change it undoes. Windows PowerShell 5.1.

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSScriptRoot 'common.psm1')

$script:NodeService = 'seriatim-node'
$script:OllamaService = 'seriatim-ollama'

# Who may own or change what an elevated script reads: Administrators, SYSTEM, TrustedInstaller.
$script:Trusted = @(
    'S-1-5-32-544', 'S-1-5-18',
    'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464')
# Write data, append, write attributes (both kinds), delete child, delete, change permissions,
# take ownership, and the generic write and all rights.
$script:WriteMask = 0x2 -bor 0x4 -bor 0x10 -bor 0x40 -bor 0x100 -bor 0x10000 -bor 0x40000 -bor
0x80000 -bor 0x40000000 -bor 0x10000000

function Test-SeriatimProtected {
    <#
    .SYNOPSIS
    Why a file or directory can't be trusted, or nothing when only administrators can change it.
    #>
    param([Parameter(Mandatory = $true)][string]$Path)
    $acl = Get-SeriatimAcl -Path $Path
    if ($acl.ReparsePoint) { return 'is a reparse point' }
    if ($script:Trusted -notcontains $acl.Owner) { return 'has an owner that is not an administrator' }
    foreach ($rule in @($acl.Rules)) {
        # An inherit-only rule grants nothing here; each child is checked on its own.
        if (-not $rule.Allow -or $rule.InheritOnly) { continue }
        if ($script:Trusted -contains $rule.Sid) { continue }
        if (($rule.Mask -band $script:WriteMask) -ne 0) {
            return 'can be written by someone who is not an administrator'
        }
    }
}

function Assert-SeriatimProtected {
    param([Parameter(Mandatory = $true)][string]$Path)
    $problem = Test-SeriatimProtected -Path $Path
    if ($problem) { throw "$Path $problem" }
}

function Assert-SeriatimProtectedTree {
    <#
    .SYNOPSIS
    Require that -Path lies under -Top, and that it, everything in it and every directory above
    it up to -Top can be changed by administrators only.
    #>
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Top
    )
    $full = [IO.Path]::GetFullPath($Path).TrimEnd('\', '/')
    $limit = [IO.Path]::GetFullPath($Top).TrimEnd('\', '/')
    $inside = $limit + [IO.Path]::DirectorySeparatorChar
    if (-not $full.StartsWith($inside, [StringComparison]::OrdinalIgnoreCase)) {
        throw "$full is not under $limit"
    }
    # From the top down, so that nothing is read through a directory that has not passed.
    $above = @()
    for ($item = Split-Path -Parent $full; $item.Length -ge $limit.Length; $item = Split-Path -Parent $item) {
        $above = @($item) + $above
    }
    foreach ($item in $above) { Assert-SeriatimProtected -Path $item }
    $queue = New-Object System.Collections.Queue
    $queue.Enqueue($full)
    while ($queue.Count -gt 0) {
        $item = [string]$queue.Dequeue()
        # A reparse point throws here, so its target is never listed.
        Assert-SeriatimProtected -Path $item
        foreach ($child in @(Get-SeriatimChild -Path $item)) { $queue.Enqueue($child) }
    }
}

function Get-SeriatimJournalFile {
    param([Parameter(Mandatory = $true)][string]$Directory)
    if (-not (Test-Path -LiteralPath $Directory)) { return }
    Get-ChildItem -LiteralPath $Directory -Force -ErrorAction Stop |
        Where-Object { $_.Name -match '^\d+\.json$' } |
        Sort-Object { [int]$_.BaseName } |
        ForEach-Object { $_.FullName }
}

function Read-SeriatimJournal {
    param([Parameter(Mandatory = $true)][string]$Path)
    Assert-SeriatimProtected -Path $Path
    $data = ConvertFrom-Json -InputObject (Get-Content -LiteralPath $Path -Raw -Encoding UTF8)
    return [pscustomobject]@{ Path = $Path; Status = [string]$data.status; Entries = @($data.entries) }
}

function Get-SeriatimJournalList {
    <#
    .SYNOPSIS
    The journals under -DataRoot, oldest first. A root that exists is checked before anything in
    it is read, and one with no journal of ours is refused (TD-slice-5 §2).
    #>
    param([Parameter(Mandatory = $true)][string]$DataRoot)
    if (-not (Test-Path -LiteralPath $DataRoot)) { return }
    Assert-SeriatimProtected -Path $DataRoot
    $directory = Join-Path $DataRoot 'journal'
    if (Test-Path -LiteralPath $directory) { Assert-SeriatimProtected -Path $directory }
    $files = @(Get-SeriatimJournalFile -Directory $directory)
    if ($files.Count -eq 0) { throw "$DataRoot exists and holds no journal of this installer" }
    foreach ($file in $files) { Read-SeriatimJournal -Path $file }
}

function Save-SeriatimJournal {
    # One atomic replace, so an interruption leaves the old journal or the new one.
    param([Parameter(Mandatory = $true)]$Journal)
    $data = [ordered]@{ status = $Journal.Status; entries = @($Journal.Entries) }
    $temporary = "$($Journal.Path).new"
    Set-Content -LiteralPath $temporary -Value (ConvertTo-Json -InputObject $data -Depth 6) -Encoding UTF8
    if (Test-Path -LiteralPath $Journal.Path) {
        # A plain $null would reach .NET as an empty path.
        [IO.File]::Replace($temporary, $Journal.Path, [NullString]::Value)
    } else {
        [IO.File]::Move($temporary, $Journal.Path)
    }
}

function New-SeriatimJournal {
    # The next numbered journal, status `open`: unfinished until it is completed or undone.
    param([Parameter(Mandatory = $true)][string]$DataRoot)
    $directory = Join-Path $DataRoot 'journal'
    $last = @(Get-SeriatimJournalFile -Directory $directory) | Select-Object -Last 1
    $number = 1
    if ($last) { $number = 1 + [int][IO.Path]::GetFileNameWithoutExtension($last) }
    $journal = [pscustomobject]@{
        Path = Join-Path $directory "$number.json"; Status = 'open'; Entries = @()
    }
    Save-SeriatimJournal -Journal $journal
    return $journal
}

function Add-SeriatimJournalEntry {
    # Call this before the change. Kinds: path, service, ace (one account's rules), acl (all of
    # a directory's rules), task, rule-disabled and rule-added (a firewall rule, by name).
    # -Previous is what an ace or acl undo puts back, and only to the
    # directory that -Target names now: its file ID is kept with the entry.
    param(
        [Parameter(Mandatory = $true)]$Journal,
        [Parameter(Mandatory = $true)][ValidateSet('path', 'service', 'ace', 'acl', 'task', 'rule-disabled', 'rule-added')]
        [string]$Kind,
        [Parameter(Mandatory = $true)][string]$Target,
        [string]$Detail = '',
        [string[]]$Previous = @()
    )
    $identity = ''
    if ($Kind -eq 'ace' -or $Kind -eq 'acl') {
        $identity = [string](Get-SeriatimDirectoryId -Path $Target)
        if (-not $identity) {
            throw "$Target is reached through a link, or can't be identified; give its real path"
        }
    }
    $Journal.Entries = @($Journal.Entries) + [pscustomobject]@{
        kind = $Kind; target = $Target; detail = $Detail; previous = @($Previous); identity = $identity
        state = 'pending'
    }
    Save-SeriatimJournal -Journal $Journal
}

function Assert-SeriatimSameDirectory {
    # Rules go back only to the directory they were read from. One that has moved, or whose path
    # now leads elsewhere, may still hold the change, so the entry stays pending.
    param([Parameter(Mandatory = $true)]$Entry)
    $now = $null
    if (Test-Path -LiteralPath $Entry.target) { $now = Get-SeriatimDirectoryId -Path $Entry.target }
    if ([string]$now -ne $Entry.identity) { throw 'its path no longer names the directory that was changed' }
}

function Wait-SeriatimService {
    # Until no service of that name is left that the filter picks.
    param([string]$Name, [scriptblock]$While, [int]$Seconds, [string]$Problem)
    $until = (Get-Date).AddSeconds($Seconds)
    while (@(Get-SeriatimService -Name $Name | Where-Object $While).Count -gt 0) {
        if ((Get-Date) -ge $until) { throw $Problem }
        Start-Sleep -Milliseconds 200
    }
}

function Remove-SeriatimService {
    # Windows only marks a running service for deletion, and WinSW's uninstall doesn't stop it.
    # So it is stopped first, and counts as removed only once it is gone.
    param([string]$Name, [string]$Wrapper, [int]$Seconds)
    $service = @(Get-SeriatimService -Name $Name)
    if ($service.Count -eq 0) { return }
    if ($service[0].State -ne 'Stopped') {
        # What counts is what is read back, not what sc.exe answers.
        $null = Invoke-SeriatimServiceControl 'stop', $Name
        Wait-SeriatimService -Name $Name -While { $_.State -ne 'Stopped' } -Seconds $Seconds `
            -Problem 'a service did not stop'
    }
    $run = Invoke-SeriatimTool -FilePath $Wrapper -Arguments @('uninstall')
    if ($run.ExitCode -ne 0) { throw 'a service could not be removed' }
    Wait-SeriatimService -Name $Name -While { $true } -Seconds $Seconds `
        -Problem 'a service is still registered'
}

function Undo-SeriatimEntry {
    # Each undo accepts a change that never happened: the entry is written first.
    param([Parameter(Mandatory = $true)]$Entry, [int]$StopSeconds)
    switch ($Entry.kind) {
        'path' {
            if (Test-Path -LiteralPath $Entry.target) {
                Remove-Item -LiteralPath $Entry.target -Recurse -Force
            }
        }
        'service' {
            # detail is the WinSW executable that registered it.
            Remove-SeriatimService -Name $Entry.target -Wrapper $Entry.detail -Seconds $StopSeconds
        }
        'ace' {
            Assert-SeriatimSameDirectory -Entry $Entry
            Remove-SeriatimAce -Path $Entry.target -Account $Entry.detail `
                -Previous @($Entry.previous | Where-Object { $_ })
        }
        'acl' {
            Assert-SeriatimSameDirectory -Entry $Entry
            Set-SeriatimSddl -Path $Entry.target -Sddl @($Entry.previous)[0]
        }
        'task' { Unregister-SeriatimTask -Name $Entry.target }
        'rule-disabled' { Enable-SeriatimFirewallRule -Name $Entry.target }
        'rule-added' { Remove-SeriatimFirewallRule -Name $Entry.target }
        default { throw "an unknown journal entry: $($Entry.kind)" }
    }
}

function Test-SeriatimStillNeeded {
    # Whether a later run needs what this entry's undo would take away: the files of a service
    # that is still to be removed, or the service that gives an account its name.
    param([Parameter(Mandatory = $true)]$Entry, [object[]]$Entries)
    foreach ($other in @($Entries | Where-Object { $_.state -eq 'pending' })) {
        if ($Entry.kind -eq 'path' -and $other.kind -eq 'service') {
            $inside = $Entry.target + [IO.Path]::DirectorySeparatorChar
            if ($other.detail.StartsWith($inside, [StringComparison]::OrdinalIgnoreCase)) {
                return $true
            }
        }
        if ($Entry.kind -eq 'service' -and $other.kind -eq 'ace' -and
            $other.detail -eq "NT SERVICE\$($Entry.target)") { return $true }
    }
    return $false
}

function Invoke-SeriatimUndo {
    # Undo one pending entry and record it; one that fails stays pending.
    param(
        [Parameter(Mandatory = $true)]$Journal,
        [Parameter(Mandatory = $true)]$Entry,
        [object[]]$Entries,
        [int]$StopSeconds
    )
    if ($Entry.state -ne 'pending') { return }
    if (Test-SeriatimStillNeeded -Entry $Entry -Entries $Entries) { return }
    try {
        Undo-SeriatimEntry -Entry $Entry -StopSeconds $StopSeconds
        $Entry.state = 'undone'
        Save-SeriatimJournal -Journal $Journal
    } catch {
        $Entry.state = 'pending'
        Write-Warning "not undone: $($Entry.kind) $($Entry.target): $($_.Exception.Message)"
    }
}

function Invoke-SeriatimServiceControl {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)
    $control = Join-Path $env:SystemRoot 'System32\sc.exe'
    return (Invoke-SeriatimTool -FilePath $control -Arguments $Arguments).ExitCode
}

function Suspend-SeriatimSidecar {
    # Before a rule is undone (TD-slice-5 §5): disabled, so that no queued recovery restart can
    # start the sidecar again, Ollama on manual start, and the sidecar told to stop.
    if (@(Get-SeriatimService -Name $script:NodeService).Count -gt 0) {
        if ((Invoke-SeriatimServiceControl 'config', $script:NodeService, 'start=', 'disabled') -ne 0) {
            throw 'the sidecar could not be disabled'
        }
        # A stopped service answers with an error; what counts is what is read back later.
        $null = Invoke-SeriatimServiceControl 'stop', $script:NodeService
    }
    if (@(Get-SeriatimService -Name $script:OllamaService).Count -gt 0) {
        if ((Invoke-SeriatimServiceControl 'config', $script:OllamaService, 'start=', 'demand') -ne 0) {
            throw 'Ollama could not be set to manual start'
        }
    }
}

function Test-SeriatimSidecarProcess {
    # WinSW, the launcher it starts (start-service.ps1) or the Python that runs the module. A
    # PowerShell or Python whose command line can't be read may be one of them, so it counts.
    param([Parameter(Mandatory = $true)]$Process)
    if ($Process.Name -eq "$($script:NodeService).exe") { return $true }
    if (@('powershell.exe', 'python.exe', 'pythonw.exe') -notcontains $Process.Name) { return $false }
    $line = [string]$Process.CommandLine
    return (-not $line -or
        $line -match '-m\s*"?seriatim_node("|\s|$)' -or
        $line -match 'start-service\.ps1.*\s-Service\s+"?seriatim-node("|\s|$)')
}

function Assert-SeriatimSidecarDown {
    # Read back that the sidecar can't start and that none of its processes is left. A journal
    # that registered the service removes it, so then it has to be gone.
    param([switch]$Removed, [int]$Seconds)
    $until = (Get-Date).AddSeconds($Seconds)
    while ($true) {
        $service = @(Get-SeriatimService -Name $script:NodeService)
        $left = @(Get-SeriatimProcess | Where-Object { Test-SeriatimSidecarProcess -Process $_ })
        $problem = ''
        if ($left.Count -gt 0) { $problem = 'a process that is, or may be, the sidecar is still running' }
        if ($service.Count -gt 0) {
            if ($Removed) { $problem = 'the sidecar service is still registered' }
            elseif ($service[0].State -ne 'Stopped' -or $service[0].StartMode -ne 'Disabled') {
                $problem = 'the sidecar service is not stopped and disabled'
            }
        }
        if (-not $problem) { return }
        if ((Get-Date) -ge $until) { throw $problem }
        Start-Sleep -Milliseconds 200
    }
}

function Undo-SeriatimJournal {
    <#
    .SYNOPSIS
    Undo a journal's pending entries, newest first. A step that fails doesn't stop the others,
    except those it still needs, and stays pending. Firewall rules are undone last, and only
    once the sidecar is confirmed unable to run; until then only the weekly task is undone.
    Returns the entries still pending.
    #>
    param(
        [Parameter(Mandatory = $true)]$Journal,
        # How long the sidecar has to stop: longer than the 60 s WinSW gives it (stoptimeout).
        [int]$StopSeconds = 90
    )
    $entries = @($Journal.Entries)
    $newest = @(for ($index = $entries.Count - 1; $index -ge 0; $index--) { $entries[$index] })
    $rules = @($newest | Where-Object { $_.state -eq 'pending' -and $_.kind -like 'rule-*' })
    $held = $false
    $others = @($newest | Where-Object { $_.kind -notlike 'rule-*' })
    if ($rules.Count -gt 0) {
        try {
            Suspend-SeriatimSidecar
            # `sc stop` returns while the service is still stopping.
            Assert-SeriatimSidecarDown -Seconds $StopSeconds
            $held = $true
        } catch {
            Write-Warning "the firewall is left as it is: $($_.Exception.Message)"
            # Nor is anything taken from a sidecar that may still run: its service and files,
            # its account's rights or its Ollama. The weekly task only starts maintenance.
            $others = @($others | Where-Object { $_.kind -eq 'task' })
        }
    }
    foreach ($entry in $others) {
        Invoke-SeriatimUndo -Journal $Journal -Entry $entry -Entries $entries `
            -StopSeconds $StopSeconds
    }
    if ($held) {
        $removed = @($entries | Where-Object {
                $_.kind -eq 'service' -and $_.target -eq $script:NodeService }).Count -gt 0
        try {
            Assert-SeriatimSidecarDown -Removed:$removed -Seconds $StopSeconds
            foreach ($entry in $rules) {
                Invoke-SeriatimUndo -Journal $Journal -Entry $entry -Entries $entries `
                    -StopSeconds $StopSeconds
            }
        } catch {
            Write-Warning "the firewall is left as it is: $($_.Exception.Message)"
        }
    }
    $pending = @($entries | Where-Object { $_.state -eq 'pending' })
    if ($pending.Count -eq 0) { $Journal.Status = 'rolledback' }
    Save-SeriatimJournal -Journal $Journal
    return $pending
}

Export-ModuleMember -Function Test-SeriatimProtected, Assert-SeriatimProtected,
    Assert-SeriatimProtectedTree, Get-SeriatimJournalList, New-SeriatimJournal,
    Add-SeriatimJournalEntry, Save-SeriatimJournal, Undo-SeriatimJournal
