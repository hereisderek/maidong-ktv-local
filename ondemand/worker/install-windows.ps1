<#
Install the split worker on Windows with an NVIDIA GPU (run in PowerShell, no admin needed).

  .\install-windows.ps1                       # install into C:\maidong-worker, GPU build
  .\install-windows.ps1 -Prefix D:\worker     # another folder
  .\install-windows.ps1 -CudaIndex https://download.pytorch.org/whl/cu126   # another CUDA build of torch
  .\install-windows.ps1 -Listen -OpenFirewall # reachable from other machines (token is always required then)
  .\install-windows.ps1 -Autostart            # start at logon (scheduled task, low priority)

Needs: Python 3.11 or 3.12 (py launcher), ffmpeg on PATH (winget install Gyan.FFmpeg), the NVIDIA driver (nvidia-smi).
Creates: <Prefix>\venv, worker.py, worker.json (profiles; edit it), worker.token, run.ps1.
Then start it with <Prefix>\run.ps1. Not yet tested on a real Windows machine.
#>
param(
  [string]$Prefix = "C:\maidong-worker",
  [string]$PythonVersion = "3.12",
  [string]$CudaIndex = "https://download.pytorch.org/whl/cu128",
  [int]$Port = 8780,
  [switch]$Listen,
  [switch]$OpenFirewall,
  [switch]$Autostart,
  [int]$ReserveCores = 0
)
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

function Need($cmd, $hint) { if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) { throw "$cmd not found. $hint" } }
Need ffmpeg  "Install it with: winget install Gyan.FFmpeg  (then open a new PowerShell)"
Need ffprobe "It ships with ffmpeg."
Need py      "Install Python $PythonVersion from python.org (tick 'py launcher')."
if (-not (Get-Command nvidia-smi -ErrorAction SilentlyContinue) -and -not (Test-Path "C:\Windows\System32\nvidia-smi.exe")) {
  Write-Warning "nvidia-smi not found: the GPU profiles will be marked unavailable and only the CPU ones will run."
}

Write-Host ">> folders and files"
New-Item -ItemType Directory -Force -Path $Prefix, "$Prefix\data", "$Prefix\data\models" | Out-Null
foreach ($f in "worker.py", "bench.py", "sdr.py") { Copy-Item "$here\$f" "$Prefix\$f" -Force }

Write-Host ">> python environment (torch from $CudaIndex)"
$venv = "$Prefix\venv"
if (-not (Test-Path "$venv\Scripts\python.exe")) { & py "-$PythonVersion" -m venv $venv; if ($LASTEXITCODE) { throw "venv failed" } }
$py = "$venv\Scripts\python.exe"
& $py -m pip install --upgrade pip
# torch, torchvision and torchaudio must come from the same index or torchvision fails to load
& $py -m pip install --index-url $CudaIndex torch torchvision torchaudio
if ($LASTEXITCODE) { throw "torch install failed (check -CudaIndex against https://pytorch.org/get-started/locally/)" }
& $py -m pip install "audio-separator[gpu]" demucs audioread
if ($LASTEXITCODE) { throw "audio-separator install failed" }

Write-Host ">> settings"
$conf = "$Prefix\worker.json"
if (-not (Test-Path $conf)) {
  $mdx = "UVR-MDX-NET-Inst_HQ_3.onnx"; $kara = "UVR_MDXNET_KARA_2.onnx"; $rof = "model_bs_roformer_ep_317_sdr_12.9755.ckpt"
  $models = [ordered]@{
    "roformer"    = @{ backend = "audio-separator"; model = $rof;  device = "cuda"; python = $py }
    "mdx-hq"      = @{ backend = "audio-separator"; model = $mdx;  device = "cuda"; python = $py }
    "karaoke"     = @{ backend = "audio-separator"; model = $kara; device = "cuda"; python = $py }
    "mdx-hq-cpu"  = @{ backend = "audio-separator"; model = $mdx;  device = "cpu";  python = $py }
    "karaoke-cpu" = @{ backend = "audio-separator"; model = $kara; device = "cpu";  python = $py }
    "demucs"      = @{ backend = "demucs"; model = "htdemucs"; device = "cuda"; python = $py }
  }
  $cfg = [ordered]@{
    host = $(if ($Listen) { "0.0.0.0" } else { "127.0.0.1" }); port = $Port
    data_dir = "$Prefix\data"; model_dir = "$Prefix\data\models"
    parallel = "auto"; reserve_cores = $ReserveCores; reserve_mem_mb = 2048; reserve_vram_mb = 768; low_priority = $true
    default_model = "best"
    chains = [ordered]@{
      best     = @("roformer", "mdx-hq", "mdx-hq-cpu")
      fast     = @("mdx-hq", "mdx-hq-cpu")
      karaoke  = @("karaoke", "karaoke-cpu")
    }
    models = $models
  }
  $cfg | ConvertTo-Json -Depth 6 | Set-Content -Encoding UTF8 $conf
  Write-Host "created $conf"
} else { Write-Host "kept existing $conf" }

$tokenFile = "$Prefix\worker.token"
if (-not (Test-Path $tokenFile)) {
  $bytes = New-Object byte[] 16
  [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
  ([System.BitConverter]::ToString($bytes) -replace "-", "").ToLower() | Set-Content -NoNewline -Encoding ASCII $tokenFile
  Write-Host "created $tokenFile"
}

@"
# Start the split worker. Token and settings come from worker.token and worker.json.
`$env:WORKER_TOKEN = (Get-Content -Raw "$tokenFile").Trim()
`$env:PYTHONUTF8 = "1"
& "$py" "$Prefix\worker.py" --config "$conf"
"@ | Set-Content -Encoding UTF8 "$Prefix\run.ps1"

if ($OpenFirewall) {
  if (-not $Listen) { Write-Warning "-OpenFirewall without -Listen: the worker only listens on 127.0.0.1." }
  New-NetFirewallRule -DisplayName "Maidong split worker" -Direction Inbound -Protocol TCP -LocalPort $Port -Profile Private -Action Allow | Out-Null
  Write-Host "firewall: allowed TCP $Port on private networks"
}
if ($Autostart) {
  $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Prefix\run.ps1`""
  $trigger = New-ScheduledTaskTrigger -AtLogOn
  $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
  Register-ScheduledTask -TaskName "MaidongSplitWorker" -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
  Write-Host "scheduled task MaidongSplitWorker will start the worker at logon"
}
Write-Host ""
Write-Host "Done. Start it:  powershell -ExecutionPolicy Bypass -File $Prefix\run.ps1"
Write-Host "Server setting: worker address <this PC's IP or 127.0.0.1>:$Port, token in $tokenFile"
Write-Host "Check the GPU and models:  curl http://127.0.0.1:$Port/health"
