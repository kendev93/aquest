# 对解压目录中的 Windows 可执行文件与动态库做代码签名。
#
# 用法：
#   powershell -File packaging/windows/sign.ps1 -Root <解压目录>
#
# 凭据（二选一）：
#   AQUEST_WINDOWS_CERT_PFX + AQUEST_WINDOWS_CERT_PASSWORD
#   AQUEST_WINDOWS_CERT_THUMBPRINT（证书已在当前用户证书存储中）
# 可选：
#   AQUEST_TIMESTAMP_URL（默认 http://timestamp.digicert.com）

param(
    [Parameter(Mandatory = $true)]
    [string]$Root
)

$ErrorActionPreference = "Stop"

$signtool = Get-Command "signtool.exe" -ErrorAction SilentlyContinue
if (-not $signtool) {
    $kits = Get-ChildItem "${env:ProgramFiles(x86)}\Windows Kits\10\bin" -Directory -ErrorAction SilentlyContinue |
        Sort-Object Name -Descending
    foreach ($kit in $kits) {
        $candidate = Join-Path $kit.FullName "x64\signtool.exe"
        if (Test-Path $candidate) {
            $signtool = $candidate
            break
        }
    }
}
if (-not $signtool) {
    throw "找不到 signtool.exe，请安装 Windows SDK 或在 PATH 中提供 signtool"
}

$timestamp = if ($env:AQUEST_TIMESTAMP_URL) { $env:AQUEST_TIMESTAMP_URL } else { "http://timestamp.digicert.com" }
$signArgs = @("sign", "/fd", "SHA256", "/tr", $timestamp, "/td", "SHA256")
if ($env:AQUEST_WINDOWS_CERT_PFX) {
    if (-not $env:AQUEST_WINDOWS_CERT_PASSWORD) {
        throw "配置了 AQUEST_WINDOWS_CERT_PFX 但没有 AQUEST_WINDOWS_CERT_PASSWORD"
    }
    $signArgs += @("/f", $env:AQUEST_WINDOWS_CERT_PFX, "/p", $env:AQUEST_WINDOWS_CERT_PASSWORD)
} elseif ($env:AQUEST_WINDOWS_CERT_THUMBPRINT) {
    $signArgs += @("/sha1", $env:AQUEST_WINDOWS_CERT_THUMBPRINT)
} else {
    throw "缺少 Windows 签名凭据（AQUEST_WINDOWS_CERT_PFX 或 AQUEST_WINDOWS_CERT_THUMBPRINT）"
}

$files = Get-ChildItem -Path $Root -Recurse -File |
    Where-Object { @(".exe", ".dll", ".pyd") -contains $_.Extension.ToLowerInvariant() }
if (-not $files) {
    throw "目录中没有找到需要签名的二进制文件：$Root"
}

$signed = 0
foreach ($file in $files) {
    & $signtool @signArgs $file.FullName
    if ($LASTEXITCODE -ne 0) {
        throw "签名失败：$($file.FullName)"
    }
    $signed += 1
}
Write-Host "已签名 $signed 个文件"
