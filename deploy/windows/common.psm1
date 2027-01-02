# What the Windows deploy scripts share (TD-slice-5 §1): logging and the deploy config.
# Each system call a script makes is wrapped here, so that Pester can stub it; a wrapper is
# added with the first script that calls it. Windows PowerShell 5.1.

Set-StrictMode -Version 2.0
# A module doesn't get the calling script's preference. Without this, a path that can't be read
# (access denied) reads as absent.
$ErrorActionPreference = 'Stop'

# The installer's one inbound rule (TD-slice-5 §4 step 10), which §6 requires unaltered.
$script:GatewayRuleName = 'seriatim-node-gateway'

function Write-SeriatimLog {
    <#
    .SYNOPSIS
    Write one log line, "<UTC time> <level> <message>", to the output and to a log file.
    A line break in the message becomes a space. Never pass a key or an address.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][AllowEmptyString()][string]$Message,
        [ValidateSet('INFO', 'WARN', 'ERROR')][string]$Level = 'INFO',
        [string]$Path
    )
    $time = [DateTime]::UtcNow.ToString(
        "yyyy-MM-dd'T'HH:mm:ss'Z'", [Globalization.CultureInfo]::InvariantCulture)
    $line = '{0} {1} {2}' -f $time, $Level.ToUpperInvariant(), ($Message -replace '[\r\n]+', ' ')
    if ($Path) {
        Add-Content -LiteralPath $Path -Value $line -Encoding UTF8 -ErrorAction Stop
    }
    Write-Output $line
}

function Read-SeriatimDeployConfig {
    <#
    .SYNOPSIS
    Read the deploy config, a JSON object. It holds a key, so no error repeats its content.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory = $true)][string]$Path)
    try {
        $text = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 -ErrorAction Stop
    } catch {
        throw "the deploy config can't be read: $Path"
    }
    # ConvertFrom-Json also takes an array or a bare value, and its error quotes its input.
    if ($null -eq $text -or -not $text.TrimStart().StartsWith('{')) {
        throw "the deploy config isn't a JSON object: $Path"
    }
    try {
        $config = ConvertFrom-Json -InputObject $text -ErrorAction Stop
    } catch {
        throw "the deploy config isn't valid JSON: $Path"
    }
    return $config
}

function Get-SeriatimGatewayRuleName {
    return $script:GatewayRuleName
}

function Get-SeriatimListener {
    # Every TCP listener on a port, as {LocalAddress, ProcessId}.
    param([Parameter(Mandatory = $true)][int]$Port)
    # Filtered here: asking for a port with no listener is an error, not an empty answer.
    foreach ($item in @(Get-NetTCPConnection -State Listen -ErrorAction Stop)) {
        if ($item.LocalPort -eq $Port) {
            [pscustomobject]@{ LocalAddress = $item.LocalAddress; ProcessId = [int]$item.OwningProcess }
        }
    }
}

function Get-SeriatimService {
    # A service, or nothing when there is none of that name. ProcessId is 0 when stopped.
    # StartMode is Auto, Manual or Disabled; State is Stopped, Running or a pending state.
    param([Parameter(Mandatory = $true)][ValidatePattern('^[A-Za-z0-9_.-]+$')][string]$Name)
    Get-CimInstance -ClassName Win32_Service -Filter "Name = '$Name'" -ErrorAction Stop |
        ForEach-Object {
            [pscustomobject]@{
                Name = $_.Name; ProcessId = [int]$_.ProcessId
                State = [string]$_.State; StartMode = [string]$_.StartMode
            }
        }
}

function Get-SeriatimProcess {
    Get-CimInstance -ClassName Win32_Process -ErrorAction Stop | ForEach-Object {
        [pscustomobject]@{
            ProcessId = [int]$_.ProcessId; ParentProcessId = [int]$_.ParentProcessId
            Name = [string]$_.Name; CommandLine = $_.CommandLine; CreationDate = $_.CreationDate
            ExecutablePath = $_.ExecutablePath
        }
    }
}

function Get-SeriatimUserProfile {
    Get-CimInstance -ClassName Win32_UserProfile -Filter 'Special = FALSE' -ErrorAction Stop |
        ForEach-Object { [pscustomobject]@{ Sid = $_.SID; LocalPath = $_.LocalPath } }
}

function Read-SeriatimRunKey {
    param([Parameter(Mandatory = $true)][string]$Key)
    if (-not (Test-Path -LiteralPath $Key -ErrorAction Stop)) { return }
    $item = Get-Item -LiteralPath $Key -ErrorAction Stop
    try {
        foreach ($name in $item.GetValueNames()) {
            [pscustomobject]@{ Name = $name; Data = [string]$item.GetValue($name) }
        }
    } finally {
        $item.Close()  # an open handle would stop a loaded hive from unloading
    }
}

