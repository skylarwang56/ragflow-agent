# Masked local input only. Never print any credential characters.
function Get-BrflowQwenKeyProblem {
    param([string]$Candidate)
    $value = $Candidate.Trim()
    if (-not $value) { return "empty" }
    if ($value.StartsWith("Bearer ", [StringComparison]::OrdinalIgnoreCase)) { return "bearer_prefix" }
    if ($value.StartsWith('"') -or $value.StartsWith("'") -or $value.EndsWith('"') -or $value.EndsWith("'")) { return "wrapped_in_quotes" }
    foreach ($character in $value.ToCharArray()) {
        if ([char]::IsControl($character)) { return "control_character" }
    }
    foreach ($character in $value.ToCharArray()) {
        if ([char]::IsWhiteSpace($character)) { return "internal_whitespace" }
    }
    foreach ($character in $value.ToCharArray()) {
        if ([int]$character -gt 126) { return "non_ascii" }
    }
    return ""
}

function Read-BrflowQwenKey {
    param([string]$Candidate = "")
    try {
        while ($true) {
            if ($Candidate) {
                $problem = Get-BrflowQwenKeyProblem -Candidate $Candidate
                if (-not $problem) { return $Candidate.Trim() }
                Write-Host "API Key format rejected: $problem. Copy the raw Key only; no Bearer prefix or quotes."
                $Candidate = $null
            }
            $secureInput = Read-Host "Bailian API Key (hidden; not saved to disk)" -AsSecureString
            try {
                $Candidate = [System.Net.NetworkCredential]::new("", $secureInput).Password
            } finally {
                $secureInput.Dispose()
                $secureInput = $null
            }
        }
    } finally {
        $Candidate = $null
    }
}
