# Signs the agent-bridge Claude worker profile in to the worker account and shows which
# account it ended up on. The profile folder follows the server: AGENT_BRIDGE_CLAUDE_CONFIG_DIR,
# then claude_config_dir in the config file (AGENT_BRIDGE_CONFIG_PATH, default config.json beside
# this script), then ~/.claude-worker. The variables this script changes are restored when it
# ends, so the calling terminal stays on its own account.
$profileDir = Join-Path $HOME '.claude-worker'
$configPath = if ($env:AGENT_BRIDGE_CONFIG_PATH) { $env:AGENT_BRIDGE_CONFIG_PATH } else { Join-Path $PSScriptRoot 'config.json' }
try {
    $cfg = Get-Content $configPath -Raw -ErrorAction Stop | ConvertFrom-Json
    if ($cfg.claude_config_dir) {
        $profileDir = $cfg.claude_config_dir
    }
} catch { }
if ($env:AGENT_BRIDGE_CLAUDE_CONFIG_DIR) { $profileDir = $env:AGENT_BRIDGE_CLAUDE_CONFIG_DIR }
$profileDir = [Environment]::ExpandEnvironmentVariables($profileDir) -replace '^~', $HOME

# The desktop app hands its own account to child shells through CLAUDE*/ANTHROPIC* variables.
# Clear them for the login, then put them back.
$saved = @{}
Get-ChildItem env: |
    Where-Object { $_.Name -match '^(CLAUDE|ANTHROPIC|USE_LOCAL_OAUTH|USE_STAGING_OAUTH)' -and $_.Name -ne 'CLAUDE_CODE_GIT_BASH_PATH' } |
    ForEach-Object { $saved[$_.Name] = $_.Value; Remove-Item "env:$($_.Name)" }
try {
    $env:CLAUDE_CONFIG_DIR = $profileDir
    Write-Host ""
    Write-Host "Worker profile: $profileDir" -ForegroundColor Cyan
    Write-Host "Sign in with the worker account in the browser that opens." -ForegroundColor Yellow
    Write-Host ""
    claude auth login --claudeai
    Write-Host ""
    Write-Host "Account the worker profile is on now:" -ForegroundColor Cyan
    claude auth status --text
    Write-Host ""
    Write-Host "Check that the account shown above is the worker account. If it is another account, run this script again." -ForegroundColor Yellow
} finally {
    Remove-Item env:CLAUDE_CONFIG_DIR -ErrorAction SilentlyContinue
    foreach ($name in $saved.Keys) { Set-Item "env:$name" $saved[$name] }
}
