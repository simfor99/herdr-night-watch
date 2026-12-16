fn main() {
    println!("cargo:rerun-if-changed=assets/herdr-nachtwaechter.ico");
    if std::env::var("CARGO_CFG_TARGET_OS").ok().as_deref() != Some("windows") {
        return;
    }
    if cfg!(feature = "local-cpu")
        && std::env::var("CARGO_CFG_TARGET_ARCH").as_deref() == Ok("x86_64")
    {
        publish_cpu_sensor();
    }
    let mut resource = winresource::WindowsResource::new();
    resource.set_icon("assets/herdr-nachtwaechter.ico");
    resource.set("ProductName", "Herdr-Nachtwächter");
    resource.set("FileDescription", "Herdr-Nachtwächter");
    resource.set("LegalCopyright", "Copyright (c) Simon Formanowski");
    if std::env::var("CARGO_CFG_TARGET_ENV").ok().as_deref() == Some("gnu") {
        resource.set_windres_path("x86_64-w64-mingw32-windres");
        resource.set_ar_path("x86_64-w64-mingw32-ar");
    }
    resource.compile().expect("embed Windows EXE icon");
}

fn publish_cpu_sensor() {
    use std::{env, path::PathBuf, process::Command};

    for file in [
        "CpuSensor.csproj",
        "Program.cs",
        "packages.lock.json",
        "launcher.rs",
    ] {
        println!("cargo:rerun-if-changed=windows/CpuSensor/{file}");
    }
    println!("cargo:rerun-if-env-changed=DOTNET_HOST_PATH");
    let out = PathBuf::from(env::var_os("OUT_DIR").unwrap());
    let dotnet = env::var_os("DOTNET_HOST_PATH").unwrap_or_else(|| "dotnet".into());
    let result = Command::new(dotnet)
        .args([
            "publish",
            "windows/CpuSensor/CpuSensor.csproj",
            "-c",
            "Release",
            "-p:RestoreLockedMode=true",
            "--artifacts-path",
        ])
        .arg(out.join("sensor-build"))
        .arg("-o")
        .arg(out.join("sensor"))
        .status()
        .expect("install the .NET 10 SDK or build with --no-default-features");
    assert!(result.success(), "publishing the CPU sensor failed");

    // Build the tiny native entry point separately so no managed runtime is
    // loaded until the launcher has constructed the sensor's environment.
    let mut compiler = Command::new(env::var_os("RUSTC").expect("Cargo provides rustc"));
    compiler
        .args(["--edition=2024", "--target"])
        .arg(env::var_os("TARGET").unwrap())
        .args(["-Copt-level=s", "-Cpanic=abort", "-Cstrip=symbols"]);
    if let Some(linker) = env::var_os("RUSTC_LINKER") {
        compiler
            .arg("-C")
            .arg(format!("linker={}", linker.to_string_lossy()));
    }
    let result = compiler
        .args(["windows/CpuSensor/launcher.rs", "-o"])
        .arg(out.join("sensor/Herdr.CpuLauncher.exe"))
        .status()
        .expect("compile the CPU sensor launcher");
    assert!(result.success(), "building the CPU sensor launcher failed");
}