function Dismount-SeriatimHive {
    # Unload a hive this module loaded, retrying while something (an antivirus scan) holds it.
    param([Parameter(Mandatory = $true)][string]$Mount)
    # Under 'Stop', 5.1 turns a redirected native error into a terminating one.
    $ErrorActionPreference = 'Continue'
    for ($try = 1; $try -le 10; $try++) {
        [GC]::Collect()
        [GC]::WaitForPendingFinalizers()
        & "$env:SystemRoot\System32\reg.exe" unload "HKU\$Mount" 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { return }
        Start-Sleep -Milliseconds 500
    }
    throw 'a user hive could not be unloaded'
}

function Invoke-SeriatimUserHive {
    # Call a reader once for every profile, with the profile and its registry root. A profile
    # that is not logged on has its hive loaded for the call and unloaded again. The root is
    # $null for a profile with no hive.
    param([Parameter(Mandatory = $true)][scriptblock]$Reader)
    foreach ($user in @(Get-SeriatimUserProfile)) {
        if (Test-Path -LiteralPath "Registry::HKEY_USERS\$($user.Sid)" -ErrorAction Stop) {
            & $Reader $user "Registry::HKEY_USERS\$($user.Sid)"
            continue
        }
        $hive = Join-Path $user.LocalPath 'NTUSER.DAT'
        if (-not (Test-Path -LiteralPath $hive -ErrorAction Stop)) {
            & $Reader $user $null
            continue
        }
        $mount = "seriatim-read-$($user.Sid)"
        # A mount left by an earlier run would stop the load.
        if (Test-Path -LiteralPath "Registry::HKEY_USERS\$mount" -ErrorAction Stop) {
            Dismount-SeriatimHive -Mount $mount
        }
        &"$env:SystemRoot\System32\reg.exe" load "HKU\$mount" $hive | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'a user hive could not be loaded' }
        try {
            & $Reader $user "Registry::HKEY_USERS\$mount"
        } finally {
            Dismount-SeriatimHive -Mount $mount
        }
    }
}

function Get-SeriatimRunEntry {
    # The `Run` values of the machine and of every profile.
    $run = 'Microsoft\Windows\CurrentVersion\Run'
    Read-SeriatimRunKey "Registry::HKEY_LOCAL_MACHINE\SOFTWARE\$run"
    Read-SeriatimRunKey "Registry::HKEY_LOCAL_MACHINE\SOFTWARE\WOW6432Node\$run"
    Invoke-SeriatimUserHive {
        param($user, $root)
        if ($root) { Read-SeriatimRunKey "$root\Software\Microsoft\Windows\CurrentVersion\Run" }
    }
}

function Read-SeriatimShellFolder {
    # A user's `Startup` shell folder as stored, unexpanded; nothing when it isn't set.
    param([Parameter(Mandatory = $true)][string]$Key)
    if (-not (Test-Path -LiteralPath $Key -ErrorAction Stop)) { return }
    $item = Get-Item -LiteralPath $Key -ErrorAction Stop
    try {
        return $item.GetValue(
            'Startup', $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
    } finally {
        $item.Close()
    }
}

function Get-SeriatimStartupFolder {
    # The folders whose files start at a logon: all users', and every profile's own, which can
    # be redirected away from the default.
    [Environment]::GetFolderPath('CommonStartup')
    Invoke-SeriatimUserHive {
        param($user, $root)
        $default = Join-Path $user.LocalPath (
            'AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup')
        $value = $null
        if ($root) {
            $value = Read-SeriatimShellFolder (
                "$root\Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders")
        }
        if (-not $value) { return $default }
        # Only the profile's own directory is known here; this session's variables are not
        # the user's.
        $path = $value -replace '%USERPROFILE%', $user.LocalPath.Replace('$', '$$')
        if ($path.Contains('%')) { throw 'a Startup folder could not be resolved' }
        if ($path -ne $default -and -not (Test-Path -LiteralPath $path -ErrorAction Stop)) {
            throw 'a redirected Startup folder could not be read'
        }
        return $path
    }
}

function Get-SeriatimStartupEntry {
    # Every file in every Startup folder; a shortcut's Data is what it starts.
    $folders = @(Get-SeriatimStartupFolder)
    $shell = New-Object -ComObject WScript.Shell
    foreach ($folder in $folders) {
        if (-not (Test-Path -LiteralPath $folder -ErrorAction Stop)) { continue }
        foreach ($file in @(Get-ChildItem -LiteralPath $folder -File -Force -ErrorAction Stop)) {
            $data = ''
            if ($file.Extension -eq '.lnk') {
                $link = $shell.CreateShortcut($file.FullName)
                $data = '{0} {1}' -f $link.TargetPath, $link.Arguments
            }
            [pscustomobject]@{ Name = $file.Name; Data = $data }
        }
    }
}

function Get-SeriatimEnvironmentTime {
    # When the machine's variables were last written. Only the registry API says.
    if (-not ('Seriatim.Registry' -as [type])) {
        Add-Type -Namespace Seriatim -Name Registry -MemberDefinition (
            '[DllImport("advapi32.dll")] public static extern int RegQueryInfoKey(' +
            'Microsoft.Win32.SafeHandles.SafeRegistryHandle key, IntPtr a, IntPtr b, IntPtr c, ' +
            'IntPtr d, IntPtr e, IntPtr f, IntPtr g, IntPtr h, IntPtr i, IntPtr j, ' +
            'out long lastWriteTime);')
    }
    $key = [Microsoft.Win32.Registry]::LocalMachine.OpenSubKey(
        'SYSTEM\CurrentControlSet\Control\Session Manager\Environment')
    try {
        $time = [long]0
        $none = [IntPtr]::Zero
        $code = [Seriatim.Registry]::RegQueryInfoKey($key.Handle, $none, $none, $none, $none,
            $none, $none, $none, $none, $none, $none, [ref]$time)
        if ($code -ne 0) { throw 'the variables key could not be queried' }
        return [DateTime]::FromFileTimeUtc($time)
    } finally {
        $key.Close()
    }
}

function Get-SeriatimFileLine {
    # A settings file as a service's loaded record holds it: its SHA-256, then its path.
    param([Parameter(Mandatory = $true)][string]$Path)
    # Not Get-FileHash, which is missing where pwsh starts powershell.exe.
    $stream = [System.IO.File]::Open($Path, 'Open', 'Read', 'ReadWrite, Delete')
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        "$([BitConverter]::ToString($sha.ComputeHash($stream)) -replace '-') $Path"
    } finally {
        $sha.Dispose()
        $stream.Close()
    }
}

