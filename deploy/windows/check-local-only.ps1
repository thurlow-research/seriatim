# The local-only check of a Windows node (SPEC REQ-53; TD-slice-5 §6). It changes no setting; to
# read the `Run` key of a user who is logged off, it loads that hive and unloads it again.
#
# It prints one line per item, "PASS|FAIL|N/A <id> <text>", then a timestamped summary, and
# exits 1 if any item failed. An item it can't read is a FAIL. No line holds an address, a
# name, a path or a key, so the output can be pasted: an address is written as <gateway> or
# <other>. Run it elevated. Windows PowerShell 5.1.
[CmdletBinding()]
param(
    # The install directory (%ProgramFiles%\seriatim): by default, the one above this script's.
    [string]$Root,
    [string]$ConfigPath,
    # The data directory (%ProgramData%\seriatim).
    [string]$DataRoot
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSScriptRoot 'common.psm1')

# $PSScriptRoot is empty in a parameter's default under `powershell -File` on 5.1.
if (-not $Root) { $Root = Split-Path -Parent $PSScriptRoot }
if (-not $DataRoot) { $DataRoot = Join-Path $env:ProgramData 'seriatim' }
if (-not $ConfigPath) { $ConfigPath = Join-Path $PSScriptRoot 'seriatim-deploy.json' }

$SidecarPort = 11434
$OllamaService = 'seriatim-ollama'
$NodeService = 'seriatim-node'
$NotApplicable = 'N/A'
$cache = @{}

function Test-Loopback([string]$Address) {
    $parsed = $null
    return [System.Net.IPAddress]::TryParse(($Address -split '%')[0], [ref]$parsed) -and
        [System.Net.IPAddress]::IsLoopback($parsed)
}

function Get-ServiceXml([string]$Service) {
    return [xml](Get-Content -LiteralPath (Join-Path $Root "winsw\$Service.xml") -Raw -Encoding UTF8)
}

# A service gets the machine's variables as well as its XML's, and the XML wins.
function Get-ServiceEnvironment([string]$Service) {
    $table = Get-SeriatimMachineEnvironment
    foreach ($entry in @((Get-ServiceXml $Service).SelectNodes('/service/env'))) {
        $table[$entry.GetAttribute('name')] = [Environment]::ExpandEnvironmentVariables(
            $entry.GetAttribute('value'))
    }
    return $table
}

function Get-NodePython {
    # The service's own executable is the start script's PowerShell.
    $program = (Get-ServiceXml $NodeService).SelectSingleNode("/service/env[@name='SERIATIM_PROGRAM']")
    return [Environment]::ExpandEnvironmentVariables($program.GetAttribute('value'))
}

