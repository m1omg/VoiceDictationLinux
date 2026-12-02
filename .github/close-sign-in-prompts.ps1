# For the window tests on GitHub's Windows 11 ARM64 machine (windows-11-arm), started hidden before
# them. That image opens a "Microsoft account" window (WWAHost.exe) and the taskbar's Search
# (SearchHost.exe) during them, which take the focus, so the test windows lose the dictated text.
# (GitHub's x64 machine runs Windows Server: no such windows.) This ends them whenever they have
# the focus or WWAHost.exe starts, and logs to $env:RUNNER_TEMP\sign-in-prompts.log every change
# of the focused window and every WWAHost.exe with what started it.
Add-Type -Namespace Ci -Name User32 -MemberDefinition @'
[DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
[DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint processId);
[DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr hWnd, System.Text.StringBuilder text, int count);
'@
$Log = Join-Path $env:RUNNER_TEMP "sign-in-prompts.log"
function Write-Log([string]$Text) { Add-Content -Path $Log -Value ("{0} {1}" -f (Get-Date -Format "HH:mm:ss.fff"), $Text) }
$Seen = @{}
$Last = ""
while ($true) {
    foreach ($P in @(Get-CimInstance Win32_Process -Filter "Name = 'WWAHost.exe'" -ErrorAction SilentlyContinue)) {
        if (-not $Seen.ContainsKey($P.ProcessId)) {
            $Seen[$P.ProcessId] = $true
            $Parent = Get-CimInstance Win32_Process -Filter "ProcessId = $($P.ParentProcessId)" -ErrorAction SilentlyContinue
            Write-Log ("WWAHost.exe {0} started by {1} ({2}): {3}" -f $P.ProcessId, $(if ($Parent) { $Parent.Name } else { "?" }),
                       $P.ParentProcessId, $P.CommandLine)
        }
        Stop-Process -Id $P.ProcessId -Force -ErrorAction SilentlyContinue
    }
    $Window = [Ci.User32]::GetForegroundWindow()
    $Owner = [uint32]0
    [void][Ci.User32]::GetWindowThreadProcessId($Window, [ref]$Owner)
    $Title = New-Object System.Text.StringBuilder 200
    [void][Ci.User32]::GetWindowText($Window, $Title, 200)
    $Name = (Get-Process -Id $Owner -ErrorAction SilentlyContinue).ProcessName
    $Now = "{0} {1} '{2}'" -f $Name, $Owner, $Title
    if ($Now -ne $Last) {
        Write-Log "focus: $Now"
        $Last = $Now
    }
    if ($Name -in @("WWAHost", "SearchHost")) {
        Stop-Process -Id $Owner -Force -ErrorAction SilentlyContinue
        Write-Log "ended $Name $Owner, which had the focus"
    }
    Start-Sleep -Milliseconds 200
}
