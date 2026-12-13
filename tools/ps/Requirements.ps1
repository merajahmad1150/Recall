# Requirements.ps1 -- scans what Recall needs and shows clearly what is missing.  (Windows PowerShell 5.1 compatible)
# Needs Common.ps1 to be loaded first.

function New-Req {
    param([string]$Name, [string]$Needed, [string]$Status, [string]$Detail, [bool]$Required, [string]$Fix = '')
    return New-Object PSObject -Property @{ Name = $Name; Needed = $Needed; Status = $Status; Detail = $Detail; Required = $Required; Fix = $Fix }
}

function Find-Tool {
    param([string]$Root, [string]$Exe, [string]$LocalRel = '')
    if ($LocalRel) {
        $p = Join-Path $Root $LocalRel
        if (Test-Path -LiteralPath $p) { return $p }
    }
    $c = Get-Command $Exe -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    return $null
}

function Test-Internet {
    param([string]$Url)
    try {
        $r = Invoke-WebRequest -Uri $Url -Method Head -UseBasicParsing -TimeoutSec 12 -ErrorAction Stop
        return $true
    } catch { return $false }
}

function Get-Requirements {
    param([string]$Root)
    $list = @()

    # --- system ---
    $psv = $PSVersionTable.PSVersion
    $okPs = ($psv.Major -gt 5) -or (($psv.Major -eq 5) -and ($psv.Minor -ge 1))
    $list += New-Req 'PowerShell' 'running the installer' $(if ($okPs) { 'OK' } else { 'MISSING' }) ("version $psv") $true 'Update Windows PowerShell to 5.1 or newer.'

    $drive = $null
    try { $drive = (Get-Item -LiteralPath $Root -ErrorAction Stop).PSDrive } catch { }
    if (-not $drive) { try { $drive = Get-PSDrive ($Root.Substring(0, 1)) -ErrorAction Stop } catch { } }
    if ($drive) {
        $gb = [math]::Round($drive.Free / 1GB, 1)
        $list += New-Req ('Disk space on ' + $drive.Name + ':') 'Python packages, models, your library' $(if ($gb -ge 8) { 'OK' } else { 'MISSING' }) ("$gb GB free (about 8 GB needed; more for your library)") $true 'Free some space or choose another drive.'
    }

    $net = (Test-Internet 'https://github.com') -and (Test-Internet 'https://pypi.org')
    $list += New-Req 'Internet (github.com, pypi.org)' 'downloading Recall and its packages' $(if ($net) { 'OK' } else { 'MISSING' }) $(if ($net) { 'reachable' } else { 'not reachable (proxy, firewall, offline?)' }) $true 'Check the connection, VPN or proxy, then run again.'

    # --- programs ---
    $uv = Find-Tool $Root 'uv' '.tools\uv\uv.exe'
    $list += New-Req 'uv (Astral)' 'creates the Python environment and installs packages' $(if ($uv) { 'OK' } else { 'MISSING' }) $(if ($uv) { $uv } else { 'not found' }) $true 'The installer can put a portable copy inside the Recall folder, or:  winget install --id astral-sh.uv -e'

    $py = $null
    if (Test-Path -LiteralPath (Join-Path $Root '.uv-python')) { $py = 'uv-managed Python in .uv-python' }
    $list += New-Req 'Python 3.11' 'runs Recall' $(if ($py) { 'OK' } else { 'WILL DOWNLOAD' }) $(if ($py) { $py } else { 'uv downloads Python 3.11 into the Recall folder (about 30 MB)' }) $false ''

    $vc = $false
    if (Test-OnWindows) {
        try { $vc = ((Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64' -ErrorAction Stop).Installed -eq 1) } catch { $vc = $false }
    } else { $vc = $true }
    $list += New-Req 'Visual C++ Runtime 2015-2022 (x64)' 'torch / Whisper need it to start' $(if ($vc) { 'OK' } else { 'MISSING' }) $(if ($vc) { 'installed' } else { 'not installed' }) $true 'winget install --id Microsoft.VCRedist.2015+.x64 -e'

    $git = Find-Tool $Root 'git'
    $list += New-Req 'Git' 'only for publishing / updating with git' $(if ($git) { 'OK' } else { 'OPTIONAL' }) $(if ($git) { $git } else { 'not found (not needed to run Recall)' }) $false 'winget install --id Git.Git -e'

    $ff = Find-Tool $Root 'ffmpeg'
    $list += New-Req 'FFmpeg' 'importing / transcribing audio and video' $(if ($ff) { 'OK' } else { 'OPTIONAL' }) $(if ($ff) { $ff } else { 'not found (audio / video import will not work)' }) $false 'winget install --id Gyan.FFmpeg -e'

    $ts = Find-Tool $Root 'tesseract'
    $list += New-Req 'Tesseract OCR' 'fallback OCR when no Gemini key is set' $(if ($ts) { 'OK' } else { 'OPTIONAL' }) $(if ($ts) { $ts } else { 'not found (Gemini OCR works without it)' }) $false 'winget install --id UB-Mannheim.TesseractOCR -e'

    $pp = Find-Tool $Root 'pdftoppm'
    $list += New-Req 'Poppler' 'pdf2image fallback for scanned PDFs' $(if ($pp) { 'OK' } else { 'OPTIONAL' }) $(if ($pp) { $pp } else { 'not found (optional)' }) $false 'winget install --id oschwartz10612.Poppler -e'

    # --- models / keys (they are never stored in GitHub) ---
    $hf = Join-Path $Root 'models\huggingface\hub'
    $m1 = Test-Path -LiteralPath (Join-Path $hf 'models--sentence-transformers--paraphrase-multilingual-MiniLM-L12-v2')
    $list += New-Req 'Meaning-search model (MiniLM multilingual)' 'cross-language search (English question -> Urdu/Arabic text)' $(if ($m1) { 'OK' } else { 'WILL DOWNLOAD' }) $(if ($m1) { 'downloaded' } else { 'downloads automatically on first run (about 470 MB) into models\' }) $false ''
    $m2 = Test-Path -LiteralPath (Join-Path $hf 'models--Systran--faster-whisper-large-v3')
    $list += New-Req 'Whisper large-v3 weights' 'transcribing audio / video' $(if ($m2) { 'OK' } else { 'WILL DOWNLOAD' }) $(if ($m2) { 'downloaded' } else { 'downloads when you first transcribe (about 3 GB); slow on a CPU-only PC' }) $false ''

    $key = $false
    foreach ($f in @((Join-Path $Root '.env'), (Join-Path $Root 'data\config.json'))) {
        if (Test-Path -LiteralPath $f) {
            $t = Get-Content -LiteralPath $f -Raw -ErrorAction SilentlyContinue
            if ($t -match 'AIza[0-9A-Za-z_\-]{20,}') { $key = $true }
        }
    }
    $list += New-Req 'Gemini API key' 'OCR of scans, Roman Urdu, cross-language search' $(if ($key) { 'OK' } else { 'OPTIONAL' }) $(if ($key) { 'found (not shown)' } else { 'not set: add it in Recall > Settings or in the .env file' }) $false 'Get a key at https://aistudio.google.com/apikey'
    return $list
}

function Show-Requirements {
    param($Items)
    Say ('{0,-42} {1,-14} {2}' -f 'Component', 'Status', 'Details') 'White'
    foreach ($i in $Items) {
        $color = 'Green'
        if ($i.Status -eq 'MISSING') { $color = 'Red' }
        elseif ($i.Status -eq 'OPTIONAL' -or $i.Status -eq 'WILL DOWNLOAD') { $color = 'Yellow' }
        $line = ('{0,-42} {1,-14} {2}' -f $i.Name, $i.Status, $i.Detail)
        Say $line $color
    }
    $missing = @($Items | Where-Object { $_.Status -eq 'MISSING' })
    $opt = @($Items | Where-Object { $_.Status -eq 'OPTIONAL' })
    Say ''
    if ($missing.Count -gt 0) {
        Say ('MISSING (needed): ' + (($missing | ForEach-Object { $_.Name }) -join ', ')) 'Red'
        foreach ($m in $missing) { Say ('   - ' + $m.Name + ' : ' + $m.Fix) 'Yellow' }
    } else { Say 'Everything that is required is present.' 'Green' }
    if ($opt.Count -gt 0) {
        Say ('Optional, not installed: ' + (($opt | ForEach-Object { $_.Name }) -join ', ') + '  (Recall runs without them; the matching feature is limited)') 'DarkYellow'
    }
}

function Install-WithWinget {
    param([string]$Id, [string]$Name, [string]$Root, [string]$LogDir)
    $w = Get-Command winget -ErrorAction SilentlyContinue
    if (-not $w) {
        Say ('winget is not available on this PC. Install ' + $Name + ' manually, then run this again.') 'Yellow'
        return $false
    }
    Say ('Installing ' + $Name + ' with winget (it asks Windows for permission; programs from winget go to C:\Program Files, that cannot be changed)') 'Yellow'
    $code = Invoke-Logged -Exe 'winget' -Arguments @('install', '--id', $Id, '-e', '--accept-package-agreements', '--accept-source-agreements') -Label ('winget install ' + $Name) -StepLog (Join-Path $LogDir ('winget_' + $Id + '.log'))
    Refresh-Path
    return ($code -eq 0)
}

function Install-PortableUv {
    # uv inside the Recall folder, nothing is added to the system PATH
    param([string]$Root)
    $dir = Join-Path $Root '.tools\uv'
    New-Item -ItemType Directory -Path $dir -Force | Out-Null
    $env:UV_INSTALL_DIR = $dir
    $env:UV_NO_MODIFY_PATH = '1'
    Say 'Downloading uv (portable, into the Recall folder) from https://astral.sh/uv/install.ps1' 'White'
    try {
        $script = Invoke-RestMethod -Uri 'https://astral.sh/uv/install.ps1' -UseBasicParsing -ErrorAction Stop
        Invoke-Expression $script
    } catch {
        Say ('uv installer failed: ' + $_.Exception.Message) 'Red'
        return $false
    }
    return (Test-Path -LiteralPath (Join-Path $dir 'uv.exe'))
}
