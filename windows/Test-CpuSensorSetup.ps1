# Exercise the non-elevated installer path with mocked launches. Never touch the scheduler.
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$harness = @{}
$harness.setup = Join-Path $PSScriptRoot 'Install-CpuSensor.ps1'
$harness.calls = 0
$harness.scenario = 'success'
$harness.stage = $null
function Get-Service { return @{ Status = 'Running' } }
function Get-ChildItem { return @('10.0.0') }
function Start-Process {
    param($FilePath, $ArgumentList, [switch]$PassThru, $Verb, [switch]$Wait)
    $harness.calls++
    if (-not $Verb) {
        if ($ArgumentList[0] -ne '--export-cpu-sensor' -or $FilePath -ne $harness.setup) { throw 'Unexpected export.' }
        $harness.stage = $ArgumentList[1].Trim('"')
        if ($harness.scenario -ne 'missing') {
            [IO.File]::WriteAllText((Join-Path $harness.stage 'Herdr.CpuSensor.exe'), 'test')
        }
        if ($harness.scenario -ne 'missingLauncher') {
            [IO.File]::WriteAllText((Join-Path $harness.stage 'Herdr.CpuLauncher.exe'), 'launcher')
        }
        $export = [pscustomobject]@{ Handle = 1; ExitCode = 0 }
        $export | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value { return $true }
        return $export
    }
    if ($Verb -ne 'RunAs' -or -not $Wait -or $FilePath -ne "$PSHOME\powershell.exe" -or
        $ArgumentList -notcontains '-Register' -or $ArgumentList -notcontains '-OwnerSid') {
        throw 'Unexpected registration.'
    }
    $copy = $ArgumentList[3].Trim('"')
    $harness.stage = Split-Path $copy
    if ((Get-FileHash $copy).Hash -ne (Get-FileHash $harness.setup).Hash) { throw 'Setup copy mismatch.' }
    $files = @($copy)
    if ($harness.scenario -eq 'uninstall') {
        if ($ArgumentList -notcontains '-Uninstall' -or $ArgumentList -contains '-SensorHash' -or
            $ArgumentList -contains '-LauncherHash') {
            throw 'Unexpected uninstall arguments.'
        }
    } else {
        foreach ($kind in @('Sensor', 'Launcher')) {
            $file = Join-Path $harness.stage "Herdr.Cpu$kind.exe"
            $index = [Array]::IndexOf($ArgumentList, "-${kind}Hash")
            if ($index -lt 0 -or (Get-FileHash $file).Hash -ne $ArgumentList[$index+1]) {
                throw "Wrong hash for $kind."
            }
            $files += $file
        }
    }
    foreach ($file in $files) {
        try {
            [IO.File]::Open($file, 'Open', 'Write', 'None').Dispose()
            throw 'Setup file was not locked.'
        } catch [IO.IOException] { }
    }
    return @{ ExitCode = [int]($harness.scenario -eq 'denied') }
}
foreach ($case in @('dry','missing','missingLauncher','denied','success','uninstall')) {
    $harness.calls = 0
    $harness.scenario = $case
    $harness.stage = $null
    $failure = $null
    try {
        & $harness.setup -TrayPath $harness.setup -WhatIf:($case -eq 'dry') -Uninstall:($case -eq 'uninstall')
    } catch { $failure = $_.Exception.Message }
    $expectedCalls = @{ dry=0; missing=1; missingLauncher=1; denied=2; success=2; uninstall=1 }
    if ($failure -and -not (($case -in @('missing','missingLauncher') -and $failure -like 'Export failed*') -or
        ($case -eq 'denied' -and $failure -like 'CPU task setup failed*'))) { throw $failure }
    if (($case -in @('missing','missingLauncher','denied')) -ne [bool]$failure) { throw "Unexpected result for $case." }
    if ($harness.calls -ne $expectedCalls[$case]) { throw "Wrong launch count for $case." }
    if ($harness.stage -and [IO.Directory]::Exists($harness.stage)) { throw "Leftover staging directory for $case." }
}

