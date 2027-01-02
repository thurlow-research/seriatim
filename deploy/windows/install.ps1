# Install the Seriatim sidecar and Ollama as two services on a Windows node (SPEC REQ-57;
# TD-slice-5 §2-§5). Run it elevated, from a clone of the release tag under %ProgramFiles%.
#
# This version does phase 1 and step 7 only: nothing that serves changes. Phase 2, the
# cut-over, is not implemented yet, so every run ends by undoing what phase 1 did and failing.
# Windows PowerShell 5.1.
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-rc\.[1-9][0-9]*)?$')]
    [string]$Tag,
    # A JSON array of {"id", "scope", "sha256"}: the key of the gateway and of any other client.
    [Parameter(Mandatory = $true)][string]$KeysFile,
    [Parameter(Mandatory = $true)][string[]]$GatewayAddress,
    [switch]$DirectUsersMoved,
    [string]$OllamaModels,
    [switch]$NewModelStore,
    [string]$OllamaDir,
    [ValidateRange(1, 65535)][int]$OllamaPort,
    # The node's own settings (`models`, `ollama`, `maintenance`, `capacity_probe`), as JSON.
    # Without it, an installed node keeps what it has.
    [string]$DeployConfig,
    # The rest are for tests.
    [string]$Checkout,
    [string]$ProgramFilesRoot,
    [string]$DataRoot,
    [string]$NvidiaSmi,
    [string]$ScriptsTop,
    [int]$ProbeSeconds = 60
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

