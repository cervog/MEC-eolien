# Bulletin quotidien du marché électrique français

Ébauche de produit : un mail automatique envoyé chaque jour avec l'état du marché
spot et la disponibilité du parc de production français.

## Contenu du mail

| Section | Contenu | Source ENTSO-E |
|---|---|---|
| Chiffres clés | Spot base J+1 et variation vs J, nucléaire disponible, total indisponible | — |
| Prix spot day-ahead | Base, pointe 8h-20h, min/max horodatés, durée de prix négatifs pour J-1, J, J+1 ; profil horaire J+1 | Day-ahead prices (A44) |
| Analyse des prix | Constats, facteurs haussiers/baissiers et synthèse ; tableau hier / aujourd'hui (spot, température, consommation, éolien, solaire, demande résiduelle, nucléaire disponible, solde exportateur) | Load (A65), Wind & solar forecast (A69), Net position day-ahead + Open-Meteo |
| Météo France | Température moyenne pondérée par la population (8 villes), min/max, normale sur 20 ans et écart, J-1 à J+1 | Open-Meteo (sans clé) |
| Disponibilité du parc | Installé / indisponible / disponible / taux par filière pilotable | Unavailability of generation units (A80) + Installed capacity (A68) |
| Nouvelles fortuites | Indisponibilités fortuites en cours déclarées depuis moins de 24 h | A80 |
| Retours sous 7 jours | Unités dont la fin d'indisponibilité est annoncée dans la semaine | A80 |
| Principales indisponibilités | Top 15 des unités indisponibles (MW, type, fin prévue) | A80 |
| Mix de production d'hier | GWh et part par filière | Actual generation per type (A75) |
| Échanges aux interconnexions | Solde moyen d'hier par frontière (BE, DE, CH, IT, ES, GB), export/import max | Physical flows (A11) |
| Prix des voisins | Base, pointe, écart vs France et base de la veille (DE, BE, NL, CH, IT Nord, ES) | Day-ahead prices (A44) |

Ces données complémentaires n'ont pas de source de secours : si l'une manque, la section
correspondante est vide et l'analyse se fait avec ce qui reste.

Les déclarations d'indisponibilité sont dédoublonnées : on garde la dernière révision
de chaque déclaration, on retire les déclarations annulées ou retirées, et une unité
couverte par plusieurs déclarations n'est comptée qu'une fois (la plus pénalisante).

## Sources de secours

Sans clé ENTSO-E (secret `ENTSOE_TOKEN` absent ou vide), ou si l'API ENTSO-E ne
répond pas, chaque donnée bascule sur une source publique sans clé :

