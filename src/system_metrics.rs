//! Best-effort Windows system telemetry for the optional live-status footer.
//!
//! These values are informational only. They are deliberately kept outside the
//! Herdr watcher and never participate in the shutdown decision.

#[cfg(all(feature = "local-cpu", target_arch = "x86_64"))]
pub(crate) mod local_cpu;

use serde::Deserialize;
use std::collections::HashSet;
use std::io::{Read, Write};
use std::mem::zeroed;
use std::net::{IpAddr, SocketAddr, TcpStream};
use std::os::windows::process::CommandExt;
use std::process::{Child, Command, Stdio};
use std::ptr::null_mut;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, TryRecvError};
use std::sync::{Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const NVIDIA_REFRESH_INTERVAL: Duration = Duration::from_secs(10);
const NVIDIA_QUERY_TIMEOUT: Duration = Duration::from_secs(5);
const NVIDIA_MAX_OUTPUT_BYTES: usize = 64 * 1024;
// A single failed read (spawn failure or timeout under load) must not disable
// NVIDIA telemetry until app restart; retry on a slow cadence like the CPU
// temperature sampler so transient failures heal themselves.
const NVIDIA_RETRY_INTERVAL: Duration = Duration::from_secs(60);
const CPU_TEMPERATURE_REFRESH_INTERVAL: Duration = Duration::from_secs(10);
const CPU_TEMPERATURE_RETRY_INTERVAL: Duration = Duration::from_secs(30);
const CPU_TEMPERATURE_MAX_RETRY_INTERVAL: Duration = Duration::from_secs(5 * 60);
const CPU_TEMPERATURE_STALE_AFTER: Duration = Duration::from_secs(30);
const CPU_TEMPERATURE_PROCESS_TIMEOUT: Duration = Duration::from_secs(10);
const CPU_TEMPERATURE_HTTP_TIMEOUT: Duration = Duration::from_secs(2);
const CPU_TEMPERATURE_PROCESS_POLL_INTERVAL: Duration = Duration::from_millis(25);
const CPU_TEMPERATURE_HTTP_CONNECT_TIMEOUT: Duration = Duration::from_millis(250);
const CPU_TEMPERATURE_HTTP_CANCEL_POLL_INTERVAL: Duration = Duration::from_millis(50);
const CPU_TEMPERATURE_MAX_ENDPOINT_OUTPUT_BYTES: usize = 64 * 1024;
const CPU_TEMPERATURE_MAX_RESPONSE_BYTES: usize = 1024 * 1024;
const CPU_TEMPERATURE_MAX_RESPONSE_HEADERS_BYTES: usize = 16 * 1024;

fn cpu_temperature_refresh_interval(
    value_available: bool,
    retry_interval: &mut Duration,
) -> Duration {
    if value_available {
        *retry_interval = CPU_TEMPERATURE_RETRY_INTERVAL;
        CPU_TEMPERATURE_REFRESH_INTERVAL
    } else {
        let interval = *retry_interval;
        *retry_interval = interval
            .saturating_mul(2)
            .min(CPU_TEMPERATURE_MAX_RETRY_INTERVAL);
        interval
    }
}
const LHM_CPU_TEMPERATURE_ENDPOINT_QUERY: &str = r#"
$defaultPort = 8085
$endpoints = [System.Collections.Generic.List[object]]::new()
$endpointKeys = @{}
$localAddresses = @('127.0.0.1', '::1')
try {
    foreach ($networkInterface in [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()) {
        try {
            foreach ($unicastAddress in $networkInterface.GetIPProperties().UnicastAddresses) {
                $localAddresses += $unicastAddress.Address.ToString()
            }
        } catch { }
    }
} catch { }
$addEndpoint = {
    param([string]$Address, [int]$Port)
    $key = "${Address}|${Port}"
    if (-not $endpointKeys.ContainsKey($key)) {
        $endpointKeys[$key] = $true
        [void]$endpoints.Add([pscustomobject]@{ address = $Address; port = $Port })
    }
}
$processes = @(Get-Process -Name 'LibreHardwareMonitor' -ErrorAction SilentlyContinue)
if ($processes.Count -eq 0) { exit 1 }
try {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class HerdrNightWatchProcessImagePath {
    private const uint PROCESS_QUERY_LIMITED_INFORMATION = 0x1000;

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern IntPtr OpenProcess(uint desiredAccess, bool inheritHandle, uint processId);

    [DllImport("kernel32.dll", EntryPoint = "QueryFullProcessImageNameW", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern bool QueryFullProcessImageName(IntPtr process, uint flags, StringBuilder imageName, ref uint size);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool CloseHandle(IntPtr handle);

    public static string GetPath(uint processId) {
        IntPtr handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, processId);
        if (handle == IntPtr.Zero) return null;

        try {
            var imageName = new StringBuilder(32768);
            uint size = (uint)imageName.Capacity;
            return QueryFullProcessImageName(handle, 0, imageName, ref size) ? imageName.ToString() : null;
        } finally {
            CloseHandle(handle);
        }
    }
}
'@ -ErrorAction Stop
} catch { }

foreach ($process in $processes) {
    try {
        $processPath = [HerdrNightWatchProcessImagePath]::GetPath([uint32]$process.Id)
        if ([string]::IsNullOrWhiteSpace($processPath)) { continue }

        $configPath = [System.IO.Path]::ChangeExtension($processPath, '.config')
        if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) { continue }

        [xml]$config = [System.IO.File]::ReadAllText($configPath)
        $portSetting = $config.SelectSingleNode("/configuration/appSettings/add[@key='listenerPort']")
        $port = $defaultPort
        $configuredPort = 0
        if ($null -ne $portSetting -and [int]::TryParse($portSetting.GetAttribute('value'), [ref]$configuredPort) -and $configuredPort -gt 0 -and $configuredPort -le 65535) {
            $port = $configuredPort
        }

        $addresses = @('127.0.0.1')
        try {
            foreach ($localAddress in [System.Net.Dns]::GetHostAddresses('localhost')) {
                $addresses += $localAddress.ToString()
            }
        } catch { }
        $addressSetting = $config.SelectSingleNode("/configuration/appSettings/add[@key='listenerIp']")
        if ($null -ne $addressSetting) {
            $configuredAddress = $null
            $addressText = $addressSetting.GetAttribute('value')
            if ([System.Net.IPAddress]::TryParse($addressText, [ref]$configuredAddress) -and $configuredAddress.ToString() -notin @('0.0.0.0', '::')) {
                $addresses = @($configuredAddress.ToString()) + $addresses
            }
        }
        foreach ($address in $addresses) { & $addEndpoint $address $port }
    } catch { }
}
foreach ($address in @('127.0.0.1', '::1')) { & $addEndpoint $address $defaultPort }
[Console]::Out.Write((ConvertTo-Json -InputObject ([pscustomobject]@{
    endpoints = [object[]]$endpoints.ToArray()
    localAddresses = [string[]]$localAddresses
}) -Compress -Depth 3))
"#;

use windows_sys::Win32::Foundation::{BOOL, FILETIME};
use windows_sys::Win32::System::Performance::{
    PDH_CSTATUS_NEW_DATA, PDH_CSTATUS_VALID_DATA, PDH_FMT_COUNTERVALUE,
    PDH_FMT_COUNTERVALUE_ITEM_W, PDH_FMT_DOUBLE, PDH_MORE_DATA, PdhAddEnglishCounterW,
    PdhCloseQuery, PdhCollectQueryData, PdhGetFormattedCounterArrayW, PdhGetFormattedCounterValue,
    PdhOpenQueryW,
};
use windows_sys::Win32::System::SystemInformation::{GlobalMemoryStatusEx, MEMORYSTATUSEX};
use windows_sys::Win32::System::Threading::GetSystemTimes;

#[derive(Clone, Copy, Debug, Default)]
pub struct SystemMetrics {
    pub cpu_percent: Option<u8>,
    pub gpu_percent: Option<u8>,
    pub vram_percent: Option<u8>,
    pub ram_percent: Option<u8>,
    pub cpu_temperature_c: Option<u8>,
    pub gpu_temperature_c: Option<u8>,
    pub cpu_watts: Option<u16>,
    pub gpu_watts: Option<u16>,
    pub gpu_power_percent: Option<u8>,
}

pub struct CancellationToken {
    pub session_locked: Arc<AtomicBool>,
    cancelled: AtomicBool,
    wait_lock: Mutex<()>,
    wake: Condvar,
}

impl CancellationToken {
    pub fn new() -> Self {
        Self {
            session_locked: Arc::new(AtomicBool::new(false)),
            cancelled: AtomicBool::new(false),
            wait_lock: Mutex::new(()),
            wake: Condvar::new(),
        }
    }

    pub fn cancel(&self) {
        let guard = self.wait_lock.lock().ok();
        self.cancelled.store(true, Ordering::Release);
        self.wake.notify_all();
        drop(guard);
    }

    pub fn is_cancelled(&self) -> bool {
        self.cancelled.load(Ordering::Acquire)
    }

    pub fn wait_timeout(&self, timeout: Duration) -> bool {
        if self.is_cancelled() {
            return true;
        }
        let Ok(guard) = self.wait_lock.lock() else {
            return self.is_cancelled();
        };
        if self.is_cancelled() {
            return true;
        }
        let _ = self
            .wake
            .wait_timeout_while(guard, timeout, |_| !self.is_cancelled());
        self.is_cancelled()
    }
}

#[derive(Default)]
struct CpuSample {
    idle: u64,
    kernel: u64,
    user: u64,
}

type NvidiaReader = fn(&AtomicBool) -> Option<NvidiaTelemetry>;

pub struct Sampler {
    cancellation: Arc<CancellationToken>,
    cpu_previous: Option<CpuSample>,
    query: Option<PdhQuery>,
    nvidia_available: bool,
    nvidia_retry_at: Instant,
    nvidia_last_read: Option<Instant>,
    nvidia_cached: Option<NvidiaTelemetry>,
    nvidia_reader: NvidiaReader,
    cpu_temperature: CpuTemperatureSampler,
}

struct CpuTemperatureSampler {
    receiver: Option<Receiver<CpuTemperatureUpdate>>,
    cancelled: Option<Arc<CancellationToken>>,
    cached: Option<u8>,
    last_update: Option<Instant>,
}

#[derive(Clone, Copy)]
struct CpuTemperatureUpdate {
    value: Option<u8>,
    sampled_at: Instant,
}

impl CpuTemperatureSampler {
    fn new(cancellation: Arc<CancellationToken>) -> Self {
        let (sender, receiver) = mpsc::channel();
        let worker_cancellation = Arc::clone(&cancellation);
        let _ = thread::Builder::new()
            .name("herdr-cpu-temperature-sensor".to_owned())
            .spawn(move || {
                let mut retry_interval = CPU_TEMPERATURE_RETRY_INTERVAL;
                let mut fallback_due = Instant::now();
                #[cfg(all(feature = "local-cpu", target_arch = "x86_64"))]
                let mut sensor = local_cpu::Reader::default();
                while !worker_cancellation.is_cancelled() {
                    let cancelled = &worker_cancellation.cancelled;
                    let update = if worker_cancellation.session_locked.load(Ordering::Acquire) {
                        // Dropping the window's only mapping lets the task exit on its next tick.
                        #[cfg(all(feature = "local-cpu", target_arch = "x86_64"))]
                        {
                            sensor = local_cpu::Reader::default();
                        }
                        fallback_due = Instant::now();
                        None
                    } else {
                        #[cfg(all(feature = "local-cpu", target_arch = "x86_64"))]
                        let local = sensor.read(cancelled);
                        #[cfg(not(all(feature = "local-cpu", target_arch = "x86_64")))]
                        let local: Option<CpuTemperatureUpdate> = None;
                        cpu_temperature_with_fallback(
                            local.filter(|u| u.value.is_some()),
                            cancelled,
                            || {
                                if Instant::now() < fallback_due {
                                    return None;
                                }
                                let endpoints =
                                    discover_lhm_endpoints(cancelled).unwrap_or_default();
                                let sampled_at = Instant::now();
                                let value = read_cpu_temperature_from_lhm(&endpoints, cancelled)
                                    .ok()
                                    .flatten();
                                fallback_due = Instant::now()
                                    + cpu_temperature_refresh_interval(
                                        value.is_some(),
                                        &mut retry_interval,
                                    );
                                Some(CpuTemperatureUpdate { value, sampled_at })
                            },
                        )
                    };
                    if let Some(update) = update
                        && (worker_cancellation.is_cancelled() || sender.send(update).is_err())
                    {
                        break;
                    }
                    if worker_cancellation.wait_timeout(Duration::from_secs(2)) {
                        break;
                    }
                }
            });
        Self {
            receiver: Some(receiver),
            cancelled: Some(cancellation),
            cached: None,
            last_update: None,
        }
    }

    #[cfg(test)]
    fn from_receiver(receiver: Receiver<CpuTemperatureUpdate>) -> Self {
        Self {
            receiver: Some(receiver),
            cancelled: None,
            cached: None,
            last_update: None,
        }
    }

    fn sample(&mut self) -> Option<u8> {
        let receiver = self.receiver.as_ref()?;
        loop {
            match receiver.try_recv() {
                Ok(update) => {
                    self.cached = update.value;
                    self.last_update = Some(update.sampled_at);
                }
                Err(TryRecvError::Empty) => break,
                Err(TryRecvError::Disconnected) => {
                    self.cached = None;
                    self.last_update = None;
                    return None;
                }
            }
        }

        if self
            .last_update
            .is_some_and(|last_update| last_update.elapsed() >= CPU_TEMPERATURE_STALE_AFTER)
        {
            self.cached = None;
        }
        self.cached
    }
}

impl Drop for CpuTemperatureSampler {
    fn drop(&mut self) {
        if let Some(cancelled) = &self.cancelled {
            cancelled.cancel();
        }
        self.receiver.take();
    }
}

impl Sampler {
    pub fn new_with_cancellation(cancellation: Arc<CancellationToken>) -> Self {
        Self {
            cancellation: Arc::clone(&cancellation),
            cpu_previous: None,
            query: PdhQuery::new(),
            nvidia_available: true,
            nvidia_retry_at: Instant::now(),
            nvidia_last_read: None,
            nvidia_cached: None,
            nvidia_reader: read_nvidia_gpu_telemetry,
            cpu_temperature: CpuTemperatureSampler::new(cancellation),
        }
    }

    fn sample_nvidia(&mut self) -> Option<NvidiaTelemetry> {
        if self.cancellation.is_cancelled() {
            return None;
        }
        if !self.nvidia_available {
            // The retry interval has elapsed: give nvidia-smi another chance
            // instead of staying disabled until app restart.
            if Instant::now() < self.nvidia_retry_at {
                return self.nvidia_cached;
            }
            self.nvidia_available = true;
        }
        if self
            .nvidia_last_read
            .is_some_and(|last| last.elapsed() < NVIDIA_REFRESH_INTERVAL)
        {
            return self.nvidia_cached;
        }
        self.nvidia_last_read = Some(Instant::now());
        match (self.nvidia_reader)(&self.cancellation.cancelled) {
            Some(telemetry) => {
                self.nvidia_cached = Some(telemetry);
            }
            None => {
                self.nvidia_available = false;
                self.nvidia_retry_at = Instant::now() + NVIDIA_RETRY_INTERVAL;
                self.nvidia_cached = None;
            }
        }
        self.nvidia_cached
    }

    fn sample_cpu_temperature(&mut self) -> Option<u8> {
        self.cpu_temperature.sample()
    }

    pub fn sample(&mut self) -> SystemMetrics {
        if self.cancellation.is_cancelled() {
            return SystemMetrics::default();
        }
        let cpu_percent = sample_cpu(&mut self.cpu_previous);
        let ram_percent = sample_ram();
        let (gpu_percent, cpu_watts) = self
            .query
            .as_mut()
            .map(PdhQuery::sample)
            .unwrap_or_default();
        if self.cancellation.is_cancelled() {
            return SystemMetrics::default();
        }
        let nvidia = self.sample_nvidia();
        if self.cancellation.is_cancelled() {
            return SystemMetrics::default();
        }
        let cpu_temperature_c = self.sample_cpu_temperature();
        let gpu_watts = nvidia.as_ref().and_then(|telemetry| telemetry.power_watts);
        let gpu_power_percent = nvidia
            .as_ref()
            .and_then(|telemetry| telemetry.power_percent);
        SystemMetrics {
            cpu_percent,
            gpu_percent,
            vram_percent: nvidia.as_ref().and_then(|telemetry| telemetry.vram_percent),
            ram_percent,
            cpu_temperature_c,
            gpu_temperature_c: nvidia
                .as_ref()
                .and_then(|telemetry| telemetry.temperature_c),
            cpu_watts,
            gpu_watts,
            gpu_power_percent,
        }
    }
}

struct PdhQuery {
    handle: isize,
    gpu: Option<isize>,
    cpu_power: Option<isize>,
    items: Vec<PDH_FMT_COUNTERVALUE_ITEM_W>,
}

impl PdhQuery {
    fn new() -> Option<Self> {
        let mut handle = 0isize;
        let status = unsafe { PdhOpenQueryW(std::ptr::null(), 0, &mut handle) };
        if status != 0 {
            return None;
        }

        let query = Self {
            handle,
            items: Vec::new(),
            gpu: add_counter(handle, r"\GPU Engine(*)\Utilization Percentage"),
            cpu_power: add_counter(handle, r"\Energy Meter(RAPL_Package0_PKG)\Power"),
        };
        (query.gpu.is_some() || query.cpu_power.is_some()).then_some(query)
    }

    fn sample(&mut self) -> (Option<u8>, Option<u16>) {
        if unsafe { PdhCollectQueryData(self.handle) } != 0 {
            return (None, None);
        }

        let gpu_percent = self
            .gpu
            .and_then(|counter| read_max(counter, &mut self.items))
            .map(percentage);
        let cpu_watts = self.cpu_power.and_then(read_cpu_watts);
        (gpu_percent, cpu_watts)
    }
}

impl Drop for PdhQuery {
    fn drop(&mut self) {
        if self.handle != 0 {
            unsafe { PdhCloseQuery(self.handle) };
        }
    }
}

fn add_counter(query: isize, path: &str) -> Option<isize> {
    let path = wide(path);
    let mut counter = 0isize;
    let status = unsafe { PdhAddEnglishCounterW(query, path.as_ptr(), 0, &mut counter) };
    (status == 0).then_some(counter)
}

fn read_cpu_watts(counter: isize) -> Option<u16> {
    // Formatting flags from pdh.h, missing from windows-sys 0.59.
    const PDH_FMT_NOSCALE: u32 = 0x1000;
    const PDH_FMT_NOCAP100: u32 = 0x8000;
    let mut value: PDH_FMT_COUNTERVALUE = unsafe { zeroed() };
    let status = unsafe {
        PdhGetFormattedCounterValue(
            counter,
            PDH_FMT_DOUBLE | PDH_FMT_NOSCALE | PDH_FMT_NOCAP100,
            null_mut(),
            &mut value,
        )
    };
    cpu_watts_from_pdh(status, &value)
}

fn cpu_watts_from_pdh(status: u32, value: &PDH_FMT_COUNTERVALUE) -> Option<u16> {
    if status != 0 || !matches!(value.CStatus, PDH_CSTATUS_VALID_DATA | PDH_CSTATUS_NEW_DATA) {
        return None;
    }
    let milliwatts = unsafe { value.Anonymous.doubleValue };
    rounded_watts(milliwatts / 1_000.0)
}

fn read_max(counter: isize, items: &mut Vec<PDH_FMT_COUNTERVALUE_ITEM_W>) -> Option<f64> {
    let mut buffer_size = 0u32;
    let mut item_count = 0u32;
    let status = unsafe {
        PdhGetFormattedCounterArrayW(
            counter,
            PDH_FMT_DOUBLE,
            &mut buffer_size,
            &mut item_count,
            null_mut(),
        )
    };
    if status != PDH_MORE_DATA || buffer_size == 0 || item_count == 0 {
        return None;
    }

    let item_size = std::mem::size_of::<PDH_FMT_COUNTERVALUE_ITEM_W>();
    let item_capacity = (buffer_size as usize).div_ceil(item_size);
    items.resize_with(item_capacity, || unsafe { zeroed() });
    let mut actual_size = buffer_size;
    let mut actual_count = item_count;
    let status = unsafe {
        PdhGetFormattedCounterArrayW(
            counter,
            PDH_FMT_DOUBLE,
            &mut actual_size,
            &mut actual_count,
            items.as_mut_ptr(),
        )
    };
    if status != 0 {
        return None;
    }

    items
        .iter()
        .take(actual_count as usize)
        .filter_map(|item| {
            if item.FmtValue.CStatus != PDH_CSTATUS_VALID_DATA
                && item.FmtValue.CStatus != PDH_CSTATUS_NEW_DATA
            {
                return None;
            }
            Some(unsafe { item.FmtValue.Anonymous.doubleValue })
        })
        .filter(|value| value.is_finite())
        .map(|v| v.max(0.0))
        .max_by(f64::total_cmp)
}

fn sample_cpu(previous: &mut Option<CpuSample>) -> Option<u8> {
    let mut idle: FILETIME = unsafe { zeroed() };
    let mut kernel: FILETIME = unsafe { zeroed() };
    let mut user: FILETIME = unsafe { zeroed() };
    let success: BOOL = unsafe { GetSystemTimes(&mut idle, &mut kernel, &mut user) };
    if success == 0 {
        return None;
    }
    let current = CpuSample {
        idle: filetime_value(idle),
        kernel: filetime_value(kernel),
        user: filetime_value(user),
    };
    let result = previous.as_ref().and_then(|old| {
        let total_delta = current
            .kernel
            .saturating_sub(old.kernel)
            .saturating_add(current.user.saturating_sub(old.user));
        let idle_delta = current.idle.saturating_sub(old.idle);
        (total_delta > 0).then(|| {
            percentage((total_delta.saturating_sub(idle_delta) as f64 / total_delta as f64) * 100.0)
        })
    });
    *previous = Some(current);
    result
}

fn sample_ram() -> Option<u8> {
    let mut memory = MEMORYSTATUSEX {
        dwLength: std::mem::size_of::<MEMORYSTATUSEX>() as u32,
        ..unsafe { zeroed() }
    };
    let success = unsafe { GlobalMemoryStatusEx(&mut memory) };
    (success != 0).then_some(memory.dwMemoryLoad.min(100) as u8)
}

fn filetime_value(value: FILETIME) -> u64 {
    (u64::from(value.dwHighDateTime) << 32) | u64::from(value.dwLowDateTime)
}

fn percentage(value: f64) -> u8 {
    value.round().clamp(0.0, 100.0) as u8
}

fn rounded_watts(watts: f64) -> Option<u16> {
    let rounded = watts.round();
    (watts >= 0.0 && rounded <= f64::from(u16::MAX)).then_some(rounded as u16)
}

#[derive(Clone, Copy)]
struct NvidiaTelemetry {
    temperature_c: Option<u8>,
    power_watts: Option<u16>,
    power_percent: Option<u8>,
    vram_percent: Option<u8>,
}

fn read_nvidia_gpu_telemetry(cancelled: &AtomicBool) -> Option<NvidiaTelemetry> {
    let mut child = Command::new("nvidia-smi.exe")
        .creation_flags(CREATE_NO_WINDOW)
        .args([
            "--query-gpu=temperature.gpu,power.draw,power.limit,memory.used,memory.total",
            "--format=csv,noheader,nounits",
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let output = read_child_stdout_with_timeout(
        &mut child,
        NVIDIA_QUERY_TIMEOUT,
        NVIDIA_MAX_OUTPUT_BYTES,
        cancelled,
    )?;
    parse_nvidia_gpu_telemetry(&output)
}

fn parse_nvidia_gpu_telemetry(output: &[u8]) -> Option<NvidiaTelemetry> {
    let mut power_watts = 0.0;
    let mut power_found = false;
    let mut power_limit_watts = 0.0;
    let mut power_limits_complete = true;
    let mut temperature_c = None;
    let mut vram_used_mib = 0.0;
    let mut vram_total_mib = 0.0;
    let mut found = false;
    for line in String::from_utf8_lossy(output).lines() {
        let mut columns = line.split(',').map(str::trim);
        let temperature = columns.next().and_then(|value| value.parse::<f64>().ok());
        let power = columns
            .next()
            .and_then(|value| value.parse::<f64>().ok())
            .filter(|&value| rounded_watts(value).is_some());
        let power_limit = columns.next().and_then(|value| value.parse::<f64>().ok());
        let used = columns.next().and_then(|value| value.parse::<f64>().ok());
        let total = columns.next().and_then(|value| value.parse::<f64>().ok());
        if temperature.is_some()
            || power.is_some()
            || power_limit.is_some()
            || used.is_some()
            || total.is_some()
        {
            found = true;
        }
        if let Some(value) = temperature {
            let value = value.round().clamp(0.0, f64::from(u8::MAX)) as u8;
            temperature_c = Some(temperature_c.map_or(value, |current: u8| current.max(value)));
        }
        if let Some(value) = power {
            power_watts += value;
            power_found = true;
            if let Some(limit) = power_limit.filter(|&limit| limit.is_finite() && limit > 0.0) {
                power_limit_watts += limit;
            } else {
                power_limits_complete = false;
            }
        }
        if let Some(value) = used {
            vram_used_mib += value.max(0.0);
        }
        if let Some(value) = total {
            vram_total_mib += value.max(0.0);
        }
    }
    if !found {
        return None;
    }
    let vram_percent =
        (vram_total_mib > 0.0).then(|| percentage(vram_used_mib / vram_total_mib * 100.0));
    let rounded_power_watts = power_found.then(|| rounded_watts(power_watts)).flatten();
    let power_percent = (rounded_power_watts.is_some()
        && power_limits_complete
        && power_limit_watts.is_finite()
        && power_limit_watts > 0.0)
        .then(|| percentage(power_watts / power_limit_watts * 100.0));
    Some(NvidiaTelemetry {
        temperature_c,
        power_watts: rounded_power_watts,
        power_percent,
        vram_percent,
    })
}

fn cpu_temperature_with_fallback<T>(
    local: Option<T>,
    cancelled: &AtomicBool,
    fallback: impl FnOnce() -> Option<T>,
) -> Option<T> {
    if cancelled.load(Ordering::Acquire) {
        return None;
    }
    local.or_else(fallback)
}

// Do not start a PowerShell runtime just to learn that the optional server
// is absent. On snapshot errors retain the old discovery path.
fn lhm_running() -> Option<bool> {
    use windows_sys::Win32::Foundation::{
        CloseHandle, ERROR_NO_MORE_FILES, GetLastError, INVALID_HANDLE_VALUE,
    };
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, PROCESSENTRY32W, Process32FirstW, Process32NextW,
        TH32CS_SNAPPROCESS,
    };
    let snapshot = unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) };
    if snapshot == INVALID_HANDLE_VALUE {
        return None;
    }
    let mut entry: PROCESSENTRY32W = unsafe { zeroed() };
    entry.dwSize = std::mem::size_of_val(&entry) as u32;
    let mut more = unsafe { Process32FirstW(snapshot, &mut entry) };
    let found = loop {
        if more == 0 {
            break (unsafe { GetLastError() } == ERROR_NO_MORE_FILES).then_some(false);
        }
        let name = &entry.szExeFile;
        if name.iter().position(|c| *c == 0) == Some("LibreHardwareMonitor.exe".len())
            && String::from_utf16_lossy(&name[.."LibreHardwareMonitor.exe".len()])
                .eq_ignore_ascii_case("LibreHardwareMonitor.exe")
        {
            break Some(true);
        }
        more = unsafe { Process32NextW(snapshot, &mut entry) };
    };
    unsafe { CloseHandle(snapshot) };
    found
}

fn discover_lhm_endpoints(cancelled: &AtomicBool) -> Option<Vec<LhmEndpoint>> {
    if cancelled.load(Ordering::Acquire) || lhm_running() == Some(false) {
        return None;
    }
    let output = run_powershell_query_with_cancel(
        LHM_CPU_TEMPERATURE_ENDPOINT_QUERY,
        CPU_TEMPERATURE_PROCESS_TIMEOUT,
        cancelled,
    )?;
    if cancelled.load(Ordering::Acquire) {
        return None;
    }
    let discovery: LhmEndpointDiscovery = serde_json::from_slice(&output).ok()?;
    let local_addresses = discovery
        .local_addresses
        .into_iter()
        .filter_map(|address| address.parse::<IpAddr>().ok())
        .collect::<HashSet<_>>();
    Some(retain_local_lhm_endpoints(
        discovery.endpoints,
        &local_addresses,
    ))
}

#[derive(Deserialize)]
struct LhmEndpointDiscovery {
    endpoints: Vec<LhmEndpoint>,
    #[serde(rename = "localAddresses")]
    local_addresses: Vec<String>,
}

#[derive(Clone, Debug, Deserialize)]
struct LhmEndpoint {
    address: String,
    port: u16,
}

fn retain_local_lhm_endpoints(
    endpoints: Vec<LhmEndpoint>,
    local_addresses: &HashSet<IpAddr>,
) -> Vec<LhmEndpoint> {
    endpoints
        .into_iter()
        .filter(|endpoint| {
            endpoint
                .address
                .parse::<IpAddr>()
                .is_ok_and(|address| address.is_loopback() || local_addresses.contains(&address))
        })
        .collect()
}

#[cfg(test)]
fn run_powershell_query(script: &str, timeout: Duration) -> Option<Vec<u8>> {
    run_powershell_query_with_cancel(script, timeout, &AtomicBool::new(false))
}

fn run_powershell_query_with_cancel(
    script: &str,
    timeout: Duration,
    cancelled: &AtomicBool,
) -> Option<Vec<u8>> {
    if cancelled.load(Ordering::Acquire) {
        return None;
    }
    let mut child = Command::new("powershell.exe")
        .creation_flags(CREATE_NO_WINDOW)
        .args(["-NoProfile", "-NonInteractive", "-Command", script])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    read_child_stdout_with_timeout(
        &mut child,
        timeout,
        CPU_TEMPERATURE_MAX_ENDPOINT_OUTPUT_BYTES,
        cancelled,
    )
}

fn read_child_stdout_with_timeout(
    child: &mut Child,
    timeout: Duration,
    maximum_output_bytes: usize,
    cancelled: &AtomicBool,
) -> Option<Vec<u8>> {
    let Some(stdout) = child.stdout.take() else {
        stop_child(child);
        return None;
    };
    let (output_tx, output_rx) = mpsc::sync_channel(1);
    let stdout_reader = thread::spawn(move || {
        let mut output = Vec::new();
        let result = stdout
            .take(maximum_output_bytes.saturating_add(1) as u64)
            .read_to_end(&mut output);
        let _ = output_tx.send(result.map(|_| output));
    });
    let mut captured_output = None;
    let started = Instant::now();
    loop {
        if cancelled.load(Ordering::Acquire) {
            stop_child(child);
            let _ = stdout_reader.join();
            return None;
        }
        match output_rx.try_recv() {
            Ok(Ok(output)) if output.len() > maximum_output_bytes => {
                stop_child(child);
                let _ = stdout_reader.join();
                return None;
            }
            Ok(Ok(output)) => captured_output = Some(output),
            Ok(Err(_)) => {
                stop_child(child);
                let _ = stdout_reader.join();
                return None;
            }
            Err(TryRecvError::Disconnected) if captured_output.is_some() => {}
            Err(TryRecvError::Disconnected) => {
                stop_child(child);
                let _ = stdout_reader.join();
                return None;
            }
            Err(TryRecvError::Empty) => {}
        }
        if started.elapsed() >= timeout {
            stop_child(child);
            let _ = stdout_reader.join();
            return None;
        }
        match child.try_wait() {
            Ok(Some(status)) if status.success() => {
                stdout_reader.join().ok()?;
                let output = match captured_output {
                    Some(output) => output,
                    None => output_rx.try_recv().ok()?.ok()?,
                };
                return (output.len() <= maximum_output_bytes).then_some(output);
            }
            Ok(Some(_)) => {
                let _ = stdout_reader.join();
                return None;
            }
            Ok(None) => {
                let remaining = timeout.saturating_sub(started.elapsed());
                thread::sleep(CPU_TEMPERATURE_PROCESS_POLL_INTERVAL.min(remaining));
            }
            Err(_) => {
                stop_child(child);
                let _ = stdout_reader.join();
                return None;
            }
        }
    }
}

fn stop_child(child: &mut Child) {
    let _ = child.kill();
    let _ = child.wait();
}

fn read_cpu_temperature_from_lhm(
    endpoints: &[LhmEndpoint],
    cancelled: &AtomicBool,
) -> Result<Option<u8>, ()> {
    let mut endpoint_responded = false;
    for endpoint in endpoints {
        if cancelled.load(Ordering::Acquire) {
            return Err(());
        }
        let payload = match read_lhm_payload_with_cancel(endpoint, cancelled) {
            Ok(payload) => {
                endpoint_responded = true;
                payload
            }
            Err(_) => continue,
        };
        if let Some(value) = cpu_temperature_from_lhm_json(&payload) {
            return Ok(Some(value));
        }
    }
    if endpoint_responded {
        Ok(None)
    } else {
        Err(())
    }
}

#[cfg(test)]
fn read_lhm_payload(endpoint: &LhmEndpoint) -> Result<serde_json::Value, String> {
    read_lhm_payload_with_cancel(endpoint, &AtomicBool::new(false))
}

fn read_lhm_payload_with_cancel(
    endpoint: &LhmEndpoint,
    cancelled: &AtomicBool,
) -> Result<serde_json::Value, String> {
    if cancelled.load(Ordering::Acquire) {
        return Err("sensor request cancelled".to_owned());
    }
    let address = endpoint
        .address
        .parse::<IpAddr>()
        .map_err(|error| format!("invalid sensor address: {error}"))?;
    let socket_address = SocketAddr::new(address, endpoint.port);
    let deadline = Instant::now() + CPU_TEMPERATURE_HTTP_TIMEOUT;
    let connect_timeout = deadline
        .saturating_duration_since(Instant::now())
        .min(CPU_TEMPERATURE_HTTP_CONNECT_TIMEOUT);
    if connect_timeout.is_zero() {
        return Err("sensor connection deadline expired".to_owned());
    }
    let mut stream = TcpStream::connect_timeout(&socket_address, connect_timeout)
        .map_err(|error| format!("sensor connection failed: {error}"))?;
    if cancelled.load(Ordering::Acquire) {
        return Err("sensor request cancelled".to_owned());
    }
    let host = match address {
        IpAddr::V4(value) => value.to_string(),
        IpAddr::V6(value) => format!("[{value}]"),
    };
    let write_timeout = deadline
        .saturating_duration_since(Instant::now())
        .min(CPU_TEMPERATURE_HTTP_CANCEL_POLL_INTERVAL);
    if write_timeout.is_zero() {
        return Err("sensor request deadline expired".to_owned());
    }
    stream
        .set_write_timeout(Some(write_timeout))
        .map_err(|error| format!("sensor write timeout setup failed: {error}"))?;
    write!(
        stream,
        "GET /data.json HTTP/1.0\r\nHost: {host}:{}\r\nAccept: application/json\r\nConnection: close\r\n\r\n",
        endpoint.port
    )
    .map_err(|error| format!("sensor request write failed: {error}"))?;

    let mut response = Vec::new();
    let mut buffer = [0_u8; 4096];
    loop {
        if cancelled.load(Ordering::Acquire) {
            return Err("sensor request cancelled".to_owned());
        }
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err("sensor response deadline expired".to_owned());
        }
        stream
            .set_read_timeout(Some(
                remaining.min(CPU_TEMPERATURE_HTTP_CANCEL_POLL_INTERVAL),
            ))
            .map_err(|error| format!("sensor read timeout setup failed: {error}"))?;
        match stream.read(&mut buffer) {
            Ok(0) => break,
            Ok(bytes_read) => {
                if response.len().saturating_add(bytes_read) > CPU_TEMPERATURE_MAX_RESPONSE_BYTES {
                    return Err("sensor response exceeded size limit".to_owned());
                }
                response.extend_from_slice(&buffer[..bytes_read]);
                if let Some(headers) = parse_lhm_http_headers(&response)
                    .map_err(|_| "invalid sensor response headers".to_owned())?
                    && !headers.chunked
                    && headers.content_length.is_some_and(|length| {
                        response.len() >= headers.body_start.saturating_add(length)
                    })
                {
                    break;
                }
            }
            Err(error)
                if matches!(
                    error.kind(),
                    std::io::ErrorKind::Interrupted
                        | std::io::ErrorKind::WouldBlock
                        | std::io::ErrorKind::TimedOut
                ) =>
            {
                continue;
            }
            Err(error) => return Err(format!("sensor response read failed: {error}")),
        }
    }
    let body =
        parse_lhm_http_body(&response).map_err(|_| "invalid sensor response body".to_owned())?;
    serde_json::from_slice(&body)
        .map_err(|error| format!("sensor response contained invalid JSON: {error}"))
}