function Write-SeriatimLoadedRecord {
    # What a service is about to read, for the local-only check: the service's prestart step
    # writes it (TD-slice-5 §6).
    param([Parameter(Mandatory = $true)][string]$Record,
        [Parameter(Mandatory = $true)][string[]]$Files)
    # The last start's record goes first: a failure here must not leave it standing.
    if (Test-Path -LiteralPath $Record) { Remove-Item -LiteralPath $Record -Force -ErrorAction Stop }
    $lines = @($Files | ForEach-Object { Get-SeriatimFileLine -Path $_ })
    Set-Content -LiteralPath $Record -Value $lines -Encoding UTF8 -ErrorAction Stop
}

function Get-SeriatimFileTime {
    # When a file last changed: the later of its modification time and NTFS's change time. A
    # restored copy can keep an old modification time, but writing or renaming it moves the
    # change time, which only the handle API gives.
    param([Parameter(Mandatory = $true)][string]$Path)
    if (-not ('Seriatim.Files' -as [type])) {
        Add-Type -Namespace Seriatim -Name Files -MemberDefinition (
            '[DllImport("kernel32.dll")] public static extern bool GetFileInformationByHandleEx(' +
            'Microsoft.Win32.SafeHandles.SafeFileHandle file, int infoClass, ' +
            '[Out] long[] info, int size);')
    }
    $stream = [System.IO.File]::Open($Path, 'Open', 'Read', 'ReadWrite, Delete')
    try {
        # FILE_BASIC_INFO (class 0): creation, access, write and change times, then attributes.
        $info = New-Object long[] 5
        $handle = $stream.SafeFileHandle
        if (-not [Seriatim.Files]::GetFileInformationByHandleEx($handle, 0, $info, 40)) {
            throw 'a file time could not be read'
        }
        return [DateTime]::FromFileTimeUtc([Math]::Max($info[2], $info[3]))
    } finally {
        $stream.Close()
    }
}

function Get-SeriatimMachineEnvironment {
    # The variables every service gets, as a table with case-blind names.
    $table = @{}
    $machine = [Environment]::GetEnvironmentVariables('Machine')
    foreach ($name in $machine.Keys) { $table[$name] = [string]$machine[$name] }
    return $table
}

function Invoke-SeriatimProgram {
    # Run a program with exactly the given environment; return its exit code and stdout.
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string]$Arguments,
        [Parameter(Mandatory = $true)][hashtable]$Environment,
        [int]$TimeoutSeconds = 60
    )
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $FilePath
    $info.Arguments = $Arguments
    $info.UseShellExecute = $false
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.EnvironmentVariables.Clear()
    foreach ($name in $Environment.Keys) { $info.EnvironmentVariables[$name] = $Environment[$name] }
    $process = [System.Diagnostics.Process]::Start($info)
    $out = $process.StandardOutput.ReadToEndAsync()
    $null = $process.StandardError.ReadToEndAsync()
    if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
        $process.Kill()
        throw 'the program did not finish in time'
    }
    return [pscustomobject]@{ ExitCode = $process.ExitCode; Output = $out.Result }
}

function Get-SeriatimFirewallProfile {
    Get-NetFirewallProfile -PolicyStore ActiveStore -ErrorAction Stop | ForEach-Object {
        [pscustomobject]@{
            Name = [string]$_.Name; Enabled = [string]$_.Enabled
            DefaultInboundAction = [string]$_.DefaultInboundAction
            DisabledInterfaceAliases = $_.DisabledInterfaceAliases
            AllowInboundRules = [string]$_.AllowInboundRules
            AllowLocalFirewallRules = [string]$_.AllowLocalFirewallRules
        }
    }
}

function Get-SeriatimLoopbackAlias {
    Get-NetIPAddress -ErrorAction Stop | Where-Object {
        [System.Net.IPAddress]::IsLoopback(
            [System.Net.IPAddress]::Parse(($_.IPAddress -split '%')[0]))
    } | ForEach-Object { $_.InterfaceAlias } | Sort-Object -Unique
}

