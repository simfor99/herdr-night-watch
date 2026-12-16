using System;
using System.Diagnostics;
using System.IO;
using System.IO.MemoryMappedFiles;
using System.Linq;
using System.Runtime.InteropServices;
using System.Threading;
using LibreHardwareMonitor.Hardware;
using LibreHardwareMonitor.PawnIo;

[assembly: System.Runtime.Versioning.SupportedOSPlatform("windows")]

// The live window owns this session-local mapping. The elevated task never
// accepts a command or a path from the reader and never keeps it alive.
const string ChannelName = "Herdr.NightWatch.Cpu.v1";
const string Channel = @"Local\" + ChannelName;
if (args.Length != 1 || args[0] != "--serve")
    return 1;

static int Priority(string name) => name switch
{
    "Core (Tctl/Tdie)" => 3,
    "CPU Package" => 2,
    "Core (Tdie)" => 1,
    _ => 0
};

static byte Temperature(IHardware cpu)
{
    cpu.Update();
    int best = -1;
    float value = 0;
    foreach (var sensor in cpu.Sensors)
    {
        if (sensor.SensorType != SensorType.Temperature ||
            sensor.Value is not float t || t is not (>= 1 and <= 150))
            continue;

        int rank = Priority(sensor.Name);
        if (rank > best || (rank == best && t > value))
        {
            value = t;
            best = rank;
        }
    }
    return (byte)MathF.Round(value, MidpointRounding.AwayFromZero);
}

try
{
    if (!PawnIo.IsInstalled)
        return 2;

    var computer = new Computer { IsCpuEnabled = true };
    try
    {
        computer.Open();
        var cpu = computer.Hardware.FirstOrDefault(h => h.HardwareType == HardwareType.Cpu);
        if (cpu == null)
            return 3;

        int misses = 0;
        while (true)
        {
            // A single aligned 64-bit store on x64 publishes time and temperature
            // together. Close before sleeping so a closed window frees the map.
            MemoryMappedFile map;
            try
            {
                // Request CopyOnWrite (SECTION_QUERY) alongside Write so NtQuerySection can validate the opened handle.
                map = MemoryMappedFile.OpenExisting(
                    Channel,
                    MemoryMappedFileRights.Write | MemoryMappedFileRights.CopyOnWrite);
            }
            catch (FileNotFoundException)
            {
                return 0; // No consumer remains in this session.
            }
            using (map)
            {
                ChannelGuard.VerifySection(map.SafeMemoryMappedFileHandle, ChannelName);
                using (var view = map.CreateViewAccessor(0, 8, MemoryMappedFileAccess.Write))
                {
                    long start = Environment.TickCount64;
                    byte temp = Temperature(cpu);
                    view.Write(0, (start << 8) | temp);
                    misses = temp == 0 ? misses + 1 : 0;
                }
            }
            if (misses >= 3)
                return 3;
            Thread.Sleep(TimeSpan.FromSeconds(10));
        }
    }
    finally
    {
        computer.Close();
    }
}
catch (Exception)
{
    return 4;
}

internal static class ChannelGuard
{
    private const int ObjectNameInformation = 1;
    private const int SectionBasicInformation = 0;
    private const int StatusSuccess = 0;
    private const int StatusInfoLengthMismatch = unchecked((int)0xC0000004);
    private const int StatusBufferOverflow = unchecked((int)0x80000005);
    private const int StatusBufferTooSmall = unchecked((int)0xC0000023);
    private const int MaxObjectNameBufferBytes = 65536;
    private const uint SecCommit = 0x08000000;
    private const long MinimumSectionBytes = 8;

    [StructLayout(LayoutKind.Sequential)]
    private struct UnicodeString
    {
        public ushort Length;
        public ushort MaximumLength;
        public IntPtr Buffer;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct SectionBasicInfo
    {
        public IntPtr BaseAddress;
        public uint AllocationAttributes;
        public long MaximumSize;
    }

    [DllImport("ntdll.dll")]
    private static extern int NtQueryObject(
        SafeHandle handle,
        int objectInformationClass,
        IntPtr objectInformation,
        int objectInformationLength,
        out int returnLength);

    [DllImport("ntdll.dll")]
    private static extern int NtQuerySection(
        SafeHandle sectionHandle,
        int sectionInformationClass,
        out SectionBasicInfo sectionInformation,
        nuint sectionInformationLength,
        out nuint returnLength);

    internal static void VerifySection(SafeHandle handle, string channelName)
    {
        int sessionId = Process.GetCurrentProcess().SessionId;
        if (sessionId < 0)
            throw new InvalidOperationException("Unexpected session ID.");

        string? actualName = QueryObjectName(handle);
        if (!IsValidObjectName(actualName, sessionId, channelName))
            throw new UnauthorizedAccessException("Unexpected section object path.");

        int status = NtQuerySection(
            handle,
            SectionBasicInformation,
            out SectionBasicInfo info,
            (nuint)Marshal.SizeOf<SectionBasicInfo>(),
            out nuint returnLength);

        if (status != StatusSuccess ||
            returnLength != (nuint)Marshal.SizeOf<SectionBasicInfo>() ||
            !IsValidSectionInfo(info.AllocationAttributes, info.MaximumSize))
        {
            throw new UnauthorizedAccessException("Unexpected section backing or size.");
        }
    }

    internal static bool IsValidObjectName(string? actualName, int sessionId, string channelName)
    {
        if (sessionId < 0 || string.IsNullOrEmpty(actualName))
            return false;
        string expectedName = $@"\Sessions\{sessionId}\BaseNamedObjects\{channelName}";
        return string.Equals(actualName, expectedName, StringComparison.Ordinal);
    }

    internal static bool IsValidSectionInfo(uint allocationAttributes, long maximumSize) =>
        allocationAttributes == SecCommit && maximumSize >= MinimumSectionBytes;

    private static string? QueryObjectName(SafeHandle handle)
    {
        int size = 512;
        for (int attempt = 0; attempt < 2; attempt++)
        {
            IntPtr buffer = Marshal.AllocHGlobal(size);
            try
            {
                int status = NtQueryObject(handle, ObjectNameInformation, buffer, size, out int returnLength);
                if (status == StatusSuccess)
                {
                    var name = Marshal.PtrToStructure<UnicodeString>(buffer);
                    if (name.Length == 0 || (name.Length & 1) != 0 || name.Buffer == IntPtr.Zero)
                        return null;

                    long bufferStart = buffer.ToInt64();
                    long bufferEnd = bufferStart + size;
                    long stringStart = name.Buffer.ToInt64();
                    long stringEnd = stringStart + name.Length;
                    if (stringStart < bufferStart + Marshal.SizeOf<UnicodeString>() || stringEnd > bufferEnd)
                        return null;

                    return Marshal.PtrToStringUni(name.Buffer, name.Length / 2);
                }

                if ((status == StatusInfoLengthMismatch ||
                     status == StatusBufferOverflow ||
                     status == StatusBufferTooSmall) &&
                    returnLength > size &&
                    returnLength <= MaxObjectNameBufferBytes)
                {
                    size = returnLength;
                    continue;
                }

                throw new UnauthorizedAccessException("Unable to resolve section object path.");
            }
            finally
            {
                Marshal.FreeHGlobal(buffer);
            }
        }

        throw new UnauthorizedAccessException("Unable to resolve section object path.");
    }
}
