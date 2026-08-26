param(
    [Parameter(Mandatory = $false)]
    [string]$Root = "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\JIRA",

    [Parameter(Mandatory = $false)]
    [string]$Client = "default_client",

    [Parameter(Mandatory = $false)]
    [string]$Account = "default_account",

    [Parameter(Mandatory = $false)]
    [ValidateSet("once", "watch")]
    [string]$Mode = "watch",

    [Parameter(Mandatory = $false)]
    [int]$IntervalSeconds = 15
)

function Get-UtcStamp {
    return [DateTime]::UtcNow.ToString("yyyyMMddTHHmmssZ")
}

function Get-RunStamp {
    param(
        [string]$RunFolderName,
        [string]$ClientName,
        [string]$AccountName,
        [datetime]$FallbackTime
    )
    $prefix = "$ClientName" + "_" + "$AccountName" + "_"
    if (-not $RunFolderName.StartsWith($prefix)) {
        return $null
    }
    return $RunFolderName.Substring($prefix.Length)
}

function Get-CanonicalTargetPath {
    param(
        [System.IO.FileInfo]$File,
        [string]$ClientName,
        [string]$AccountName
    )
    $runStamp = Get-RunStamp -RunFolderName $File.Directory.Name -ClientName $ClientName -AccountName $AccountName -FallbackTime $File.LastWriteTimeUtc
    if ([string]::IsNullOrWhiteSpace($runStamp)) {
        return $null
    }
    $ext = $File.Extension.ToLowerInvariant()
    $targetName = "llm_output_{0}_{1}_{2}{3}" -f $ClientName, $AccountName, $runStamp, $ext
    $targetPath = Join-Path $File.Directory.FullName $targetName
    return $targetPath
}

function Is-EligibleFile {
    param(
        [System.IO.FileInfo]$File
    )
    $name = $File.Name.ToLowerInvariant()
    if (-not ($name.EndsWith(".csv") -or $name.EndsWith(".jsonl"))) {
        return $false
    }
    return $name.StartsWith("llm_output")
}

function Is-AlreadyCanonical {
    param(
        [System.IO.FileInfo]$File,
        [string]$ClientName,
        [string]$AccountName
    )
    $runStamp = Get-RunStamp -RunFolderName $File.Directory.Name -ClientName $ClientName -AccountName $AccountName -FallbackTime $File.LastWriteTimeUtc
    if ([string]::IsNullOrWhiteSpace($runStamp)) {
        return $false
    }
    $escapedClient = [Regex]::Escape($ClientName)
    $escapedAccount = [Regex]::Escape($AccountName)
    $escapedRunStamp = [Regex]::Escape($runStamp)
    $pattern = "^llm_output_${escapedClient}_${escapedAccount}_${escapedRunStamp}(?:_[0-9]{8}T[0-9]{6}Z)?\.(csv|jsonl)$"
    return [Regex]::IsMatch($File.Name, $pattern, [Text.RegularExpressions.RegexOptions]::IgnoreCase)
}

function Rename-InsightFiles {
    param(
        [string]$RunsRoot,
        [string]$ClientName,
        [string]$AccountName
    )
    if (-not (Test-Path -Path $RunsRoot)) {
        return 0
    }
    $renamed = 0
    $files = Get-ChildItem -Path $RunsRoot -Recurse -File | Where-Object { Is-EligibleFile -File $_ }
    foreach ($file in $files) {
        if (Is-AlreadyCanonical -File $file -ClientName $ClientName -AccountName $AccountName) {
            continue
        }
        $targetPath = Get-CanonicalTargetPath -File $file -ClientName $ClientName -AccountName $AccountName
        if ([string]::IsNullOrWhiteSpace($targetPath)) {
            continue
        }
        if ([System.StringComparer]::OrdinalIgnoreCase.Equals($file.FullName, $targetPath)) {
            continue
        }
        if (Test-Path -Path $targetPath) {
            $ext = $file.Extension.ToLowerInvariant()
            $runStamp = Get-RunStamp -RunFolderName $file.Directory.Name -ClientName $ClientName -AccountName $AccountName -FallbackTime $file.LastWriteTimeUtc
            $targetPath = Join-Path $file.Directory.FullName ("llm_output_{0}_{1}_{2}_{3}{4}" -f $ClientName, $AccountName, $runStamp, (Get-UtcStamp), $ext)
        }

        $attempt = 0
        $maxAttempts = 6
        while ($attempt -lt $maxAttempts) {
            try {
                Move-Item -Path $file.FullName -Destination $targetPath -Force
                Write-Host ("Renamed: {0} -> {1}" -f $file.Name, (Split-Path -Leaf $targetPath))
                $renamed++
                break
            } catch {
                $attempt++
                if ($attempt -ge $maxAttempts) {
                    Write-Warning ("Failed to rename {0}: {1}" -f $file.FullName, $_.Exception.Message)
                    break
                }
                Start-Sleep -Milliseconds 500
            }
        }
    }
    return $renamed
}

$runsRoot = Join-Path $Root "outputs\insight\runs"
if ($Mode -eq "once") {
    $count = Rename-InsightFiles -RunsRoot $runsRoot -ClientName $Client -AccountName $Account
    Write-Output ("Rename scan complete. Renamed files: {0}" -f $count)
    exit 0
}

Write-Output ("Watching for dropped LLM outputs in: {0}" -f $runsRoot)
Write-Output ("Auto-naming pattern: llm_output_{0}_{1}_<runstamp>.<ext>" -f $Client, $Account)
while ($true) {
    $count = Rename-InsightFiles -RunsRoot $runsRoot -ClientName $Client -AccountName $Account
    if ($count -gt 0) {
        Write-Output ("Cycle complete. Renamed files: {0}" -f $count)
    }
    Start-Sleep -Seconds $IntervalSeconds
}