function Get-SeriatimNetworkCategory {
    # The network profile of the interface that routes to an address.
    param([Parameter(Mandatory = $true)][string]$Address)
    $route = @(Find-NetRoute -RemoteIPAddress $Address -ErrorAction Stop)[0]
    $network = Get-NetConnectionProfile -InterfaceIndex $route.InterfaceIndex -ErrorAction Stop
    return [string]$network.NetworkCategory
}

function ConvertTo-SeriatimFilterTable {
    # Filters by instance id. A shared id would give one rule another's filters.
    param([object[]]$Filters)
    $table = @{}
    foreach ($filter in $Filters) {
        if ($table.ContainsKey($filter.InstanceID)) { throw 'two firewall filters share an id' }
        $table[$filter.InstanceID] = $filter
    }
    return $table
}

function Get-SeriatimRemoteKeyword {
    # A rule's dynamic keyword sources. A Windows without them has no such property.
    param([Parameter(Mandatory = $true)]$Rule)
    $property = $Rule.PSObject.Properties['RemoteDynamicKeywordAddresses']
    if ($property) { $property.Value | Where-Object { $_ } }
}

function Get-SeriatimFirewallRule {
    # Every enabled inbound allow rule in the active policy store (Group Policy's included),
    # with its filters joined on.
    $store = @{ PolicyStore = 'ActiveStore'; ErrorAction = 'Stop' }
    $port = ConvertTo-SeriatimFilterTable @(Get-NetFirewallPortFilter @store)
    $program = ConvertTo-SeriatimFilterTable @(Get-NetFirewallApplicationFilter @store)
    $service = ConvertTo-SeriatimFilterTable @(Get-NetFirewallServiceFilter @store)
    $address = ConvertTo-SeriatimFilterTable @(Get-NetFirewallAddressFilter @store)
    # Selected here: asked to filter, the provider raises an error when no rule matches.
    Get-NetFirewallRule @store | Where-Object {
        $_.Direction -eq 'Inbound' -and $_.Enabled -eq 'True' -and $_.Action -eq 'Allow'
    } | ForEach-Object {
        $id = $_.InstanceID
        [pscustomobject]@{
            Name = [string]$_.Name; Source = [string]$_.PolicyStoreSourceType
            Profile = [string]$_.Profile
            Protocol = [string]$port[$id].Protocol
            LocalPort = @($port[$id].LocalPort); RemotePort = @($port[$id].RemotePort)
            Program = [string]$program[$id].Program; Package = [string]$program[$id].Package
            Service = [string]$service[$id].Service
            LocalAddress = @($address[$id].LocalAddress)
            RemoteAddress = @($address[$id].RemoteAddress)
            RemoteKeyword = @(Get-SeriatimRemoteKeyword $_)
        }
    }
}

# The local store's rule of exactly that name, if it is there. -Name takes wildcards.
function Test-SeriatimLocalRule([string]$Name) {
    return @(Get-NetFirewallRule -PolicyStore PersistentStore -ErrorAction Stop |
            Where-Object { $_.Name -eq $Name }).Count -gt 0
}

function Enable-SeriatimFirewallRule {
    # A rule that is no longer there is left alone.
    param([Parameter(Mandatory = $true)][string]$Name)
    if (Test-SeriatimLocalRule $Name) {
        Enable-NetFirewallRule -Name ([WildcardPattern]::Escape($Name)) -ErrorAction Stop
    }
}

function Remove-SeriatimFirewallRule {
    param([Parameter(Mandatory = $true)][string]$Name)
    if (Test-SeriatimLocalRule $Name) {
        Remove-NetFirewallRule -Name ([WildcardPattern]::Escape($Name)) -ErrorAction Stop
    }
}

function Get-SeriatimPeer {
    # The process at the far end of a loopback connection that this process opened.
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [Parameter(Mandatory = $true)][int]$ClientPort
    )
    # IPv4 loopback, as itself or IPv4-mapped.
    $isLoopback = {
        $address = [System.Net.IPAddress]::Parse($args[0])
        if ($address.IsIPv4MappedToIPv6) { $address = $address.MapToIPv4() }
        $address.Equals([System.Net.IPAddress]::Loopback)
    }
    foreach ($item in @(Get-NetTCPConnection -State Established -ErrorAction Stop)) {
        if ($item.LocalPort -eq $Port -and $item.RemotePort -eq $ClientPort -and
            (& $isLoopback $item.LocalAddress) -and (& $isLoopback $item.RemoteAddress)) {
            [int]$item.OwningProcess
        }
    }
}

