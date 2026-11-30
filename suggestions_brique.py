# -*- coding: utf-8 -*-
"""Brique « Suggestions d'amélioration » des outils SPCMO (stdlib seule, Tkinter facultatif).

Principe (cf. LISEZ-MOI.md) : chaque suggestion est UN fichier JSON dans un dossier partagé (réseau) propre à l'outil. Un fichier par dépôt
= aucun conflit d'écriture entre postes. Tout le monde voit les suggestions de tous ; seul un « poste administrateur » (noms de machine
déclarés) peut modifier / supprimer / changer le statut. Un agent quotidien (cf. modele_tache_planifiee.md) lit les nouvelles suggestions,
prépare un plan à approuver et prévient par mail.

Utilisation minimale dans un outil Tkinter :

    from suggestions_brique import OngletSuggestions, poste_administrateur
    onglet = OngletSuggestions(notebook, dossier=r"\\\\serveur\\partage\\MonOutil\\suggestions",
                               fn_initiales=lambda: ["ABC", "DEF"], poste_admin=poste_administrateur(["MON-POSTE"]))
    notebook.add(onglet, text="Suggestion d'amélioration")      # TOUJOURS en dernier onglet

Ligne de commande pour l'agent (JSON sur la sortie standard) :
    python suggestions_brique.py nouvelles  <dossier_suggestions> <traitees.json>
    python suggestions_brique.py marquer    <traitees.json> <id> <chemin_plan> <mail_envoye: oui|non>
"""
import json
import os
import re
import secrets
import socket
import sys
import time

# (id, libellé) : à adapter par outil (l'id est stocké dans le fichier ; vide = pas de statut)
STATUTS_DEFAUT = (("etude", "À l'étude"), ("planifiee", "Planifiée"), ("encours", "En cours"), ("realisee", "Réalisée"), ("refusee", "Refusée"))
LONGUEUR_MAX = 2000            # caractères d'une suggestion
INITIALES_MAX = 12
ID_VALIDE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$")      # AAAAMMJJ-HHMMSS-xxxx (UTC) : aussi la garantie contre les chemins piégés


class ErreurSuggestion(ValueError):
    """Entrée refusée (message en français, affichable tel quel)."""


# --- stockage -------------------------------------------------------------------------------------------------------------
def _chemin(dossier, ident):
    if not ID_VALIDE.match(str(ident or "")):
        raise ErreurSuggestion("Suggestion inconnue.")
    return os.path.join(dossier, ident + ".json")


def _ecrire(dossier, ident, donnees):
    """Écriture atomique (fichier temporaire puis remplacement) : un lecteur ne voit jamais un fichier à moitié écrit."""
    tmp = os.path.join(dossier, f".tmp-{ident}-{secrets.token_hex(2)}")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(donnees, fh, ensure_ascii=False)
    os.replace(tmp, _chemin(dossier, ident))


def deposer(dossier, initiales, commentaire, initiales_valides=None, maintenant=None):
    """Dépose une suggestion. `initiales_valides` : liste autorisée (None = pas de contrôle de liste). -> la suggestion (dict)."""
    initiales = str(initiales or "").strip()
    commentaire = str(commentaire or "").strip()
    if not initiales:
        raise ErreurSuggestion("Les initiales sont obligatoires.")
    if len(initiales) > INITIALES_MAX or (initiales_valides is not None and initiales not in set(initiales_valides)):
        raise ErreurSuggestion(f"Initiales « {initiales} » inconnues : à choisir dans la liste.")
    if not commentaire:
        raise ErreurSuggestion("La suggestion est vide.")
    if len(commentaire) > LONGUEUR_MAX:
        raise ErreurSuggestion(f"Suggestion trop longue ({len(commentaire)} caractères, maximum {LONGUEUR_MAX}).")
    os.makedirs(dossier, exist_ok=True)
    t = int(maintenant if maintenant is not None else time.time())
    ident = time.strftime("%Y%m%d-%H%M%S", time.gmtime(t)) + "-" + secrets.token_hex(2)
    suggestion = {"id": ident, "t": t, "initiales": initiales, "commentaire": commentaire, "statut": ""}
    _ecrire(dossier, ident, suggestion)
    return suggestion


