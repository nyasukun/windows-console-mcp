# User-session bridge. Only the fixed operations below are accepted on COM1.
Add-Type -AssemblyName System.Windows.Forms
Add-Type -Namespace ConsoleBridge -Name Native -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern uint GetClipboardSequenceNumber();

[System.Runtime.InteropServices.DllImport("shell32.dll", ExactSpelling=true)]
private static extern int SHGetKnownFolderPath(ref System.Guid folder, uint flags,
    System.IntPtr token, out System.IntPtr path);

public static string DownloadsPath() {
    System.Guid downloads = new System.Guid("374DE290-123F-4565-9164-39C4925E467B");
    System.IntPtr path;
    // KF_FLAG_DONT_VERIFY also returns a configured folder before it is created.
    int result = SHGetKnownFolderPath(ref downloads, 0x4000, System.IntPtr.Zero, out path);
    try {
        System.Runtime.InteropServices.Marshal.ThrowExceptionForHR(result);
        return System.Runtime.InteropServices.Marshal.PtrToStringUni(path);
    } finally {
        System.Runtime.InteropServices.Marshal.FreeCoTaskMem(path);
    }
}

// INPUT is a DWORD followed by an aligned union. The largest union member
// is MOUSEINPUT (32 bytes on Win64, 24 bytes on Win32).
[System.Runtime.InteropServices.StructLayout(System.Runtime.InteropServices.LayoutKind.Sequential)]
private struct KeyInput {
    public ushort vk, scan;
    public uint flags, time;
    public System.UIntPtr extra;
}
[System.Runtime.InteropServices.StructLayout(System.Runtime.InteropServices.LayoutKind.Sequential)]
private struct MouseInput {
    public int x, y;
    public uint data, flags, time;
    public System.UIntPtr extra;
}
[System.Runtime.InteropServices.StructLayout(System.Runtime.InteropServices.LayoutKind.Explicit)]
private struct InputData {
    [System.Runtime.InteropServices.FieldOffset(0)] public KeyInput key;
    [System.Runtime.InteropServices.FieldOffset(0)] public MouseInput mouse;
}
private struct Input { public uint type; public InputData data; }
[System.Runtime.InteropServices.DllImport("user32.dll", SetLastError=true)]
private static extern uint SendInput(uint count, Input[] events, int size);

public static void TypeUnicode(string text) {
    if (text.Length == 0) return;
    Input[] events = new Input[text.Length * 2];
    for (int i = 0; i < events.Length; i++) {
        events[i].type = 1;
        events[i].data.key.scan = text[i / 2];
        events[i].data.key.flags = (uint)(4 | (i % 2 == 1 ? 2 : 0));
    }
    if (SendInput((uint)events.Length, events, System.Runtime.InteropServices.Marshal.SizeOf(typeof(Input))) != events.Length)
        throw new System.InvalidOperationException("Windows could not insert the committed text.");
}
'@

