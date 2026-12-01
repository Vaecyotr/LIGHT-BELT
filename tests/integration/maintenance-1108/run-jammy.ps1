param(
    [string]$Distro = 'LightBelt-Audio-Jammy-20261129',
    [string]$Python = '/tmp/light-belt-1108-venv/bin/python',
    [switch]$Baseline,
    [switch]$Round2,
    [string]$LogDirectory
)

if ($Baseline -and $Round2) { throw 'Choose either Baseline or Round2' }
if (!$LogDirectory) {
    $LogDirectory = if ($Round2) { 'tmp\maintenance-1108-round2' } else { 'tmp\maintenance-1108-av' }
}

$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..\..')).Path
$drive = $repo.Substring(0, 1).ToLowerInvariant()
$repoWsl = "/mnt/$drive$($repo.Substring(2).Replace('\', '/'))"

$logDirectory = Join-Path $repo $LogDirectory
New-Item -ItemType Directory -Path $logDirectory -Force | Out-Null
$logName = if ($Round2) { 'jammy-round2.log' } elseif ($Baseline) { 'jammy-baseline.log' } else { 'jammy-current.log' }
$logPath = Join-Path $logDirectory $logName
$sourceRoot = $repoWsl
if ($Baseline) {
    $sourceRoot = "$repoWsl/tmp/maintenance-1108-av/source-head"
}

$wslArgs = @(
    '-d', $Distro,
    '-u', 'root',
    '--',
    'env', "LIGHT_BELT_PROBE_PYTHON=$Python",
    'bash', "$repoWsl/tests/integration/maintenance-1108/run-isolated.sh",
    $repoWsl, $sourceRoot
)
if ($Baseline) {
    $wslArgs += '--baseline'
} elseif ($Round2) {
    $wslArgs += '--round2'
}

& wsl.exe @wslArgs 2>&1 | Tee-Object -FilePath $logPath
$result = $LASTEXITCODE
Write-Output "Jammy integration exit code $result. Log saved to $logPath"
exit $result
