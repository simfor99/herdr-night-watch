# Run from a normal 64-bit Windows PowerShell. Elevate only the fixed setup step.
[CmdletBinding(SupportsShouldProcess)]
param(
    [string]$TrayPath = "$env:USERPROFILE\Apps\HerdrNachtwaechter\Herdr-Nachtwaechter.exe",
    [switch]$Uninstall,
    [Parameter(DontShow)][switch]$Register,
    [Parameter(DontShow)][string]$OwnerSid,
    [Parameter(DontShow)][string]$SensorHash,
    [Parameter(DontShow)][string]$LauncherHash
)

$ErrorActionPreference = 'Stop'
if (-not [Environment]::Is64BitProcess) { throw 'Use 64-bit Windows PowerShell.' }
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$sid = $identity.User.Value
$admin = ([Security.Principal.WindowsPrincipal]$identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$name = 'Herdr Night Watch CPU'
$programs = [Environment]::GetFolderPath('ProgramFiles')
$directory = Join-Path $programs 'HerdrNightWatchCpu'
$sensorBinary = 'Herdr.CpuSensor.exe'
$launcherBinary = 'Herdr.CpuLauncher.exe'
$sensorTarget = Join-Path $directory $sensorBinary
$launcherTarget = Join-Path $directory $launcherBinary
$v1Description = 'Herdr Night Watch CPU temperature v1'
$v2Description = 'Herdr Night Watch CPU temperature v2'
$operation = if ($Uninstall) { 'Remove the CPU task and helpers only' } else { 'Install the on-demand CPU task and helpers' }

function Assert-ProtectedPath([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Unexpected link at $Path" }
    $acl = Get-Acl -LiteralPath $Path
    $trusted = @('S-1-5-18', 'S-1-5-32-544', 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464')
    $owner = $acl.GetOwner([Security.Principal.SecurityIdentifier])
    if (-not $owner -or $owner.Value -notin $trusted) {
        throw "Unexpected owner at $Path"
    }
    # Allowlist only read/execute rights (GENERIC_READ | GENERIC_EXECUTE | ReadAndExecute | Synchronize).
    [int64]$allowedRights = 0xA01200A9L
    foreach ($rule in $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
        if ($rule.AccessControlType -ne 'Allow') { continue }
        [int64]$rights = ([int]$rule.FileSystemRights) -band 0xFFFFFFFFL
        if (($rights -band (-bnot $allowedRights)) -ne 0 -and $rule.IdentityReference.Value -notin $trusted) {
            throw "Unexpected write access at $Path"
        }
    }
}

function Read-VerifiedPayload([string]$Path, [string]$ExpectedHash, [string]$Label, [long]$MaxBytes = 64MB) {
    if ($ExpectedHash -cnotmatch '^[0-9A-F]{64}\z') {
        throw "The exported $Label changed during setup."
    }
    $info = New-Object IO.FileInfo $Path
    if (-not $info.Exists -or ($info.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        $info.Length -le 0 -or $info.Length -gt $MaxBytes) {
        throw "The exported $Label changed during setup."
    }
    $bytes = [IO.File]::ReadAllBytes($Path)
    $sha256 = [Security.Cryptography.SHA256]::Create()
    try {
        $actual = [BitConverter]::ToString($sha256.ComputeHash($bytes)).Replace('-', '')
    } finally {
        $sha256.Dispose()
    }
    if ($actual -cne $ExpectedHash) {
        throw "The exported $Label changed during setup."
    }
    return ,$bytes
}

if (-not $Register) {
    if ($admin) { throw 'Start setup as the normal tray user. Only registration requires elevation.' }
    if (-not $Uninstall) {
        if (-not (Test-Path -LiteralPath $TrayPath -PathType Leaf)) { throw "Tray EXE not found at $TrayPath" }
        $runtime = Join-Path $programs 'dotnet\shared\Microsoft.NETCore.App'
        if (-not (Get-ChildItem -LiteralPath $runtime -Filter '10.0.*' -Directory -ErrorAction SilentlyContinue)) {
            throw 'Install the Microsoft .NET 10 x64 runtime first.'
        }
        if ((Get-Service -Name PawnIO -ErrorAction SilentlyContinue).Status -ne 'Running') {
            throw 'Run Install-PawnIO.ps1 first.'
        }
    }
    if (-not $PSCmdlet.ShouldProcess($directory, $operation)) { return }
    $stage = Join-Path ([IO.Path]::GetTempPath()) ('HerdrSensor-' + [guid]::NewGuid())
    $setup = Join-Path $stage 'Install-CpuSensor.ps1'
    $sensorSource = Join-Path $stage $sensorBinary
    $launcherSource = Join-Path $stage $launcherBinary
    $scriptLock = $null
    $sensorLock = $null
    $launcherLock = $null
    New-Item -ItemType Directory -Path $stage | Out-Null
    try {
        # Keep the local copies locked through UAC. The elevated process never launches a user EXE.
        $original = [IO.File]::ReadAllBytes($PSCommandPath)
        [IO.File]::WriteAllBytes($setup, $original)
        $scriptLock = [IO.File]::Open($setup, 'Open', 'Read', 'Read')
        if ([Convert]::ToBase64String([IO.File]::ReadAllBytes($setup)) -cne [Convert]::ToBase64String($original)) {
            throw 'Setup copy changed.'
        }
        $arguments = @('-NoProfile','-NonInteractive','-File',('"{0}"' -f $setup),'-Register','-OwnerSid',$sid)
        if ($Uninstall) {
            $arguments += '-Uninstall'
        } else {
            $export = Start-Process -FilePath $TrayPath -ArgumentList '--export-cpu-sensor', ('"{0}"' -f $stage) -PassThru
            $null = $export.Handle
            if (-not $export.WaitForExit(15000) -or $export.ExitCode -ne 0 -or
                -not [IO.File]::Exists($sensorSource) -or -not [IO.File]::Exists($launcherSource)) {
                throw 'Export failed. Use an x64 build with local-cpu enabled.'
            }
            $sensorLock = [IO.File]::Open($sensorSource, 'Open', 'Read', 'Read')
            $sensorDigest = (Get-FileHash -InputStream $sensorLock -Algorithm SHA256).Hash
            $launcherLock = [IO.File]::Open($launcherSource, 'Open', 'Read', 'Read')
            $launcherDigest = (Get-FileHash -InputStream $launcherLock -Algorithm SHA256).Hash
            $arguments += @('-SensorHash', $sensorDigest, '-LauncherHash', $launcherDigest)
        }
        $result = Start-Process -FilePath "$PSHOME\powershell.exe" -Verb RunAs -ArgumentList $arguments -PassThru -Wait
        if ($result.ExitCode -ne 0) { throw "CPU task setup failed (exit $($result.ExitCode))." }
        Write-Host "Completed: $operation."
    } finally {
        if ($launcherLock) { $launcherLock.Dispose() }
        if ($sensorLock) { $sensorLock.Dispose() }
        if ($scriptLock) { $scriptLock.Dispose() }
        Remove-Item -LiteralPath $stage -Recurse -Force
    }
    return
}

if (-not $admin -or $OwnerSid -ne $sid) { throw 'Elevation must use the same Windows account.' }
if (-not $PSCmdlet.ShouldProcess($directory, $operation)) { return }
$service = New-Object -ComObject 'Schedule.Service'
$service.Connect()
$root = $service.GetFolder('\')
$existing = $null
try { $existing = $root.GetTask($name) } catch {
    if ($_.Exception.HResult -ne -2147024894) { throw }
}
$isV1 = $false
if ($existing) {
    $old = $existing.Definition
    # The scheduler can return the local account name without its computer
    # prefix even if the task was registered with a SID. Compare identities.
    $oldSid = $old.Principal.UserId
    if ($oldSid -ne $sid) {
        $oldSid = ([Security.Principal.NTAccount]$oldSid).Translate([Security.Principal.SecurityIdentifier]).Value
    }
    if ($old.Actions.Count -ne 1 -or $oldSid -ne $sid -or $old.Triggers.Count -ne 0) {
        throw 'Refusing to replace an unrelated task.'
    }
    $oldAction = $old.Actions.Item(1)
    $isV1 = $old.RegistrationInfo.Description -ceq $v1Description -and $oldAction.Path -eq $sensorTarget
    $isV2 = $old.RegistrationInfo.Description -ceq $v2Description -and $oldAction.Path -eq $launcherTarget
    if (-not ($isV1 -or $isV2) -or $oldAction.Arguments -cne '--serve' -or
        $oldAction.WorkingDirectory -ne $directory) {
        throw 'Refusing to replace an unrelated task.'
    }
}
if (Test-Path -LiteralPath $directory) {
    Assert-ProtectedPath $directory
    if (-not $existing -and (Get-ChildItem -LiteralPath $directory -Force)) { throw 'Unmanaged directory.' }
    if ($isV1 -and (Test-Path -LiteralPath $launcherTarget)) { throw 'Unmanaged launcher.' }
    foreach ($protected in @($sensorTarget, $launcherTarget)) {
        if (Test-Path -LiteralPath $protected) { Assert-ProtectedPath $protected }
    }
}
# TASK_STATE_QUEUED = 2, READY = 3, RUNNING = 4 (taskschd.h)
if ($existing -and ($existing.State -in @(2,4) -or $existing.GetInstances(0).Count -ne 0)) { throw 'Close the live window and wait 12 seconds before updating.' }
if ($Uninstall) {
    if ($existing) {
        $root.DeleteTask($name, 0)
        foreach ($installed in @($launcherTarget, $sensorTarget)) {
            if ([IO.File]::Exists($installed)) { [IO.File]::Delete($installed) }
        }
        if ([IO.Directory]::Exists($directory)) { [IO.Directory]::Delete($directory, $false) }
    }
    return
}

[byte[]]$sensorBytes = Read-VerifiedPayload (Join-Path $PSScriptRoot $sensorBinary) $SensorHash 'sensor'
[byte[]]$launcherBytes = Read-VerifiedPayload (Join-Path $PSScriptRoot $launcherBinary) $LauncherHash 'launcher'

$task = $service.NewTask(0)
$task.RegistrationInfo.Description = $v2Description
$task.Principal.UserId = $sid
$task.Principal.LogonType = 3 # Interactive token, no saved password
$task.Principal.RunLevel = 1 # Highest
$task.Settings.AllowDemandStart = $true
if ($existing) { $task.Settings.Enabled = $existing.Enabled }
$task.Settings.ExecutionTimeLimit = 'PT0S'
$task.Settings.DisallowStartIfOnBatteries = $false
$task.Settings.StopIfGoingOnBatteries = $false
$task.Settings.MultipleInstances = 2 # IgnoreNew
$action = $task.Actions.Create(0)
$action.Path = $launcherTarget
$action.Arguments = '--serve'
$action.WorkingDirectory = $directory
# SYSTEM and administrators manage the task. This user can read and run it.
$security = "O:BAD:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;GRGX;;;$sid)"
$created = -not [IO.Directory]::Exists($directory)
$files = @(
    @{ Target = $sensorTarget; Bytes = $sensorBytes; Staged = (Join-Path $directory ([guid]::NewGuid().ToString())); Backup = $null; Published = $false },
    @{ Target = $launcherTarget; Bytes = $launcherBytes; Staged = (Join-Path $directory ([guid]::NewGuid().ToString())); Backup = $null; Published = $false }
)
try {
    $acl = New-Object Security.AccessControl.DirectorySecurity
    $acl.SetSecurityDescriptorSddlForm('O:BAD:P(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)(A;OICI;GRGX;;;BU)')
    if ($created) {
        $null = [IO.Directory]::CreateDirectory($directory, $acl)
    } else {
        Set-Acl -LiteralPath $directory -AclObject $acl
    }
    Assert-ProtectedPath $directory
    foreach ($file in $files) {
        [IO.File]::WriteAllBytes($file.Staged, $file.Bytes)
        $fileAcl = Get-Acl -LiteralPath $file.Staged
        $fileAcl.SetOwner([Security.Principal.SecurityIdentifier]'S-1-5-32-544')
        Set-Acl -LiteralPath $file.Staged -AclObject $fileAcl
        Assert-ProtectedPath $file.Staged
    }
    foreach ($file in $files) {
        if ([IO.File]::Exists($file.Target)) {
            $file.Backup = Join-Path $directory ([guid]::NewGuid().ToString())
            [IO.File]::Replace($file.Staged, $file.Target, $file.Backup)
        } else {
            [IO.File]::Move($file.Staged, $file.Target)
        }
        $file.Published = $true
        Assert-ProtectedPath $file.Target
    }
    # CREATE or UPDATE (never overwrite an unrelated task), DONT_ADD_PRINCIPAL_ACE.
    $flags = if ($existing) { 0x14 } else { 0x12 }
    $null = $root.RegisterTaskDefinition($name, $task, $flags, $sid, $null, 3, $security)
} catch {
    foreach ($file in @($files[1], $files[0])) {
        if ($file.Published) {
            if ($file.Backup) { [IO.File]::Replace($file.Backup, $file.Target, $null) }
            else { [IO.File]::Delete($file.Target) }
        }
        if ([IO.File]::Exists($file.Staged)) { [IO.File]::Delete($file.Staged) }
    }
    if ($created -and [IO.Directory]::Exists($directory)) { [IO.Directory]::Delete($directory, $false) }
    throw
}
foreach ($file in $files) {
    if ($file.Backup) { [IO.File]::Delete($file.Backup) }
}
