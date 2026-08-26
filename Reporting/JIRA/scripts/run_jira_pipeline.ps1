param(
    [Parameter(Mandatory = $false)]
    [string]$Root = "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\JIRA",

    [Parameter(Mandatory = $false)]
    [string]$ConfigPath = "",

    [Parameter(Mandatory = $false)]
    [ValidateSet("dry-run", "ingest", "reprocess", "api-pull", "api-pull-ingest", "validate-config")]
    [string]$Mode = "dry-run",

    [Parameter(Mandatory = $false)]
    [ValidateSet("baseline", "incremental")]
    [string]$RunType = "incremental",

    [Parameter(Mandatory = $false)]
    [Alias("Input")]
    [string]$InputFile = "",

    [Parameter(Mandatory = $false)]
    [string]$Client = "",

    [Parameter(Mandatory = $false)]
    [string]$Account = "",

    [Parameter(Mandatory = $false)]
    [switch]$FailOnError,
    [Parameter(Mandatory = $false)]
    [switch]$AllowDuplicateHash,

    [Parameter(Mandatory = $false)]
    [bool]$ArchivePreviousExtracts = $true,

    [Parameter(Mandatory = $false)]
    [string]$ExtractArchiveRoot = "",

    [Parameter(Mandatory = $false)]
    [string]$ApiRunLabel = ""
)

function Move-PreviousExtracts {
    param(
        [string]$PipelineRoot,
        [string]$ArchiveRoot
    )

    $extractsPath = Join-Path $PipelineRoot "Extracts"
    if (-not (Test-Path -Path $extractsPath)) {
        return
    }

    $archiveBase = if ($ArchiveRoot -ne "") { $ArchiveRoot } else { Join-Path $PipelineRoot "Extracts_Archive" }
    $today = (Get-Date).Date
    $moved = 0

    $oldFiles = Get-ChildItem -Path $extractsPath -File -Filter '*.csv' | Where-Object { $_.LastWriteTime.Date -lt $today }
    foreach ($file in $oldFiles) {
        $dayFolder = Join-Path $archiveBase ($file.LastWriteTime.ToString("yyyy\\MM\\dd"))
        New-Item -ItemType Directory -Path $dayFolder -Force | Out-Null

        $targetPath = Join-Path $dayFolder $file.Name
        if (Test-Path -Path $targetPath) {
            $base = [System.IO.Path]::GetFileNameWithoutExtension($file.Name)
            $ext = [System.IO.Path]::GetExtension($file.Name)
            $stamp = Get-Date -Format "yyyyMMddTHHmmss"
            $targetPath = Join-Path $dayFolder ("{0}_{1}{2}" -f $base, $stamp, $ext)
        }

        try {
            Move-Item -Path $file.FullName -Destination $targetPath -Force -ErrorAction Stop
            Write-Host ("Archived old extract: {0} -> {1}" -f $file.Name, $targetPath)
            $moved++
        } catch [System.IO.IOException] {
            Write-Warning ("Skipping archive for locked file: {0}" -f $file.FullName)
        }
    }

    if ($moved -gt 0) {
        Write-Host ("Archived {0} previous extract file(s)." -f $moved)
    }
}

$scriptPath = Join-Path $Root "scripts\jira_pipeline.py"
$apiScriptPath = Join-Path $Root "scripts\jira_api_extract.py"
$dashboardScriptPath = Join-Path $Root "scripts\build_team_dashboard_excel.py"
$recommendScriptPath = Join-Path $Root "scripts\build_raid_action_recommendations.py"
$configPath = if ($ConfigPath -ne "") { $ConfigPath } else { Join-Path $Root "config\jira_pipeline_config.json" }

if (-not (Test-Path -Path $scriptPath)) {
    throw "Pipeline script not found at $scriptPath"
}
if (-not (Test-Path -Path $apiScriptPath)) {
    throw "JIRA API extract script not found at $apiScriptPath"
}
if (-not (Test-Path -Path $dashboardScriptPath)) {
    throw "Dashboard build script not found at $dashboardScriptPath"
}
if (-not (Test-Path -Path $recommendScriptPath)) {
    throw "Recommendation workbook script not found at $recommendScriptPath"
}
if (-not (Test-Path -Path $configPath)) {
    throw "Config file not found at $configPath"
}

