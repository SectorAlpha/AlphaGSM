<#
.SYNOPSIS
Runs inside Windows Sandbox at logon: install the checked AlphaGSM build, run
fixed checks and write results to the only writable folder, C:\QA\results.

.DESCRIPTION
Windows PowerShell 5.1 compatible (the only PowerShell inside Windows Sandbox).
It reads C:\QA\kit\run.json written by Start-AlphaGSMQA.ps1, re-checks the
installer's SHA-256 and signature inside the sandbox, installs it silently,
then checks that it starts. Each run gets its own results\run-<time> folder
with summary.json, summary.txt, a transcript, install logs and screenshots.
Nothing here downloads, uploads or sends anything.
#>
[CmdletBinding()]
param(
    [string]$QARoot = 'C:\QA',
    [switch]$NonInteractive,
    [int]$StartupSeconds = 20
)

Set-StrictMode -Version 2
$ErrorActionPreference = 'Stop'

$script:AlphaGSMQASteps = New-Object System.Collections.ArrayList
$script:InstallerNamePattern = '^[A-Za-z0-9][A-Za-z0-9._ -]{0,120}\.(exe|msi)$'

function Add-AlphaGSMQAStep {
    param([string]$Name, [ValidateSet('passed', 'failed', 'skipped', 'info')][string]$Status, [string]$Detail = '')
    if ($Detail.Length -gt 4000) { $Detail = $Detail.Substring(0, 4000) + ' [truncated]' }
    [void]$script:AlphaGSMQASteps.Add([ordered]@{ step = $Name; status = $Status; detail = $Detail })
    Write-Host ('[{0}] {1}: {2}' -f $Status.ToUpperInvariant(), $Name, $Detail)
}

function Get-AlphaGSMQAInstallerKind {
    <# Desktop MSI, Desktop NSIS setup, or the standalone AlphaGSM core executable. #>
    param([Parameter(Mandatory = $true)][string]$Name)
    if ($Name -notmatch $script:InstallerNamePattern) { return 'unknown' }
    if ($Name -match '(?i)\.msi$') { return 'msi' }
    if ($Name -match '(?i)setup\.exe$') { return 'nsis' }
    if ($Name -match '(?i)^alphagsm-[0-9][0-9A-Za-z.-]*-windows-(X64|ARM64)\.exe$') { return 'core' }
    return 'unknown'
}

function Read-AlphaGSMQARun {
    param([Parameter(Mandatory = $true)][string]$Path)
    $item = Get-Item -LiteralPath $Path
    if ($item.Length -gt 16384) { throw 'run.json is too large.' }
    $run = Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json
    if ($run.schemaVersion -ne 1 -or [string]$run.installer -notmatch $script:InstallerNamePattern -or
            [string]$run.sha256 -notmatch '^[0-9a-f]{64}$' -or $run.signature -notin @('none', 'publisher', 'test-certificate')) {
        throw 'run.json is not a valid AlphaGSM QA run description.'
    }
    return $run
}

function Invoke-AlphaGSMQAProcess {
    <# Run a program with a hard time limit; output goes to files in the results folder. #>
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$ArgumentList = @(),
        [int]$TimeoutSeconds = 600,
        [string]$OutputPrefix
    )
    $parameters = @{ FilePath = $FilePath; PassThru = $true }
    if ($ArgumentList.Count -gt 0) { $parameters.ArgumentList = $ArgumentList }
    if ($OutputPrefix) {
        $parameters.NoNewWindow = $true
        $parameters.RedirectStandardOutput = $OutputPrefix + '.stdout.txt'
        $parameters.RedirectStandardError = $OutputPrefix + '.stderr.txt'
    }
    $process = Start-Process @parameters
    $null = $process.Handle  # Keep the handle so ExitCode is available after exit.
    if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
        Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
        return [pscustomobject]@{ TimedOut = $true; ExitCode = $null }
    }
    $process.WaitForExit()
    return [pscustomobject]@{ TimedOut = $false; ExitCode = $process.ExitCode }
}