| Donnée | Source principale | Secours | Limite du secours |
|---|---|---|---|
| Prix spot | ENTSO-E | [Energy-Charts](https://api.energy-charts.info) (Fraunhofer ISE) | — |
| Mix de production | ENTSO-E | Energy-Charts | — |
| Indisponibilités | ENTSO-E | [Open data EDF](https://opendata.edf.fr/datasets/indisponibilites-des-moyens-de-production-edf-sa) | Parc EDF SA uniquement (pas les centrales gaz d'Engie, TotalEnergies…) |
| Capacités installées | ENTSO-E | Valeurs de référence dans `bulletin/fallback.py` | À mettre à jour chaque année |

Le pied du mail indique la source utilisée pour chaque donnée et signale toute
bascule. Si une donnée manque aussi chez le secours, le mail part quand même avec
les autres sections et liste les erreurs en bas de page. Le run GitHub n'échoue
que si aucune source n'a répondu.

Les colonnes du fichier EDF sont reconnues par mots-clés (« début », « fin »,
« puissance disponible »…). Si EDF renomme ses colonnes, l'erreur affichée dans
le mail liste les colonnes reçues pour corriger `EDF_COLUMNS`.

## Utilisation

```bash
pip install -r requirements.txt

# Aperçu avec des données synthétiques, sans clé d'API
python -m bulletin --demo --out apercu.html

# Données réelles, écrites dans un fichier (sans ENTSOE_TOKEN : sources de secours)
ENTSOE_TOKEN=... python -m bulletin --out bulletin.html

# Données réelles + envoi du mail
ENTSOE_TOKEN=... SMTP_HOST=... SMTP_USER=... SMTP_PASSWORD=... MAIL_TO=... python -m bulletin --send

pytest -q
```

### Variables d'environnement

| Variable | Rôle |
|---|---|
| `ENTSOE_TOKEN` | Facultatif. Jeton d'API ENTSO-E (gratuit : créer un compte sur transparency.entsoe.eu puis demander l'accès « Restful API » par mail à transparency@entsoe.eu) |
| `SMTP_HOST`, `SMTP_PORT` | Serveur d'envoi (port 587 STARTTLS par défaut, 465 SSL). Gmail : `smtp.gmail.com` avec un mot de passe d'application |
| `SMTP_USER`, `SMTP_PASSWORD` | Identifiants SMTP |
| `MAIL_FROM` | Expéditeur (par défaut `SMTP_USER`) |
| `MAIL_TO` | Destinataires, séparés par des virgules |

## Envoi automatique

Le workflow `.github/workflows/bulletin.yml` lance les tests, génère le bulletin,
l'envoie et le garde en artefact du run. Il est déclenché chaque jour à 5h21
(heure de Paris) par une tâche planifiée
Claude Code, car la planification native de GitHub accusait plusieurs heures de
retard. À cette heure, les prix J+1 ne sont pas encore publiés (vers 13h) : le
bulletin présente les prix du jour, comparés à la veille. Il se lance aussi à la main depuis l'onglet Actions (« Run workflow »).
Les variables ci-dessus sont à créer en *secrets* du dépôt : Settings → Secrets
and variables → Actions.

### Résumé « En bref » en tête du mail

Chaque matin, l'envoi se fait en deux runs du workflow :

1. `send` décoché : le bulletin est généré sans être envoyé ; sa version texte est
   affichée dans le journal du run.
2. Claude lit ces chiffres, rédige un résumé de quelques phrases, puis relance le
   workflow avec `source_run` (identifiant du premier run) et `resume` (le texte).
   Le bulletin du premier run est repris tel quel, le résumé est placé en tête
   (paragraphes séparés par une ligne vide) et le mail part.

Sans `resume`, le mail part sans encadré. En local :
`python -m bulletin --from-html bulletin.html --resume "…" --send`.

## Structure

```
bulletin/
  sources.py      appels ENTSO-E (entsoe-py) et bascule vers les secours
  fallback.py     sources de secours sans clé (Energy-Charts, open data EDF)
  indicators.py   calculs (fonctions pures, testées)
  analysis.py     facteurs explicatifs des prix et analyse hier / aujourd'hui
  weather.py      températures France (Open-Meteo) et normales
  render.py       mise en forme, formats français, objet du mail
  templates/      gabarit HTML du mail (styles en ligne pour les clients mail)
  mailer.py       envoi SMTP
  demo.py         données synthétiques au format entsoe-py
tests/
```

## Pistes pour la suite

- **RTE (API data.rte-france.com)** : prévisions de consommation, production éolienne
  et solaire prévue, signal Ecowatt, éCO2mix temps réel.
- **Historique** : stocker chaque jour les indicateurs (CSV ou base) pour afficher des
  tendances (disponibilité nucléaire sur 30 jours, comparaison avec l'an dernier).
- **Prix à terme** (calendaire, trimestre, mois) : données EEX payantes, ou sources
  publiques en différé.
- **Interconnexions** : capacités disponibles (NTC) aux frontières.
- **Alertes** : mail immédiat sur une nouvelle indisponibilité fortuite nucléaire au-delà
  d'un seuil, ou sur des prix négatifs J+1.