# Whether an allow rule admits a listener: its protocol, ports, program and service all do.
function Test-SeriatimRuleReach($Rule, [int]$Port, [string[]]$Programs, [string]$Service) {
    if (@('TCP', '6', 'Any') -notcontains $Rule.Protocol) { return $false }
    if ($Rule.Package) { return $false }
    if (@('Any', '*', $Service) -notcontains $Rule.Service) { return $false }
    if ($Rule.Program -ne 'Any') {
        $program = [Environment]::ExpandEnvironmentVariables($Rule.Program)
        if ((($program -split '\\')[-1]) -ne 'ollama.exe' -and $Programs -notcontains $program) {
            return $false
        }
    }
    foreach ($item in @($Rule.LocalPort)) {
        $text = [string]$item
        if ($text -eq 'Any') { return $true }
        if ($text -match '^(\d+)(?:-(\d+))?$') {
            $low = [int]$Matches[1]
            $high = if ($Matches[2]) { [int]$Matches[2] } else { $low }
            if ($Port -ge $low -and $Port -le $high) { return $true }
        }
    }
    return $false
}

# What is wrong with the firewall profiles for a restriction to hold (TD-slice-5 §6).
function Get-SeriatimProfileProblem {
    param([object[]]$Profiles, [string[]]$Loopback)
    $excluded = @{}
    foreach ($item in $Profiles) {
        if ($item.Enabled -ne 'True') { "the $($item.Name) profile is off" }
        if ($item.DefaultInboundAction -ne 'Block') {
            "the $($item.Name) profile does not block inbound by default"
        }
        # The gateway's rule is a local one on Private: a policy that ignores it admits no one.
        # Only a value that says so is taken: an unreadable one is not.
        $accepts = 'True', 'NotConfigured'
        if ($item.Name -eq 'Private' -and ($accepts -notcontains $item.AllowInboundRules -or
                $accepts -notcontains $item.AllowLocalFirewallRules)) {
            'the Private profile ignores local inbound allow rules, or does not say it applies them'
        }
        if ($null -eq $item.DisabledInterfaceAliases) {
            "the $($item.Name) profile's excluded interfaces can't be read"
        }
        foreach ($alias in @($item.DisabledInterfaceAliases)) {
            if ($alias -and $alias -ne 'NotConfigured' -and $Loopback -notcontains $alias) {
                $excluded[$alias] = $true
            }
        }
    }
    if ($excluded.Count -gt 0) { "$($excluded.Count) interface(s) are excluded from the firewall" }
}

function Get-SeriatimHostAddress {
    # Every address of this host, a link-local one with its zone.
    Get-NetIPAddress -ErrorAction Stop | ForEach-Object { [string]$_.IPAddress }
}

function Get-SeriatimRemoteAddress {
    # The far address of each open connection to a local port, a half-closed one included: it
    # can still carry bytes one way. Filtered here, because a query by state fails when nothing
    # matches, as on a drained node.
    param([Parameter(Mandatory = $true)][int]$Port)
    $open = 'Established', 'CloseWait', 'FinWait1', 'FinWait2'
    foreach ($item in @(Get-NetTCPConnection -ErrorAction Stop)) {
        if ($item.LocalPort -eq $Port -and $open -contains [string]$item.State) {
            [string]$item.RemoteAddress
        }
    }
}

function Get-SeriatimStatus {
    # GET the sidecar's status with a key over one loopback connection. The key is written only
    # once -ConfirmPeer, given the connection's local port, accepts the far end; otherwise
    # nothing is sent and nothing is returned. No proxy is used and no redirect followed.
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [Parameter(Mandatory = $true)][string]$Key,
        [Parameter(Mandatory = $true)][scriptblock]$ConfirmPeer
    )
    if ($Key -cnotmatch '^[\x21-\x7E]+$') { throw 'the key is not printable ASCII' }
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $client.SendTimeout = 30000
        $client.ReceiveTimeout = 30000
        $client.Connect([System.Net.IPAddress]::Loopback, $Port)
        if (-not (& $ConfirmPeer $client.Client.LocalEndPoint.Port)) { return }
        # HTTP/1.0, so the body ends where the connection does and is never chunked.
        $bytes = [Text.Encoding]::ASCII.GetBytes(
            "GET /seriatim/status HTTP/1.0`r`nHost: 127.0.0.1:$Port`r`n" +
            "Authorization: Bearer $Key`r`nConnection: close`r`n`r`n")
        $stream = $client.GetStream()
        $stream.Write($bytes, 0, $bytes.Length)
        $text = (New-Object System.IO.StreamReader($stream, [Text.Encoding]::UTF8)).ReadToEnd()
    } finally {
        $client.Close()
    }
    $head, $body = $text -split "`r`n`r`n", 2
    if ($head -notmatch '^HTTP/1\.[01] 200 ') { throw 'the status request was refused' }
    return ConvertFrom-Json -InputObject $body
}