# A module runs as it loads. So before the two below are loaded, code that is here checks
# them, this script's directory and each directory above it up to Program Files, by the rule
# of Test-SeriatimProtected.
$top = if ($ScriptsTop) { $ScriptsTop } elseif ($ProgramFilesRoot) { $ProgramFilesRoot } else {
    $env:ProgramFiles
}
$top = [IO.Path]::GetFullPath($top).TrimEnd('\')
$own = [IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\')
if (-not $own.StartsWith("$top\", [StringComparison]::OrdinalIgnoreCase)) { throw "$own is not under $top" }
$items = @()
for ($item = $own; $item.Length -ge $top.Length; $item = Split-Path -Parent $item) { $items = @($item) + $items }
$items += $PSCommandPath, (Join-Path $own 'common.psm1'), (Join-Path $own 'journal.psm1')
$trusted = @('S-1-5-32-544', 'S-1-5-18', 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464')
$write = 0x2 -bor 0x4 -bor 0x10 -bor 0x40 -bor 0x100 -bor 0x10000 -bor 0x40000 -bor 0x80000 -bor
0x40000000 -bor 0x10000000
$sid = [System.Security.Principal.SecurityIdentifier]
foreach ($item in $items) {
    if ((Get-Item -LiteralPath $item -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "$item is a reparse point"
    }
    $acl = Get-Acl -LiteralPath $item
    if ($trusted -notcontains $acl.GetOwner($sid).Value) {
        throw "$item has an owner that is not an administrator"
    }
    foreach ($rule in $acl.GetAccessRules($true, $true, $sid)) {
        if ($rule.AccessControlType -eq 'Allow' -and $trusted -notcontains $rule.IdentityReference.Value -and
            -not ($rule.PropagationFlags -band [System.Security.AccessControl.PropagationFlags]::InheritOnly) -and
            ([int]$rule.FileSystemRights -band $write)) {
            throw "$item can be written by someone who is not an administrator"
        }
    }
}
Import-Module (Join-Path $PSScriptRoot 'common.psm1')
Import-Module (Join-Path $PSScriptRoot 'journal.psm1')

# $PSScriptRoot is empty in a parameter's default under `powershell -File` on 5.1.
if (-not $Checkout) { $Checkout = Split-Path -Parent (Split-Path -Parent $PSScriptRoot) }
if (-not $ProgramFilesRoot) { $ProgramFilesRoot = $env:ProgramFiles }
if (-not $DataRoot) { $DataRoot = Join-Path $env:ProgramData 'seriatim' }
if (-not $NvidiaSmi) { $NvidiaSmi = Join-Path $env:SystemRoot 'System32\nvidia-smi.exe' }

$Repository = 'thurlow-research/seriatim'
$Root = Join-Path $ProgramFilesRoot 'seriatim'
$Staged = Join-Path $Root 'staged'
$OllamaService = 'seriatim-ollama'
$NodeService = 'seriatim-node'
$AdminKeyId = 'node-scripts'
# Unique to this run, so that undoing it can't remove a task someone else registered.
$ProbeTask = "seriatim-task-probe-$([guid]::NewGuid().ToString('N'))"
$Administrators = 'S-1-5-32-544'
$System = 'S-1-5-18'
$Users = 'S-1-5-32-545'

function Get-Grant([hashtable]$More = @{}) {
    $grant = @{ $Administrators = 'FullControl'; $System = 'FullControl' }
    foreach ($account in $More.Keys) { $grant[$account] = $More[$account] }
    return $grant
}

function Get-Field($Object, [string]$Name, $Default = $null) {
    if ($null -ne $Object) {
        $property = $Object.PSObject.Properties[$Name]
        if ($property -and $null -ne $property.Value) { return $property.Value }
    }
    return $Default
}

# Only the checkout's own tree has had its permissions checked, so Git must take nothing from
# outside it. A linked worktree, a shared object store and an included file all would.
function Assert-SelfContainedCheckout([string]$Path) {
    $git = Join-Path $Path '.git'
    $refused = "$Path is not a self-contained clone"
    if (-not (Test-Path -LiteralPath (Join-Path $git 'HEAD') -PathType Leaf)) {
        throw "${refused}: .git is not a repository directory"
    }
    foreach ($name in 'commondir', 'objects\info\alternates') {
        if (Test-Path -LiteralPath (Join-Path $git $name)) { throw "${refused}: it has .git\$name" }
    }
    foreach ($name in 'config', 'config.worktree') {
        $file = Join-Path $git $name
        # A section header can share its line with another, so it is looked for anywhere.
        if ((Test-Path -LiteralPath $file) -and (Get-Content -LiteralPath $file -Raw) -match '\[\s*include') {
            throw "${refused}: .git\$name includes another file"
        }
    }
}

# Run a program that has to succeed. Its output is not repeated in the error.
function Invoke-Step([string]$Step, [string]$FilePath, [string[]]$Arguments) {
    $run = Invoke-SeriatimTool -FilePath $FilePath -Arguments $Arguments
    if ($run.ExitCode -ne 0) { throw "$Step failed with exit code $($run.ExitCode)" }
    return ($run.Output -join "`n")
}

# A program the installer runs: a machine install that only administrators can change.
function Get-Program([string]$Directory, [string]$Relative) {
    $path = Join-Path (Join-Path $ProgramFilesRoot $Directory) $Relative
    if (-not (Test-Path -LiteralPath $path)) { throw "$path is not installed" }
    Assert-SeriatimProtectedTree -Path (Join-Path $ProgramFilesRoot $Directory) -Top $ProgramFilesRoot
    return $path
}

function Find-Python {
    $found = @(Get-ChildItem -LiteralPath $ProgramFilesRoot -Directory |
            Where-Object { $_.Name -match '^Python3(\d+)$' -and [int]$Matches[1] -ge 12 } |
            Sort-Object { [int]$_.Name.Substring(7) })
    if ($found.Count -eq 0) {
        throw ('no Python 3.12 or later is installed for all users: run ' +
            '"winget install --id Python.Python.3.12 --scope machine", then run this again')
    }
    return Get-Program $found[-1].Name 'python.exe'
}

# The commit the tag names on GitHub; an annotated tag is followed to its commit.
function Get-TagCommit([string]$Gh) {
    $text = Invoke-Step 'reading the tag' $Gh @('api', "repos/$Repository/git/ref/tags/$Tag")
    $object = (ConvertFrom-Json -InputObject $text).object
    if ($object.type -eq 'tag') {
        $text = Invoke-Step 'reading the tag' $Gh @('api', "repos/$Repository/git/tags/$($object.sha)")
        $object = (ConvertFrom-Json -InputObject $text).object
    }
    if ($object.type -ne 'commit' -or $object.sha -notmatch '^[0-9a-f]{40}$') {
        throw "$Tag does not name a commit"
    }
    return [string]$object.sha
}

function Get-Hash([string]$Path) {
    return ((Get-SeriatimFileLine -Path $Path) -split ' ', 2)[0].ToLowerInvariant()
}

# The release's wheel, verified as REQ-68a requires.
function Get-Wheel([string]$Gh, [string]$Commit, [string]$Version, [string]$Directory) {
    $text = Invoke-Step 'reading the release' $Gh @(
        'release', 'view', $Tag, '--repo', $Repository, '--json', 'isDraft,isPrerelease')
    $release = ConvertFrom-Json -InputObject $text
    if ($release.isDraft) { throw 'the release is a draft' }
    if ($release.isPrerelease -and $Tag -notmatch '-rc\.') { throw 'a full tag names a pre-release' }
    $name = "seriatim_node-$Version-py3-none-any.whl"
    $null = Invoke-Step 'downloading the release' $Gh @(
        'release', 'download', $Tag, '--repo', $Repository, '--dir', $Directory,
        '--pattern', $name, '--pattern', 'SHA256SUMS')
    $wheel = Join-Path $Directory $name
    $sums = @(Get-Content -LiteralPath (Join-Path $Directory 'SHA256SUMS') |
            Where-Object { $_ -cmatch ('^[0-9a-f]{64}  ' + [regex]::Escape($name) + '$') })
    if ($sums.Count -ne 1 -or $sums[0].Substring(0, 64) -ne (Get-Hash $wheel)) {
        throw 'the wheel does not match the release checksum list'
    }
    $null = Invoke-Step 'verifying the attestation' $Gh @(
        'attestation', 'verify', $wheel, '--repo', $Repository,
        '--signer-workflow', "$Repository/.github/workflows/release.yml",
        '--source-ref', "refs/tags/$Tag", '--source-digest', $Commit, '--deny-self-hosted-runners')
    return $wheel
}

function Read-Keys {
    $parsed = ConvertFrom-Json -InputObject (Get-Content -LiteralPath $KeysFile -Raw -Encoding UTF8)
    $seen = @{ $AdminKeyId = $true }
    foreach ($entry in @($parsed)) {
        $id = [string](Get-Field $entry 'id')
        $scope = [string](Get-Field $entry 'scope')
        $hash = [string](Get-Field $entry 'sha256')
        if ($id -cnotmatch '^[a-z0-9][a-z0-9-]{0,31}$' -or $seen.ContainsKey($id) -or
            @('infer', 'control', 'admin') -cnotcontains $scope -or $hash -notmatch '^[0-9a-fA-F]{64}$') {
            throw 'the keys file has an entry with a bad or repeated id, a bad scope or a bad sha256'
        }
        $seen[$id] = $true
        [pscustomobject]@{ id = $id; scope = $scope; sha256 = $hash }
    }
    if ($seen.Count -eq 1) { throw 'the keys file names no key' }
}

# A TOML basic string.
function ConvertTo-Toml([string]$Value) {
    if ($Value -match '[\x00-\x1F\x7F]') { throw 'a setting holds a control character' }
    return '"' + $Value.Replace('\', '\\').Replace('"', '\"') + '"'
}

function Get-NodeToml($Settings, $Keys) {
    $ollama = $Settings.ollama
    $lines = @(
        'listen_host = "0.0.0.0"', 'listen_port = 11434',
        "ollama_url = $(ConvertTo-Toml "http://127.0.0.1:$($Settings.ollama_port)")",
        "ollama_service = $(ConvertTo-Toml $OllamaService)")
    foreach ($pair in @(
            @('context_length', 'ollama_context_length'), @('kv_cache_type', 'ollama_kv_cache_type'),
            @('flash_attention', 'ollama_flash_attention'),
            @('cuda_visible_devices', 'cuda_visible_devices'),
            @('cuda_device_order', 'cuda_device_order'))) {
        $value = Get-Field $ollama $pair[0]
        if ($null -eq $value) { continue }
        $text = if ($value -is [bool]) { ([string]$value).ToLowerInvariant() }
        elseif ($pair[0] -eq 'context_length') { [string][int]$value }
        else { ConvertTo-Toml ([string]$value) }
        $lines += "$($pair[1]) = $text"
    }
    if ($Settings.capacity_probe) { $lines += "capacity_probe = $(ConvertTo-Toml $Settings.capacity_probe)" }
    foreach ($key in $Keys) {
        $lines += '', '[[keys]]', "id = $(ConvertTo-Toml $key.id)",
        "scope = $(ConvertTo-Toml $key.scope)", "sha256 = $(ConvertTo-Toml $key.sha256)"
    }
    return $lines
}

# The optional variables of Ollama's service: written only when the deploy config gives them.
function Get-OllamaEnvironment($Ollama) {
    $table = @{}
    foreach ($pair in @(
            @('context_length', 'OLLAMA_CONTEXT_LENGTH'), @('kv_cache_type', 'OLLAMA_KV_CACHE_TYPE'),
            @('flash_attention', 'OLLAMA_FLASH_ATTENTION'),
            @('cuda_visible_devices', 'CUDA_VISIBLE_DEVICES'),
            @('cuda_device_order', 'CUDA_DEVICE_ORDER'))) {
        $value = Get-Field $Ollama $pair[0]
        if ($null -eq $value) { continue }
        $table[$pair[1]] = if ($value -is [bool]) { ([string]$value).ToLowerInvariant() } else { [string]$value }
    }
    return $table
}

# The directory of Ollama's program: -OllamaDir, or the running ollama.exe's.
function Find-OllamaDirectory {
    if ($OllamaDir) { return $OllamaDir }
    $found = @(Get-SeriatimProcess | Where-Object { $_.Name -eq 'ollama.exe' -and $_.ExecutablePath } |
            ForEach-Object { Split-Path -Parent $_.ExecutablePath } | Sort-Object -Unique)
    if ($found.Count -ne 1) { throw "found $($found.Count) running Ollama directories; give -OllamaDir" }
    return $found[0]
}

# The copy's name. The program is not run for it: its source can be a user's to write.
function Get-OllamaVersion([string]$Directory) {
    $program = Join-Path $Directory 'ollama.exe'
    if (-not (Test-Path -LiteralPath $program)) { throw "$Directory holds no ollama.exe" }
    $version = [string](Get-Item -LiteralPath $program).VersionInfo.ProductVersion
    if ($version -match '^\d+(\.\d+)+$') { return $version }
    return (Get-Hash $program).Substring(0, 12)
}

# Journal what undoes this, then create the directory or replace its rules.
function New-JournalledDirectory($Journal, [string]$Path, [hashtable]$Grant) {
    if (-not (Test-Path -LiteralPath $Path)) {
        Add-SeriatimJournalEntry -Journal $Journal -Kind path -Target $Path
    } elseif ($Grant) {
        Add-SeriatimJournalEntry -Journal $Journal -Kind acl -Target $Path `
            -Previous (Get-SeriatimSddl -Path $Path)
    }
    if ($Grant) { Protect-SeriatimPath -Path $Path -Grant $Grant }
    else { $null = New-Item -ItemType Directory -Force -Path $Path }
}

function Write-ProtectedFile([string]$Path, [string[]]$Lines, [hashtable]$Grant) {
    # The file is created with its access rules, so nobody else can ever hold a handle to it.
    $stream = New-SeriatimProtectedFile -Path $Path -Grant $Grant
    try {
        # No BOM: the TOML and JSON readers refuse one.
        $writer = New-Object System.IO.StreamWriter($stream, (New-Object System.Text.UTF8Encoding $false))
        foreach ($line in $Lines) { $writer.WriteLine($line) }
        $writer.Flush()
    } finally {
        $stream.Dispose()
    }
}

function Test-Probe($Journal, [string]$Scripts) {
    $marker = Join-Path $Staged 'probe.marker'
    if (Test-Path -LiteralPath $marker) { Remove-Item -LiteralPath $marker -Force }
    Add-SeriatimJournalEntry -Journal $Journal -Kind task -Target $ProbeTask
    $powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $arguments = '-NoProfile -ExecutionPolicy Bypass -File "{0}" -Marker "{1}"' -f
        (Join-Path $Scripts 'task-probe.ps1'), $marker
    Register-SeriatimTask -Name $ProbeTask -FilePath $powershell -Arguments $arguments
    try {
        Start-SeriatimTask -Name $ProbeTask
        $until = (Get-Date).AddSeconds($ProbeSeconds)
        while (-not (Test-Path -LiteralPath $marker)) {
            if ((Get-Date) -ge $until) { throw 'a SYSTEM task could not run a script' }
            Start-Sleep -Milliseconds 200
        }
        Remove-Item -LiteralPath $marker -Force
    } finally {
        Unregister-SeriatimTask -Name $ProbeTask
    }
}

# An address as it compares: with its zone, and an IPv4-mapped one as IPv4.
function ConvertTo-ComparedAddress([string]$Text) {
    $address = [System.Net.IPAddress]::Parse($Text)
    if ($address.IsIPv4MappedToIPv6) { $address = $address.MapToIPv4() }
    return $address
}

# How many open connections to the sidecar's port are not known to come from this host or a
# gateway. A link-local address names a peer only with its zone, so one without is not known.
function Get-DirectConnectionCount([string[]]$Gateways) {
    $allowed = @(@(Get-SeriatimHostAddress) + $Gateways | ForEach-Object {
            (ConvertTo-ComparedAddress $_).ToString() })
    $direct = @(Get-SeriatimRemoteAddress -Port 11434 | ForEach-Object { ConvertTo-ComparedAddress $_ } |
            Where-Object {
                -not [System.Net.IPAddress]::IsLoopback($_) -and
                (($_.IsIPv6LinkLocal -and $_.ScopeId -eq 0) -or $allowed -notcontains $_.ToString())
            })
    return $direct.Count
}

# Why the firewall item (§6) could not pass after step 10, judged against the listeners the
# install will create, the venv's Python first. A local rule that admits nothing else is disabled
# there, so it is no bar. A rule for the base Python also admits every other script it runs.
function Get-FirewallBar([string[]]$Gateways, [int]$OllamaPort, [string[]]$Programs) {
    $profiles = @(Get-SeriatimFirewallProfile)
    if ($profiles.Count -ne 3) { 'the three firewall profiles were not read' }
    Get-SeriatimProfileProblem -Profiles $profiles -Loopback @(Get-SeriatimLoopbackAlias)
    foreach ($address in $Gateways) {
        if ((Get-SeriatimNetworkCategory -Address $address) -ne 'Private') {
            'the interface that routes to a gateway is not on the Private profile'
        }
    }
    $ports = @("$OllamaPort", '11434')
    foreach ($rule in @(Get-SeriatimFirewallRule)) {
        if (-not ((Test-SeriatimRuleReach $rule $OllamaPort @() $OllamaService) -or
                (Test-SeriatimRuleReach $rule 11434 $Programs $NodeService))) { continue }
        if ($rule.Source -ne 'Local') {
            "the Group Policy rule '$($rule.Name)' reaches the port of Ollama or the sidecar"
            continue
        }
        $program = [Environment]::ExpandEnvironmentVariables($rule.Program)
        $alone = @($rule.LocalPort | Where-Object { $ports -notcontains [string]$_ }).Count -eq 0 -or
            ($program -split '\\')[-1] -eq 'ollama.exe' -or $program -eq $Programs[0] -or
            @($OllamaService, $NodeService) -contains $rule.Service
        if (-not $alone) {
            "the rule '$($rule.Name)' reaches the port of Ollama or the sidecar and admits more"
        }
    }
}

# The interpreters that will listen for the sidecar: the venv's, and the one it launches.
# A kept venv may name an interpreter that is gone, or none: its launcher could not start.
function Get-SidecarProgram([string]$VenvPython) {
    $venv = Split-Path -Parent (Split-Path -Parent $VenvPython)
    $config = Join-Path $venv 'pyvenv.cfg'
    $base = ''
    if (Test-Path -LiteralPath $config) {
        $line = @(Get-Content -LiteralPath $config -Encoding UTF8 | Where-Object { $_ -match '^\s*home\s*=' })
        if ($line.Count -gt 0) { $base = ($line[0] -split '=', 2)[1].Trim() }
    }
    if (-not $base -or -not (Test-Path -LiteralPath (Join-Path $base 'python.exe'))) {
        throw "$venv has no usable home in pyvenv.cfg: repair the venv, then run this again"
    }
    $VenvPython
    Join-Path $base 'python.exe'
}

# --- step 1: what must hold before anything is read or changed --------------------------------

if (-not (Test-SeriatimElevated)) { throw 'run this from an elevated session' }
Assert-SeriatimProtectedTree -Path $Checkout -Top $ProgramFilesRoot
Assert-SelfContainedCheckout $Checkout
# The installer writes there, which would change the checkout under it.
$separator = [IO.Path]::DirectorySeparatorChar
$here = [IO.Path]::GetFullPath($Checkout).TrimEnd('\') + $separator
$there = [IO.Path]::GetFullPath($Root).TrimEnd('\') + $separator
if ($here.StartsWith($there, [StringComparison]::OrdinalIgnoreCase) -or
    $there.StartsWith($here, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'clone the checkout outside the install directory, for example to seriatim-src'
}
$policy = @(Get-SeriatimPolicyScope | Where-Object { @('Restricted', 'AllSigned') -contains $_ })
if ($policy.Count -gt 0) { throw 'Group Policy blocks scripts (Restricted or AllSigned)' }

$dataExisted = Test-Path -LiteralPath $DataRoot
$journals = @(Get-SeriatimJournalList -DataRoot $DataRoot)
if (@($journals | Where-Object { $_.Status -eq 'open' }).Count -gt 0) {
    throw 'an earlier run left an unfinished journal'
}
$installed = @($journals | Where-Object { $_.Status -eq 'complete' }).Count -gt 0
if (-not $installed -and (Test-Path -LiteralPath (Join-Path $DataRoot 'node.toml'))) {
    throw "$DataRoot already holds a node.toml that no install of this installer completed"
}

$current = $null
if ($installed) { $current = Read-SeriatimDeployConfig -Path (Join-Path $Root 'scripts\seriatim-deploy.json') }
$given = $current
if ($DeployConfig) { $given = Read-SeriatimDeployConfig -Path $DeployConfig }
$probe = [string](Get-Field $given 'capacity_probe')
if ($probe -ne 'cpu-only' -and -not (Test-Path -LiteralPath $NvidiaSmi)) {
    throw 'nvidia-smi is not installed, and the deploy config does not say cpu-only'
}
if (-not $installed) {
    if ([bool]$OllamaModels -eq [bool]$NewModelStore) { throw 'give -OllamaModels or -NewModelStore' }
    if ($OllamaModels -and -not (Test-Path -LiteralPath $OllamaModels -PathType Container)) {
        throw "$OllamaModels is not a directory"
    }
    # Its access rules are changed, and put back, by path.
    if ($OllamaModels -and -not (Get-SeriatimDirectoryId -Path $OllamaModels)) {
        throw "$OllamaModels is reached through a link, or can't be identified; give its real path"
    }
}
$gateways = @($GatewayAddress | ForEach-Object { $_ -split ',' } | ForEach-Object {
        [System.Net.IPAddress]::Parse($_.Trim()).ToString()
    })
$keys = @(Read-Keys)

# Nothing in this user's environment steers Git or gh: a Git variable can name a program to
# run, and GH_HOST decides which server vouches for the commit.
foreach ($item in @(Get-ChildItem Env: | Where-Object { $_.Name -like 'GIT_*' -or $_.Name -like 'GH_*' })) {
    Remove-Item -LiteralPath "Env:$($item.Name)"
}
$env:GIT_CONFIG_GLOBAL = 'NUL'
$env:GH_HOST = 'github.com'
# pip reads no configuration file, which could install outside the venv, where no undo reaches.
# pip compares this with os.devnull, case and all, and --isolated doesn't cover it.
$env:PIP_CONFIG_FILE = 'nul'

$git = Get-Program 'Git' 'cmd\git.exe'
$gh = Get-Program 'GitHub CLI' 'gh.exe'
$python = Find-Python
$null = Invoke-Step 'gh has no working login; gh auth status' $gh @('auth', 'status')

# --- step 2: this checkout is the release --------------------------------------------------


# The repository is named, so Git can't go looking for another one above the checkout. The
# user's own attributes and ignore files are read even without a global config, and can drop or
# rewrite what `archive` extracts, or hide a file from `status`.
$repo = @('-C', $Checkout, "--git-dir=$(Join-Path $Checkout '.git')", "--work-tree=$Checkout",
    '-c', 'core.attributesFile=NUL', '-c', 'core.excludesFile=NUL', '-c', 'core.fsmonitor=false')
$dirty = Invoke-Step 'git status' $git ($repo + @('status', '--porcelain', '--untracked-files=all'))
if ($dirty.Trim()) { throw 'the checkout has changed or untracked files' }
$head = (Invoke-Step 'git rev-parse' $git ($repo + @('rev-parse', 'HEAD'))).Trim()
$commit = Get-TagCommit $gh
if ($head -cne $commit) { throw "the checkout is not at the commit $Tag names on GitHub" }

# --- the journal: from here on, a failure undoes what was journalled ---------------------------

# Held until the process leaves the block below, so two runs can't share a journal or a
# download directory.
$lock = Enter-SeriatimInstallLock -Path (Join-Path $ProgramFilesRoot 'seriatim-install.lock')
$journal = $null
try {
    # A tree this run would write and run files in has to be the administrators' already.
    if (Test-Path -LiteralPath $Root) {
        Assert-SeriatimProtectedTree -Path $Root -Top $ProgramFilesRoot
        if (-not $installed -and @(Get-SeriatimChild -Path $Root).Count -gt 0) {
            throw "$Root already exists and holds files no completed install put there"
        }
    }
    if ($dataExisted) {
        # Another run may have started since step 1 read the journals.
        if (@(Get-SeriatimJournalList -DataRoot $DataRoot).Count -ne $journals.Count) {
            throw 'another run of the installer has added a journal'
        }
        Assert-SeriatimProtected -Path (Join-Path $DataRoot 'journal')
        $journal = New-SeriatimJournal -DataRoot $DataRoot
    } else {
        # Any user can make folders in ProgramData. The root is built beside its place, with its
        # first journal, and renamed there: a rename fails when the target exists, and an
        # interruption leaves no root without a journal.
        $taken = "$DataRoot was made by someone else"
        if (Test-Path -LiteralPath $DataRoot) { throw $taken }
        $new = "$DataRoot.new-$([guid]::NewGuid().ToString('N'))"
        try {
            Protect-SeriatimPath -Path $new -Grant (Get-Grant @{ $Users = 'ReadAndExecute' })
            Assert-SeriatimProtected -Path $new
            Protect-SeriatimPath -Path (Join-Path $new 'journal') -Grant (Get-Grant)
            $first = New-SeriatimJournal -DataRoot $new
            try { [IO.Directory]::Move($new, $DataRoot) } catch { throw $taken }
            $first.Path = Join-Path (Join-Path $DataRoot 'journal') '1.json'
            $journal = $first
        } finally {
            if (Test-Path -LiteralPath $new) { Remove-Item -LiteralPath $new -Recurse -Force }
        }
    }

    New-JournalledDirectory $journal $Root $null
    $download = Join-Path $Root 'download'
    if (Test-Path -LiteralPath $download) { Remove-Item -LiteralPath $download -Recurse -Force }
    New-JournalledDirectory $journal $download (Get-Grant)
    if (Test-Path -LiteralPath $Staged) { Remove-Item -LiteralPath $Staged -Recurse -Force }
    New-JournalledDirectory $journal $Staged (Get-Grant)

    # Everything this run takes from the checkout, from the verified commit's objects and never
    # the working files, which can change under it.
    $archive = Join-Path $download 'scripts.zip'
    $null = Invoke-Step 'git archive' $git ($repo + @(
            'archive', '--format=zip', '-o', $archive, $commit, 'deploy/windows'))
    $source = Join-Path $download 'source'
    Expand-Archive -LiteralPath $archive -DestinationPath $source
    $inputs = Join-Path $source 'deploy\windows'

    # --- steps 3 and 4: the venv, unless the installed tag's is kept ------------------------
    $version = $Tag.Substring(1) -replace '-rc\.', 'rc'
    $venv = Join-Path $Root "venv\$version"
    $venvPython = Join-Path $venv 'Scripts\python.exe'
    if ([string](Get-Field $current 'tag') -cne $Tag) {
        $wheel = Get-Wheel $gh $commit $version $download
        if (Test-Path -LiteralPath $venv) { throw "$venv already exists" }
        New-JournalledDirectory $journal (Split-Path -Parent $venv) $null
        Add-SeriatimJournalEntry -Journal $journal -Kind path -Target $venv
        $null = Invoke-Step 'creating the venv' $python @('-I', '-m', 'venv', $venv)
        $pip = @('-I', '-m', 'pip', '--isolated', 'install')
        $requirements = Join-Path $inputs 'requirements.txt'
        # Wheels only: building a source archive runs its code, elevated.
        $null = Invoke-Step 'installing the dependencies (wheels only)' $venvPython (
            $pip + @('--require-hashes', '--only-binary', ':all:', '-r', $requirements))
        $null = Invoke-Step 'installing the wheel' $venvPython ($pip + @('--no-deps', $wheel))
    }

    # --- step 5: WinSW, the staged scripts and the task probe --------------------------------
    $pin = (Get-Content -LiteralPath (Join-Path $inputs 'winsw.sha256') -Raw).Trim() -split '\s+'
    $winsw = Join-Path $download 'WinSW-x64.exe'
    Save-SeriatimDownload -Uri $pin[2] -Path $winsw
    if ((Get-Hash $winsw) -ne $pin[0]) { throw 'WinSW does not match its pinned SHA-256' }

    $stagedScripts = Join-Path $Staged 'scripts'
    $null = New-Item -ItemType Directory -Path $stagedScripts
    Copy-Item -Path (Join-Path $inputs '*') -Destination $stagedScripts -Recurse
    Test-Probe $journal $stagedScripts

    # --- step 6: Ollama's copy, the configs and the services ----------------------------------
    if ($installed -and -not $OllamaDir) {
        $ollama = [string]$current.ollama_dir
    } else {
        $from = Find-OllamaDirectory
        $ollama = Join-Path $Root "ollama\$(Get-OllamaVersion $from)"
        if (-not (Test-Path -LiteralPath $ollama)) {
            $links = @(Get-ChildItem -LiteralPath $from -Recurse -Force | Where-Object {
                    $_.Attributes -band [IO.FileAttributes]::ReparsePoint })
            if ($links.Count -gt 0) { throw "$from holds a reparse point" }
            New-JournalledDirectory $journal (Split-Path -Parent $ollama) $null
            Add-SeriatimJournalEntry -Journal $journal -Kind path -Target $ollama
            Copy-Item -LiteralPath $from -Destination $ollama -Recurse
        }
    }

    $models = [string](Get-Field $current 'ollama_models')
    if ($OllamaModels) { $models = [IO.Path]::GetFullPath($OllamaModels) }
    if ($NewModelStore) { $models = Join-Path $DataRoot 'models' }
    $port = [int](Get-Field $current 'ollama_port' 11435)
    if ($OllamaPort) { $port = $OllamaPort }
    if ($port -eq 11434) { throw "Ollama's port can't be the sidecar's" }
    $admin = [string](Get-Field $current 'admin_key')
    if ($admin) {
        $sha = [System.Security.Cryptography.SHA256]::Create()
        $adminHash = ([BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::ASCII.GetBytes($admin))) -replace '-').ToLowerInvariant()
        $sha.Dispose()
    } else {
        $new = New-SeriatimKey
        $admin = $new.Key
        $adminHash = $new.Sha256
    }
    $settings = [pscustomobject]@{
        tag = $Tag; ollama_dir = $ollama; ollama_models = $models; ollama_port = $port
        gateway_addresses = $gateways; admin_key = $admin; capacity_probe = $probe
        models = @(Get-Field $given 'models' @()); ollama = Get-Field $given 'ollama'
        maintenance = Get-Field $given 'maintenance'
    }

    # windows_exporter is read, never changed.
    $metrics = ''
    $exporter = @(Get-SeriatimService -Name 'windows_exporter' | Where-Object { $_.ProcessId -ne 0 })
    if ($exporter.Count -eq 1) {
        $running = @(Get-SeriatimProcess | Where-Object { $_.ProcessId -eq $exporter[0].ProcessId })
        if ($running.Count -eq 1 -and $running[0].CommandLine) {
            $found = Get-SeriatimExporterSetting -CommandLine $running[0].CommandLine
            # Access is granted there, so only a full path with no link in it is used.
            if ($found.Enabled -and $found.Directories.Count -gt 0) {
                $first = $found.Directories[0]
                if ((Test-SeriatimFullPath -Path $first) -and
                    (Test-Path -LiteralPath $first -PathType Container) -and
                    (Get-SeriatimDirectoryId -Path $first)) { $metrics = $first }
            }
        }
    }
    if (-not $metrics) { Write-SeriatimLog -Message 'no usable textfile collector directory found; metrics are not set up' }

    # An installed node changes no live file here: everything goes to `staged`.
    $target = $Root
    $configDirectory = $DataRoot
    if ($installed) { $target = $Staged; $configDirectory = $Staged }
    $scripts = Join-Path $target 'scripts'
    $wrappers = Join-Path $target 'winsw'
    if (-not $installed) {
        New-JournalledDirectory $journal $scripts $null
        Copy-Item -Path (Join-Path $stagedScripts '*') -Destination $scripts -Recurse -Force
    }
    New-JournalledDirectory $journal $wrappers $null

    $values = @{
        ROOT = $Root; DATA = $DataRoot; OLLAMA_PORT = "$port"; OLLAMA_MODELS = $models
        MAX_LOADED_MODELS = [string](Get-Field $settings.ollama 'max_loaded_models' 3)
        KEEP_ALIVE = [string](Get-Field $settings.ollama 'keep_alive' '5m')
        MAX_QUEUE = [string](Get-Field $settings.ollama 'max_queue' 4)
    }
    $environments = @{
        $OllamaService = Get-OllamaEnvironment $settings.ollama
        $NodeService   = @{}
    }
    if ($metrics) { $environments[$NodeService]['SERIATIM_NODE_METRICS_TEXTFILE_DIR'] = $metrics }
    $programs = @{ $OllamaService = Join-Path $ollama 'ollama.exe'; $NodeService = $venvPython }
    foreach ($service in $OllamaService, $NodeService) {
        $values['PROGRAM'] = $programs[$service]
        $xml = Get-SeriatimServiceXml -Template (Join-Path $stagedScripts "$service.xml") `
            -Values $values -Environment $environments[$service]
        [IO.File]::WriteAllText((Join-Path $wrappers "$service.xml"), $xml,
            (New-Object System.Text.UTF8Encoding $false))
        Copy-Item -LiteralPath $winsw -Destination (Join-Path $wrappers "$service.exe")
    }

    $configFile = Join-Path $configDirectory 'node.toml'
    if (-not $installed) {
        Add-SeriatimJournalEntry -Journal $journal -Kind path -Target $configFile
    }
    $entries = @($keys) + [pscustomobject]@{ id = $AdminKeyId; scope = 'admin'; sha256 = $adminHash }
    $toml = @(Get-NodeToml $settings $entries)
    $deployFile = Join-Path $scripts 'seriatim-deploy.json'
    Write-ProtectedFile $deployFile @(ConvertTo-Json -InputObject $settings -Depth 6) (Get-Grant)

    if ($installed) {
        Write-ProtectedFile $configFile $toml (Get-Grant)
    } else {
        foreach ($service in $OllamaService, $NodeService) {
            $wrapper = Join-Path $wrappers "$service.exe"
            if (@(Get-SeriatimService -Name $service).Count -gt 0) { throw "a service $service already exists" }
            Add-SeriatimJournalEntry -Journal $journal -Kind service -Target $service -Detail $wrapper
            $null = Invoke-Step "registering $service" $wrapper @('install')
            $control = Join-Path $env:SystemRoot 'System32\sc.exe'
            $null = Invoke-Step "setting the account of $service" $control @(
                'config', $service, 'obj=', "NT SERVICE\$service")
            if ($service -eq $NodeService) {
                # Windows can't start a disabled service; §5 holds it so until the firewall passes.
                $null = Invoke-Step "disabling $service" $control @('config', $service, 'start=', 'disabled')
            }
        }

        # The accounts resolve only now that the services exist.
        $node = "NT SERVICE\$NodeService"
        $llm = "NT SERVICE\$OllamaService"
        Write-ProtectedFile $configFile $toml (Get-Grant @{ $node = 'Read' })
        foreach ($name in 'run', 'state') {
            New-JournalledDirectory $journal (Join-Path $DataRoot $name) (Get-Grant @{ $node = 'Modify' })
        }
        $logs = Join-Path $DataRoot 'logs'
        New-JournalledDirectory $journal $logs (Get-Grant @{ $Users = 'ReadAndExecute' })
        New-JournalledDirectory $journal (Join-Path $logs $NodeService) (Get-Grant @{ $node = 'Modify' })
        New-JournalledDirectory $journal (Join-Path $logs $OllamaService) (Get-Grant @{ $llm = 'Modify' })
        # Models are never deleted, so a new store is not journalled; only its access is.
        # A store that was there is put back whole. A second record of one account's rules, taken
        # after the replacement, could undo that on a retry.
        $reused = $NewModelStore -and (Test-Path -LiteralPath $models)
        if ($reused) {
            Add-SeriatimJournalEntry -Journal $journal -Kind acl -Target $models `
                -Previous (Get-SeriatimSddl -Path $models)
        }
        if ($NewModelStore) { Protect-SeriatimPath -Path $models -Grant (Get-Grant) }
        if (-not $reused) {
            Add-SeriatimJournalEntry -Journal $journal -Kind ace -Target $models -Detail $llm `
                -Previous @(Get-SeriatimAce -Path $models -Account $llm)
        }
        Add-SeriatimAce -Path $models -Account $llm -Rights 'Modify'

        $environment = @{}
        foreach ($item in @(Get-ChildItem Env:)) {
            if ($item.Name -notmatch '^(SERIATIM_|OLLAMA_|CUDA_)') { $environment[$item.Name] = $item.Value }
        }
        $environment['SERIATIM_NODE_CONFIG'] = $configFile
        $run = Invoke-SeriatimProgram -FilePath $venvPython -Arguments '-I -m seriatim_node init-state' `
            -Environment $environment
        if ($run.ExitCode -ne 0) { throw 'init-state failed' }

        if ($metrics) {
            Add-SeriatimJournalEntry -Journal $journal -Kind ace -Target $metrics -Detail $node `
                -Previous @(Get-SeriatimAce -Path $metrics -Account $node)
            Add-SeriatimAce -Path $metrics -Account $node -Rights 'Modify'
        }
    }
    Remove-Item -LiteralPath $download -Recurse -Force

    # --- step 7: what must hold before the cut-over -----------------------------------------
    if (-not $DirectUsersMoved) { throw 'move the direct users first, then give -DirectUsersMoved' }
    $direct = Get-DirectConnectionCount $gateways
    if ($direct -gt 0) {
        throw "$direct connection(s) to 11434 come from neither this host nor the gateway"
    }
    $bars = @(Get-FirewallBar $gateways $port @(Get-SidecarProgram $venvPython))
    if ($bars.Count -gt 0) { throw "the firewall check could not pass: $($bars -join '; ')" }

    # Phase 2 (the cut-over) comes with S5-4c.
    throw 'phase 1 succeeded, but phase 2 is not implemented yet, so it is undone'
} finally {
    # Also on Ctrl+C, which runs no catch. Every run ends here until phase 2 exists.
    try {
        if ($journal) {
            $pending = @(Undo-SeriatimJournal -Journal $journal)
            if ($pending.Count -gt 0) {
                Write-SeriatimLog -Level ERROR -Message (
                    "$($pending.Count) change(s) could not be undone; see the journal")
            }
        }
    } finally {
        $lock.Close()
    }
}
