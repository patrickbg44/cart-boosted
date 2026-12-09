# Sauvegarde automatique + envoi sur GitHub (Render se met à jour tout seul).
# Utilisation : clic droit sur le fichier > Exécuter avec PowerShell
Set-Location -Path $PSScriptRoot
git add -A
$changes = git status --porcelain
if ($changes) {
  git commit -m ("Sauvegarde du " + (Get-Date -Format "dd/MM/yyyy HH:mm"))
} else {
  Write-Host "Rien de nouveau à sauvegarder."
}
git push origin main
Write-Host "Terminé."
