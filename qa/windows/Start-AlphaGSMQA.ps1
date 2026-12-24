<#
.SYNOPSIS
Check an AlphaGSM installer on this PC, then open it in a fresh Windows Sandbox.

.DESCRIPTION
Runs on the tester's own Windows with the PowerShell that ships with Windows
(5.1 or later). It needs no Python, no admin rights and no network.

1. Checks the installer's SHA-256 against the value you were given.
2. Checks who signed it, unless you explicitly pass -AllowUnsigned.
3. Prepares C:\AlphaGSM-QA (or -Root): kit and input are read-only inside the
   sandbox; results is the only folder the sandbox can write to.
4. Writes AlphaGSM-QA.wsb and starts Windows Sandbox with it.

Nothing is installed on this PC. A -Certificate is trusted only inside the
sandbox, and the sandbox is deleted when you close it.

.EXAMPLE
.\Start-AlphaGSMQA.ps1 -Installer .\alphagsm-desktop-0.2.0-windows-x86_64-Setup.exe -Sha256 <64 hex> -AllowUnsigned
#>
[CmdletBinding()]
param(
    [string]$Installer,
    [string]$Sha256,
    [string]$Publisher,
    [string]$Certificate,
    [switch]$AllowUnsigned,
    [switch]$Network,
    [int]$MemoryMB = 4096,
    [string]$Root = 'C:\AlphaGSM-QA',
    [switch]$NoLaunch
)

Set-StrictMode -Version 2
$ErrorActionPreference = 'Stop'

$script:KitDirectory = $PSScriptRoot
$script:GuestScriptName = 'Invoke-AlphaGSMQAGuest.ps1'
$script:MarkerName = '.alphagsm-qa-root'
$script:InstallerNamePattern = '^[A-Za-z0-9][A-Za-z0-9._ -]{0,120}\.(exe|msi)$'

