BeforeAll {
    $script:Deploy = Join-Path $PSScriptRoot '..\..\..\deploy\windows'
    Import-Module (Join-Path $script:Deploy 'common.psm1') -Force
    $script:Check = Join-Path $script:Deploy 'check-local-only.ps1'

    # A node's files under $TestDrive, and what a good node's system calls answer. A test
    # changes $script:Fake, or a file, and runs the check again.
    function New-GoodNode {
        $root = Join-Path $TestDrive ([guid]::NewGuid().ToString())
        $venv = Join-Path $root 'venv\v1'
        foreach ($dir in 'winsw', 'venv\v1\Scripts', 'scripts', 'logs\seriatim-node',
            'logs\seriatim-ollama') {
            $null = New-Item -ItemType Directory -Force -Path (Join-Path $root $dir)
        }
        $python = Join-Path $venv 'Scripts\python.exe'
        Set-Content -LiteralPath (Join-Path $venv 'pyvenv.cfg') -Value 'home = C:\Python312'
        $config = Join-Path $root 'scripts\seriatim-deploy.json'
        Set-Content -LiteralPath $config -Encoding UTF8 -Value (
            '{"admin_key": "not-a-real-key", "gateway_addresses": ["192.0.2.10"]}')
        $started = (Get-Date).AddMinutes(5)
        $script:Scripts = Join-Path $venv 'Scripts'
        $wrapper = Join-Path $root 'winsw\seriatim-node.exe'

        $script:Fake = @{
            Root         = $root
            Config       = $config
            Python       = $python
            OllamaXml    = @{ OLLAMA_HOST = '127.0.0.1:11435'; OLLAMA_NUM_PARALLEL = '1' }
            Machine      = @{}
            Settings     = @{
                ollama_url             = 'http://127.0.0.1:11435/'
                ollama_service         = 'seriatim-ollama'
                ollama_context_length  = $null
                ollama_kv_cache_type   = $null
                ollama_flash_attention = $null
                cuda_visible_devices   = $null
                cuda_device_order      = $null
                metrics_textfile_dir   = $null
            }
            Listeners    = @{
                11435 = @([pscustomobject]@{ LocalAddress = '127.0.0.1'; ProcessId = 20 })
                11434 = @([pscustomobject]@{ LocalAddress = '0.0.0.0'; ProcessId = 12 })
            }
            Services     = @{
                'seriatim-node'   = [pscustomobject]@{ ProcessId = 10; PathName = 'x' }
                'seriatim-ollama' = [pscustomobject]@{ ProcessId = 20; PathName = 'x' }
            }
            Processes    = @(
                New-Process 10 1 'seriatim-node.exe' """$wrapper""" $started $wrapper
                New-Process 11 10 'python.exe' """$python"" -m seriatim_node" $started $python
                New-Process 12 11 'python.exe' '"C:\Python312\python.exe" -m seriatim_node' $started `
                    'C:\Python312\python.exe'
                New-Process 20 1 'ollama-winsw.exe' 'winsw' $started
                New-Process 4 1 'services.exe' $null (Get-Date).AddDays(-1)
            )
            Run          = @()
            Startup      = @()
            Profiles     = @(foreach ($name in 'Domain', 'Private', 'Public') {
                    [pscustomobject]@{
                        Name = $name; Enabled = 'True'; DefaultInboundAction = 'Block'
                        DisabledInterfaceAliases = @('NotConfigured')
                        AllowInboundRules = 'NotConfigured'; AllowLocalFirewallRules = 'NotConfigured'
                    }
                })
            Category     = 'Private'
            Rules        = @(New-Rule @{
                    Name = 'seriatim-node-gateway'; Profile = 'Private'; LocalPort = @('11434')
                    RemoteAddress = @('192.0.2.10')
                })
            Exposure     = 'local_only'
            Peer         = 12
            Asked        = 0
            EnvironmentTime = (Get-Date).ToUniversalTime().AddDays(-2)
        }
        Write-Xml 'seriatim-ollama' 'C:\ollama\ollama.exe' $script:Fake.OllamaXml
        Write-Xml 'seriatim-node' $python @{}
    }

    function New-Process($Id, $Parent, $Name, $CommandLine, $Created, $Path = $null) {
        [pscustomobject]@{
            ProcessId = $Id; ParentProcessId = $Parent; Name = $Name
            CommandLine = $CommandLine; CreationDate = $Created; ExecutablePath = $Path
        }
    }

    function New-Rule([hashtable]$Changes) {
        $rule = @{
            Name = 'other'; Source = 'Local'; Profile = 'Any'; Protocol = 'TCP'
            LocalPort = @('Any'); RemotePort = @('Any'); Program = 'Any'; Package = ''
            Service = 'Any'; LocalAddress = @('Any'); RemoteAddress = @('Any')
            RemoteKeyword = @()
        }
        foreach ($name in $Changes.Keys) { $rule[$name] = $Changes[$name] }
        [pscustomobject]$rule
    }

    function Write-Xml($Service, $Executable, $Environment) {
        $env = foreach ($name in $Environment.Keys) {
            '<env name="{0}" value="{1}"/>' -f $name, $Environment[$name]
        }
        Set-Content -LiteralPath (Join-Path $script:Fake.Root "winsw\$Service.xml") -Encoding UTF8 `
            -Value ("<service><executable>powershell.exe</executable>" +
                "<env name=`"SERIATIM_PROGRAM`" value=`"$Executable`"/>$env</service>")
        # What the service's prestart step records as it starts.
        $files = @(Join-Path $script:Fake.Root "winsw\$Service.xml")
        if ($Environment.ContainsKey('SERIATIM_NODE_CONFIG')) {
            $files += $Environment['SERIATIM_NODE_CONFIG']
        }
        $record = Join-Path $script:Fake.Root "logs\$Service\loaded"
        Write-SeriatimLoadedRecord -Files $files -Record $record
        # The good node's processes start 5 minutes from now, and record after that.
        (Get-Item -LiteralPath $record).LastWriteTimeUtc = [DateTime]::UtcNow.AddMinutes(10)
    }

    function Set-OllamaVariable($Name, $Value) {
        $script:Fake.OllamaXml[$Name] = $Value
        Write-Xml 'seriatim-ollama' 'C:\ollama\ollama.exe' $script:Fake.OllamaXml
    }

    # The lines of the check, without the summary, and its exit code.
    function Invoke-Check {
        $lines = @(& $script:Check -Root $script:Fake.Root -ConfigPath $script:Fake.Config `
                -DataRoot $script:Fake.Root)
        $script:ExitCode = $LASTEXITCODE
        $script:Output = $lines -join "`n"
        $result = @{}
        foreach ($line in $lines) {
            if ($line -match '^(PASS|FAIL|N/A) (\S+) ') { $result[$Matches[2]] = $Matches[1] }
        }
        return $result
    }
}

Describe 'check-local-only' {
    BeforeEach {
        # The mock bodies name $Fake without `script:`: they run under the check's own script
        # scope, where `$script:` would mean the check's variables.
        Mock Get-SeriatimListener { $Fake.Listeners[$Port] }
        Mock Get-SeriatimService { $Fake.Services[$Name] }
        Mock Get-SeriatimProcess { $Fake.Processes }
        Mock Get-SeriatimRunEntry { $Fake.Run }
        Mock Get-SeriatimStartupEntry { $Fake.Startup }
        Mock Get-SeriatimMachineEnvironment { $Fake.Machine.Clone() }
        Mock Invoke-SeriatimProgram {
            [pscustomobject]@{ ExitCode = 0; Output = (ConvertTo-Json $Fake.Settings) }
        }
        Mock Get-SeriatimFirewallProfile { $Fake.Profiles }
        Mock Get-SeriatimLoopbackAlias { 'Loopback Pseudo-Interface 1' }
        Mock Get-SeriatimNetworkCategory { $Fake.Category }
        Mock Get-SeriatimFirewallRule { $Fake.Rules }
        # The status document nests exposure under `ollama` (status.py).
        Mock Get-SeriatimStatus {
            if (-not (& $ConfirmPeer 50000)) { return }
            $Fake.Asked++
            [pscustomobject]@{ ollama = [pscustomobject]@{ exposure = $Fake.Exposure } }
        }
        Mock Get-SeriatimPeer { $Fake.Peer }
        Mock Get-SeriatimEnvironmentTime { $Fake.EnvironmentTime }
        New-GoodNode
    }

    It '[WC1] passes every item on a good node and exits 0' {
        $result = Invoke-Check
        $result.Count | Should -Be 11
        @($result.Values | Where-Object { $_ -eq 'FAIL' }).Count | Should -Be 0 -Because $script:Output
        $result['metrics'] | Should -Be 'N/A'
        $script:ExitCode | Should -Be 0
        Should -Invoke Get-SeriatimStatus -ParameterFilter { $Key -eq 'not-a-real-key' }
    }

    It '[WC2] fails bind for <Name>' -ForEach @(
        @{ Name = 'a non-loopback listener'; Addresses = @('127.0.0.1', '0.0.0.0') }
        @{ Name = 'a dual-stack wildcard'; Addresses = @('::') }
        @{ Name = 'no listener'; Addresses = @() }
    ) {
        $script:Fake.Listeners[11435] = @($Addresses | ForEach-Object {
                [pscustomobject]@{ LocalAddress = $_; ProcessId = 20 }
            })
        (Invoke-Check)['bind'] | Should -Be 'FAIL'
        $script:ExitCode | Should -Be 1
    }

    It '[WC2] fails bind for a listener on the other loopback address' {
        $script:Fake.Listeners[11435] = @(
            [pscustomobject]@{ LocalAddress = '::1'; ProcessId = 20 })
        (Invoke-Check)['bind'] | Should -Be 'FAIL'
    }

    It '[WC2] passes bind for a listener that is a child of the Ollama service' {
        $script:Fake.Processes += New-Process 21 20 'ollama.exe' 'ollama serve' `
            $script:Fake.Processes[3].CreationDate
        $script:Fake.Listeners[11435] = @(
            [pscustomobject]@{ LocalAddress = '127.0.0.1'; ProcessId = 21 })
        (Invoke-Check)['bind'] | Should -Be 'PASS'
    }

    It '[WC2] fails bind for a listener that is not the Ollama service' {
        $script:Fake.Listeners[11435] = @(
            [pscustomobject]@{ LocalAddress = '127.0.0.1'; ProcessId = 99 })
        (Invoke-Check)['bind'] | Should -Be 'FAIL'
    }

    It '[WC3] passes the parent and child of the venv' {
        $result = Invoke-Check
        $result['owner'] | Should -Be 'PASS'
        $result['single'] | Should -Be 'PASS'
    }

    It '[WC3] fails owner for <Name>' -ForEach @(
        @{ Name = 'a foreign listener'; Address = '0.0.0.0'; Owner = 20 }
        @{ Name = 'a loopback-only listener'; Address = '127.0.0.1'; Owner = 12 }
    ) {
        $script:Fake.Listeners[11434] = @(
            [pscustomobject]@{ LocalAddress = $Address; ProcessId = $Owner })
        (Invoke-Check)['owner'] | Should -Be 'FAIL'
    }

    It '[WC3] fails single for a second sidecar' {
        $script:Fake.Processes += New-Process 30 1 'python.exe' 'python.exe -m seriatim_node' (Get-Date)
        (Invoke-Check)['single'] | Should -Be 'FAIL'
    }

    It '[WC3] passes the console script, the venv python and the base python' {
        $created = $script:Fake.Processes[1].CreationDate
        $exe = Join-Path $script:Scripts 'seriatim-node.exe'
        $script:Fake.Processes[1].ParentProcessId = 9
        $script:Fake.Processes += New-Process 9 1 'seriatim-node.exe' """$exe""" $created $exe
        (Invoke-Check)['single'] | Should -Be 'PASS'
    }

    It '[WC3] fails single for <Name>' -ForEach @(
        @{ Name = 'a child older than its recorded parent'; Property = 'CreationDate' }
        @{ Name = 'a child that is not the base python'; Property = 'ExecutablePath' }
        @{ Name = 'a child with other arguments'; Property = 'CommandLine' }
    ) {
        $child = $script:Fake.Processes[2]
        $child.$Property = switch ($Property) {
            'CreationDate' { (Get-Date).AddHours(-1) }
            'ExecutablePath' { 'C:\Other\python.exe' }
            'CommandLine' { '"C:\Python312\python.exe" -I -m seriatim_node' }
        }
        (Invoke-Check)['single'] | Should -Be 'FAIL'
    }

    It '[WC3] does not count a sidecar command that takes an argument' {
        $script:Fake.Processes += New-Process 30 1 'python.exe' (
            'python.exe -I -m seriatim_node show-config') (Get-Date)
        (Invoke-Check)['single'] | Should -Be 'PASS'
    }

    It '[WC4] fails autostart for <Name>' -ForEach @(
        @{ Name = 'a Run value'; Where = 'Run'; Entry = @{ Name = 'Ollama'; Data = 'x.exe' } }
        @{ Name = 'a shortcut'; Where = 'Startup'; Entry = @{ Name = 'Ollama.lnk'; Data = '' } }
        @{ Name = 'a renamed shortcut'; Where = 'Startup'
            Entry = @{ Name = 'a.lnk'; Data = 'C:\x\ollama app.exe ' }
        }
    ) {
        $script:Fake[$Where] = @([pscustomobject]$Entry)
        (Invoke-Check)['autostart'] | Should -Be 'FAIL'
    }

    It '[WC4] fails autostart for a running tray app' {
        $script:Fake.Processes += New-Process 40 1 'ollama app.exe' 'x' (Get-Date)
        (Invoke-Check)['autostart'] | Should -Be 'FAIL'
    }

    It '[WC5] fails environment for <Name> set to <Value>' -ForEach @(
        @{ Name = 'OLLAMA_HOST'; Value = $null }
        @{ Name = 'OLLAMA_HOST'; Value = '0.0.0.0:11435' }
        @{ Name = 'OLLAMA_HOST'; Value = '127.0.0.1:11400' }
        @{ Name = 'OLLAMA_NUM_PARALLEL'; Value = $null }
        @{ Name = 'OLLAMA_NUM_PARALLEL'; Value = '4' }
    ) {
        if ($null -eq $Value) { $script:Fake.OllamaXml.Remove($Name); Set-OllamaVariable 'X' 'y' }
        else { Set-OllamaVariable $Name $Value }
        (Invoke-Check)['environment'] | Should -Be 'FAIL'
    }

    It '[WC5] reads a machine variable that the XML does not override' {
        $script:Fake.Machine['OLLAMA_FLASH_ATTENTION'] = '1'
        (Invoke-Check)['copies'] | Should -Be 'FAIL'
        $script:Fake.Machine['OLLAMA_NUM_PARALLEL'] = '4'
        (Invoke-Check)['environment'] | Should -Be 'PASS'
    }

    It '[WC5] fails environment for a service older than its XML' {
        $script:Fake.Processes[3].CreationDate = (Get-Date).AddHours(-1)
        (Invoke-Check)['environment'] | Should -Be 'FAIL'
    }

    It '[WC6] fails copies for a <Name> changed after the sidecar started' -ForEach @(
        @{ Name = 'node config' }
        @{ Name = 'node XML' }
    ) {
        $file = Join-Path $script:Fake.Root 'winsw\seriatim-node.xml'
        if ($Name -eq 'node config') {
            $file = Join-Path $script:Fake.Root 'node.toml'
            Set-Content -LiteralPath $file -Value '# node'
            Write-Xml 'seriatim-node' $script:Fake.Python @{ SERIATIM_NODE_CONFIG = $file }
        }
        (Get-Item -LiteralPath $file).LastWriteTimeUtc = [DateTime]::UtcNow.AddHours(1)
        (Invoke-Check)['copies'] | Should -Be 'FAIL'
    }

    It '[WC6] fails copies for a node XML <Name> that keeps an older modification time' -ForEach @(
        @{ Name = 'renamed over'; Rename = $true }
        @{ Name = 'copied over'; Rename = $false }
    ) {
        $file = Join-Path $script:Fake.Root 'winsw\seriatim-node.xml'
        $saved = "$file.saved"
        # Other settings, saved before the service started.
        $other = (Get-Content -LiteralPath $file -Raw) -replace '</service>',
            '<env name="SERIATIM_OTHER" value="1"/></service>'
        Set-Content -LiteralPath $saved -Encoding UTF8 -Value $other
        (Get-Item -LiteralPath $saved).LastWriteTimeUtc = [DateTime]::UtcNow.AddDays(-1)
        Start-Sleep -Milliseconds 200
        $started = Get-Date
        $script:Fake.Processes[0].CreationDate = $started
        (Invoke-Check)['copies'] | Should -Be 'PASS'
        Start-Sleep -Milliseconds 200
        if ($Rename) {
            Move-Item -LiteralPath $saved -Destination $file -Force
        } else {
            Copy-Item -LiteralPath $saved -Destination $file -Force
        }
        (Get-Item -LiteralPath $file).LastWriteTimeUtc | Should -BeLessThan $started.ToUniversalTime()
        (Invoke-Check)['copies'] | Should -Be 'FAIL'
    }

    It '[WC6] fails copies for a service that recorded nothing as it started' {
        Remove-Item -LiteralPath (Join-Path $script:Fake.Root 'logs\seriatim-node\loaded')
        (Invoke-Check)['copies'] | Should -Be 'FAIL'
    }

    It '[WC6] fails copies for a record left from an earlier start' {
        $record = Join-Path $script:Fake.Root 'logs\seriatim-node\loaded'
        (Get-Item -LiteralPath $record).LastWriteTimeUtc = [DateTime]::UtcNow.AddHours(-1)
        (Invoke-Check)['copies'] | Should -Be 'FAIL'
    }

    It '[WC6] fails copies for a machine variable changed since Windows started' {
        $script:Fake.EnvironmentTime = (Get-Date).ToUniversalTime()
        (Invoke-Check)['copies'] | Should -Be 'FAIL'
    }

    It '[WC6] passes equal copies' {
        Set-OllamaVariable 'OLLAMA_FLASH_ATTENTION' '1'
        Set-OllamaVariable 'CUDA_VISIBLE_DEVICES' '0'
        Set-OllamaVariable 'CUDA_DEVICE_ORDER' 'PCI_BUS_ID'
        $script:Fake.Settings.ollama_flash_attention = $true
        $script:Fake.Settings.cuda_visible_devices = '0'
        $script:Fake.Settings.cuda_device_order = 'PCI_BUS_ID'
        $result = Invoke-Check
        $result['copies'] | Should -Be 'PASS'
        $result['order'] | Should -Be 'PASS'
    }

    It '[WC6] fails copies for <Name>' -ForEach @(
        @{ Name = 'unequal values'; Ollama = '4096'; Sidecar = 8192 }
        @{ Name = 'a value only Ollama has'; Ollama = '4096'; Sidecar = $null }
        @{ Name = 'a value only the sidecar has'; Ollama = $null; Sidecar = 4096 }
    ) {
        if ($Ollama) { Set-OllamaVariable 'OLLAMA_CONTEXT_LENGTH' $Ollama }
        $script:Fake.Settings.ollama_context_length = $Sidecar
        (Invoke-Check)['copies'] | Should -Be 'FAIL'
    }

    It '[WC6] fails order for indices without PCI_BUS_ID' {
        Set-OllamaVariable 'CUDA_VISIBLE_DEVICES' '1,0'
        (Invoke-Check)['order'] | Should -Be 'FAIL'
    }

    It '[WC7] fails service for a wrong service name' {
        $script:Fake.Settings.ollama_service = 'Ollama'
        (Invoke-Check)['service'] | Should -Be 'FAIL'
    }

    It '[WC7] reports <Want> for the directory <Read>' -ForEach @(
        @{ Read = '"C:\a,C:\metrics\"'; Want = 'PASS' }
        @{ Read = 'C:\other'; Want = 'FAIL' }
    ) {
        $script:Fake.Settings.metrics_textfile_dir = 'C:\metrics'
        $script:Fake.Services['windows_exporter'] = [pscustomobject]@{ ProcessId = 50 }
        $script:Fake.Processes += New-Process 50 1 'windows_exporter.exe' (
            'exporter.exe --collectors.enabled="[defaults],textfile" ' +
            "--collector.textfile.directories=$Read") (Get-Date)
        (Invoke-Check)['metrics'] | Should -Be $Want
    }

    It '[WC7] fails metrics for <Name>' -ForEach @(
        @{ Name = 'a stopped exporter'; Id = 0; Enabled = '--collectors.enabled textfile' }
        @{ Name = 'textfile left out'; Id = 50; Enabled = '--collectors.enabled cpu,os' }
        @{ Name = 'only the default collectors'; Id = 50; Enabled = '' }
    ) {
        $script:Fake.Settings.metrics_textfile_dir = 'C:\metrics'
        $script:Fake.Services['windows_exporter'] = [pscustomobject]@{ ProcessId = $Id }
        $script:Fake.Processes += New-Process 50 1 'windows_exporter.exe' (
            "exporter.exe $Enabled --collector.textfile.directories=C:\metrics") (Get-Date)
        (Invoke-Check)['metrics'] | Should -Be 'FAIL'
    }

    It '[WC7] fails metrics when the running arguments are <Name>' -ForEach @(
        @{ Name = 'older than the saved ones'; Line = 'exporter.exe' }
        @{ Name = 'unreadable'; Line = $null }
    ) {
        $script:Fake.Settings.metrics_textfile_dir = 'C:\metrics'
        $script:Fake.Services['windows_exporter'] = [pscustomobject]@{
            ProcessId = 50
            PathName = 'exporter.exe --collectors.enabled=textfile ' +
                '--collector.textfile.directories=C:\metrics'
        }
        $script:Fake.Processes += New-Process 50 1 'windows_exporter.exe' $Line (Get-Date)
        (Invoke-Check)['metrics'] | Should -Be 'FAIL'
    }

    It '[WC8] fails firewall for <Name>' -ForEach @(
        @{ Name = 'a port rule'; Changes = @{ LocalPort = @('11435') } }
        @{ Name = 'an any-port rule'; Changes = @{} }
        @{ Name = 'an ollama.exe rule'; Changes = @{ Program = 'C:\x\ollama.exe' } }
        @{ Name = 'a base python.exe rule'; Changes = @{ Program = 'C:\Python312\python.exe' } }
        @{ Name = 'a port range'; Changes = @{ LocalPort = @('80', '11000-12000') } }
        @{ Name = 'a rule scoped to our service'; Changes = @{ Service = 'seriatim-node' } }
        @{ Name = 'a policy rule'; Changes = @{ Source = 'GroupPolicy'; LocalPort = @('11434') } }
    ) {
        $script:Fake.Rules += New-Rule $Changes
        (Invoke-Check)['firewall'] | Should -Be 'FAIL'
    }

    It '[WC8] passes a rule for <Name>' -ForEach @(
        @{ Name = 'an unrelated program'; Changes = @{ Program = 'C:\x\other.exe' } }
        @{ Name = 'an unrelated service'; Changes = @{ Service = 'other' } }
        @{ Name = 'an app package'; Changes = @{ Package = 'a-package' } }
        @{ Name = 'UDP'; Changes = @{ Protocol = 'UDP' } }
    ) {
        $script:Fake.Rules += New-Rule $Changes
        (Invoke-Check)['firewall'] | Should -Be 'PASS'
    }

    It '[WC8] fails firewall for a profile with <Property> <Value>' -ForEach @(
        @{ Property = 'Enabled'; Value = 'False' }
        @{ Property = 'DefaultInboundAction'; Value = 'Allow' }
        @{ Property = 'DisabledInterfaceAliases'; Value = @('Ethernet 2') }
        @{ Property = 'DisabledInterfaceAliases'; Value = $null }
    ) {
        $script:Fake.Profiles[2].$Property = $Value
        (Invoke-Check)['firewall'] | Should -Be 'FAIL'
    }

    It "[WC8] fails firewall for a Private profile with <Property> '<Value>'" -ForEach @(
        @{ Property = 'AllowInboundRules'; Value = 'False' }
        @{ Property = 'AllowLocalFirewallRules'; Value = 'False' }
        @{ Property = 'AllowInboundRules'; Value = '' }
        @{ Property = 'AllowLocalFirewallRules'; Value = '' }
    ) {
        $script:Fake.Profiles[1].$Property = $Value
        (Invoke-Check)['firewall'] | Should -Be 'FAIL'
    }

    It '[WC8] passes firewall for a Private profile that says it applies local rules' {
        $script:Fake.Profiles[1].AllowInboundRules = 'True'
        $script:Fake.Profiles[1].AllowLocalFirewallRules = 'True'
        (Invoke-Check)['firewall'] | Should -Be 'PASS'
    }

    It '[WC8] fails firewall for a gateway interface that is not Private' {
        $script:Fake.Category = 'Public'
        (Invoke-Check)['firewall'] | Should -Be 'FAIL'
    }

    It '[WC8] fails firewall for an installer rule with <Property> altered' -ForEach @(
        @{ Property = 'Profile'; Value = 'Any' }
        @{ Property = 'RemoteAddress'; Value = @('Any') }
        @{ Property = 'RemoteAddress'; Value = @('192.0.2.10', '192.0.2.11') }
        @{ Property = 'LocalPort'; Value = @('11434', '80') }
        @{ Property = 'Program'; Value = 'C:\x\other.exe' }
        @{ Property = 'Name'; Value = 'renamed' }
        @{ Property = 'RemoteKeyword'; Value = @('{00000000-0000-0000-0000-000000000001}') }
        @{ Property = 'RemoteAddress'; Value = @('192.0.2.10/128') }
    ) {
        $script:Fake.Rules[0].$Property = $Value
        (Invoke-Check)['firewall'] | Should -Be 'FAIL'
    }

    It '[WC8] fails firewall for an IPv6 subnet written with a /<Suffix> suffix' -ForEach @(
        @{ Suffix = '32' }
        @{ Suffix = [System.Net.IPAddress]::Broadcast.ToString() }
    ) {
        Set-Content -LiteralPath $script:Fake.Config -Encoding UTF8 -Value (
            '{"admin_key": "not-a-real-key", "gateway_addresses": ["::ffff:192.0.2.10"]}')
        $script:Fake.Rules[0].RemoteAddress = @("::ffff:192.0.2.10/$Suffix")
        (Invoke-Check)['firewall'] | Should -Be 'FAIL'
    }

    It '[WC8] fails firewall for a configured gateway with a prefix' {
        Set-Content -LiteralPath $script:Fake.Config -Encoding UTF8 -Value (
            '{"admin_key": "not-a-real-key", "gateway_addresses": ["192.0.2.10/32"]}')
        (Invoke-Check)['firewall'] | Should -Be 'FAIL'
    }

    It '[WC9] fails exposure for <Value>' -ForEach @(
        @{ Value = 'exposed' }
        @{ Value = 'unverified' }
    ) {
        $script:Fake.Exposure = $Value
        (Invoke-Check)['exposure'] | Should -Be 'FAIL'
    }

    It '[WC9] fails exposure for no answer' {
        Mock Get-SeriatimStatus { throw 'no answer' }
        (Invoke-Check)['exposure'] | Should -Be 'FAIL'
    }

    It '[WC9] sends no key to a listener that is not the sidecar' {
        $script:Fake.Listeners[11434] = @(
            [pscustomobject]@{ LocalAddress = '127.0.0.1'; ProcessId = 99 })
        (Invoke-Check)['exposure'] | Should -Be 'FAIL'
        Should -Invoke Get-SeriatimStatus -Times 0 -Exactly
    }

    It '[WC9] sends no key when the connection reaches another process' {
        $script:Fake.Peer = 99
        (Invoke-Check)['exposure'] | Should -Be 'FAIL'
        $script:Fake.Asked | Should -Be 0
    }

    # In the module's scope, where the mocks above don't reach: these call the real wrappers.
    It '[WC9] writes nothing to a peer that is not confirmed' {
        InModuleScope common {
            $server = New-Object System.Net.Sockets.TcpListener(
                [System.Net.IPAddress]::Loopback, 0)
            $server.Start()
            try {
                $port = $server.LocalEndpoint.Port
                $status = Get-SeriatimStatus -Port $port -Key 'not-a-real-key' -ConfirmPeer { $false }
                $status | Should -BeNullOrEmpty
                $peer = $server.AcceptTcpClient()
                $peer.GetStream().ReadByte() | Should -Be -1
                $peer.Close()
            } finally {
                $server.Stop()
            }
        }
    }

    It '[WC9] names the peer of its connection and sends the key on that one' {
        InModuleScope common {
            $server = New-Object System.Net.Sockets.TcpListener(
                [System.Net.IPAddress]::Loopback, 0)
            $server.Start()
            $seen = @{}
            try {
                $port = $server.LocalEndpoint.Port
                # The reply is sent before the request, so that one thread can play both ends.
                $status = Get-SeriatimStatus -Port $port -Key 'not-a-real-key' -ConfirmPeer {
                    param([int]$ClientPort)
                    $seen.Peers = @(Get-SeriatimPeer -Port $port -ClientPort $ClientPort)
                    $seen.Peer = $server.AcceptTcpClient()
                    $reply = [Text.Encoding]::ASCII.GetBytes(
                        "HTTP/1.1 200 OK`r`n`r`n{`"ollama`": {`"exposure`": `"local_only`"}}")
                    # Taken before the shutdown: GetStream refuses a socket that has been shut down.
                    $seen.Stream = $seen.Peer.GetStream()
                    $seen.Stream.Write($reply, 0, $reply.Length)
                    $seen.Peer.Client.Shutdown([System.Net.Sockets.SocketShutdown]::Send)
                    return $true
                }
                $status.ollama.exposure | Should -Be 'local_only'
                $seen.Peers | Should -Contain $PID
                $request = (New-Object System.IO.StreamReader($seen.Stream)).ReadToEnd()
                $request | Should -Match 'Authorization: Bearer not-a-real-key'
                $seen.Peer.Close()
            } finally {
                $server.Stop()
            }
        }
    }

    It '[WC6] reads when a machine variable was last written' {
        InModuleScope common {
            $written = Get-SeriatimEnvironmentTime
            $written | Should -BeLessThan ([DateTime]::UtcNow)
            $written.Year | Should -BeGreaterThan 2000
        }
    }

    It '[WC4] reads a redirected Startup folder, and fails one it cannot resolve' {
        InModuleScope common {
            Mock Get-SeriatimUserProfile { [pscustomobject]@{ Sid = 'S-1'; LocalPath = 'C:\x' } }
            Mock Test-Path { $true }
            Mock Read-SeriatimShellFolder { '%USERPROFILE%\moved' }
            @(Get-SeriatimStartupFolder)[-1] | Should -Be 'C:\x\moved'
            Mock Read-SeriatimShellFolder { '%HOMESHARE%\moved' }
            { Get-SeriatimStartupFolder } | Should -Throw
        }
    }

    It '[WC4] fails on a Startup folder that cannot be read, not skips it' {
        InModuleScope common {
            Mock Get-SeriatimUserProfile { [pscustomobject]@{ Sid = 'S-1'; LocalPath = 'C:\x' } }
            Mock Test-Path { Write-Error 'access is denied' }
            { Get-SeriatimStartupEntry } | Should -Throw
        }
    }

    It '[WC8] does not join firewall filters that share an id' {
        InModuleScope common {
            $filter = [pscustomobject]@{ InstanceID = 'a' }
            { ConvertTo-SeriatimFilterTable @($filter, $filter) } | Should -Throw
            (ConvertTo-SeriatimFilterTable @($filter)).Count | Should -Be 1
        }
    }

    It '[WC10] fails what it cannot read, runs the rest and prints no address or key' {
        Mock Get-SeriatimNetworkCategory { throw "no route to 192.0.2.10" }
        Mock Get-SeriatimRunEntry { throw 'not-a-real-key at 192.0.2.10' }
        $script:Fake.Listeners[11435] = @(
            [pscustomobject]@{ LocalAddress = '192.0.2.20'; ProcessId = 20 })
        $result = Invoke-Check
        $result.Count | Should -Be 11
        $result['firewall'] | Should -Be 'FAIL'
        $result['autostart'] | Should -Be 'FAIL'
        $result['exposure'] | Should -Be 'PASS'
        $script:Output | Should -Not -Match '192\.0\.2\.|not-a-real-key'
        $script:ExitCode | Should -Be 1
    }
}