function Get-SeriatimServiceXml {
    # A WinSW XML: a template with its {{NAME}} values filled in, and the optional variables
    # added. A value is data, so it is escaped, and may not hold a %, which WinSW and the check
    # would expand.
    param(
        [Parameter(Mandatory = $true)][string]$Template,
        [Parameter(Mandatory = $true)][hashtable]$Values,
        [hashtable]$Environment = @{}
    )
    $text = Get-Content -LiteralPath $Template -Raw -Encoding UTF8 -ErrorAction Stop
    $text = [regex]::Replace($text, '\{\{([A-Z_]+)\}\}', {
            param($match)
            $name = $match.Groups[1].Value
            $value = [string]$Values[$name]
            if (-not $value -or $value.Contains('%')) { throw "no usable value for $name" }
            [System.Security.SecurityElement]::Escape($value)
        })
    $xml = [xml]$text
    foreach ($name in @($Environment.Keys | Sort-Object)) {
        $value = [string]$Environment[$name]
        if ($value.Contains('%')) { throw "no usable value for $name" }
        if ($xml.SelectNodes("/service/env[@name='$name']").Count -gt 0) {
            throw "the template already sets $name"
        }
        $entry = $xml.CreateElement('env')
        $entry.SetAttribute('name', $name)
        $entry.SetAttribute('value', $value)
        $null = $xml.DocumentElement.AppendChild($entry)
    }
    return $xml.OuterXml
}

function Get-SeriatimAcl {
    # Who owns a path, whether it is a reparse point, and its access rules, by SID.
    param([Parameter(Mandatory = $true)][string]$Path)
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    $acl = Get-Acl -LiteralPath $Path -ErrorAction Stop
    $sid = [System.Security.Principal.SecurityIdentifier]
    [pscustomobject]@{
        ReparsePoint = [bool]($item.Attributes -band [IO.FileAttributes]::ReparsePoint)
        Owner        = $acl.GetOwner($sid).Value
        Rules        = @($acl.GetAccessRules($true, $true, $sid) | ForEach-Object {
                [pscustomobject]@{
                    Sid         = $_.IdentityReference.Value
                    Mask        = [int]$_.FileSystemRights
                    Allow       = $_.AccessControlType -eq 'Allow'
                    InheritOnly = [bool]($_.PropagationFlags -band
                        [System.Security.AccessControl.PropagationFlags]::InheritOnly)
                }
            })
    }
}

function Get-SeriatimChild {
    param([Parameter(Mandatory = $true)][string]$Path)
    if (Test-Path -LiteralPath $Path -PathType Container) {
        Get-ChildItem -LiteralPath $Path -Force -ErrorAction Stop | ForEach-Object { $_.FullName }
    }
}

function ConvertTo-SeriatimIdentity {
    # An account name, or a SID as text.
    param([Parameter(Mandatory = $true)][string]$Account)
    if ($Account -match '^S-1-') {
        return New-Object System.Security.Principal.SecurityIdentifier $Account
    }
    return New-Object System.Security.Principal.NTAccount $Account
}

function New-SeriatimAccessRule {
    param([string]$Account, [string]$Rights, [bool]$Container)
    $inherit = if ($Container) { 'ContainerInherit, ObjectInherit' } else { 'None' }
    New-Object System.Security.AccessControl.FileSystemAccessRule(
        (ConvertTo-SeriatimIdentity $Account), $Rights, $inherit, 'None', 'Allow')
}

# Exactly these rules, with inheritance off and Administrators as owner.
function New-SeriatimSecurity([hashtable]$Grant, [bool]$File) {
    $security = if ($File) {
        New-Object System.Security.AccessControl.FileSecurity
    } else {
        New-Object System.Security.AccessControl.DirectorySecurity
    }
    $security.SetAccessRuleProtection($true, $false)
    $security.SetOwner((ConvertTo-SeriatimIdentity 'S-1-5-32-544'))
    foreach ($account in $Grant.Keys) {
        $security.AddAccessRule((New-SeriatimAccessRule $account $Grant[$account] (-not $File)))
    }
    return $security
}

function New-SeriatimProtectedFile {
    # A new file that has these rules from the moment it exists, returned open for writing.
    # Rules set afterwards would not close a handle that was opened before them.
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][hashtable]$Grant
    )
    New-Object System.IO.FileStream -ArgumentList @(
        $Path, [IO.FileMode]::CreateNew, [System.Security.AccessControl.FileSystemRights]::Write,
        [IO.FileShare]::None, 4096, [IO.FileOptions]::None, (New-SeriatimSecurity $Grant $true))
}

