# JobPilot — phases 1 et 2

## Installation (Windows)

1. Dézippe le dossier `jobpilot` (par exemple dans `Documents`).
2. Double-clique sur **`lancer_jobpilot.bat`**.
   - Python est installé automatiquement s'il manque, puis les dépendances.
   - JobPilot s'ajoute au démarrage de Windows.
   - Le tableau de bord s'ouvre sur http://localhost:8765
3. Ouvre l'onglet **Réglages** et suis les sections une par une : chaque section a un
   bouton « Enregistrer et tester » qui te dit si c'est bon.

Garde la fenêtre noire ouverte (tu peux la réduire) : c'est elle qui fait tourner les
tâches automatiques.

## Ce qui tourne tout seul

| Tâche | Fréquence |
|---|---|
| Collecte des offres (France Travail, Adzuna) + score par Claude | 8h, 13h, 18h |
| Rédaction des lettres (lettre PDF + e-mail) pour les meilleures offres | toutes les 20 min |
| Envoi par e-mail des candidatures dont l'offre donne une adresse de contact | 1 toutes les ~6 min, jours ouvrés 8h30–18h30, dans la limite du quota |
| Lecture de ta boîte mail : réponses rattachées aux candidatures, statut mis à jour (vu, refus, entretien, test, proposition) | toutes les 30 min |
| Relance unique dans le même fil, sans réponse après 10 jours | 10h07 |
| Récap Telegram | 19h |

**Quota d'envoi** : 20 e-mails/jour la 1re semaine, +20 chaque semaine, plafond 80
(modifiable). Cette montée progressive évite que ta boîte soit classée comme spam.
Une même entreprise ne reçoit jamais deux candidatures en moins de 30 jours.

**Offres sans e-mail de contact** (la majorité) : la lettre est prête. Dans Offres, filtre
« Lettre prête – à déposer sur le site », ouvre l'offre, clique sur « Postuler sur le site » :
la lettre est copiée, la page s'ouvre, tu colles et envoies, puis tu confirmes.

## Claude

JobPilot utilise **Claude Code installé sur ton ordinateur**, donc ton abonnement Claude :
aucune clé API à créer. Si la commande `claude` fonctionne dans un terminal, c'est bon.
Un fort volume de lettres consomme ton quota d'abonnement ; si tu atteins la limite,
baisse « Lettres rédigées par passage » ou colle une clé API dans Réglages.

## Tes données

Tout reste sur ton ordinateur, dans le dossier `data/` (base, CV, lettres, réglages).

## Tests

`python -m pytest` (aucun accès réseau nécessaire).