#[derive(Clone, Copy)]
struct LhmHttpHeaders {
    body_start: usize,
    content_length: Option<usize>,
    chunked: bool,
}

fn parse_lhm_http_headers(response: &[u8]) -> Result<Option<LhmHttpHeaders>, ()> {
    let Some(header_end) = response.windows(4).position(|window| window == b"\r\n\r\n") else {
        if response.len() > CPU_TEMPERATURE_MAX_RESPONSE_HEADERS_BYTES {
            return Err(());
        }
        return Ok(None);
    };
    if header_end > CPU_TEMPERATURE_MAX_RESPONSE_HEADERS_BYTES {
        return Err(());
    }
    let header_text = std::str::from_utf8(&response[..header_end]).map_err(|_| ())?;
    let mut lines = header_text.lines();
    let status = lines
        .next()
        .and_then(|line| line.split_whitespace().nth(1))
        .and_then(|value| value.parse::<u16>().ok())
        .ok_or(())?;
    if status != 200 {
        return Err(());
    }
    let mut content_length = None;
    let mut chunked = false;
    for line in lines {
        if line.trim().is_empty() {
            continue;
        }
        let (name, value) = line.split_once(':').ok_or(())?;
        if name.eq_ignore_ascii_case("content-length") {
            let length = value.trim().parse::<usize>().map_err(|_| ())?;
            if length > CPU_TEMPERATURE_MAX_RESPONSE_BYTES {
                return Err(());
            }
            content_length = Some(length);
        } else if name.eq_ignore_ascii_case("transfer-encoding") {
            chunked = value
                .split(',')
                .any(|encoding| encoding.trim().eq_ignore_ascii_case("chunked"));
        }
    }
    Ok(Some(LhmHttpHeaders {
        body_start: header_end + 4,
        content_length,
        chunked,
    }))
}

