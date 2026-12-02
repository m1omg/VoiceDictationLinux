# Builds CTranslate2, the engine that runs the speech models, for Windows on ARM64 (Snapdragon and other
# ARM64 PCs): its project publishes no such build. .github/workflows/ctranslate2-windows-arm64.yml runs
# this, tests dictation with the wheel and publishes it as a release, which install.ps1 downloads
# (pinned by its SHA-256).
#
#   pwsh packaging/windows-arm64/build-ctranslate2.ps1 [-Out dist] [-Work build-ct2]
#
# Needs an ARM64 Windows PC with Visual Studio 2022 (C++ ARM64 build tools), LLVM (clang-cl), CMake,
# Ninja and git, as on GitHub's windows-11-arm machines.
# - The version is requirements.txt's ctranslate2 (its commit is pinned below); the Python version and
#   uv are install.ps1's, so the wheel fits the private Python that the installer sets up.
# - clang-cl, not MSVC's cl: Ruy's ARM64 matrix code is GCC-style inline assembly behind __aarch64__,
#   which cl doesn't define; with cl, Ruy falls back to plain C++, many times slower.
# - Ruy does the matrix products, int8 and float32; no OpenBLAS, no MKL (x86 only) and no OpenMP
#   (CTranslate2 then uses its own thread pool), as in CTranslate2's macOS ARM64 wheels.
# - Ruy's copy of cpuinfo predates Windows on ARM64: with it, Ruy can't see the dot-product instructions
#   (ARMv8.2: every Snapdragon X) and uses its slower int8 code. A newer cpuinfo is pinned below.
# - ctranslate2-windows-arm64.patch: CTranslate2's CMake looks for "arm64" or "aarch64", but CMake
#   calls this processor "ARM64" on Windows. Without OpenMP, CTranslate2 and Ruy keep a thread pool in
#   a thread_local object per calling thread; on Windows such an object is destroyed under the loader
#   lock when its thread ends, and joining the pool's threads there deadlocks (they need the lock to
#   exit): freeing a model hung for good. The worker threads now free their pools before they end.
# - The Visual C++ runtime (msvcp140.dll) goes into the wheel: a fresh Windows may lack it, and, unlike
#   on x64, onnxruntime's ARM64 wheel brings no copy. _DISABLE_CONSTEXPR_MUTEX_CONSTRUCTOR keeps the
#   code working with an older msvcp140.dll that another program may have loaded first.
param([string]$Out = "dist", [string]$Work = "build-ct2")

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$Repo = (Resolve-Path "$PSScriptRoot\..\..").Path
$Commits = @{ "4.8.2" = "d44d2d069eb88c7b7804da864c10c201501cb4a9" }  # OpenNMT/CTranslate2, tag v<version>
$CpuinfoCommit = "fd8b912165dfffccb4f652610a0a19afc51d98ee"  # pytorch/cpuinfo, 2026-11-19

function Invoke-Checked([scriptblock]$Command) {
    & $Command
    if ($LASTEXITCODE -ne 0) { throw "failed (exit code $LASTEXITCODE): $Command" }
}
function Get-Pin([string]$File, [string]$Pattern) {
    $Match = Select-String -Path (Join-Path $Repo $File) -Pattern $Pattern | Select-Object -First 1
    if (-not $Match) { throw "$Pattern not found in $File" }
    return $Match.Matches[0].Groups[1].Value
}

$Version = Get-Pin "requirements.txt" '^ctranslate2==([0-9.]+)'
$Python = Get-Pin "install.ps1" '^\$Python = "([0-9.]+)"'
$UvVersion = Get-Pin "install.ps1" '^\$UvVersion = "([0-9.]+)"'
$Commit = $Commits[$Version]
if (-not $Commit) { throw "No commit pinned for CTranslate2 ${Version}: add it to `$Commits" }
New-Item -ItemType Directory -Force -Path $Work, $Out | Out-Null
$Work = (Resolve-Path $Work).Path
$Out = (Resolve-Path $Out).Path
$Src = "$Work\CTranslate2"
$Build = "$Work\build"
$Install = "$Work\install"

