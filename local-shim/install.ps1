# jev-local 判断栈安装脚本（Windows）
# 用法示例：
#   powershell -ExecutionPolicy Bypass -File local-shim\install.ps1 `
#     -BackendUrl "http://127.0.0.1:33000/v1/chat/completions" `
#     -Model "glm-5" -TokenFile "$env:USERPROFILE\.agents\.env" -TokenVar "key" -Auto
# 不带 -Auto 时只打印将执行的改动（dry-run）。
param(
  [Parameter(Mandatory = $true)][string]$BackendUrl,
  [Parameter(Mandatory = $true)][string]$Model,
  [Parameter(Mandatory = $true)][string]$TokenFile,
  [string]$TokenVar = "key",
  [switch]$Auto
)
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$shimDir = Join-Path $repo "local-shim"
$homeDir = $env:USERPROFILE
$agentsSkills = Join-Path $homeDir ".agents\skills"
$agentsHooks = Join-Path $homeDir ".agents\hooks"
$configPath = Join-Path $homeDir ".zcode\cli\config.json"

function Info($m) { Write-Host "[install] $m" }

# 1) 技能
foreach ($s in @("jev-usage")) {
  $src = Join-Path $shimDir "skills\$s"
  $dst = Join-Path $agentsSkills $s
  if (Test-Path $src) {
    Info "skill $s -> $dst $(if($Auto){'(copy)'}else{'(dry-run)'})"
    if ($Auto) { Copy-Item $src $dst -Recurse -Force }
  } else { Info "skill $s MISSING in repo (skip)" }
}
$stackSrc = Join-Path $agentsSkills "jev-local-stack"
if (Test-Path $stackSrc) { Info "jev-local-stack (ops skill) already installed at $stackSrc (skip)" }

# 2) hook 脚本
New-Item $agentsHooks -ItemType Directory -Force | Out-Null
$hookDst = Join-Path $agentsHooks "jev-webfetch-screen.mjs"
Info "hook script -> $hookDst $(if($Auto){'(copy)'}else{'(dry-run)'})"
if ($Auto) { Copy-Item (Join-Path $shimDir "hooks\jev-webfetch-screen.mjs") $hookDst -Force }

# 3) config.json：MCP + hook 注册（带备份）
if ($Auto) {
  # 带时间戳的备份，不覆盖旧备份（固定名备份会被下一次安装覆盖，回退点就丢了）
  $bakPath = "$configPath.bak-$(Get-Date -Format 'yyyyMMdd-HHmm')"
  Copy-Item $configPath $bakPath
  Info "config backed up -> $bakPath"
}
$launchPath = Join-Path $shimDir "jev-local-launcher.mjs"
$mcpSnippet = @{
  type = "stdio"; command = "node"; args = @($launchPath)
  env = @{
    JEV_PROVIDER = "compatible"; JEV_API_BASE_URL = "http://127.0.0.1:8917/"
    JEV_API_KEY = "local-shim"; JEV_MCP_MODEL = $Model
    JEV_MCP_REQUEST_TIMEOUT_MS = "300000"
    JEV_SHIM_UPSTREAM = $BackendUrl; JEV_SHIM_MODEL = $Model
    JEV_SHIM_TOKEN_FILE = $TokenFile; JEV_SHIM_TOKEN_VAR = $TokenVar
  }
  protocolVersion = "legacy"; timeoutMs = 360000
}
Info "MCP entry jev-local: launcher=$launchPath upstream=$BackendUrl model=$Model $(if(-not $Auto){'(dry-run)'})"
Info "hook registration: PostToolUse matcher=WebFetch -> $hookDst $(if(-not $Auto){'(dry-run)'})"
if ($Auto) {
  $cfg = Get-Content $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
  $cfg.mcp.servers | Add-Member -Force -MemberType NoteProperty -Name "jev-local" -Value $mcpSnippet
  $hookCmd = "node `"$hookDst`""
  $ptu = $cfg.hooks.events.PostToolUse
  if ($null -eq $ptu) {
    $cfg.hooks.events | Add-Member -Force -MemberType NoteProperty -Name "PostToolUse" -Value @()
    $ptu = $cfg.hooks.events.PostToolUse
  }
  $exists = $false
  foreach ($blk in $ptu) { foreach ($h in $blk.hooks) { if ($h.command -match "jev-webfetch-screen") { $exists = $true } } }
  if (-not $exists) {
    $ptu += @{ matcher = "WebFetch"; hooks = @(@{ type = "command"; command = $hookCmd; enabled = $true; timeout = 120 }) }
  }
  $cfg | ConvertTo-Json -Depth 20 | Set-Content $configPath -Encoding UTF8
  Info "config.json updated (MCP + hook). 重开 ZCode 会话生效。"
}

# 4) 验收提示
Info "安装后验收：python $shimDir\jev-freeze-check.py --restore ; python $shimDir\jev-probe.py ; python $shimDir\jev-bench.py --endpoint http://127.0.0.1:8917/ --allow-production-port --label install-check"
