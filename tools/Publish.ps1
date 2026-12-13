# Publish.ps1 -- publishes Recall (or later changes) to GitHub in one go.  (Windows PowerShell 5.1 compatible)
#   First time : creates the repository on your GitHub account (or guides you through it) and uploads everything safe.
#   Later      : Publish.bat "what I changed"      -> scans for secrets, commits, pushes.
# It NEVER uploads: data\, logs\, models\, .env, keys, databases, media, model weights (see .gitignore),
# and it STOPS if the secret / personal-data scan finds anything serious.
param(
    [string]$Message = '',
    [string]$GitHubUser = 'merajahmad1150',
    [string]$RepoName = 'Recall',
    [string]$RemoteUrl = '',
    [switch]$Private,
    [switch]$NoPause,
    [switch]$Yes
)

$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Split-Path -Parent $here
. (Join-Path $here 'ps\Common.ps1')
$logDir = Join-Path $Root 'logs'
Set-LogFile (Join-Path $logDir ('publish_' + (Get-Date).ToString('yyyyMMdd_HHmmss') + '.log'))
Set-Location -LiteralPath $Root
$env:GIT_TERMINAL_PROMPT = '0'

function Stop-Publish {
    param([string]$Step, [string]$Msg, [string]$Hint = '')
    [void](New-IssueReport -Step $Step -Message $Msg -ReportDir $logDir -LogFile $script:LogFile -Hint $Hint)
    Say 'Nothing was uploaded after this point. Fix the cause and run Publish.bat again.' 'Yellow'
    if (-not $NoPause) { Read-Host 'Press Enter to close this window' | Out-Null }
    exit 1
}

function Git-Run {
    # runs git, returns @{Code; Out}; output is also written to the log
    param([string[]]$GitArgs)
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $out = & git @GitArgs 2>&1 | ForEach-Object { $_.ToString() } | Where-Object { $_ -notmatch 'LF will be replaced by CRLF|CRLF will be replaced by LF' }
    $code = $LASTEXITCODE
    $ErrorActionPreference = $old
    if ($script:LogFile) { try { Add-Content -LiteralPath $script:LogFile -Value (('> git ' + ($GitArgs -join ' ')), $out) -Encoding UTF8 } catch { } }
    return @{ Code = $code; Out = (($out) -join "`n") }
}

