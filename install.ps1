# cutwright 一键安装：把技能装进各客户端目录，把「剪匠」预设装进 DSH。
#
#   .\install.ps1                  # 装全部已知位置
#   .\install.ps1 -Target dsh      # 只装 DSH 技能
#   .\install.ps1 -Force           # 覆盖已有（默认遇到同名目录会跳过）
#
# 为什么需要这一层：本机 python 可能是 Microsoft Store 的 stub（跑起来 exit 9009），
# 而每台机器上 Python 的位置又不一样。这里按 py -3 → python → python3 → DSH 自带的
# 顺序找第一个真能跑的：不只看 PATH 里有没有，还实际执行一次再判断版本。
param(
    [string]$Target = "all",
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$installer = Join-Path $here "skills\cutwright\scripts\install.py"
if (-not (Test-Path $installer)) {
    throw "找不到 $installer —— 这个脚本要放在仓库根目录跑（或用完整路径调用）"
}

$python = $null
$pythonArgs = @()

if (-not $python) {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $v = & py -3 -c "import sys; print(sys.version_info[0])" 2>$null
        if ($LASTEXITCODE -eq 0 -and "$v".Trim() -eq "3") {
            $python = "py"
            $pythonArgs = @("-3")
        }
    }
}

if (-not $python) {
    if (Get-Command python -ErrorAction SilentlyContinue) {
        $v = & python -c "import sys; print(sys.version_info[0])" 2>$null
        if ($LASTEXITCODE -eq 0 -and "$v".Trim() -eq "3") {
            $python = "python"
        }
    }
}

if (-not $python) {
    if (Get-Command python3 -ErrorAction SilentlyContinue) {
        $v = & python3 -c "import sys; print(sys.version_info[0])" 2>$null
        if ($LASTEXITCODE -eq 0 -and "$v".Trim() -eq "3") {
            $python = "python3"
        }
    }
}

if (-not $python) {
    $bundled = Join-Path $env:USERPROFILE ".dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
    if (Test-Path $bundled) { $python = $bundled }
}

if (-not $python) {
    Write-Host "没找到可用的 Python 3。装一个 Python 3.9+ 再跑，或者用 DSH 自带的解释器：" -ForegroundColor Yellow
    Write-Host ('  & "$env:USERPROFILE\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe" ' +
                '"' + $installer + '" --target ' + $Target)
    exit 1
}

$cmdArgs = @($installer, "--target", $Target)
if ($Force) { $cmdArgs += "--force" }
& $python @pythonArgs @cmdArgs
exit $LASTEXITCODE