function Test-SecurityHelpers {
    $tokens = $null
    $parseErrors = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseFile($harness.setup, [ref]$tokens, [ref]$parseErrors)
    if ($parseErrors -and $parseErrors.Count -gt 0) {
        throw "Parse errors in $($harness.setup)."
    }
    foreach ($fnAst in $ast.FindAll({ param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $false)) {
        if ($fnAst.Name -in @('Assert-ProtectedPath', 'Read-VerifiedPayload')) {
            Invoke-Expression $fnAst.Extent.Text
        }
    }

    $mockState = @{
        attributes = [IO.FileAttributes]::Directory
        acl = $null
    }
    function Get-Item {
        param($LiteralPath, [switch]$Force)
        return [pscustomobject]@{ Attributes = $mockState.attributes }
    }
    function Get-Acl {
        param($LiteralPath)
        return $mockState.acl
    }

    function New-SddlAcl([string]$Sddl) {
        $sec = New-Object Security.AccessControl.DirectorySecurity
        $sec.SetSecurityDescriptorSddlForm($Sddl)
        return $sec
    }

    function New-RawRuleAcl([int64]$Mask, [string]$Sid = 'S-1-5-32-545', [string]$Propagation = 'None') {
        $int32Mask = [BitConverter]::ToInt32([BitConverter]::GetBytes([uint32]$Mask), 0)
        $rights = [Enum]::ToObject([Security.AccessControl.FileSystemRights], $int32Mask)
        $rule = [pscustomobject]@{
            AccessControlType = 'Allow'
            PropagationFlags = [Security.AccessControl.PropagationFlags]$Propagation
            FileSystemRights = $rights
            IdentityReference = [Security.Principal.SecurityIdentifier]$Sid
        }
        $aclObj = [pscustomobject]@{ Rules = @($rule) }
        $aclObj | Add-Member -MemberType ScriptMethod -Name GetOwner -Value { param($type) return [Security.Principal.SecurityIdentifier]'S-1-5-32-544' }
        $aclObj | Add-Member -MemberType ScriptMethod -Name GetAccessRules -Value { param($incExp, $incInh, $targetType) return $this.Rules }
        return $aclObj
    }

    function Assert-ProtectedPathThrows([object]$Acl, [IO.FileAttributes]$Attributes = [IO.FileAttributes]::Directory, [string]$Label) {
        $mockState.attributes = $Attributes
        $mockState.acl = $Acl
        $threw = $false
        try {
            Assert-ProtectedPath 'C:\Program Files\HerdrNightWatchCpu'
        } catch {
            $threw = $true
        }
        if (-not $threw) { throw "Expected Assert-ProtectedPath to reject: $Label" }
    }

    # Valid protected SDDL and read/execute masks must pass.
    $mockState.attributes = [IO.FileAttributes]::Directory
    $mockState.acl = New-SddlAcl 'O:BAD:P(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)(A;OICI;GRGX;;;BU)'
    Assert-ProtectedPath 'C:\Program Files\HerdrNightWatchCpu'

    $mockState.acl = New-SddlAcl 'O:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464D:P(A;;FA;;;SY)(A;;0x1200A9;;;BU)'
    Assert-ProtectedPath 'C:\Program Files\HerdrNightWatchCpu'

    $mockState.acl = New-SddlAcl 'O:BAD:P(D;;FA;;;BU)(A;;GRGX;;;BU)'
    Assert-ProtectedPath 'C:\Program Files\HerdrNightWatchCpu'

    $mockState.acl = New-RawRuleAcl 0x80000000L
    Assert-ProtectedPath 'C:\Program Files\HerdrNightWatchCpu'

    $mockState.acl = New-RawRuleAcl 0x20000000L
    Assert-ProtectedPath 'C:\Program Files\HerdrNightWatchCpu'

    # Reparse points, untrusted owners, GENERIC_ALL, GENERIC_WRITE, write bits, and untrusted InheritOnly ACEs must fail.
    Assert-ProtectedPathThrows (New-SddlAcl 'O:BAD:P(A;OICI;FA;;;BA)') ([IO.FileAttributes]::Directory -bor [IO.FileAttributes]::ReparsePoint) 'reparse point'
    Assert-ProtectedPathThrows (New-SddlAcl 'O:BUD:P(A;OICI;FA;;;BA)') ([IO.FileAttributes]::Directory) 'untrusted owner'
    Assert-ProtectedPathThrows (New-SddlAcl 'O:BAD:P(A;;GA;;;BU)') ([IO.FileAttributes]::Directory) 'SDDL GENERIC_ALL'
    Assert-ProtectedPathThrows (New-SddlAcl 'O:BAD:P(A;;GW;;;BU)') ([IO.FileAttributes]::Directory) 'SDDL GENERIC_WRITE'
    Assert-ProtectedPathThrows (New-SddlAcl 'O:BAD:P(A;;FW;;;BU)') ([IO.FileAttributes]::Directory) 'SDDL FILE_WRITE'
    Assert-ProtectedPathThrows (New-SddlAcl 'O:BAD:P(A;;SD;;;BU)') ([IO.FileAttributes]::Directory) 'SDDL DELETE'
    Assert-ProtectedPathThrows (New-SddlAcl 'O:BAD:P(A;;WD;;;BU)') ([IO.FileAttributes]::Directory) 'SDDL WRITE_DAC'
    Assert-ProtectedPathThrows (New-SddlAcl 'O:BAD:P(A;;WO;;;BU)') ([IO.FileAttributes]::Directory) 'SDDL WRITE_OWNER'
    Assert-ProtectedPathThrows (New-SddlAcl 'O:BAD:P(A;OICI;FA;;;BA)(A;OICIIO;GA;;;BU)') ([IO.FileAttributes]::Directory) 'InheritOnly GENERIC_ALL for BU'
    Assert-ProtectedPathThrows (New-SddlAcl 'O:BAD:P(A;OICI;FA;;;BA)(A;OICIIO;GW;;;BU)') ([IO.FileAttributes]::Directory) 'InheritOnly GENERIC_WRITE for BU'
    Assert-ProtectedPathThrows (New-SddlAcl 'O:BAD:P(A;OICI;FA;;;BA)(A;OICIIO;GA;;;CO)') ([IO.FileAttributes]::Directory) 'InheritOnly GENERIC_ALL for CO'
    Assert-ProtectedPathThrows (New-RawRuleAcl 0x10000000L) ([IO.FileAttributes]::Directory) 'raw GENERIC_ALL'
    Assert-ProtectedPathThrows (New-RawRuleAcl 0x40000000L) ([IO.FileAttributes]::Directory) 'raw GENERIC_WRITE'
    Assert-ProtectedPathThrows (New-RawRuleAcl 0x10000000L 'S-1-5-32-545' 'InheritOnly') ([IO.FileAttributes]::Directory) 'raw InheritOnly GENERIC_ALL'

    # Read-VerifiedPayload checks: uppercase hex, no trailing newline, non-empty, size cap.
    $payloadFile = [IO.Path]::GetTempFileName()
    try {
        [byte[]]$expectedBytes = [Text.Encoding]::ASCII.GetBytes('sensor-payload')
        [IO.File]::WriteAllBytes($payloadFile, $expectedBytes)
        $validHash = (Get-FileHash -LiteralPath $payloadFile -Algorithm SHA256).Hash.ToUpperInvariant()
        $actualBytes = Read-VerifiedPayload $payloadFile $validHash 'sensor'
        if ([Convert]::ToBase64String($actualBytes) -cne [Convert]::ToBase64String($expectedBytes)) {
            throw 'Read-VerifiedPayload returned unexpected bytes.'
        }
        foreach ($badHash in @($validHash.ToLowerInvariant(), "$validHash`n", ('0' * 64))) {
            $threw = $false
            try { $null = Read-VerifiedPayload $payloadFile $badHash 'sensor' } catch { $threw = $true }
            if (-not $threw) { throw "Expected Read-VerifiedPayload to reject hash: $badHash" }
        }
        $threw = $false
        try { $null = Read-VerifiedPayload $payloadFile $validHash 'sensor' 4 } catch { $threw = $true }
        if (-not $threw) { throw 'Expected Read-VerifiedPayload to reject oversized payload.' }

        [IO.File]::WriteAllBytes($payloadFile, [byte[]]@())
        $emptyHash = (Get-FileHash -LiteralPath $payloadFile -Algorithm SHA256).Hash.ToUpperInvariant()
        $threw = $false
        try { $null = Read-VerifiedPayload $payloadFile $emptyHash 'sensor' } catch { $threw = $true }
        if (-not $threw) { throw 'Expected Read-VerifiedPayload to reject empty payload.' }
    } finally {
        if ([IO.File]::Exists($payloadFile)) { [IO.File]::Delete($payloadFile) }
    }
}

Test-SecurityHelpers
Write-Host '6 CPU setup scenarios and security helper regression tests passed without elevation.'