function Protect-SeriatimPath {
    # Give a directory exactly these rules, with inheritance off and Administrators as
    # owner. One that doesn't exist is created with them in one call. -Grant is a table
    # of account to rights.
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][hashtable]$Grant
    )
    $security = New-SeriatimSecurity $Grant $false
    # Setting the rules of a junction would change its target's.
    if ((Test-Path -LiteralPath $Path) -and
        ((Get-Item -LiteralPath $Path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "$Path is a reparse point"
    }
    # A no-op on a directory that exists, so the ACL is also set afterwards.
    $null = [IO.Directory]::CreateDirectory($Path, $security)
    [IO.Directory]::SetAccessControl($Path, $security)
}

function Add-SeriatimAce {
    # One inherited allow rule on a directory, beside what it has.
    param([Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Account,
        [Parameter(Mandatory = $true)][string]$Rights)
    $security = [IO.Directory]::GetAccessControl($Path)
    $security.AddAccessRule((New-SeriatimAccessRule $Account $Rights $true))
    [IO.Directory]::SetAccessControl($Path, $security)
}

function Get-SeriatimDirectoryId {
    # Which directory a full path names now: its file ID. Nothing when the path goes through a
    # link, which could later lead somewhere else, or when the ID can't be read.
    param([Parameter(Mandatory = $true)][string]$Path)
    $item = New-Object System.IO.DirectoryInfo ([IO.Path]::GetFullPath($Path))
    for (; $item; $item = $item.Parent) {
        if (-not $item.Exists -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return }
    }
    $run = Invoke-SeriatimTool -FilePath (Join-Path $env:SystemRoot 'System32\fsutil.exe') `
        -Arguments 'file', 'queryfileid', $Path
    if ($run.ExitCode -eq 0 -and ($run.Output -join ' ') -match '0x[0-9A-Fa-f]+') { return $Matches[0] }
}

function Get-SeriatimAce {
    # One account's explicit rules on a directory, each as "type|rights|inheritance|propagation".
    param([Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Account)
    $type = [System.Security.Principal.SecurityIdentifier]
    $sid = (ConvertTo-SeriatimIdentity $Account).Translate($type).Value
    $security = [IO.Directory]::GetAccessControl($Path)
    @($security.GetAccessRules($true, $false, $type)) |
        Where-Object { $_.IdentityReference.Value -eq $sid } | ForEach-Object {
            '{0}|{1}|{2}|{3}' -f [int]$_.AccessControlType, [int]$_.FileSystemRights,
            [int]$_.InheritanceFlags, [int]$_.PropagationFlags
        }
}

function Remove-SeriatimAce {
    # Put one account's explicit rules back to -Previous (from Get-SeriatimAce); none by default.
    param([Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Account,
        [string[]]$Previous = @())
    $identity = ConvertTo-SeriatimIdentity $Account
    $security = [IO.Directory]::GetAccessControl($Path)
    $security.PurgeAccessRules($identity)
    foreach ($rule in @($Previous | Where-Object { $_ })) {
        $type, $rights, $inherit, $propagate = [int[]]($rule -split '\|')
        $security.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule(
                    $identity, [System.Security.AccessControl.FileSystemRights]$rights,
                    [System.Security.AccessControl.InheritanceFlags]$inherit,
                    [System.Security.AccessControl.PropagationFlags]$propagate,
                    [System.Security.AccessControl.AccessControlType]$type)))
    }
    [IO.Directory]::SetAccessControl($Path, $security)
}

function Get-SeriatimSddl {
    # A directory's access rules, and whether it inherits, as SDDL.
    param([Parameter(Mandatory = $true)][string]$Path)
    return [IO.Directory]::GetAccessControl($Path).GetSecurityDescriptorSddlForm('Access')
}

function Set-SeriatimSddl {
    param([Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Sddl)
    $security = [IO.Directory]::GetAccessControl($Path)
    $security.SetSecurityDescriptorSddlForm($Sddl, 'Access')
    [IO.Directory]::SetAccessControl($Path, $security)
}

function Enter-SeriatimInstallLock {
    # One installer at a time: a file held open with no sharing, deleted when it is closed or
    # the process ends. The caller closes what this returns.
    param([Parameter(Mandatory = $true)][string]$Path)
    try {
        # Typed values: as strings they match more than one constructor.
        return New-Object System.IO.FileStream($Path, [IO.FileMode]::OpenOrCreate,
            [IO.FileAccess]::ReadWrite, [IO.FileShare]::None, 1, [IO.FileOptions]::DeleteOnClose)
    } catch {
        throw "another run of the installer holds $Path, or it can't be written: $($_.Exception.Message)"
    }
}

function Invoke-SeriatimTool {
    # Run a program by absolute path; return its exit code and its output lines.
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string[]]$Arguments
    )
    # Under 'Stop', 5.1 turns a redirected native error into a terminating one.
    $ErrorActionPreference = 'Continue'
    # A program that can't start sets no exit code, which would leave the last one standing.
    $global:LASTEXITCODE = $null
    try {
        $output = @(& $FilePath @Arguments 2>&1 | ForEach-Object { [string]$_ })
    } catch {
        throw "$FilePath could not be started"
    }
    if ($null -eq $global:LASTEXITCODE) { throw "$FilePath could not be started" }
    return [pscustomobject]@{ ExitCode = $global:LASTEXITCODE; Output = $output }
}

function Save-SeriatimDownload {
    param([Parameter(Mandatory = $true)][string]$Uri,
        [Parameter(Mandatory = $true)][string]$Path)
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $ProgressPreference = 'SilentlyContinue'
    Invoke-WebRequest -Uri $Uri -OutFile $Path -UseBasicParsing -TimeoutSec 300 -ErrorAction Stop
}

function Test-SeriatimElevated {
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    return (New-Object System.Security.Principal.WindowsPrincipal $identity).IsInRole(
        [System.Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-SeriatimPolicyScope {
    # The execution policies that Group Policy sets, which a command line can't override.
    foreach ($scope in 'MachinePolicy', 'UserPolicy') {
        [string](Get-ExecutionPolicy -Scope $scope)
    }
}

function Register-SeriatimTask {
    # A one-shot task that runs as SYSTEM.
    param([Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string]$Arguments)
    $action = New-ScheduledTaskAction -Execute $FilePath -Argument $Arguments
    $principal = New-ScheduledTaskPrincipal -UserId 'S-1-5-18' -RunLevel Highest
    $null = Register-ScheduledTask -TaskName $Name -Action $action -Principal $principal -ErrorAction Stop
}

function Start-SeriatimTask {
    param([Parameter(Mandatory = $true)][string]$Name)
    Start-ScheduledTask -TaskName $Name -ErrorAction Stop
}

function Unregister-SeriatimTask {
    # A task that isn't there is not an error.
    param([Parameter(Mandatory = $true)][string]$Name)
    if (@(Get-ScheduledTask -ErrorAction Stop | Where-Object { $_.TaskName -eq $Name }).Count -gt 0) {
        Unregister-ScheduledTask -TaskName $Name -Confirm:$false -ErrorAction Stop
    }
}

function New-SeriatimKey {
    # 32 random bytes as URL-safe text, and the SHA-256 of that text.
    $bytes = New-Object byte[] 32
    $random = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $random.GetBytes($bytes)
        $key = [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
        $hash = $sha.ComputeHash([Text.Encoding]::ASCII.GetBytes($key))
        return [pscustomobject]@{ Key = $key; Sha256 = ([BitConverter]::ToString($hash) -replace '-').ToLowerInvariant() }
    } finally {
        $random.Dispose()
        $sha.Dispose()
    }
}

function Test-SeriatimFullPath {
    # Whether a path names one place whatever the current drive and directory are.
    param([Parameter(Mandatory = $true)][AllowEmptyString()][string]$Path)
    return $Path -match '^([A-Za-z]:[\\/]|\\\\)'
}

function Get-SeriatimExporterSetting {
    # What windows_exporter's command line says about its textfile collector.
    param([Parameter(Mandatory = $true)][AllowEmptyString()][string]$CommandLine)
    $enabled = '(?:"--collectors\.enabled=(?<v>[^"]*)"|' +
    '--collectors\.enabled(?:=|\s+)(?:"(?<v>[^"]*)"|(?<v>[^\s"]+)))'
    $named = [regex]::Matches($CommandLine, $enabled)
    $collects = $named.Count -gt 0 -and
        @($named[$named.Count - 1].Groups['v'].Value -split ',' |
                ForEach-Object { $_.Trim() }) -contains 'textfile'
    $pattern = '(?:"--collector\.textfile\.director(?:y|ies)=(?<v>[^"]*)"|' +
    '--collector\.textfile\.director(?:y|ies)(?:=|\s+)(?:"(?<v>[^"]*)"|(?<v>[^\s"]+)))'
    $found = [regex]::Matches($CommandLine, $pattern)
    $directories = @()
    if ($found.Count -gt 0) {
        $directories = @($found[$found.Count - 1].Groups['v'].Value -split ',' |
                ForEach-Object {
                    $cut = $_.Trim()
                    # A drive's root keeps its separator: "D:" alone, which stays as it is,
                    # means the current directory on D:.
                    if ($cut -match '^[A-Za-z]:\\+$') { $cut.Substring(0, 3) } else { $cut.TrimEnd('\') }
                })
    }
    return [pscustomobject]@{ Enabled = $collects; Directories = $directories }
}

Export-ModuleMember -Function Write-SeriatimLog, Read-SeriatimDeployConfig,
    Get-SeriatimGatewayRuleName, Get-SeriatimListener, Get-SeriatimService,
    Get-SeriatimProcess, Get-SeriatimUserProfile, Get-SeriatimRunEntry,
    Get-SeriatimStartupEntry, Get-SeriatimMachineEnvironment, Invoke-SeriatimProgram,
    Get-SeriatimFirewallProfile, Get-SeriatimLoopbackAlias, Get-SeriatimNetworkCategory,
    Get-SeriatimFirewallRule, Enable-SeriatimFirewallRule, Remove-SeriatimFirewallRule,
    Get-SeriatimPeer, Get-SeriatimStatus,
    Test-SeriatimRuleReach, Get-SeriatimProfileProblem, Get-SeriatimHostAddress,
    Get-SeriatimRemoteAddress,
    Get-SeriatimEnvironmentTime, Get-SeriatimFileTime, Get-SeriatimFileLine,
    Write-SeriatimLoadedRecord, Get-SeriatimServiceXml,
    Get-SeriatimAcl, Get-SeriatimChild, Protect-SeriatimPath, Add-SeriatimAce,
    New-SeriatimProtectedFile,
    Remove-SeriatimAce, Get-SeriatimAce, Get-SeriatimSddl, Set-SeriatimSddl,
    Get-SeriatimDirectoryId, Test-SeriatimFullPath,
    Enter-SeriatimInstallLock, Invoke-SeriatimTool, Save-SeriatimDownload, Test-SeriatimElevated,
    Get-SeriatimPolicyScope, Register-SeriatimTask, Start-SeriatimTask,
    Unregister-SeriatimTask, New-SeriatimKey, Get-SeriatimExporterSetting