fn parse_lhm_http_body(response: &[u8]) -> Result<Vec<u8>, ()> {
    let headers = parse_lhm_http_headers(response)?.ok_or(())?;
    let body = response.get(headers.body_start..).ok_or(())?;
    if headers.chunked {
        return decode_lhm_chunked_body(body);
    }
    if let Some(length) = headers.content_length {
        return Ok(body.get(..length).ok_or(())?.to_vec());
    }
    Ok(body.to_vec())
}

fn decode_lhm_chunked_body(mut body: &[u8]) -> Result<Vec<u8>, ()> {
    let mut decoded = Vec::new();
    loop {
        let line_end = body
            .windows(2)
            .position(|window| window == b"\r\n")
            .ok_or(())?;
        let size = std::str::from_utf8(&body[..line_end])
            .map_err(|_| ())?
            .split(';')
            .next()
            .ok_or(())?
            .trim();
        let size = usize::from_str_radix(size, 16).map_err(|_| ())?;
        body = body.get(line_end + 2..).ok_or(())?;
        if size == 0 {
            return Ok(decoded);
        }
        let chunk = body.get(..size).ok_or(())?;
        if decoded.len().saturating_add(size) > CPU_TEMPERATURE_MAX_RESPONSE_BYTES {
            return Err(());
        }
        decoded.extend_from_slice(chunk);
        body = body.get(size..).ok_or(())?;
        if !body.starts_with(b"\r\n") {
            return Err(());
        }
        body = body.get(2..).ok_or(())?;
    }
}