function Get-AlphaGSMQAText {
    param([string]$Path, [int]$Limit = 2000)
    if (-not (Test-Path -LiteralPath $Path)) { return '' }
    $text = (Get-Content -LiteralPath $Path -Raw -ErrorAction SilentlyContinue)
    if ($null -eq $text) { return '' }
    $text = $text.Trim()
    if ($text.Length -gt $Limit) { $text = $text.Substring(0, $Limit) + ' [truncated]' }
    return $text
}

function Save-AlphaGSMQAScreenshot {
    param([Parameter(Mandatory = $true)][string]$Path)
    try {
        Add-Type -AssemblyName System.Windows.Forms, System.Drawing
        $bounds = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
        $bitmap = New-Object System.Drawing.Bitmap -ArgumentList $bounds.Width, $bounds.Height
        $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
        try {
            $graphics.CopyFromScreen($bounds.Location, [System.Drawing.Point]::Empty, $bounds.Size)
            $bitmap.Save($Path, [System.Drawing.Imaging.ImageFormat]::Png)
        } finally {
            $graphics.Dispose()
            $bitmap.Dispose()
        }
        return $true
    } catch {
        return $false
    }
}

function Get-AlphaGSMQAWebView2Version {
    foreach ($key in @('HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
                       'HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}')) {
        $value = Get-ItemProperty -Path $key -Name pv -ErrorAction SilentlyContinue
        if ($value -and $value.pv -and $value.pv -ne '0.0.0.0') { return [string]$value.pv }
    }
    return $null
}

function Find-AlphaGSMQADesktop {
    $roots = @($env:LOCALAPPDATA, $env:ProgramFiles, ${env:ProgramFiles(x86)}) | Where-Object { $_ }
    foreach ($root in $roots) {
        $direct = Join-Path $root 'alphagsm-desktop\alphagsm-desktop.exe'
        if (Test-Path -LiteralPath $direct) { return $direct }
    }
    foreach ($root in $roots) {
        $found = Get-ChildItem -LiteralPath $root -Filter 'alphagsm-desktop.exe' -Recurse -Depth 3 -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) { return $found.FullName }
    }
    return $null
}

function Test-AlphaGSMQASignature {
    param($Run, [string]$Path)
    $signature = Get-AuthenticodeSignature -LiteralPath $Path
    $signer = ''
    if ($signature.SignerCertificate) { $signer = $signature.SignerCertificate.Thumbprint.ToLowerInvariant() }
    $detail = "status $($signature.Status); signer $signer"
    $expected = $null
    if ($Run.signature -eq 'publisher') { $expected = [string]$Run.publisher }
    if ($Run.signature -eq 'test-certificate') { $expected = [string]$Run.certificateThumbprint }
    if ($null -eq $expected) {
        Add-AlphaGSMQAStep 'signature' 'info' ("unsigned run allowed by the tester; $detail")
        return $true
    }
    if ([string]$signature.Status -eq 'Valid' -and $signer -eq $expected) {
        Add-AlphaGSMQAStep 'signature' 'passed' $detail
        return $true
    }
    Add-AlphaGSMQAStep 'signature' 'failed' ("expected a Valid signature from $expected; $detail")
    return $false
}

function Install-AlphaGSMQABuild {
    param([string]$Kind, [string]$Path, [string]$Results)
    if ($Kind -eq 'msi') {
        $log = Join-Path $Results 'install-msi.log'
        $result = Invoke-AlphaGSMQAProcess -FilePath "$env:SystemRoot\System32\msiexec.exe" -ArgumentList @('/i', ('"' + $Path + '"'), '/qn', '/norestart', '/l*v', ('"' + $log + '"')) -TimeoutSeconds 900
        if ($result.TimedOut -or $result.ExitCode -notin @(0, 3010)) {
            Add-AlphaGSMQAStep 'install' 'failed' ("msiexec exit $($result.ExitCode); timed out $($result.TimedOut); see install-msi.log")
            return $false
        }
    } elseif ($Kind -eq 'nsis') {
        $result = Invoke-AlphaGSMQAProcess -FilePath $Path -ArgumentList @('/S') -TimeoutSeconds 900
        if ($result.TimedOut -or $result.ExitCode -ne 0) {
            Add-AlphaGSMQAStep 'install' 'failed' ("setup exit $($result.ExitCode); timed out $($result.TimedOut)")
            return $false
        }
    } elseif ($Kind -eq 'core') {
        New-Item -ItemType Directory -Force -Path 'C:\AlphaGSM' | Out-Null
        Copy-Item -LiteralPath $Path -Destination 'C:\AlphaGSM\alphagsm.exe' -Force
    }
    Add-AlphaGSMQAStep 'install' 'passed' $Kind
    return $true
}

