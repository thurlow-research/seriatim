# The installer's journal and the trust checks on what it reads (TD-slice-5 §2, §5). An entry is
# written before the change it undoes. Windows PowerShell 5.1.

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSScriptRoot 'common.psm1')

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
    # a directory's rules), task. -Previous is what an ace or acl undo puts back, and only to the
    # directory that -Target names now: its file ID is kept with the entry.
    param(
        [Parameter(Mandatory = $true)]$Journal,
        [Parameter(Mandatory = $true)][ValidateSet('path', 'service', 'ace', 'acl', 'task')][string]$Kind,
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

function Undo-SeriatimEntry {
    # Each undo accepts a change that never happened: the entry is written first.
    param([Parameter(Mandatory = $true)]$Entry)
    switch ($Entry.kind) {
        'path' {
            if (Test-Path -LiteralPath $Entry.target) {
                Remove-Item -LiteralPath $Entry.target -Recurse -Force
            }
        }
        'service' {
            # detail is the WinSW executable that registered it.
            if (@(Get-SeriatimService -Name $Entry.target).Count -gt 0) {
                $run = Invoke-SeriatimTool -FilePath $Entry.detail -Arguments @('uninstall')
                if ($run.ExitCode -ne 0) { throw 'a service could not be removed' }
            }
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

function Undo-SeriatimJournal {
    <#
    .SYNOPSIS
    Undo a journal's pending entries, newest first. A step that fails doesn't stop the others,
    except those it still needs, and stays pending. Returns the entries still pending.
    #>
    param([Parameter(Mandatory = $true)]$Journal)
    $entries = @($Journal.Entries)
    for ($index = $entries.Count - 1; $index -ge 0; $index--) {
        $entry = $entries[$index]
        if ($entry.state -ne 'pending') { continue }
        if (Test-SeriatimStillNeeded -Entry $entry -Entries $entries) { continue }
        try {
            Undo-SeriatimEntry -Entry $entry
            $entry.state = 'undone'
            Save-SeriatimJournal -Journal $Journal
        } catch {
            $entry.state = 'pending'
            Write-Warning "not undone: $($entry.kind) $($entry.target): $($_.Exception.Message)"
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
