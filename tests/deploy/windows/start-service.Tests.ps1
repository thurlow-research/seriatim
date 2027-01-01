BeforeAll {
    $script:deploy = Join-Path $PSScriptRoot '..\..\..\deploy\windows'
    Import-Module (Join-Path $script:deploy 'common.psm1') -Force

    # An install and a data directory under $TestDrive, and a program that notes its
    # arguments and exits 7.
    function New-Install {
        $root = Join-Path $TestDrive ([guid]::NewGuid().ToString('N'))
        foreach ($dir in 'scripts', 'winsw', 'data\logs\seriatim-ollama', 'data\logs\seriatim-node') {
            $null = New-Item -ItemType Directory -Path (Join-Path $root $dir)
        }
        foreach ($file in 'common.psm1', 'start-service.ps1') {
            Copy-Item -LiteralPath (Join-Path $script:deploy $file) -Destination "$root\scripts"
        }
        Set-Content -LiteralPath "$root\winsw\seriatim-ollama.xml" -Value '<service/>'
        Set-Content -LiteralPath "$root\winsw\seriatim-node.xml" -Value '<service/>'
        Set-Content -LiteralPath "$root\data\node.toml" -Value 'listen_port = 11434'
        Set-Content -LiteralPath "$root\program.cmd" -Encoding ASCII -Value @(
            '@echo %*> "%~dp0arguments.txt"', '@exit /b 7')
        return $root
    }

    function Invoke-Start($Root, $Service) {
        $arguments = '-NoProfile -ExecutionPolicy Bypass -File "{0}" -Service {1} -DataRoot "{2}"' -f
            "$Root\scripts\start-service.ps1", $Service, "$Root\data"
        $process = Start-Process -FilePath 'powershell.exe' -ArgumentList $arguments -Wait -PassThru `
            -NoNewWindow -RedirectStandardError (Join-Path $Root 'start.err')
        return $process.ExitCode
    }
}

Describe 'start-service.ps1' {
    BeforeEach {
        $script:root = New-Install
        $env:SERIATIM_PROGRAM = "$script:root\program.cmd"
        $env:SERIATIM_NODE_CONFIG = "$script:root\data\node.toml"
    }
    AfterEach {
        Remove-Item Env:SERIATIM_PROGRAM, Env:SERIATIM_NODE_CONFIG -ErrorAction SilentlyContinue
    }

    It 'records the XML, runs Ollama and passes its exit code on' {
        Invoke-Start $script:root 'seriatim-ollama' | Should -Be 7
        Get-Content -LiteralPath "$script:root\arguments.txt" | Should -Be 'serve'
        $record = @(Get-Content -LiteralPath "$script:root\data\logs\seriatim-ollama\loaded")
        $record | Should -Be @(Get-SeriatimFileLine -Path "$script:root\winsw\seriatim-ollama.xml")
    }

    It 'records the XML and node.toml, and runs the sidecar module' {
        Invoke-Start $script:root 'seriatim-node' | Should -Be 7
        Get-Content -LiteralPath "$script:root\arguments.txt" | Should -Be '-m seriatim_node'
        $record = @(Get-Content -LiteralPath "$script:root\data\logs\seriatim-node\loaded")
        $record | Should -Be @(
            (Get-SeriatimFileLine -Path "$script:root\winsw\seriatim-node.xml"),
            (Get-SeriatimFileLine -Path "$script:root\data\node.toml"))
    }

    It 'does not run the program when the record cannot be written' {
        Remove-Item -LiteralPath "$script:root\data\logs\seriatim-ollama"
        Invoke-Start $script:root 'seriatim-ollama' | Should -Not -Be 7
        Test-Path -LiteralPath "$script:root\arguments.txt" | Should -BeFalse
    }
}

Describe 'Get-SeriatimServiceXml' {
    BeforeAll {
        $script:values = @{
            ROOT = 'C:\Program Files\seriatim'; DATA = 'C:\ProgramData\seriatim'
            PROGRAM = 'C:\a & "b"\python.exe'; OLLAMA_PORT = '11435'; MAX_LOADED_MODELS = '3'
            KEEP_ALIVE = '5m'; MAX_QUEUE = '4'; OLLAMA_MODELS = 'D:\models'
        }
    }

    It 'fills <Name> with escaped values and adds the optional variables' -ForEach @(
        @{ Name = 'seriatim-ollama'; StartMode = 'Manual' }
        # Disabled until the firewall item has passed: Windows can't start a disabled service.
        @{ Name = 'seriatim-node'; StartMode = 'Disabled' }) {
        $xml = [xml](Get-SeriatimServiceXml -Template (Join-Path $script:deploy "$Name.xml") `
                -Values $script:values -Environment @{ CUDA_VISIBLE_DEVICES = '0' })
        $xml.SelectSingleNode('/service/id').InnerText | Should -Be $Name
        $program = $xml.SelectSingleNode("/service/env[@name='SERIATIM_PROGRAM']")
        $program.GetAttribute('value') | Should -Be $script:values.PROGRAM
        $xml.SelectSingleNode("/service/env[@name='CUDA_VISIBLE_DEVICES']").value |
            Should -Be '0'
        $xml.SelectSingleNode('/service/startmode').InnerText | Should -Be $StartMode
        $xml.OuterXml | Should -Not -Match '\{\{'
    }

    It 'refuses a missing value, a percent sign and a variable set twice' {
        $template = Join-Path $script:deploy 'seriatim-ollama.xml'
        $missing = $script:values.Clone()
        $missing.Remove('OLLAMA_MODELS')
        { Get-SeriatimServiceXml -Template $template -Values $missing } | Should -Throw
        $percent = $script:values.Clone()
        $percent.OLLAMA_MODELS = '%TEMP%'
        { Get-SeriatimServiceXml -Template $template -Values $percent } | Should -Throw
        { Get-SeriatimServiceXml -Template $template -Values $script:values `
                -Environment @{ OLLAMA_HOST = '0.0.0.0' } } | Should -Throw
    }
}
