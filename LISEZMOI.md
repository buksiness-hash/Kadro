# Kadro : site de génération vidéo avec Agnes AI

Une seule clé API Agnes sert tous les visiteurs. Ils n'ont rien à saisir et ne voient jamais la clé.
Le serveur gère une file d'attente et des limites pour que la clé ne soit pas épuisée.

## 1. Essayer chez vous (Termux)

```bash
pkg update && pkg install python unzip git
unzip kadro-flask.zip && cd kadro-flask
pip install -r requirements.txt
cp .env.example .env
nano .env          # remplacez la valeur par votre clé Agnes
python app.py
```

Ouvrez `http://127.0.0.1:5000`. Créez la clé sur platform.agnes-ai.com.

## 2. Mettre le code sur GitHub (sans la clé)

Le fichier `.gitignore` fourni exclut `.env`, la base de données et les vidéos. Vérifiez quand même avant l'envoi :

```bash
git init
git add .
git status          # .env ne doit PAS apparaître dans la liste
git commit -m "Kadro"
git branch -M main
git remote add origin https://github.com/VOTRE_NOM/kadro.git
git pull origin main --allow-unrelated-histories   # seulement si le dépôt n'était pas vide
git push -u origin main
```

Si une clé a déjà été publiée par erreur, supprimez-la chez Agnes et créez-en une autre : l'effacer d'une version ne suffit pas, elle reste dans l'historique.

## 3. Mettre le site en ligne

GitHub ne fait pas tourner Flask. Il faut un hébergeur Python (Render, Railway, ou un autre) relié à votre dépôt.

- **Installation** : `pip install -r requirements.txt`
- **Démarrage** : `gunicorn app:app --workers 1 --threads 8 --timeout 120 --bind 0.0.0.0:$PORT` (déjà dans le `Procfile`)
- **Variables secrètes** à saisir dans les réglages de l'hébergeur : `AGNES_API_KEY` avec votre clé. C'est là que la clé doit vivre, jamais dans le code.
- Gardez **un seul processus** (`--workers 1`).

### Exemple : Render (offre gratuite)

1. Sur render.com : **New > Web Service**, puis reliez votre dépôt GitHub.
2. **Language** : Python 3. **Build Command** : `pip install -r requirements.txt`. **Start Command** : `gunicorn app:app --workers 1 --threads 8 --timeout 120 --bind 0.0.0.0:$PORT`.
3. Dans les variables d'environnement du service, ajoutez `AGNES_API_KEY` avec votre clé.
4. Lancez le déploiement. Le site apparaît à une adresse en `onrender.com`, et chaque nouvel envoi sur GitHub le redéploie.

Limites de l'offre gratuite de Render : le service se met en veille après 15 minutes sans visite (le réveil prend environ une minute), et les fichiers locaux sont perdus à chaque redémarrage, mise en veille ou redéploiement. Les vidéos enregistrées et les compteurs du jour repartent alors à zéro. Un disque persistant (offre payante) règle ce point.

Railway propose un crédit mensuel gratuit et un petit volume persistant, mais le service s'y met aussi en veille : vérifiez ses conditions actuelles.

## Limites pour protéger la clé

| Variable | Rôle | Défaut |
|---|---|---|
| `KADRO_COOLDOWN` | secondes entre deux envois à Agnes (limite gratuite : 1 vidéo par minute) | `60` |
| `KADRO_VISITOR_DAILY` | vidéos par visiteur et par jour | `3` |
| `KADRO_IP_DAILY` | vidéos par adresse et par jour, `0` = désactivé (à activer seulement si l'hébergeur transmet la vraie adresse du visiteur ; les réseaux mobiles partagent souvent une adresse) | `0` |
| `KADRO_DAILY_SECONDS` | secondes de vidéo par jour pour tout le site | `500` |
| `KADRO_MAX_QUEUE` | personnes en attente au maximum | `10` |
| `KADRO_MAX_DUR` | durée maximale proposée (5, 10, 15 ou 18) | `18` |
| `KADRO_KEEP_DAYS` | jours de conservation des vidéos | `7` |
| `KADRO_ABANDON` | secondes sans nouvelles avant d'annuler une demande en file | `90` |
| `KADRO_PROXIES` | relais devant le serveur (hébergeur : `1`, chez vous : `0`) | `1` |
| `KADRO_SALT` | texte secret qui protège les adresses enregistrées | `kadro` |

Le plafond de 500 secondes par jour est une valeur prudente : je n'ai pas pu confirmer le quota exact du compte gratuit d'Agnes. Ajustez-le d'après votre tableau de bord.

## Ce que le serveur fait

- Chaque visiteur reçoit un cookie anonyme. Il ne peut avoir qu'une vidéo en cours à la fois.
- Les demandes attendent leur tour. La page affiche la position et l'attente estimée, et le visiteur peut quitter la file sans perdre son quota.
- Une demande abandonnée (page fermée pendant l'attente) est annulée et ne compte pas.
- Si la page est rechargée pendant un rendu, la génération reprend à l'écran.
- Quand Agnes termine, la vidéo est copiée sur le serveur et le lien est personnel (adresse non devinable).

## Données conservées

La base `data/kadro.db` garde les textes saisis, le cookie anonyme et une version hachée de l'adresse, pendant 30 jours. Si le site est public, indiquez-le à vos visiteurs.

## Si quelque chose ne marche pas

```bash
KADRO_DEBUG=1 python app.py
```

affiche les réponses brutes d'Agnes dans le terminal. La documentation d'Agnes lue ne détaille pas le format exact des réponses de suivi : le serveur cherche `video_id`, `status`, `progress` et `video_url` où qu'ils soient. Si Agnes utilise d'autres noms, le changement se fait dans les fonctions `find_*` de `app.py`.

Avant d'ouvrir le site au public, vérifiez les conditions d'utilisation d'Agnes : je n'ai pas pu lire ce qu'elles disent sur l'usage d'une clé pour un service public.

## Taille et durée

Les durées proposées sont 5, 10, 15 et 18 s (121, 241, 361 et 441 images à 24 i/s, maximum d'Agnes). La taille envoyée est toujours 1152×768, la seule confirmée. Les formats 9:16 et 1:1 sont obtenus en recadrant la vidéo dans la page. Pour tester d'autres tailles, modifiez `SIZE` dans `app.py`.
