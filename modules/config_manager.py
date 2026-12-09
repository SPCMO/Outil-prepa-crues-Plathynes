# -*- coding: utf-8 -*-
"""Gestion de la configuration JSON."""

import json
import os

DEFAULT_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "config", "config.json"
)
_EXEMPLE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "config", "config.exemple.json"
)

# Log du dernier merge (liste de strings), consulté par main.py après load_config()
_last_merge_log = []


def get_merge_log():
    """Retourne les messages du dernier merge (clés ajoutées au démarrage)."""
    return list(_last_merge_log)


def _merge_defaults(config, defaults, prefix=""):
    """Ajoute récursivement dans config les clés présentes dans defaults mais absentes.

    Ne modifie jamais une valeur existante. Retourne la liste des chemins ajoutés.
    """
    added = []
    for key, val in defaults.items():
        if key == "_comment":
            continue
        path = f"{prefix}{key}" if not prefix else f"{prefix}.{key}"
        if key not in config:
            config[key] = val
            added.append(path)
        elif isinstance(val, dict) and isinstance(config.get(key), dict):
            added.extend(_merge_defaults(config[key], val, prefix=path))
    return added


def load_config(path=None):
    global _last_merge_log
    _last_merge_log = []
    path = path or DEFAULT_CONFIG_PATH
    with open(path, encoding="utf-8") as fh:
        config = json.load(fh)

    # Merge non destructif depuis config.exemple.json
    if os.path.isfile(_EXEMPLE_PATH):
        try:
            with open(_EXEMPLE_PATH, encoding="utf-8") as fh:
                defaults = json.load(fh)
            added = _merge_defaults(config, defaults)
            if added:
                _last_merge_log = [f"+ {k}" for k in added]
                save_config(config, path)
        except Exception:
            pass

    return config


def save_config(config, path=None):
    path = path or DEFAULT_CONFIG_PATH
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=2, ensure_ascii=False)
