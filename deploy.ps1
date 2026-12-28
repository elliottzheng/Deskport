# deploy.ps1 - dev -> prod deploy with precheck, backup, conditional restart,
# smoke test and automatic rollback.
#
# Run from the dev directory:
#   powershell -NoProfile -ExecutionPolicy Bypass -File deploy.ps1
#   ... -DryRun          only prechecks, no sync/restart
#   ... -SkipWebRestart  sync + daemons only
#   ... -SkipSmoke       skip smoke test (not recommended)
#   ... -NoDrain         skip the pre-sync task drain (default: drain)
#   ... -DrainTimeoutSec N   drain wait budget in seconds (default 300)
#
param(
    [switch]$DryRun,
    [switch]$SkipWebRestart,
    [switch]$SkipSmoke,
    [switch]$SkipDaemonRestart,
    [switch]$ForceDaemonRestart,
    [switch]$NoDrain,
    [int]$DrainTimeoutSec = 300,
    # 批次 BD（系统公告）：上线预告/完成通知。部署流程一启动就发 warn 预告
    # （无条件，排空只是有在飞回合时的优雅等待），冒烟通过后发 info 完成通告，
    # 给所有 active 主管——漏发 = 上线流程不合规，见 .drive/上线手册.md。
    [int]$AnnounceLeadMin = 1,        # 预告首句「约 N 分钟后开始」的 N（手册缺省 1）
    [int]$AnnounceDurationMin = 6,    # 预告首句「全程 2-M 分钟」的 M（手册缺省 6）
    [string]$AnnounceToken = '',      # 公告令牌；缺省读 prod config 的 announceToken（专用）
    [string]$AnnounceSummary = ''     # 完成通告末句「本次更新：…」；为空则省略末句
)

$ErrorActionPreference = 'Continue'
$src = (Get-Location).Path
$dst = Join-Path (Split-Path $src -Parent) 'web-platform'
$py = Join-Path $src '.venv\Scripts\python.exe'
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$backup = Join-Path $src ".deploy-backup\$stamp"

# 端口单一来源: 读 prod 的 config.json (sync 不会覆盖它); 缺失才回退常量
$cfg = $null
$cfgPath = Join-Path $dst 'config.json'
if (Test-Path $cfgPath) {
    try { $cfg = Get-Content $cfgPath -Raw | ConvertFrom-Json } catch { }
}
$webPort = if ($cfg -and $cfg.port) { [int]$cfg.port } else { 6789 }
$localPort = if ($cfg -and $cfg.sessiondUrl) { ([uri]$cfg.sessiondUrl).Port } else { 6791 }
$sshPort = if ($cfg -and $cfg.sshSessiondUrl) { ([uri]$cfg.sshSessiondUrl).Port } else { 6792 }
# 公告令牌：优先 -AnnounceToken，其次 prod config 的 announceToken（公告专用
# 令牌，只放行 announce 端点）；再回退 federationToken（全权，旧口径）。
# 实测教训：federationToken 常为空（WS 联邦不用它），只靠它预告必被跳过。
$announceToken = $AnnounceToken
if (-not $announceToken -and $cfg -and $cfg.announceToken) {
    $announceToken = [string]$cfg.announceToken
}
if (-not $announceToken -and $cfg -and $cfg.federationToken) {
    $announceToken = [string]$cfg.federationToken
}
# 守护进程的代码面: sessiond.py + 整个 modules/ 目录。
# 早期是硬编码文件清单, 模块经过多轮拆分后已跟不上 —— 曾漏掉 winenv.py,
# 导致"环境变量修复"部署后没重启守护进程, 修复根本没生效 (deploy 报
# local=False ssh=False)。现在按目录整体判断, 只有特性文件区分 local/ssh。
$allModules = Get-ChildItem (Join-Path $src 'modules\*.py') | ForEach-Object { $_.Name }
$sshOnly = @('ssh.py', 'ssh_base.py', 'ssh_hosts.py', 'ssh_terminal.py',
             'ssh_sftp.py', 'ssh_sftp_base.py', 'ssh_sftp_ops.py',
             'ssh_sftp_transfer.py')
