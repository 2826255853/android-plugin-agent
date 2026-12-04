param(
    [ValidateRange(1, 65535)]
    [int]$Port = 8443,
    [switch]$List
)

$ErrorActionPreference = 'Stop'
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
if ($List) { return }

$choice = Read-Host 'Enter the number for the interface shared with the phone, or press Enter to cancel'
if ([string]::IsNullOrWhiteSpace($choice)) { return }
$selection = 0
if (-not [int]::TryParse($choice, [ref]$selection) -or $selection -lt 1 -or $selection -gt $lanAddresses.Count) {
    throw 'Choose a number from the list.'
}

$receiver = Join-Path $PSScriptRoot 'desktop_receiver.py'
$address = $lanAddresses[$selection - 1].IPAddress
Write-Host 'Use the address and certificate fingerprint below on Android. Type pair to display a pairing code.'
& python $receiver start --bind $address --port $Port
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
