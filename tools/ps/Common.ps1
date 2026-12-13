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
