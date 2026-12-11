# JobPilot

**JobPilot cherche des offres d'emploi et postule pour toi, tous les jours, tout seul.**

Il collecte les offres (France Travail, HelloWork, Meteojob, sites des recruteurs…), rédige une lettre de motivation à partir de ton CV, envoie les candidatures, lit les réponses des recruteurs et repère les entretiens. Tu suis tout en direct depuis ton ordinateur ou ton téléphone.

## ⬇️ Télécharger

**[Télécharger JobPilot pour Windows (JobPilot-Setup.exe)](https://github.com/xDraysiix/jobpilot/raw/main/JobPilot-Setup.exe)**

Windows 10 ou 11, connexion internet. Gratuit.

## Installation (5 minutes)

1. Télécharge **JobPilot-Setup.exe**. Le navigateur peut afficher « JobPilot-Setup.exe n'est pas fréquemment téléchargé » : c'est normal pour un logiciel récent et non signé.
   - **Edge** : ouvre les téléchargements (**Ctrl + J**), sur le fichier clique **…** → **Conserver** → **Afficher plus** → **Conserver quand même**.
   - **Chrome** : dans les téléchargements, clique **Conserver**.
2. Ouvre le fichier. Si Windows affiche « Windows a protégé votre ordinateur » : clique sur **Informations complémentaires** puis **Exécuter quand même**.
3. Suis l'installation. Une fenêtre noire s'ouvre pendant quelques minutes (installation de Python et des composants) : ne la ferme pas.
4. JobPilot s'ouvre et te pose quelques questions : ton identité, ton CV, les postes recherchés, la zone, les contrats, les exclusions.
5. Va dans **Mes comptes** et connecte-toi à tes sites (France Travail, HelloWork, Meteojob). Tu tapes toi-même tes mots de passe : JobPilot garde seulement la session.
6. C'est tout : JobPilot démarre avec Windows et postule tout seul.

## Ce qu'il faut savoir

- **L'ordinateur doit rester allumé** : c'est lui qui fait le travail. JobPilot empêche la mise en veille tant qu'il tourne.
- **Mettre en pause** : bouton « Mettre en pause » en haut de l'écran d'accueil (ou depuis le téléphone).
- **Sur le téléphone** : Paramètres → Réglages → « Suivre sur mon téléphone ». Scanne le QR code, puis « Ajouter à l'écran d'accueil ». À la maison sur le même Wi-Fi ; partout (4G) avec l'application gratuite Tailscale sur le PC et le téléphone.
- **Claude est facultatif** : JobPilot fonctionne sans IA. Pour le relier : **Mes comptes → 🤖 Claude** → « Installer / connecter Claude Code » (si tu as un abonnement Claude Pro ou Max) ou colle une clé API Anthropic, puis « Tester Claude ». Il s'en sert alors pour les formulaires inhabituels, les candidatures spontanées et des lettres plus personnalisées.
- **Mises à jour automatiques** : quand une nouvelle version est publiée ici, JobPilot affiche « Mise à jour disponible → Installer maintenant ».

## Tes données

Tout reste **sur ton ordinateur** : CV, profil, mots de passe, historique des candidatures. Rien n'est envoyé à l'auteur de JobPilot. Les candidatures partent depuis ton ordinateur, avec tes comptes, vers les sites et recruteurs que tu as choisis.

JobPilot n'invente jamais d'expérience ni de diplôme : lettres et formulaires sont remplis uniquement avec ce que contient ton profil.

## Limites

- Certains sites exigent un compte par entreprise (Workday, Talentsoft…) ou affichent une vérification anti-robot : ces offres sont mises dans « à faire à la main ».
- Les sites d'emploi peuvent limiter ou interdire les candidatures automatiques dans leurs conditions d'utilisation : JobPilot respecte des cadences prudentes, mais l'utilisation se fait sous ta responsabilité.

## Désinstaller

Paramètres Windows → Applications → **JobPilot** → Désinstaller. Il te demande si tu veux garder tes données.
