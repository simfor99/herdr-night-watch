//! The unprivileged window owns an eight-byte page in its Windows session.
//! Only the fixed, installed task accesses hardware. No task arguments, paths
//! or other instructions are sent over the channel.
use super::{
    CPU_TEMPERATURE_STALE_AFTER, CREATE_NO_WINDOW, CpuTemperatureUpdate,
    read_child_stdout_with_timeout, wide,
};
use std::fs::{File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::windows::{fs::OpenOptionsExt, process::CommandExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use windows_sys::Win32::Foundation::{CloseHandle, HANDLE, INVALID_HANDLE_VALUE};
use windows_sys::Win32::System::Memory::{
    CreateFileMappingW, FILE_MAP_READ, MapViewOfFile, PAGE_READWRITE, UnmapViewOfFile,
};
use windows_sys::Win32::System::SystemInformation::GetTickCount64;

const CHANNEL: &str = r"Local\Herdr.NightWatch.Cpu.v1";
const TASK: &str = r"\Herdr Night Watch CPU";
const HELPER: &[u8] = include_bytes!(concat!(env!("OUT_DIR"), "/sensor/Herdr.CpuSensor.exe"));
const LAUNCHER: &[u8] = include_bytes!(concat!(env!("OUT_DIR"), "/sensor/Herdr.CpuLauncher.exe"));
const FILE_SHARE_READ: u32 = 1;

struct Channel(HANDLE);

impl Channel {
    fn new(name: &str) -> Option<Self> {
        let handle = unsafe {
            CreateFileMappingW(
                INVALID_HANDLE_VALUE,
                std::ptr::null(),
                PAGE_READWRITE,
                0,
                8,
                wide(name).as_ptr(),
            )
        };
        (!handle.is_null()).then(|| Self(handle))
    }

    fn sample(&self) -> Option<CpuTemperatureUpdate> {
        let view = unsafe { MapViewOfFile(self.0, FILE_MAP_READ, 0, 0, 8) };
        if view.Value.is_null() {
            return None;
        }
        // MapViewOfFile is page aligned. The x64 producer publishes exactly
        // one aligned word. Never extend freshness by rereading the same word.
        let word = unsafe { std::ptr::read_volatile(view.Value.cast::<u64>()) };
        unsafe { UnmapViewOfFile(view) };
        decode(word, unsafe { GetTickCount64() }, Instant::now())
    }
}

impl Drop for Channel {
    fn drop(&mut self) {
        unsafe { CloseHandle(self.0) };
    }
}

pub(super) fn decode(word: u64, ticks: u64, now: Instant) -> Option<CpuTemperatureUpdate> {
    let age = Duration::from_millis(ticks.checked_sub(word >> 8)?);
    let temp = word as u8;
    if word == 0 || age >= CPU_TEMPERATURE_STALE_AFTER || temp > 150 {
        return None;
    }
    Some(CpuTemperatureUpdate {
        sampled_at: now.checked_sub(age)?,
        value: (temp != 0).then_some(temp),
    })
}

#[derive(Default)]
pub(super) struct Reader {
    channel: Option<Channel>,
    retry_at: Option<Instant>,
    failed_starts: u8,
}

impl Reader {
    fn defer_start(&mut self, now: Instant) {
        let delay = (60u64 << self.failed_starts.min(4)).min(15 * 60);
        self.retry_at = Some(now + Duration::from_secs(delay));
        self.failed_starts = self.failed_starts.saturating_add(1);
    }

    fn sample(&mut self) -> Option<CpuTemperatureUpdate> {
        let sample = self.channel.as_ref()?.sample()?;
        if sample.value.is_some() {
            self.failed_starts = 0;
            self.retry_at = None;
        }
        Some(sample)
    }

    pub(super) fn read(&mut self, cancelled: &AtomicBool) -> Option<CpuTemperatureUpdate> {
        if cancelled.load(Ordering::Acquire) {
            return None;
        }
        self.read_or_start(Instant::now(), |reader| reader.start(cancelled))
    }

    fn read_or_start(
        &mut self,
        now: Instant,
        start: impl FnOnce(&mut Self) -> Option<CpuTemperatureUpdate>,
    ) -> Option<CpuTemperatureUpdate> {
        if let Some(sample) = self.sample() {
            return Some(sample);
        }
        if self.retry_at.is_some_and(|t| now < t) {
            return None;
        }
        self.retry_at = Some(now + Duration::from_secs(60));
        start(self)
    }

    fn start(&mut self, cancelled: &AtomicBool) -> Option<CpuTemperatureUpdate> {
        let root = PathBuf::from(std::env::var_os("ProgramFiles")?);
        let dir = root.join("HerdrNightWatchCpu");
        if !dir.join("Herdr.CpuLauncher.exe").is_file()
            || !dir.join("Herdr.CpuSensor.exe").is_file()
        {
            return None;
        }
        // The helper is installed. Back off failed launches (including
        // access denial, missing runtime, or a sensor returning zero).
        self.defer_start(Instant::now());
        if self.channel.is_none() {
            self.channel = Channel::new(CHANNEL);
        }
        self.channel.as_ref()?;
        let exe = PathBuf::from(std::env::var_os("SystemRoot")?).join(r"System32\schtasks.exe");
        let mut child = Command::new(exe)
            .args(["/Run", "/TN", TASK])
            .creation_flags(CREATE_NO_WINDOW)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .ok()?;
        read_child_stdout_with_timeout(&mut child, Duration::from_secs(4), 4096, cancelled)?;
        self.sample()
    }
}

// Explicit setup only. Nothing in user-writable storage is registered as a task.
pub(crate) fn export(directory: &Path) -> io::Result<()> {
    if !directory.is_absolute() || !directory.is_dir() {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let sensor = directory.join("Herdr.CpuSensor.exe");
    let launcher = directory.join("Herdr.CpuLauncher.exe");
    if sensor.try_exists()? || launcher.try_exists()? {
        return Err(io::ErrorKind::AlreadyExists.into());
    }
    // Both files are staged in a fresh directory owned by the installer.
    let _sensor = LocalCpu::prepare(&sensor, HELPER)?;
    LocalCpu::prepare(&launcher, LAUNCHER).map(drop)
}

struct LocalCpu {
    // Keep this handle open to deny writes and deletion after byte verification.
    _guard: File,
}

impl LocalCpu {
    fn open_verified(path: &Path, expected: &[u8]) -> io::Result<Self> {
        let mut file = OpenOptions::new()
            .read(true)
            .share_mode(FILE_SHARE_READ)
            .open(path)?;
        let mut bytes = Vec::with_capacity(expected.len());
        (&mut file)
            .take(expected.len() as u64 + 1)
            .read_to_end(&mut bytes)?;
        if bytes != expected {
            return Err(io::ErrorKind::InvalidData.into());
        }
        Ok(Self { _guard: file })
    }

    fn prepare(path: &Path, expected: &[u8]) -> io::Result<Self> {
        let dir = path.parent().ok_or(io::ErrorKind::InvalidInput)?;
        match Self::open_verified(path, expected) {
            Ok(sensor) => return Ok(sensor),
            Err(e)
                if matches!(
                    e.kind(),
                    io::ErrorKind::NotFound | io::ErrorKind::InvalidData
                ) => {}
            Err(e) => return Err(e),
        }
        std::fs::create_dir_all(dir)?;
        let mut staged = tempfile::NamedTempFile::new_in(dir)?;
        staged.write_all(expected)?;
        drop(staged.persist(path)?);
        Self::open_verified(path, expected)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn timestamps_survive_rereads_and_expire_even_if_writer_dies() {
        let now = Instant::now();
        let sample = (100_000u64 << 8) | 91;
        let result = decode(sample, 110_000, now).unwrap();
        assert_eq!(result.value, Some(91));
        assert_eq!(
            now.duration_since(result.sampled_at),
            Duration::from_secs(10)
        );
        assert!(decode(sample, 130_000, now).is_none());
        assert!(decode(sample, 99_999, now).is_none());
        assert!(decode(0, 0, now).is_none());
        assert!(decode(sample | 255, 110_000, now).is_none());
        assert_eq!(decode(100_000 << 8, 110_000, now).unwrap().value, None);
    }

    #[test]
    fn unavailable_helper_releases_lock_and_delays_retries() {
        let dir = tempfile::tempdir().unwrap();
        export(dir.path()).unwrap();
        assert!(export(dir.path()).is_err());
        std::fs::remove_file(dir.path().join("Herdr.CpuSensor.exe")).unwrap();
        let launcher = dir.path().join("Herdr.CpuLauncher.exe");
        assert_eq!(std::fs::read(&launcher).unwrap(), LAUNCHER);
        assert!(export(dir.path()).is_err());
        assert!(!dir.path().join("Herdr.CpuSensor.exe").exists());
        std::fs::remove_file(launcher).unwrap();
        let now = Instant::now();
        let retry = now + Duration::from_secs(5);
        let mut reader = Reader {
            retry_at: Some(retry),
            ..Default::default()
        };
        assert!(
            reader
                .read_or_start(now, |_| panic!("early start"))
                .is_none()
        );
        assert_eq!(reader.retry_at, Some(retry));
        assert!(reader.channel.is_none());

        // Test the boundary without ever invoking the installed Windows task.
        let mut attempts = 0;
        assert!(
            reader
                .read_or_start(retry, |_| {
                    attempts += 1;
                    None
                })
                .is_none()
        );
        assert_eq!(attempts, 1);
        assert_eq!(reader.retry_at, Some(retry + Duration::from_secs(60)));
        assert!(reader.channel.is_none());
    }

    #[test]
    fn failed_sensor_starts_back_off_and_cap_at_fifteen_minutes() {
        let mut reader = Reader::default();
        let now = Instant::now();
        for delay in [60, 120, 240, 480, 900, 900] {
            reader.defer_start(now);
            assert_eq!(reader.retry_at, Some(now + Duration::from_secs(delay)));
        }
    }

    #[test]
    fn mapping_round_trip_uses_the_producer_layout() {
        use windows_sys::Win32::System::Memory::FILE_MAP_WRITE;
        let name = format!(r"Local\Herdr.Test.{}", std::process::id());
        let channel = Channel::new(&name).unwrap();
        assert!(channel.sample().is_none());
        let view = unsafe { MapViewOfFile(channel.0, FILE_MAP_WRITE, 0, 0, 8) };
        assert!(!view.Value.is_null());
        unsafe {
            std::ptr::write_volatile(view.Value.cast::<u64>(), (GetTickCount64() << 8) | 91);
            UnmapViewOfFile(view);
        }
        assert_eq!(channel.sample().unwrap().value, Some(91));
        let mut reader = Reader {
            channel: Some(channel),
            ..Default::default()
        };
        reader.defer_start(Instant::now());
        assert_eq!(reader.sample().unwrap().value, Some(91));
        assert_eq!(reader.failed_starts, 0);
        assert_eq!(reader.retry_at, None);
        drop(reader);
        assert!(Channel::new(&name).unwrap().sample().is_none());
    }

    #[test]
    fn only_the_embedded_sensor_can_be_used_and_it_stays_locked() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("Herdr.CpuSensor.exe");
        std::fs::write(&path, b"incomplete").unwrap();
        assert!(LocalCpu::open_verified(&path, HELPER).is_err());
        let sensor = LocalCpu::prepare(&path, HELPER).unwrap();
        assert_eq!(std::fs::read(&path).unwrap(), HELPER);
        assert!(File::create(&path).is_err());
        assert!(std::fs::remove_file(&path).is_err());
        drop(sensor);
        assert!(LocalCpu::prepare(&path, HELPER).is_ok());
    }
}
