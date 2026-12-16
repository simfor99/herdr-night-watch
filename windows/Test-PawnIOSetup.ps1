# Exercise the installer without downloading software, elevating or changing Windows.
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
Import-Module Microsoft.PowerShell.Utility, Microsoft.PowerShell.Security, Microsoft.PowerShell.Management
$setupScript = Join-Path $PSScriptRoot 'Install-PawnIO.ps1'
$fixture = [IO.Path]::GetTempFileName()
$state = @{ starts = 0 }

function Test-Path {
    param($LiteralPath)
    if ($LiteralPath -ne 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\PawnIO') {
        throw 'Unexpected installation key.'
    }
    return $state.registered
}
function Get-ItemPropertyValue { return $state.driverVersion }
function Get-Service { return @{ Status = $state.driverState } }
function Get-FileHash {
    if ($state.scenario -eq 'corrupt') { return @{ Hash = 'wrong' } }
    return @{ Hash = '1F519A22E47187F70A1379A48CA604981C4FCF694F4E65B734AAA74A9FBA3032' }
}
function Get-AuthenticodeSignature {
    if ($state.scenario -eq 'unsigned') { return @{ Status = 'NotSigned' } }
    return @{ Status = 'Valid' }
}
function Invoke-WebRequest { throw 'Unexpected download.' }
function Start-Process {
    param($FilePath, $WorkingDirectory, $Verb, $ArgumentList, [switch]$Wait, [switch]$PassThru)
    $state.starts++
    if ($Verb -ne 'RunAs' -or ($ArgumentList -join ' ') -ne '-install -silent' -or
        -not $PassThru -or -not $Wait -or $FilePath -ne (Join-Path $WorkingDirectory 'PawnIO_setup.exe')) {
        throw 'Unexpected installer command.'
    }
    $state.directory = $WorkingDirectory
    [IO.File]::WriteAllText((Join-Path $WorkingDirectory 'fixture.log'), 'test')
    if ($state.scenario -eq 'cancel') { throw 'User cancelled elevation.' }
    if ($state.scenario -eq 'restart') { return @{ ExitCode = 3010 } }
    if ($state.scenario -eq 'denied') { return @{ ExitCode = 1223 } }
    $state.registered = $state.scenario -ne 'missing'
    return @{ ExitCode = 0 }
}

function Test-SetupCase($CaseName, $ExpectedStarts, $ExpectedError) {
    $state.scenario = $CaseName
    $state.starts = 0
    $state.directory = $null
    $state.registered = $CaseName -in 'current', 'older', 'stopped'
    $state.driverVersion = if ($CaseName -eq 'older') { '2.1.0' } else { '2.2.0' }
    $state.driverState = if ($CaseName -eq 'stopped') { 'Stopped' } else { 'Running' }
    $failure = ''
    try {
        & $setupScript -InstallerPath $fixture -WhatIf:($CaseName -eq 'preview')
    } catch {
        $failure = $_.Exception.Message
    }
    if ($state.directory -and [IO.Directory]::Exists($state.directory)) {
        throw "$CaseName left temporary files behind."
    }
    if ($state.starts -ne $ExpectedStarts -or $failure -notmatch $ExpectedError) {
        throw "$CaseName failed with $($state.starts) installer calls and error '$failure'."
    }
    Write-Host "PASS $CaseName"
}

try {
    Test-SetupCase 'preview' 0 '^$'
    Test-SetupCase 'current' 0 '^$'
    Test-SetupCase 'older' 0 'Review the upgrade'
    Test-SetupCase 'stopped' 0 'not running'
    Test-SetupCase 'corrupt' 0 'SHA-256'
    Test-SetupCase 'unsigned' 0 'signature'
    Test-SetupCase 'cancel' 1 'cancelled elevation'
    Test-SetupCase 'denied' 1 '1223'
    Test-SetupCase 'missing' 1 'could not be verified'
    Test-SetupCase 'restart' 1 '^$'
    Test-SetupCase 'install' 1 '^$'
} finally {
    Remove-Item -LiteralPath $fixture -Force
}