Write-Host "== Visual Studio's ARM64 C++ tools"
$Vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
$Vs = & $Vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.ARM64 -property installationPath
if (-not $Vs) { throw "Visual Studio with the C++ ARM64 build tools was not found" }
$HostArch = if ($env:PROCESSOR_ARCHITECTURE -eq "ARM64") { "arm64" } else { "x64_arm64" }
Set-Content -Encoding ASCII -Path "$Work\vcvars.cmd" -Value "@call `"$Vs\VC\Auxiliary\Build\vcvarsall.bat`" $HostArch >nul`r`n@set"
foreach ($Line in (& cmd.exe /d /c "$Work\vcvars.cmd")) {
    if ($Line -match '^([^=]+)=(.*)$') { [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2]) }
}
if (-not $env:VCToolsRedistDir) { throw "vcvarsall.bat $HostArch failed" }
$Llvm = "$env:ProgramFiles\LLVM\bin"
if (Test-Path "$Llvm\clang-cl.exe") { $env:PATH = "$Llvm;$env:PATH" }
Invoke-Checked { clang-cl --version }

Write-Host "== CTranslate2 $Version ($Commit), Ruy, cpuinfo $CpuinfoCommit"
if (-not (Test-Path "$Src\.git")) {
    Invoke-Checked { git -c advice.detachedHead=false -c core.autocrlf=false clone --quiet --depth 1 --branch "v$Version" https://github.com/OpenNMT/CTranslate2.git $Src }
}
if ((git -C $Src rev-parse HEAD) -ne $Commit) { throw "tag v$Version is not commit $Commit" }
Invoke-Checked { git -C $Src submodule update --init --depth 1 third_party/ruy third_party/spdlog }
$Cpuinfo = "$Src\third_party\ruy\third_party\cpuinfo"
if (-not (Test-Path "$Cpuinfo\.git")) {
    Invoke-Checked { git init --quiet $Cpuinfo }
    Invoke-Checked { git -C $Cpuinfo fetch --quiet --depth 1 https://github.com/pytorch/cpuinfo.git $CpuinfoCommit }
    Invoke-Checked { git -C $Cpuinfo -c advice.detachedHead=false checkout --quiet FETCH_HEAD }
}
# (LF line endings, whatever git did to the patch on checkout; skipped when a second run finds it applied)
[IO.File]::WriteAllText("$Work\ct2.patch", [IO.File]::ReadAllText("$PSScriptRoot\ctranslate2-windows-arm64.patch").Replace("`r`n", "`n"))
git -C $Src apply --reverse --check "$Work\ct2.patch" 2>$null
if ($LASTEXITCODE -ne 0) { Invoke-Checked { git -C $Src apply "$Work\ct2.patch" } }

Write-Host "== The library (clang-cl)"
$env:CFLAGS = "/D_DISABLE_CONSTEXPR_MUTEX_CONSTRUCTOR"
$env:CXXFLAGS = $env:CFLAGS
Invoke-Checked {  # (quoted: PowerShell splits an unquoted -DX=3.5 at the dot)
    cmake -S $Src -B $Build -G Ninja "-DCMAKE_BUILD_TYPE=Release" "-DCMAKE_POLICY_VERSION_MINIMUM=3.5" `
        "-DCMAKE_C_COMPILER=clang-cl" "-DCMAKE_CXX_COMPILER=clang-cl" `
        "-DCMAKE_C_COMPILER_TARGET=aarch64-pc-windows-msvc" "-DCMAKE_CXX_COMPILER_TARGET=aarch64-pc-windows-msvc" `
        "-DCMAKE_INSTALL_PREFIX=$Install" `
        "-DBUILD_CLI=OFF" "-DWITH_MKL=OFF" "-DWITH_DNNL=OFF" "-DWITH_RUY=ON" "-DOPENMP_RUNTIME=NONE"
}
# configure_file() writes the NEON kernels only for an ARM64 build.
if (-not (Test-Path "$Build\kernels_neon.cc")) { throw "CMake did not take this for an ARM64 build" }
Invoke-Checked { cmake --build $Build --parallel }
Invoke-Checked { cmake --install $Build }
# Ruy picks its int8 code by what cpuinfo finds: "dot product" here means the fast one.
Invoke-Checked { cmake --build $Build --target isa-info }
& (Get-ChildItem -Recurse -Path $Build -Filter isa-info.exe | Select-Object -First 1).FullName | Select-String -Pattern "dot|i8mm|NEON|ARM"

$Dll = "$Install\bin\ctranslate2.dll"
$Deps = @(& dumpbin /nologo /dependents $Dll | ForEach-Object { $_.Trim() } | Where-Object { $_ -match '^\S+\.dll$' })
Write-Host ("ctranslate2.dll needs: " + ($Deps -join ", "))
$Package = "$Src\python\ctranslate2"
Copy-Item -Force $Dll $Package
$Crt = Get-ChildItem -Directory "$env:VCToolsRedistDir\arm64" -Filter "Microsoft.VC*.CRT" | Select-Object -First 1
foreach ($Dep in ($Deps | Where-Object { $_ -match '^msvcp140' })) {
    Copy-Item -Force (Join-Path $Crt.FullName $Dep.ToLower()) $Package
}
# The licenses of the code compiled into ctranslate2.dll go into the wheel, as they ask.
$Licenses = foreach ($Part in @(@("CTranslate2", "LICENSE"), @("Ruy", "third_party\ruy\LICENSE"),
                                @("cpuinfo", "third_party\ruy\third_party\cpuinfo\LICENSE"),
                                @("spdlog", "third_party\spdlog\LICENSE"))) {
    "==== $($Part[0]) ====`r`n`r`n" + [IO.File]::ReadAllText("$Src\$($Part[1])")
}
$Licenses += "==== msvcp140*.dll ====`r`n`r`nMicrosoft Visual C++ runtime, redistributed under the Visual Studio license terms.`r`n"
[IO.File]::WriteAllText("$Package\LICENSES.txt", ($Licenses -join "`r`n"))  # (the patch adds it to setup.py)

