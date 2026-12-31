# What the Windows deploy scripts share (TD-slice-5 §1): logging and the deploy config.
# Each system call a script makes is wrapped here, so that Pester can stub it; a wrapper is
# added with the first script that calls it. Windows PowerShell 5.1.

Set-StrictMode -Version 2.0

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

Export-ModuleMember -Function Write-SeriatimLog, Read-SeriatimDeployConfig
