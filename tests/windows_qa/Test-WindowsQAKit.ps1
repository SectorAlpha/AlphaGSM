<#
Contract tests for qa/windows. Runs on Windows PowerShell 5.1 and PowerShell 7
without extra modules. Windows Sandbox itself is not started: hosted runners
cannot run it, so these tests never claim a sandbox acceptance run.
#>
Set-StrictMode -Version 2
$ErrorActionPreference = 'Stop'

$repo = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$kit = Join-Path $repo 'qa\windows'
$script:Failures = 0

function Assert-True {
    param([bool]$Condition, [string]$Message)
    if ($Condition) { Write-Host "ok   $Message" } else { Write-Host "FAIL $Message"; $script:Failures++ }
}

function Assert-Throws {
    param([scriptblock]$Block, [string]$Message, [string]$Pattern = '.')
    try {
        & $Block | Out-Null
        Write-Host "FAIL $Message (no error)"
        $script:Failures++
    } catch {
        Assert-True ($_.Exception.Message -match $Pattern) "$Message ($($_.Exception.Message))"
    }
}

function New-TestFolder {
    param([string]$Name)
    $base = $env:RUNNER_TEMP
    if (-not $base) { $base = 'C:\AlphaGSM-QA-Tests' }
    $path = Join-Path $base ($Name + '-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
    New-Item -ItemType Directory -Force -Path $path | Out-Null
    return $path
}

Write-Host "PowerShell $($PSVersionTable.PSVersion) ($($PSVersionTable.PSEdition))"

# Every script parses and stays ASCII: Windows PowerShell 5.1 reads BOM-less files as ANSI.
$scripts = @(Get-ChildItem -LiteralPath $kit -Recurse -Filter '*.ps1') + @(Get-Item -LiteralPath $PSCommandPath)
foreach ($file in $scripts) {
    $tokens = $null; $errors = $null
    [System.Management.Automation.Language.Parser]::ParseFile($file.FullName, [ref]$tokens, [ref]$errors) | Out-Null
    Assert-True (@($errors).Count -eq 0) "$($file.Name) parses"
    $bytes = [IO.File]::ReadAllBytes($file.FullName)
    Assert-True (@($bytes | Where-Object { $_ -gt 127 }).Count -eq 0) "$($file.Name) is ASCII"
}

. (Join-Path $kit 'Start-AlphaGSMQA.ps1')

# The shipped .wsb is exactly what the launcher writes with its defaults.
$static = [IO.File]::ReadAllText((Join-Path $kit 'AlphaGSM-QA.wsb')) -replace "`r`n", "`n"
Assert-True ((New-AlphaGSMQAWsb) -ceq $static) 'default generated .wsb equals AlphaGSM-QA.wsb'
[xml]$parsed = New-AlphaGSMQAWsb
Assert-True ($parsed.Configuration.Networking -eq 'Disable') 'networking is off by default'
Assert-True ((New-AlphaGSMQAWsb -Network) -match '<Networking>Enable</Networking>') '-Network turns networking on'
$folders = @($parsed.Configuration.MappedFolders.MappedFolder)
Assert-True ($folders.Count -eq 3) 'exactly three mapped folders'
Assert-True (@($folders | Where-Object { $_.ReadOnly -eq 'false' }).Count -eq 1 -and
             @($folders | Where-Object { $_.ReadOnly -eq 'false' })[0].SandboxFolder -eq 'C:\QA\results') 'only results is writable'
Assert-Throws { New-AlphaGSMQAWsb -MemoryMB 1024 } 'memory below 2048 MB is refused' 'MemoryMB'

foreach ($bad in @('C:\', 'relative\folder', 'C:\a&b', 'C:\a\..\b', $env:SystemRoot, (Split-Path -Parent $env:USERPROFILE))) {
    Assert-Throws { Test-AlphaGSMQARoot -Path $bad } "QA folder '$bad' is refused"
}
Assert-True ((Test-AlphaGSMQARoot -Path 'C:\AlphaGSM-QA\') -eq 'C:\AlphaGSM-QA') 'a dedicated QA folder is accepted'

# Installer identity is checked before anything is prepared.
$downloads = New-TestFolder 'downloads'
$installer = Join-Path $downloads 'alphagsm-desktop-0.2.0-windows-x86_64-Setup.exe'
[IO.File]::WriteAllBytes($installer, [byte[]](1..64))
$hash = (Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash.ToLowerInvariant()
Assert-True ((Test-AlphaGSMQAInstaller -Path $installer -Sha256 $hash -AllowUnsigned).Sha256 -eq $hash) 'matching SHA-256 with -AllowUnsigned is accepted'
Assert-Throws { Test-AlphaGSMQAInstaller -Path $installer -Sha256 ('0' * 64) -AllowUnsigned } 'a wrong SHA-256 is refused' 'mismatch'
Assert-Throws { Test-AlphaGSMQAInstaller -Path $installer -Sha256 $hash } 'no signature choice is refused' 'exactly one'
Assert-Throws { Test-AlphaGSMQAInstaller -Path $installer -Sha256 $hash -AllowUnsigned -Publisher ('a' * 40) } 'two signature choices are refused' 'exactly one'
Assert-Throws { Test-AlphaGSMQAInstaller -Path $installer -Sha256 $hash -Publisher ('a' * 40) } 'an unsigned file is refused when a publisher is required' 'not validly signed'
$oddName = Join-Path $downloads 'setup;calc.exe'
[IO.File]::WriteAllBytes($oddName, [byte[]](1..8))
Assert-Throws { Test-AlphaGSMQAInstaller -Path $oddName -Sha256 ('0' * 64) -AllowUnsigned } 'an unusual installer name is refused' 'plain name'

# Preparing a run lays out kit, input and results, and records the checked identity.
$root = Join-Path (New-TestFolder 'prepared') 'AlphaGSM-QA'
$wsbPath = Start-AlphaGSMQA -Installer $installer -Sha256 $hash -AllowUnsigned -Root $root -NoLaunch
Assert-True (Test-Path -LiteralPath (Join-Path $root 'kit\Invoke-AlphaGSMQAGuest.ps1')) 'guest script is copied into kit'
Assert-True (Test-Path -LiteralPath (Join-Path $root 'input\alphagsm-desktop-0.2.0-windows-x86_64-Setup.exe')) 'installer is copied into input'
Assert-True (@(Get-ChildItem -LiteralPath (Join-Path $root 'input')).Count -eq 1) 'input holds only the installer'
$run = Get-Content -LiteralPath (Join-Path $root 'kit\run.json') -Raw | ConvertFrom-Json
Assert-True ($run.sha256 -eq $hash -and $run.signature -eq 'none' -and $run.network -eq $false) 'run.json records the checked identity'
Assert-True (([IO.File]::ReadAllText($wsbPath)) -match [regex]::Escape("<HostFolder>$root\results</HostFolder>")) 'the written .wsb maps this QA folder'
$again = Start-AlphaGSMQA -Installer $installer -Sha256 $hash -AllowUnsigned -Root $root -NoLaunch
Assert-True ($again -eq $wsbPath) 'a folder made by this kit can be reused'
$foreign = New-TestFolder 'foreign'
Set-Content -LiteralPath (Join-Path $foreign 'notes.txt') -Value 'not ours'
Assert-Throws { Start-AlphaGSMQA -Installer $installer -Sha256 $hash -AllowUnsigned -Root $foreign -NoLaunch } 'a non-empty folder not made by this kit is refused' 'not made by this kit'

# Guest: classify builds, and stop before installing when identity does not match.
. (Join-Path $kit 'guest\Invoke-AlphaGSMQAGuest.ps1')
$kinds = @{ 'alphagsm-desktop-0.2.0-windows-x86_64.msi' = 'msi'; 'alphagsm-desktop-0.2.0-windows-x86_64-Setup.exe' = 'nsis';
            'alphagsm-1.2.3-windows-X64.exe' = 'core'; 'alphagsm-1.2.3-windows-ARM64.exe' = 'core'; 'notes.exe' = 'unknown'; 'bad;name.msi' = 'unknown' }
foreach ($name in $kinds.Keys) {
    Assert-True ((Get-AlphaGSMQAInstallerKind -Name $name) -eq $kinds[$name]) "$name is classified as $($kinds[$name])"
}

function New-GuestRoot {
    param([string]$Sha256, [string]$Signature = 'none', [string]$Publisher = $null)
    $guest = New-TestFolder 'guest'
    foreach ($name in @('kit', 'input', 'results')) { New-Item -ItemType Directory -Path (Join-Path $guest $name) | Out-Null }
    Copy-Item -LiteralPath $installer -Destination (Join-Path $guest 'input')
    $description = [ordered]@{ schemaVersion = 1; installer = 'alphagsm-desktop-0.2.0-windows-x86_64-Setup.exe'; sha256 = $Sha256;
                               signature = $Signature; publisher = $Publisher; certificate = $null; certificateThumbprint = $null; network = $false }
    Set-Content -LiteralPath (Join-Path $guest 'kit\run.json') -Value ($description | ConvertTo-Json) -Encoding Ascii
    return $guest
}

function Get-GuestSummary {
    param([string]$Guest)
    $folder = @(Get-ChildItem -LiteralPath (Join-Path $Guest 'results') -Directory)[0]
    return (Get-Content -LiteralPath (Join-Path $folder.FullName 'summary.json') -Raw | ConvertFrom-Json)
}

$tampered = New-GuestRoot -Sha256 ('0' * 64)
Assert-True ((Invoke-AlphaGSMQAGuest -QARoot $tampered -NonInteractive) -eq 'failed') 'guest fails when the installer hash differs'
$guestSteps = @((Get-GuestSummary $tampered).steps)
Assert-True (@($guestSteps | Where-Object { $_.step -eq 'verify-installer' -and $_.status -eq 'failed' }).Count -eq 1) 'guest records the hash failure'
Assert-True (@($guestSteps | Where-Object { $_.step -eq 'install' }).Count -eq 0) 'guest installs nothing after a hash failure'

$unsigned = New-GuestRoot -Sha256 $hash -Signature 'publisher' -Publisher ('a' * 40)
Assert-True ((Invoke-AlphaGSMQAGuest -QARoot $unsigned -NonInteractive) -eq 'failed') 'guest fails when the required publisher signature is missing'
$guestSteps = @((Get-GuestSummary $unsigned).steps)
Assert-True (@($guestSteps | Where-Object { $_.step -eq 'signature' -and $_.status -eq 'failed' }).Count -eq 1) 'guest records the signature failure'
Assert-True (@($guestSteps | Where-Object { $_.step -eq 'install' }).Count -eq 0) 'guest installs nothing after a signature failure'

if ($script:Failures -gt 0) {
    Write-Host "$script:Failures check(s) failed"
    exit 1
}
Write-Host 'All Windows QA kit checks passed'