fn cpu_temperature_from_lhm_json(payload: &serde_json::Value) -> Option<u8> {
    let mut pending: Vec<&serde_json::Value> = payload
        .get("Children")
        .and_then(serde_json::Value::as_array)
        .map(|children| children.iter().collect())
        .unwrap_or_default();
    let mut readings = Vec::new();
    while let Some(node) = pending.pop() {
        let is_temperature =
            node.get("Type").and_then(serde_json::Value::as_str) == Some("Temperature");
        let sensor_id = node
            .get("SensorId")
            .and_then(serde_json::Value::as_str)
            .unwrap_or_default()
            .to_ascii_lowercase();
        if is_temperature
            && (sensor_id.starts_with("/amdcpu/0/temperature/")
                || sensor_id.starts_with("/intelcpu/0/temperature/"))
        {
            let value = node
                .get("RawValue")
                .and_then(parse_lhm_temperature_value)
                .or_else(|| node.get("Value").and_then(parse_lhm_temperature_value));
            if let Some(value) = value {
                let name = node
                    .get("Text")
                    .and_then(serde_json::Value::as_str)
                    .unwrap_or_default()
                    .to_owned();
                readings.push((name, value));
            }
        }
        if let Some(children) = node.get("Children").and_then(serde_json::Value::as_array) {
            pending.extend(children.iter());
        }
    }

    let priority = |name: &str| {
        let name = name.to_ascii_lowercase();
        if name.contains("tctl/tdie") {
            3
        } else if name.contains("cpu package") {
            2
        } else if name == "core (tdie)" {
            1
        } else {
            0
        }
    };
    readings
        .iter()
        .max_by(|left, right| {
            priority(&left.0)
                .cmp(&priority(&right.0))
                .then_with(|| left.1.total_cmp(&right.1))
        })
        .map(|(_, value)| value.round() as u8)
}