$localOnly = @('terminal.py')
$daemonFiles = @('sessiond.py') + ($allModules | ForEach-Object { 'modules\' + $_ })
$localFiles = @('sessiond.py') + ($allModules | Where-Object { $sshOnly -notcontains $_ } |
                                  ForEach-Object { 'modules\' + $_ })
$sshFiles = @('sessiond.py') + ($allModules | Where-Object { $localOnly -notcontains $_ } |
                                ForEach-Object { 'modules\' + $_ })

function Say($msg) { Write-Output ("[deploy] " + $msg) }

function Get-CodeVersion([string]$root) {
    $git = 'C:\Program Files\Git\cmd\git.exe'
    if (-not (Test-Path $git)) { $git = (Get-Command git.exe -ErrorAction SilentlyContinue).Source }
    $gitOutput = @(& $git -C $root rev-parse HEAD 2>$null)
    $gitExitCode = $LASTEXITCODE
    $commit = if ($gitOutput.Count -gt 0) { [string]$gitOutput[0] } else { '' }
    if ($gitExitCode -ne 0 -or -not $commit) { throw 'git HEAD not found' }
    $status = & $git -C $root status --porcelain 2>$null
    if ($LASTEXITCODE -ne 0) { throw 'git status failed' }
    return @{ commit = [string]$commit; dirty = [bool]$status }
}

function Write-DeployVersion([string]$path, [string]$build, $version) {
    $meta = [ordered]@{ build = $build; commit = [string]$version.commit; dirty = [bool]$version.dirty }
    Set-Content -Path $path -Value ($meta | ConvertTo-Json -Compress) -Encoding ASCII
}

function Update-SummaryBuild([string]$path, [string]$build) {
    # 仓库摘要可留空 build；部署写到安装目录，避免成员看到旧构建的说明书。
    if ([string]::IsNullOrWhiteSpace($build)) { return $false }
    $tmp = "$path.$PID.tmp"
    try {
        $summary = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($null -eq $summary -or $summary -isnot [System.Management.Automation.PSCustomObject]) {
            return $false
        }
        $summary | Add-Member -Force -NotePropertyName build -NotePropertyValue $build
        $json = $summary | ConvertTo-Json -Depth 100
        [System.IO.File]::WriteAllText($tmp, $json, [System.Text.UTF8Encoding]::new($false))
        Move-Item -LiteralPath $tmp -Destination $path -Force
        return $true
    } catch {
        if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }
        return $false
    }
}

# 代理/部署进程是否跑在平台会话里 (祖先链含 sessiond.py)
function Test-InsideSessiond {
    $procId = $PID
    for ($i = 0; $i -lt 15; $i++) {
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$procId" -ErrorAction SilentlyContinue
        if (-not $p) { return $false }
        if ($p.CommandLine -and $p.CommandLine -match 'sessiond\.py') { return $true }
        if (-not $p.ParentProcessId -or $p.ParentProcessId -eq 0 -or $p.ParentProcessId -eq $procId) {
            return $false
        }
        $procId = $p.ParentProcessId
    }
    return $false
}

function Stop-Port([int]$port) {
    $c = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
         Select-Object -First 1
    if ($c) {
        Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 900
        Say ("stopped port " + $port + " pid " + $c.OwningProcess)
    }
}

function Test-DaemonStale([int]$port, [string[]]$files) {
    # 守护进程是否在跑旧代码: 它加载的任一文件比进程启动时间还新, 就是旧代码。
    # 只看"本次发布改没改文件"不够 —— 上一次用旧清单漏判时, 文件已同步但守护
    # 进程仍在跑旧代码, 之后每次发布都报 False, 修复一直不生效 (踩过)。
    $c = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
         Select-Object -First 1
    if (-not $c) { return $true }              # 没在跑 = 必须拉起
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$($c.OwningProcess)" -ErrorAction SilentlyContinue
    if (-not $p) { return $true }
    foreach ($f in $files) {
        $item = Get-Item (Join-Path $dst $f) -ErrorAction SilentlyContinue
        if ($item -and $item.LastWriteTime -gt $p.CreationDate) { return $true }
    }
    return $false
}

function Start-Vbs([string]$name) {
    $path = Join-Path $dst $name
    if (Test-Path $path) {
        Start-Process -FilePath 'wscript.exe' -ArgumentList ('"' + $path + '"') `
                      -WorkingDirectory $dst `
                      -WindowStyle Hidden
        Say ("started " + $name)
    } else {
        Say ("missing " + $name)
    }
}

function Wait-Http([string]$url, [int]$seconds = 25) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 2
            if ($r.StatusCode -lt 500) { return $true }
        } catch { }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

function Hash-File([string]$path) {
    # 不依赖 Get-FileHash (Git Bash 继承的 PSModulePath 可能找不到该 cmdlet)。
    # 统一换行后再哈希：dev 与 prod 的 CRLF/LF 差异不应被当成代码变更，
    # 否则每次发布都会误判守护进程需要重启、白白杀掉会话。
    if (-not (Test-Path $path)) { return '' }
    try {
        $bytes = [System.IO.File]::ReadAllBytes($path)
        $text = [System.Text.Encoding]::UTF8.GetString($bytes)
        $normalized = $text.Replace("`r`n", "`n").Replace("`r", "`n")
        $data = [System.Text.Encoding]::UTF8.GetBytes($normalized)
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try { return [BitConverter]::ToString($sha.ComputeHash($data)) }
        finally { $sha.Dispose() }
    } catch { return '' }
}

function Test-Http([string]$url) {
    try {
        $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 2
        return ($r.StatusCode -lt 500)
    } catch { return $false }
}

function Send-Announce([string]$level, [string]$text) {
    # 批次 BD：系统公告——POST /api/agent/announce（智能体令牌通道，全权 scope）。
    # 服务端给所有 active 主管落箱并唤醒托管主管；停用/暂停的不发。web 不在跑或
    # 没配令牌都不阻塞部署（与 drain 调用失败同档：公告要发，但不能卡死上线）。
    if (-not $announceToken) {
        Say '未配置公告令牌（-AnnounceToken 或 prod config announceToken），跳过公告'
        return $false
    }
    try {
        # PS 5.1 的 Invoke-RestMethod -Body <string> 会把中文编码成 `?`（静默失败），
        # 公告文案是用户定稿的中文——必须传 UTF8 字节（批次 BD 验收退回项）。
        $bodyJson = @{text = $text; level = $level} | ConvertTo-Json
        $r = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/api/agent/announce" -f $webPort) `
            -Method Post -TimeoutSec 15 `
            -Headers @{'X-Agent-Token' = $announceToken} `
            -Body ([System.Text.Encoding]::UTF8.GetBytes($bodyJson)) `
            -ContentType 'application/json'
        Say ("公告已发送（" + $level + "）：通知 " + $r.count + " 位 active 主管")
        return $true
    } catch {
        Say ("公告发送失败（不阻塞部署）: " + $_.Exception.Message)
        return $false
    }
}

# ---------------- 0. 公告（批次 BD）：部署流程一启动就发上线预告 ----------------
# 无条件触发（2026-11-17 用户拍板更正）：排空只是"有正在执行的回合"时的优雅
# 等待步骤，没任务就直接部署——两种路径都要预告，"停水停电也得通知一下别人"，
# 漏发 = 上线流程不合规（.drive/上线手册.md）。N/M 参数化，缺省 1/6。DryRun
# 只做预检、不部署，不发。
if (-not $DryRun) {
    # 文案为 2026-11-17 用户定稿（.drive/上线手册.md）：首句两个数字可调（N/M），
    # 其余固定；条件句覆盖两种路径（有在飞回合 → 等当前轮/暂停接回；没有 → 无感）。
    $announceLeadText = ("系统更新预告：约 $AnnounceLeadMin 分钟后开始，全程 2-$AnnounceDurationMin 分钟。" +
        '影响：更新窗口内网页与 API 短暂不可用（新消息/任务会排队，不丢）；进行中的任务会等当前轮结束，' +
        '等不完的将暂停、更新后自动接回；网页页面断连后刷新即可；终端/SSH 会话不受影响。完成后发通告。')
    Send-Announce 'warn' $announceLeadText
}

# ---------------- 0.1 precheck ----------------
Say ("source=" + $src)
Say ("target=" + $dst)
if (-not (Test-Path $dst)) { Say 'target not found'; exit 1 }
if (-not (Test-Path $py)) { Say 'venv python not found in dev'; exit 1 }

try { $codeVersion = Get-CodeVersion $src } catch { Say $_.Exception.Message; exit 1 }
$dirty = $codeVersion.dirty
if ($dirty) { Say 'WARNING: git working tree is dirty' }
Say ("code version: " + $codeVersion.commit + $(if ($dirty) { '-dirty' } else { '' }))

Say 'py_compile...'
$pyFiles = @('app.py', 'sessiond.py', 'session_broker.py', 'watchdog.py') + (Get-ChildItem (Join-Path $src 'modules\*.py') | ForEach-Object { $_.FullName })
& $py -m py_compile @pyFiles
if ($LASTEXITCODE -ne 0) { Say 'py_compile failed'; exit 1 }

Say 'update summary check...'
& $py (Join-Path $src 'tools\check_update_summary.py') (Join-Path $src 'update-summary.json')
if ($LASTEXITCODE -ne 0) { Say 'update summary check failed'; exit 1 }

if (Get-Command node -ErrorAction SilentlyContinue) {
    Say 'node --check...'
    foreach ($js in Get-ChildItem (Join-Path $src 'frontend\assets\js\*.js')) {
        & node --check $js.FullName
        if ($LASTEXITCODE -ne 0) { Say ("node --check failed: " + $js.Name); exit 1 }
    }
} else {
    Say 'node not found, skip js syntax check'
}

Say 'structure check...'
& $py (Join-Path $src 'tools\check_structure.py')
if ($LASTEXITCODE -ne 0) { Say 'structure check failed'; exit 1 }

Say 'frontend check...'
& $py (Join-Path $src 'tools\check_frontend.py')
if ($LASTEXITCODE -ne 0) { Say 'frontend check failed'; exit 1 }

if ($DryRun) { Say 'DryRun OK'; exit 0 }

# 守护进程代码有改动 = 需要重启 sessiond, 会杀死所有终端/SSH 会话。
# 若部署者本身就跑在平台会话里, 拒绝执行, 避免"上线把自己做掉"。
$daemonDiff = $false
foreach ($f in $daemonFiles) {
    if ((Hash-File (Join-Path $src $f)) -ne (Hash-File (Join-Path $dst $f))) { $daemonDiff = $true }
}
if ($daemonDiff -and (Test-InsideSessiond) -and -not $ForceDaemonRestart -and -not $SkipDaemonRestart) {
    Say 'REFUSE: sessiond/termcore 有改动, 重启守护进程会杀死当前承载本进程的终端会话。'
    Say '请从平台会话之外部署, 或确认后加 -ForceDaemonRestart (或 -SkipDaemonRestart 保留会话)。'
    exit 2
}

# ---------------- 0.5 排空（批次 DR）：部署不打断正在进行的一轮 ----------------
# 上线预告在流程最开始已发（见上「0. 公告」，无条件）；本段只在真有在飞回合
# 时优雅等待——等不及的超时后标记 pausedBy=restart，交批次 L3 续接。
# 同步代码前让中枢停止接受新的一轮开始（新消息/新任务照常排队），等在飞回合
# 自然结束；超时不阻塞部署——仍在跑的任务标记 pausedBy=restart，web 重启后
# 由批次 L3 自动续接。只认本机回环或网页会话，无需密码；web 不在跑时调用
# 失败也不阻塞部署（旧行为）。
if (-not $NoDrain) {
    $drainUrl = "http://127.0.0.1:$webPort/api/system/drain"
    try {
        $probe = Invoke-RestMethod -Uri $drainUrl -Method Post -TimeoutSec 10 `
            -Body ([System.Text.Encoding]::UTF8.GetBytes((@{timeoutSec = 0} | ConvertTo-Json))) -ContentType 'application/json'
        $inflight = [int]$probe.count
        if ($inflight -gt 0) {
            Say ("等待 $inflight 个任务的当前一轮结束……（timeout $DrainTimeoutSec s；-NoDrain 可跳过）")
            $drain = Invoke-RestMethod -Uri $drainUrl -Method Post `
                -TimeoutSec ($DrainTimeoutSec + 30) `
                -Body ([System.Text.Encoding]::UTF8.GetBytes((@{timeoutSec = $DrainTimeoutSec} | ConvertTo-Json))) `
                -ContentType 'application/json'
            if ($drain.drained) {
                Say ("排空完成：$inflight 个任务的当前一轮全部结束（等待 $($drain.waitedSec)s）")
            } else {
                Say ("排空超时：$(@($drain.remaining).Count) 个任务仍在执行，已标记 pausedBy=restart，继续部署")
                foreach ($t in $drain.remaining) {
                    Say ("  仍在执行: $($t.id) $($t.title)（$($t.node)）")
                }
            }
        } else {
            Say '排空：无进行中的任务'
        }
    } catch {
        Say ("drain 调用失败（不阻塞部署）: " + $_.Exception.Message)
    }
}

# ---------------- 1. backup ----------------
Say ("backup -> " + $backup)
New-Item -ItemType Directory -Force -Path $backup | Out-Null
$cfgPath = Join-Path $dst 'config.json'
if (Test-Path $cfgPath) { Copy-Item $cfgPath (Join-Path $backup 'config.json') }
$stateDir = Join-Path $env:APPDATA 'web-platform'
if (Test-Path $stateDir) {
    $stateBackup = Join-Path $backup 'state'
    New-Item -ItemType Directory -Force -Path $stateBackup | Out-Null
    Get-ChildItem $stateDir -File |
        Where-Object { $_.Name -notlike '*.bak' -and $_.Name -notlike '*.pre-migration-*' } |
        Copy-Item -Destination $stateBackup
    Say 'state files backed up'
}
robocopy $dst (Join-Path $backup 'prod') /E `
    /XD .venv .git logs __pycache__ .run .deploy-backup .wt .pytest-tmp .pytest_cache .tmp `
    /XF *.log *.log.* *.bak /R:2 /W:2 /NFL /NDL /NJH /NP | Out-Null
Say ("prod code backup exit=" + $LASTEXITCODE)

# 备份保留最近 3 份：历史备份曾把旧备份一起复制，导致目录指数级膨胀
Get-ChildItem (Join-Path $src '.deploy-backup') -Directory -ErrorAction SilentlyContinue |
    Sort-Object Name | Select-Object -SkipLast 3 |
    ForEach-Object { Remove-Item $_.FullName -Recurse -Force -ErrorAction SilentlyContinue }

# ---------------- 2. hash before sync ----------------
$before = @{}
foreach ($f in $daemonFiles) { $before[$f] = Hash-File (Join-Path $dst $f) }

# ---------------- 3. sync ----------------
Say 'robocopy sync...'
# /XF *.log：运行中的守护进程/节点写着自己的日志，robocopy 遇到被占用的文件会按
# /R 次数重试，默认 100 万次 × 30 秒 = 永远卡住（2026-11-12 实际卡了 12 分钟）。
# 日志本来也不该从 dev 覆盖到 prod。重试限制在 2 次 × 2 秒，宁可报错也别静默卡死。
robocopy $src $dst /E `
    /XF config.json .rc.cookies .rc.cookies.dev *.log *.log.* `
    /XD logs __pycache__ .venv .git .run .deploy-backup .wt .pytest-tmp .pytest_cache .tmp `
    /R:2 /W:2 /NFL /NDL /NJH /NP | Out-Null
$rc = $LASTEXITCODE
Say ("sync exit=" + $rc)
if ($rc -ge 8) { Say 'sync failed'; exit 1 }

# 发布戳与代码版本分开：build 用于静态资源缓存，commit 用于跨实例比对
Write-DeployVersion (Join-Path $dst '.deploy-version') $stamp $codeVersion
if (-not (Update-SummaryBuild (Join-Path $dst 'update-summary.json') $stamp)) {
    Say 'update summary build bind failed'; exit 1
}
Say ('update summary bound build=' + $stamp)

# session broker 持有 ConPTY/SSH 会话；先确保 broker 在线，再重启 front。
# 已运行的 broker 会由自身重复实例检查直接退出，不会打断会话。
Start-Vbs 'start-session-broker-local.vbs'
Start-Vbs 'start-session-broker-ssh.vbs'

$localChanged = $false
$sshChanged = $false
foreach ($f in $localFiles) {
    if ($before[$f] -ne (Hash-File (Join-Path $dst $f))) { $localChanged = $true }
}
foreach ($f in $sshFiles) {
    if ($before[$f] -ne (Hash-File (Join-Path $dst $f))) { $sshChanged = $true }
}
# 守护进程没在跑也必须拉起来, 否则新 web 的代理会 503
$localChanged = $localChanged -or (Test-DaemonStale $localPort $localFiles)
$sshChanged = $sshChanged -or (Test-DaemonStale $sshPort $sshFiles)
Say ("daemon restart needed: local=" + $localChanged + " ssh=" + $sshChanged)

# ---------------- 4. restart daemons if needed ----------------
if (($localChanged -or $sshChanged) -and $SkipDaemonRestart) {
    Say 'daemon restart SKIPPED (-SkipDaemonRestart); existing sessions preserved'
}
else {
    if ($localChanged) {
        Stop-Port $localPort
        Start-Vbs 'start-locald.vbs'
        if (-not (Wait-Http ("http://127.0.0.1:{0}/health" -f $localPort) 20)) { Say 'locald failed to start' }
    }
    if ($sshChanged) {
        Stop-Port $sshPort
        Start-Vbs 'start-sshd.vbs'
        if (-not (Wait-Http ("http://127.0.0.1:{0}/health" -f $sshPort) 20)) { Say 'sshd failed to start' }
    }
}

# ---------------- 5. restart web ----------------
if (-not $SkipWebRestart) {
    Stop-Port $webPort
    Start-Vbs 'start-hidden.vbs'
    if (-not (Wait-Http ("http://127.0.0.1:{0}/login" -f $webPort) 25)) { Say 'web failed to start' }
}

# ---------------- 6. smoke ----------------
$smokeOk = $true
if (-not $SkipSmoke) {
    Say 'smoke...'
    try {
        $cfg = Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $base = "http://127.0.0.1:$webPort"
        $login = Invoke-WebRequest -Uri ($base + '/login') -Method Post `
            -Body @{ password = $cfg.password } -SessionVariable sess -UseBasicParsing
        $version = Invoke-RestMethod -Uri ($base + '/api/version') -WebSession $sess
        $summary = Invoke-RestMethod -Uri ($base + '/api/control/summary') -WebSession $sess
        $inbox = Invoke-WebRequest -Uri ($base + '/inbox') -WebSession $sess -UseBasicParsing
        $term = Invoke-RestMethod -Uri ($base + '/api/terminal/sessions') -WebSession $sess
        Say ("smoke build=" + $version.build + " inbox=" + $inbox.StatusCode +
             " services=" + $summary.services.Count)
        if (-not $version.build) { $smokeOk = $false }
        if ($version.commit -ne [string]$codeVersion.commit) {
            Say ("smoke code version mismatch: " + $version.commit + " != " + $codeVersion.commit)
            $smokeOk = $false
        }
        if ($inbox.StatusCode -ne 200) { $smokeOk = $false }
        if ($null -eq $term.sessions) { $smokeOk = $false }
        foreach ($svc in $summary.services) {
            if ($svc.kind -ne 'web' -and $svc.configured -and -not $svc.ok) {
                Say ("service down: " + $svc.kind)
                $smokeOk = $false
            }
        }
    } catch {
        Say ("smoke exception: " + $_.Exception.Message)
        $smokeOk = $false
    }
}

if (-not $smokeOk) {
    Say 'SMOKE FAILED -> rollback'
    $prodBackup = Join-Path $backup 'prod'
    if (Test-Path $prodBackup) {
        robocopy $prodBackup $dst /E /XD .venv .git logs __pycache__ .run .deploy-backup .wt `
            /XF *.log /R:2 /W:2 /NFL /NDL /NJH /NP | Out-Null
    }
    if (Test-Path (Join-Path $backup 'config.json')) {
        Copy-Item (Join-Path $backup 'config.json') $cfgPath -Force
    }
    Stop-Port $webPort
    Start-Vbs 'start-hidden.vbs'
    if (-not (Test-Http ("http://127.0.0.1:{0}/health" -f $localPort))) { Stop-Port $localPort; Start-Vbs 'start-locald.vbs' }
    if (-not (Test-Http ("http://127.0.0.1:{0}/health" -f $sshPort))) { Stop-Port $sshPort; Start-Vbs 'start-sshd.vbs' }
    Say 'rollback done'
    exit 1
}

# ---------------- 6.5 公告（批次 BD）：冒烟通过后发完成通告 ----------------
# 预告在流程最开始已发（无条件）；活干完、烟冒完，完成通告同样是义务。文案为
# 2026-11-17 用户定稿；-AnnounceSummary 为空则省略末句。
$announceDoneText = ('系统更新已完成。更新期间暂停的任务已自动接回；网页如遇断连，刷新即可。' +
    $(if ($AnnounceSummary) { '本次更新：' + $AnnounceSummary } else { '' }))
Send-Announce 'info' $announceDoneText

# ensure exactly one watchdog is running (it self-locks)
Start-Vbs 'start-watchdog.vbs'

Say ("DONE build=" + $stamp)
exit 0