# The sidecar's settings as it resolves them itself, so nothing here repeats the precedence.
function Get-Settings {
    if (-not $cache.ContainsKey('settings')) {
        $environment = @{}
        foreach ($item in @(Get-ChildItem Env:)) {
            # Only the service's own settings count, never this session's.
            if ($item.Name -notmatch '^(SERIATIM_|OLLAMA_|CUDA_)') {
                $environment[$item.Name] = $item.Value
            }
        }
        $service = Get-ServiceEnvironment $NodeService
        foreach ($name in $service.Keys) { $environment[$name] = $service[$name] }
        $run = Invoke-SeriatimProgram -FilePath (Get-NodePython) `
            -Arguments '-I -m seriatim_node show-config' -Environment $environment
        if ($run.ExitCode -ne 0) { throw 'show-config failed' }
        $cache['settings'] = ConvertFrom-Json -InputObject $run.Output
    }
    return $cache['settings']
}

function Get-DeployConfig {
    if (-not $cache.ContainsKey('config')) {
        $cache['config'] = Read-SeriatimDeployConfig -Path $ConfigPath
    }
    return $cache['config']
}

function Get-OllamaPort {
    $port = ([Uri](Get-Settings).ollama_url).Port
    if ($port -lt 1) { throw 'no port' }
    return $port
}

function Get-Processes {
    if (-not $cache.ContainsKey('processes')) { $cache['processes'] = @(Get-SeriatimProcess) }
    return $cache['processes']
}

# A service's process and its descendants. A child older than its parent is not one: Windows
# reuses process ids.
function Get-ProcessTree([int]$Id) {
    $all = @(Get-Processes)
    $queue = @($all | Where-Object { $_.ProcessId -eq $Id })
    $seen = @{}
    while ($queue.Count -gt 0) {
        $parent = $queue[0]
        $queue = @($queue | Select-Object -Skip 1)
        if ($seen.ContainsKey($parent.ProcessId)) { continue }
        $seen[$parent.ProcessId] = $true
        $queue += @($all | Where-Object {
                $_.ParentProcessId -eq $parent.ProcessId -and $_.CreationDate -ge $parent.CreationDate
            })
    }
    return $seen
}

function Test-Bind {
    $listeners = @(Get-SeriatimListener -Port (Get-OllamaPort))
    if ($listeners.Count -eq 0) { return "nothing listens on Ollama's port" }
    if (@($listeners | Where-Object { -not (Test-Loopback $_.LocalAddress) }).Count -gt 0) {
        return "Ollama's port listens on <other>, not only on loopback"
    }
    # The sidecar connects to one address: another loopback address doesn't serve it.
    $target = [System.Net.IPAddress]::Parse(([Uri](Get-Settings).ollama_url).DnsSafeHost)
    $served = @($listeners | Where-Object {
            $target.Equals([System.Net.IPAddress]::Parse($_.LocalAddress))
        })
    if ($served.Count -eq 0) {
        return "Ollama does not listen on the address the sidecar connects to"
    }
    # Another local server on that address would stand in for Ollama.
    $service = @(Get-SeriatimService -Name $OllamaService)
    if ($service.Count -ne 1 -or $service[0].ProcessId -eq 0) {
        return 'the Ollama service is not running'
    }
    $tree = Get-ProcessTree $service[0].ProcessId
    if (@($served | Where-Object { -not $tree.ContainsKey($_.ProcessId) }).Count -gt 0) {
        "a listener on the sidecar's Ollama address does not belong to the Ollama service"
    }
}

function Test-Owner {
    $service = @(Get-SeriatimService -Name $NodeService)
    if ($service.Count -ne 1 -or $service[0].ProcessId -eq 0) {
        return 'the sidecar service is not running'
    }
    $listeners = @(Get-SeriatimListener -Port $SidecarPort)
    if ($listeners.Count -eq 0) { return "nothing listens on $SidecarPort" }
    $tree = Get-ProcessTree $service[0].ProcessId
    if (@($listeners | Where-Object { -not $tree.ContainsKey($_.ProcessId) }).Count -gt 0) {
        "a listener on $SidecarPort does not belong to the sidecar service"
    }
    if (@($listeners | Where-Object { -not (Test-Loopback $_.LocalAddress) }).Count -eq 0) {
        "$SidecarPort listens on loopback only, so no gateway reaches it"
    }
}

function Get-ArgumentText([string]$CommandLine) {
    return ($CommandLine -replace '^\s*("[^"]*"|\S+)\s*', '').Trim()
}

# Whether one process only launched the other: the console script starts the venv's python.exe,
# and on Windows that one starts the base python.exe with the same arguments.
function Test-Launch($Parent, $Child) {
    # An older child is not one: Windows reuses process ids.
    if ($Parent.CreationDate -gt $Child.CreationDate) { return $false }
    if (-not ($Parent.ExecutablePath -and $Child.ExecutablePath)) { return $false }
    $folder = Split-Path -Parent $Parent.ExecutablePath
    $name = Split-Path -Leaf $Parent.ExecutablePath
    if ($name -eq 'seriatim-node.exe') {
        return (Split-Path -Parent $Child.ExecutablePath) -eq $folder -and
            (Split-Path -Leaf $Child.ExecutablePath) -match '^pythonw?\.exe$'
    }
    if ($name -notmatch '^pythonw?\.exe$' -or (Split-Path -Leaf $folder) -ne 'Scripts') { return $false }
    $venv = Split-Path -Parent $folder
    if (-not (Test-Path -LiteralPath (Join-Path $venv 'pyvenv.cfg'))) { return $false }
    return $Child.ExecutablePath -eq (Join-Path (Get-BaseDirectory $venv) $name) -and
        (Get-ArgumentText $Parent.CommandLine) -ceq (Get-ArgumentText $Child.CommandLine)
}

function Get-BaseDirectory([string]$Venv) {
    $line = @(Get-Content -LiteralPath (Join-Path $Venv 'pyvenv.cfg') -Encoding UTF8 |
            Where-Object { $_ -match '^\s*home\s*=' })
    return ($line[0] -split '=', 2)[1].Trim()
}

# A serving sidecar's command line ends at the module or the console script: every other use
# of them takes an argument. A launcher and what it launched are one sidecar.
function Test-Single {
    $serving = @{}
    # WinSW's wrapper is named after its service (seriatim-node.exe) and is no sidecar.
    $wrappers = Join-Path $Root 'winsw'
    foreach ($process in @(Get-Processes)) {
        if ($process.ExecutablePath -and
            (Split-Path -Parent $process.ExecutablePath) -eq $wrappers) { continue }
        if ($process.Name -notmatch '^(pythonw?[\d.]*|seriatim-node)\.exe$') { continue }
        if ($null -eq $process.CommandLine) { return "a Python process's command line can't be read" }
        if ($process.CommandLine -match '(\s-m\s*"?seriatim_node|seriatim-node(\.exe|-script\.py)?)"?\s*$') {
            $serving[$process.ProcessId] = $process
        }
    }
    if ($serving.Count -eq 0) { return 'no sidecar runs' }
    $launched = @($serving.Values | Where-Object {
            $serving.ContainsKey($_.ParentProcessId) -and
            (Test-Launch $serving[$_.ParentProcessId] $_)
        })
    $forks = @($launched | Group-Object ParentProcessId | Where-Object { $_.Count -gt 1 })
    if ($serving.Count - $launched.Count -ne 1 -or $forks.Count -gt 0) {
        return 'more than one sidecar runs'
    }
}

function Test-Autostart {
    $entries = @(Get-SeriatimRunEntry) + @(Get-SeriatimStartupEntry)
    $found = @($entries | Where-Object { $_.Name -match 'ollama' -or $_.Data -match 'ollama' })
    if ($found.Count -gt 0) { "$($found.Count) auto-start entry or entries start Ollama" }
    if (@(Get-Processes | Where-Object { $_.Name -eq 'ollama app.exe' }).Count -gt 0) {
        'the Ollama tray app is running'
    }
}

function Test-Environment {
    $environment = Get-ServiceEnvironment $OllamaService
    $uri = $null
    $value = [string]$environment['OLLAMA_HOST']
    if (-not ($value -and [Uri]::TryCreate("http://$value", [UriKind]::Absolute, [ref]$uri) -and
            (Test-Loopback $uri.DnsSafeHost) -and $uri.Port -eq (Get-OllamaPort))) {
        "OLLAMA_HOST is not loopback at the sidecar's Ollama port"
    }
    if ([string]$environment['OLLAMA_NUM_PARALLEL'] -cne '1') { 'OLLAMA_NUM_PARALLEL is not 1' }
    $service = @(Get-SeriatimService -Name $OllamaService)
    if ($service.Count -ne 1 -or $service[0].ProcessId -eq 0) {
        return 'the Ollama service is not running'
    }
    Test-Loaded $OllamaService @()
}

# Whether a running service started after everything it reads at start last changed, and
# recorded that content as it started: a copy can bring old file times with it. A service gets
# the machine's variables as they were when Windows started.
function Test-Loaded([string]$Service, [string[]]$Files) {
    $found = @(Get-SeriatimService -Name $Service)
    if ($found.Count -ne 1 -or $found[0].ProcessId -eq 0) { return "the $Service service is not running" }
    $process = @(Get-Processes | Where-Object { $_.ProcessId -eq $found[0].ProcessId })
    $started = $process[0].CreationDate.ToUniversalTime()
    # The service writes its record into its own log directory, after its process starts.
    $path = Join-Path $DataRoot "logs\$Service\loaded"
    if ($started -gt (Get-Item -LiteralPath $path).LastWriteTimeUtc) {
        return "the $Service service did not record its settings files at this start"
    }
    $record = @(Get-Content -LiteralPath $path -Encoding UTF8)
    foreach ($file in @(Join-Path $Root "winsw\$Service.xml") + $Files) {
        if ($started -lt (Get-SeriatimFileTime -Path $file)) {
            "the $Service service started before a settings file last changed"
            break
        }
        if ($record -notcontains (Get-SeriatimFileLine -Path $file)) {
            "the $Service service did not start with a settings file's present content"
            break
        }
    }
}

function Test-Current {
    $node = Get-ServiceEnvironment $NodeService
    $files = @()
    if ($node.ContainsKey('SERIATIM_NODE_CONFIG')) { $files += $node['SERIATIM_NODE_CONFIG'] }
    Test-Loaded $NodeService $files
    # services.exe reads the variables once, as it starts; Windows writes some before that.
    $manager = @(Get-Processes | Where-Object { $_.Name -eq 'services.exe' })
    if ((Get-SeriatimEnvironmentTime) -ge $manager[0].CreationDate.ToUniversalTime()) {
        'a machine variable changed since Windows started, so restart Windows'
    }
}

# One form for a setting from either side; $null is unset.
function ConvertTo-Setting([string]$Name, $Value) {
    if ($null -eq $Value) { return $null }
    $text = [string]$Value
    if ($Name -eq 'OLLAMA_FLASH_ATTENTION') {
        if ($text -match '^(1|true)$') { return 'true' }
        if ($text -match '^(0|false)$') { return 'false' }
    }
    return $text
}

function Test-Copies {
    Test-Current
    Test-Loaded $OllamaService @()
    $environment = Get-ServiceEnvironment $OllamaService
    $settings = Get-Settings
    $pairs = [ordered]@{
        OLLAMA_CONTEXT_LENGTH  = 'ollama_context_length'
        OLLAMA_KV_CACHE_TYPE   = 'ollama_kv_cache_type'
        OLLAMA_FLASH_ATTENTION = 'ollama_flash_attention'
        CUDA_VISIBLE_DEVICES   = 'cuda_visible_devices'
        CUDA_DEVICE_ORDER      = 'cuda_device_order'
    }
    foreach ($name in $pairs.Keys) {
        $ollama = ConvertTo-Setting $name $environment[$name]
        $sidecar = ConvertTo-Setting $name $settings.($pairs[$name])
        if (($null -eq $ollama) -ne ($null -eq $sidecar) -or $ollama -cne $sidecar) {
            "$name differs between Ollama and the sidecar"
        }
    }
}

function Test-Order {
    $environment = Get-ServiceEnvironment $OllamaService
    $devices = ([string]$environment['CUDA_VISIBLE_DEVICES']) -split ','
    if (@($devices | Where-Object { $_.Trim() -match '^-?\d+$' }).Count -gt 0 -and
        [string]$environment['CUDA_DEVICE_ORDER'] -cne 'PCI_BUS_ID') {
        'CUDA_VISIBLE_DEVICES uses indices without CUDA_DEVICE_ORDER=PCI_BUS_ID'
    }
}

function Test-ServiceName {
    if ([string](Get-Settings).ollama_service -ne $OllamaService) {
        "SERIATIM_NODE_OLLAMA_SERVICE does not name $OllamaService"
    }
    if (@(Get-SeriatimService -Name $OllamaService).Count -ne 1) {
        "the $OllamaService service is not installed"
    }
}

# Whether an allow rule admits a listener: its protocol, ports, program and service all do.
function Test-Reach($Rule, [int]$Port, [string[]]$Programs, [string]$Service) {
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

# A single address: the host-length suffix of its own family is the only one allowed.
function ConvertTo-Address([string]$Text) {
    $bare, $suffix = $Text -split '/', 2
    $address = [System.Net.IPAddress]::Parse($bare)
    if ($null -ne $suffix) {
        $hosts = if ($address.AddressFamily -eq 'InterNetwork') { '32', [System.Net.IPAddress]::Broadcast.ToString() } else { '128' }
        if (@($hosts) -notcontains $suffix) { throw 'not a single address' }
    }
    return $address.ToString()
}

# The installer's rule, with every filter as §4 step 10 writes it.
function Test-GatewayRule($Rule, [string[]]$Gateways) {
    if ($Rule.Source -ne 'Local' -or @('TCP', '6') -notcontains $Rule.Protocol) { return $false }
    if ((@($Rule.LocalPort) -join ',') -ne "$SidecarPort") { return $false }
    if ($Rule.Profile -ne 'Private' -or $Rule.Program -ne 'Any' -or $Rule.Service -ne 'Any') {
        return $false
    }
    if ($Rule.Package -or (@($Rule.RemotePort) -join ',') -ne 'Any') { return $false }
    # A dynamic keyword adds sources that the address filter doesn't show.
    if (@($Rule.RemoteKeyword).Count -gt 0) { return $false }
    if ((@($Rule.LocalAddress) -join ',') -ne 'Any') { return $false }
    try {
        $remote = @($Rule.RemoteAddress | ForEach-Object { ConvertTo-Address $_ } | Sort-Object -Unique)
    } catch {
        return $false  # a subnet, a range or a keyword
    }
    return ($remote -join ',') -eq ($Gateways -join ',')
}

function Test-Firewall {
    $configured = @((Get-DeployConfig).gateway_addresses)
    if (@($configured | Where-Object { ([string]$_).Contains('/') }).Count -gt 0) {
        return 'a gateway in the deploy config is not a single address'
    }
    $gateways = @($configured |
            ForEach-Object { ConvertTo-Address $_ } | Sort-Object -Unique)
    if ($gateways.Count -eq 0) { return 'the deploy config names no gateway' }

    $profiles = @(Get-SeriatimFirewallProfile)
    if ($profiles.Count -ne 3) { return 'the three firewall profiles were not read' }
    $loopback = @(Get-SeriatimLoopbackAlias)
    $excluded = @{}
    foreach ($item in $profiles) {
        if ($item.Enabled -ne 'True') { "the $($item.Name) profile is off" }
        if ($item.DefaultInboundAction -ne 'Block') {
            "the $($item.Name) profile does not block inbound by default"
        }
        if ($null -eq $item.DisabledInterfaceAliases) {
            "the $($item.Name) profile's excluded interfaces can't be read"
        }
        foreach ($alias in @($item.DisabledInterfaceAliases)) {
            if ($alias -and $alias -ne 'NotConfigured' -and $loopback -notcontains $alias) {
                $excluded[$alias] = $true
            }
        }
    }
    if ($excluded.Count -gt 0) { "$($excluded.Count) interface(s) are excluded from the firewall" }

    foreach ($address in $gateways) {
        if ((Get-SeriatimNetworkCategory -Address $address) -ne 'Private') {
            'the interface that routes to <gateway> is not on the Private profile'
        }
    }

    $python = Get-NodePython
    $programs = @($python)
    $venv = Split-Path -Parent (Split-Path -Parent $python)
    $programs += Join-Path (Get-BaseDirectory $venv) 'python.exe'

    $rules = @(Get-SeriatimFirewallRule)
    $ollamaPort = Get-OllamaPort
    $open = @($rules | Where-Object { Test-Reach $_ $ollamaPort @() $OllamaService })
    if ($open.Count -gt 0) { "$($open.Count) allow rule(s) reach Ollama's port" }

    $reaching = @($rules | Where-Object { Test-Reach $_ $SidecarPort $programs $NodeService })
    $name = Get-SeriatimGatewayRuleName
    $others = @($reaching | Where-Object { $_.Name -ne $name })
    if ($others.Count -gt 0) { "$($others.Count) other allow rule(s) reach $SidecarPort" }
    $own = @($reaching | Where-Object { $_.Name -eq $name })
    if ($own.Count -ne 1) {
        "the installer's rule is missing"
    } elseif (-not (Test-GatewayRule $own[0] $gateways)) {
        "the installer's rule has been altered"
    }
}

# The exporter must read the directory the sidecar writes (the native form of REQ-53's mount).
function Test-Metrics {
    $directory = [string](Get-Settings).metrics_textfile_dir
    if (-not $directory) { return $NotApplicable }
    $service = @(Get-SeriatimService -Name 'windows_exporter')
    if ($service.Count -ne 1) { return 'the exporter is not installed' }
    if ($service[0].ProcessId -eq 0) { return 'the exporter is not running' }
    # The running process's own arguments: the service's saved ones can be newer than it.
    $process = @(Get-Processes | Where-Object { $_.ProcessId -eq $service[0].ProcessId })
    if ($process.Count -ne 1 -or -not $process[0].CommandLine) {
        return "the exporter's command line can't be read"
    }
    $line = [string]$process[0].CommandLine
    # The textfile collector is not one of the exporter's defaults, so it has to be named.
    $enabled = '(?:"--collectors\.enabled=(?<v>[^"]*)"|' +
    '--collectors\.enabled(?:=|\s+)(?:"(?<v>[^"]*)"|(?<v>[^\s"]+)))'
    $named = [regex]::Matches($line, $enabled)
    if ($named.Count -eq 0 -or
        @($named[$named.Count - 1].Groups['v'].Value -split ',' |
                ForEach-Object { $_.Trim() }) -notcontains 'textfile') {
        return "the exporter's command line does not enable the textfile collector"
    }
    $pattern = '(?:"--collector\.textfile\.director(?:y|ies)=(?<v>[^"]*)"|' +
    '--collector\.textfile\.director(?:y|ies)(?:=|\s+)(?:"(?<v>[^"]*)"|(?<v>[^\s"]+)))'
    $found = [regex]::Matches($line, $pattern)
    if ($found.Count -eq 0) { return 'the exporter names no textfile directory' }
    $read = $found[$found.Count - 1].Groups['v'].Value -split ',' |
        ForEach-Object { $_.Trim().TrimEnd('\') }
    if (@($read) -notcontains $directory.TrimEnd('\')) {
        'the exporter does not read the metrics directory'
    }
}

function Test-Exposure {
    $key = [string](Get-DeployConfig).admin_key
    if (-not $key) { return 'the deploy config holds no admin key' }
    # The key goes only to a listener that is the sidecar's.
    if (@(Test-Owner).Count -gt 0) {
        return "$SidecarPort is not confirmed as the sidecar's, so it was not asked"
    }
    # The listener can change between that test and the request, so the far end of the
    # request's own connection is tested before the key is written to it.
    $confirm = {
        param([int]$ClientPort)
        $cache.Remove('processes')
        $service = @(Get-SeriatimService -Name $NodeService)
        if ($service.Count -ne 1 -or $service[0].ProcessId -eq 0) { return $false }
        $peers = @(Get-SeriatimPeer -Port $SidecarPort -ClientPort $ClientPort)
        $tree = Get-ProcessTree $service[0].ProcessId
        return $peers.Count -gt 0 -and
            @($peers | Where-Object { -not $tree.ContainsKey($_) }).Count -eq 0
    }
    $status = Get-SeriatimStatus -Port $SidecarPort -Key $key -ConfirmPeer $confirm
    if ($null -eq $status) { return "the connection to $SidecarPort is not the sidecar's" }
    if ([string]$status.ollama.exposure -cne 'local_only') {
        'the sidecar does not report local_only'
    }
}

$items = @(
    @('bind', 'Test-Bind', "Ollama's port listens on loopback only"),
    @('owner', 'Test-Owner', "the sidecar service owns $SidecarPort"),
    @('single', 'Test-Single', 'exactly one sidecar runs'),
    @('autostart', 'Test-Autostart', 'nothing starts Ollama by itself'),
    @('environment', 'Test-Environment', "the Ollama service's settings are in force"),
    @('copies', 'Test-Copies', "the sidecar's copies match Ollama's settings"),
    @('order', 'Test-Order', 'the GPU order is fixed where indices are used'),
    @('service', 'Test-ServiceName', 'the sidecar names the Ollama service'),
    @('firewall', 'Test-Firewall', "only the gateway rule reaches $SidecarPort"),
    @('metrics', 'Test-Metrics', 'the exporter reads the metrics directory'),
    @('exposure', 'Test-Exposure', 'the sidecar reports local_only')
)

$failed = 0
foreach ($item in $items) {
    $id, $check, $good = $item
    try {
        $problems = @(& $check)
    } catch {
        # The error's text is not printed: it can hold an address or a path.
        $problems = @('could not be read')
    }
    if ($problems.Count -eq 0) {
        Write-Output "PASS $id $good"
    } elseif ($problems[0] -eq $NotApplicable) {
        Write-Output "N/A $id no metrics directory is set"
    } else {
        $failed++
        Write-Output "FAIL $id $($problems -join '; ')"
    }
}
Write-SeriatimLog -Message "local-only check: $failed item(s) failed"
if ($failed -gt 0) { exit 1 }
exit 0