$config = Get-Content -Raw -Path $configPath | ConvertFrom-Json
$resolvedClient = if ($Client -ne "") { $Client } elseif ($null -ne $config.client -and "$($config.client)".Trim() -ne "") { [string]$config.client } else { "" }
$resolvedAccount = if ($Account -ne "") { $Account } elseif ($null -ne $config.account -and "$($config.account)".Trim() -ne "") { [string]$config.account } else { "" }
if ($resolvedClient -eq "" -or $resolvedAccount -eq "") {
    throw "Client/account must be provided explicitly or present in the selected config."
}
if ($resolvedClient -eq "default_client" -or $resolvedAccount -eq "default_account") {
    throw "Legacy default_client/default_account values are deprecated. Use an engagement-specific config or pass -Client/-Account explicitly."
}

$validateArgs = @(
    $scriptPath,
    "--root", $Root,
    "--config", $configPath,
    "--mode", "validate-config"
)
python @validateArgs
if (-not $?) {
    throw "Config validation failed."
}

if ($Mode -eq "validate-config") {
    return
}

if (($Mode -eq "ingest" -or $Mode -eq "api-pull-ingest") -and $InputFile -eq "" -and $ArchivePreviousExtracts) {
    Move-PreviousExtracts -PipelineRoot $Root -ArchiveRoot $ExtractArchiveRoot
}

if ($Mode -eq "api-pull" -or $Mode -eq "api-pull-ingest") {
    $apiArgs = @(
        $apiScriptPath,
        "--root", $Root,
        "--config", $configPath,
        "--client", $resolvedClient,
        "--account", $resolvedAccount
    )
    $apiArgs += @("--run-type", $RunType)
    if ($ApiRunLabel -ne "") {
        $apiArgs += @("--run-label", $ApiRunLabel)
    }
    if ($FailOnError) {
        $apiArgs += @("--fail-on-error")
    }
    python @apiArgs
    if (-not $?) {
        throw "JIRA API extraction failed."
    }
    if ($Mode -eq "api-pull") {
        return
    }
}

$pipelineMode = if ($Mode -eq "api-pull-ingest") { "ingest" } else { $Mode }

$argsList = @(
    $scriptPath,
    "--root", $Root,
    "--config", $configPath,
    "--mode", $pipelineMode,
    "--client", $resolvedClient,
    "--account", $resolvedAccount
)

if ($InputFile -ne "") {
    $argsList += @("--input", $InputFile)
}
if ($FailOnError) {
    $argsList += @("--fail-on-error")
}
if ($AllowDuplicateHash) {
    $argsList += @("--allow-duplicate-hash")
}

python @argsList

if (-not $?) {
    throw "Pipeline run failed (mode: $pipelineMode). See output above for details."
}

# After any ingest or reprocess run, rebuild the Excel dashboard automatically.
if ($pipelineMode -eq "ingest" -or $pipelineMode -eq "reprocess") {
    Write-Host "Pipeline succeeded. Rebuilding JIRA Team Dashboard Excel..."
    $dashArgs = @(
        $dashboardScriptPath,
        "--root", $Root,
        "--client-label", $resolvedClient,
        "--account-label", $resolvedAccount,
        "--client", $resolvedClient,
        "--account", $resolvedAccount
    )
    python @dashArgs
    if ($?) {
        Write-Host "Dashboard Excel rebuilt successfully."
    } else {
        throw "Dashboard Excel build failed. Pipeline data was ingested successfully, but the refresh did not complete."
    }

    $recommendCfg = $config.outputs.recommendation_workbooks
    $recommendEnabled = $false
    if ($null -ne $recommendCfg -and $null -ne $recommendCfg.enabled) {
        $recommendEnabled = [bool]$recommendCfg.enabled
    }
    if ($recommendEnabled) {
        $routes = @("raid", "change")
        if ($null -ne $recommendCfg.routes -and $recommendCfg.routes.Count -gt 0) {
            $routes = @($recommendCfg.routes)
        }
        $failedRoutes = @()
        foreach ($route in $routes) {
            $routeName = "$route".Trim().ToLower()
            if ($routeName -eq "") { continue }
            Write-Host ("Building {0} action recommendation workbook..." -f $routeName)
            $recommendArgs = @(
                $recommendScriptPath,
                "--root", $Root,
                "--config", $configPath,
                "--client", $resolvedClient,
                "--account", $resolvedAccount,
                "--route", $routeName
            )
            python @recommendArgs
            if ($?) {
                Write-Host ("{0} recommendation workbook built successfully." -f $routeName)
            } else {
                Write-Error ("{0} recommendation workbook build failed." -f $routeName)
                $failedRoutes += $routeName
            }
        }
        if ($failedRoutes.Count -gt 0) {
            throw ("Recommendation workbook build failed for route(s): {0}. Pipeline data was ingested successfully, but the refresh did not complete." -f ($failedRoutes -join ", "))
        }
    }
}
