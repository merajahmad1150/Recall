# =====================================================================================
#  Recall installer  --  Windows PowerShell 5.1 compatible
#
#  Install (or update) on any Windows PC, in a normal (non-admin) PowerShell window:
#
#      irm https://raw.githubusercontent.com/merajahmad1150/Recall/main/install.ps1 | iex
#
#  It asks WHERE to install, scans what is missing, downloads Recall, creates the Python
#  environment inside that folder, and tells you exactly what to do if anything fails.
#  This file is built from tools\ps\Common.ps1 + Requirements.ps1 + installer_body.ps1.
# =====================================================================================
# Common.ps1 -- helpers shared by install.ps1, Setup.ps1 and Publish.ps1  (Windows PowerShell 5.1 compatible)
# Rules used everywhere: no "exit" (it would close a window opened with irm | iex), clear [HH:mm:ss] messages,
# every failure produces an issue report that can be pasted into the chat.

$script:LogFile = $null
$script:Step = 'start'

# Common.ps1 -- helpers shared by install.ps1, Setup.ps1 and Publish.ps1  (Windows PowerShell 5.1 compatible)
# Rules used everywhere: no "exit" (it would close a window opened with irm | iex), clear [HH:mm:ss] messages,
# every failure produces an issue report that can be pasted into the chat.

$script:LogFile = $null
$script:Step = 'start'

# Common.ps1 -- helpers shared by install.ps1, Setup.ps1 and Publish.ps1  (Windows PowerShell 5.1 compatible)
# Rules used everywhere: no "exit" (it would close a window opened with irm | iex), clear [HH:mm:ss] messages,
# every failure produces an issue report that can be pasted into the chat.

$script:LogFile = $null
$script:Step = 'start'

function Get-Ts { return (Get-Date).ToString('HH:mm:ss') }

