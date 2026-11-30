# OPALE v2 — Instructions pour Claude

## Objectif du projet

OPALE v2 (Outil de Préparation Opérationnelle à L'Alerte et aux crues — version 2) est un outil
Python/tkinter à destination des prévisionnistes du SPC Méditerranée-Ouest (SPCMO). Il prépare les
données d'entrée pour Plathynes (calage/prévision GRP) : extraction de débits depuis PHyC et de
pluies spatialisées depuis BDImage, sur des épisodes de crue définis par l'utilisateur.

---

## Stack technique

| Composant      | Détail |
|----------------|--------|
| Python         | 3.13 minimum (tkinter absent sur 3.10 Windows dans certains cas) |
| Interface      | tkinter (stdlib) |
| PHyC           | SOAP/WSDL via `zeep` (bdtrv21.wsdl, v2.1) |
| BDImage        | SOAP via `requests` + `lxml` (service SCHAPI) |
| Dépendances pip | `requests>=2.28`, `lxml>=4.9`, `zeep>=4.2`, `matplotlib>=3.6` |
| Optionnel      | `geopandas>=0.13` (outil interne `gen_bbox_bnbv.py` uniquement) |
| Git remote     | `https://github.com/SPCMO/Outil-prepa-crues-Plathynes.git` |

---

## Structure des fichiers

```
OPALE v2/
├── main.py                   # Point d'entrée — UI tkinter + logique principale
├── modules/
│   ├── phyc_client.py        # Client SOAP PHyC (auth + extraction Q/H + libellé/BNBV/seuils)
│   ├── bdimage_client.py     # Client BDImage (Antilope, Panthère, HU, SIM)
│   ├── extractor.py          # Orchestration des extractions par épisode
│   ├── config_manager.py     # Lecture/écriture config.json
│   ├── csv_loader.py         # Import CSV événements Plathynes
│   ├── plathynes_importer.py # Import dossiers Plathynes
│   ├── visu_logic.py         # Logique de visualisation
│   └── utils.py              # sanitize_nom(), read_csv_serie()
├── config/
│   ├── config.exemple.json   # Modèle de configuration (versionné)
│   ├── config.json           # Config locale avec identifiants (JAMAIS versionné)
│   └── bbox_bnbv.json        # Bounding boxes Lambert-93 par code BNBV SPCMO
├── aide_v2.html              # Documentation utilisateur (HTML autonome)
├── Test_pr_install.bat       # Détection des versions Python (ignore WAPT / Store) + choix + sauvegarde
├── Test_pr_install.py        # Vérification des dépendances + installation guidée
├── Lancer_OPALE.bat          # Lancement via python_exe.txt ; sinon py 3.13 / PATH hors WAPT et Store / py -3
├── python_exe.txt            # Chemin Python choisi (machine-dépendant, non versionné)
└── tools/
    └── gen_bbox_bnbv.py      # Utilitaire interne : génère bbox_bnbv.json depuis shapefiles
```

---

## Conventions de nommage et style

- **Encodage** : `# -*- coding: utf-8 -*-` en tête de chaque fichier .py
- **Nommage des dossiers de sortie** : `{DD_MM_YYYY}_{nom_station_sanitisé}` — toujours passer
  `nom_station` dans `sanitize_nom()` (modules/utils.py) avant toute construction de chemin.
  `sanitize_nom()` : NFD → supprime diacritiques → remplace non-`[A-Za-z0-9\-]` par `_` → collapse `__`.
- **Séparateur CSV** : `;` (point-virgule), format date `%d/%m/%Y %H:%M`
- **EPSG** : Lambert-93 (2154) pour toutes les bounding boxes BDImage
- **Coordonnées bbox** : `ul` = coin haut-gauche, `lr` = coin bas-droit, format `longitude,latitude`

---

## Sécurité — contraintes absolues

> Ces règles ne doivent JAMAIS être contournées.

- `config/config.json` contient les identifiants PHyC → **jamais copié sur le réseau, jamais pushé sur GitHub**
- `.gitignore` exclut : `**/config/config.json`, `python_exe.txt`, `sorties/`, `__pycache__/`, fichiers `test_*.py`
- Robocopy vers le partage réseau exclut toujours :
  `/XF "config.json" "test_hu_bv.py" "test_phyc.py" "test_phyc_v2.py" "test_pluie_bv.py" "test_pluie_panthere.py" "test_seuils.py" "test_phyc_idasynchrone.py" /XD "__pycache__" ".git" "Plathynes_diff" "Masque" "Nico" "sorties" "aspimage" "Doc BDImage" "Docs Phyc" "Format données sortie"`
  (décision du 2026-10-01 : ni sorties, ni documentation, ni `aspimage` sur le réseau ; `OPALE v1` supprimé du réseau). Seul
  `Doc BDImage\logo_Plathynes.png` est copié, à part, car `main.py` l'affiche. Toujours un essai à blanc `robocopy … /L` avant la
  vraie copie : la liste doit tenir en quelques fichiers (skill `deploy-outil-crues`, étape 4).

---

## Déploiement — automatique après chaque modification

Toujours dans cet ordre, sans que l'utilisateur ait à le demander :

1. **Vérification syntaxique** de chaque fichier `.py` modifié :
   ```
   python -m py_compile modules/fichier_modifie.py
   ```
1bis. **Version + changelog** (règle commune, voir `Git-Claude IA/CLAUDE.md`, skill `versionner-outil`) : si le comportement
   change, incrémenter `VERSION` dans `main.py`, ajouter l'entrée en tête de la section « Versions » d'`aide_v2.html`
   ET dans `VERSION.json` (publié à côté de la copie réseau : c'est lui que lit le bandeau « nouvelle version »), puis
   `python ../Verif_Version_Outils/controle_versions.py "OPALE v2"`.
2. **Robocopy vers le partage réseau SPCMO** (chemin UNC — utiliser PowerShell, pas Bash/MSYS) :
   ```
   \\10.11.208.239\suivi\Pole_prevision\40_Modèles Opérationnels\20_Modeles_Plathynes\Stand alone - OPALE\OPALE v2\
   ```
   Code de retour Robocopy ≤ 3 = succès.
3. **Git commit + push** vers `https://github.com/SPCMO/Outil-prepa-crues-Plathynes.git`

---

## Contraintes réseau RIE

Les services SCHAPI (PHyC, BDImage) ne sont accessibles que depuis le **réseau RIE** (intranet
interministériel). En dehors du RIE, les appels SOAP échouent silencieusement ou en timeout.

- PHyC WSDL v2.1 : `http://services.schapi.e2.rie.gouv.fr/phycop/bdtrv21.wsdl`
- BDImage : `http://services.schapi.e2.rie.gouv.fr/bdimage/2016/wsbdi`
- Le schéma SOAP encoding (`schemas.xmlsoap.org/soap/encoding/`) est **embarqué localement** dans
  `phyc_client.py` car inaccessible depuis le RIE.
- Git/proxy RIE : `pfrie-std.proxy.e2.rie.gouv.fr:8080` (configuré dans `git config http.proxy`)

---

### Python des postes gérés (WAPT, Microsoft Store)

Le premier `python` du PATH est souvent le `python.exe` de WAPT (`C:\Program Files (x86)\wapt\`, interpréteur embarqué sans tkinter qui
n'ajoute pas le dossier du script à `sys.path`) ou l'alias du Microsoft Store (`WindowsApps`) : inutilisables. Depuis la v2.1,
`Test_pr_install.bat` et `Lancer_OPALE.bat` les ignorent (motifs `\wapt` et `\WindowsApps` passés à `findstr /c:` : surtout PAS de
`\` final dans le motif, `\"` y est lu comme un guillemet) et `python_exe.txt` ne doit jamais désigner l'un d'eux. Les `.bat` sont en ASCII + CRLF.
Ne jamais supposer que `python` du PATH est le bon.

## Points d'attention métier

### PHyC
- Utiliser toujours le **code station à 10 caractères** (Y + 9 chiffres) pour les requêtes Q et H.
  Le code site à 8 caractères est dérivé des 8 premiers caractères du code station.
- Après `login()`, vérifier que `idsession` n'est pas null avant tout appel suivant.
- Les libellés et codes BNBV sont obtenus via `SiteHydroPublicationPort`.

### BDImage
- Produits disponibles : Antilope (solide + liquide), Panthère, HU, SIM
- **Antilope Liquide** : opérationnel depuis le 08/01/2025 (60mn) / 14/09/2024 (15mn) ; archive
  depuis 2020 existe mais pas encore versée dans BDImage.
- Les données BDImage sont en **mm/pas de temps natifs** (pas en mm/h) — ne pas diviser par 6.
- Résolution par défaut : 1000 m, EPSG 2154.

### Plathynes / format de sortie
- Fichiers CSV de sortie : deux colonnes `date;valeur`, séparateur `;`, encodage UTF-8.
- Nom du dossier de sortie : `{DD_MM_YYYY}_{nom_sanitisé}` — cohérence obligatoire entre
  `extractor.py` et `_get_out_dirs()` dans `main.py` (les deux appellent `sanitize_nom()`).

---

## Commandes utiles

```bash
# Lancer l'application
python main.py

# Tester l'installation (dépendances + fichiers)
python Test_pr_install.py

# Générer bbox_bnbv.json depuis shapefiles BNBV (nécessite geopandas)
python tools/gen_bbox_bnbv.py

# Vérification syntaxique rapide d'un module
python -m py_compile modules/extractor.py
```

---

## Brique « Suggestions d'amélioration »

Variante **Tkinter / dossier partagé** (voir `Brique_suggestions/LISEZ-MOI.md`).
- Fichier source : `suggestions_brique.py` (copie locale de la brique commune ; stdlib seule, Python 3.8+).
- Tests : `tests/test_suggestions_brique.py` (copie locale).
- Configuration dans `config.json` (clés non sensibles, mais jamais sur le réseau via Robocopy) :
  - `suggestions_dossier` : chemin UNC du dossier partagé des suggestions (créé automatiquement au premier dépôt).
  - `suggestions_initiales` : liste de strings des initiales autorisées (20 prévisionnistes SPC MO).
  - `suggestions_postes_admin` : liste de noms de machine (insensible à la casse) pour modifier/supprimer/changer le statut.
- Onglet créé une seule fois dans `_load_config()` (après chargement de la config) ; `fn_initiales` lit `config_data` dynamiquement.
- Suivi de l'agent : `../Suivi_suggestions_OPALE_v2/` (hors dépôt ; `traitees.json` + `plans/`).
- Agent quotidien : tâche planifiée `suggestions-opale-v2` (13:00 chaque jour).
- Si la brique commune est mise à jour, copier le nouveau `suggestions_brique.py` ici et dans `tests/`.

## TODO — prochaine version majeure

- Intégrer l'**API REST PHyC de pySPC 3.1.2** en remplacement du client SOAP/zeep actuel
  (`modules/phyc_client.py`). Plus robuste, gère le batch multi-stations et les prévisions.
- Surveiller la **refonte du lien Plathynes** annoncée dans pySPC (à venir).
