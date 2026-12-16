# Cree 2 raccourcis sur le Bureau : l'appli JOUEUR (site en ligne) et l'appli ADMIN (page privee).
# Ils s'ouvrent comme de vraies applis, sans barre d'adresse.  Clic droit > Executer avec PowerShell.
$site = "https://cart-boosted.onrender.com"
$admin = Join-Path $PSScriptRoot "prive\admin.html"
$chrome = @("$env:ProgramFiles\Google\Chrome\Application\chrome.exe","${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe","${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe","$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $chrome) { Write-Host "Chrome ou Edge introuvable."; exit 1 }
$desk = [Environment]::GetFolderPath("Desktop")
$sh = New-Object -ComObject WScript.Shell
function Make($name, $target, $icon) {
  $l = $sh.CreateShortcut((Join-Path $desk "$name.lnk"))
  $l.TargetPath = $chrome; $l.Arguments = "--app=`"$target`""
  if ($icon -and (Test-Path $icon)) { $l.IconLocation = $icon }
  $l.Save(); Write-Host "Cree : $name"
}
Make "Cart Boosted (joueur)" $site (Join-Path $PSScriptRoot "icon-192.png")
if (Test-Path $admin) { Make "Cart Boosted (ADMIN)" ("file:///" + ($admin -replace '\\','/')) "" } else { Write-Host "prive\admin.html introuvable." }
