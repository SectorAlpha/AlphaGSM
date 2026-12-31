<#
Tests for alphagsm.ps1 on Windows PowerShell 5.1 and PowerShell 7.

Needs Python with requirements.txt installed. With -MinecraftJar and -Java it
also runs a real Minecraft server through the wrapper (subprocess backend):
create, setup, start, info --json in the pipeline, Unicode console input,
logs, stop. Without them that lifecycle is reported as skipped, never passed.
#>
param(
    [string]$MinecraftJar,
    [string]$Java
)
Set-StrictMode -Version 2
$ErrorActionPreference = 'Stop'

$repo = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$wrapper = Join-Path $repo 'alphagsm.ps1'
$script:Failures = 0

function Assert-True {
    param([bool]$Condition, [string]$Message)
    if ($Condition) { Write-Host "ok   $Message" } else { Write-Host "FAIL $Message"; $script:Failures++ }
}

function Invoke-Wrapper {
    <# Run alphagsm.ps1 as a user would; returns @{ Code; Text }. Errors never stop the test. #>
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $lines = @(& $wrapper @args 2>&1 | ForEach-Object { "$_" })
        return @{ Code = $LASTEXITCODE; Text = ($lines -join "`n") }
    } finally {
        $ErrorActionPreference = $previous
    }
}

function Invoke-WrapperProcess {
    <# Run alphagsm.ps1 in a child PowerShell with -File, as scripts and tasks do. #>
    $shell = (Get-Process -Id $PID).Path
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $lines = @(& $shell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $wrapper @args 2>&1 | ForEach-Object { "$_" })
        return @{ Code = $LASTEXITCODE; Text = ($lines -join "`n") }
    } finally {
        $ErrorActionPreference = $previous
    }
}

function Invoke-WrapperJson {
    <# Only stdout reaches ConvertFrom-Json, exactly as in a user's pipeline. #>
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $json = (& $wrapper @args 2>$null) -join "`n"
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($code -ne 0 -or -not $json) { return $null }
    return ($json | ConvertFrom-Json)
}

Write-Host "PowerShell $($PSVersionTable.PSVersion) ($($PSVersionTable.PSEdition))"

foreach ($file in @($wrapper, $PSCommandPath)) {
    $tokens = $null; $errors = $null
    [System.Management.Automation.Language.Parser]::ParseFile($file, [ref]$tokens, [ref]$errors) | Out-Null
    Assert-True (@($errors).Count -eq 0) "$(Split-Path -Leaf $file) parses"
    Assert-True (@([IO.File]::ReadAllBytes($file) | Where-Object { $_ -gt 127 }).Count -eq 0) "$(Split-Path -Leaf $file) is ASCII"
}

. $wrapper
$python = Find-AlphaGSMPython
Assert-True ($null -ne $python) 'a Python 3.10+ interpreter is found'

# Arguments reach Python exactly, in the quoting mode this PowerShell uses and,
# on PowerShell 7.3+, in the legacy mode Windows PowerShell 5.1 always uses.
$eAcute = [string][char]0xE9
$cases = @('a b', '', 'he said "hi"', 'a" b', 'trail\', 'back\\"slash', 'C:\Program Files\x\',
           '-x', 'semi;colon', '%PATH%', '$(not-expanded)', "caf$eAcute", '  lead and trail  ', '\\server\share')
$echo = 'import json, sys; sys.stdout.write(json.dumps(sys.argv[1:], ensure_ascii=False))'

function Test-ArgumentRoundTrip {
    param([string]$Mode)
    $output = (Invoke-AlphaGSMNative -FilePath $python.FilePath -ArgumentList (@($python.Prefix) + @('-c', $echo) + $cases)) -join ''
    # Windows PowerShell 5.1 emits a JSON array as one object; enumerate it.
    $received = @(($output | ConvertFrom-Json) | ForEach-Object { $_ })
    Assert-True ($received.Count -eq $cases.Count) "$Mode mode passes $($cases.Count) arguments (got $($received.Count): $output)"
    for ($index = 0; $index -lt [Math]::Min($received.Count, $cases.Count); $index++) {
        Assert-True ([string]$received[$index] -ceq $cases[$index]) "$Mode mode keeps argument [$($cases[$index])]"
    }
}

