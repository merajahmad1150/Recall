# Setup.ps1 -- installs everything Recall needs INSIDE its own folder.  (Windows PowerShell 5.1 compatible)
#   - scans what is required / missing and shows it clearly
#   - uv venv  ->  .venv    (Python 3.11 is downloaded by uv into .uv-python, inside this folder)
#   - uv pip install -r requirements.txt
#   - creates .env from .env.example, verifies the install, optionally pre-downloads the meaning-search model
# Every step prints [HH:mm:ss]; on any problem it shows what is wrong, writes an issue report you can paste into the chat,
# and does NOT close the window.
param(
    [string]$Root = '',
    [string]$RequirementsFile = 'requirements.txt',
    [switch]$NoPause,
    [switch]$SkipModels,
    [switch]$Yes,
    [string]$PythonVersion = '3.11'
)

$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $Root) { $Root = Split-Path -Parent $here }
$Root = (Resolve-Path -LiteralPath $Root).Path
. (Join-Path $here 'ps\Common.ps1')
. (Join-Path $here 'ps\Requirements.ps1')

$stamp = (Get-Date).ToString('yyyyMMdd_HHmmss')
$logDir = Join-Path $Root 'logs'
Set-LogFile (Join-Path $logDir ('setup_' + $stamp + '.log'))

function Get-FailureHint {
    param([string]$LogPath)
    $t = ''
    if ($LogPath -and (Test-Path -LiteralPath $LogPath)) { $t = (Get-Content -LiteralPath $LogPath -Raw -ErrorAction SilentlyContinue) }
    if ($t -match 'No matching distribution|Could not find a version|no version of') { return 'A package has no build for this Python / Windows. Send the report so the version pin can be adjusted.' }
    if ($t -match 'WinError 5|Access is denied|PermissionError') { return 'Windows or an antivirus blocked a file. Close other Recall windows, pause the antivirus for this folder, run again.' }
    if ($t -match 'timed out|Connection reset|ConnectionError|dns error|Temporary failure|connection closed') { return 'The network dropped. Check the connection / VPN / proxy and run Setup again (it continues where it stopped).' }
    if ($t -match 'Microsoft Visual C\+\+ 14|error: command .cl\.exe|vcvarsall') { return 'A package tried to compile. Install "Visual C++ Build Tools", or send the report.' }
    if ($t -match 'No space left|not enough space|There is not enough space') { return 'The disk is full. Free space on this drive and run again.' }
    return 'Send the issue report to the chat; the last lines of the log are inside it.'
}

function Stop-Setup {
    param([string]$Step, [string]$Message, [string]$StepLog = $null, [string]$Hint = '')
    if (-not $Hint) { $Hint = Get-FailureHint $StepLog }
    $f = New-IssueReport -Step $Step -Message $Message -ReportDir $logDir -LogFile $(if ($StepLog) { $StepLog } else { $script:LogFile }) -Hint $Hint
    Say 'Setup did NOT finish. Nothing is broken: fix the cause above and run Setup.bat again, it continues from where it stopped.' 'Yellow'
    if (-not $NoPause) { Read-Host 'Press Enter to close this window' | Out-Null }
    exit 1
}

