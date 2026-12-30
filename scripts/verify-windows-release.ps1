param(
    [Parameter(Mandatory=$true)][string]$ArtifactPath,
    [Parameter(Mandatory=$true)][string]$ExpectedPublisher,
    [Parameter(Mandatory=$true)][string]$ExpectedVersion,
    [Parameter(Mandatory=$true)][ValidateSet('x86_64','aarch64')][string]$ExpectedArchitecture
)
$ErrorActionPreference = 'Stop'
$artifact = Get-Item -LiteralPath $ArtifactPath
if ($artifact.PSIsContainer -or ($artifact.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'A regular release executable is required'
}
if ($artifact.VersionInfo.ProductName -cne 'AlphaGSM' -or
    $artifact.VersionInfo.ProductVersion -cne $ExpectedVersion) {
    throw 'The executable product or version does not match the reviewed release'
}
# Use Microsoft's maintained PE parser rather than decoding headers ourselves.
Add-Type -AssemblyName System.Reflection.Metadata
$stream = [IO.File]::OpenRead($artifact.FullName)
$reader = $null
try {
    $reader = [System.Reflection.PortableExecutable.PEReader]::new($stream)
    $machine = $reader.PEHeaders.CoffHeader.Machine
    $expectedMachine = if ($ExpectedArchitecture -eq 'aarch64') {
        [System.Reflection.PortableExecutable.Machine]::Arm64
    } else {
        [System.Reflection.PortableExecutable.Machine]::Amd64
    }
    if ($machine -ne $expectedMachine) { throw 'Executable architecture does not match the release' }
} finally {
    if ($null -ne $reader) { $reader.Dispose() }
    $stream.Dispose()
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
