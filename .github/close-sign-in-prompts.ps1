# For the window tests on GitHub's Windows 11 ARM64 machine (windows-11-arm), started hidden before
# them: that image opens a "Microsoft account" window (WWAHost.exe) during them, which takes the
# focus, so the test windows lose the dictated text. This ends every WWAHost.exe while the tests
# run and logs when it appeared, what started it and with which command line, to
# $env:RUNNER_TEMP\sign-in-prompts.log. (GitHub's x64 machine runs Windows Server: no such window.)
$Log = Join-Path $env:RUNNER_TEMP "sign-in-prompts.log"
$Seen = @{}
while ($true) {
    foreach ($P in @(Get-CimInstance Win32_Process -Filter "Name = 'WWAHost.exe'" -ErrorAction SilentlyContinue)) {
        if (-not $Seen.ContainsKey($P.ProcessId)) {
            $Seen[$P.ProcessId] = $true
            $Parent = Get-CimInstance Win32_Process -Filter "ProcessId = $($P.ParentProcessId)" -ErrorAction SilentlyContinue
            $Line = "{0} WWAHost.exe {1}, started by {2} ({3}): {4}" -f (Get-Date -Format "HH:mm:ss.fff"), $P.ProcessId,
                    $(if ($Parent) { $Parent.Name } else { "?" }), $P.ParentProcessId, $P.CommandLine
            Add-Content -Path $Log -Value $Line
        }
        Stop-Process -Id $P.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Milliseconds 200
}