function Save-ConsoleDownload($request) {
    $url = $request.url
    $name = $request.name
    $size = $request.size
    if ($url -isnot [string] -or $url -cnotmatch '\Ahttp://10\.(?:7[7-9]|8[0-5])\.0\.4/f/[0-9a-f]{48}\z') {
        throw 'Invalid Windows Console download URL.'
    }
    if ($name -isnot [string] -or [string]::IsNullOrWhiteSpace($name) -or $name.Length -gt 255 -or
        $name -match '[\x00-\x1f\x7f<>:"/\\|?*]' -or $name.EndsWith('.') -or $name.EndsWith(' ') -or
        $name -match '\A(?:CON|PRN|AUX|NUL|COM[0-9\u00b9\u00b2\u00b3]|LPT[0-9\u00b9\u00b2\u00b3]|CONIN\$|CONOUT\$) *(?:\.|\z)') {
        throw 'The filename cannot be saved in Windows.'
    }
    if (($size -isnot [int] -and $size -isnot [long]) -or $size -lt 0) {
        throw 'Invalid Windows Console download size.'
    }

    $directory = [ConsoleBridge.Native]::DownloadsPath()
    [void][IO.Directory]::CreateDirectory($directory)
    $tempPath = [IO.Path]::Combine($directory, ('.console-transfer-' + [guid]::NewGuid().ToString('N') + '.partial'))
    $tempCreated = $false
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $deadline = [TimeSpan]::FromMinutes(28)
    $http = [Net.WebRequest]::Create($url)
    $http.Proxy = $null
    $http.AllowAutoRedirect = $false
    $http.Timeout = 10000
    $http.ReadWriteTimeout = 10000
    try {
        try {
            $response = $http.GetResponse()
            if ($response.StatusCode -ne [Net.HttpStatusCode]::OK -or $response.ContentLength -ne $size) {
                throw 'The download response did not match the staged file.'
            }
            $source = $response.GetResponseStream()
            $file = [IO.File]::Open($tempPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
            $tempCreated = $true
            try {
                $buffer = New-Object byte[] (128 * 1024)
                $received = 0L
                while (($count = $source.Read($buffer, 0, $buffer.Length)) -gt 0) {
                    if ($timer.Elapsed -ge $deadline) { throw 'The Windows Console download timed out.' }
                    if ($count -gt ($size - $received)) { throw 'The file exceeds the staged size.' }
                    $file.Write($buffer, 0, $count)
                    $received += $count
                }
                if ($received -ne $size) { throw 'The file ended before the staged size.' }
            } finally { $file.Dispose() }
        } catch [Net.WebException] {
            throw 'Windows could not download the staged file from Windows Console.'
        } finally { $http.Abort() }

        # A same-directory rename preserves the zone stream along with the file.
        Set-Content -LiteralPath $tempPath -Stream Zone.Identifier -Encoding ASCII -Value "[ZoneTransfer]`r`nZoneId=3" -ErrorAction Stop
        $stem = [IO.Path]::GetFileNameWithoutExtension($name)
        $extension = [IO.Path]::GetExtension($name)
        for ($i = 0; $i -lt 10000; $i++) {
            if ($timer.Elapsed -ge $deadline) { throw 'The Windows Console download timed out.' }
            $candidate = $name
            if ($i -gt 0) { $candidate = "$stem ($i)$extension" }
            $destination = [IO.Path]::Combine($directory, $candidate)
            if ([IO.Directory]::Exists($destination)) { continue }
            try {
                [IO.File]::Move($tempPath, $destination)
                $tempCreated = $false
                return $destination
            } catch {
                $code = $_.Exception.GetBaseException().HResult -band 0xffff
                if ($code -notin 80, 183 -and -not [IO.Directory]::Exists($destination)) { throw }
            }
        }
        throw 'No available filename in Downloads.'
    } finally {
        if ($tempCreated) { [IO.File]::Delete($tempPath) }
    }
}

$port = New-Object System.IO.Ports.SerialPort 'COM1',115200,'None',8,'One'
$port.Handshake = 'None'
$port.WriteTimeout = 15000
try {
    $port.Open()
    while ($true) {
        $line = $port.ReadLine()
        $reply = @{ ok = $false }
        try {
            $req = $line | ConvertFrom-Json -ErrorAction Stop
            $reply.id = $req.id
            switch ($req.op) {
                'ping' { }
                'download' {
                    $bytes = [Convert]::FromBase64String($req.data)
                    if ($bytes.Length -gt 4096) { throw 'Download request exceeds 4 KiB.' }
                    $utf8 = [Text.UTF8Encoding]::new($false, $true)
                    $download = $utf8.GetString($bytes) | ConvertFrom-Json -ErrorAction Stop
                    $port.WriteLine((@{ id = $req.id; pending = $true } | ConvertTo-Json -Compress))
                    $destination = Save-ConsoleDownload $download
                    $reply.data = [Convert]::ToBase64String($utf8.GetBytes($destination))
                }
                'type' {
                    $bytes = [Convert]::FromBase64String($req.data)
                    if ($bytes.Length -gt 65536) { throw 'Text exceeds 64 KiB' }
                    [ConsoleBridge.Native]::TypeUnicode([Text.Encoding]::UTF8.GetString($bytes))
                }
                'paste' {
                    $bytes = [Convert]::FromBase64String($req.data)
                    if ($bytes.Length -gt 65536) { throw 'Text exceeds 64 KiB' }
                    $text = [Text.Encoding]::UTF8.GetString($bytes)
                    if ($text.Length) {
                        [Windows.Forms.Clipboard]::SetText($text.Replace("`r`n","`n").Replace("`n","`r`n"))
                        [Windows.Forms.SendKeys]::SendWait('^v')
                    }
                }
                'clipboard-write' {
                    $bytes = [Convert]::FromBase64String($req.data)
                    if ($bytes.Length -gt 65536) { throw 'Text exceeds 64 KiB' }
                    if ($bytes.Length -eq 0) {
                        [Windows.Forms.Clipboard]::Clear()
                    } else {
                        [Windows.Forms.Clipboard]::SetText([Text.Encoding]::UTF8.GetString($bytes))
                    }
                }
                { $_ -in 'copy', 'clipboard-read' } {
                    if ($_ -eq 'copy') {
                        $before = [ConsoleBridge.Native]::GetClipboardSequenceNumber()
                        [Windows.Forms.SendKeys]::SendWait('^c')
                        for ($i=0; $i -lt 30 -and [ConsoleBridge.Native]::GetClipboardSequenceNumber() -eq $before; $i++) { Start-Sleep -Milliseconds 40 }
                        if ([ConsoleBridge.Native]::GetClipboardSequenceNumber() -eq $before) { throw 'Select text in Windows first' }
                    }
                    $bytes = [Text.Encoding]::UTF8.GetBytes([Windows.Forms.Clipboard]::GetText())
                    if ($bytes.Length -gt 65536) { throw 'Text exceeds 64 KiB' }
                    $reply.data = [Convert]::ToBase64String($bytes)
                }
                default { throw 'Unsupported operation' }
            }
            $reply.ok = $true
        } catch { $reply.error = $_.Exception.Message }
        $port.WriteLine(($reply | ConvertTo-Json -Compress))
    }
} finally { $port.Dispose() }
