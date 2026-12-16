//! Native entry point for the CPU task. Do not initialize a managed runtime
//! until the child has its own environment.
#![cfg_attr(not(test), windows_subsystem = "windows")]

use std::ffi::OsString;
use std::io;
use std::os::windows::{ffi::OsStringExt, fs::MetadataExt, process::CommandExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

#[link(name = "kernel32")]
unsafe extern "system" {
    fn GetSystemWindowsDirectoryW(buffer: *mut u16, size: u32) -> u32;
}

fn system_windows_directory() -> io::Result<PathBuf> {
    let mut buffer = [0u16; 260];
    // SAFETY: the length is in UTF-16 code units and the buffer is writable.
    let len = unsafe { GetSystemWindowsDirectoryW(buffer.as_mut_ptr(), buffer.len() as u32) };
    if len == 0 {
        return Err(io::Error::last_os_error());
    }
    if len as usize >= buffer.len() {
        return Err(io::ErrorKind::InvalidData.into());
    }
    Ok(PathBuf::from(OsString::from_wide(&buffer[..len as usize])))
}

fn isolated(command: &mut Command, install: &Path) -> io::Result<()> {
    let windows = system_windows_directory()?;
    let programs = install.parent().ok_or(io::ErrorKind::InvalidInput)?;
    if !windows.is_absolute() || !programs.is_absolute() {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    // The task binds the executable and its parent directory under Program
    // Files. Neither the child path nor its runtime comes from the user's PATH.
    command
        .current_dir(install)
        .env_clear()
        .env("SystemRoot", &windows)
        .env("WINDIR", &windows)
        .env("PATH", windows.join("System32"))
        .env("ProgramFiles", programs)
        .env("DOTNET_EnableDiagnostics", "0")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    Ok(())
}

fn sensor_command(launcher: &Path) -> io::Result<Command> {
    let install = launcher.parent().ok_or(io::ErrorKind::InvalidInput)?;
    let sensor = install.join("Herdr.CpuSensor.exe");
    const REPARSE_POINT: u32 = 0x0400;
    for path in [install, launcher, &sensor] {
        if path.symlink_metadata()?.file_attributes() & REPARSE_POINT != 0 {
            return Err(io::ErrorKind::PermissionDenied.into());
        }
    }
    let mut command = Command::new(sensor);
    command.arg("--serve");
    isolated(&mut command, install)?;
    Ok(command)
}

#[cfg(not(test))]
fn main() {
    if std::env::args_os().skip(1).ne(["--serve"]) {
        std::process::exit(1);
    }
    let result = std::env::current_exe()
        .and_then(|path| sensor_command(&path))
        .and_then(|mut command| command.status());
    std::process::exit(result.ok().and_then(|exit| exit.code()).unwrap_or(1));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_adjacent_sensor_can_be_started() {
        let dir = tempfile::tempdir().unwrap();
        let launcher = dir.path().join("Herdr.CpuLauncher.exe");
        let sensor = dir.path().join("Herdr.CpuSensor.exe");
        std::fs::write(&launcher, []).unwrap();
        assert!(sensor_command(&launcher).is_err());
        std::fs::write(&sensor, []).unwrap();
        let command = sensor_command(&launcher).unwrap();
        assert_eq!(command.get_program(), sensor.as_os_str());
        assert_eq!(command.get_current_dir(), Some(dir.path()));
        assert!(command.get_args().eq(["--serve"]));
        assert_eq!(command.get_envs().count(), 5);
        assert!(
            command
                .get_envs()
                .any(|(k, v)| k == "DOTNET_EnableDiagnostics" && v == Some("0".as_ref()))
        );
    }

    #[test]
    fn child_does_not_inherit_the_parent_environment() {
        // Re-run this test in a child process. Never touch the installed task
        // or modify process-wide environment variables in a parallel test.
        if std::env::var_os("HERDR_ISOLATION_CHILD").is_some() {
            assert!(std::env::var_os("HERDR_PARENT_MARKER").is_none());
            assert!(std::env::var_os("USERPROFILE").is_none());
            let windows = system_windows_directory().unwrap();
            assert_eq!(std::env::var_os("SystemRoot").unwrap(), windows);
            assert_eq!(std::env::var_os("PATH").unwrap(), windows.join("System32"));
            assert_eq!(
                std::env::var_os("DOTNET_EnableDiagnostics").as_deref(),
                Some(std::ffi::OsStr::new("0"))
            );
            return;
        }
        let exe = std::env::current_exe().unwrap();
        let mut probe = Command::new(&exe);
        probe.env("HERDR_PARENT_MARKER", "present");
        isolated(&mut probe, exe.parent().unwrap()).unwrap();
        let result = probe
            .stdout(Stdio::piped())
            .env("HERDR_ISOLATION_CHILD", "1")
            .args([
                "--exact",
                "cpu_launcher::tests::child_does_not_inherit_the_parent_environment",
            ])
            .output()
            .unwrap();
        assert!(result.status.success());
        assert!(String::from_utf8_lossy(&result.stdout).contains("1 passed"));
    }
}
