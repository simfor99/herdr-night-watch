# Measure only the persistent processes, excluding this script and transient children.
[CmdletBinding()]
param(
    [ValidateRange(90,3600)][int]$Seconds = 90,
    [switch]$Baseline,
    [switch]$CheckBudget
)
$ErrorActionPreference = 'Stop'
if ($Baseline -and $CheckBudget) { throw 'Budget checks require an active sensor.' }
$cores = [Environment]::ProcessorCount
$session = (Get-Process -Id $PID).SessionId
$channel = 'Local\Herdr.NightWatch.Cpu.v1'
$roles = @{}
foreach ($p in Get-CimInstance Win32_Process -Filter "Name='Herdr-Nachtwaechter.exe' AND SessionId=$session") {
    if (-not $p.CommandLine) { throw 'Cannot identify the running processes.' }
    $role = if ($p.CommandLine -match '--live-status') { 'live' } else { 'tray' }
    if ($roles.ContainsKey($role)) { throw 'Close extra Night Watch windows before measuring.' }
    $roles[$role] = [int]$p.ProcessId
}
if ($roles.Count -ne 2) { throw 'Start the tray and open the live window first.' }
$helpers = @(Get-Process -Name Herdr.CpuSensor -ErrorAction SilentlyContinue | Where-Object SessionId -eq $session)
$launchers = @(Get-Process -Name Herdr.CpuLauncher -ErrorAction SilentlyContinue | Where-Object SessionId -eq $session)
if ($Baseline) {
    if ($helpers.Count -or $launchers.Count) { throw 'Baseline must exclude the helper.' }
} else {
    if ($helpers.Count -ne 1) { throw 'Expected one active CPU helper.' }
    if ($launchers.Count -ne 1) { throw 'Expected one active CPU launcher.' }
    $roles.sensor = $helpers[0].Id
    $roles.launcher = $launchers[0].Id
}

function Read-SensorStamp {
    $map = [IO.MemoryMappedFiles.MemoryMappedFile]::OpenExisting($channel, 'Read')
    try {
        $view = $map.CreateViewAccessor(0, 8, 'Read')
        try { $word = $view.ReadInt64(0) } finally { $view.Dispose() }
    } finally { $map.Dispose() }
    $temp = $word -band 255
    if ($temp -lt 1 -or $temp -gt 150) { throw 'No CPU temperature.' }
    return ($word -shr 8)
}

function Read-CpuTimes {
    $times = @{}
    foreach ($role in $roles.Keys) {
        $p = Get-Process -Id $roles[$role]
        $ms = $p.TotalProcessorTime.TotalMilliseconds
        if ($null -eq $ms) { throw "Cannot measure CPU time for $role." }
        $times[$role] = $ms
    }
    return $times
}

$samples = @()
$previous = 0
$updates = 0
$watch = [Diagnostics.Stopwatch]::StartNew()
$start = Read-CpuTimes
while ($true) {
    if (-not $Baseline) {
        $stamp = Read-SensorStamp
        if ($stamp -lt $previous) { throw 'Sensor time went backwards.' }
        if ($stamp -gt $previous) {
            if ($previous) { $updates++ }
            $previous = $stamp
            $lastSeen = $watch.Elapsed.TotalSeconds
        }
        if ($watch.Elapsed.TotalSeconds - $lastSeen -ge 30) { throw 'Sensor stopped updating.' }
    }
    $rows = Get-CimInstance Win32_PerfFormattedData_PerfProc_Process -Filter "Name like 'Herdr%'"
    $sample = @{}
    foreach ($role in $roles.Keys) {
        $match = @($rows | Where-Object IDProcess -eq $roles[$role])
        if ($match.Count -ne 1 -or $match[0].WorkingSetPrivate -le 0) { throw "Missing $role memory sample." }
        $sample[$role] = $match[0].WorkingSetPrivate / 1MB
    }
    $samples += $sample
    $remaining = $Seconds - $watch.Elapsed.TotalSeconds
    if ($remaining -le 0) { break }
    Start-Sleep -Milliseconds ([math]::Ceiling(1000 * [math]::Min(5.0, $remaining)))
}
$end = Read-CpuTimes
$watch.Stop()
if (-not $Baseline -and $updates -lt [math]::Floor($Seconds / 12)) { throw 'Too few fresh CPU readings.' }
$details = foreach ($role in $roles.Keys) {
    $delta = $end[$role] - $start[$role]
    if ($delta -lt 0) { throw "$role restarted during the benchmark." }
    [pscustomobject]@{
        role = $role
        cpu_ms = $delta
        private_ws_mib = ($samples | ForEach-Object { $_[$role] } | Measure-Object -Average).Average
    }
}
$cpu = ($details | Measure-Object cpu_ms -Sum).Sum * 100 / ($watch.Elapsed.TotalMilliseconds * $cores)
$ram = ($details | Measure-Object private_ws_mib -Sum).Sum
$pass = $cpu -le 0.077 -and $ram -le 26.1
[pscustomobject]@{
    duration_s = $watch.Elapsed.TotalSeconds
    logical_processors = $cores
    samples = $samples.Count
    sensor_updates = $updates
    processes = @($details)
    cpu_percent = $cpu
    private_ws_mib = $ram
    within_budget = $pass
} | ConvertTo-Json -Depth 4
if ($CheckBudget -and -not $pass) { exit 1 }