try {
    Say ('Recall setup -- folder: ' + $Root) 'Cyan'
    Say (Get-SystemSummary) 'DarkGray'
    Say ('Log file: ' + $script:LogFile) 'DarkGray'

    # keep EVERYTHING inside the Recall folder (nothing on C:)
    $env:UV_CACHE_DIR = Join-Path $Root '.uv-cache'
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $Root '.uv-python'
    $env:HF_HOME = Join-Path $Root 'models\huggingface'
    $env:TORCH_HOME = Join-Path $Root 'models\torch'
    $env:SENTENCE_TRANSFORMERS_HOME = $env:HF_HOME
    $tmp = Join-Path $Root 'data\temp\tmp'
    foreach ($d in @($env:UV_CACHE_DIR, $env:UV_PYTHON_INSTALL_DIR, $env:HF_HOME, $env:TORCH_HOME, $tmp, $logDir)) {
        if (-not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
    }
    $env:TEMP = $tmp
    $env:TMP = $tmp

    # ---- 1. what is needed / missing ----
    Say-Step '1/6  Checking what Recall needs'
    $items = Get-Requirements -Root $Root
    Show-Requirements $items
    $missing = @($items | Where-Object { $_.Status -eq 'MISSING' })
    foreach ($m in $missing) {
        if ($m.Name -like 'uv*') {
            if ($Yes -or (Read-YesNo 'uv is missing. Install a portable copy inside the Recall folder now?' $true)) {
                if (-not (Install-PortableUv -Root $Root)) { Stop-Setup 'install uv' 'The uv download failed.' $null 'Check the internet connection, or install uv with:  winget install --id astral-sh.uv -e' }
            }
        }
        elseif ($m.Name -like 'Visual C++*') {
            if ($Yes -or (Read-YesNo 'The Visual C++ runtime is missing. Install it with winget now?' $true)) {
                [void](Install-WithWinget -Id 'Microsoft.VCRedist.2015+.x64' -Name 'Visual C++ Runtime' -Root $Root -LogDir $logDir)
            }
        }
    }
    $items = Get-Requirements -Root $Root
    $still = @($items | Where-Object { $_.Status -eq 'MISSING' })
    if ($still.Count -gt 0) {
        Stop-Setup '1/6 requirements' ('Still missing: ' + (($still | ForEach-Object { $_.Name }) -join ', ')) $null (($still | ForEach-Object { $_.Name + ': ' + $_.Fix }) -join '  |  ')
    }
    $uv = Find-Tool $Root 'uv' '.tools\uv\uv.exe'

    # ---- 2. virtual environment ----
    Say-Step '2/6  Creating the Python environment (.venv, Python 3.11)'
    $venvPy = if (Test-OnWindows) { Join-Path $Root '.venv\Scripts\python.exe' } else { Join-Path $Root '.venv/bin/python' }
    if (Test-Path -LiteralPath $venvPy) {
        Say '.venv already exists, keeping it.' 'Green'
    } else {
        $code = Invoke-Logged -Exe $uv -Arguments @('venv', '.venv', '--python', $PythonVersion) -Label 'uv venv .venv' -WorkDir $Root -StepLog (Join-Path $logDir 'step_venv.log')
        if ($code -ne 0) { Stop-Setup '2/6 uv venv' ('uv venv failed with exit code ' + $code) (Join-Path $logDir 'step_venv.log') }
    }

    # ---- 3. packages ----
    Say-Step '3/6  Installing the Python packages (this can take 5-20 minutes the first time)'
    $req = Join-Path $Root $RequirementsFile
    if (-not (Test-Path -LiteralPath $req)) { Stop-Setup '3/6 packages' ('requirements file not found: ' + $req) }
    Say 'A heartbeat line appears every 20 seconds. Downloads of torch and the other packages are large; please wait.' 'DarkGray'
    $code = Invoke-Logged -Exe $uv -Arguments @('pip', 'install', '-r', $req, '--python', $venvPy) -Label 'uv pip install -r requirements.txt' -WorkDir $Root -StepLog (Join-Path $logDir 'step_packages.log')
    if ($code -ne 0) { Stop-Setup '3/6 uv pip install' ('Package installation failed with exit code ' + $code) (Join-Path $logDir 'step_packages.log') }

    # ---- 4. private settings ----
    Say-Step '4/6  Private settings (.env)'
    $envFile = Join-Path $Root '.env'
    if (Test-Path -LiteralPath $envFile) { Say '.env already exists, keeping it.' 'Green' }
    elseif (Test-Path -LiteralPath (Join-Path $Root '.env.example')) {
        Copy-Item -LiteralPath (Join-Path $Root '.env.example') -Destination $envFile
        Say '.env created from .env.example. Keys are optional: you can also paste them in Recall > Settings.' 'Green'
    }

    # ---- 5. verify ----
    Say-Step '5/6  Checking the installation'
    $code = Invoke-Logged -Exe $venvPy -Arguments @((Join-Path $Root 'tools\check_install.py')) -Label 'check_install.py' -WorkDir $Root -StepLog (Join-Path $logDir 'step_check.log')
    $chk = Get-Content -LiteralPath (Join-Path $logDir 'step_check.log') -ErrorAction SilentlyContinue
    foreach ($l in $chk) { Say ('   ' + $l) 'DarkGray' }
    if ($code -ne 0) { Stop-Setup '5/6 check' 'A required package could not be imported (see the MISSING lines above).' (Join-Path $logDir 'step_check.log') 'Run Setup.bat again; if it repeats, paste the report in the chat.' }

    # ---- 6. models ----
    Say-Step '6/6  Models and weights'
    Say 'Model weights are NOT part of the download. They are fetched once, into the models\ folder inside Recall:' 'White'
    Say '   - meaning-search model (about 470 MB): downloads automatically the first time it is needed' 'Gray'
    Say '   - Whisper large-v3 (about 3 GB): downloads only if you transcribe audio / video' 'Gray'
    if (-not $SkipModels) {
        $have = Test-Path -LiteralPath (Join-Path $Root 'models\huggingface\hub\models--sentence-transformers--paraphrase-multilingual-MiniLM-L12-v2')
        if (-not $have) {
            if ($Yes -or (Read-YesNo 'Download the meaning-search model now (about 470 MB)?' $true)) {
                $cmd = "from sentence_transformers import SentenceTransformer; SentenceTransformer('paraphrase-multilingual-MiniLM-L12-v2'); print('model ready')"
                $code = Invoke-Logged -Exe $venvPy -Arguments @('-c', $cmd) -Label 'downloading the meaning-search model' -WorkDir $Root -StepLog (Join-Path $logDir 'step_model.log')
                if ($code -ne 0) { Say 'The model download failed. This is not fatal: Recall will try again on first use.' 'Yellow' }
            }
        } else { Say 'The meaning-search model is already downloaded.' 'Green' }
    }

    Say ''
    Say '================  SETUP COMPLETE  ================' 'Green'
    Say ('Start Recall:   ' + (Join-Path $Root 'Recall.bat')) 'Green'
    Say ('       or run:  cd /d "' + $Root + '" && Recall.bat') 'Green'
    Say 'First thing to do inside Recall: Settings -> paste your Gemini key (optional) and pick a model.' 'Gray'
    if (-not $NoPause) { Read-Host 'Press Enter to close this window' | Out-Null }
    exit 0
}
catch {
    Stop-Setup $script:Step ($_.Exception.Message) $null 'An unexpected error. Paste the report in the chat.'
}
