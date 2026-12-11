param(
    [ValidateRange(1, 65535)]
    [int]$Port = 8443,
    [ValidateSet('legacy', 'langchain')]
    [string]$DraftWorkflow = 'legacy',
    [ValidateSet('legacy', 'langgraph')]
    [string]$DialogueWorkflow = 'legacy',
    [switch]$List,
    [ValidateSet('legacy', 'langchain', 'langgraph')]
    [string]$GenerationWorkflow = 'legacy'
)

$ErrorActionPreference = 'Stop'
if ($List) {
    $connected = @(Get-NetIPInterface -AddressFamily IPv4 -ConnectionState Connected)
    $physical = @(Get-NetAdapter -Physical | Where-Object Status -eq 'Up')
    $lanAddresses = @(Get-NetIPAddress -AddressFamily IPv4 -AddressState Preferred | Where-Object {
        $_.InterfaceIndex -in $connected.InterfaceIndex -and
            $_.IPAddress -match '^(10\.|172\.(1[6-9]|2[0-9]|3[01])\.|192\.168\.|169\.254\.)'
    } | Sort-Object @{Expression = { $_.InterfaceIndex -notin $physical.ifIndex }}, InterfaceAlias, IPAddress)
    if ($lanAddresses.Count -eq 0) {
        Write-Host 'No connected interface has a private IPv4 address.'
        exit 1
    }
    for ($index = 0; $index -lt $lanAddresses.Count; $index++) {
        $interface = $lanAddresses[$index]
        Write-Host ('[{0}] {1}  https://{2}:{3}' -f ($index + 1), $interface.InterfaceAlias, $interface.IPAddress, $Port)
    }
    return
}

Write-Host '[1] Android emulator on this PC'
Write-Host '[2] Android device on the same LAN'
$mode = Read-Host 'Choose the connection mode, or press Enter to cancel'
if ([string]::IsNullOrWhiteSpace($mode)) { return }

$address = $null
if ($mode -eq '1') {
    $address = '127.0.0.1'
    Write-Host "Android emulator endpoint: https://10.0.2.2:$Port"
} elseif ($mode -eq '2') {
    $connected = @(Get-NetIPInterface -AddressFamily IPv4 -ConnectionState Connected)
    $physical = @(Get-NetAdapter -Physical | Where-Object Status -eq 'Up')
    $lanAddresses = @(Get-NetIPAddress -AddressFamily IPv4 -AddressState Preferred | Where-Object {
        $_.InterfaceIndex -in $connected.InterfaceIndex -and
            $_.IPAddress -match '^(10\.|172\.(1[6-9]|2[0-9]|3[01])\.|192\.168\.|169\.254\.)'
    } | Sort-Object @{Expression = { $_.InterfaceIndex -notin $physical.ifIndex }}, InterfaceAlias, IPAddress)

    if ($lanAddresses.Count -eq 0) {
        Write-Host 'No connected interface has a private IPv4 address. Connect the PC to a LAN and try again.'
        exit 1
    }

    for ($index = 0; $index -lt $lanAddresses.Count; $index++) {
        $interface = $lanAddresses[$index]
        Write-Host ('[{0}] {1}  https://{2}:{3}' -f ($index + 1), $interface.InterfaceAlias, $interface.IPAddress, $Port)
    }
    $selectionText = Read-Host 'Choose the interface shared with the Android device'
    $selection = 0
    if (-not [int]::TryParse($selectionText, [ref]$selection) -or $selection -lt 1 -or $selection -gt $lanAddresses.Count) {
        throw 'Choose a number from the list.'
    }
    $address = $lanAddresses[$selection - 1].IPAddress
} else {
    throw 'Choose 1 for an emulator or 2 for an Android device on the LAN.'
}

$receiver = Join-Path $PSScriptRoot 'desktop_receiver.py'
Write-Host 'Use the address and certificate fingerprint below on Android. Type pair to display a pairing code.'
& python $receiver start --bind $address --port $Port --draft-workflow $DraftWorkflow.ToLowerInvariant() --dialogue-workflow $DialogueWorkflow.ToLowerInvariant() --generation-workflow $GenerationWorkflow.ToLowerInvariant()
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
