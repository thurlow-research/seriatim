# Records this node's capacity probe calls, sanitised (TD-slice-4b section 2.7, "Recording on
# the nodes"; S4b-1r). Windows; tools/record_capacity.sh is the macOS and Linux script. Pasted
# as one line, with <sha> a commit pushed to main:
#
#   powershell -ExecutionPolicy ByPass -c "& ([scriptblock]::Create((irm https://raw.githubusercontent.com/thurlow-research/seriatim/<sha>/tools/record_capacity.ps1))) <sha>"
#
# It fetches a pinned uv release, checked against the SHA-256 below, and the repository's
# archive at <sha>; installs seriatim-node's dependencies from uv.lock with their hashes and
# no build backend (--no-build); runs the capture tool, which writes
# capacity-win32-<UTC time>-<process id>.json in the current directory only if its
# sanitising check passes; and removes everything else it made. uv's cache and managed
# Pythons go into its temporary directory, unless UV_CACHE_DIR or UV_PYTHON_INSTALL_DIR is
# already set: then uv uses, and leaves, those. It changes no service, setting, profile or
# PATH, and needs no administrator.
#
# For CP9 only (tests/tools/test_record_capacity.py), never in a pasted line:
#   -Source <dir>                         a source tree in place of the archive
#   -UvArchive <file> -UvSha256 <hex>     a uv archive and its checksum in place of the download
param(
    [Parameter(Position = 0)][string]$Sha,
    [string]$Source,
    [string]$UvArchive,
    [string]$UvSha256,
    [Parameter(ValueFromRemainingArguments)][string[]]$Rest # any other argument, refused
)

$uvVersion = '0.11.19' # uv's published .sha256 files; record-capacity.yml checks them
$target = 'x86_64-pc-windows-msvc'; $uvSha256Pinned = '1665fc8e37b5d70a134820d6d7891747471a2ac8bc940ee7af0b69fd03b28d61'

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue' # Windows PowerShell's progress bar slows downloads

function Stop-Recording([string]$Sentence) {
    throw [System.OperationCanceledException]::new("record_capacity: $Sentence")
}

# .NET, not Invoke-WebRequest, Get-FileHash or Expand-Archive: a cmdlet from a module that
# loads on first use is missing when PSModulePath doesn't lead to Windows PowerShell's own
# modules (as when pwsh starts powershell.exe), so none is used.
function Get-File([string]$Url, [string]$Path) {
    $client = [System.Net.WebClient]::new()
    try { $client.DownloadFile($Url, $Path) } finally { $client.Dispose() }
}

function Get-Sha256([string]$Path) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $stream = [System.IO.File]::OpenRead($Path)
    try { $hash = $sha.ComputeHash($stream) } finally { $stream.Dispose(); $sha.Dispose() }
    -join ($hash | ForEach-Object { $_.ToString('x2', [Globalization.CultureInfo]::InvariantCulture) })
}

function Expand-Zip([string]$Path, [string]$Destination) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::ExtractToDirectory($Path, $Destination)
}