def lister(dossier):
    """Toutes les suggestions, de la plus ancienne à la plus récente. Un fichier illisible ou invalide est ignoré (jamais d'exception)."""
    sortie = []
    try:
        noms = sorted(n for n in os.listdir(dossier) if n.endswith(".json") and ID_VALIDE.match(n[:-5]))
    except OSError:
        return sortie
    for nom in noms:
        try:
            with open(os.path.join(dossier, nom), encoding="utf-8") as fh:
                s = json.load(fh)
            if s.get("id") == nom[:-5] and isinstance(s.get("t"), int) and s.get("initiales") and s.get("commentaire"):
                s["statut"] = str(s.get("statut") or "")
                sortie.append(s)
        except (OSError, ValueError, AttributeError):
            continue
    return sortie


def modifier(dossier, ident, commentaire=None, statut=None, statuts_valides=None):
    """Modifie le texte et / ou le statut (poste administrateur seulement : contrôle fait par l'appelant). -> la suggestion mise à jour."""
    chemin = _chemin(dossier, ident)
    try:
        with open(chemin, encoding="utf-8") as fh:
            s = json.load(fh)
    except (OSError, ValueError):
        raise ErreurSuggestion("Suggestion inconnue.")
    if commentaire is not None:
        commentaire = str(commentaire).strip()
        if not commentaire or len(commentaire) > LONGUEUR_MAX:
            raise ErreurSuggestion(f"Suggestion vide ou trop longue (maximum {LONGUEUR_MAX} caractères).")
        s["commentaire"] = commentaire
    if statut is not None:
        statut = str(statut)
        if statut and statuts_valides is not None and statut not in set(statuts_valides):
            raise ErreurSuggestion("Statut inconnu.")
        s["statut"] = statut
    _ecrire(dossier, ident, s)
    return s


def supprimer(dossier, ident):
    """Supprime une suggestion (poste administrateur seulement : contrôle fait par l'appelant). -> 1 si supprimée, 0 sinon."""
    try:
        os.remove(_chemin(dossier, ident))
        return 1
    except FileNotFoundError:
        return 0


def poste_administrateur(noms_de_postes):
    """True si ce poste (nom de machine, insensible à la casse) est dans la liste des postes autorisés à modifier / supprimer / changer le statut."""
    return socket.gethostname().strip().lower() in {str(n).strip().lower() for n in (noms_de_postes or [])}


# --- côté agent quotidien ---------------------------------------------------------------------------------------------------
def nouvelles(dossier, fichier_traitees):
    """Suggestions dont l'id n'est pas dans `fichier_traitees` ({"traitees": {id: {"plan":…, "mail_envoye": bool, "date":…}}}), plus celles
    traitées dont le mail n'est pas parti (`a_renvoyer`). -> {"nouvelles": [...], "mail_en_attente": [...]}"""
    traitees = _lire_traitees(fichier_traitees)
    toutes = lister(dossier)
    return {"nouvelles": [s for s in toutes if s["id"] not in traitees],
            "mail_en_attente": [s for s in toutes if s["id"] in traitees and not traitees[s["id"]].get("mail_envoye")]}


def _lire_traitees(fichier):
    try:
        with open(fichier, encoding="utf-8") as fh:
            return (json.load(fh) or {}).get("traitees", {})
    except (OSError, ValueError):
        return {}


def marquer(fichier_traitees, ident, plan, mail_envoye):
    traitees = _lire_traitees(fichier_traitees)
    traitees[ident] = {"plan": plan, "mail_envoye": bool(mail_envoye), "date": time.strftime("%Y-%m-%d")}
    tmp = fichier_traitees + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"traitees": traitees}, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, fichier_traitees)


# --- onglet Tkinter ---------------------------------------------------------------------------------------------------------
def _horodatage(t):
    return time.strftime("%d/%m/%Y %H:%M", time.localtime(t))


try:
    import tkinter as tk
    from tkinter import ttk, messagebox