Test-ArgumentRoundTrip -Mode $(if (Test-AlphaGSMStandardArgumentPassing) { 'standard' } else { 'legacy' })
if ($PSVersionTable.PSVersion -ge [version]'7.3') {
    $PSNativeCommandArgumentPassing = 'Legacy'
    Assert-True (-not (Test-AlphaGSMStandardArgumentPassing)) 'Legacy setting is detected'
    Test-ArgumentRoundTrip -Mode 'legacy'
    Remove-Variable -Name PSNativeCommandArgumentPassing
}
Assert-True (-not (Test-Path Env:PYTHONIOENCODING)) 'the caller environment is restored'

# Clear errors before any Python runs, read from the wrapper's own stderr.
if (-not (Test-Path -LiteralPath (Join-Path $repo 'alphagsm.conf')) -and -not $env:ALPHAGSM_CONFIG_LOCATION) {
    $missing = Invoke-WrapperProcess --version
    Assert-True ($missing.Code -eq 2 -and $missing.Text -match 'alphagsm.conf-template') "a missing alphagsm.conf explains how to create it ($($missing.Code))"
}
$savedPython = $env:ALPHAGSM_PYTHON
$savedConfig = $env:ALPHAGSM_CONFIG_LOCATION
$env:ALPHAGSM_CONFIG_LOCATION = $PSCommandPath
$env:ALPHAGSM_PYTHON = 'C:\no\such\python.exe'
$wrongPython = Invoke-WrapperProcess --version
Assert-True ($wrongPython.Code -eq 9 -and $wrongPython.Text -match 'ALPHAGSM_PYTHON') "a wrong ALPHAGSM_PYTHON stops with exit code 9 ($($wrongPython.Code))"
foreach ($pair in @(@('ALPHAGSM_PYTHON', $savedPython), @('ALPHAGSM_CONFIG_LOCATION', $savedConfig))) {
    if ($pair[1]) { Set-Item -Path "Env:$($pair[0])" -Value $pair[1] } else { Remove-Item -Path "Env:$($pair[0])" -ErrorAction SilentlyContinue }
}

# Isolated AlphaGSM state, like scripts/verify_binary.py.
$base = $env:RUNNER_TEMP
if (-not $base) { $base = [IO.Path]::GetTempPath() }
$work = Join-Path $base ('alphagsm ps ' + [guid]::NewGuid().ToString('N').Substring(0, 8))
$local = Join-Path $work 'AppData\Local'
$userconf = Join-Path $local 'alphagsm'
New-Item -ItemType Directory -Force -Path $userconf | Out-Null
foreach ($name in @('HOME', 'USERPROFILE')) { Set-Item -Path "Env:$name" -Value $work }
$env:LOCALAPPDATA = $local
$env:APPDATA = Join-Path $work 'AppData\Roaming'
$paths = "[core]`nalphagsm_path = $userconf`n[downloader]`ndb_path = $userconf\downloads\db.txt`ntarget_path = $userconf\downloads\files`n"
Set-Content -LiteralPath (Join-Path $work 'alphagsm.conf') -Value $paths -Encoding Ascii
Set-Content -LiteralPath (Join-Path $userconf 'alphagsm.conf') -Encoding Ascii -Value ($paths +
    "[server]`ndatapath = $userconf\conf`n[runtime]`nbackend = process`n[process]`nbackend = subprocess`n" +
    "[screen]`nscreenlog_path = $userconf\logs`nsessiontag = AlphaGSM-PowerShell#`nkeeplogs = 1`n")
$env:ALPHAGSM_CONFIG_LOCATION = Join-Path $work 'alphagsm.conf'

