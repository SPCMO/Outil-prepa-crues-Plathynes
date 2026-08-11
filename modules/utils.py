# -*- coding: utf-8 -*-
"""Utilitaires communs."""
from datetime import datetime
import csv
import re
import unicodedata


def sanitize_nom(nom: str) -> str:
    """Supprime les diacritiques et remplace les caractères non ASCII/alphanumériques
    par '_', pour obtenir un nom utilisable dans des chemins de fichiers.

    Exemple : "Le Tech à Argelès-sur-Mer - Pont d'Elne"
              → "Le_Tech_a_Argeles-sur-Mer_-_Pont_d_Elne"
    """
    nfd = unicodedata.normalize("NFD", nom)
    sans_accents = "".join(c for c in nfd if unicodedata.category(c) != "Mn")
    safe = re.sub(r"[^A-Za-z0-9\-]", "_", sans_accents)
    safe = re.sub(r"_+", "_", safe).strip("_")
    return safe

_FMT_DT = "%d/%m/%Y %H:%M"


def read_csv_serie(path, has_header=True):
    """Lit un CSV ';'-séparé (col0=date, col1=valeur) → (list[datetime], list[float]).

    Retourne deux listes vides si le fichier est absent ou illisible.
    """
    pairs = []
    try:
        with open(path, encoding="utf-8") as fh:
            reader = csv.reader(fh, delimiter=";")
            if has_header:
                next(reader, None)
            for row in reader:
                if len(row) >= 2:
                    try:
                        pairs.append((
                            datetime.strptime(row[0].strip(), _FMT_DT),
                            float(row[1].strip())
                        ))
                    except (ValueError, IndexError):
                        pass
    except Exception:
        pass
    pairs.sort(key=lambda x: x[0])
    return [p[0] for p in pairs], [p[1] for p in pairs]