function Test-AlphaGSMQADesktop {
    param([string]$Results, [int]$StartupSeconds)
    $exe = Find-AlphaGSMQADesktop
    if (-not $exe) {
        Add-AlphaGSMQAStep 'desktop-start' 'failed' 'alphagsm-desktop.exe was not found after installing'
        return
    }
    $process = Start-Process -FilePath $exe -PassThru
    Start-Sleep -Seconds $StartupSeconds
    $process.Refresh()
    $alive = -not $process.HasExited
    $shot = Save-AlphaGSMQAScreenshot -Path (Join-Path $Results 'desktop-started.png')
    if ($alive) {
        Add-AlphaGSMQAStep 'desktop-start' 'passed' ("$exe still running after $StartupSeconds s; screenshot saved $shot")
    } else {
        Add-AlphaGSMQAStep 'desktop-start' 'failed' ("$exe exited with code $($process.ExitCode) within $StartupSeconds s; screenshot saved $shot")
    }
    foreach ($base in @($env:APPDATA, $env:LOCALAPPDATA)) {
        $logs = Join-Path $base 'net.sector-alpha.alphagsm.desktop\logs'
        if (Test-Path -LiteralPath $logs) {
            Get-ChildItem -LiteralPath $logs -File -ErrorAction SilentlyContinue | Where-Object { $_.Length -le 5MB } |
                Copy-Item -Destination $Results -ErrorAction SilentlyContinue
        }
    }
    return $process
}

function Test-AlphaGSMQACore {
    param([string]$Results)
    $checks = @(@('core-version', @('--version')), @('core-qa-capabilities', @('qa', 'capabilities')))
    foreach ($check in $checks) {
        $prefix = Join-Path $Results $check[0]
        $result = Invoke-AlphaGSMQAProcess -FilePath 'C:\AlphaGSM\alphagsm.exe' -ArgumentList $check[1] -TimeoutSeconds 120 -OutputPrefix $prefix
        $output = Get-AlphaGSMQAText -Path ($prefix + '.stdout.txt')
        if (-not $result.TimedOut -and $result.ExitCode -eq 0) {
            Add-AlphaGSMQAStep $check[0] 'passed' $output
        } else {
            $errors = Get-AlphaGSMQAText -Path ($prefix + '.stderr.txt')
            Add-AlphaGSMQAStep $check[0] 'failed' ("exit $($result.ExitCode); timed out $($result.TimedOut); $output $errors")
        }
    }
}

function Write-AlphaGSMQASummary {
    param([string]$Results)
    $failed = @($script:AlphaGSMQASteps | Where-Object { $_.status -eq 'failed' })
    $overall = 'passed'
    if ($failed.Count -gt 0) { $overall = 'failed' }
    $summary = [ordered]@{ schemaVersion = 1; status = $overall; finishedAt = (Get-Date).ToUniversalTime().ToString('o'); steps = @($script:AlphaGSMQASteps) }
    $encoding = New-Object System.Text.UTF8Encoding -ArgumentList $false
    [IO.File]::WriteAllText((Join-Path $Results 'summary.json'), (($summary | ConvertTo-Json -Depth 4) + "`n"), $encoding)
    $lines = @("AlphaGSM Windows Sandbox QA: $overall", '')
    foreach ($step in $script:AlphaGSMQASteps) { $lines += ('{0,-8} {1}: {2}' -f $step.status, $step.step, $step.detail) }
    [IO.File]::WriteAllText((Join-Path $Results 'summary.txt'), (($lines -join "`r`n") + "`r`n"), $encoding)
    return $overall
}

