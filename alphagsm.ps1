<#
.SYNOPSIS
Run AlphaGSM from a source checkout in PowerShell, with the same arguments as ./alphagsm.

.DESCRIPTION
Windows PowerShell 5.1 and PowerShell 7 compatible. Examples:

    .\alphagsm.ps1 --version
    .\alphagsm.ps1 mymc create minecraft.vanilla
    .\alphagsm.ps1 mymc info --json | ConvertFrom-Json

Python 3.10 or newer is chosen in this order: $env:ALPHAGSM_PYTHON (a python.exe
path), the active virtual environment, .venv\Scripts\python.exe in this folder,
python, python3, then the py launcher. That is the Python where you installed
requirements.txt. The Microsoft Store "python" placeholder is skipped.

Arguments reach AlphaGSM exactly as PowerShell gives them, including empty
strings, spaces and quotes. PowerShell still reads a bare -- as its own marker
and turns unquoted numbers such as 007 into 7, so quote those: '--', '007'.
Output stays in the PowerShell pipeline and the exit code is AlphaGSM's.

The standalone alphagsm.exe needs none of this; run it directly.
#>

Set-StrictMode -Version 2

$script:AlphaGSMRoot = $PSScriptRoot
$script:AlphaGSMMinimumPython = '(3, 10)'

