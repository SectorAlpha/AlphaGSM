param([Parameter(Mandatory=$true)][ValidateSet('x86_64','aarch64')][string]$Architecture)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted') {
    throw 'This certificate fixture is restricted to disposable GitHub-hosted runners'
}
$project = Join-Path $PSScriptRoot '../fixtures/native-release/NativeRelease.csproj'
$helper = Join-Path $PSScriptRoot '../../scripts/verify-windows-release.ps1'
$work = Join-Path $env:RUNNER_TEMP ('native-trust-' + [guid]::NewGuid().ToString('N'))
$rid = if ($Architecture -eq 'aarch64') { 'win-arm64' } else { 'win-x64' }
dotnet publish $project -c Release -r $rid --no-self-contained -o $work
if ($LASTEXITCODE -ne 0) { throw 'Unable to build the native verification fixture' }
$binary = Join-Path $work 'AlphaGSMFixture.exe'
$unsigned = Join-Path $work 'unsigned.exe'
Copy-Item -LiteralPath $binary -Destination $unsigned
$cert = New-SelfSignedCertificate -Type CodeSigningCert -Subject 'CN=AlphaGSM CI Test Only' `
    -KeyAlgorithm RSA -KeyLength 3072 -HashAlgorithm SHA256 -NotAfter (Get-Date).AddDays(1) `
    -CertStoreLocation 'Cert:\CurrentUser\My'
$public = Join-Path $work 'test-public.cer'
try {
    # Trust exists only inside this disposable runner; this is NOT a production
    # publisher certificate and no private key or signed fixture is uploaded.
    Export-Certificate -Cert $cert -FilePath $public | Out-Null
    # CurrentUser Root import can require an interactive trust confirmation.
    # Use the OS store API on this disposable machine, with public cert only.
    $publicCertificate = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new($public)
    foreach ($storeName in @('Root','TrustedPublisher')) {
        $store = [System.Security.Cryptography.X509Certificates.X509Store]::new($storeName,'LocalMachine')
        try {
            $store.Open([System.Security.Cryptography.X509Certificates.OpenFlags]::ReadWrite)
            $store.Add($publicCertificate)
        } finally { $store.Close() }
    }
    $kits = Join-Path ${env:ProgramFiles(x86)} 'Windows Kits\10\bin'
    $tool = (Get-ChildItem "$kits\*\x64\signtool.exe" | Sort-Object FullName | Select-Object -Last 1).FullName
    & $tool sign /sha1 $cert.Thumbprint /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 $binary | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Test fixture timestamp/sign operation failed' }
    & pwsh -NoProfile -NonInteractive -File $helper -ArtifactPath $binary `
        -ExpectedPublisher $cert.Subject -ExpectedVersion '0.1.0' -ExpectedArchitecture $Architecture
    if ($LASTEXITCODE -ne 0) { throw 'The timestamped test fixture did not pass native verification' }
    $cases = @(
        @{ Path=$binary; Publisher='CN=Different Publisher'; Version='0.1.0'; Arch=$Architecture },
        @{ Path=$binary; Publisher=$cert.Subject; Version='0.2.0'; Arch=$Architecture },
        @{ Path=$binary; Publisher=$cert.Subject; Version='0.1.0'; Arch=$(if ($Architecture -eq 'aarch64') {'x86_64'} else {'aarch64'}) },
        @{ Path=$unsigned; Publisher=$cert.Subject; Version='0.1.0'; Arch=$Architecture }
    )
    foreach ($case in $cases) {
        & pwsh -NoProfile -NonInteractive -File $helper -ArtifactPath $case.Path `
            -ExpectedPublisher $case.Publisher -ExpectedVersion $case.Version -ExpectedArchitecture $case.Arch *> $null
        if ($LASTEXITCODE -eq 0) { throw 'Native verifier accepted an invalid publisher/version/architecture/signature' }
    }
    Write-Output 'Native test-certificate identity, version, architecture and unsigned rejection checks passed.'
} finally {
    foreach ($store in @('Root','TrustedPublisher')) {
        $path = 'Cert:\LocalMachine\' + $store + '\' + $cert.Thumbprint
        if (Test-Path $path) { Remove-Item -LiteralPath $path -Force }
    }
    $privateCertificatePath = 'Cert:\CurrentUser\My\' + $cert.Thumbprint
    if (Test-Path $privateCertificatePath) { Remove-Item -LiteralPath $privateCertificatePath -DeleteKey -Force }
    Remove-Item -LiteralPath $work -Recurse -Force
}
# Clear the deliberately rejected child's status only after assertions/cleanup.
exit 0