function Set-LogFile {
    param([string]$Path)
    $dir = Split-Path -Parent $Path
    if ($dir -and -not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    $script:LogFile = $Path
}

function Say {
    param([string]$Msg, [string]$Color = 'Gray')
    $line = ('[{0}] {1}' -f (Get-Ts), $Msg)
    Write-Host $line -ForegroundColor $Color
    if ($script:LogFile) { try { Add-Content -LiteralPath $script:LogFile -Value $line -Encoding UTF8 } catch { } }
}

function Say-Step {
    param([string]$Name)
    $script:Step = $Name
    Say ''
    Say ('=== ' + $Name + ' ===') 'Cyan'
}

function Test-OnWindows { return ($env:OS -eq 'Windows_NT') }

function Get-SystemSummary {
    $os = ''
    try { $os = (Get-CimInstance Win32_OperatingSystem -ErrorAction Stop).Caption } catch { $os = [System.Environment]::OSVersion.VersionString }
    $free = ''
    try {
        $drv = (Get-Location).Drive.Name
        $free = [math]::Round((Get-PSDrive $drv).Free / 1GB, 1)
    } catch { }
    return ("OS: {0} | PowerShell: {1} | User: {2} | Free space on current drive: {3} GB | Time: {4}" -f $os, $PSVersionTable.PSVersion, $env:USERNAME, $free, (Get-Date))
}

function New-IssueReport {
    # Writes a report file, copies it to the clipboard and prints it, so it can be pasted into the chat.
    param([string]$Step, [string]$Message, [string]$ReportDir, [string]$LogFile = $null, [string]$Hint = '')
    $stamp = (Get-Date).ToString('yyyyMMdd_HHmmss')
    if (-not $ReportDir) { $ReportDir = $env:TEMP }
    if (-not (Test-Path -LiteralPath $ReportDir)) { New-Item -ItemType Directory -Path $ReportDir -Force | Out-Null }
    $file = Join-Path $ReportDir ('issue_report_' + $stamp + '.txt')
    $tail = ''
    if ($LogFile -and (Test-Path -LiteralPath $LogFile)) { $tail = (Get-Content -LiteralPath $LogFile -Tail 40 -ErrorAction SilentlyContinue) -join "`r`n" }
    $text = @(
        '===== RECALL ISSUE REPORT =====',
        ('Step    : ' + $Step),
        ('Problem : ' + $Message),
        ('Hint    : ' + $Hint),
        (Get-SystemSummary),
        '--- last lines of the log ---',
        $tail,
        '===== END ====='
    ) -join "`r`n"
    try { Set-Content -LiteralPath $file -Value $text -Encoding UTF8 } catch { }
    $copied = $false
    try { Set-Clipboard -Value $text; $copied = $true } catch { }
    Write-Host ''
    Write-Host '################################################################' -ForegroundColor Red
    Write-Host '  SOMETHING WENT WRONG' -ForegroundColor Red
    Write-Host ('  Step    : ' + $Step) -ForegroundColor Red
    Write-Host ('  Problem : ' + $Message) -ForegroundColor Red
    if ($Hint) { Write-Host ('  What to try: ' + $Hint) -ForegroundColor Yellow }
    Write-Host ('  Report saved to: ' + $file) -ForegroundColor Yellow
    if ($copied) { Write-Host '  The report is also COPIED to your clipboard: paste it into the chat (Ctrl+V).' -ForegroundColor Yellow }
    else { Write-Host '  Open that file and paste its text into the chat.' -ForegroundColor Yellow }
    Write-Host '################################################################' -ForegroundColor Red
    return $file
}

function Invoke-Logged {
    # Runs a program with its output saved to a log file, prints a heartbeat every 20 s so you can see it is alive,
    # and warns (once) when the output has not changed for $StuckMinutes minutes. Returns the exit code.
    param(
        [Parameter(Mandatory = $true)][string]$Exe,
        [string[]]$Arguments = @(),
        [Parameter(Mandatory = $true)][string]$Label,
        [string]$WorkDir = (Get-Location).Path,
        [int]$StuckMinutes = 10,
        [string]$StepLog = $null
    )
    if (-not $StepLog) { $StepLog = Join-Path $env:TEMP ('recall_step_' + (Get-Date).ToString('HHmmss') + '.log') }
    $outF = $StepLog + '.out'
    $errF = $StepLog + '.err'
    Remove-Item -LiteralPath $outF, $errF -Force -ErrorAction SilentlyContinue
    Say ($Label + '  (started)') 'White'
    $argLine = ($Arguments | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }) -join ' '
    $p = Start-Process -FilePath $Exe -ArgumentList $argLine -WorkingDirectory $WorkDir -NoNewWindow -PassThru `
         -RedirectStandardOutput $outF -RedirectStandardError $errF
    # Windows PowerShell 5.1 bug: without touching .Handle the exit code of this process is read back EMPTY.
    $null = $p.Handle
    $t0 = Get-Date
    $lastSize = -1
    $lastChange = Get-Date
    $warned = $false
    while (-not $p.HasExited) {
        Start-Sleep -Seconds 5
        $sz = 0
        foreach ($f in @($outF, $errF)) { if (Test-Path -LiteralPath $f) { $sz += (Get-Item -LiteralPath $f).Length } }
        if ($sz -ne $lastSize) { $lastSize = $sz; $lastChange = Get-Date; $warned = $false }
        $elapsed = (Get-Date) - $t0
        if ([int]$elapsed.TotalSeconds % 20 -lt 5) {
            $last = ''
            foreach ($f in @($errF, $outF)) {
                if (-not $last -and (Test-Path -LiteralPath $f)) {
                    $l = Get-Content -LiteralPath $f -Tail 1 -ErrorAction SilentlyContinue
                    if ($l) { $last = ($l | Out-String).Trim() }
                }
            }
            if ($last.Length -gt 90) { $last = $last.Substring(0, 90) + '...' }
            Say ('   ... still working ({0:mm\:ss} elapsed) {1}' -f $elapsed, $last) 'DarkGray'
        }
        $quiet = (Get-Date) - $lastChange
        if ((-not $warned) -and ($quiet.TotalMinutes -ge $StuckMinutes)) {
            $warned = $true
            Say ('   !! No output for {0} minutes. It may be stuck (slow network? antivirus scanning? waiting for a prompt?).' -f $StuckMinutes) 'Yellow'
            Say '   !! Give it a few more minutes. If nothing changes, close this window and run the same command again, then paste the issue report in the chat.' 'Yellow'
        }
    }
    $p.WaitForExit()
    $code = $p.ExitCode
    if ($null -eq $code) {
        $p.Refresh()
        $code = $p.ExitCode
    }
    if ($null -eq $code) {
        Say '   (the exit code could not be read; judging by the output instead)' 'Yellow'
        $txt = ''
        foreach ($f in @($outF, $errF)) { if (Test-Path -LiteralPath $f) { $txt += (Get-Content -LiteralPath $f -Raw -ErrorAction SilentlyContinue) } }
        if ($txt -match '(?im)^\s*(error|fatal|traceback)\b|failed|exit code [1-9]') { $code = 1 } else { $code = 0 }
    }
    # merge both streams into the step log, and into the main log
    $merged = @()
    foreach ($f in @($outF, $errF)) { if (Test-Path -LiteralPath $f) { $merged += (Get-Content -LiteralPath $f -ErrorAction SilentlyContinue) } }
    try { Set-Content -LiteralPath $StepLog -Value $merged -Encoding UTF8 } catch { }
    if ($script:LogFile) { try { Add-Content -LiteralPath $script:LogFile -Value $merged -Encoding UTF8 } catch { } }
    Remove-Item -LiteralPath $outF, $errF -Force -ErrorAction SilentlyContinue
    $dur = (Get-Date) - $t0
    if ($code -eq 0) { Say ('{0}  -> OK ({1:mm\:ss})' -f $Label, $dur) 'Green' }
    else { Say ('{0}  -> FAILED with exit code {1} after {2:mm\:ss}' -f $Label, $code, $dur) 'Red' }
    $global:LastStepLog = $StepLog
    return $code
}

function Refresh-Path {
    $m = [System.Environment]::GetEnvironmentVariable('Path', 'Machine')
    $u = [System.Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = ($m + ';' + $u)
}

function Read-YesNo {
    param([string]$Question, [bool]$Default = $true)
    $suffix = if ($Default) { '[Y/n]' } else { '[y/N]' }
    $a = Read-Host ($Question + ' ' + $suffix)
    if ([string]::IsNullOrWhiteSpace($a)) { return $Default }
    return ($a.Trim().ToLower().StartsWith('y'))
}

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


# ============================================================================================
#  Installer
# ============================================================================================
function Install-Recall {
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = 'Stop'
    $GitHubUser = 'merajahmad1150'
    $Repo = 'Recall'
    $Branch = 'main'
    $root = $null
    try {
        try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch { }
        Clear-Host
        Write-Host ''
        Write-Host '  ===============================================================' -ForegroundColor Cyan
        Write-Host '    Recall  -  personal knowledge base + AI chat' -ForegroundColor Cyan
        Write-Host ('    installer  |  github.com/' + $GitHubUser + '/' + $Repo) -ForegroundColor Cyan
        Write-Host '  ===============================================================' -ForegroundColor Cyan
        Write-Host ''
        if ($PSVersionTable.PSVersion.Major -lt 5) { throw 'Windows PowerShell 5.1 or newer is required.' }

        # ---- 1. where to install ----
        $default = $env:RECALL_INSTALL_DIR
        if (-not $default) {
            if (Test-Path -LiteralPath 'D:\') { $default = 'D:\Tools\Recall' } else { $default = Join-Path $env:USERPROFILE 'Tools\Recall' }
        }
        Write-Host '  Where should Recall be installed?' -ForegroundColor White
        Write-Host '  Everything (program, Python, packages, models, your library) stays in this ONE folder.' -ForegroundColor Gray
        Write-Host '  Only programs installed with winget (Git, FFmpeg ...) can go elsewhere; they are optional.' -ForegroundColor Gray
        if ($env:RECALL_UNATTENDED -eq '1') { $loc = $default } else { $loc = Read-Host ('  Install location [' + $default + ']') }
        if ([string]::IsNullOrWhiteSpace($loc)) { $loc = $default }
        $loc = $loc.Trim().Trim('"')
        if ((Test-OnWindows) -and ($loc -notmatch '^[A-Za-z]:\\')) { throw ('"' + $loc + '" is not a full path like D:\Tools\Recall') }
        if ($loc -match '^[Cc]:\\' -and $env:RECALL_UNATTENDED -ne '1') {
            Write-Host '  That is on the C: drive. Recall will make C: heavier (several GB).' -ForegroundColor Yellow
            if (-not (Read-YesNo '  Continue with C: anyway?' $false)) { Write-Host '  Cancelled. Run the command again and choose another folder.'; return }
        }
        New-Item -ItemType Directory -Path $loc -Force | Out-Null
        $root = (Resolve-Path -LiteralPath $loc).Path
        Set-LogFile (Join-Path $root ('logs\install_' + (Get-Date).ToString('yyyyMMdd_HHmmss') + '.log'))
        $isUpdate = Test-Path -LiteralPath (Join-Path $root 'app\run.py')
        if ($isUpdate) { Say ('An existing Recall was found in ' + $root + '. It will be UPDATED; your data, library and settings are not touched.') 'Yellow' }
        else { Say ('Installing into ' + $root) 'Green' }
        Say ('Log file: ' + $script:LogFile) 'DarkGray'
        Say (Get-SystemSummary) 'DarkGray'

        # ---- 2. what is needed / missing ----
        Say-Step 'Step 1/4  What Recall needs on this PC'
        $items = Get-Requirements -Root $root
        Show-Requirements $items
        $hard = @($items | Where-Object { $_.Status -eq 'MISSING' -and ($_.Name -like 'Internet*' -or $_.Name -like 'Disk space*' -or $_.Name -eq 'PowerShell') })
        if ($hard.Count -gt 0) {
            [void](New-IssueReport -Step 'preflight' -Message (($hard | ForEach-Object { $_.Name + ': ' + $_.Detail }) -join ' | ') -ReportDir (Join-Path $root 'logs') -LogFile $script:LogFile -Hint (($hard | ForEach-Object { $_.Fix }) -join ' '))
            return
        }
        $vc = @($items | Where-Object { $_.Name -like 'Visual C++*' -and $_.Status -eq 'MISSING' })
        if ($vc.Count -gt 0 -and (Read-YesNo 'The Visual C++ runtime is missing (torch needs it). Install it with winget now?' $true)) {
            [void](Install-WithWinget -Id 'Microsoft.VCRedist.2015+.x64' -Name 'Visual C++ Runtime' -Root $root -LogDir (Join-Path $root 'logs'))
        }
        $uvMissing = @($items | Where-Object { $_.Name -like 'uv*' -and $_.Status -eq 'MISSING' })
        if ($uvMissing.Count -gt 0) {
            Say 'uv (the fast Python installer) is not installed. A portable copy goes into the Recall folder; nothing is added to Windows.' 'Yellow'
            if (-not (Install-PortableUv -Root $root)) { throw 'uv could not be downloaded. Install it with:  winget install --id astral-sh.uv -e   and run this command again.' }
            Say 'uv installed (portable).' 'Green'
        }

        # ---- 3. download ----
        Say-Step 'Step 2/4  Downloading Recall'
        $tmp = Join-Path $root 'data\temp'
        New-Item -ItemType Directory -Path $tmp -Force | Out-Null
        $zip = Join-Path $tmp 'recall_source.zip'
        $src = $env:RECALL_SOURCE_ZIP
        if ($src) { Copy-Item -LiteralPath $src -Destination $zip -Force; Say ('Using local source ' + $src) 'Yellow' }
        else {
            $url = 'https://github.com/' + $GitHubUser + '/' + $Repo + '/archive/refs/heads/' + $Branch + '.zip'
            Say ('Downloading ' + $url) 'White'
            try { Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing -ErrorAction Stop }
            catch { throw ('Download failed: ' + $_.Exception.Message + '  (Is the repository public? Is github.com reachable?)') }
        }
        $sz = [math]::Round((Get-Item -LiteralPath $zip).Length / 1MB, 1)
        Say ('Downloaded ' + $sz + ' MB') 'Green'
        $ex = Join-Path $tmp 'unzipped'
        if (Test-Path -LiteralPath $ex) { Remove-Item -LiteralPath $ex -Recurse -Force }
        Say 'Unpacking ...' 'White'
        Expand-Archive -LiteralPath $zip -DestinationPath $ex -Force
        $inner = @(Get-ChildItem -LiteralPath $ex -Directory)
        if ($inner.Count -eq 1 -and (Test-Path -LiteralPath (Join-Path $inner[0].FullName 'app\run.py'))) { $srcDir = $inner[0].FullName }
        elseif (Test-Path -LiteralPath (Join-Path $ex 'app\run.py')) { $srcDir = $ex }
        else { throw 'The download does not look like Recall (app\run.py is missing).' }
        Say 'Copying files into the Recall folder ...' 'White'
        Copy-Item -Path (Join-Path $srcDir '*') -Destination $root -Recurse -Force
        Remove-Item -LiteralPath $zip -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $ex -Recurse -Force -ErrorAction SilentlyContinue
        Say 'Files are in place.' 'Green'

        # ---- 4. setup (venv, packages, checks) ----
        Say-Step 'Step 3/4  Python environment and packages'
        $psExe = if (Test-OnWindows) { 'powershell.exe' } else { 'pwsh' }
        $setupArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $root 'tools\Setup.ps1'), '-Root', $root, '-NoPause')
        if ($env:RECALL_REQUIREMENTS_FILE) { $setupArgs += @('-RequirementsFile', $env:RECALL_REQUIREMENTS_FILE) }
        if ($env:RECALL_PYTHON) { $setupArgs += @('-PythonVersion', $env:RECALL_PYTHON) }
        if ($env:RECALL_UNATTENDED -eq '1') { $setupArgs += @('-Yes', '-SkipModels') }
        & $psExe @setupArgs
        $code = $LASTEXITCODE
        if ($code -ne 0) {
            Say ('Setup stopped with exit code ' + $code + '. The details and the issue report are above (and in ' + (Join-Path $root 'logs') + ').') 'Red'
            Say 'After fixing the cause run the same command again: it continues where it stopped.' 'Yellow'
            return
        }

        # ---- 5. done ----
        Say-Step 'Step 4/4  Final check'
        $final = Get-Requirements -Root $root
        Show-Requirements $final
        Say ''
        Say '==================  RECALL IS INSTALLED  ==================' 'Green'
        Say ('Folder      : ' + $root) 'Green'
        Say ('Start Recall: double-click  ' + (Join-Path $root 'Recall.bat')) 'Green'
        Say 'Then open Settings and paste a Gemini key (optional) to switch on OCR, Roman Urdu and cross-language search.' 'Gray'
        Say ('To update later, run the same install command again (your data stays).') 'Gray'
        if ($env:RECALL_UNATTENDED -ne '1' -and (Test-OnWindows) -and (Read-YesNo 'Put a Recall shortcut on the Desktop?' $true)) {
            try {
                $ws = New-Object -ComObject WScript.Shell
                $lnk = $ws.CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) 'Recall.lnk'))
                $lnk.TargetPath = (Join-Path $root 'Recall.bat'); $lnk.WorkingDirectory = $root; $lnk.Save()
                Say 'Desktop shortcut created.' 'Green'
            } catch { Say ('Shortcut not created: ' + $_.Exception.Message) 'Yellow' }
        }
    }
    catch {
        $logd = if ($root) { Join-Path $root 'logs' } else { $env:TEMP }
        [void](New-IssueReport -Step $script:Step -Message $_.Exception.Message -ReportDir $logd -LogFile $script:LogFile -Hint 'Read the message above, fix it if you can, and run the same command again. Otherwise paste the report in the chat.')
    }
    finally {
        $ErrorActionPreference = $oldEap
    }
}

Install-Recall