function Invoke-AlphaGSMQAGuest {
    param([string]$QARoot = 'C:\QA', [switch]$NonInteractive, [int]$StartupSeconds = 20)
    $script:AlphaGSMQASteps.Clear()
    $results = Join-Path $QARoot ('results\run-' + (Get-Date).ToUniversalTime().ToString('yyyyMMdd-HHmmss'))
    New-Item -ItemType Directory -Force -Path $results | Out-Null
    $transcript = $false
    try { Start-Transcript -LiteralPath (Join-Path $results 'transcript.txt') | Out-Null; $transcript = $true } catch { $transcript = $false }
    try {
        $run = Read-AlphaGSMQARun -Path (Join-Path $QARoot 'kit\run.json')
        $os = Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue
        $osText = 'unknown'
        if ($os) { $osText = "$($os.Caption) $($os.Version)" }
        Add-AlphaGSMQAStep 'environment' 'info' ("$osText; PowerShell $($PSVersionTable.PSVersion); WebView2 $(Get-AlphaGSMQAWebView2Version); network requested $($run.network)")
        $installer = Join-Path $QARoot ('input\' + $run.installer)
        $actual = (Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actual -ne $run.sha256) {
            Add-AlphaGSMQAStep 'verify-installer' 'failed' ("SHA-256 $actual does not match the checked $($run.sha256); nothing was installed")
            return (Write-AlphaGSMQASummary -Results $results)
        }
        Add-AlphaGSMQAStep 'verify-installer' 'passed' $actual
        if ($run.signature -eq 'test-certificate') {
            $file = Join-Path $QARoot ('kit\' + $run.certificate)
            $certificate = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2 -ArgumentList $file
            if ($certificate.Thumbprint.ToLowerInvariant() -ne [string]$run.certificateThumbprint) {
                Add-AlphaGSMQAStep 'test-certificate' 'failed' 'the certificate file does not match the checked thumbprint'
                return (Write-AlphaGSMQASummary -Results $results)
            }
            foreach ($store in @('Cert:\LocalMachine\Root', 'Cert:\LocalMachine\TrustedPublisher')) {
                Import-Certificate -FilePath $file -CertStoreLocation $store | Out-Null
            }
            Add-AlphaGSMQAStep 'test-certificate' 'passed' ("trusted inside this sandbox only: $($certificate.Subject)")
        }
        if (-not (Test-AlphaGSMQASignature -Run $run -Path $installer)) {
            return (Write-AlphaGSMQASummary -Results $results)
        }
        $kind = Get-AlphaGSMQAInstallerKind -Name $run.installer
        if ($kind -eq 'unknown') {
            Add-AlphaGSMQAStep 'install' 'failed' 'not a recognised AlphaGSM Desktop installer or core executable name'
            return (Write-AlphaGSMQASummary -Results $results)
        }
        if (-not (Install-AlphaGSMQABuild -Kind $kind -Path $installer -Results $results)) {
            return (Write-AlphaGSMQASummary -Results $results)
        }
        if ($kind -eq 'core') {
            Test-AlphaGSMQACore -Results $results
        } else {
            $process = Test-AlphaGSMQADesktop -Results $results -StartupSeconds $StartupSeconds
            if ($NonInteractive -and $process -and -not $process.HasExited) { Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue }
        }
        return (Write-AlphaGSMQASummary -Results $results)
    } catch {
        Add-AlphaGSMQAStep 'guest-script' 'failed' $_.Exception.Message
        return (Write-AlphaGSMQASummary -Results $results)
    } finally {
        if ($transcript) { Stop-Transcript | Out-Null }
        if (-not $NonInteractive) {
            Start-Process -FilePath "$env:SystemRoot\explorer.exe" -ArgumentList ('"' + $results + '"')
            Write-Host ''
            Write-Host "Results are in $results (on your PC: the results folder you prepared)."
            Write-Host 'Keep testing in this sandbox if you like. Close Windows Sandbox when you are done.'
        }
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    $status = Invoke-AlphaGSMQAGuest -QARoot $QARoot -NonInteractive:$NonInteractive -StartupSeconds $StartupSeconds
    if ($NonInteractive -and $status -ne 'passed') { exit 1 }
}
