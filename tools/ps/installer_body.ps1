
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