function Test-AlphaGSMQARoot {
    <# Refuse folders that would expose more than the dedicated QA folder. #>
    param([Parameter(Mandatory = $true)][string]$Path)
    if ($Path -notmatch '^[A-Za-z]:\\[A-Za-z0-9._ \\-]+$' -or $Path.Length -gt 180) {
        throw "Choose a plain absolute folder such as C:\AlphaGSM-QA (letters, digits, . _ - and spaces only): $Path"
    }
    $trimmed = $Path.TrimEnd('\')
    $parts = $trimmed.Split('\')
    if ($parts.Count -lt 2 -or ($parts | Where-Object { $_ -eq '..' -or $_ -eq '.' })) {
        throw "The QA folder must be a dedicated folder, not a drive root: $Path"
    }
    $protected = @($env:USERPROFILE, $env:SystemRoot, $env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:ProgramData) |
        Where-Object { $_ } | ForEach-Object { $_.TrimEnd('\') }
    foreach ($item in $protected) {
        if ($trimmed -ieq $item -or $item.StartsWith($trimmed + '\', [StringComparison]::OrdinalIgnoreCase)) {
            throw "The QA folder must not be, or contain, $item"
        }
    }
    return $trimmed
}

function ConvertTo-AlphaGSMQAXmlText {
    param([string]$Value)
    return [System.Security.SecurityElement]::Escape($Value)
}

function New-AlphaGSMQAWsb {
    <# Return the .wsb XML. With the defaults it equals AlphaGSM-QA.wsb byte for byte. #>
    param(
        [string]$Root = 'C:\AlphaGSM-QA',
        [int]$MemoryMB = 4096,
        [switch]$Network
    )
    $Root = Test-AlphaGSMQARoot -Path $Root
    if ($MemoryMB -lt 2048 -or $MemoryMB -gt 16384) {
        throw 'MemoryMB must be between 2048 and 16384.'
    }
    $networking = 'Disable'
    if ($Network) { $networking = 'Enable' }
    $lines = @(
        '<Configuration>',
        '  <vGPU>Disable</vGPU>',
        "  <Networking>$networking</Networking>",
        '  <AudioInput>Disable</AudioInput>',
        '  <VideoInput>Disable</VideoInput>',
        '  <PrinterRedirection>Disable</PrinterRedirection>',
        '  <ClipboardRedirection>Disable</ClipboardRedirection>',
        '  <ProtectedClient>Enable</ProtectedClient>',
        "  <MemoryInMB>$MemoryMB</MemoryInMB>",
        '  <MappedFolders>'
    )
    foreach ($folder in @(@('kit', 'true'), @('input', 'true'), @('results', 'false'))) {
        $lines += '    <MappedFolder>'
        $lines += '      <HostFolder>' + (ConvertTo-AlphaGSMQAXmlText ($Root + '\' + $folder[0])) + '</HostFolder>'
        $lines += '      <SandboxFolder>C:\QA\' + $folder[0] + '</SandboxFolder>'
        $lines += '      <ReadOnly>' + $folder[1] + '</ReadOnly>'
        $lines += '    </MappedFolder>'
    }
    $lines += '  </MappedFolders>'
    $lines += '  <LogonCommand>'
    $lines += '    <Command>powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\QA\kit\' + $script:GuestScriptName + '</Command>'
    $lines += '  </LogonCommand>'
    $lines += '</Configuration>'
    return (($lines -join "`n") + "`n")
}

function Read-AlphaGSMQACertificate {
    <# Accept only a public certificate file, never one carrying a private key. #>
    param([Parameter(Mandatory = $true)][string]$Path)
    $item = Get-Item -LiteralPath $Path
    if ($item.PSIsContainer -or $item.Length -gt 65536 -or $item.Extension -notin @('.cer', '.crt')) {
        throw 'Give a public .cer or .crt certificate file (at most 64 KB).'
    }
    $certificate = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2 -ArgumentList $item.FullName
    if ($certificate.HasPrivateKey) {
        throw 'The certificate file must not contain a private key.'
    }
    return $certificate
}

function Test-AlphaGSMQAInstaller {
    <# Check identity on the host before anything reaches the sandbox. #>
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Sha256,
        [string]$Publisher,
        [System.Security.Cryptography.X509Certificates.X509Certificate2]$TestCertificate,
        [switch]$AllowUnsigned
    )
    $item = Get-Item -LiteralPath $Path
    if ($item.PSIsContainer -or $item.Name -notmatch $script:InstallerNamePattern) {
        throw 'The installer must be a single .exe or .msi file with a plain name.'
    }
    if ($item.Length -le 0 -or $item.Length -gt 1GB) {
        throw 'The installer size is not plausible.'
    }
    if ($Sha256 -notmatch '^[0-9A-Fa-f]{64}$') {
        throw 'Give the SHA-256 you were sent separately: 64 hexadecimal characters.'
    }
    $modes = @(@($Publisher, $TestCertificate, $(if ($AllowUnsigned) { 'unsigned' })) | Where-Object { $_ })
    if ($modes.Count -ne 1) {
        throw 'Choose exactly one of -Publisher THUMBPRINT, -Certificate FILE or -AllowUnsigned.'
    }
    $actual = (Get-FileHash -LiteralPath $item.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $Sha256.ToLowerInvariant()) {
        throw "SHA-256 mismatch. Expected $($Sha256.ToLowerInvariant()), got $actual. Do not run this file."
    }
    $signature = Get-AuthenticodeSignature -LiteralPath $item.FullName
    $signer = ''
    if ($signature.SignerCertificate) { $signer = $signature.SignerCertificate.Thumbprint.ToLowerInvariant() }
    $status = [string]$signature.Status
    if ($Publisher) {
        if ($Publisher -notmatch '^[0-9A-Fa-f]{40}$') { throw 'The publisher thumbprint must be 40 hexadecimal characters.' }
        if ($status -ne 'Valid' -or $signer -ne $Publisher.ToLowerInvariant()) {
            throw "The installer is not validly signed by $Publisher (status $status)."
        }
    } elseif ($TestCertificate) {
        # The test root is trusted only inside the sandbox, so this PC may report it as untrusted.
        if ($status -notin @('Valid', 'UnknownError', 'NotTrusted') -or $signer -ne $TestCertificate.Thumbprint.ToLowerInvariant()) {
            throw "The installer is not signed by the given test certificate (status $status)."
        }
    }
    return [pscustomobject]@{ Name = $item.Name; FullName = $item.FullName; Sha256 = $actual; Status = $status; Signer = $signer }
}

function Initialize-AlphaGSMQARoot {
    <# Create or reuse only a folder this kit marked as its own; empty kit and input. #>
    param([Parameter(Mandatory = $true)][string]$Root)
    $Root = Test-AlphaGSMQARoot -Path $Root
    $marker = Join-Path $Root $script:MarkerName
    if (Test-Path -LiteralPath $Root) {
        $existing = @(Get-ChildItem -LiteralPath $Root -Force)
        if ($existing.Count -gt 0 -and -not (Test-Path -LiteralPath $marker)) {
            throw "$Root already exists and was not made by this kit. Choose an empty folder with -Root."
        }
    }
    New-Item -ItemType Directory -Force -Path $Root | Out-Null
    Set-Content -LiteralPath $marker -Value 'AlphaGSM Windows Sandbox QA folder' -Encoding Ascii
    foreach ($name in @('kit', 'input')) {
        $path = Join-Path $Root $name
        if (Test-Path -LiteralPath $path) {
            $folder = Get-Item -LiteralPath $path -Force
            if ($folder.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "$path must not be a link." }
            Get-ChildItem -LiteralPath $path -Force | Remove-Item -Recurse -Force
        } else {
            New-Item -ItemType Directory -Path $path | Out-Null
        }
    }
    New-Item -ItemType Directory -Force -Path (Join-Path $Root 'results') | Out-Null
    return $Root
}

function Write-AlphaGSMQAFile {
    param([string]$Path, [string]$Text)
    [IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding -ArgumentList $false))
}

function Start-AlphaGSMQA {
    param(
        [string]$Installer, [string]$Sha256, [string]$Publisher, [string]$Certificate,
        [switch]$AllowUnsigned, [switch]$Network, [int]$MemoryMB = 4096,
        [string]$Root = 'C:\AlphaGSM-QA', [switch]$NoLaunch
    )
    if (-not $Installer -or -not $Sha256) {
        throw 'Give -Installer FILE and -Sha256 HASH. Run Get-Help .\Start-AlphaGSMQA.ps1 -Full for details.'
    }
    $sandbox = Join-Path $env:SystemRoot 'System32\WindowsSandbox.exe'
    if (-not $NoLaunch -and -not (Test-Path -LiteralPath $sandbox)) {
        throw 'Windows Sandbox is not enabled. Turn on "Windows Sandbox" in Windows Features (Pro, Enterprise or Education), restart, then try again.'
    }
    $testCertificate = $null
    if ($Certificate) { $testCertificate = Read-AlphaGSMQACertificate -Path $Certificate }
    $checked = Test-AlphaGSMQAInstaller -Path $Installer -Sha256 $Sha256 -Publisher $Publisher -TestCertificate $testCertificate -AllowUnsigned:$AllowUnsigned
    $wsb = New-AlphaGSMQAWsb -Root $Root -MemoryMB $MemoryMB -Network:$Network
    $Root = Initialize-AlphaGSMQARoot -Root $Root
    Copy-Item -LiteralPath (Join-Path $script:KitDirectory ('guest\' + $script:GuestScriptName)) -Destination (Join-Path $Root 'kit')
    Copy-Item -LiteralPath $checked.FullName -Destination (Join-Path $Root 'input')
    $certificateName = $null
    $certificateThumbprint = $null
    if ($testCertificate) {
        $certificateName = 'test-certificate.cer'
        $certificateThumbprint = $testCertificate.Thumbprint.ToLowerInvariant()
        [IO.File]::WriteAllBytes((Join-Path $Root ('kit\' + $certificateName)), $testCertificate.RawData)
    }
    $signature = 'none'
    if ($Publisher) { $signature = 'publisher' } elseif ($testCertificate) { $signature = 'test-certificate' }
    $run = [ordered]@{
        schemaVersion = 1
        installer = $checked.Name
        sha256 = $checked.Sha256
        signature = $signature
        publisher = $(if ($Publisher) { $Publisher.ToLowerInvariant() } else { $null })
        certificate = $certificateName
        certificateThumbprint = $certificateThumbprint
        network = [bool]$Network
        preparedAt = (Get-Date).ToUniversalTime().ToString('o')
    }
    Write-AlphaGSMQAFile -Path (Join-Path $Root 'kit\run.json') -Text (($run | ConvertTo-Json) + "`n")
    $wsbPath = Join-Path $Root 'AlphaGSM-QA.wsb'
    Write-AlphaGSMQAFile -Path $wsbPath -Text $wsb
    Write-Host "Checked $($checked.Name): SHA-256 matches; signature status $($checked.Status)."
    Write-Host "Prepared $Root. Results will appear in $Root\results."
    if ($Network) { Write-Host 'Networking is ON for this sandbox. Only use it with a test server you were told to connect to.' }
    if ($NoLaunch) {
        Write-Host "Not launching. Open $wsbPath to start the sandbox."
        return $wsbPath
    }
    Start-Process -FilePath $sandbox -ArgumentList ('"' + $wsbPath + '"')
    Write-Host 'Windows Sandbox is starting. Close it when you are done; everything inside it is deleted.'
    return $wsbPath
}

if ($MyInvocation.InvocationName -ne '.') {
    Start-AlphaGSMQA -Installer $Installer -Sha256 $Sha256 -Publisher $Publisher -Certificate $Certificate `
        -AllowUnsigned:$AllowUnsigned -Network:$Network -MemoryMB $MemoryMB -Root $Root -NoLaunch:$NoLaunch | Out-Null
}
