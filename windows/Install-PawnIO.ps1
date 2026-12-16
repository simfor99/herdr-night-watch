# Optional standalone step. Only the official installer may request elevation.
[CmdletBinding(SupportsShouldProcess)]
param(
    [string]$InstallerPath
)

$ErrorActionPreference = 'Stop'
if (-not [Environment]::Is64BitProcess) {
    throw 'Run this step in 64-bit Windows PowerShell.'
}

# Match the 64-bit installation record read by LibreHardwareMonitorLib.
$key = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\PawnIO'
function Get-PawnIOVersion {
    if (Test-Path -LiteralPath $key) {
        return [version](Get-ItemPropertyValue -LiteralPath $key -Name DisplayVersion)
    }
}

# Pinned against both the upstream release and Microsoft's WinGet manifest.
$version = [version]'2.2.0'
$url = "https://github.com/namazso/PawnIO.Setup/releases/download/$version/PawnIO_setup.exe"
$sha256 = '1F519A22E47187F70A1379A48CA604981C4FCF694F4E65B734AAA74A9FBA3032'
$installed = Get-PawnIOVersion
if ($installed) {
    if ($installed -lt $version) {
        throw "PawnIO $installed already installed. Review the upgrade to $version separately."
    }
    if ((Get-Service -Name PawnIO).Status -ne 'Running') {
        throw "PawnIO $installed installed but not running. Check for a pending restart."
    }
    Write-Host "PawnIO $installed is already running."
    return
}

if (-not $PSCmdlet.ShouldProcess('Windows', "Install signed PawnIO $version driver")) {
    return
}

$directory = Join-Path ([IO.Path]::GetTempPath()) ('Herdr-PawnIO-' + [guid]::NewGuid())
$setup = Join-Path $directory 'PawnIO_setup.exe'
New-Item -ItemType Directory -Path $directory | Out-Null
try {
    if ($InstallerPath) {
        Copy-Item -LiteralPath $InstallerPath -Destination $setup
    } else {
        $ProgressPreference = 'SilentlyContinue'
        Invoke-WebRequest -UseBasicParsing -Uri $url -TimeoutSec 180 -OutFile $setup
    }

    # Hold a read-only share from verification until the installer has exited.
    $lock = [IO.File]::Open($setup, 'Open', 'Read', 'Read')
    try {
        if ((Get-FileHash -InputStream $lock -Algorithm SHA256).Hash -ne $sha256) {
            throw 'Unexpected PawnIO installer SHA-256. Nothing was run.'
        }
        if ((Get-AuthenticodeSignature -LiteralPath $setup).Status -ne 'Valid') {
            throw 'PawnIO installer has no valid Authenticode signature. Nothing was run.'
        }
        $process = Start-Process -FilePath $setup -WorkingDirectory $directory -Verb RunAs `
            -ArgumentList '-install', '-silent' -Wait -PassThru
    } finally {
        $lock.Dispose()
    }

    if ($process.ExitCode -eq 3010) {
        Write-Warning 'PawnIO requires a restart. No restart was initiated.'
        return
    }
    if ($process.ExitCode -ne 0) {
        throw "PawnIO installation failed with exit code $($process.ExitCode)."
    }
    if ((Get-PawnIOVersion) -lt $version -or (Get-Service -Name PawnIO).Status -ne 'Running') {
        throw 'PawnIO setup finished but the installed driver could not be verified.'
    }
    Write-Host "PawnIO $version installed and running."
} finally {
    Remove-Item -LiteralPath $directory -Recurse -Force -ErrorAction SilentlyContinue
}
