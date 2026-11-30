"""Exercise the actual masked console input loop with fictional credentials only."""
import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell launcher")
def test_masked_key_input_reprompts_without_echoing_invalid_or_valid_keys():
    helper = Path(__file__).resolve().parents[2] / "scripts/qwen_credentials.ps1"
    command = """$ErrorActionPreference = 'Stop'
. $args[0]
if ((Get-BrflowQwenKeyProblem ('fictional' + [char]0x200B + '-key')) -ne 'non_ascii') { throw 'Unicode validation failed' }
if ((Get-BrflowQwenKeyProblem "fictional`tkey") -ne 'control_character') { throw 'Control validation failed' }
if ((Get-BrflowQwenKeyProblem 'fictional key') -ne 'internal_whitespace') { throw 'Whitespace validation failed' }
if ((Get-BrflowQwenKeyProblem 'Bearer fictional-key') -ne 'bearer_prefix') { throw 'Prefix validation failed' }
if ((Get-BrflowQwenKeyProblem '"fictional-key"') -ne 'wrapped_in_quotes') { throw 'Quote validation failed' }
$script:reads = 0
function New-FictionalSecureString {
    param([string]$Value)
    $secure = [System.Security.SecureString]::new()
    foreach ($character in $Value.ToCharArray()) { $secure.AppendChar($character) }
    return $secure
}
function Read-Host {
    param($Prompt, [switch]$AsSecureString)
    if (-not $AsSecureString) { throw 'Key prompt must be masked' }
    $script:reads++
    if ($script:reads -eq 1) { return New-FictionalSecureString 'fictional invalid key' }
    if ($script:reads -eq 2) { return New-FictionalSecureString '  fictional-valid-key  ' }
    throw 'Unexpected extra prompt'
}
$value = Read-BrflowQwenKey -Candidate ('fictional' + [char]0x200B + '-inherited-key')
if ($value -ne 'fictional-valid-key' -or $script:reads -ne 2) { throw 'Retry or normalization failed' }
Write-Host 'VALIDATED'
"""
    # -Command positional args are awkward on Windows PowerShell; embed only the trusted path.
    command = command.replace(". $args[0]", ". '" + str(helper).replace("'", "''") + "'")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "VALIDATED" in result.stdout
    assert "fictional" not in result.stdout + result.stderr
