# Exercise the installed task as the normal tray user. Close the live window first.
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
if (([Security.Principal.WindowsPrincipal]$identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Test the task as the normal tray user.'
}
$scheduler = New-Object -ComObject 'Schedule.Service'
$scheduler.Connect()
$task = $scheduler.GetFolder('\').GetTask('Herdr Night Watch CPU')
$dir = Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'HerdrNightWatchCpu'
$action = $task.Definition.Actions.Item(1)
if ($task.Definition.Actions.Count -ne 1 -or $action.Path -ne (Join-Path $dir 'Herdr.CpuLauncher.exe') -or
    $action.Arguments -cne '--serve' -or $action.WorkingDirectory -ne $dir) {
    throw 'Install the current CPU launcher and task before testing.'
}
if (-not $task.Enabled -or $task.State -ne 3) { throw 'Close the live window and wait for the CPU task to be ready.' }
$channel = [IO.MemoryMappedFiles.MemoryMappedFile]::CreateNew('Local\Herdr.NightWatch.Cpu.v1', 8)
try {
    $view = $channel.CreateViewAccessor(0, 8, 'Read')
    try {
        & "$env:SystemRoot\System32\schtasks.exe" /Run /TN '\Herdr Night Watch CPU' | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Task could not be started.' }
        $watch = [Diagnostics.Stopwatch]::StartNew()
        $previous = 0
        $samples = 0
        while ($watch.Elapsed.TotalSeconds -lt 30 -and $samples -lt 2) {
            Start-Sleep -Milliseconds 250
            $word = $view.ReadInt64(0)
            $stamp = $word -shr 8
            if ($stamp -le $previous) { continue }
            $temp = $word -band 255
            if ($temp -lt 1 -or $temp -gt 150) { throw 'Missing or invalid CPU reading.' }
            # Windows PowerShell exposes only the low 32 bits of the tick counter.
            $age = ([long][Environment]::TickCount - $stamp) -band 4294967295L
            if ($age -ge 30000) { throw 'Stale sensor timestamp.' }
            $samples++
            Write-Host "Reading $samples = $temp C, age $age ms"
            $previous = $stamp
        }
        if ($samples -lt 2) { throw "No fresh readings, last task result $($task.LastTaskResult)." }
    } finally { $view.Dispose() }
} finally { $channel.Dispose() }
$watch.Restart()
while ($task.State -ne 3 -and $watch.Elapsed.TotalSeconds -lt 15) {
    Start-Sleep -Milliseconds 250
}
if ($task.State -ne 3 -or $task.LastTaskResult -ne 0) {
    throw "Task did not exit cleanly. Last result $($task.LastTaskResult)."
}
Write-Host "PASS: CPU sensor stopped after $([math]::Round($watch.Elapsed.TotalSeconds,1)) seconds."