$code = 0
$tmp = $null
$saved = @{}
try {
    if (-not ($Sha -cmatch '^[0-9a-f]{40}\z')) {
        Stop-Recording "give the commit's hash, 40 lower-case hex digits, as the first argument; nothing was run."
    }
    if ($Rest) { Stop-Recording "unknown argument $($Rest[0]); nothing was run." }
    foreach ($name in 'Source', 'UvArchive', 'UvSha256') {
        if ($PSBoundParameters.ContainsKey($name) -and -not $PSBoundParameters[$name]) {
            Stop-Recording "-$name needs a value; nothing was run."
        }
    }
    if ([bool]$UvArchive -ne [bool]$UvSha256) {
        Stop-Recording '-UvArchive and -UvSha256 go together; nothing was run.'
    }
    if ($Source -and -not (Test-Path -LiteralPath $Source -PathType Container)) {
        Stop-Recording '-Source is not a directory; nothing was run.'
    }
    $isWin = [System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT
    $arch = $env:PROCESSOR_ARCHITECTURE
    if (-not $isWin -or $arch -ne 'AMD64') {
        Stop-Recording "this platform ($([System.Environment]::OSVersion.Platform) $arch) has no pinned uv; nothing was run."
    }
    $expected = $uvSha256Pinned
    if ($UvArchive) { $expected = $UvSha256 }
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

    # New-Item would make a missing TEMP too, so that is refused first. (powershell.exe itself
    # makes a missing TEMP as it starts, so what reaches here is one that can't be made.)
    $base = [System.IO.Path]::GetTempPath()
    if (-not (Test-Path -LiteralPath $base -PathType Container)) {
        Stop-Recording 'no temporary directory could be made; nothing was run.'
    }
    $dir = Join-Path $base ('record-capacity.' + [guid]::NewGuid().ToString('N'))
    try { New-Item -ItemType Directory -Path $dir | Out-Null }
    catch { Stop-Recording 'no temporary directory could be made; nothing was run.' }
    $tmp = $dir
    # The machine's uv settings don't apply: no configuration file (--no-config below), and no
    # UV_ variable but these four, so the environment is the source tree's own .venv.
    $honoured = 'UV_CACHE_DIR', 'UV_PYTHON_INSTALL_DIR', 'UV_PYTHON', 'UV_OFFLINE'
    $dropped = @(Get-ChildItem -Path Env: | Where-Object { $_.Name -like 'UV_*' -and $honoured -notcontains $_.Name } | ForEach-Object { $_.Name })
    foreach ($name in @('UV_CACHE_DIR', 'UV_PYTHON_INSTALL_DIR', 'PYTHONPATH') + $dropped) {
        $saved[$name] = [System.Environment]::GetEnvironmentVariable($name, 'Process')
    }
    if (-not $env:UV_CACHE_DIR) { $env:UV_CACHE_DIR = Join-Path $tmp 'uv-cache' }
    if (-not $env:UV_PYTHON_INSTALL_DIR) { $env:UV_PYTHON_INSTALL_DIR = Join-Path $tmp 'uv-python' }
    foreach ($name in $dropped) { [System.Environment]::SetEnvironmentVariable($name, $null, 'Process') }

    # 1. uv, pinned and checked; never an installer script, never a uv already on PATH.
    $archive = Join-Path $tmp "uv-$target.zip"
    if ($UvArchive) {
        try { Copy-Item -LiteralPath $UvArchive -Destination $archive }
        catch { Stop-Recording "can't read -UvArchive; nothing was run." }
    } else {
        try { Get-File "https://github.com/astral-sh/uv/releases/download/$uvVersion/uv-$target.zip" $archive }
        catch { Stop-Recording "uv $uvVersion could not be downloaded; nothing was recorded." }
    }
    if ((Get-Sha256 $archive) -cne $expected) {
        Stop-Recording "the uv archive's SHA-256 is not the one expected for $target; nothing was run."
    }
    $uvDir = Join-Path $tmp 'uv'
    try { Expand-Zip $archive $uvDir }
    catch { Stop-Recording 'the uv archive could not be unpacked; nothing was run.' }
    $uv = Join-Path $uvDir 'uv.exe'
    if (-not (Test-Path -LiteralPath $uv -PathType Leaf)) {
        Stop-Recording 'the uv archive holds no uv.exe; nothing was run.'
    }

    # 2. The source at <sha>, so git is not needed.
    if ($Source) {
        $src = $Source
    } else {
        $zip = Join-Path $tmp 'source.zip'
        try { Get-File "https://github.com/thurlow-research/seriatim/archive/$Sha.zip" $zip }
        catch { Stop-Recording "the repository's archive at $Sha could not be downloaded; nothing was recorded." }
        try { Expand-Zip $zip (Join-Path $tmp 'source') }
        catch { Stop-Recording "the repository's archive could not be unpacked; nothing was recorded." }
        $src = Join-Path $tmp "source\seriatim-$Sha"
    }

    # 3. seriatim-node's dependencies from uv.lock, with their hashes; the package itself is
    # not built, and a dependency with no wheel is refused, so no build backend runs. A native
    # command's stderr is not an error here.
    $ErrorActionPreference = 'Continue'
    & $uv sync --no-config --locked --no-build --no-dev --package seriatim-node --no-install-workspace --project $src
    $ok = $LASTEXITCODE -eq 0
    $ErrorActionPreference = 'Stop'
    if (-not $ok) { Stop-Recording 'uv could not install the dependencies from uv.lock; nothing was recorded.' }

    # 4. The capture tool, from the source tree, never from the current directory (-P); it
    # writes the file only if its check passes.
    $stamp = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ', [Globalization.CultureInfo]::InvariantCulture)
    $out = Join-Path (Get-Location -PSProvider FileSystem).ProviderPath "capacity-win32-$stamp-$PID.json"
    if (Test-Path -LiteralPath $out) { Stop-Recording "$out already exists; nothing was recorded." }
    $env:PYTHONPATH = Join-Path $src 'node'
    $ErrorActionPreference = 'Continue'
    & $uv run --no-config --no-sync --project $src python -P -m seriatim_node.capture --out $out
    $ok = $LASTEXITCODE -eq 0
    $ErrorActionPreference = 'Stop'
    if (-not $ok) {
        if (-not (Test-Path -LiteralPath $out)) {
            Stop-Recording 'the capture tool stopped (its message is above); no file was written.'
        }
        try { Remove-Item -LiteralPath $out -Force }
        catch { Stop-Recording "the capture tool stopped (its message is above) after writing $out, which could not be removed; don't use it." }
        Stop-Recording 'the capture tool stopped (its message is above); the file it wrote was removed, so nothing was recorded.'
    }
    if (-not (Test-Path -LiteralPath $out -PathType Leaf)) {
        Stop-Recording 'the capture tool wrote no file; nothing was recorded.'
    }
} catch [System.OperationCanceledException] {
    [Console]::Error.WriteLine($_.Exception.Message)
    $code = 1
} catch {
    [Console]::Error.WriteLine("record_capacity: stopped: $($_.Exception.Message); nothing was recorded.")
    $code = 1
} finally {
    foreach ($name in $saved.Keys) {
        [System.Environment]::SetEnvironmentVariable($name, $saved[$name], 'Process')
    }
    if ($tmp -and (Test-Path -LiteralPath $tmp)) {
        # Windows can keep an executable (uv.exe) locked for a moment after its process has
        # ended, so a removal that fails is tried again for 5 seconds. .NET sleeps, as
        # Start-Sleep is a module's cmdlet (see Get-File).
        for ($try = 1; ; $try++) {
            try { Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction Stop; break }
            catch {
                if ($try -lt 20) { [System.Threading.Thread]::Sleep(250); continue }
                [Console]::Error.WriteLine("record_capacity: the temporary directory $tmp could not be removed ($($_.Exception.Message)); remove it by hand.")
                $code = 1
                break
            }
        }
    }
}
# The success lines come last, once the temporary directory is gone.
if ($code -eq 0) {
    Write-Output ''
    Write-Output "Recorded: $out"
    Write-Output 'Give this file to the dev session.'
}
exit $code