Write-Host "== uv $UvVersion and Python $Python"
$PythonRequest = "cpython-$Python-windows-aarch64-none"  # (uv would take the x64 one: emulated)
$Uv = "$Work\uv\uv.exe"
if (-not (Test-Path $Uv)) {
    $Url = "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-aarch64-pc-windows-msvc.zip"
    Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile "$Work\uv.zip"
    Invoke-WebRequest -UseBasicParsing -Uri "$Url.sha256" -OutFile "$Work\uv.zip.sha256"
    $Expected = ((Get-Content -Raw "$Work\uv.zip.sha256").Trim() -split "\s+")[0]
    if ((Get-FileHash -Algorithm SHA256 "$Work\uv.zip").Hash -ne $Expected.ToUpper()) { throw "uv download: checksum mismatch" }
    Expand-Archive -Force -Path "$Work\uv.zip" -DestinationPath "$Work\uv"
}
$env:UV_PYTHON_PREFERENCE = "only-managed"
$env:UV_PYTHON_INSTALL_DIR = "$Work\python"
$env:UV_CACHE_DIR = "$Work\uv-cache"
$env:UV_NO_CONFIG = "1"

Write-Host "== The wheel (MSVC's cl for the Python module, which only calls the library)"
Copy-Item -Force "$Src\README.md" "$Src\python\"
$env:CTRANSLATE2_ROOT = $Install
$env:DISTUTILS_USE_SDK = "1"  # setuptools takes cl.exe from this environment
$env:CL = "/D_DISABLE_CONSTEXPR_MUTEX_CONSTRUCTOR"
Invoke-Checked { & $Uv build --wheel --python $PythonRequest --out-dir $Out "$Src\python" }
Remove-Item Env:CL

Write-Host "== Check: Whisper tiny transcribes in int8 and float32, and is freed again (that hung before)"
$Wheel = Get-ChildItem "$Out\ctranslate2-$Version-*-win_arm64.whl" | Select-Object -First 1
if (-not $Wheel) { throw "no win_arm64 wheel in $Out" }
Invoke-Checked { & $Uv venv --quiet --python $PythonRequest "$Work\venv" }
Invoke-Checked { & $Uv pip install --quiet --only-binary :all: --python "$Work\venv\Scripts\python.exe" $Wheel.FullName faster-whisper }
Set-Content -Encoding ASCII -Path "$Work\check.py" -Value @'
import time
import ctranslate2
import numpy as np
from faster_whisper import WhisperModel
from huggingface_hub import snapshot_download

tiny = snapshot_download("Systran/faster-whisper-tiny")  # (as dictation does: faster-whisper's own may fail)
types = ctranslate2.get_supported_compute_types("cpu")
print("ctranslate2", ctranslate2.__version__, sorted(types), flush=True)
assert "int8" in types and "float32" in types
noise = np.random.default_rng(0).standard_normal(5 * 16000).astype(np.float32) * 0.01
for compute_type in ("int8", "float32"):
    started = time.monotonic()
    model = WhisperModel(tiny, device="cpu", compute_type=compute_type, cpu_threads=4)
    list(model.transcribe(noise, language="en", beam_size=2, max_new_tokens=16)[0])
    del model  # (joins CTranslate2's worker thread)
    print(f"{compute_type}: loaded, transcribed and freed in {time.monotonic() - started:.1f} s", flush=True)
'@
$env:HF_HOME = "$Work\hf"
$Proc = Start-Process -PassThru -NoNewWindow -FilePath "$Work\venv\Scripts\python.exe" -ArgumentList "$Work\check.py"
$null = $Proc.Handle  # (or PowerShell may not report its exit code)
if (-not $Proc.WaitForExit(600000)) { $Proc.Kill(); throw "the check hung for 10 minutes" }
if ($Proc.ExitCode -ne 0) { throw "the check failed (exit code $($Proc.ExitCode))" }
Write-Host ("{0}  {1}" -f (Get-FileHash -Algorithm SHA256 $Wheel.FullName).Hash.ToLower(), $Wheel.Name)