$version = Invoke-Wrapper --version
Assert-True ($version.Code -eq 0 -and $version.Text -match '^AlphaGSM \S+') "--version works ($($version.Text))"
$fileVersion = Invoke-WrapperProcess --version
Assert-True ($fileVersion.Code -eq 0 -and $fileVersion.Text -eq $version.Text) 'powershell -File alphagsm.ps1 works the same'
$failed = Invoke-WrapperProcess nosuchserver status
Assert-True ($failed.Code -eq 1) "powershell -File keeps AlphaGSM's exit code ($($failed.Code))"
$help = Invoke-Wrapper --help
Assert-True ($help.Code -eq 0 -and $help.Text -match 'alphagsm SERVER COMMAND') '--help works'
$desktop = Invoke-WrapperJson desktop capabilities
Assert-True ($null -ne $desktop -and ('AlphaGSM ' + $desktop.alphaGsmVersion) -eq $version.Text) 'desktop capabilities JSON goes through the pipeline'
$qa = Invoke-WrapperJson qa capabilities
Assert-True ($null -ne $qa -and $qa.schemaVersion -eq 1) 'qa capabilities JSON goes through the pipeline'
Assert-True ((Invoke-Wrapper nosuchserver status).Code -eq 1) 'an unknown server keeps AlphaGSM exit code 1'
$created = Invoke-Wrapper 'ps test' create minecraft.vanilla
Assert-True ($created.Code -eq 0) 'a server name with a space reaches AlphaGSM'
if ($created.Code -ne 0) { Write-Host $created.Text }
$again = Invoke-Wrapper 'ps test' create minecraft.vanilla
Assert-True ($again.Code -ne 0 -and $again.Text -match 'already') 'the same spaced name is found again'
$notSetUp = Invoke-Wrapper 'ps test' info --json
Assert-True ($notSetUp.Code -eq 1 -and $notSetUp.Text -match "setup") "an unconfigured server keeps operation exit code 1 and a setup hint (got $($notSetUp.Code))"

if ($MinecraftJar -and $Java) {
    $name = 'psmc'
    $install = Join-Path $work 'minecraft server'
    $port = [int]((& $python.FilePath @($python.Prefix) -c "import sys; sys.path.insert(0, r'$repo\scripts'); import select_test_port; print(select_test_port.pick_free_port_group(1))") -join '')
    $jar = Join-Path $work 'server.jar'
    Copy-Item -LiteralPath $MinecraftJar -Destination $jar
    $steps = @(
        @('create', 'minecraft.vanilla'),
        @('set', 'javapath', $Java),
        @('setup', '-n', '-l', [string]$port, $install, '-u', ([Uri]$jar).AbsoluteUri)
    )
    $ready = $true
    foreach ($step in $steps) {
        $result = Invoke-Wrapper $name @step
        Assert-True ($result.Code -eq 0) "lifecycle: $($step[0]) ($($result.Code))"
        if ($result.Code -ne 0) { Write-Host $result.Text; $ready = $false; break }
    }
    if ($ready) {
        Add-Content -LiteralPath (Join-Path $install 'server.properties') -Value "online-mode=false`nview-distance=2`nsimulation-distance=2" -Encoding Ascii
        $start = Invoke-Wrapper $name start
        Assert-True ($start.Code -eq 0) 'lifecycle: start'
        try {
            $info = $null
            $deadline = (Get-Date).AddMinutes(5)
            while ((Get-Date) -lt $deadline) {
                $info = Invoke-WrapperJson $name info --json
                if ($info -and $info.protocol -eq 'slp') { break }
                Start-Sleep -Seconds 2
            }
            Assert-True ($null -ne $info -and $info.protocol -eq 'slp' -and $info.players_online -eq 0) 'lifecycle: info --json | ConvertFrom-Json reports the live server'
            Assert-True ((Invoke-Wrapper $name status).Text -match 'Server is running') 'lifecycle: status'
            $marker = "powershell-console-$PID-caf$eAcute"
            Assert-True ((Invoke-Wrapper $name send "say $marker").Code -eq 0) 'lifecycle: send with spaces and Unicode'
            $seen = $false
            $deadline = (Get-Date).AddSeconds(30)
            while (-not $seen -and (Get-Date) -lt $deadline) {
                $seen = (Invoke-Wrapper $name logs -n 100).Text.Contains($marker)
                if (-not $seen) { Start-Sleep -Seconds 1 }
            }
            Assert-True $seen 'lifecycle: the Unicode console line reached the server log'
        } finally {
            $stop = Invoke-Wrapper $name stop
            Assert-True ($stop.Code -eq 0) 'lifecycle: stop'
        }
        Assert-True ((Invoke-Wrapper $name status).Text -match "isn't running") 'lifecycle: stopped'
    }
} else {
    Write-Host 'SKIPPED lifecycle: pass -MinecraftJar and -Java to run a real server'
}

if ($script:Failures -gt 0) {
    Write-Host "$script:Failures check(s) failed"
    exit 1
}
Write-Host 'All alphagsm.ps1 checks passed'
