# gameLauncher

Ta ludothèque perso, inspirée de Backloggd, avec un profil façon Letterboxd. Tout tourne en local sur ton PC.

- **Profil** : grande bannière avec l'affiche d'un jeu, avatar, bio, 4 jeux favoris, « En ce moment », activité récente, critiques, histogramme des notes, compteurs.
- **Ludothèque** : jaquettes et affiches téléchargées automatiquement, statuts (À jouer, En cours, Terminé, 100 %, Abandonné, Envie…), notes en demi-étoiles, coups de cœur, critiques.
- **Scan du PC** : jeux Steam (toutes les bibliothèques) et Epic Games installés.
- **Compte Steam** : import de tous tes jeux avec le temps de jeu (clé API Steam gratuite).
- **Chrono automatique** : une session démarre quand un jeu installé tourne et s'arrête quand tu le quittes. Sessions manuelles possibles (PS5, Switch…).
- **Journal**, **listes** (classées ou non) et **stats**.
- **Catalogue** : recherche Steam sans clé ; jeux console avec une clé [RAWG](https://rawg.io/apidocs) gratuite.

## Installation (Windows)

1. Installe [Python 3](https://www.python.org/downloads/) en cochant « Add python.exe to PATH ».
2. Télécharge le zip de la [dernière version](../../releases/latest) et dézippe-le.
3. Double-clique sur `gameLauncher.exe`. L'appli s'ouvre dans ton navigateur (http://127.0.0.1:8765).

Garde la fenêtre noire ouverte (réduite si tu veux) : c'est elle qui chronomètre tes sessions.

Sans le `.exe` : `python gamelauncher.py`. Optionnel : `pip install psutil` pour une détection des jeux plus légère.

## Comment c'est fait

| Fichier | Rôle |
|---|---|
| `gamelauncher.py` | Serveur local en Python (bibliothèque standard uniquement) : base SQLite, scan Steam/Epic, API Steam, téléchargement des images, chrono |
| `index.html` | Interface (HTML, CSS, JavaScript sans framework) |
| `launcher/main.go` | Code du petit `gameLauncher.exe` qui lance `gamelauncher.py` |

Tes données restent sur ta machine : `gamelauncher.db` (base SQLite), `covers/` (jaquettes et affiches) et `avatar.*`. Ces fichiers sont exclus du dépôt.

Recompiler le lanceur : `cd launcher && GOOS=windows GOARCH=amd64 go build -o ../gameLauncher.exe .`