try {
    Say ('Publish Recall to GitHub  --  folder: ' + $Root) 'Cyan'

    # ---- 1. tools ----
    Say-Step '1/7  Checking git'
    $g = Get-Command git -ErrorAction SilentlyContinue
    if (-not $g) { Stop-Publish '1/7 git' 'Git is not installed.' 'Install it:  winget install --id Git.Git -e   (then open a new window)' }
    $r = Git-Run @('--version'); Say $r.Out 'Green'

    $py = $null
    foreach ($c in @((Join-Path $Root '.venv\Scripts\python.exe'), (Join-Path $Root '.venv/bin/python'), (Join-Path $Root 'venv\Scripts\python.exe'))) { if (Test-Path -LiteralPath $c) { $py = $c; break } }
    if (-not $py) { $cmd = Get-Command python -ErrorAction SilentlyContinue; if ($cmd) { $py = $cmd.Source } }
    if (-not $py) { $cmd = Get-Command python3 -ErrorAction SilentlyContinue; if ($cmd) { $py = $cmd.Source } }
    if (-not $py) { $cmd = Get-Command py -ErrorAction SilentlyContinue; if ($cmd) { $py = $cmd.Source } }
    if (-not $py) { Stop-Publish '1/7 python' 'Python was not found, so the secret scan cannot run.' 'Run Setup.bat first (it creates the .venv).' }
    Say ('Python for the scan: ' + $py) 'DarkGray'

    # ---- 3. repository ----
    Say-Step '2/7  Local repository'
    if (-not (Test-Path -LiteralPath (Join-Path $Root '.gitignore'))) { Stop-Publish '3/7 .gitignore' '.gitignore is missing.' 'Restore .gitignore from the download; it protects your keys and library.' }
    if (-not (Test-Path -LiteralPath (Join-Path $Root '.git'))) {
        $r = Git-Run @('init', '-b', 'main')
        if ($r.Code -ne 0) { [void](Git-Run @('init')); [void](Git-Run @('branch', '-M', 'main')) }
        Say 'New git repository created (branch main).' 'Green'
    } else { Say 'Existing git repository found.' 'Green' }
    # ---- 2. identity (what the world sees in the commit history) ----
    Say-Step '3/7  Your identity on GitHub'
    $email = (Git-Run @('config', 'user.email')).Out.Trim()
    $name = (Git-Run @('config', 'user.name')).Out.Trim()
    $noreply = $GitHubUser + '@users.noreply.github.com'
    if (-not $name) { [void](Git-Run @('config', '--local', 'user.name', $GitHubUser)); $name = $GitHubUser }
    if (-not $email) {
        [void](Git-Run @('config', '--local', 'user.email', $noreply)); $email = $noreply
        Say ('No git e-mail was set; using the private GitHub address ' + $noreply) 'Yellow'
    } elseif ($email -notlike '*noreply*') {
        Say ('Your git e-mail is ' + $email + '. Every commit would show it PUBLICLY on GitHub.') 'Yellow'
        if ($Yes -or (Read-YesNo ('Use the private address ' + $noreply + ' for this project instead?') $true)) {
            [void](Git-Run @('config', '--local', 'user.email', $noreply)); $email = $noreply
        }
    }
    Say ('Commits will be made as: ' + $name + ' <' + $email + '>') 'Green'

    [void](Git-Run @('config', '--local', 'core.autocrlf', 'false'))      # no "LF will be replaced by CRLF" noise
    [void](Git-Run @('config', '--local', 'core.safecrlf', 'false'))
    # pre-commit hook: even a manual "git commit" runs the scan
    $hook = Join-Path $Root '.git\hooks\pre-commit'
    $hookText = "#!/bin/sh`n# Recall: stop commits that contain secrets or personal data`nfor P in .venv/Scripts/python.exe .venv/bin/python venv/Scripts/python.exe python py; do`n  if command -v `"`$P`" >/dev/null 2>&1 || [ -x `"`$P`" ]; then `"`$P`" tools/scan_secrets.py --staged || exit 1; exit 0; fi`ndone`necho `"No python found; scan skipped`"`nexit 0`n"
    try { [System.IO.File]::WriteAllText($hook, $hookText.Replace("`r`n", "`n"), (New-Object System.Text.UTF8Encoding($false))); Say 'Safety hook installed (scan before every commit).' 'Green' } catch { Say ('Could not install the hook: ' + $_.Exception.Message) 'Yellow' }

    # ---- 4. stage + scan ----
    Say-Step '4/7  Secret and personal-data scan'
    [void](Git-Run @('add', '-A'))
    $scanner = Join-Path (Join-Path $Root 'tools') 'scan_secrets.py'
    $pyArgs = @($scanner, '--staged')
    if ((Split-Path -Leaf $py) -eq 'py.exe') { $pyArgs = @('-3') + $pyArgs }
    $scanLog = Join-Path $logDir 'scan_secrets.txt'
    $code = Invoke-Logged -Exe $py -Arguments $pyArgs -Label 'tools\scan_secrets.py --staged' -WorkDir $Root -StepLog $scanLog
    $scanText = (Get-Content -LiteralPath $scanLog -Raw -ErrorAction SilentlyContinue)
    if ($scanText -match 'Result:\s*(\d+) serious') { if ([int]$Matches[1] -eq 0) { $code = 0 } else { $code = 1 } }   # trust the scan's own verdict
    foreach ($l in (Get-Content -LiteralPath $scanLog -ErrorAction SilentlyContinue)) { Say ('   ' + $l) $(if ($l -match 'HIGH') { 'Red' } elseif ($l -match 'WARN') { 'Yellow' } else { 'Gray' }) }
    if ($code -eq 1) {
        [void](Git-Run @('reset', '-q'))
        Stop-Publish '4/7 scan' 'The scan found something that must not be published (listed above with file:line).' 'Remove or move it (secrets belong in .env), then run Publish.bat again. Nothing was committed.'
    }
    elseif ($code -ne 0) {
        [void](Git-Run @('reset', '-q'))
        Stop-Publish '4/7 scan' ('The scan program itself failed (exit code ' + $code + ').') 'Run Setup.bat to repair the Python environment, or paste this report in the chat.'
    }
    $names = (Git-Run @('diff', '--cached', '--name-only')).Out -split "`n" | Where-Object { $_ }
    $big = @()
    foreach ($n in $names) { $p = Join-Path $Root $n; if ((Test-Path -LiteralPath $p) -and ((New-Object System.IO.FileInfo $p).Length -gt 10MB)) { $big += $n } }
    if ($big.Count -gt 0) { [void](Git-Run @('reset', '-q')); Stop-Publish '4/7 size' ('Files over 10 MB would be uploaded: ' + ($big -join ', ')) 'Large files (models, media) must stay out of GitHub. Add them to .gitignore.' }
    Say ('{0} file(s) are ready to be uploaded. Sample:' -f @($names).Count) 'Green'
    foreach ($n in ($names | Select-Object -First 12)) { Say ('   ' + $n) 'DarkGray' }

    # ---- 5. remote ----
    Say-Step '5/7  GitHub repository'
    $rem = Git-Run @('remote', 'get-url', 'origin')
    if ($rem.Code -ne 0) {
        if ($RemoteUrl) {
            [void](Git-Run @('remote', 'add', 'origin', $RemoteUrl))
        } else {
            $url = 'https://github.com/' + $GitHubUser + '/' + $RepoName + '.git'
            $made = $false
            $gh = Get-Command gh -ErrorAction SilentlyContinue
            if ($gh) {
                $vis = if ($Private) { '--private' } else { '--public' }
                $a = & gh auth status 2>&1
                if ($LASTEXITCODE -eq 0) {
                    Say 'Creating the repository with the GitHub CLI ...' 'White'
                    $out = & gh repo create ($GitHubUser + '/' + $RepoName) $vis --description 'Recall: personal knowledge base and AI chat for Urdu / Arabic / Hindi / English texts' 2>&1
                    Say ($out | Out-String) 'DarkGray'
                    if ($LASTEXITCODE -eq 0) { $made = $true }
                }
            }
            if (-not $made) {
                Say 'Create the empty repository on GitHub (10 seconds):' 'Yellow'
                Say ('   1. A browser page opens with the name "' + $RepoName + '" filled in.') 'Yellow'
                Say '   2. Leave "Add a README", ".gitignore" and "license" UNTICKED (they already exist here).' 'Yellow'
                Say '   3. Click the green "Create repository" button, then come back to this window.' 'Yellow'
                $vis = if ($Private) { 'private' } else { 'public' }
                try { Start-Process ('https://github.com/new?name=' + $RepoName + '&visibility=' + $vis + '&description=Recall%20-%20personal%20knowledge%20base%20and%20AI%20chat') } catch { Say ('Open this page yourself: https://github.com/new  (name: ' + $RepoName + ')') 'Yellow' }
                Read-Host 'When the repository is created, press Enter here' | Out-Null
            }
            [void](Git-Run @('remote', 'add', 'origin', $url))
        }
    } else { Say ('Remote origin: ' + $rem.Out.Trim()) 'Green' }

    # ---- 6. commit ----
    Say-Step '6/7  Commit'
    if (-not $Message) {
        $def = 'Update ' + (Get-Date).ToString('yyyy-MM-dd HH:mm')
        if ($Yes) { $Message = $def } else { $m = Read-Host ('What did you change? (Enter = "' + $def + '")'); $Message = $(if ($m) { $m } else { $def }) }
    }
    $st = Git-Run @('status', '--porcelain')
    if (-not $st.Out.Trim()) { Say 'Nothing new to commit.' 'Yellow' }
    else {
        $r = Git-Run @('commit', '-m', $Message)
        if ($r.Code -ne 0) { Stop-Publish '6/7 commit' ('git commit failed: ' + $r.Out) 'If it mentions the safety hook, read the scan result above.' }
        Say ('Committed: ' + $Message) 'Green'
    }

    # ---- 7. push ----
    Say-Step '7/7  Uploading to GitHub'
    $branch = (Git-Run @('branch', '--show-current')).Out.Trim()
    if (-not $branch) { $branch = 'main' }
    $pushLog = Join-Path $logDir 'step_push.log'
    $code = Invoke-Logged -Exe 'git' -Arguments @('push', '-u', 'origin', $branch) -Label ('git push -u origin ' + $branch) -WorkDir $Root -StepLog $pushLog -StuckMinutes 3
    if ($code -ne 0) {
        $t = Get-Content -LiteralPath $pushLog -Raw -ErrorAction SilentlyContinue
        $hint = 'Paste the report in the chat.'
        if ($t -match 'rejected|non-fast-forward|fetch first') { $hint = 'GitHub has changes you do not have here. Run:  git pull --rebase origin ' + $branch + '   then Publish.bat again.' }
        elseif ($t -match 'Authentication failed|could not read Username|403|401|Permission denied') { $hint = 'Sign in to GitHub in git: run  git credential-manager github login  (or  gh auth login ), then Publish.bat again.' }
        elseif ($t -match 'not found|Repository not found') { $hint = 'The repository does not exist (yet) under ' + $GitHubUser + '/' + $RepoName + '. Create it on github.com (empty, no README) and run again.' }
        Stop-Publish '7/7 push' ('git push failed (exit code ' + $code + ')') $hint
    }

    $repoUrl = 'https://github.com/' + $GitHubUser + '/' + $RepoName
    Say ''
    Say '================  PUBLISHED  ================' 'Green'
    Say ('Repository : ' + $repoUrl) 'Green'
    Say 'Install on any new PC (Windows PowerShell 5.1):' 'Green'
    Say ('   irm https://raw.githubusercontent.com/' + $GitHubUser + '/' + $RepoName + '/' + $branch + '/install.ps1 | iex') 'White'
    Say 'Next time you change something just run:   Publish.bat "what I changed"' 'Gray'
    if (-not $NoPause) { Read-Host 'Press Enter to close this window' | Out-Null }
    exit 0
}
catch {
    Stop-Publish $script:Step $_.Exception.Message 'An unexpected error. Paste the report in the chat.'
}