fn parse_lhm_temperature_value(raw_value: &serde_json::Value) -> Option<f64> {
    let value = if let Some(value) = raw_value.as_f64() {
        value
    } else {
        let raw_text = raw_value.as_str()?.trim();
        let suffix_start = raw_text.len().checked_sub("°C".len());
        let raw_text = suffix_start
            .and_then(|index| raw_text.get(index..).map(|suffix| (index, suffix)))
            .filter(|(_, suffix)| suffix.eq_ignore_ascii_case("°C"))
            .map_or(raw_text, |(index, _)| raw_text[..index].trim_end());
        raw_text.replace(',', ".").parse::<f64>().ok()?
    };
    // Missing register access can produce zero or a sentinel instead of null.
    (1.0..=150.0).contains(&value).then_some(value)
}

fn wide(value: &str) -> Vec<u16> {
    value.encode_utf16().chain(std::iter::once(0)).collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;
    use windows_sys::Win32::System::Performance::PDH_CSTATUS_NO_INSTANCE;

    #[test]
    fn cpu_power_rounds_package_milliwatts_and_checks_range() {
        use windows_sys::Win32::System::Performance::PDH_FMT_COUNTERVALUE_0;

        for (milliwatts, expected) in [
            (0.0, Some(0)),
            (499.0, Some(0)),
            (500.0, Some(1)),
            (134_390.0, Some(134)),
            (134_500.0, Some(135)),
            (65_535_499.0, Some(u16::MAX)),
            (65_535_500.0, None),
            (-1.0, None),
            (f64::NAN, None),
            (f64::INFINITY, None),
            (f64::NEG_INFINITY, None),
        ] {
            for counter_status in [PDH_CSTATUS_VALID_DATA, PDH_CSTATUS_NEW_DATA] {
                let value = PDH_FMT_COUNTERVALUE {
                    CStatus: counter_status,
                    Anonymous: PDH_FMT_COUNTERVALUE_0 {
                        doubleValue: milliwatts,
                    },
                };
                assert_eq!(cpu_watts_from_pdh(0, &value), expected, "{milliwatts} mW");
            }
        }
    }

    #[test]
    fn cpu_power_rejects_failed_reads_and_invalid_counter_status() {
        use windows_sys::Win32::System::Performance::PDH_FMT_COUNTERVALUE_0;

        let mut value = PDH_FMT_COUNTERVALUE {
            CStatus: PDH_CSTATUS_VALID_DATA,
            Anonymous: PDH_FMT_COUNTERVALUE_0 {
                doubleValue: 134_390.0,
            },
        };
        assert_eq!(cpu_watts_from_pdh(PDH_CSTATUS_NO_INSTANCE, &value), None);
        value.CStatus = PDH_CSTATUS_NO_INSTANCE;
        assert_eq!(cpu_watts_from_pdh(0, &value), None);
    }

    #[test]
    fn nvidia_gpu_telemetry_extracts_temperature_power_and_vram_usage() {
        let telemetry = parse_nvidia_gpu_telemetry(b"46, 115.5, 250.0, 4096, 8192\n")
            .expect("nvidia-smi output should contain telemetry");

        assert_eq!(telemetry.temperature_c, Some(46));
        assert_eq!(telemetry.power_watts, Some(116));
        assert_eq!(telemetry.power_percent, Some(46));
        assert_eq!(telemetry.vram_percent, Some(50));
    }

    #[test]
    fn nvidia_gpu_telemetry_ignores_invalid_power_draws() {
        for draw in ["N/A", "NaN", "inf", "-inf", "-0.1", "65535.5"] {
            let invalid = format!("46, {draw}, 250, 4096, 8192\n");
            let telemetry = parse_nvidia_gpu_telemetry(invalid.as_bytes()).unwrap();
            assert_eq!(telemetry.temperature_c, Some(46));
            assert_eq!(telemetry.vram_percent, Some(50));
            assert_eq!(telemetry.power_watts, None, "power.draw={draw}");
            assert_eq!(telemetry.power_percent, None, "power.draw={draw}");

            let mixed = format!("{invalid}40, 100, 200, 4096, 8192\n");
            let telemetry = parse_nvidia_gpu_telemetry(mixed.as_bytes()).unwrap();
            assert_eq!(telemetry.power_watts, Some(100), "power.draw={draw}");
            assert_eq!(telemetry.power_percent, Some(50), "power.draw={draw}");
        }
    }

    #[test]
    fn nvidia_gpu_telemetry_omits_power_percent_for_incomplete_limits() {
        for limit in ["", "N/A", "NaN", "inf", "0", "-1"] {
            let output = format!("46, 60, {limit}, 0, 0\n40, 100, 200, 0, 0\n");
            let telemetry = parse_nvidia_gpu_telemetry(output.as_bytes()).unwrap();

            assert_eq!(telemetry.power_watts, Some(160), "power.limit={limit:?}");
            assert_eq!(telemetry.power_percent, None, "power.limit={limit:?}");
        }
    }

    #[test]
    fn nvidia_gpu_telemetry_preserves_zero_and_rejects_overflowing_totals() {
        let zero = parse_nvidia_gpu_telemetry(b"46, 0, 250, 4096, 8192\n").unwrap();
        assert_eq!(zero.power_watts, Some(0));
        assert_eq!(zero.power_percent, Some(0));

        let overflow =
            parse_nvidia_gpu_telemetry(b"46, 40000, 50000, 0, 0\n46, 40000, 50000, 0, 0\n")
                .unwrap();
        assert_eq!(overflow.power_watts, None);
        assert_eq!(overflow.power_percent, None);
    }

    fn failing_nvidia_reader(_cancelled: &AtomicBool) -> Option<NvidiaTelemetry> {
        None
    }

    fn healthy_nvidia_reader(_cancelled: &AtomicBool) -> Option<NvidiaTelemetry> {
        Some(NvidiaTelemetry {
            temperature_c: Some(40),
            power_watts: Some(30),
            power_percent: Some(12),
            vram_percent: Some(31),
        })
    }

    #[test]
    fn nvidia_failure_pauses_then_retries_instead_of_stopping() {
        let cancellation = Arc::new(CancellationToken::new());
        let mut sampler = Sampler::new_with_cancellation(Arc::clone(&cancellation));
        sampler.nvidia_reader = failing_nvidia_reader;
        // A failed read arms the retry pause instead of disabling telemetry
        // until app restart.
        assert!(sampler.sample_nvidia().is_none());
        assert!(!sampler.nvidia_available);
        assert!(sampler.nvidia_retry_at > Instant::now());
        // During the pause no new attempt is made (read marker unchanged).
        let paused_marker = sampler.nvidia_last_read;
        assert!(sampler.sample_nvidia().is_none());
        assert_eq!(sampler.nvidia_last_read, paused_marker);
        // After the pause elapses a fresh attempt is made (marker moves), and
        // a healthy reader re-enables telemetry with fresh values. Age the
        // last-read marker past NVIDIA_REFRESH_INTERVAL so the attempt runs.
        sampler.nvidia_retry_at = Instant::now() - Duration::from_secs(1);
        sampler.nvidia_last_read =
            paused_marker.map(|at| at - (NVIDIA_REFRESH_INTERVAL + Duration::from_secs(1)));
        sampler.nvidia_reader = healthy_nvidia_reader;
        let recovered = sampler
            .sample_nvidia()
            .expect("healthy reader should recover telemetry after the pause");
        assert!(sampler.nvidia_available);
        assert_eq!(recovered.vram_percent, Some(31));
        assert!(sampler.nvidia_last_read.unwrap() > paused_marker.unwrap());
    }

    #[test]
    fn blocked_temperature_worker_does_not_block_metric_sampling() {
        let (temperature_tx, temperature_rx) = mpsc::channel();
        let worker_temperature_tx = temperature_tx.clone();
        let (started_tx, started_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let worker = thread::spawn(move || {
            started_tx.send(()).unwrap();
            release_rx.recv().unwrap();
            worker_temperature_tx
                .send(CpuTemperatureUpdate {
                    value: Some(72),
                    sampled_at: Instant::now(),
                })
                .unwrap();
        });
        let mut sampler = Sampler {
            cancellation: Arc::new(CancellationToken::new()),
            cpu_previous: None,
            query: None,
            nvidia_available: false,
            nvidia_retry_at: Instant::now(),
            nvidia_last_read: None,
            nvidia_cached: None,
            nvidia_reader: failing_nvidia_reader,
            cpu_temperature: CpuTemperatureSampler::from_receiver(temperature_rx),
        };

        started_rx.recv_timeout(Duration::from_secs(1)).unwrap();
        let started = Instant::now();
        assert_eq!(sampler.sample().cpu_temperature_c, None);
        assert!(started.elapsed() < Duration::from_secs(1));

        release_tx.send(()).unwrap();
        worker.join().unwrap();
        assert_eq!(sampler.sample().cpu_temperature_c, Some(72));
        drop(temperature_tx);
    }

    #[test]
    fn dropping_cpu_temperature_sampler_wakes_worker() {
        let (temperature_tx, temperature_rx) = mpsc::channel();
        let (started_tx, started_rx) = mpsc::channel();
        let (finished_tx, finished_rx) = mpsc::channel();
        let cancellation = Arc::new(CancellationToken::new());
        let worker_cancellation = Arc::clone(&cancellation);
        let worker = thread::spawn(move || {
            started_tx.send(()).unwrap();
            let cancellation_requested = worker_cancellation.wait_timeout(Duration::from_secs(30));
            finished_tx
                .send((
                    cancellation_requested,
                    temperature_tx
                        .send(CpuTemperatureUpdate {
                            value: Some(70),
                            sampled_at: Instant::now(),
                        })
                        .is_err(),
                ))
                .unwrap();
        });
        let mut sampler = CpuTemperatureSampler::from_receiver(temperature_rx);
        sampler.cancelled = Some(Arc::clone(&cancellation));

        started_rx.recv_timeout(Duration::from_secs(1)).unwrap();
        drop(sampler);

        let (cancellation_requested, receiver_closed) = finished_rx
            .recv_timeout(Duration::from_secs(1))
            .unwrap_or((false, false));
        worker.join().unwrap();
        assert!(cancellation.is_cancelled());
        assert!(
            receiver_closed,
            "dropping the sampler should wake and stop its worker"
        );
        assert!(
            cancellation_requested,
            "dropping the sampler should signal cancellation before waking its worker"
        );
    }

    #[test]
    fn unavailable_and_stale_temperatures_are_not_reported() {
        let (temperature_tx, temperature_rx) = mpsc::channel();
        let mut sampler = CpuTemperatureSampler::from_receiver(temperature_rx);

        temperature_tx
            .send(CpuTemperatureUpdate {
                value: Some(68),
                sampled_at: Instant::now(),
            })
            .unwrap();
        assert_eq!(sampler.sample(), Some(68));

        temperature_tx
            .send(CpuTemperatureUpdate {
                value: None,
                sampled_at: Instant::now(),
            })
            .unwrap();
        assert_eq!(sampler.sample(), None);

        temperature_tx
            .send(CpuTemperatureUpdate {
                value: Some(69),
                sampled_at: Instant::now() - CPU_TEMPERATURE_STALE_AFTER - Duration::from_millis(1),
            })
            .unwrap();
        assert_eq!(sampler.sample(), None);
    }

    #[test]
    #[cfg(all(feature = "local-cpu", target_arch = "x86_64"))]
    fn fresh_local_null_sample_clears_cached_temperature_without_fallback() {
        let (temperature_tx, temperature_rx) = mpsc::channel();
        let mut sampler = CpuTemperatureSampler::from_receiver(temperature_rx);
        let cancelled = AtomicBool::new(false);
        let now = Instant::now();

        for (ticks, encoded_temperature, expected) in [(100, 68, Some(68)), (101, 0, None)] {
            let local = local_cpu::decode((ticks << 8) | encoded_temperature, ticks, now);
            let update = cpu_temperature_with_fallback(local, &cancelled, || {
                panic!("a fresh local sample must not trigger fallback")
            })
            .expect("forward the fresh local sample");
            temperature_tx.send(update).unwrap();
            assert_eq!(sampler.sample(), expected);
        }
    }

    #[test]
    fn local_cpu_temperature_wins_without_starting_powershell() {
        let payload = serde_json::json!({"Children": [
            {"Type":"Temperature","SensorId":"/amdcpu/0/temperature/2","Text":"Core (Tctl/Tdie)","RawValue":91.25},
            {"Type":"Temperature","SensorId":"/amdcpu/0/temperature/3","Text":"CCD1 (Tdie)","RawValue":95.0},
            {"Type":"Temperature","SensorId":"/amdcpu/0/temperature/4","Text":"CPU Package","RawValue":89.5}
        ]});
        let local = cpu_temperature_from_lhm_json(&payload);
        assert_eq!(
            cpu_temperature_with_fallback(local, &AtomicBool::new(false), || panic!(
                "unexpected discovery"
            )),
            Some(91)
        );
    }

    #[test]
    fn unavailable_sensor_uses_fallback_unless_cancelled() {
        for raw in ["0", "0.1", "-1", "255", "NaN", "inf"] {
            let payload = serde_json::json!({"Children": [
                {"Type":"Temperature","SensorId":"/amdcpu/0/temperature/2","Text":"Core (Tctl/Tdie)","RawValue":raw}
            ]});
            let local = cpu_temperature_from_lhm_json(&payload);
            assert_eq!(local, None);
            assert_eq!(
                cpu_temperature_with_fallback(local, &AtomicBool::new(false), || Some(54)),
                Some(54)
            );
            assert_eq!(
                cpu_temperature_with_fallback(local, &AtomicBool::new(true), || panic!(
                    "cancelled"
                )),
                None
            );
        }
    }

    #[test]
    fn cpu_temperature_parser_prefers_cpu_package_ignores_gpu_and_parses_decimal_comma() {
        let mut payload = serde_json::json!({
            "Children": [
                {
                    "Type": "Temperature",
                    "SensorId": "/amdcpu/0/temperature/0",
                    "Text": "CPU Core",
                    "RawValue": 88.0,
                    "Children": []
                },
                {
                    "Type": "Temperature",
                    "SensorId": "/gpu/0/temperature/0",
                    "Text": "GPU",
                    "RawValue": 96.0,
                    "Children": []
                },
                {
                    "Type": "Temperature",
                    "SensorId": "/amdcpu/0/temperature/1",
                    "Text": "Tctl/Tdie",
                    "RawValue": "46.9 °C",
                    "Children": []
                }
            ]
        });

        assert_eq!(cpu_temperature_from_lhm_json(&payload), Some(47));

        payload["Children"][2]["RawValue"] = serde_json::json!("46,9 °C");
        assert_eq!(cpu_temperature_from_lhm_json(&payload), Some(47));
    }

    #[test]
    fn lhm_endpoint_discovery_rejects_addresses_outside_local_interfaces() {
        let local_address = IpAddr::from([192, 168, 1, 24]);
        let discovery: LhmEndpointDiscovery = serde_json::from_value(serde_json::json!({
            "endpoints": [
                { "address": "127.0.0.1", "port": 8085 },
                { "address": "::1", "port": 8085 },
                { "address": local_address.to_string(), "port": 8085 },
                { "address": "192.0.2.44", "port": 8085 },
                { "address": "0.0.0.0", "port": 8085 },
                { "address": "::", "port": 8085 }
            ],
            "localAddresses": [local_address.to_string()]
        }))
        .unwrap();
        let local_addresses = discovery
            .local_addresses
            .into_iter()
            .filter_map(|address| address.parse::<IpAddr>().ok())
            .collect::<HashSet<_>>();

        let discovered_endpoints = discovery.endpoints;
        let retained = retain_local_lhm_endpoints(discovered_endpoints.clone(), &local_addresses);

        assert_eq!(
            retained
                .iter()
                .map(|endpoint| endpoint.address.as_str())
                .collect::<Vec<_>>(),
            ["127.0.0.1", "::1", "192.168.1.24"]
        );

        let current_local_addresses = HashSet::from([IpAddr::from([10, 0, 0, 8])]);
        let refreshed = retain_local_lhm_endpoints(discovered_endpoints, &current_local_addresses);
        assert_eq!(
            refreshed
                .iter()
                .map(|endpoint| endpoint.address.as_str())
                .collect::<Vec<_>>(),
            ["127.0.0.1", "::1"]
        );
    }

    #[test]
    fn cpu_temperature_parser_falls_back_to_display_value() {
        let mut payload = serde_json::json!({
            "Children": [{
                "Type": "Temperature",
                "SensorId": "/intelcpu/0/temperature/0",
                "Text": "CPU Package",
                "RawValue": "not available",
                "Value": "51,6 °C",
                "Children": []
            }]
        });

        assert_eq!(cpu_temperature_from_lhm_json(&payload), Some(52));

        payload["Children"][0]
            .as_object_mut()
            .unwrap()
            .remove("RawValue");
        assert_eq!(cpu_temperature_from_lhm_json(&payload), Some(52));
    }

    #[test]
    fn cpu_temperature_retry_interval_backs_off_caps_and_resets_after_success() {
        let mut retry_interval = CPU_TEMPERATURE_RETRY_INTERVAL;

        assert_eq!(
            cpu_temperature_refresh_interval(false, &mut retry_interval),
            Duration::from_secs(30)
        );
        assert_eq!(
            cpu_temperature_refresh_interval(false, &mut retry_interval),
            Duration::from_secs(60)
        );
        assert_eq!(
            cpu_temperature_refresh_interval(false, &mut retry_interval),
            Duration::from_secs(120)
        );
        assert_eq!(
            cpu_temperature_refresh_interval(false, &mut retry_interval),
            Duration::from_secs(240)
        );
        assert_eq!(
            cpu_temperature_refresh_interval(false, &mut retry_interval),
            CPU_TEMPERATURE_MAX_RETRY_INTERVAL
        );
        assert_eq!(
            cpu_temperature_refresh_interval(false, &mut retry_interval),
            CPU_TEMPERATURE_MAX_RETRY_INTERVAL
        );
        assert_eq!(
            cpu_temperature_refresh_interval(true, &mut retry_interval),
            CPU_TEMPERATURE_REFRESH_INTERVAL
        );
        assert_eq!(
            cpu_temperature_refresh_interval(false, &mut retry_interval),
            CPU_TEMPERATURE_RETRY_INTERVAL
        );
    }

    #[test]
    fn direct_http_query_reads_lhm_temperature_json() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        listener.set_nonblocking(true).unwrap();
        let port = listener.local_addr().unwrap().port();
        let payload = serde_json::json!({
            "Children": [{
                "Type": "Temperature",
                "SensorId": "/intelcpu/0/temperature/0",
                "Text": "CPU Package",
                "RawValue": 62.4,
                "Children": []
            }]
        });
        let (stop_tx, stop_rx) = mpsc::channel();
        let server = thread::spawn(move || {
            let mut stream = loop {
                if stop_rx.try_recv().is_ok() {
                    return;
                }
                match listener.accept() {
                    Ok((stream, _)) => break stream,
                    Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(10));
                    }
                    Err(error) => panic!("local HTTP fixture accept failed: {error}"),
                }
            };
            stream.set_nonblocking(false).unwrap();
            stream
                .set_read_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            let mut request = Vec::new();
            let mut buffer = [0_u8; 256];
            loop {
                let bytes_read = stream.read(&mut buffer).unwrap();
                assert_ne!(bytes_read, 0, "local HTTP request ended before its headers");
                request.extend_from_slice(&buffer[..bytes_read]);
                assert!(
                    request.len() <= 1024,
                    "local HTTP request exceeded its limit"
                );
                if request.windows(4).any(|window| window == b"\r\n\r\n") {
                    break;
                }
            }
            assert!(request.starts_with(b"GET /data.json HTTP/1.0\r\n"));
            let body = serde_json::to_vec(&payload).unwrap();
            write!(
                stream,
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                body.len()
            )
            .unwrap();
            stream.write_all(&body).unwrap();
        });

        let endpoint = LhmEndpoint {
            address: "127.0.0.1".to_owned(),
            port,
        };
        let result = read_lhm_payload(&endpoint);
        let _ = stop_tx.send(());
        server.join().unwrap();
        let payload = result.unwrap_or_else(|error| panic!("direct HTTP query failed: {error}"));
        assert_eq!(cpu_temperature_from_lhm_json(&payload), Some(62));
    }

    #[test]
    fn cancelling_sensor_http_read_stops_before_response_arrives() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        let (request_received_tx, request_received_rx) = mpsc::channel();
        let (release_server_tx, release_server_rx) = mpsc::channel();
        let server = thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            stream
                .set_read_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            let mut request = Vec::new();
            let mut buffer = [0_u8; 256];
            loop {
                let bytes_read = stream.read(&mut buffer).unwrap();
                request.extend_from_slice(&buffer[..bytes_read]);
                if request.windows(4).any(|window| window == b"\r\n\r\n") {
                    break;
                }
            }
            request_received_tx.send(()).unwrap();
            let _ = release_server_rx.recv_timeout(Duration::from_secs(2));
        });

        let cancelled = Arc::new(AtomicBool::new(false));
        let query_cancelled = Arc::clone(&cancelled);
        let endpoint = LhmEndpoint {
            address: "127.0.0.1".to_owned(),
            port,
        };
        let (query_result_tx, query_result_rx) = mpsc::channel();
        let query = thread::spawn(move || {
            query_result_tx
                .send(read_lhm_payload_with_cancel(&endpoint, &query_cancelled))
                .unwrap();
        });

        request_received_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("sensor request should reach the local endpoint");
        let cancelled_at = Instant::now();
        cancelled.store(true, Ordering::Release);
        let result = query_result_rx
            .recv_timeout(Duration::from_secs(1))
            .expect("cancelled sensor read should stop before its request timeout");
        let _ = release_server_tx.send(());
        query.join().unwrap();
        server.join().unwrap();

        assert!(result.is_err());
        assert!(cancelled_at.elapsed() < Duration::from_secs(1));
    }

    #[test]
    fn powershell_query_timeout_kills_and_reaps_the_child() {
        let availability = Command::new("powershell.exe")
            .args([
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "$PSVersionTable.PSVersion.Major",
            ])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
        assert!(
            availability.is_ok(),
            "Windows PowerShell is required for the sensor query"
        );

        let started = Instant::now();
        let result = run_powershell_query("Start-Sleep -Seconds 30", Duration::from_millis(100));
        assert!(result.is_none());
        assert!(started.elapsed() < Duration::from_secs(15));
    }

    #[test]
    fn powershell_query_cancellation_kills_and_reaps_the_child() {
        let availability = Command::new("powershell.exe")
            .args([
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "$PSVersionTable.PSVersion.Major",
            ])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
        assert!(
            availability.is_ok(),
            "Windows PowerShell is required for the sensor query"
        );

        let cancelled = Arc::new(AtomicBool::new(false));
        let cancel_after_start = Arc::clone(&cancelled);
        let canceller = thread::spawn(move || {
            thread::sleep(Duration::from_millis(100));
            cancel_after_start.store(true, Ordering::Release);
        });
        let started = Instant::now();
        let result = run_powershell_query_with_cancel(
            "Start-Sleep -Seconds 30",
            Duration::from_secs(10),
            &cancelled,
        );
        canceller.join().unwrap();

        assert!(result.is_none());
        assert!(started.elapsed() < Duration::from_secs(2));
    }

    #[test]
    fn powershell_query_drains_large_stdout_before_waiting_for_exit() {
        let output = run_powershell_query("Write-Output ('x' * 60000)", Duration::from_secs(10))
            .expect("large PowerShell stdout should be drained while the child runs");

        assert!(output.len() > 32 * 1024);
        assert!(output.len() <= CPU_TEMPERATURE_MAX_ENDPOINT_OUTPUT_BYTES);
    }

    #[test]
    fn powershell_query_rejects_stdout_over_the_configured_limit() {
        let started = Instant::now();
        let result = run_powershell_query("Write-Output ('x' * 262144)", Duration::from_secs(10));

        assert!(result.is_none());
        assert!(started.elapsed() < Duration::from_secs(5));
    }
}
