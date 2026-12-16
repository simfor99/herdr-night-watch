//! CPU temperature samples use an eight-byte page in the Windows session.
use super::{CPU_TEMPERATURE_STALE_AFTER, CpuTemperatureUpdate, wide};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use windows_sys::Win32::Foundation::{CloseHandle, HANDLE};
use windows_sys::Win32::System::Memory::{
    FILE_MAP_READ, MapViewOfFile, OpenFileMappingW, UnmapViewOfFile,
};
use windows_sys::Win32::System::SystemInformation::GetTickCount64;

const CHANNEL: &str = r"Local\Herdr.NightWatch.Cpu.v1";

struct Channel(HANDLE);

impl Channel {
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
}

impl Reader {
    pub(super) fn attach(&mut self) {
        if self.channel.is_none() {
            let handle = unsafe { OpenFileMappingW(FILE_MAP_READ, 0, wide(CHANNEL).as_ptr()) };
            if !handle.is_null() {
                self.channel = Some(Channel(handle));
            }
        }
    }

    pub(super) fn read(&mut self, cancelled: &AtomicBool) -> Option<CpuTemperatureUpdate> {
        if cancelled.load(Ordering::Acquire) {
            return None;
        }
        self.attach();
        self.channel.as_ref()?.sample()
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
}