function Test-AlphaGSMPython {
    <# True when the candidate runs and is Python 3.10 or newer. #>
    param([Parameter(Mandatory = $true)][string]$FilePath, [string[]]$Prefix = @())
    $check = "import sys; sys.exit(0 if sys.version_info >= $script:AlphaGSMMinimumPython else 1)"
    $ErrorActionPreference = 'Continue'
    try {
        & $FilePath @Prefix -c $check *> $null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Find-AlphaGSMPython {
    <# Returns @{ FilePath; Prefix } for the first suitable interpreter, or $null. #>
    $candidates = New-Object System.Collections.ArrayList
    if ($env:ALPHAGSM_PYTHON) {
        if ($env:ALPHAGSM_PYTHON -notmatch '(?i)\.exe$' -or -not (Test-Path -LiteralPath $env:ALPHAGSM_PYTHON -PathType Leaf)) {
            throw "ALPHAGSM_PYTHON must be the full path of a python.exe: $env:ALPHAGSM_PYTHON"
        }
        if (-not (Test-AlphaGSMPython -FilePath $env:ALPHAGSM_PYTHON)) {
            throw "ALPHAGSM_PYTHON is not Python 3.10 or newer: $env:ALPHAGSM_PYTHON"
        }
        return @{ FilePath = $env:ALPHAGSM_PYTHON; Prefix = @() }
    }
    $venvs = @()
    if ($env:VIRTUAL_ENV) { $venvs += (Join-Path $env:VIRTUAL_ENV 'Scripts\python.exe') }
    $venvs += (Join-Path $script:AlphaGSMRoot '.venv\Scripts\python.exe')
    foreach ($venv in $venvs) {
        if (Test-Path -LiteralPath $venv -PathType Leaf) { [void]$candidates.Add(@{ FilePath = $venv; Prefix = @() }) }
    }
    foreach ($name in @('python', 'python3', 'py')) {
        $command = Get-Command -Name $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $command) { continue }
        $prefix = @()
        if ($name -eq 'py') { $prefix = @('-3') }
        [void]$candidates.Add(@{ FilePath = $command.Source; Prefix = $prefix })
    }
    foreach ($candidate in $candidates) {
        if (Test-AlphaGSMPython -FilePath $candidate.FilePath -Prefix $candidate.Prefix) { return $candidate }
    }
    return $null
}

function ConvertTo-AlphaGSMWindowsArgument {
    <#
    Quote one argument for the C runtime that parses python.exe's command line.
    Quotes become "" inside a quoted argument: the runtime reads that as one
    literal quote, and PowerShell's legacy quoting, which counts quote
    characters, then never wraps or splits the result again.
    #>
    param([AllowEmptyString()][Parameter(Mandatory = $true)][string]$Value)
    $builder = New-Object System.Text.StringBuilder
    [void]$builder.Append('"')
    $backslashes = 0
    foreach ($character in $Value.ToCharArray()) {
        if ($character -eq '\') {
            $backslashes++
            continue
        }
        if ($character -eq '"') {
            [void]$builder.Append([char]92, 2 * $backslashes)
            [void]$builder.Append('""')
        } else {
            [void]$builder.Append([char]92, $backslashes)
            [void]$builder.Append($character)
        }
        $backslashes = 0
    }
    [void]$builder.Append([char]92, 2 * $backslashes)
    [void]$builder.Append('"')
    return $builder.ToString()
}

function Test-AlphaGSMStandardArgumentPassing {
    <# PowerShell 7.3+ quotes native arguments correctly unless set to Legacy. #>
    if ($PSVersionTable.PSVersion -lt [version]'7.3') { return $false }
    $mode = Get-Variable -Name PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue
    return ($mode -ne 'Legacy')
}

function Invoke-AlphaGSMNative {
    <# Run a native program with exact arguments; output goes to the pipeline. #>
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [AllowEmptyCollection()][AllowEmptyString()][string[]]$ArgumentList = @()
    )
    # Windows PowerShell 5.1 turns redirected native stderr into errors; never let
    # a caller's 'Stop' preference end AlphaGSM's output early.
    $ErrorActionPreference = 'Continue'
    $passed = @($ArgumentList)
    if (-not (Test-AlphaGSMStandardArgumentPassing)) {
        $passed = @($ArgumentList | ForEach-Object { ConvertTo-AlphaGSMWindowsArgument -Value $_ })
    }
    $setEncoding = -not $env:PYTHONIOENCODING
    $consoleEncoding = $null
    $pipeEncoding = $OutputEncoding
    try {
        if ($setEncoding) { $env:PYTHONIOENCODING = 'utf-8' }
        try {
            $consoleEncoding = [Console]::OutputEncoding
            [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding -ArgumentList $false
        } catch {
            $consoleEncoding = $null  # No console, as in some hosts: nothing to change.
        }
        $global:OutputEncoding = New-Object System.Text.UTF8Encoding -ArgumentList $false
        & $FilePath @passed
        return
    } finally {
        if ($setEncoding) { Remove-Item -Path Env:PYTHONIOENCODING -ErrorAction SilentlyContinue }
        if ($null -ne $consoleEncoding) {
            try { [Console]::OutputEncoding = $consoleEncoding } catch { $consoleEncoding = $null }
        }
        $global:OutputEncoding = $pipeEncoding
    }
}

function Invoke-AlphaGSM {
    <# Run the checkout's alphagsm entry point; returns nothing, sets $LASTEXITCODE. #>
    param([AllowEmptyCollection()][AllowEmptyString()][string[]]$ArgumentList = @())
    $entry = Join-Path $script:AlphaGSMRoot 'alphagsm'
    if (-not $env:ALPHAGSM_CONFIG_LOCATION -and -not (Test-Path -LiteralPath (Join-Path $script:AlphaGSMRoot 'alphagsm.conf'))) {
        [Console]::Error.WriteLine("AlphaGSM needs a config file first. In $script:AlphaGSMRoot run:")
        [Console]::Error.WriteLine('    Copy-Item alphagsm.conf-template alphagsm.conf')
        $global:LASTEXITCODE = 2
        return
    }
    $python = $null
    try {
        $python = Find-AlphaGSMPython
    } catch {
        [Console]::Error.WriteLine($_.Exception.Message)
        $global:LASTEXITCODE = 9
        return
    }
    if (-not $python) {
        [Console]::Error.WriteLine('AlphaGSM needs Python 3.10 or newer. Install it from python.org, or set ALPHAGSM_PYTHON to a python.exe.')
        $global:LASTEXITCODE = 9
        return
    }
    Invoke-AlphaGSMNative -FilePath $python.FilePath -ArgumentList (@($python.Prefix) + @($entry) + @($ArgumentList))
}

if ($MyInvocation.InvocationName -ne '.') {
    $forwarded = @($args | ForEach-Object { if ($null -eq $_) { '' } else { [string]$_ } })
    Invoke-AlphaGSM -ArgumentList $forwarded
    exit $LASTEXITCODE
}
