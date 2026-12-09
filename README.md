# Cart Boosted

Jeu de cartes à collectionner (fan-made) : boosters, collection, deck de 7 cartes, combats (table, arène virtuelle, duel entre amis), skins de bêtes, potions, armes, événements, 12 saisons avec générique, passe de combat.

## Contenu
- `Cart-Boosted.html` (le jeu), `manifest.webmanifest`, `sw.js`, `icon-192.png`, `icon-512.png` : le jeu.
- `server.py`, `requirements.txt`, `render.yaml` : le serveur (sert le jeu, écrans en direct pour l admin avec l accord des joueurs, cartes signées, tombola de fin de journée, enchères entre joueurs).
- `tests/` : tests automatiques (`npm test`, Python + aiohttp requis pour les tests du serveur).
- `prive/` : outil admin (`admin.html`), son générateur et ses tests. **À ne jamais mettre sur GitHub.**

## Mise en ligne
- Avec écrans en direct : Render « Web Service » (Python), variable `ADMIN_PASSWORD` obligatoire.
- Sans écrans en direct : Render « Static Site » (le jeu marche pareil, le partage d'écran est simplement absent).
