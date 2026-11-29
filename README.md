# gameLauncher

Ta ludothèque perso, inspirée de Backloggd, avec un profil façon Letterboxd. Tout tourne en local sur ton PC.

- **Profil** : grande bannière avec l'affiche d'un jeu, avatar, bio, 4 jeux favoris, « En ce moment », activité récente, critiques, histogramme des notes, compteurs.
- **Ludothèque** : jaquettes et affiches téléchargées automatiquement, statuts (À jouer, En cours, Terminé, 100 %, Abandonné, Envie…), notes en demi-étoiles, coups de cœur, critiques.
- **Scan du PC** : jeux Steam (toutes les bibliothèques), y compris ceux joués puis désinstallés, et WoW Forever (Battle.net).
- **Compte Steam** : tous tes jeux possédés, même jamais lancés, avec le temps de jeu exact et les **succès** (icônes, rareté, progression). Clé API Steam gratuite.
- **Temps de jeu même appli fermée** : synchro Steam toutes les 30 min ; le temps joué pendant que gameLauncher était fermé devient une session « Steam ».
- **Fiche détaillée par jeu** : temps total, 2 dernières semaines, ce mois-ci, sessions, durée moyenne, plus longue session, jours joués, graphiques par semaine et par jour.
- **Chrono automatique** : une session démarre quand un jeu installé tourne et s'arrête quand tu le quittes. Sessions manuelles possibles (PS5, Switch…).
- **Succès sans clé API** : liste officielle Steam (icônes, rareté) à cocher, ou automatique avec le compte Steam ; succès perso pour les autres jeux.
- **Temps pour finir** (HowLongToBeat) : histoire, extras, 100 %, et le temps qu'il te reste.
- **Profil complet** : statut, pronoms, liens, genres, plateformes, couleur de l'appli, bannière perso, badges, bilan de l'année, sections à afficher.
- **Actus de tes jeux** : annonces et patchs via l'API publique Steam News (titre, date, source, court extrait et lien vers l'article d'origine).
- **Cartes à collectionner** : chaque jeu a son set (personnages, boss, armes, lieux… tirés du wiki communautaire du jeu), du commun au légendaire holographique. Boosters gagnés en jouant, comme sur Steam, et classeur de complétion. Cartes au format réel, sachets en aluminium à déchirer, et visionneuse pour examiner chaque carte en grand (inclinaison, verso, navigation).
- **85 badges** en bronze, argent, or et platine, dont des badges secrets, avec notification animée.
- **Animations** : écran d'ouverture et transitions fluides entre les pages.
- **Joueurs en ligne** : compteur anonyme des personnes qui ont l'appli ouverte.
- **Mises à jour automatiques** depuis les Releases GitHub, sans réinstaller.
- **Journal**, **listes** (classées ou non) et **stats**.
- **Catalogue** : recherche Steam sans clé ; jeux console avec une clé [RAWG](https://rawg.io/apidocs) gratuite.

## Installation (Windows)

1. Installe [Python 3](https://www.python.org/downloads/) en cochant « Add python.exe to PATH ».
2. Télécharge **[gameLauncher.exe](../../releases/latest/download/gameLauncher.exe)** et lance-le : il installe tout seul l'appli dans `%LOCALAPPDATA%\Programs\gameLauncher`, crée les raccourcis et l'ouvre.

Ou télécharge le [zip](../../releases/latest/download/gameLauncher.zip), dézippe-le où tu veux et lance `gameLauncher.exe`.

Fermer la fenêtre laisse gameLauncher tourner en arrière-plan pour chronométrer tes jeux. Le bouton ⏻ l'arrête complètement. Option « Lancer avec Windows » dans Réglages.

Sans le `.exe` : `python gamelauncher.py`. Optionnel : `pip install psutil` pour une détection des jeux plus légère.

## Comment c'est fait

| Fichier | Rôle |
|---|---|
| `gamelauncher.py` | Serveur local en Python (bibliothèque standard uniquement) : base SQLite, scan Steam et WoW Forever, API Steam (temps de jeu, succès), téléchargement des images, chrono |
| `index.html` | Interface (HTML, CSS, JavaScript sans framework) |
| `launcher/main.go` | Code du petit `gameLauncher.exe` qui lance `gamelauncher.py` sans console |
| `tools/make_icon.py` | Génère l'icône (`gamelauncher.ico`, `icon.png`) et la ressource intégrée au `.exe` |

Tes données restent sur ta machine : `gamelauncher.db` (base SQLite), `covers/` (jaquettes et affiches) et `avatar.*`. Ces fichiers sont exclus du dépôt.

Recompiler le lanceur : `cd launcher && GOOS=windows GOARCH=amd64 go build -ldflags "-H windowsgui" -o ../gameLauncher.exe .`

La fenêtre utilise le mode application de Microsoft Edge (présent sur Windows 10/11), ou de Chrome.

## Publication

À chaque mise à jour de `main`, GitHub Actions compile `gameLauncher.exe`, prépare `gameLauncher.zip` et le publie dans les Releases (version lue dans le fichier `VERSION`).
