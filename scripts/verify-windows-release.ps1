param(
    [Parameter(Mandatory=$true)][string]$ArtifactPath,
    [Parameter(Mandatory=$true)][string]$ExpectedPublisher
)
$ErrorActionPreference = 'Stop'
$artifact = Get-Item -LiteralPath $ArtifactPath
if ($artifact.PSIsContainer -or ($artifact.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'A regular release executable is required'
}
$kits = Join-Path ${env:ProgramFiles(x86)} 'Windows Kits\10\bin'
$tools = @(Get-ChildItem -Path "$kits\*\x64\signtool.exe" | Sort-Object FullName)
if ($tools.Count -eq 0) { throw 'Windows SDK SignTool is required' }
$tool = $tools[-1].FullName
& $tool verify /pa /all /tw /v $artifact.FullName | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Windows release signature verification failed' }
$signature = Get-AuthenticodeSignature -LiteralPath $artifact.FullName
if ($signature.Status -ne 'Valid' -or -not $signature.TimeStamperCertificate) {
    throw 'A trusted timestamped release signature is required'
}
if ($signature.SignerCertificate.Subject -cne $ExpectedPublisher) {
    throw 'The release publisher does not match the reviewed provider identity'
}
