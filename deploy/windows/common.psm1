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
    param([Parameter(Mandatory = $true)][ValidatePattern('^[A-Za-z0-9_.-]+$')][string]$Name)
    Get-CimInstance -ClassName Win32_Service -Filter "Name = '$Name'" -ErrorAction Stop |
        ForEach-Object {
            [pscustomobject]@{
                Name = $_.Name; ProcessId = [int]$_.ProcessId; PathName = [string]$_.PathName
            }
        }
}

function Get-SeriatimProcess {
    Get-CimInstance -ClassName Win32_Process -ErrorAction Stop | ForEach-Object {
        [pscustomobject]@{
            ProcessId = [int]$_.ProcessId; ParentProcessId = [int]$_.ParentProcessId
            Name = [string]$_.Name; CommandLine = $_.CommandLine; CreationDate = $_.CreationDate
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

function Get-SeriatimRunEntry {
    # The `Run` values of the machine and of every profile. A profile that is not logged on
    # has its hive loaded for the read and unloaded again.
    $run = 'Microsoft\Windows\CurrentVersion\Run'
    Read-SeriatimRunKey "Registry::HKEY_LOCAL_MACHINE\SOFTWARE\$run"
    Read-SeriatimRunKey "Registry::HKEY_LOCAL_MACHINE\SOFTWARE\WOW6432Node\$run"
    foreach ($user in @(Get-SeriatimUserProfile)) {
        if (Test-Path -LiteralPath "Registry::HKEY_USERS\$($user.Sid)" -ErrorAction Stop) {
            Read-SeriatimRunKey "Registry::HKEY_USERS\$($user.Sid)\Software\$run"
            continue
        }
        $hive = Join-Path $user.LocalPath 'NTUSER.DAT'
        if (-not (Test-Path -LiteralPath $hive -ErrorAction Stop)) { continue }
        $mount = "seriatim-read-$($user.Sid)"
        # A mount left by an earlier run would stop the load.
        if (Test-Path -LiteralPath "Registry::HKEY_USERS\$mount" -ErrorAction Stop) {
            Dismount-SeriatimHive -Mount $mount
        }
        &"$env:SystemRoot\System32\reg.exe" load "HKU\$mount" $hive | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'a user hive could not be loaded' }
        try {
            Read-SeriatimRunKey "Registry::HKEY_USERS\$mount\Software\$run"
        } finally {
            Dismount-SeriatimHive -Mount $mount
        }
    }
}

function Get-SeriatimStartupEntry {
    # Every file in every profile's Startup folder and the all-users one; a shortcut's Data is
    # what it starts.
    $folders = @([Environment]::GetFolderPath('CommonStartup'))
    foreach ($user in @(Get-SeriatimUserProfile)) {
        $folders += Join-Path $user.LocalPath (
            'AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup')
    }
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

function Get-SeriatimFirewallRule {
    # Every enabled inbound allow rule in the active policy store (Group Policy's included),
    # with its filters joined on.
    $store = @{ PolicyStore = 'ActiveStore'; ErrorAction = 'Stop' }
    $port = ConvertTo-SeriatimFilterTable @(Get-NetFirewallPortFilter @store)
    $program = ConvertTo-SeriatimFilterTable @(Get-NetFirewallApplicationFilter @store)
    $service = ConvertTo-SeriatimFilterTable @(Get-NetFirewallServiceFilter @store)
    $address = ConvertTo-SeriatimFilterTable @(Get-NetFirewallAddressFilter @store)
    Get-NetFirewallRule @store -Direction Inbound -Enabled True -Action Allow | ForEach-Object {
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
        }
    }
}

function Get-SeriatimStatus {
    # GET the sidecar's status with a key, through no proxy and following no redirect.
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [Parameter(Mandatory = $true)][string]$Key
    )
    $request = [System.Net.HttpWebRequest]::Create($Url)
    $request.Proxy = $null
    $request.AllowAutoRedirect = $false
    $request.Timeout = 30000
    $request.Headers.Add('Authorization', "Bearer $Key")
    $response = $request.GetResponse()
    try {
        $reader = New-Object System.IO.StreamReader($response.GetResponseStream())
        return ConvertFrom-Json -InputObject $reader.ReadToEnd()
    } finally {
        $response.Close()
    }
}

Export-ModuleMember -Function Write-SeriatimLog, Read-SeriatimDeployConfig,
    Get-SeriatimGatewayRuleName, Get-SeriatimListener, Get-SeriatimService,
    Get-SeriatimProcess, Get-SeriatimUserProfile, Get-SeriatimRunEntry,
    Get-SeriatimStartupEntry, Get-SeriatimMachineEnvironment, Invoke-SeriatimProgram,
    Get-SeriatimFirewallProfile, Get-SeriatimLoopbackAlias, Get-SeriatimNetworkCategory,
    Get-SeriatimFirewallRule, Get-SeriatimStatus