except ImportError:                                  # environnement sans Tk : la brique de stockage reste utilisable
    tk = None


if tk is not None:
    class OngletSuggestions(ttk.Frame):
        """Onglet « Suggestion d'amélioration » : saisie (initiales obligatoires en liste + texte libre), liste de toutes les suggestions
        (horodatage, initiales, texte, statut), rafraîchie toutes les 60 s. Modification / suppression / statut seulement si `poste_admin`.

        dossier       dossier PARTAGÉ des suggestions (un fichier JSON par suggestion)
        fn_initiales  fonction sans argument renvoyant la liste des initiales proposées (liste déroulante, obligatoire)
        statuts       couples (id, libellé) du menu de statut
        poste_admin   True sur le(s) poste(s) administrateur(s) (cf. poste_administrateur)
        au_depot      fonction facultative appelée avec la suggestion déposée (ex. push ntfy) ; ses erreurs sont ignorées
        """

        def __init__(self, parent, dossier, fn_initiales, statuts=STATUTS_DEFAUT, poste_admin=False, au_depot=None):
            super().__init__(parent, padding=10)
            self.dossier, self.fn_initiales, self.statuts, self.poste_admin, self.au_depot = dossier, fn_initiales, list(statuts), poste_admin, au_depot
            self.libelles = dict(self.statuts)
            self.var_initiales, self.var_message = tk.StringVar(), tk.StringVar()
            ttk.Label(self, text="Idées pour améliorer l'outil (visibles de tous). Initiales obligatoires.").grid(row=0, column=0, columnspan=5, sticky="w")
            ttk.Label(self, text="Initiales *").grid(row=1, column=0, sticky="w", pady=(8, 0))
            self.liste = ttk.Combobox(self, textvariable=self.var_initiales, state="readonly", width=8, postcommand=self._charger_initiales)
            self.liste.grid(row=1, column=1, sticky="w", padx=(4, 12), pady=(8, 0))
            ttk.Label(self, text="Suggestion").grid(row=1, column=2, sticky="w", pady=(8, 0))
            self.saisie = ttk.Entry(self)
            self.saisie.grid(row=1, column=3, sticky="ew", padx=(4, 8), pady=(8, 0))
            ttk.Button(self, text="Déposer", command=self.deposer).grid(row=1, column=4, pady=(8, 0))
            ttk.Label(self, text="* : obligatoire", foreground="#666").grid(row=2, column=0, columnspan=2, sticky="w")
            ttk.Label(self, textvariable=self.var_message).grid(row=2, column=2, columnspan=3, sticky="w")
            colonnes = ("horodatage", "initiales", "suggestion", "statut")
            self.table = ttk.Treeview(self, columns=colonnes, show="headings", height=12)
            for col, titre, largeur, etire in (("horodatage", "Horodatage", 120, False), ("initiales", "Initiales", 60, False),
                                               ("suggestion", "Suggestion", 520, True), ("statut", "Statut", 110, False)):
                self.table.heading(col, text=titre)
                self.table.column(col, width=largeur, stretch=etire, anchor="w")
            self.table.grid(row=3, column=0, columnspan=5, sticky="nsew", pady=(10, 0))
            defil = ttk.Scrollbar(self, orient="vertical", command=self.table.yview)
            defil.grid(row=3, column=5, sticky="ns", pady=(10, 0))
            self.table.configure(yscrollcommand=defil.set)
            self.table.bind("<Double-1>", self._voir)
            if self.poste_admin:
                barre = ttk.Frame(self)
                barre.grid(row=4, column=0, columnspan=5, sticky="w", pady=(8, 0))
                ttk.Label(barre, text="Poste administrateur :").pack(side="left")
                ttk.Button(barre, text="Modifier le texte", command=self._modifier_texte).pack(side="left", padx=4)
                ttk.Button(barre, text="Supprimer", command=self._supprimer).pack(side="left", padx=4)
                self.var_statut = tk.StringVar()
                ttk.Combobox(barre, textvariable=self.var_statut, state="readonly", width=14,
                             values=[lib for _, lib in self.statuts]).pack(side="left", padx=4)
                ttk.Button(barre, text="Appliquer le statut", command=self._appliquer_statut).pack(side="left")
            self.columnconfigure(3, weight=1)
            self.rowconfigure(3, weight=1)
            self._charger_initiales()
            self.rafraichir()
            self._boucle()

        # -- outils internes
        def _charger_initiales(self):
            try:
                self.liste["values"] = list(self.fn_initiales() or [])
            except Exception:  # noqa: BLE001 — une liste indisponible ne doit pas casser l'outil
                self.liste["values"] = []

        def _boucle(self):
            """Relecture toutes les 60 s, SEULEMENT si l'onglet est affiché : un partage réseau lent ne fige pas l'application quand l'onglet est caché."""
            if self.winfo_exists():
                if self.winfo_ismapped():
                    self.rafraichir()
                self.after(60000, self._boucle)

        def _selection(self):
            sel = self.table.selection()
            return sel[0] if sel else None

        def rafraichir(self):
            garde = self._selection()
            self.table.delete(*self.table.get_children())
            self._cache = {}
            for s in reversed(lister(self.dossier)):                   # la plus récente en haut
                self._cache[s["id"]] = s
                self.table.insert("", "end", iid=s["id"], values=(_horodatage(s["t"]), s["initiales"], s["commentaire"].replace("\n", " "),
                                                                  self.libelles.get(s["statut"], "")))
            if garde and self.table.exists(garde):
                self.table.selection_set(garde)

        def _voir(self, _evt=None):
            ident = self._selection()
            if ident in self._cache:
                s = self._cache[ident]
                messagebox.showinfo("Suggestion de " + s["initiales"], s["commentaire"], parent=self)

        # -- actions
        def deposer(self):
            try:
                s = deposer(self.dossier, self.var_initiales.get(), self.saisie.get(), initiales_valides=self.fn_initiales())
            except ErreurSuggestion as exc:
                self.var_message.set(str(exc))
                return
            except OSError as exc:
                self.var_message.set(f"Dépôt impossible (dossier partagé inaccessible) : {exc}")
                return
            self.saisie.delete(0, "end")
            self.var_message.set("Suggestion déposée, merci !")
            if self.au_depot:
                try:
                    self.au_depot(s)
                except Exception:  # noqa: BLE001
                    pass
            self.rafraichir()

        def _modifier_texte(self):
            ident = self._selection()
            if not ident:
                return
            from tkinter import simpledialog
            nouveau = simpledialog.askstring("Modifier la suggestion", "Texte :", initialvalue=self._cache[ident]["commentaire"], parent=self)
            if nouveau is not None:
                try:
                    modifier(self.dossier, ident, commentaire=nouveau)
                except ErreurSuggestion as exc:
                    messagebox.showerror("Suggestion", str(exc), parent=self)
                self.rafraichir()

        def _supprimer(self):
            ident = self._selection()
            if ident and messagebox.askyesno("Supprimer", "Supprimer définitivement cette suggestion ?", parent=self):
                supprimer(self.dossier, ident)
                self.rafraichir()

        def _appliquer_statut(self):
            ident, libelle = self._selection(), self.var_statut.get()
            if not ident:
                return
            statut = next((i for i, lib in self.statuts if lib == libelle), "")
            try:
                modifier(self.dossier, ident, statut=statut, statuts_valides=[i for i, _ in self.statuts])
            except ErreurSuggestion as exc:
                messagebox.showerror("Suggestion", str(exc), parent=self)
            self.rafraichir()


def _main(argv):
    if len(argv) == 3 and argv[0] == "nouvelles":
        print(json.dumps(nouvelles(argv[1], argv[2]), ensure_ascii=False, indent=1))
        return 0
    if len(argv) == 5 and argv[0] == "marquer":
        marquer(argv[1], argv[2], argv[3], argv[4].lower() in ("oui", "true", "1"))
        return 0
    print(__doc__.split("Ligne de commande pour l'agent")[1] if "Ligne de commande" in __doc__ else "usage : voir LISEZ-MOI.md")
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
