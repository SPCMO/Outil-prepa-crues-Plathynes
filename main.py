# -*- coding: utf-8 -*-
"""Interface principale — Outil prépa crues Plathynes."""

import csv
import logging
import os
import queue
import sys
import threading
import tkinter as tk
import webbrowser
from datetime import datetime, timedelta
from tkinter import filedialog, messagebox, scrolledtext, ttk

sys.path.insert(0, os.path.dirname(__file__))

from modules.config_manager import load_config, save_config, get_merge_log
from modules.csv_loader import load_episodes
from modules.extractor import run_extraction, ExtractionError
from modules.phyc_client import PhycClient, PhycAuthError
from modules.phyc_diag import run_diagnostics
from modules.plathynes_importer import (
    lire_info_projet, lire_plages_evenements, _dates_se_chevauchent,
    importer_evenement, nom_evt_from_date_vig,
)

from modules import visu_logic
from modules.utils import read_csv_serie, sanitize_nom
from modules.verif_version import verifier_version_disponible

try:
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
    from matplotlib.gridspec import GridSpec
    import matplotlib.dates as mdates
    import matplotlib.colors as mcolors
    from matplotlib.patches import Rectangle as _MplRectangle
    import matplotlib.patches as mpatches
    HAS_MPL = True
except ImportError:
    HAS_MPL = False

try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    HAS_NUMPY = False


TITRE = "OP₂ALE — Outil pour Plathynes de Préparation et d'Analyse pour le caLage d'Épisodes"

# Numéro de version (MAJEUR.MINEUR) : à incrémenter avec une entrée en tête de l'onglet
# « Historique des évolutions » d'aide_v2.html ET dans VERSION.json (voir Git-Claude IA/CLAUDE.md).
# Comparé au démarrage au VERSION.json publié à côté de la copie réseau (voir modules/verif_version.py) :
# purement informatif, jamais bloquant si le partage est inaccessible.
VERSION = "2.8"
VERSION_MANIFESTE_RESEAU = (
    r"\\10.11.208.239\suivi\Pole_prevision\40_Modèles Opérationnels\20_Modeles_Plathynes"
    r"\Stand alone - OPALE\OPALE v2\VERSION.json"
)
PDT_PLUIES_OPTIONS = {"15 minutes": 15, "30 minutes": 30, "1 heure": 60}
PDT_DEBITS_OPTIONS = {"15 minutes": 15, "30 minutes": 30, "1 heure": 60}
# PDT_HU est proposé directement dans _build_tab_extraction sous forme de liste

# Palette couleurs sections UI — (fg, bg)
_C = {
    "bleu":   ("#1A5276", "#D6EAF8"),
    "vert":   ("#1D6A39", "#D5F5E3"),
    "violet": ("#4A235A", "#E8DAEF"),
    "ocre":   ("#7D6608", "#FDEBD0"),
    "teal":   ("#0E6655", "#D1F2EB"),
    "rouge":  ("#7B241C", "#FADBD8"),
    "gris":   ("#2C3E50", "#EAECEE"),
}

# Couleurs produits hydro — communes à _plot_episode, _visu_update_legende,
# _visu_ouvrir_cumuls_spatiaux et _refresh_pluies_tab
_C_ANT      = "#1F618D"   # bleu foncé Antilope ≤ seuil
_C_ANT_OVER = "#7D3C98"   # violet Antilope > seuil hyétogramme
_C_ANT_SOL  = "#85C1E9"   # bleu clair phase solide (graupel+neige)
_C_PANT     = "#CC5500"   # orange foncé Panthère
_C_HU       = "#C0392B"   # rouge HU


# ══════════════════════════════════════════════════════════════════════════════
# App — Classe principale tkinter
#
# Architecture générale :
#   • 7 onglets : Configuration, Épisodes, Extraction, Visualisation,
#     Analyse pluies, Caractérisation crues, Import Plathynes
#   • Extraction dans un thread séparé (self._extraction_thread) pour ne pas
#     bloquer l'UI ; les callbacks UI passent par self.after()
#   • Visualisation matplotlib via FigureCanvasTkAgg (HAS_MPL requis)
#   • config_data : dict chargé depuis config/config.json au démarrage,
#     sauvegardé à chaque "Enregistrer la configuration"
#   • _visu_episodes : liste de dicts {label, _dt, q_path, hu_path,
#     p_path, pant_path} — alimentée par _refresh_visu_list()
#
# Attributs importants :
#   self.config_data        dict complet de la configuration persistante
#   self.episodes           liste des épisodes chargés depuis le CSV OCTAVE
#   self._visu_episodes     liste des épisodes détectés dans les sorties
#   self._antpan_global_max cache des maxima inter-épisodes Ant./Pan.
#                           (invalidé si le seuil hyétogramme change)
#   self._pluies_container      référence vers tab_pluies (pour _refresh_pluies_tab)
# ══════════════════════════════════════════════════════════════════════════════
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{TITRE} — v{VERSION}")
        self.resizable(True, True)
        self.minsize(900, 700)
        _ico = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "logo_OPALE.ico")
        if os.path.isfile(_ico):
            try:
                self.iconbitmap(_ico)
            except Exception:
                pass  # Logo optionnel — ne pas bloquer le démarrage

        self.config_data = {}
        self.episodes = []
        self._extraction_thread = None
        self._stop_event = threading.Event()
        self._visu_episodes = []
        self._pluies_fig = None   # figure frise chronologique (évite fuites mémoire)

        try:
            ttk.Style().theme_use("clam")
        except Exception:
            pass  # Thème "clam" non disponible sur certaines installations minimales

        self._init_styles()
        self._build_ui()
        self._load_config()
        self._verifier_version_au_demarrage()

    # -----------------------------------------------------------------------
    # Vérification non bloquante de version (voir modules/verif_version.py)
    # -----------------------------------------------------------------------

    def _verifier_version_au_demarrage(self):
        """Compare VERSION au VERSION.json publié sur le réseau. Lecture dans un thread
        séparé (un partage lent ne doit jamais geler l'interface) ; le résultat revient
        par une file interrogée depuis le thread Tk (tkinter n'est pas thread-safe).
        Best-effort : aucune erreur n'est jamais affichée, le signal est informatif."""
        file_resultat = queue.Queue()

        def tache():
            try:
                file_resultat.put(verifier_version_disponible(VERSION, VERSION_MANIFESTE_RESEAU))
            except Exception:
                pass  # verifier_version_disponible ne lève jamais ; garde-fou ultime

        threading.Thread(target=tache, daemon=True).start()
        self._attendre_verif_version(file_resultat, 120)  # ~60 s au plus, puis on abandonne

    def _attendre_verif_version(self, file_resultat, essais_restants):
        try:
            resultat = file_resultat.get_nowait()
        except queue.Empty:
            if essais_restants > 0:
                self.after(500, self._attendre_verif_version, file_resultat, essais_restants - 1)
            return
        if resultat.nouvelle_version_disponible:
            self._afficher_bandeau_version(resultat)

    def _afficher_bandeau_version(self, resultat):
        """Bandeau ocre au-dessus des onglets : « nouvelle version disponible »."""
        fg, bg = _C["ocre"]
        bandeau = tk.Frame(self, bg=bg, highlightbackground=fg, highlightthickness=1)
        tk.Label(bandeau, bg=bg, fg=fg, font=("Segoe UI", 9, "bold"),
                 text=f"Nouvelle version disponible : v{resultat.version_distante} "
                      f"(vous avez v{VERSION}).").pack(side=tk.LEFT, padx=8, pady=4)
        tk.Button(bandeau, text="Voir le détail", relief=tk.FLAT, bg=bg, fg=fg, cursor="hand2",
                  command=lambda: messagebox.showinfo("Nouvelle version disponible",
                                                      resultat.message, parent=self)
                  ).pack(side=tk.LEFT)
        tk.Button(bandeau, text="✕", relief=tk.FLAT, bg=bg, fg=fg, cursor="hand2",
                  command=bandeau.destroy).pack(side=tk.RIGHT, padx=4)
        bandeau.pack(fill=tk.X, padx=8, pady=(8, 0), before=self._notebook)
        self._bandeau_version = bandeau

    # -----------------------------------------------------------------------
    # Construction de l'interface
    # -----------------------------------------------------------------------

    def _build_ui(self):
        self._logo_img = None
        self._notebook = ttk.Notebook(self)
        self._notebook.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        self.tab_config      = ttk.Frame(self._notebook)
        self.tab_episodes    = ttk.Frame(self._notebook)
        self.tab_extraction  = ttk.Frame(self._notebook)
        self.tab_visu        = ttk.Frame(self._notebook)
        self.tab_pluies      = ttk.Frame(self._notebook)
        self.tab_analyse     = ttk.Frame(self._notebook)
        self.tab_plathynes   = ttk.Frame(self._notebook)

        # Icône logo Plathynes pour l'onglet Import
        self._plath_tab_img = None
        _logo_plath = os.path.join(os.path.dirname(__file__), "Doc BDImage", "logo_Plathynes.png")
        if os.path.isfile(_logo_plath):
            try:
                from PIL import Image, ImageTk as _ITk
                _img = Image.open(_logo_plath).resize((18, 18), Image.LANCZOS)
                self._plath_tab_img = _ITk.PhotoImage(_img)
            except Exception:
                try:
                    _raw = tk.PhotoImage(file=_logo_plath)
                    _sub = max(1, _raw.width() // 18)
                    self._plath_tab_img = _raw.subsample(_sub, _sub)
                except Exception:
                    pass

        _plath_tab_kw = ({"image": self._plath_tab_img, "compound": tk.LEFT}
                         if self._plath_tab_img else {})

        self._notebook.add(self.tab_config,      text="  Configuration  ")
        self._notebook.add(self.tab_episodes,    text="  Episodes  ")
        self._notebook.add(self.tab_extraction,  text="  Extraction  ")
        self._notebook.add(self.tab_visu,        text="  Visualisation  ")
        self._notebook.add(self.tab_pluies,      text="  Analyse pluies  ")
        self._notebook.add(self.tab_analyse,     text="  Caractérisation crues  ")
        self._notebook.add(self.tab_plathynes,   text="  Import Plathynes  ", **_plath_tab_kw)

        self._build_tab_config()
        self._build_tab_episodes()
        self._build_tab_extraction()
        self._build_tab_visu()
        self._build_tab_pluies()
        self._build_tab_analyse()
        self._build_tab_plathynes()
        self._place_logo()
        self._notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

    def _on_tab_changed(self, _event=None):
        """Refresh automatique lors du changement d'onglet."""
        selected = self._notebook.select()
        if selected == str(self.tab_visu):
            self._refresh_visu_list()
            self._appliquer_seuils()
        elif selected == str(self.tab_plathynes):
            self._refresh_visu_list()
            self._plath_refresh()
        elif selected == str(self.tab_analyse):
            self._refresh_analyse()

    def _place_logo(self):
        logo_path = os.path.join(os.path.dirname(__file__), "Doc BDImage", "logo_Plathynes.png")
        if not os.path.exists(logo_path):
            return
        try:
            raw = tk.PhotoImage(file=logo_path)
            self._logo_img = raw.subsample(2, 2)
            logo_lbl = tk.Label(self.tab_config, image=self._logo_img,
                                borderwidth=0, highlightthickness=0)
            logo_lbl.place(relx=1.0, rely=0.0, anchor="ne", x=-6, y=4)
            logo_lbl.lift()
        except Exception:
            pass

    # ── Helpers sections colorées ────────────────────────────────────────────

    def _init_styles(self):
        """Configure les styles TTK colorés une seule fois au démarrage."""
        sty = ttk.Style()
        for color_key, (fg, bg) in _C.items():
            tag = f"Sec{color_key.capitalize()}"
            sty.configure(f"{tag}.TLabelframe",       background=bg, borderwidth=2)
            sty.configure(f"{tag}.TLabelframe.Label", foreground=fg,
                          font=("TkDefaultFont", 9, "bold"), background=bg)

    def _make_section(self, parent, title, color_key, fill=tk.X, expand=False):
        """Crée un LabelFrame coloré avec un inner tk.Frame assorti."""
        fg, bg = _C[color_key]
        tag = f"Sec{color_key.capitalize()}"
        lf = ttk.LabelFrame(parent, text=f"  {title}", style=f"{tag}.TLabelframe")
        lf.pack(fill=fill, expand=expand, padx=12, pady=(8, 3))
        inner = tk.Frame(lf, bg=bg)
        inner.pack(fill=fill, expand=expand, padx=6, pady=6)
        return inner, bg

    def _row(self, parent, bg):
        f = tk.Frame(parent, bg=bg)
        f.pack(fill=tk.X, pady=3)
        return f

    def _make_scrollable_tab(self, tab_frame):
        """Enveloppe le contenu d'un onglet dans un Canvas + Scrollbar vertical.
        Retourne un inner Frame dans lequel pack le contenu de l'onglet."""
        canvas = tk.Canvas(tab_frame, highlightthickness=0)
        vsb = ttk.Scrollbar(tab_frame, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        inner = tk.Frame(canvas)
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")

        inner.bind("<Configure>", lambda e: canvas.configure(
            scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfig(
            win_id, width=e.width))

        def _scroll(e):
            canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
        canvas.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", _scroll))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))
        return inner

    def _lbl(self, parent, text, bg, w=22):
        tk.Label(parent, text=text, bg=bg, width=w, anchor="w",
                 font=("TkDefaultFont", 9)).pack(side=tk.LEFT)

    # ── Onglet Configuration ─────────────────────────────────────────────────

    def _build_tab_config(self):
        frm = self._make_scrollable_tab(self.tab_config)

        # Section 1 — Station
        inn, bg = self._make_section(frm, "Station hydrologique", "rouge")

        r = self._row(inn, bg)
        self._lbl(r, "Code station hydrométrie :", bg)
        self.var_code_station = tk.StringVar()
        ttk.Entry(r, textvariable=self.var_code_station, width=14).pack(side=tk.LEFT, padx=(2, 4))
        tk.Label(r, text="10 caractères : 1 lettre + 9 chiffres  (ex: Y0274010XX  → code site : Y02740101)",
                 fg="#777777", bg=bg, font=("TkDefaultFont", 8)).pack(side=tk.LEFT)

        r = self._row(inn, bg)
        self._lbl(r, "Identifiant PHyC :", bg)
        self.var_phyc_id = tk.StringVar()
        ttk.Entry(r, textvariable=self.var_phyc_id, width=8).pack(side=tk.LEFT)
        tk.Label(r, text="   Mot de passe :", bg=bg, font=("TkDefaultFont", 9)).pack(side=tk.LEFT)
        self.var_phyc_pwd = tk.StringVar()
        ttk.Entry(r, textvariable=self.var_phyc_pwd, show="*", width=22).pack(side=tk.LEFT, padx=(4, 0))

        r = self._row(inn, bg)
        tk.Button(r, text="  ▼  Récup info PHyC  ",
                  bg="#1A5276", fg="white", activebackground="#154360", activeforeground="white",
                  relief="flat", bd=0, padx=8, pady=5,
                  font=("TkDefaultFont", 9, "bold"), cursor="hand2",
                  command=self._recup_info_phyc).pack(side=tk.LEFT)
        tk.Label(r, text="   Libellé :", bg=bg, font=("TkDefaultFont", 9)).pack(side=tk.LEFT)
        self.var_nom_station = tk.StringVar()
        ttk.Entry(r, textvariable=self.var_nom_station, width=28).pack(side=tk.LEFT, padx=(4, 0))

        self.var_phyc_status = tk.StringVar(value="")
        self.lbl_phyc_status = tk.Label(inn, textvariable=self.var_phyc_status,
                                         wraplength=580, justify=tk.LEFT, bg=bg,
                                         font=("TkDefaultFont", 8))
        self.lbl_phyc_status.pack(anchor=tk.W, padx=2, pady=(0, 2))

        # Section 2 — Bassin versant
        inn, bg = self._make_section(frm, "Bassin versant — pluies et HU", "vert")

        r = self._row(inn, bg)
        self._lbl(r, "Code BNBV :", bg)
        self.var_code_bnbv = tk.StringVar()
        self.var_code_bnbv.trace_add("write", self._on_bnbv_change)
        ttk.Entry(r, textvariable=self.var_code_bnbv, width=10).pack(side=tk.LEFT, padx=(2, 4))
        tk.Label(r, text="(ex: MO715)", fg="#777777", bg=bg,
                 font=("TkDefaultFont", 8)).pack(side=tk.LEFT)

        r = self._row(inn, bg)
        self._lbl(r, "Coin UL (X,Y L93) :", bg)
        self.var_ul = tk.StringVar()
        ttk.Entry(r, textvariable=self.var_ul, width=26).pack(side=tk.LEFT)

        r = self._row(inn, bg)
        self._lbl(r, "Coin LR (X,Y L93) :", bg)
        self.var_lr = tk.StringVar()
        ttk.Entry(r, textvariable=self.var_lr, width=26).pack(side=tk.LEFT)

        # Section 3 — URLs
        inn, bg = self._make_section(frm, "URLs de service", "violet")

        r = self._row(inn, bg)
        self._lbl(r, "URL PHyC (WSDL) :", bg)
        self.var_phyc_url = tk.StringVar()
        ttk.Entry(r, textvariable=self.var_phyc_url, width=54).pack(side=tk.LEFT, fill=tk.X, expand=True)

        r = self._row(inn, bg)
        self._lbl(r, "URL BDImage :", bg)
        self.var_bdi_url = tk.StringVar()
        ttk.Entry(r, textvariable=self.var_bdi_url, width=54).pack(side=tk.LEFT, fill=tk.X, expand=True)

        # Section 4 — Dossier de sortie local
        inn, bg = self._make_section(frm, "Dossier de sortie local", "ocre")

        r = self._row(inn, bg)
        self.var_outdir = tk.StringVar()
        ttk.Entry(r, textvariable=self.var_outdir, width=52).pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Button(r, text="  Parcourir...",
                  bg="#7D6608", fg="white", activebackground="#5D4E08", activeforeground="white",
                  relief="flat", bd=0, padx=8, pady=3, cursor="hand2",
                  command=self._browse_outdir).pack(side=tk.LEFT, padx=(8, 0))
        tk.Button(r, text="ℹ",
                  bg=bg, fg="#7D6608", relief="flat", bd=0, padx=6, pady=3,
                  font=("TkDefaultFont", 11, "bold"), cursor="hand2",
                  command=self._aide_dossier_sortie_local).pack(side=tk.LEFT, padx=(6, 0))

        # Section 5 — Seuils de vigilance
        inn, bg = self._make_section(frm, "Seuils de vigilance", "bleu")

        r = self._row(inn, bg)
        self._lbl(r, "Grandeur :", bg)
        self.var_seuils_grandeur = tk.StringVar(value="Q (m³/s)")
        cb_sg = ttk.Combobox(r, textvariable=self.var_seuils_grandeur,
                             values=["Q (m³/s)", "H (m)"], state="readonly", width=10)
        cb_sg.pack(side=tk.LEFT)
        tk.Label(r, text="   (bascule l'unité et le jeu de seuils affiché)", fg="#777777", bg=bg,
                 font=("TkDefaultFont", 8)).pack(side=tk.LEFT, padx=(4, 0))
        cb_sg.bind("<<ComboboxSelected>>", lambda e: self._on_seuils_grandeur_change())

        # 6 seuils : ZT (pointillé, pastel) + seuil principal (plein, prononcé)
        COULEURS_SEUIL = [
            ("zt_jaune",  "ZT Jaune :",  "#F9E79F", "#9A7D0A"),
            ("jaune",     "Jaune    :",  "#F4D03F", "#7D6608"),
            ("zt_orange", "ZT Orange:", "#FAD7A0", "#9A4A0A"),
            ("orange",    "Orange   :", "#E67E22", "#784212"),
            ("zt_rouge",  "ZT Rouge :", "#F5B7B1", "#922B21"),
            ("rouge",     "Rouge    :", "#E74C3C", "#641E16"),
        ]
        self._var_seuils = {}
        self._seuil_unit_labels = []
        # Deux colonnes : ZT à gauche, seuil principal à droite
        grid_frm = tk.Frame(inn, bg=bg)
        grid_frm.pack(anchor=tk.W, padx=4, pady=2)
        for col, (key, lbl_txt, bg_entry, fg_entry) in enumerate(COULEURS_SEUIL):
            row_i = col // 2
            col_i = (col % 2) * 3   # 3 widgets par seuil (label, entry, unit)
            tk.Label(grid_frm, text=lbl_txt, bg=bg,
                     font=("TkDefaultFont", 9, "bold"),
                     fg=fg_entry, width=11, anchor="w").grid(
                         row=row_i, column=col_i, padx=(8, 2), pady=2, sticky="w")
            var = tk.StringVar()
            self._var_seuils[key] = var
            ttk.Entry(grid_frm, textvariable=var, width=9).grid(
                row=row_i, column=col_i+1, padx=(0, 2))
            unit_lbl = tk.Label(grid_frm, text="m³/s", bg=bg,
                                font=("TkDefaultFont", 9))
            unit_lbl.grid(row=row_i, column=col_i+2, padx=(0, 12), sticky="w")
            self._seuil_unit_labels.append(unit_lbl)

        r = self._row(inn, bg)
        tk.Button(r, text="  ▼  Récupérer depuis PHyC  ",
                  bg="#7B241C", fg="white", activebackground="#641E16",
                  relief="flat", bd=0, padx=8, pady=4, cursor="hand2",
                  command=self._recup_seuils_phyc).pack(side=tk.LEFT)
        self.var_seuil_status = tk.StringVar(value="")
        tk.Label(r, textvariable=self.var_seuil_status, bg=bg,
                 fg="#555555", font=("TkDefaultFont", 8)).pack(side=tk.LEFT, padx=(10, 0))

        tk.Button(inn, text="  ✓  Appliquer les seuils à la visualisation  ",
                  bg="#922B21", fg="white", activebackground="#7B241C",
                  relief="flat", bd=0, padx=10, pady=4, cursor="hand2",
                  command=self._appliquer_seuils).pack(anchor=tk.W, padx=4, pady=(4, 6))

        bottom_row = tk.Frame(frm)
        bottom_row.pack(fill=tk.X, pady=(10, 8), padx=4)

        btn_row = tk.Frame(bottom_row)
        btn_row.pack(side=tk.LEFT)
        tk.Button(btn_row, text="  ✓   Enregistrer la configuration  ",
                  bg="#2E86C1", fg="white", activebackground="#1A5276", activeforeground="white",
                  relief="flat", bd=0, padx=16, pady=8,
                  font=("TkDefaultFont", 9, "bold"), cursor="hand2",
                  command=self._save_config).pack(side=tk.LEFT, padx=(0, 12))
        tk.Button(btn_row, text="  ℹ  Aide",
                  bg="#F0F3F4", fg="#1A5276", activebackground="#D6EAF8",
                  relief="groove", bd=1, padx=12, pady=7,
                  font=("TkDefaultFont", 9), cursor="hand2",
                  command=self._ouvrir_aide).pack(side=tk.LEFT)

        lbl_contact = tk.Label(
            bottom_row,
            text="PIOT Charles-Eddy — SPCMO",
            fg="#1A5276", bg=bottom_row.cget("bg"),
            font=("TkDefaultFont", 8, "underline"),
            cursor="hand2",
        )
        lbl_contact.pack(side=tk.RIGHT, padx=(0, 4))
        lbl_contact.bind("<Button-1>", lambda e: webbrowser.open(
            "mailto:charles-eddy.piot@developpement-durable.gouv.fr"
            "?subject=Info%20%2F%20bugg%20outil%20pr%C3%A9pa%20crues%20Plathynes"
        ))

        _ico_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "logo_OPALE.ico")
        if os.path.isfile(_ico_path):
            try:
                from PIL import Image, ImageTk
                _img = Image.open(_ico_path).resize((28, 28), Image.LANCZOS)
                self._logo_photo = ImageTk.PhotoImage(_img)
                tk.Label(bottom_row, image=self._logo_photo,
                         bg=bottom_row.cget("bg")).pack(side=tk.RIGHT, padx=(0, 6))
            except Exception:
                pass

    # ── Onglet Episodes ──────────────────────────────────────────────────────

    def _build_tab_episodes(self):
        frm = self.tab_episodes

        # Section — Chargement CSV
        inn, bg = self._make_section(frm, "Chargement d'un catalogue de crues (OCTAVE par ex.)", "bleu")

        r = self._row(inn, bg)
        tk.Button(r, text="  📂  Charger CSV épisodes...",
                  bg="#1A5276", fg="white", activebackground="#154360", activeforeground="white",
                  relief="flat", bd=0, padx=10, pady=5,
                  font=("TkDefaultFont", 9, "bold"), cursor="hand2",
                  command=self._load_csv).pack(side=tk.LEFT)
        self.lbl_csv = tk.Label(r, text="Aucun fichier chargé", fg="#555555", bg=bg,
                                font=("TkDefaultFont", 9, "italic"))
        self.lbl_csv.pack(side=tk.LEFT, padx=12)
        tk.Button(r, text="  ↻  Rafraîchir",
                  bg=bg, fg="#1A5276", relief="groove", cursor="hand2",
                  font=("TkDefaultFont", 9),
                  command=self._refresh_episodes_table).pack(side=tk.RIGHT, padx=4)

        r = self._row(inn, bg)
        tk.Button(r, text="Tout sélectionner", bg=bg, relief="groove",
                  cursor="hand2", command=self._select_all).pack(side=tk.LEFT)
        tk.Button(r, text="Tout désélectionner", bg=bg, relief="groove",
                  cursor="hand2", command=self._deselect_all).pack(side=tk.LEFT, padx=6)

        # Section — Ajout manuel
        inn, bg = self._make_section(frm, "Ajouter un épisode manuellement", "vert")

        r = self._row(inn, bg)
        tk.Label(r, text="Date début (JJ/MM/AAAA HH:MM) :", bg=bg,
                 font=("TkDefaultFont", 9)).pack(side=tk.LEFT)
        self.var_ep_debut = tk.StringVar()
        ttk.Entry(r, textvariable=self.var_ep_debut, width=18).pack(side=tk.LEFT, padx=(4, 16))

        tk.Label(r, text="Date fin :", bg=bg, font=("TkDefaultFont", 9)).pack(side=tk.LEFT)
        self.var_ep_fin = tk.StringVar()
        e_fin = ttk.Entry(r, textvariable=self.var_ep_fin, width=18)
        e_fin.pack(side=tk.LEFT, padx=4)
        e_fin.bind("<FocusOut>", self._calc_duree_manuelle)
        e_fin.bind("<Return>", self._calc_duree_manuelle)

        tk.Label(r, text="Durée :", bg=bg, font=("TkDefaultFont", 9)).pack(side=tk.LEFT, padx=(12, 4))
        self.var_ep_duree = tk.StringVar(value="—")
        tk.Label(r, textvariable=self.var_ep_duree, width=10, bg=bg,
                 fg="#1A5276", font=("TkDefaultFont", 9, "bold")).pack(side=tk.LEFT)

        r = self._row(inn, bg)
        tk.Button(r, text="  + Ajouter  ",
                  bg="#1D6A39", fg="white", activebackground="#154a28", activeforeground="white",
                  relief="flat", bd=0, padx=10, pady=4,
                  font=("TkDefaultFont", 9, "bold"), cursor="hand2",
                  command=self._ajouter_episode_manuel).pack(side=tk.LEFT)
        tk.Button(r, text="  🗑  Supprimer sélection",
                  bg=bg, fg="#7B241C", relief="groove", cursor="hand2",
                  command=self._supprimer_episodes_sel).pack(side=tk.LEFT, padx=(10, 0))

        # ── Tableau avec filtres ─────────────────────────────────────────────
        self._sort_col     = None
        self._sort_rev     = False
        self._filter_debut = tk.StringVar()
        self._filter_fin   = tk.StringVar()
        _VIG_LABELS   = ["Vert", "ZT Jaune", "Jaune", "ZT Orange", "Orange", "ZT Rouge", "Rouge"]
        self._vig_chk = {v: tk.BooleanVar(value=True) for v in _VIG_LABELS}

        # ── Bande de filtres (fixe, toujours visible) ─────────────────────
        fb = tk.Frame(frm, bg="#D6E4F0", pady=5,
                      highlightbackground="#8FAEC8", highlightthickness=1)
        fb.pack(fill=tk.X, padx=12, pady=(6, 0))

        tk.Label(fb, text="Date début :", bg="#D6E4F0",
                 font=("TkDefaultFont", 8)).pack(side=tk.LEFT, padx=(10, 2))
        ttk.Entry(fb, textvariable=self._filter_debut, width=15).pack(side=tk.LEFT)
        self._filter_debut.trace_add("write",
            lambda *_: self.after(150, self._refresh_episodes_table))

        tk.Label(fb, text="  Date fin :", bg="#D6E4F0",
                 font=("TkDefaultFont", 8)).pack(side=tk.LEFT, padx=(10, 2))
        ttk.Entry(fb, textvariable=self._filter_fin, width=15).pack(side=tk.LEFT)
        self._filter_fin.trace_add("write",
            lambda *_: self.after(150, self._refresh_episodes_table))

        tk.Frame(fb, width=1, bg="#8FAEC8").pack(side=tk.LEFT,
                                                  fill=tk.Y, padx=12, pady=2)

        tk.Label(fb, text="Vig. max. :", bg="#D6E4F0",
                 font=("TkDefaultFont", 8, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        for v in _VIG_LABELS:
            tk.Checkbutton(fb, text=v, variable=self._vig_chk[v],
                           bg="#D6E4F0", activebackground="#D6E4F0",
                           font=("TkDefaultFont", 8),
                           command=self._refresh_episodes_table).pack(side=tk.LEFT, padx=3)

        tk.Button(fb, text="✕  Réinitialiser", bg="#D6E4F0", relief="groove",
                  cursor="hand2", font=("TkDefaultFont", 8),
                  command=self._reset_filtres).pack(side=tk.RIGHT, padx=10)

        # ── Treeview ─────────────────────────────────────────────────────────
        tree_outer = tk.Frame(frm)
        tree_outer.pack(fill=tk.BOTH, expand=True, padx=12, pady=(4, 4))
        tree_frame = tk.Frame(tree_outer)
        tree_frame.pack(fill=tk.BOTH, expand=True)

        cols = ("#", "Date début", "Date fin", "Durée", "Vig. max.")
        self.tree = ttk.Treeview(tree_frame, columns=cols,
                                 show="headings", selectmode="extended")
        for c in cols:
            self.tree.heading(c, text=c, command=lambda col=c: self._sort_by(col))
        self.tree.column("#",          width=40,  anchor=tk.CENTER)
        self.tree.column("Date début", width=160)
        self.tree.column("Date fin",   width=160)
        self.tree.column("Durée",      width=90)
        self.tree.column("Vig. max.",  width=90,  anchor=tk.CENTER)

        self.tree.tag_configure("vig_vert",      background="#D5F5E3", foreground="#1D6A39")
        self.tree.tag_configure("vig_zt_jaune",  background="#FFFDE7", foreground="#9E8A00")
        self.tree.tag_configure("vig_jaune",     background="#FEFBC8", foreground="#7D6608")
        self.tree.tag_configure("vig_zt_orange", background="#FEF0D9", foreground="#9A5B1C")
        self.tree.tag_configure("vig_orange",    background="#FCE0B5", foreground="#784212")
        self.tree.tag_configure("vig_zt_rouge",  background="#FDE3DF", foreground="#7B241C")
        self.tree.tag_configure("vig_rouge",     background="#FAC8C3", foreground="#641E16")

        vsb = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)

        self.lbl_count = tk.Label(frm, text="", font=("TkDefaultFont", 9), fg="#555555")
        self.lbl_count.pack(anchor=tk.W, padx=12, pady=(2, 8))

    # ── Onglet Extraction ────────────────────────────────────────────────────

    def _build_tab_extraction(self):
        # Canvas scrollable pour les sections d'options (hauteur = contenu, pas expand)
        # Le journal d'extraction est placé en dessous et s'étend avec la fenêtre
        _top = tk.Frame(self.tab_extraction)
        _top.pack(fill=tk.X)
        _canv = tk.Canvas(_top, highlightthickness=0)
        _vsb = ttk.Scrollbar(_top, orient=tk.VERTICAL, command=_canv.yview)
        _canv.configure(yscrollcommand=_vsb.set)
        _vsb.pack(side=tk.RIGHT, fill=tk.Y)
        _canv.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        frm = tk.Frame(_canv)
        _win_id = _canv.create_window((0, 0), window=frm, anchor="nw")
        def _on_frm_cfg(e):
            _canv.configure(scrollregion=_canv.bbox("all"), height=frm.winfo_reqheight())
        frm.bind("<Configure>", _on_frm_cfg)
        _canv.bind("<Configure>", lambda e: _canv.itemconfig(_win_id, width=e.width))
        def _scroll(e):
            _canv.yview_scroll(int(-1 * (e.delta / 120)), "units")
        _canv.bind("<Enter>", lambda e: _canv.bind_all("<MouseWheel>", _scroll))
        _canv.bind("<Leave>", lambda e: _canv.unbind_all("<MouseWheel>"))

        # Section Pluies
        inn, bg = self._make_section(frm, "Pluies spatialisées — BDImage", "teal")
        # Ligne Antilope
        r = self._row(inn, bg)
        self.var_pluies = tk.BooleanVar(value=True)
        tk.Checkbutton(r, text="Antilope", variable=self.var_pluies, bg=bg,
                       activebackground=bg).pack(side=tk.LEFT)
        tk.Label(r, text="Pas de temps :", bg=bg, font=("TkDefaultFont", 9)).pack(side=tk.LEFT, padx=(16, 4))
        self.var_pdt_pluies = tk.StringVar(value="1 heure")
        ttk.Combobox(r, textvariable=self.var_pdt_pluies,
                     values=list(PDT_PLUIES_OPTIONS.keys()), state="readonly", width=15).pack(side=tk.LEFT)
        # Sous-option bande Antilope (radio mutuellement exclusif)
        r_ant = self._row(inn, bg)
        self.var_ant_bande = tk.IntVar(value=0)
        tk.Label(r_ant, text="    Bande :", bg=bg, font=("TkDefaultFont", 9)).pack(side=tk.LEFT)
        tk.Radiobutton(r_ant, text="Pluie totale", variable=self.var_ant_bande, value=0,
                       bg=bg, activebackground=bg).pack(side=tk.LEFT, padx=(8, 0))
        tk.Radiobutton(r_ant, text="Pluie totale + pluie liquide", variable=self.var_ant_bande, value=1,
                       bg=bg, activebackground=bg).pack(side=tk.LEFT, padx=(8, 0))
        tk.Label(r_ant, text="(disponible dès jan. 2025 sur 60mn, sept. 2024 sur 15mn)",
                 bg=bg, fg="#777777", font=("TkDefaultFont", 8, "italic")).pack(side=tk.LEFT, padx=(8, 0))
        # Ligne Panthère
        r2 = self._row(inn, bg)
        self.var_pluies_panthere = tk.BooleanVar(value=False)
        tk.Checkbutton(r2, text="Panthère", variable=self.var_pluies_panthere, bg=bg,
                       activebackground=bg).pack(side=tk.LEFT)
        tk.Label(r2, text="Pas de temps :", bg=bg, font=("TkDefaultFont", 9)).pack(side=tk.LEFT, padx=(16, 4))
        cb_pant = ttk.Combobox(r2, values=["1 heure"], state="disabled", width=15)
        cb_pant.set("1 heure")
        cb_pant.pack(side=tk.LEFT)
        tk.Label(r2, text="(seul pdt disponible sur BDImage)", bg=bg,
                 fg="#777777", font=("TkDefaultFont", 8, "italic")).pack(side=tk.LEFT, padx=(8, 0))

        # Section HU
        inn, bg = self._make_section(frm, "Humidité des sols HU — BDImage SIM (moyenne BV)", "vert")
        r = self._row(inn, bg)
        self.var_hu = tk.BooleanVar(value=True)
        tk.Checkbutton(r, text="Extraire", variable=self.var_hu, bg=bg,
                       activebackground=bg).pack(side=tk.LEFT)
        tk.Label(r, text="Pas de temps :", bg=bg, font=("TkDefaultFont", 9)).pack(side=tk.LEFT, padx=(16, 4))
        self.var_pdt_hu = tk.StringVar(value="1 heure")
        ttk.Combobox(r, textvariable=self.var_pdt_hu,
                     values=["1 heure", "1 jour à 6:00"], state="readonly", width=16).pack(side=tk.LEFT)
        tk.Label(r, text="Sortie : 1 fichier CSV — HU moyen par BV", bg=bg,
                 font=("TkDefaultFont", 9, "italic"), fg="#1D6A39").pack(side=tk.LEFT, padx=16)

        # Section Débits
        inn, bg = self._make_section(frm, "Débits / Hauteurs — PHyC", "rouge")
        r = self._row(inn, bg)
        self.var_debits = tk.BooleanVar(value=True)
        tk.Checkbutton(r, text="Extraire", variable=self.var_debits, bg=bg,
                       activebackground=bg).pack(side=tk.LEFT)
        tk.Label(r, text="Grandeur :", bg=bg, font=("TkDefaultFont", 9)).pack(side=tk.LEFT, padx=(16, 4))
        self.var_grandeur = tk.StringVar(value="Q")
        ttk.Combobox(r, textvariable=self.var_grandeur,
                     values=["Q", "H"], state="readonly", width=6).pack(side=tk.LEFT)
        tk.Label(r, text="   Pas de temps :", bg=bg, font=("TkDefaultFont", 9)).pack(side=tk.LEFT, padx=(12, 4))
        self.var_pdt_debits = tk.StringVar(value="15 minutes")
        ttk.Combobox(r, textvariable=self.var_pdt_debits,
                     values=list(PDT_DEBITS_OPTIONS.keys()), state="readonly", width=15).pack(side=tk.LEFT)

        # Section Masque BV
        inn, bg = self._make_section(frm, "Masque BV — fichier .asc (optionnel, pour visualisation spatialisée)", "bleu")
        r = self._row(inn, bg)
        tk.Label(r, text="Fichier masque :", bg=bg, font=("TkDefaultFont", 9)).pack(side=tk.LEFT)
        self.var_masque_asc = tk.StringVar()
        tk.Entry(r, textvariable=self.var_masque_asc, width=46,
                 font=("TkDefaultFont", 9)).pack(side=tk.LEFT, padx=(6, 4))
        tk.Button(r, text="Parcourir…", font=("TkDefaultFont", 9),
                  command=self._browse_masque_asc).pack(side=tk.LEFT)
        tk.Label(r,
                 text="  Grille binaire Lambert 93 (0=hors BV, 1=dans BV) — généré par QGIS/GDAL",
                 bg=bg, fg="#555555", font=("TkDefaultFont", 8, "italic")).pack(side=tk.LEFT, padx=(8, 0))

        # Boutons + progression
        btn_frame = tk.Frame(frm, bg="#F0F0F0")
        btn_frame.pack(fill=tk.X, padx=12, pady=(12, 4))

        self.btn_run = tk.Button(btn_frame, text="  ▶   Lancer l'extraction  ",
                                  bg="#1D6A39", fg="white",
                                  activebackground="#154a28", activeforeground="white",
                                  relief="flat", bd=0, padx=12, pady=8,
                                  font=("TkDefaultFont", 10, "bold"), cursor="hand2",
                                  command=self._run_extraction)
        self.btn_run.pack(side=tk.LEFT)

        self.btn_stop = tk.Button(btn_frame, text="  ■  Arrêter  ",
                                   bg="#922B21", fg="white",
                                   activebackground="#7B241C", activeforeground="white",
                                   relief="flat", bd=0, padx=10, pady=8,
                                   font=("TkDefaultFont", 9), cursor="hand2",
                                   state=tk.DISABLED,
                                   command=self._stop_extraction)
        self.btn_stop.pack(side=tk.LEFT, padx=8)

        self.lbl_status = tk.Label(btn_frame, text="", bg="#F0F0F0",
                                    font=("TkDefaultFont", 9))
        self.lbl_status.pack(side=tk.LEFT, padx=8)

        # Boutons Enregistrer + Aide — centrés à droite
        right_btns = tk.Frame(btn_frame, bg="#F0F0F0")
        right_btns.pack(side=tk.RIGHT)
        tk.Button(right_btns, text="  ✓   Enregistrer la configuration  ",
                  bg="#2E86C1", fg="white",
                  activebackground="#1A5276", activeforeground="white",
                  relief="flat", bd=0, padx=16, pady=8,
                  font=("TkDefaultFont", 9, "bold"), cursor="hand2",
                  command=self._save_config).pack(side=tk.LEFT, padx=(0, 8))
        tk.Button(right_btns, text="  ℹ  Aide",
                  bg="#F0F3F4", fg="#1A5276",
                  activebackground="#D6EAF8", activeforeground="#1A5276",
                  relief="groove", bd=1, padx=12, pady=7,
                  font=("TkDefaultFont", 9), cursor="hand2",
                  command=self._ouvrir_aide).pack(side=tk.LEFT)

        self.progress = ttk.Progressbar(frm, mode="determinate")
        self.progress.pack(fill=tk.X, padx=12, pady=(0, 4))

        # Journal — directement dans l'onglet (hors canvas), s'étend avec la fenêtre
        inn, bg = self._make_section(self.tab_extraction, "Journal d'extraction", "gris",
                                     fill=tk.BOTH, expand=True)
        self.log_text = scrolledtext.ScrolledText(
            inn, state=tk.DISABLED,
            wrap=tk.WORD, font=("Consolas", 9), bg="#FDFEFE")
        self.log_text.pack(fill=tk.BOTH, expand=True)
        self.log_text.tag_config("erreur", foreground="#C0392B", font=("Consolas", 9, "bold"))
        tk.Button(inn, text="Effacer le journal", bg=bg, relief="groove", cursor="hand2",
                  command=self._clear_log).pack(anchor=tk.E, pady=(4, 0))

    # ── Onglet Visualisation ─────────────────────────────────────────────────

    def _build_tab_visu(self):
        frm = self.tab_visu

        # Panneau gauche — liste des épisodes
        left = tk.Frame(frm, bg="#EBF5FB", width=230)
        left.pack(side=tk.LEFT, fill=tk.Y)
        left.pack_propagate(False)

        tk.Label(left, text="Episodes extraits",
                 bg="#1A5276", fg="white", pady=7,
                 font=("TkDefaultFont", 9, "bold")).pack(fill=tk.X)

        self.visu_listbox = tk.Listbox(
            left, selectmode=tk.SINGLE,
            bg="#EBF5FB", relief="flat",
            font=("TkDefaultFont", 9),
            activestyle="dotbox",
            selectbackground="#1A5276",
            selectforeground="white",
            borderwidth=0, highlightthickness=0)
        self.visu_listbox.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)
        self.visu_listbox.bind("<<ListboxSelect>>", self._on_visu_select)

        tk.Button(left, text="↻  Rafraîchir la liste",
                  bg="#1A5276", fg="white",
                  activebackground="#154360", activeforeground="white",
                  relief="flat", bd=0, pady=6, cursor="hand2",
                  command=self._refresh_visu_list).pack(fill=tk.X, padx=6, pady=6)

        # Séparateur vertical
        ttk.Separator(frm, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y)

        # Panneau droit — barre de contrôle + graphique
        right = tk.Frame(frm, bg="white")
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # Barre seuil hyétogramme
        ctrl = tk.Frame(right, bg="#EEF2F7", pady=4)
        ctrl.pack(fill=tk.X, padx=6, pady=(4, 0))
        tk.Label(ctrl, text="Seuil hyétogramme * :", bg="#EEF2F7",
                 font=("TkDefaultFont", 9)).pack(side=tk.LEFT, padx=(8, 4))
        self._visu_seuil_var = tk.StringVar(value="10")
        seuil_entry = tk.Entry(ctrl, textvariable=self._visu_seuil_var,
                               width=6, font=("TkDefaultFont", 9), justify="center")
        seuil_entry.pack(side=tk.LEFT)
        tk.Label(ctrl, text="mm / pas de temps", bg="#EEF2F7",
                 font=("TkDefaultFont", 9)).pack(side=tk.LEFT, padx=(4, 16))
        tk.Label(ctrl,
                 text="* Reconstitution pluie de BV à partir des pluies spatialisées extraites"
                      " — pour identification des épisodes à fortes intensités",
                 bg="#EEF2F7", fg="#555555",
                 font=("TkDefaultFont", 8, "italic")).pack(side=tk.LEFT)
        self._visu_seuil_var.trace_add("write",
            lambda *_: self.after(200, self._on_seuil_change))

        if HAS_MPL:
            self._visu_fig = Figure(figsize=(8, 7), dpi=96)
            self._visu_fig.patch.set_facecolor("#F8F9FA")
            gs = GridSpec(2, 1, figure=self._visu_fig,
                          height_ratios=[1, 2],
                          hspace=0.28,
                          left=0.07, right=0.93,
                          top=0.97, bottom=0.06)
            # Graphique haut : hyétogramme (P) + HU
            self._visu_ax_p  = self._visu_fig.add_subplot(gs[0])
            self._visu_ax_hu = self._visu_ax_p.twinx()
            self._visu_ax_p.set_facecolor("#F8F9FA")
            # Graphique bas : débit Q
            self._visu_ax_q  = self._visu_fig.add_subplot(gs[1])
            self._visu_ax_q.set_facecolor("#F8F9FA")
            self._visu_ax_q.text(0.5, 0.5,
                                  "Sélectionnez un épisode dans la liste",
                                  ha="center", va="center",
                                  transform=self._visu_ax_q.transAxes,
                                  fontsize=12, color="#888888")
            self._visu_canvas = FigureCanvasTkAgg(self._visu_fig, master=right)
            self._visu_canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)
            # Tableau légende tkinter superposé en haut-droite du canvas
            self._visu_legende_frame = tk.Frame(
                self._visu_canvas.get_tk_widget(), bg="white",
                relief="solid", bd=1, padx=2, pady=2)
            self._visu_legende_q_frame = tk.Frame(
                self._visu_canvas.get_tk_widget(), bg="white",
                relief="solid", bd=1, padx=2, pady=2)
            # positionné par place() lors de _visu_update_legende / _plot_episode
            self._visu_canvas.draw()
            self._visu_bar_info          = []   # [(rect, val_mm, label_produit), ...]
            self._visu_tooltip_artist    = None
            self._visu_annots_p          = []
            self._visu_annots_q          = []
            self.var_visu_labels_p       = tk.BooleanVar(value=True)
            self.var_visu_labels_q       = tk.BooleanVar(value=True)
            self._hyet_hover_cid = self._visu_canvas.mpl_connect('motion_notify_event', self._on_hyet_hover)
        else:
            tk.Label(right,
                     text="matplotlib n'est pas installé.\n\npip install matplotlib",
                     bg="white", font=("TkDefaultFont", 12), fg="#888888").pack(expand=True)

    # -----------------------------------------------------------------------
    # Visualisation — logique
    # -----------------------------------------------------------------------

    # Couleurs pastille par niveau (bg, fg) — cohérentes avec les tags Treeview
    _VIG_ITEM_COLORS = {
        "Rouge":     ("#FAC8C3", "#641E16"),
        "ZT Rouge":  ("#FDE3DF", "#7B241C"),
        "Orange":    ("#FCE0B5", "#784212"),
        "ZT Orange": ("#FEF0D9", "#9A5B1C"),
        "Jaune":     ("#FEFBC8", "#7D6608"),
        "ZT Jaune":  ("#FFFDE7", "#9E8A00"),
        "Vert":      ("#D5F5E3", "#1D6A39"),
    }

    def _vig_from_file(self, q_path):
        """Lit le Q max d'un fichier extrait et retourne le label de vigilance."""
        grandeur = self.config_data.get("extraction", {}).get("grandeur", "Q")
        if grandeur == "H":
            seuils = self.config_data.get("seuils_h", {})
        else:
            seuils = self.config_data.get("seuils_q",
                     self.config_data.get("seuils", {}))
        return visu_logic.vig_from_file(q_path, seuils)

    # ── Stats Antilope vs Panthère ──────────────────────────────────────────

    @staticmethod
    def _calc_ep_antpan_stats(p_dates, p_vals, pant_dates, pant_vals, seuil=0.0):
        """Délègue à visu_logic.calc_ep_antpan_stats (wrapper de compatibilité)."""
        return visu_logic.calc_ep_antpan_stats(
            p_dates, p_vals, pant_dates, pant_vals, seuil)

    def _get_global_antpan_max(self, seuil=0.0):
        """Retourne les maxima globaux (|valeur|) pour chaque indicateur sur tous les épisodes.

        Utilisé pour normaliser les barres proportionnelles de l'encart Ant./Pan. :
        chaque indicateur a SA propre référence (le max de cet indicateur sur tous
        les épisodes), pas une référence commune.

        Le résultat est mis en cache dans self._antpan_global_max.
        La clé de cache _seuil_key permet d'invalider si l'utilisateur
        change le seuil hyétogramme (qui influe sur ecart_forte).
        Invalidation explicite dans _refresh_visu_list() : self._antpan_global_max = None.
        """
        cache = getattr(self, "_antpan_global_max", None)
        if cache is not None and cache.get("_seuil_key") == round(seuil, 2):
            return cache

        max_em  = 0.0   # |écart moyen|
        max_e1h = 0.0   # |écart max 1h|
        max_ep  = 0.0   # |écart au pic Ant|
        max_e3h = 0.0   # |écart 3h consécutives|
        max_ef  = 0.0   # |écart fortes intensités|

        for ep in self._visu_episodes:
            if not (ep.get("p_path") and ep.get("pant_path")):
                continue
            if not (os.path.exists(ep["p_path"]) and os.path.exists(ep["pant_path"])):
                continue
            try:
                pd_, pv_ = read_csv_serie(ep["p_path"])
                pp_, ppv = read_csv_serie(ep["pant_path"])
                s = self._calc_ep_antpan_stats(pd_, pv_, pp_, ppv, seuil)
                if s is None:
                    continue
                max_em  = max(max_em,  abs(s["ecart_moyen"]))
                max_e1h = max(max_e1h, abs(s["ecart_max_1h"]))
                max_ep  = max(max_ep,  abs(s["ecart_at_ant_peak"]))
                max_e3h = max(max_e3h, abs(s["ecart_3h"]))
                if s["ecart_forte"] is not None:
                    max_ef = max(max_ef, abs(s["ecart_forte"]))
            except Exception as _e:
                logging.warning("_get_global_antpan_max : épisode ignoré — %s: %s",
                                type(_e).__name__, _e)
                continue

        self._antpan_global_max = {
            "ecart_moyen":       max_em  or 1.0,
            "ecart_max_1h":      max_e1h or 1.0,
            "ecart_at_ant_peak": max_ep  or 1.0,
            "ecart_3h":          max_e3h or 1.0,
            "ecart_forte":       max_ef  or 1.0,
            "_seuil_key":        round(seuil, 2),
        }
        return self._antpan_global_max

    def _refresh_visu_list(self):
        """Lance le scan en thread ; met à jour l'UI via after() à la fin."""
        self.visu_listbox.delete(0, tk.END)
        self._visu_episodes.clear()
        self._antpan_global_max = None
        self.visu_listbox.insert(tk.END, "  Chargement…")

        debits_dir, hu_dir, pluies_dir, bv_dir = self._get_out_dirs()

        def _scan():
            try:
                episodes = visu_logic.build_episode_list(
                    debits_dir, hu_dir, pluies_dir, bv_dir)
            except OSError as _e:
                logging.warning("_refresh_visu_list : accès dossier échoué — %s", _e)
                episodes = []
            self.after(0, lambda: self._on_visu_list_ready(episodes))

        threading.Thread(target=_scan, daemon=True).start()

    def _on_visu_list_ready(self, episodes):
        """Callback UI appelé depuis after() après le scan en thread."""
        self.visu_listbox.delete(0, tk.END)
        self._visu_episodes.clear()
        self._antpan_global_max = None

        for ep in episodes:
            self._visu_episodes.append(ep)
            parts_marker = []
            if ep["q_path"]:    parts_marker.append("Q")
            if ep["hu_path"]:   parts_marker.append("HU")
            if ep["p_path"]:    parts_marker.append("Ant")
            if ep["pant_path"]: parts_marker.append("Pan")
            marker = "+".join(parts_marker) if parts_marker else "?"
            vig    = self._vig_from_file(ep["q_path"]) if ep["q_path"] else "Vert"
            bg, fg = self._VIG_ITEM_COLORS.get(vig, ("#EBF5FB", "#1A5276"))
            idx = self.visu_listbox.size()
            self.visu_listbox.insert(tk.END, f"●  [{marker}]  {ep['label']}")
            self.visu_listbox.itemconfig(idx, bg=bg, fg=fg,
                                         selectbackground="#1A5276",
                                         selectforeground="white")
        self._refresh_pluies_tab()

    def _on_visu_select(self, _event=None):
        sel = self.visu_listbox.curselection()
        if not sel or not HAS_MPL:
            return
        idx = sel[0]
        if idx < len(self._visu_episodes):
            self._visu_current_ep = self._visu_episodes[idx]
            self._plot_episode(self._visu_current_ep)

    def _on_seuil_change(self):
        ep = getattr(self, "_visu_current_ep", None)
        if ep and HAS_MPL:
            self._plot_episode(ep)

    def _plot_episode(self, ep):
        """Trace les deux sous-graphiques (pluies+HU / débit) pour l'épisode ep.

        Sous-graphique du haut (_visu_ax_p + _visu_ax_hu) :
          - Barres Antilope : bleu ≤ seuil (C_P), violet > seuil (C_P_EXCESS), zorder=3
          - Barres Panthère : orange semi-transparent (alpha=0.25), zorder=1 (arrière-plan)
            → Panthère DOIT être dessinée EN PREMIER pour éviter la superposition grise
              due à l'alpha compositing de matplotlib
          - Courbe HU : axe Y droit (twinx), rouge, pointillé
          - Légende : cumuls intégrés dans les labels (pas de handles fantômes)
          - Encart "Antilope vs Panthère" (bas-droite) si les deux produits présents

        Sous-graphique du bas (_visu_ax_q) :
          - Courbe Q ou H selon grandeur de l'épisode
          - Zones de vigilance (axhspan) + lignes de seuil (axhline)
          - Annotations Q début / Q max avec horodatage

        L'axe X est commun et synchronisé entre les deux graphiques.
        """
        self._visu_ax_p.cla()
        self._visu_ax_hu.cla()
        self._visu_ax_q.cla()
        # Réinitialiser la liste des barres pour les tooltips de survol
        self._visu_bar_info       = []
        self._visu_tooltip_artist = None
        self._visu_q_data         = ([], [])   # (dates, vals) pour tooltip Q
        self._visu_hu_data        = ([], [])   # (dates, vals) pour tooltip HU
        self._visu_tooltip_q      = None
        self._visu_annots_p       = []
        self._visu_annots_q       = []

        C_Q        = "#1A5276"
        C_HU       = _C_HU
        C_P        = _C_ANT
        C_P_EXCESS = _C_ANT_OVER

        q_dates,    q_vals    = (read_csv_serie(ep["q_path"], has_header=False)
                                  if ep.get("q_path") and os.path.exists(ep["q_path"]) else ([], []))
        self._visu_q_data = (q_dates, q_vals)
        hu_dates,   hu_vals   = (read_csv_serie(ep["hu_path"])
                                  if ep.get("hu_path") and os.path.exists(ep["hu_path"]) else ([], []))
        self._visu_hu_data = (hu_dates, hu_vals)
        p_dates,    p_vals    = (read_csv_serie(ep["p_path"])
                                  if ep.get("p_path")  and os.path.exists(ep["p_path"])  else ([], []))
        p_liq_dates, p_liq_vals = (read_csv_serie(ep["p_liq_path"])
                                    if ep.get("p_liq_path") and os.path.exists(ep["p_liq_path"]) else ([], []))
        pant_dates, pant_vals = (read_csv_serie(ep["pant_path"])
                                  if ep.get("pant_path") and os.path.exists(ep["pant_path"]) else ([], []))

        # Seuil hyétogramme
        try:
            seuil = float(self._visu_seuil_var.get())
        except ValueError:
            seuil = 40.0
            self._visu_seuil_var.set("40")   # resynchronise l'affichage UI

        # Variables initialisées ici pour éviter NameError si p_dates est vide
        sol_aligned = []
        liq_aligned = []

        # ── Graphique haut : hyétogramme inversé (barres vers le bas) + HU ────────
        C_PANT = _C_PANT

        # Calcul de l'échelle Y globale (max Antilope + Panthère)
        all_p_max = max((max(p_vals) if p_vals else 0),
                        (max(pant_vals) if pant_vals else 0))
        y_bottom = max(all_p_max, 5) * 1.15

        # ── Panthère en premier (arrière-plan, zorder bas)
        pant_handles, pant_labels = [], []
        if pant_dates:
            bar_w_pant = (pant_dates[1] - pant_dates[0]) * 0.85 if len(pant_dates) >= 2 else timedelta(hours=1)
            bp = self._visu_ax_p.bar(pant_dates, pant_vals, width=bar_w_pant,
                                      color=C_PANT, alpha=0.25, align="center",
                                      edgecolor=C_PANT, linewidth=1.4,
                                      label="Panthère totale (mm)", zorder=1)
            for patch in bp:
                patch.set_linestyle("--")
            pant_handles.append(bp)
            pant_labels.append("Panthère totale (mm)")
            # Enregistrer les patches Panthère pour le tooltip (vérifiés en dernier)
            for rect, val in zip(bp.patches, pant_vals):
                self._visu_bar_info.append((rect, val, "Panthère"))

        # ── Antilope par-dessus (zorder élevé, alpha légèrement augmenté)
        C_P_SOL = _C_ANT_SOL
        ant_handles, ant_labels = [], []
        if p_dates:
            bar_w = (p_dates[1] - p_dates[0]) * 0.8 if len(p_dates) >= 2 else timedelta(hours=1)

            # Aligner les valeurs liquide sur les dates totales
            if p_liq_dates:
                liq_map = dict(zip(p_liq_dates, p_liq_vals))
                liq_aligned = [liq_map.get(d, 0.0) for d in p_dates]
                sol_aligned = [max(0.0, t - l) for t, l in zip(p_vals, liq_aligned)]
            else:
                liq_aligned = []
                sol_aligned = []

            if liq_aligned:
                # Mode liquide+solide : barres empilées liq (bas) + sol (haut)
                base_vals = [min(v, seuil) for v in liq_aligned]
                b_liq = self._visu_ax_p.bar(p_dates, base_vals, width=bar_w,
                                             color=C_P, alpha=0.82, align="center",
                                             zorder=3, label=f"Antilope totale ≤ {seuil:.0f} mm")
                ant_handles.append(b_liq)
                ant_labels.append(f"Antilope totale ≤ {seuil:.0f} mm")
                for rect, total in zip(b_liq.patches, p_vals):
                    self._visu_bar_info.insert(0, (rect, total, "Antilope liq"))
                liq_excess = [max(v - seuil, 0) for v in liq_aligned]
                if any(v > 0 for v in liq_excess):
                    b_liq_ex = self._visu_ax_p.bar(p_dates, liq_excess, width=bar_w,
                                                    bottom=base_vals,
                                                    color=C_P_EXCESS, alpha=0.25,
                                                    hatch="///", edgecolor=C_P_EXCESS, linewidth=1.5,
                                                    align="center", zorder=3,
                                                    label=f"Antilope totale > {seuil:.0f} mm")
                    ant_handles.append(b_liq_ex)
                    ant_labels.append(f"Antilope totale > {seuil:.0f} mm")
                    for rect, total in zip(b_liq_ex.patches, p_vals):
                        self._visu_bar_info.insert(0, (rect, total, "Antilope liq"))
                # Phase solide (graupel+neige) empilée au-dessus du liquide
                if any(v > 0 for v in sol_aligned):
                    b_sol = self._visu_ax_p.bar(p_dates, sol_aligned, width=bar_w,
                                                 bottom=liq_aligned,
                                                 color=C_P_SOL, alpha=0.85,
                                                 hatch="**", edgecolor="white", linewidth=0.4,
                                                 align="center", zorder=3,
                                                 label="Antilope solide (par diff.)")
                    # Liseré bleu fin (couleur liquide), rentré vers l'intérieur via shrink
                    import matplotlib.patches as _mp
                    _shrink = 0.012   # fraction de la largeur pour rentrer le liseré
                    for _patch in b_sol.patches:
                        _pw = _patch.get_width()
                        _ph = _patch.get_height()
                        _sx = _pw * _shrink
                        _sy = _ph * _shrink
                        self._visu_ax_p.add_patch(_mp.Rectangle(
                            (_patch.get_x() + _sx, _patch.get_y() + _sy),
                            _pw - 2 * _sx, _ph - 2 * _sy,
                            fill=False, edgecolor=C_P, linewidth=0.7, zorder=4))
                    ant_handles.append(b_sol)
                    ant_labels.append("Antilope solide (par diff.)")
                    for rect, sol_v, total in zip(b_sol.patches, sol_aligned, p_vals):
                        self._visu_bar_info.insert(0, (rect, sol_v, "Antilope sol"))
                        # Entrée total via la barre sol : présente même si liq_aligned=0
                        self._visu_bar_info.insert(0, (rect, total, "Antilope liq"))
            else:
                # Mode normal : barres totales avec seuil
                base_vals = [min(v, seuil) for v in p_vals]
                b1 = self._visu_ax_p.bar(p_dates, base_vals, width=bar_w,
                                          color=C_P, alpha=0.70, align="center",
                                          zorder=3, label=f"Antilope BV ≤ {seuil:.0f} mm")
                ant_handles.append(b1)
                ant_labels.append(f"Antilope BV ≤ {seuil:.0f} mm")
                for rect, total in zip(b1.patches, p_vals):
                    self._visu_bar_info.insert(0, (rect, total, "Antilope"))
                excess_vals = [max(v - seuil, 0) for v in p_vals]
                if any(v > 0 for v in excess_vals):
                    b2 = self._visu_ax_p.bar(p_dates, excess_vals, width=bar_w,
                                              bottom=base_vals,
                                              color=C_P_EXCESS, alpha=0.25,
                                              hatch="///", edgecolor=C_P_EXCESS, linewidth=1.5,
                                              align="center", zorder=3,
                                              label=f"Antilope BV > {seuil:.0f} mm")
                    ant_handles.append(b2)
                    ant_labels.append(f"Antilope BV > {seuil:.0f} mm")
                    for rect, excess_v, total in zip(b2.patches, excess_vals, p_vals):
                        if excess_v > 0:
                            self._visu_bar_info.insert(0, (rect, total, "Antilope"))
            self._visu_ax_p.axhline(seuil, color=C_P_EXCESS, linewidth=0.9,
                                     linestyle="--", alpha=0.6, zorder=4)

        if p_dates or pant_dates:
            self._visu_ax_p.set_ylim(y_bottom, 0)
        self._visu_ax_p.set_ylabel("Pluie BV (mm)", color=C_P, fontsize=9)
        self._visu_ax_p.tick_params(axis="y", labelcolor=C_P)
        self._visu_ax_p.set_title(f"Episode : {ep['label']}", fontsize=10, pad=6)
        self._visu_ax_p.grid(True, alpha=0.25, linestyle="--", color="#AAAAAA")
        self._visu_ax_p.set_facecolor("#F8F9FA")

        if not hu_dates:
            self._visu_ax_hu.text(
                0.5, 0.5,
                "HU non disponible\n(cochez « HU » lors de l'extraction)",
                ha="center", va="center", transform=self._visu_ax_hu.transAxes,
                fontsize=8, color="#AAAAAA", fontstyle="italic", multialignment="center")
        if hu_dates:
            self._visu_ax_hu.plot(hu_dates, hu_vals, color=C_HU, linewidth=1.5,
                                   linestyle="--", label="HU moyen (%)")
            hu_min_v = min(hu_vals)
            hu_max_v = max(hu_vals)
            hu_span  = max(hu_max_v - hu_min_v, 1)
            self._visu_ax_hu.set_ylim(
                max(0, hu_min_v - hu_span * 0.5),
                min(100, hu_max_v + hu_span * 0.5),
            )

            def _annot_hu(ax, dt, val, label_top, above=True):
                """Annotation en deux lignes : étiquette (petite) + valeur (normale).
                above=True  : étiquette au-dessus du point, valeur encore au-dessus
                above=False : étiquette en-dessous du point, valeur encore en-dessous
                """
                ax.plot(dt, val, "o", color=C_HU, markersize=5, zorder=5)
                if above:
                    y_lbl, y_val = 16, 6
                else:
                    y_lbl, y_val = -6, -16
                ax.annotate(label_top,
                            xy=(dt, val), xytext=(6, y_lbl),
                            textcoords="offset points",
                            fontsize=7, color=C_HU, fontstyle="italic",
                            bbox=dict(boxstyle="round,pad=0.15",
                                      fc="white", ec=C_HU, alpha=0.0, lw=0))
                ax.annotate(f"{val:.1f} %",
                            xy=(dt, val), xytext=(6, y_val),
                            textcoords="offset points",
                            fontsize=8.5, color=C_HU, fontweight="bold",
                            bbox=dict(boxstyle="round,pad=0.2",
                                      fc="white", ec=C_HU, alpha=0.85))

            # HU début — annotation au-dessus du point
            _annot_hu(self._visu_ax_hu, hu_dates[0], hu_vals[0], "HU début", above=True)

            # HU 6h — premier pas de temps à 06:00 exact (ou >= 06:00 si pas de 6h pile),
            # sur le même jour ou le lendemain si l'épisode commence après 6h.
            # On cherche le premier index dont l'heure == 6h ; si l'épisode démarre déjà
            # à ou après 6h on cherche le 6h du jour suivant.
            debut_dt = hu_dates[0]
            if debut_dt.hour < 6:
                # 6h est ce jour-là
                hu_6h_idx = next(
                    (i for i, d in enumerate(hu_dates) if d.hour >= 6), None)
            else:
                # Épisode commence >= 6h : chercher le prochain jour à 6h
                lendemain_6h = (debut_dt + timedelta(days=1)).replace(
                    hour=6, minute=0, second=0, microsecond=0)
                hu_6h_idx = next(
                    (i for i, d in enumerate(hu_dates) if d >= lendemain_6h), None)
            if hu_6h_idx is not None and hu_6h_idx != 0:
                _annot_hu(self._visu_ax_hu,
                          hu_dates[hu_6h_idx], hu_vals[hu_6h_idx],
                          "HU 6h", above=False)
        self._visu_ax_hu.set_ylabel("HU moyen (%)", color=C_HU, fontsize=9,
                                     labelpad=6)
        self._visu_ax_hu.yaxis.set_label_position("right")
        self._visu_ax_hu.tick_params(axis="y", labelcolor=C_HU)

        # Légende : Antilope inf / sup → Panthère → HU moyen
        # Cumuls intégrés directement dans les labels (pas de phantom entries)
        _sum_ant  = round(sum(p_vals))    if p_vals    else None
        _sum_pant = round(sum(pant_vals)) if pant_vals else None
        _sum_sol  = round(sum(sol_aligned)) if sol_aligned else None

        h_hu, l_hu = self._visu_ax_hu.get_legend_handles_labels()

        # Tableau légende tkinter 2 colonnes superposé en haut-droite
        self._visu_update_legende(
            ant_handles, ant_labels, pant_handles, pant_labels,
            h_hu, l_hu, _sum_ant, _sum_pant, _sum_sol, ep)

        # ── Encart stats Ant. vs Pan. (bas-droite) ────────────────────────────
        if p_dates and pant_dates:
            try:
                self._draw_antpan_stats_panel(
                    self._visu_ax_p, p_dates, p_vals, pant_dates, pant_vals,
                    C_P, C_PANT, seuil)
            except Exception as _e:
                logging.warning("_plot_episode : encart Ant/Pan non affiché "
                                "(épisode %s) — %s: %s",
                                ep.get('label', '?'), type(_e).__name__, _e)

        # ── Graphique bas : débit Q ou H ─────────────────────────────────────
        grandeur_ep = ep.get("grandeur", self.config_data.get("extraction", {}).get("grandeur", "Q"))
        if grandeur_ep == "H":
            seuils = self.config_data.get("seuils_h", {})
            unite_q = "m"
        else:
            seuils = self.config_data.get("seuils_q",
                     self.config_data.get("seuils", {}))
            unite_q = "m³/s"

        def _s(key):
            try: return float(seuils[key]) if key in seuils else None
            except (ValueError, TypeError): return None

        # Plage Y du graphique Q (pour masquer les labels hors zone)
        y_max = (max(q_vals) * 1.20) if q_vals else None

        # Zones de fond (spans verticaux infinis — l'échelle Y sera calée sur Q max)
        BIG = 1e9   # hauteur "infinie" pour axhspan
        # ZT : pointillé, couleur très pastel + label si dans la plage visible
        for lo_key, hi_key, face, line_c, label_c, lbl in [
            ("zt_jaune",  "jaune",  "#FEFDE7", "#D4AC0D", "#9A7D0A", "ZT Jaune"),
            ("zt_orange", "orange", "#FEF0E7", "#CA6F1E", "#784212", "ZT Orange"),
            ("zt_rouge",  None,     "#FEF0E7", "#C0392B", "#641E16", "ZT Rouge"),
        ]:
            lo = _s(lo_key)
            hi = _s(hi_key) if hi_key else BIG
            if lo is not None:
                self._visu_ax_q.axhspan(lo, hi if hi else BIG,
                    color=face, alpha=0.35, zorder=0)
                self._visu_ax_q.axhline(lo, color=line_c, lw=0.9, ls="--",
                    alpha=0.65, zorder=1)
                if y_max is not None and lo <= y_max:
                    self._visu_ax_q.text(0.002, lo,
                        f" {lbl} {lo:.0f} {unite_q}",
                        va="bottom", fontsize=7, color=label_c,
                        transform=self._visu_ax_q.get_yaxis_transform(),
                        zorder=2)
        # Seuils principaux : trait plein, couleur plus prononcée + label si dans la plage
        for key, face, line_c, label_c, lbl in [
            ("jaune",  "#FEFBC8", "#D4AC0D", "#9A7D0A", "Jaune"),
            ("orange", "#FCE0B5", "#CA6F1E", "#784212", "Orange"),
            ("rouge",  "#FAC8C3", "#C0392B", "#641E16", "Rouge"),
        ]:
            val = _s(key)
            if val is not None:
                self._visu_ax_q.axhspan(val, BIG, color=face, alpha=0.45, zorder=0)
                self._visu_ax_q.axhline(val, color=line_c, lw=1.4, ls="-",
                    alpha=0.9, zorder=1)
                if y_max is not None and val <= y_max:
                    self._visu_ax_q.text(0.002, val,
                        f" {lbl} {val:.0f} {unite_q}",
                        va="bottom", fontsize=7, color=label_c,
                        transform=self._visu_ax_q.get_yaxis_transform(),
                        zorder=2)

        if not q_dates:
            self._visu_ax_q.text(
                0.5, 0.5,
                "Débits non disponibles\n(cochez « Débits (Q) » lors de l'extraction)",
                ha="center", va="center", transform=self._visu_ax_q.transAxes,
                fontsize=8, color="#AAAAAA", fontstyle="italic", multialignment="center")

        # Courbe Q — tracée après les spans pour rester visible
        if q_dates:
            self._visu_ax_q.plot(q_dates, q_vals, color=C_Q, linewidth=1.8,
                                  label="Q (m³/s)", zorder=4)
            self._visu_ax_q.fill_between(q_dates, q_vals, alpha=0.12, color=C_Q, zorder=3)
            # Échelle Y basée uniquement sur les données Q
            q_max_val = max(q_vals)
            self._visu_ax_q.set_ylim(0, q_max_val * 1.20)
            # Forcer la plage x sur les données Q pour éviter le repli sur epoch
            self._visu_ax_q.set_xlim(q_dates[0], q_dates[-1])
            # Annotation Q début — étiquette au-dessus, valeur en-dessous de l'étiquette
            self._visu_ax_q.plot(q_dates[0], q_vals[0], "o", color=C_Q,
                                  markersize=5, zorder=5)
            self._visu_ax_q.annotate("Q début",
                xy=(q_dates[0], q_vals[0]), xytext=(6, 26),
                textcoords="offset points",
                fontsize=7, color=C_Q, fontstyle="italic",
                bbox=dict(boxstyle="round,pad=0.15", fc="white", ec=C_Q,
                          alpha=0.0, lw=0))
            self._visu_ax_q.annotate(f"{q_vals[0]:.1f} $m^3$/s",
                xy=(q_dates[0], q_vals[0]), xytext=(6, 10),
                textcoords="offset points",
                fontsize=8.5, color=C_Q, fontweight="bold",
                bbox=dict(boxstyle="round,pad=0.2", fc="white",
                          ec=C_Q, alpha=0.85))
            # Annotation Q max
            q_max_val = max(q_vals)
            q_max_idx = q_vals.index(q_max_val)
            q_max_dt  = q_dates[q_max_idx]
            self._visu_ax_q.plot(q_max_dt, q_max_val, "o", color=C_Q,
                                  markersize=5, zorder=5)
            self._visu_ax_q.annotate("Q max",
                xy=(q_max_dt, q_max_val), xytext=(6, 34),
                textcoords="offset points",
                fontsize=7, color=C_Q, fontstyle="italic",
                bbox=dict(boxstyle="round,pad=0.15", fc="white", ec=C_Q,
                          alpha=0.0, lw=0))
            self._visu_ax_q.annotate(
                f"{q_max_val:.1f} $m^3$/s\n{q_max_dt.strftime('%d/%m %H:%M')}",
                xy=(q_max_dt, q_max_val), xytext=(6, 10),
                textcoords="offset points",
                fontsize=8.5, color=C_Q, fontweight="bold",
                linespacing=1.3,
                bbox=dict(boxstyle="round,pad=0.2", fc="white",
                          ec=C_Q, alpha=0.85))

        ylabel_q = f"Hauteur H ({unite_q})" if grandeur_ep == "H" else f"Débit Q ({unite_q})"
        self._visu_ax_q.set_ylabel(ylabel_q, color=C_Q, fontsize=9)
        self._visu_ax_q.tick_params(axis="y", labelcolor=C_Q)
        self._visu_ax_q.grid(True, alpha=0.25, linestyle="--", color="#AAAAAA", zorder=1)
        self._visu_ax_q.set_facecolor("#F8F9FA")

        # ── Légende Q + case à cocher info-bulle dans un seul bloc tkinter ──
        h3, l3 = self._visu_ax_q.get_legend_handles_labels()
        frm_q = getattr(self, "_visu_legende_q_frame", None)
        if frm_q is not None:
            for w in frm_q.winfo_children():
                w.destroy()
            BG_Q = "#FAFAFA"
            frm_q.config(bg=BG_Q)
            import matplotlib.colors as _mcolors
            for handle, label in zip(h3, l3):
                try:
                    hex_c = _mcolors.to_hex(handle.get_color())
                except Exception:
                    try:
                        hex_c = _mcolors.to_hex(handle.get_facecolor()[0])
                    except Exception:
                        hex_c = "#333333"
                f = tk.Frame(frm_q, bg=BG_Q)
                f.pack(fill="x", padx=2, pady=0)
                tk.Label(f, text="—", bg=BG_Q, fg=hex_c,
                         font=("TkDefaultFont", 9, "bold")).pack(side=tk.LEFT, padx=(2, 1))
                tk.Label(f, text=label, bg=BG_Q, fg="#222",
                         font=("TkDefaultFont", 7), anchor="w").pack(side=tk.LEFT)
            # Séparateur + case à cocher
            tk.Frame(frm_q, height=1, bg="#CCCCCC").pack(fill="x", pady=(3, 1))
            def _toggle_tooltip_q(*_):
                if not self.var_visu_labels_q.get():
                    tt = getattr(self, "_visu_tooltip_q", None)
                    if tt and tt.get_visible():
                        tt.set_visible(False)
                        self._visu_canvas.draw_idle()
            tk.Checkbutton(frm_q, text="Info-bulle Q/H", variable=self.var_visu_labels_q,
                           command=_toggle_tooltip_q,
                           bg=BG_Q, fg="#444", font=("TkDefaultFont", 7),
                           activebackground=BG_Q, anchor="w").pack(fill="x", padx=2, pady=(0, 2))
            frm_q.update_idletasks()
            # Positionnement dans le coin haut-droit du graphique Q
            bbox_q = self._visu_ax_q.get_position()   # figure coords (0=bas, 1=haut)
            frm_q.place(relx=bbox_q.x1, rely=1.0 - bbox_q.y1, anchor="ne")

        # ── Synchronisation et formatage de l'axe X (identique sur les 2 graphiques) ─
        all_dates = sorted(
            [d for d in q_dates] +
            [d for d in p_dates] +
            [d for d in hu_dates]
        )
        if all_dates:
            x_min, x_max = all_dates[0], all_dates[-1]
            span_h = (x_max - x_min).total_seconds() / 3600
            # Choisir le pas de graduations selon la durée totale
            if span_h <= 24:
                major_loc = mdates.HourLocator(byhour=range(0, 24, 3))   # toutes les 3h
            elif span_h <= 72:
                major_loc = mdates.HourLocator(byhour=range(0, 24, 6))   # toutes les 6h
            elif span_h <= 168:
                major_loc = mdates.HourLocator(byhour=[0, 12])           # 2×/jour
            else:
                major_loc = mdates.DayLocator()                           # 1×/jour
            fmt = mdates.DateFormatter("%d/%m\n%H:%M")
            marge = timedelta(hours=max(1, span_h * 0.02))
            for ax in (self._visu_ax_p, self._visu_ax_q):
                ax.set_xlim(x_min - marge, x_max + marge)
                ax.xaxis.set_major_locator(major_loc)
                ax.xaxis.set_major_formatter(fmt)
                ax.tick_params(axis="x", labelsize=7)

        self._visu_canvas.draw()

    # ── Tooltip survol barres hyétogramme ────────────────────────────────────

    def _on_hyet_hover(self, event):
        """Affiche la valeur au survol : mm pour les barres pluie, m³/s pour la courbe Q."""
        if not HAS_MPL:
            return

        redraw = False

        # ── Graphique Q (courbe) ──────────────────────────────────────────────
        _tooltip_q_on = getattr(self, "var_visu_labels_q", None)
        _tooltip_q_on = _tooltip_q_on.get() if _tooltip_q_on else True
        _tooltip_p_on = getattr(self, "var_visu_labels_p", None)
        _tooltip_p_on = _tooltip_p_on.get() if _tooltip_p_on else True

        in_q = event.inaxes is self._visu_ax_q
        q_dates, q_vals = getattr(self, "_visu_q_data", ([], []))
        if _tooltip_q_on and in_q and q_dates and event.xdata is not None:
            import matplotlib.dates as _mdates
            # Trouver le point Q le plus proche en x
            x_num = event.xdata
            q_nums = _mdates.date2num(q_dates)
            idx = min(range(len(q_nums)), key=lambda i: abs(q_nums[i] - x_num))
            qv = q_vals[idx]
            qd = q_dates[idx]
            txt_q = f"{qd.strftime('%d/%m %H:%M')} — {qv:.1f} m³/s"
            if self._visu_tooltip_q is None:
                self._visu_tooltip_q = self._visu_ax_q.annotate(
                    txt_q,
                    xy=(qd, qv), xytext=(10, 10), textcoords="offset points",
                    fontsize=7.5,
                    bbox=dict(boxstyle="round,pad=0.3", facecolor="#EAF2FF",
                              edgecolor="#1A5276", linewidth=0.7, alpha=0.93),
                    zorder=20)
            else:
                self._visu_tooltip_q.set_text(txt_q)
                self._visu_tooltip_q.xy = (qd, qv)
                self._visu_tooltip_q.set_visible(True)
            redraw = True
        else:
            if getattr(self, "_visu_tooltip_q", None) and self._visu_tooltip_q.get_visible():
                self._visu_tooltip_q.set_visible(False)
                redraw = True

        # ── Graphique pluie (barres) ──────────────────────────────────────────
        # _visu_ax_hu est un twinx() de _visu_ax_p : il intercepte les events souris.
        # On utilise les coordonnées X (dates partagées) plutôt que rect.contains()
        # qui échoue quand l'axes capturant != l'axes contenant les patches.
        in_p = event.inaxes in (self._visu_ax_p, self._visu_ax_hu)
        if not _tooltip_p_on or not in_p or not self._visu_bar_info or event.xdata is None:
            if self._visu_tooltip_artist and self._visu_tooltip_artist.get_visible():
                self._visu_tooltip_artist.set_visible(False)
                redraw = True
            if redraw:
                self._visu_canvas.draw_idle()
            return

        # ── Trouver la colonne de barres la plus proche en X ─────────────────
        x_cur = event.xdata
        # 1er passage : trouver le centre X du bar le plus proche
        best_dist, best_cx = float('inf'), None
        for rect, val, label in self._visu_bar_info:
            if rect.get_height() == 0:
                continue
            bar_cx = rect.get_x() + rect.get_width() / 2
            dist = abs(bar_cx - x_cur)
            if dist < best_dist:
                best_dist = dist
                best_cx = bar_cx

        # Pas de barre ou curseur trop loin (> 1 largeur de barre)
        if best_cx is None:
            if self._visu_tooltip_artist and self._visu_tooltip_artist.get_visible():
                self._visu_tooltip_artist.set_visible(False)
                redraw = True
            if redraw:
                self._visu_canvas.draw_idle()
            return

        # 2e passage : collecter TOUTES les barres à ce centre X (même colonne)
        # Ordre d'insertion : Antilope en tête (insert 0), Panthère en queue (append)
        seen_labels = {}
        bar_half_w = None
        # Ancrage Y : position souris convertie en coordonnées de l'axe pluie
        if event.inaxes is self._visu_ax_hu and event.xdata is not None:
            import matplotlib.transforms as _mtr
            _disp = self._visu_ax_hu.transData.transform((event.xdata, event.ydata))
            ann_y = self._visu_ax_p.transData.inverted().transform(_disp)[1]
        else:
            ann_y = event.ydata if event.ydata is not None else 0.0
        for rect, val, label in self._visu_bar_info:
            if rect.get_height() == 0:
                continue
            bar_cx = rect.get_x() + rect.get_width() / 2
            if abs(bar_cx - best_cx) > (rect.get_width() * 0.1):
                continue
            if bar_half_w is None:
                bar_half_w = rect.get_width() / 2
            if label not in seen_labels:
                seen_labels[label] = val

        # Vérifier que le curseur est dans la largeur d'une barre
        if bar_half_w is not None and best_dist > bar_half_w:
            if self._visu_tooltip_artist and self._visu_tooltip_artist.get_visible():
                self._visu_tooltip_artist.set_visible(False)
                redraw = True
            if redraw:
                self._visu_canvas.draw_idle()
            return

        # ── Ajouter HU au même pas de temps ──────────────────────────────────
        hu_dates, hu_vals = getattr(self, "_visu_hu_data", ([], []))
        hu_str = None
        if hu_dates:
            import matplotlib.dates as _mdates2
            hu_nums = _mdates2.date2num(hu_dates)
            idx_hu = min(range(len(hu_nums)), key=lambda i: abs(hu_nums[i] - best_cx))
            hu_str = f"{hu_vals[idx_hu]:.1f} %"

        # ── Construire le texte multi-lignes ──────────────────────────────────
        lines_txt = []
        # Ant. totale
        tot_val = seen_labels.get("Antilope liq") or seen_labels.get("Antilope")
        if tot_val is not None:
            lines_txt.append(f"Ant. totale  : {tot_val:.1f} mm")
        # Ant. liquide = totale - solide (mode liq+sol uniquement)
        sol_val = seen_labels.get("Antilope sol")
        if tot_val is not None and sol_val is not None:
            liq_val = max(0.0, tot_val - sol_val)
            lines_txt.append(f"Ant. liquide : {liq_val:.1f} mm")
        # Ant. solide
        if sol_val is not None:
            lines_txt.append(f"Ant. solide  : {sol_val:.1f} mm")
        # Panthère
        pan_val = seen_labels.get("Panthère")
        if pan_val is not None:
            lines_txt.append(f"Panthère     : {pan_val:.1f} mm")
        if hu_str:
            lines_txt.append(f"HU           : {hu_str}")
        txt = "\n".join(lines_txt) if lines_txt else ""

        if not txt:
            if self._visu_tooltip_artist and self._visu_tooltip_artist.get_visible():
                self._visu_tooltip_artist.set_visible(False)
                redraw = True
            if redraw:
                self._visu_canvas.draw_idle()
            return

        if self._visu_tooltip_artist is None:
            self._visu_tooltip_artist = self._visu_ax_p.annotate(
                txt,
                xy=(best_cx, ann_y), xytext=(10, 10), textcoords="offset points",
                fontsize=7.5, linespacing=1.4,
                bbox=dict(boxstyle="round,pad=0.35", facecolor="#FFFDE7",
                          edgecolor="#AAAAAA", linewidth=0.7, alpha=0.95),
                zorder=20)
        else:
            self._visu_tooltip_artist.set_text(txt)
            self._visu_tooltip_artist.xy = (best_cx, ann_y)
            self._visu_tooltip_artist.set_visible(True)

        self._visu_canvas.draw_idle()

    # ── Tableau légende cliquable (Produit | Cumul) ──────────────────────────

    def _visu_update_legende(self, ant_handles, ant_labels, pant_handles, pant_labels,
                              h_hu, l_hu, sum_ant, sum_pant, sum_sol, ep):
        """Tableau tkinter 2 colonnes (Produit | Cumul) superposé en haut-droite du canvas."""
        frm = getattr(self, "_visu_legende_frame", None)
        if frm is None:
            return
        for w in frm.winfo_children():
            w.destroy()

        BG         = "#FAFAFA"
        HDR_BG     = "#EEF2F7"
        C_P        = _C_ANT
        C_P_EXCESS = _C_ANT_OVER
        C_PANT     = _C_PANT
        C_HU       = _C_HU
        frm.config(bg=BG)

        # En-têtes
        tk.Label(frm, text="Produit", bg=HDR_BG, fg="#333",
                 font=("TkDefaultFont", 7, "bold"), padx=4, pady=1,
                 anchor="w", width=20).grid(row=0, column=0, sticky="ew", padx=(0, 1), pady=(0, 1))
        tk.Label(frm, text="Cumul", bg=HDR_BG, fg="#333",
                 font=("TkDefaultFont", 7, "bold"), padx=4, pady=1,
                 anchor="w", width=10).grid(row=0, column=1, sticky="ew", pady=(0, 1))

        row = 1

        def _ligne(produit_txt, cumul_mm, couleur, produit_key, icon="■"):
            nonlocal row
            # Pastille + nom produit
            f = tk.Frame(frm, bg=BG)
            f.grid(row=row, column=0, sticky="ew", padx=(0, 1), pady=0)
            tk.Label(f, text=icon, bg=BG, fg=couleur,
                     font=("TkDefaultFont", 8)).pack(side=tk.LEFT, padx=(2, 1))
            tk.Label(f, text=produit_txt, bg=BG, fg="#222",
                     font=("TkDefaultFont", 7), anchor="w").pack(side=tk.LEFT)
            # Cumul (cliquable si données GRD disponibles)
            if cumul_mm is not None and produit_key in ("antilope", "panthere"):
                lbl = tk.Label(frm, text=f"{cumul_mm} mm", bg=BG, fg=couleur,
                               font=("TkDefaultFont", 7, "underline"),
                               cursor="hand2", padx=4, anchor="w")
                lbl.grid(row=row, column=1, sticky="w", pady=0)
                lbl.bind("<Button-1>",
                         lambda _e, p=produit_key: self._visu_ouvrir_cumul_spatial(p, ep))
            else:
                # cumul_mm peut être un nombre (→ on ajoute " mm") ou une chaîne déjà formatée
                if cumul_mm is None:
                    _cum_txt = "—"
                elif isinstance(cumul_mm, str):
                    _cum_txt = cumul_mm
                else:
                    _cum_txt = f"{cumul_mm} mm"
                tk.Label(frm, text=_cum_txt,
                         bg=BG, fg="#888", font=("TkDefaultFont", 7),
                         padx=4, anchor="w").grid(row=row, column=1, sticky="w", pady=0)
            row += 1

        if ant_handles:
            # Couleur et icône déduites du label (pas de l'index) pour rester cohérent
            # quelle que soit la combinaison liq / liq_ex / sol présente.
            for _i, _lbl in enumerate(ant_labels):
                _lbl_l = _lbl.lower()
                if "solide" in _lbl_l:
                    _col, _icn = _C_ANT_SOL, "■"
                    # Cumul solide + % du total
                    if sum_sol is not None and sum_ant:
                        _pct_sol = round(sum_sol / sum_ant * 100)
                        _cum_sol = f"{sum_sol} mm ({_pct_sol} %)"
                    else:
                        _cum_sol = None
                    _ligne(_lbl, _cum_sol, _col, "", _icn)
                    continue
                elif ">" in _lbl:
                    _col, _icn = C_P_EXCESS, "▨"
                else:
                    _col, _icn = C_P, "■"
                _ligne(_lbl, sum_ant if _i == 0 else None, _col, "antilope" if _i == 0 else "", _icn)

        if pant_handles:
            lbl_pan = pant_labels[0] if pant_labels else "Panthère totale"
            _ligne(lbl_pan, sum_pant, C_PANT, "panthere")

        for lh, ll in zip(h_hu, l_hu):
            _ligne(ll, None, C_HU, "")

        # ── Cases à cocher : désactiver étiquettes ───────────────────────────
        sep = tk.Frame(frm, height=1, bg="#CCCCCC")
        sep.grid(row=row, column=0, columnspan=2, sticky="ew", pady=(3, 1))
        row += 1

        def _toggle_tooltip_p(*_):
            if not self.var_visu_labels_p.get():
                tt = getattr(self, "_visu_tooltip_artist", None)
                if tt and tt.get_visible():
                    tt.set_visible(False)
                    self._visu_canvas.draw_idle()

        chk_p = tk.Checkbutton(frm, text="Info-bulle pluies et HU", variable=self.var_visu_labels_p,
                                command=_toggle_tooltip_p,
                                bg=BG, fg="#444", font=("TkDefaultFont", 7),
                                activebackground=BG, anchor="w")
        chk_p.grid(row=row, column=0, columnspan=2, sticky="w", padx=2, pady=(0, 2))
        row += 1

        # relx=0.93 → right=0.93 du GridSpec ; rely=0.03 → top=0.97 du GridSpec
        frm.update_idletasks()
        frm.place(relx=0.93, rely=0.03, anchor="ne")

    # ── Visualisation spatialisée cumul pluie ────────────────────────────────

    def _visu_ouvrir_cumul_spatial(self, _produit, ep):
        """Redirige vers la fenêtre unifiée (Antilope + Panthère côte à côte)."""
        self._visu_ouvrir_cumuls_spatiaux(ep)

    def _visu_ouvrir_cumuls_spatiaux(self, ep):
        """Fenêtre unique : cumuls Antilope et Panthère côte à côte, masque BV, colorbar commune."""
        if not HAS_MPL or not HAS_NUMPY:
            return

        _, _, pluies_dir, bv_dir = self._get_out_dirs()
        key      = ep.get("_key", ep.get("label", ""))
        cumul_dir = os.path.join(bv_dir, "GRD cumuls")

        # ── Charger / calculer les deux GRDs ────────────────────────────────
        C_ANT  = _C_ANT
        C_PANT = _C_PANT
        COULEURS = {"antilope": C_ANT, "panthere": C_PANT}

        PRODUITS = [
            ("antilope", [f"AntJ1-Ep_{key}", f"Pluie-Ep_{key}"], "AntJ1_CumulGRD-Ep_"),
            ("antilope_liq", [f"AntJ1-Liq-Ep_{key}"],            "AntJ1-Liq_CumulGRD-Ep_"),
            ("panthere", [f"Pant-Ep_{key}"],                      "Pant_CumulGRD-Ep_"),
        ]
        results = {}
        for produit, candidates, pfx in PRODUITS:
            cumul_path = os.path.join(cumul_dir, f"{pfx}{key}.grd")
            if not os.path.isfile(cumul_path):
                grd_dir = next(
                    (os.path.join(pluies_dir, c) for c in candidates
                     if os.path.isdir(os.path.join(pluies_dir, c))), None)
                if grd_dir is None:
                    results[produit] = None
                    continue
                try:
                    arr, hdr = self._calculer_cumul_grd(grd_dir)
                    os.makedirs(cumul_dir, exist_ok=True)
                    self._ecrire_grd(cumul_path, arr, hdr)
                    results[produit] = (arr, hdr)
                except Exception as exc:
                    print(f"[WARN] cumul {produit} : {exc}")
                    results[produit] = None
            else:
                try:
                    results[produit] = self._lire_grd(cumul_path)
                except Exception as exc:
                    print(f"[WARN] lecture cumul {produit} : {exc}")
                    results[produit] = None

        # GRD solide = total − liquide (pixel par pixel, ≥ 0)
        if results.get("antilope") and results.get("antilope_liq"):
            arr_tot, hdr_tot = results["antilope"]
            arr_liq, _       = results["antilope_liq"]
            arr_sol = np.maximum(0.0, arr_tot - arr_liq)
            results["antilope_sol"] = (arr_sol, hdr_tot)
        else:
            results["antilope_sol"] = None

        if all(v is None for v in results.values()):
            messagebox.showwarning("Cumul spatial",
                f"Aucune donnée GRD disponible pour l'épisode « {key} »")
            return

        # ── Masque BV ────────────────────────────────────────────────────────
        masque_path = getattr(self, "var_masque_asc", None)
        masque_path = masque_path.get().strip() if masque_path else \
                      self.config_data.get("station", {}).get("masque_asc", "")
        masque_array = None
        mask_header  = None
        if masque_path and os.path.isfile(masque_path):
            try:
                masque_array, mask_header = self._lire_asc_numpy(masque_path)
            except Exception as exc:
                print(f"[WARN] masque BV : {exc}")

        # ── Fenêtre ──────────────────────────────────────────────────────────
        top = tk.Toplevel(self)
        top.title(f"Cumuls spatialisés — {key}")
        top.geometry("1600x600")
        _ico = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo_OPALE.ico")
        if os.path.isfile(_ico):
            try: top.iconbitmap(_ico)
            except Exception: pass

        fig = Figure(figsize=(16, 5.8), dpi=96)
        fig.patch.set_facecolor("#F8F9FA")
        gs = GridSpec(1, 4, figure=fig, width_ratios=[1, 1, 1, 0.06],
                      wspace=0.18, left=0.05, right=0.94, top=0.84, bottom=0.10)

        bounds = [0, 2, 5, 10, 17, 25, 35, 45, 55, 70, 100, 150, 200, 300, 9999]
        colors_cls = [
            "#FFFFFF",   # 0–2   (pas de pluie significative)
            "#55007F",   # 2–5   violet
            "#003DB9",   # 5–10  bleu marine
            "#2385F5",   # 10–17 bleu
            "#77FFF4",   # 17–25 cyan clair
            "#00E100",   # 25–35 vert vif
            "#458530",   # 35–45 vert foncé
            "#F7E44C",   # 45–55 jaune-vert
            "#FFBF1D",   # 55–70 jaune-orange
            "#FF8202",   # 70–100 orange
            "#FF0000",   # 100–150 rouge
            "#942503",   # 150–200 brun rouge foncé
            "#FF55FF",   # 200–300 magenta
            "#FFAAFF",   # >300  rose clair
        ]
        cmap_disc = mcolors.ListedColormap(colors_cls)
        norm_disc = mcolors.BoundaryNorm(bounds, cmap_disc.N)

        img_ref  = None
        GREY     = [0.25, 0.25, 0.25, 0.50]

        def _pixels_dans_bv(data_grd, hdr_grd):
            """Retourne les valeurs GRD non-NaN dont le centre de pixel est dans le masque BV."""
            if masque_array is None or mask_header is None:
                return data_grd[~np.isnan(data_grd)]
            mx  = mask_header["xllcorner"]; my  = mask_header["yllcorner"]
            mcs = mask_header["cellsize"]
            mnr = mask_header["nrows"];     mnc = mask_header["ncols"]
            nr_g = hdr_grd["nrows"];        nc_g = hdr_grd["ncols"]
            cs_g = hdr_grd["cellsize"]
            xll_g = hdr_grd["xllcorner"];  yll_g = hdr_grd["yllcorner"]
            # Centres X de chaque colonne GRD
            gx = xll_g + (np.arange(nc_g) + 0.5) * cs_g          # (nc_g,)
            # Centres Y de chaque ligne GRD (origin="upper" → ligne 0 = haut)
            gy = yll_g + (nr_g - np.arange(nr_g) - 0.5) * cs_g   # (nr_g,)
            # Indices dans le masque correspondant à chaque pixel GRD
            mi = ((my + mnr * mcs - gy) / mcs).astype(int)        # (nr_g,)
            mj = ((gx - mx) / mcs).astype(int)                    # (nc_g,)
            # Grille 2D des indices (broadcasting)
            MI = mi[:, np.newaxis] * np.ones(nc_g, dtype=int)     # (nr_g, nc_g)
            MJ = np.ones(nr_g, dtype=int)[:, np.newaxis] * mj     # (nr_g, nc_g)
            valid = (MI >= 0) & (MI < mnr) & (MJ >= 0) & (MJ < mnc)
            in_bv = np.zeros((nr_g, nc_g), dtype=bool)
            in_bv[valid] = masque_array[MI[valid], MJ[valid]] == 1
            mask_final = in_bv & ~np.isnan(data_grd)
            return data_grd[mask_final].astype(np.float32)

        def _appliquer_masque(ax, hdr_grd):
            """Overlay gris hors BV + contour BV + rectangles jusqu'aux bords bbox."""
            if masque_array is None or mask_header is None:
                return
            mx  = mask_header["xllcorner"]; my  = mask_header["yllcorner"]
            mcs = mask_header["cellsize"]
            mnr = mask_header["nrows"];     mnc = mask_header["ncols"]
            mx2 = mx + mnc * mcs;          my2 = my + mnr * mcs
            mext = [mx, mx2, my, my2]

            # Pixels hors BV dans l'extent du masque
            rgba = np.zeros((mnr, mnc, 4), dtype=np.float32)
            rgba[masque_array == 0] = GREY
            ax.imshow(rgba, origin="upper", extent=mext,
                      interpolation="nearest", zorder=2)

            # 4 bandes entre bbox GRD et extent masque
            gx1 = hdr_grd["xllcorner"]; gy1 = hdr_grd["yllcorner"]
            gx2 = gx1 + hdr_grd["ncols"] * hdr_grd["cellsize"]
            gy2 = gy1 + hdr_grd["nrows"] * hdr_grd["cellsize"]
            for xy, w, h in [
                ((gx1, gy1), mx  - gx1, gy2 - gy1),   # gauche
                ((mx2, gy1), gx2 - mx2, gy2 - gy1),   # droite
                ((mx,  gy1), mnc * mcs, my  - gy1),   # bas
                ((mx,  my2), mnc * mcs, gy2 - my2),   # haut
            ]:
                if w > 0 and h > 0:
                    ax.add_patch(_MplRectangle(xy, w, h, color=GREY, zorder=2))

            # Contour BV
            ax.contour(masque_array, levels=[0.5], colors=["#000000"],
                       linewidths=[1.2], origin="upper", extent=mext, zorder=3)

        stats_by_prod = {}   # {produit: {"cv":…, "gini":…, "max_moy":…} | None}

        COULEURS["antilope_sol"] = _C_ANT_SOL

        # ── Panneaux : Antilope totale | Antilope solide | Panthère ─────────
        PANELS = [
            (0, "antilope",     "Antilope",          False),
            (1, "antilope_sol", "Antilope solide\n(par diff.)", True),
            (2, "panthere",     "Panthère",           False),
        ]

        def _calc_stats(produit, data, hdr):
            pixels_bv = _pixels_dans_bv(data, hdr)
            cumul_txt = f"{round(float(np.nanmean(pixels_bv)))} mm" \
                        if pixels_bv.size > 0 else "— mm"
            if pixels_bv.size > 1:
                mu_bv = float(np.mean(pixels_bv))
                if mu_bv > 0:
                    cv_bv     = float(np.std(pixels_bv)) / mu_bv
                    maxmoy_bv = float(np.max(pixels_bv)) / mu_bv
                    px_s = np.sort(pixels_bv)
                    n_s  = len(px_s)
                    gini_bv = float(
                        (2 * np.dot(np.arange(1, n_s + 1, dtype=np.float64), px_s)
                         / (n_s * float(np.sum(px_s)))) - (n_s + 1) / n_s)
                    stats_by_prod[produit] = {
                        "cv":      max(0.0, cv_bv),
                        "gini":    max(0.0, gini_bv),
                        "max_moy": maxmoy_bv,
                    }
                else:
                    stats_by_prod[produit] = None
            else:
                stats_by_prod[produit] = None
            return cumul_txt

        for col_i, produit, titre, hatched in PANELS:
            ax = fig.add_subplot(gs[0, col_i])
            res = results.get(produit)
            if res is None:
                ax.text(0.5, 0.5, f"Données\nnon disponibles",
                        ha="center", va="center", transform=ax.transAxes,
                        fontsize=10, color="#888888")
                ax.text(0.5, 1.03, titre, transform=ax.transAxes,
                        ha="center", va="bottom", fontsize=9, fontweight="bold",
                        clip_on=False)
                continue

            arr, hdr = res
            nc  = hdr["ncols"];  nr  = hdr["nrows"]
            xll = hdr["xllcorner"]; yll = hdr["yllcorner"]; cs = hdr["cellsize"]
            nodata = hdr.get("nodata", -9999)
            data = np.where(arr == nodata, np.nan, arr)
            ext  = [xll, xll + nc*cs, yll, yll + nr*cs]

            if hatched:
                # Palette semi-transparente
                img = ax.imshow(data, origin="upper", extent=ext,
                                cmap=cmap_disc, norm=norm_disc,
                                interpolation="nearest", alpha=0.55)
                # Hachures uniquement sur les pixels > 0
                _valid_max = float(np.nanmax(data)) if np.any(~np.isnan(data) & (data > 0)) else None
                if _valid_max is not None:
                    try:
                        import matplotlib as _mpl
                        _xs = np.linspace(ext[0], ext[1], nc)
                        _ys = np.linspace(ext[2], ext[3], nr)   # bas → haut
                        _d_flip = np.flipud(data)                # flipud pour contourf (Y croissant)
                        # hatch.color contrôle la couleur réelle des hachures en mpl récent
                        _prev_hatch = _mpl.rcParams.get("hatch.color", "black")
                        _mpl.rcParams["hatch.color"] = "#444444"
                        _cf = ax.contourf(_xs, _ys, _d_flip,
                                          levels=[0.001, _valid_max + 1],
                                          hatches=["///"], colors=["none"], zorder=3)
                        _mpl.rcParams["hatch.color"] = _prev_hatch
                        for _coll in getattr(_cf, "collections", []):
                            _coll.set_edgecolor("#FFFFFF")
                            _coll.set_linewidth(0.4)
                    except Exception as _exc:
                        logging.warning("hachures contourf : %s", _exc)
            else:
                img = ax.imshow(data, origin="upper", extent=ext,
                                cmap=cmap_disc, norm=norm_disc,
                                interpolation="nearest")
            img_ref = img
            _appliquer_masque(ax, hdr)

            cumul_txt = _calc_stats(produit, data, hdr)
            couleur_titre = COULEURS.get(produit, "#333333")
            lbl_titre = "Cumul total" if produit != "antilope_sol" else "Cumul solide"
            ax.text(0.5, 1.03, f"{titre} — {lbl_titre} : {cumul_txt}",
                    transform=ax.transAxes, ha="center", va="bottom",
                    fontsize=9, fontweight="bold", color=couleur_titre,
                    clip_on=False)
            ax.set_xlabel("Lambert 93 X (m)", fontsize=7)
            if col_i == 0:
                ax.set_ylabel("Lambert 93 Y (m)", fontsize=7)
            else:
                ax.tick_params(labelleft=False)
                ax.yaxis.offsetText.set_visible(False)
            ax.tick_params(labelsize=6)

        # Colorbar unique à droite
        if img_ref is not None:
            ax_cb = fig.add_subplot(gs[0, 3])
            cb = fig.colorbar(img_ref, cax=ax_cb)
            cb.set_label("mm", fontsize=8)
            tick_vals = [b for b in bounds if 0 < b < 9999]
            cb.set_ticks(tick_vals)
            cb.set_ticklabels(
                [str(v) for v in tick_vals[:-1]] + [f"> {tick_vals[-1]}"]
            )
            cb.ax.tick_params(labelsize=7)
            cb.ax.text(0.5, -0.02, "Palette « Hydro »\nSuperviseur national",
                       ha="center", va="top", fontsize=5, color="#666666",
                       transform=cb.ax.transAxes)

        fig.suptitle(f"Cumuls spatialisés — {key}", fontsize=11, fontweight="bold", y=0.97)

        def _ajouter_bloc_stats(parent, stats):
            if stats is None:
                tk.Label(parent, text="Données non disponibles",
                         fg="#888888", bg="white",
                         font=("Arial", 8)).pack(padx=8, anchor="w")
                return
            for idx_lbl, valeur, seuil_info in [
                ("Coeff. Var.", f"{stats['cv']:.2f}",      App._seuil_cv(stats['cv'])),
                ("Gini",        f"{stats['gini']:.2f}",    App._seuil_gini(stats['gini'])),
                ("Max/Moy",     f"{stats['max_moy']:.2f}", App._seuil_maxmoy(stats['max_moy'])),
            ]:
                libelle, fg, bg = seuil_info
                row = tk.Frame(parent, bg="white")
                row.pack(anchor="w", padx=6, pady=1)
                tk.Label(row, text=f"{idx_lbl} = {valeur}",
                         width=15, anchor="w", bg="white",
                         font=("Arial", 8, "bold")).pack(side="left")
                tk.Label(row, text=libelle, fg=fg, bg=bg,
                         font=("Arial", 8), padx=4, pady=1).pack(side="left")

        # ── Bandeau stats (packé AVANT le canvas → reste en bas) ─────────────
        stats_bar = tk.Frame(top, bg="white", relief="groove", bd=1)
        stats_bar.pack(fill=tk.X, side=tk.BOTTOM, padx=4, pady=(2, 4))

        tk.Button(stats_bar, text=" ⓘ ", font=("Arial", 10, "bold"),
                  bg="#1F618D", fg="white", relief="flat", cursor="hand2",
                  command=lambda: self._popup_formules_indices(top)
                  ).pack(side="right", padx=10, pady=4)

        frm_ant = tk.Frame(stats_bar, bg="white")
        frm_ant.pack(side="left", fill="both", expand=True, padx=(8, 4), pady=2)
        tk.Label(frm_ant, text="Antilope totale", fg=C_ANT, bg="white",
                 font=("Arial", 8, "bold")).pack(anchor="w")
        _ajouter_bloc_stats(frm_ant, stats_by_prod.get("antilope"))

        tk.Frame(stats_bar, width=1, bg="#CCCCCC").pack(side="left", fill="y", pady=4)

        frm_sol = tk.Frame(stats_bar, bg="white")
        frm_sol.pack(side="left", fill="both", expand=True, padx=(4, 4), pady=2)
        tk.Label(frm_sol, text="Antilope solide", fg=_C_ANT_SOL, bg="white",
                 font=("Arial", 8, "bold")).pack(anchor="w")
        _ajouter_bloc_stats(frm_sol, stats_by_prod.get("antilope_sol"))

        tk.Frame(stats_bar, width=1, bg="#CCCCCC").pack(side="left", fill="y", pady=4)

        frm_pant = tk.Frame(stats_bar, bg="white")
        frm_pant.pack(side="left", fill="both", expand=True, padx=(4, 8), pady=2)
        tk.Label(frm_pant, text="Panthère", fg=C_PANT, bg="white",
                 font=("Arial", 8, "bold")).pack(anchor="w")
        _ajouter_bloc_stats(frm_pant, stats_by_prod.get("panthere"))

        # ── Canvas matplotlib ─────────────────────────────────────────────────
        canvas = FigureCanvasTkAgg(fig, master=top)
        canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        canvas.draw()
        top.protocol("WM_DELETE_WINDOW",
                     lambda: (fig.clear(), canvas.get_tk_widget().destroy(), top.destroy()))

    # ── Seuils variabilité spatiale (réutilisés popup + tableau) ─────────────

    @staticmethod
    def _seuil_cv(v):
        if v < 0.10: return ("Très homogène",        "#2E7D32", "#C8E6C9")
        if v < 0.25: return ("Homogène",              "#1B5E20", "#E8F5E9")
        if v < 0.40: return ("Modérément hétérogène", "#F57F17", "#FFF9C4")
        if v < 0.60: return ("Hétérogène",            "#E65100", "#FFE0B2")
        return              ("Très hétérogène",        "#B71C1C", "#FFCDD2")

    @staticmethod
    def _seuil_gini(v):
        if v < 0.10: return ("Très homogène",        "#1B5E20", "#E8F5E9")
        if v < 0.20: return ("Homogène",              "#2E7D32", "#C8E6C9")
        if v < 0.35: return ("Modérément hétérogène", "#F57F17", "#FFF9C4")
        if v < 0.50: return ("Hétérogène",            "#E65100", "#FFE0B2")
        return              ("Très hétérogène",        "#B71C1C", "#FFCDD2")

    @staticmethod
    def _seuil_maxmoy(v):
        if v < 1.30: return ("Très homogène",        "#1B5E20", "#E8F5E9")
        if v < 1.60: return ("Homogène",              "#2E7D32", "#C8E6C9")
        if v < 2.00: return ("Modérément hétérogène", "#F57F17", "#FFF9C4")
        if v < 3.00: return ("Hétérogène",            "#E65100", "#FFE0B2")
        return              ("Très hétérogène",        "#B71C1C", "#FFCDD2")

    def _popup_formules_indices(self, parent=None):
        """Ouvre le popup de description des formules des 3 indices de variabilité."""
        info = tk.Toplevel(parent or self)
        info.title("Indices de variabilité spatiale — Formules")
        info.resizable(False, False)
        info.grab_set()
        _ico = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo_OPALE.ico")
        if os.path.isfile(_ico):
            try: info.iconbitmap(_ico)
            except Exception: pass

        BG = "#F8F9FA"
        info.configure(bg=BG)
        outer = tk.Frame(info, bg=BG, padx=18, pady=12)
        outer.pack(fill="both", expand=True)

        # Seuils communs aux 3 indices (libellé, fg, bg)
        # Les bornes sont spécifiques à chaque indice mais les libellés/couleurs
        # sont identiques → on les définit une fois pour la légende partagée.
        SEUILS_CV      = [("<0.10",         "< 0.10"),
                          ("0.10 – 0.25",   "0.10 – 0.25"),
                          ("0.25 – 0.40",   "0.25 – 0.40"),
                          ("0.40 – 0.60",   "0.40 – 0.60"),
                          (">0.60",         "> 0.60")]
        SEUILS_GINI    = [("<0.10",         "< 0.10"),
                          ("0.10 – 0.20",   "0.10 – 0.20"),
                          ("0.20 – 0.35",   "0.20 – 0.35"),
                          ("0.35 – 0.50",   "0.35 – 0.50"),
                          (">0.50",         "> 0.50")]
        SEUILS_MAXMOY  = [("<1.30",         "< 1.30"),
                          ("1.30 – 1.60",   "1.30 – 1.60"),
                          ("1.60 – 2.00",   "1.60 – 2.00"),
                          ("2.00 – 3.00",   "2.00 – 3.00"),
                          (">3.00",         "> 3.00")]
        GRADATIONS = [
            ("Très homogène",        "#1B5E20", "#E8F5E9"),
            ("Homogène",              "#2E7D32", "#C8E6C9"),
            ("Modérément hétérogène", "#F57F17", "#FFF9C4"),
            ("Hétérogène",            "#E65100", "#FFE0B2"),
            ("Très hétérogène",       "#B71C1C", "#FFCDD2"),
        ]

        def _bloc(titre, formule, desc, seuils):
            blk = tk.Frame(outer, bg=BG)
            blk.pack(fill="x", pady=(0, 10))
            tk.Label(blk, text=titre, bg=BG,
                     font=("TkDefaultFont", 10, "bold"), anchor="w").pack(fill="x")
            tk.Label(blk, text=f"  {formule}", bg=BG,
                     font=("Courier", 9), anchor="w", fg="#1A237E").pack(fill="x")
            tk.Label(blk, text=f"  {desc}", bg=BG,
                     font=("TkDefaultFont", 8), anchor="w", fg="#555555").pack(fill="x", pady=(0, 4))
            for (borne, borne_lbl), (libelle, fg, bg) in zip(seuils, GRADATIONS):
                row = tk.Frame(blk, bg=BG)
                row.pack(fill="x", pady=1)
                tk.Label(row, text=f"  {borne_lbl}", bg=BG,
                         font=("Courier", 9), width=14, anchor="w").pack(side="left")
                tk.Label(row, text=" : ", bg=BG,
                         font=("Courier", 9)).pack(side="left")
                tk.Label(row, text=f"  {libelle}  ", fg=fg, bg=bg,
                         font=("TkDefaultFont", 9, "bold"),
                         padx=6, pady=2, relief="flat").pack(side="left")
            tk.Frame(outer, bg="#CCCCCC", height=1).pack(fill="x", pady=(6, 0))

        _bloc(
            "Coeff. Var.  (Coefficient de Variation)",
            "= σ / μ",
            "σ = écart-type sur pixels BV   |   μ = moyenne sur pixels BV",
            SEUILS_CV,
        )
        _bloc(
            "Gini",
            "= (2·Σ(i·xᵢ) / (n·Σxᵢ)) − (n+1)/n",
            "xᵢ = pixels triés par ordre croissant, i = rang   |   0 = uniforme, 1 = concentration totale",
            SEUILS_GINI,
        )
        _bloc(
            "Max/Moy",
            "= max(x) / μ",
            "Rapport entre la valeur maximale et la moyenne sur les pixels BV",
            SEUILS_MAXMOY,
        )

        tk.Button(outer, text="Fermer", command=info.destroy,
                  padx=14).pack(pady=(6, 0))

    def _indices_ep(self, ep, produit="antilope"):
        """Charge le GRD cumul et calcule CV, Gini, Max/Moy sur les pixels BV.
        Retourne dict {cv, gini, max_moy} ou None si données manquantes.
        Double cache : masque rechargé seulement si chemin change ;
        résultats indices jamais recalculés pour un (key, produit) déjà traité."""
        key = ep.get("_key", ep.get("label", ""))
        cache_key = (key, produit)
        if not hasattr(self, "_indices_cache"):
            self._indices_cache = {}
        if cache_key in self._indices_cache:
            return self._indices_cache[cache_key]

        _, _, pluies_dir, bv_dir = self._get_out_dirs()

        # Cache masque BV (une seule lecture par chemin)
        masque_path = getattr(self, "var_masque_asc", None)
        masque_path = masque_path.get().strip() if masque_path else \
                      self.config_data.get("station", {}).get("masque_asc", "")

        result = visu_logic.indices_ep_calcul(
            ep, produit, pluies_dir, bv_dir, masque_path or None)
        self._indices_cache[cache_key] = result
        return result

    # ── Helpers GRD ──────────────────────────────────────────────────────────

    def _lire_asc_numpy(self, filepath):
        """Wrapper — délègue à visu_logic.lire_asc_numpy."""
        return visu_logic.lire_asc_numpy(filepath)

    def _lire_grd(self, filepath):
        """Wrapper — délègue à visu_logic.lire_grd."""
        return visu_logic.lire_grd(filepath)

    def _lire_asc(self, filepath):
        """Identique à _lire_grd mais pour fichiers .asc avec clé NODATA_VALUE."""
        return visu_logic.lire_grd(filepath)

    def _calculer_cumul_grd(self, grd_dir):
        """Wrapper — délègue à visu_logic.calculer_cumul_grd."""
        return visu_logic.calculer_cumul_grd(grd_dir)

    def _ecrire_grd(self, filepath, array, header):
        """Wrapper — délègue à visu_logic.ecrire_grd."""
        visu_logic.ecrire_grd(filepath, array, header)

    # ── Encart stats Antilope vs Panthère ───────────────────────────────────

    def _draw_antpan_stats_panel(self, ax, p_dates, p_vals,
                                  pant_dates, pant_vals, c_ant, c_pant, seuil=0.0):
        """Dessine l'encart compact de comparaison Ant/Pan en bas-droite."""
        s = self._calc_ep_antpan_stats(p_dates, p_vals, pant_dates, pant_vals, seuil)
        if s is None:
            return
        gmax = self._get_global_antpan_max(seuil)

        C_ANT = c_ant
        C_PAN = c_pant

        def color_for(val):
            return C_PAN if val > 0 else C_ANT

        def fmt_val(val, pct=None):
            v = f"{'+'if val>0 else ''}{val:.1f} mm"
            if pct is not None:
                v += f"  / {'+'if pct>0 else ''}{pct:.0f}%"
            return v

        def fmt_ts(ts):
            return ts.strftime("%d/%m %Hh")

        def bar_frac(val, ref_key):
            ref = gmax.get(ref_key, 1.0)
            return min(abs(val) / ref, 1.0) if ref > 0 else 0.0

        # ── Dimensions de l'encart — collé en bas-droite
        w, h = 0.30, 0.36
        x0   = 1.0 - w - 0.005
        y0   = 0.01

        # Fond blanc semi-transparent
        bg = mpatches.FancyBboxPatch(
            (x0, y0), w, h, boxstyle="round,pad=0.006",
            transform=ax.transAxes, clip_on=False,
            facecolor="white", edgecolor="#BBBBBB",
            linewidth=0.7, alpha=0.90, zorder=9)
        ax.add_patch(bg)

        # ── En-tête
        hdr_h = 0.038
        ax.text(x0 + w / 2, y0 + h - hdr_h / 2,
                "Antilope vs Panthère",
                transform=ax.transAxes, fontsize=6.5, fontweight="bold",
                color="#444444", va="center", ha="center", zorder=12)
        ax.plot([x0 + 0.005, x0 + w - 0.005],
                [y0 + h - hdr_h, y0 + h - hdr_h],
                color="#CCCCCC", linewidth=0.5,
                transform=ax.transAxes, zorder=10)

        # ── Pied (tendance)
        ftr_h  = 0.038
        pct_po  = s["pct_pan_over"]
        n_pts   = s["n_common"]
        pct_cum = s["pct_ecart_cumul"]   # (∑Pan−∑Ant)/∑Ant × 100
        cum_sgn = "+" if pct_cum >= 0 else ""
        if pct_po >= 50:
            tend_txt = (f"Panthère sur-estime {pct_po:.0f} % des pas de temps"
                        f" (nb : {n_pts}) soit {cum_sgn}{pct_cum:.0f} % du cumul global")
            tc = C_PAN
        else:
            tend_txt = (f"Panthère sous-estime {100-pct_po:.0f} % des pas de temps"
                        f" (nb : {n_pts}) soit {cum_sgn}{pct_cum:.0f} % du cumul global")
            tc = C_ANT
        ax.text(x0 + w / 2, y0 + ftr_h / 2,
                tend_txt,
                transform=ax.transAxes, fontsize=6.5, fontstyle="italic",
                color=tc, va="center", ha="center", zorder=12)
        ax.plot([x0 + 0.005, x0 + w - 0.005],
                [y0 + ftr_h, y0 + ftr_h],
                color="#CCCCCC", linewidth=0.5,
                transform=ax.transAxes, zorder=10)

        # ── 5 lignes de données
        # Layout : [label] [barre] [valeur  horodatage]
        LBL_W = 0.082   # colonne label (réduite)
        GAP   = 0.004   # espace entre label et barre
        BAR_X = x0 + LBL_W + GAP
        BAR_W = 0.088   # largeur max barre
        VAL_X = BAR_X + BAR_W + 0.005

        seuil_lbl = f"Forte int. (>{seuil:.0f}mm)"
        rows = [
            ("Écart max 1h",
             fmt_val(s["ecart_max_1h"],      s["pct_ecart_max_1h"]),
             fmt_ts(s["ts_max_1h"]),                                     "ecart_max_1h",     s["ecart_max_1h"]),
            ("Cumul 1h max Ant.",
             fmt_val(s["ecart_at_ant_peak"], s["pct_ecart_at_peak"]),
             fmt_ts(s["ts_ant_peak"]),                                   "ecart_at_ant_peak",s["ecart_at_ant_peak"]),
            ("3h consécutives",
             fmt_val(s["ecart_3h"],          s["pct_ecart_3h"]),
             f"{fmt_ts(s['ts_3h_start'])}–{s['ts_3h_end'].strftime('%Hh')}",
                                                                         "ecart_3h",         s["ecart_3h"]),
            (seuil_lbl,
             fmt_val(s["ecart_forte"], s["pct_ecart_forte"]) if s["ecart_forte"] is not None else None,
             None,                                                       "ecart_forte",      s["ecart_forte"]),
        ]

        data_h  = h - hdr_h - ftr_h
        row_h   = data_h / len(rows)
        bar_th  = row_h * 0.32   # épaisseur barre

        for i, (label, val_txt, ts_txt, ref_key, val_raw) in enumerate(rows):
            # Centre vertical de la ligne (de bas en haut)
            row_cy = y0 + ftr_h + (len(rows) - i - 0.5) * row_h

            if val_txt is None or val_raw is None:
                # Pas de données (ex : aucun pas > seuil)
                ax.text(x0 + 0.006, row_cy, label,
                        transform=ax.transAxes, fontsize=6.5,
                        color="#AAAAAA", va="center", zorder=12)
                ax.text(VAL_X, row_cy, "—",
                        transform=ax.transAxes, fontsize=6.8,
                        color="#AAAAAA", va="center", zorder=12)
                continue

            c = color_for(val_raw)

            # ── Label (colonne gauche)
            ax.text(x0 + 0.006, row_cy,
                    label,
                    transform=ax.transAxes, fontsize=6.5,
                    color="#555555", va="center", zorder=12)

            # ── Barre fond gris
            ax.add_patch(mpatches.Rectangle(
                (BAR_X, row_cy - bar_th / 2), BAR_W, bar_th,
                transform=ax.transAxes, clip_on=False,
                facecolor="#E8E8E8", alpha=0.85, zorder=10))

            # ── Barre colorée
            frac = bar_frac(val_raw, ref_key)
            if frac > 0:
                ax.add_patch(mpatches.Rectangle(
                    (BAR_X, row_cy - bar_th / 2), BAR_W * frac, bar_th,
                    transform=ax.transAxes, clip_on=False,
                    facecolor=c, alpha=0.60, zorder=11))

            # ── Valeur + % (colonne droite)
            ax.text(VAL_X, row_cy,
                    val_txt,
                    transform=ax.transAxes, fontsize=7, fontweight="bold",
                    color=c, va="center", zorder=12)

            # ── Horodatage (aligné après la valeur)
            if ts_txt:
                ts_offset = len(val_txt) * 0.0048 + 0.003
                ax.text(VAL_X + ts_offset, row_cy,
                        ts_txt,
                        transform=ax.transAxes, fontsize=6.2,
                        color="#888888", va="center", zorder=12)

    # ── Onglet Analyse pluies (tableau + frise) ──────────────────────────────

    def _build_tab_pluies(self):
        """Crée la structure de l'onglet Analyse pluies (rempli par _refresh_pluies_tab)."""
        self._pluies_container = self.tab_pluies   # référence pour refresh
        self._refresh_pluies_tab()

    def _refresh_pluies_tab(self):
        """Reconstruit le contenu de l'onglet Analyse pluies à partir de _visu_episodes."""
        frm = self.tab_pluies
        for child in frm.winfo_children():
            child.destroy()

        C_ANT = _C_ANT
        C_PAN = _C_PANT
        C_NEU = "#888888"
        COL_W = [230, 100, 155, 155, 155, 100, 110, 95, 105]

        # ── Lecture données ──────────────────────────────────────────────────
        def _bv_sum(path):
            if not path or not os.path.exists(path):
                return None
            total, found = 0.0, False
            try:
                with open(path, encoding="utf-8") as f:
                    rdr = csv.reader(f, delimiter=";")
                    next(rdr, None)
                    for row in rdr:
                        if len(row) >= 2:
                            try:
                                total += float(row[1].strip())
                                found = True
                            except ValueError:
                                pass
            except Exception:
                return None
            return total if found else None

        def _q_max(path):
            if not path or not os.path.exists(path):
                return None
            best = None
            try:
                with open(path, encoding="utf-8") as f:
                    for row in csv.reader(f, delimiter=";"):
                        if len(row) >= 2:
                            try:
                                v = float(row[1])
                                if best is None or v > best:
                                    best = v
                            except ValueError:
                                pass
            except Exception:
                return None
            return best

        # ── Collecte des données (une seule lecture) ─────────────────────────
        rows_data = []   # (date_lbl, vig_bg, vig_fg, q_txt, ant_txt, sol_txt, pan_txt, pct_txt, c_p, idx_ant, idx_pan)
        chart_data = []  # (dt, pct_ecart_or_None) — None = données manquantes
        for ep in self._visu_episodes:
            date_lbl = ep.get("label", "—")
            vig_lbl  = self._vig_from_file(ep["q_path"]) if ep.get("q_path") else "Vert"
            vig_bg, vig_fg = self._VIG_ITEM_COLORS.get(vig_lbl, ("#EBF5FB", "#1A5276"))
            q_val = _q_max(ep.get("q_path"))
            s_ant = _bv_sum(ep.get("p_path"))
            s_liq = _bv_sum(ep.get("p_liq_path"))
            s_pan = _bv_sum(ep.get("pant_path"))
            q_txt   = f"{q_val:.1f}" if q_val is not None else "—"
            ant_txt = f"{s_ant:.0f}" if s_ant is not None else "—"
            if s_ant is not None and s_liq is not None and s_ant > 0:
                s_sol   = max(0.0, s_ant - s_liq)
                pct_sol = s_sol / s_ant * 100
                sol_txt = f"{s_sol:.0f} mm — {pct_sol:.0f} %"
            else:
                sol_txt = "—"
            pan_txt = f"{s_pan:.0f}" if s_pan is not None else "—"
            if s_ant is not None and s_pan is not None and s_ant > 0:
                pct     = (s_pan - s_ant) / s_ant * 100
                pct_txt = f"{'+'if pct >= 0 else ''}{pct:.0f} %"
                c_p     = C_PAN if s_pan > s_ant else C_ANT
            else:
                pct     = None
                pct_txt = "—"
                c_p     = C_NEU
            idx_ant = self._indices_ep(ep, "antilope")
            idx_pan = self._indices_ep(ep, "panthere")
            rows_data.append((date_lbl, vig_bg, vig_fg, q_txt,
                               ant_txt, sol_txt, pan_txt, pct_txt, c_p, idx_ant, idx_pan))
            chart_data.append((ep.get("_dt"), pct))

        # ── En-tête figé ─────────────────────────────────────────────────────
        HDR_BG = "#E4E8ED"
        hdr_frame = tk.Frame(frm, bg=HDR_BG)
        hdr_frame.pack(fill=tk.X, side=tk.TOP)
        col_defs = [
            ("Date épisode",              "#333333",  False),
            ("Q max (m³/s)",              "#333333",  False),
            ("Cumul Antilope tot. (mm)",  C_ANT,      False),
            ("Cumul Ant. solide\n(eq. mm)", _C_ANT_SOL, False),
            ("Cumul Panthère (mm)",       C_PAN,      False),
            ("Écart (%)",                 "#333333",  False),
            ("Coeff. Var.\n(Ant./Pant.)", "#333333",  True),   # True = afficher ⓘ
            ("Gini\n(Ant./Pant.)",        "#333333",  False),
            ("Max/Moy\n(Ant./Pant.)",     "#333333",  False),
        ]
        for j, (lbl, fg, avec_info) in enumerate(col_defs):
            if avec_info:
                # Cellule composite : label + bouton ⓘ
                cell = tk.Frame(hdr_frame, bg=HDR_BG)
                cell.grid(row=0, column=j, sticky="nsew", padx=1, pady=0)
                tk.Label(cell, text=lbl, bg=HDR_BG, fg=fg,
                         font=("TkDefaultFont", 9, "bold"),
                         anchor="center", padx=4, pady=7
                         ).pack(side="left", expand=True, fill="both")
                tk.Button(cell, text="ⓘ", font=("Arial", 8, "bold"),
                          bg="#1F618D", fg="white", relief="flat",
                          cursor="hand2", padx=3, pady=2,
                          command=lambda: self._popup_formules_indices(frm)
                          ).pack(side="right", padx=(0, 4), pady=3)
            else:
                tk.Label(hdr_frame, text=lbl, bg=HDR_BG, fg=fg,
                         font=("TkDefaultFont", 9, "bold"),
                         width=COL_W[j] // 7, anchor="center",
                         padx=6, pady=7, relief="flat"
                         ).grid(row=0, column=j, sticky="nsew", padx=1, pady=0)
            hdr_frame.columnconfigure(j, weight=1, minsize=COL_W[j])

        # ── Canvas scrollable (tableau) ──────────────────────────────────────
        container = tk.Frame(frm)
        container.pack(fill=tk.BOTH, expand=True)

        canv = tk.Canvas(container, bg="white", highlightthickness=0)
        vsb  = ttk.Scrollbar(container, orient="vertical", command=canv.yview)
        canv.configure(yscrollcommand=vsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        canv.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        frame = tk.Frame(canv, bg="white")
        wid   = canv.create_window((0, 0), window=frame, anchor="nw")
        frame.bind("<Configure>",
                   lambda e: canv.configure(scrollregion=canv.bbox("all")))
        canv.bind("<Configure>",
                  lambda e: canv.itemconfig(wid, width=e.width))
        for j, w in enumerate(COL_W):
            frame.columnconfigure(j, weight=1, minsize=w)

        def _scroll(e):
            canv.yview_scroll(int(-1 * (e.delta / 120)), "units")
        canv.bind("<Enter>", lambda e: canv.bind_all("<MouseWheel>", _scroll))
        canv.bind("<Leave>", lambda e: canv.unbind_all("<MouseWheel>"))

        def _idx_cell(parent, row, col, stats, fn_seuil, key_name, row_bg):
            if stats is None or stats.get(key_name) is None:
                tk.Label(parent, text="—", bg=row_bg, fg=C_NEU,
                         font=("TkDefaultFont", 8), anchor="center", padx=4, pady=5
                         ).grid(row=row, column=col, sticky="nsew", padx=1, pady=0)
            else:
                val = stats[key_name]
                libelle, fg, bg = fn_seuil(val)
                tk.Label(parent, text=f"{val:.2f}", bg=bg, fg=fg,
                         font=("TkDefaultFont", 8, "bold"), anchor="center",
                         padx=4, pady=5
                         ).grid(row=row, column=col, sticky="nsew", padx=1, pady=0)

        for i, (date_lbl, vig_bg, vig_fg,
                q_txt, ant_txt, sol_txt, pan_txt, pct_txt, c_p,
                idx_ant, idx_pan) in enumerate(rows_data):
            row_bg = "#F0F3F4" if i % 2 == 0 else "white"
            tk.Label(frame, text=date_lbl, bg=vig_bg, fg=vig_fg,
                     font=("TkDefaultFont", 8), anchor="center", padx=8, pady=5
                     ).grid(row=i, column=0, sticky="nsew", padx=1, pady=0)
            tk.Label(frame, text=q_txt, bg=vig_bg, fg=vig_fg,
                     font=("TkDefaultFont", 8), anchor="center", padx=8, pady=5
                     ).grid(row=i, column=1, sticky="nsew", padx=1, pady=0)
            for j, (txt, fg) in enumerate(
                    [(ant_txt, C_ANT), (sol_txt, _C_ANT_SOL),
                     (pan_txt, C_PAN), (pct_txt, c_p)], start=2):
                tk.Label(frame, text=txt, bg=row_bg, fg=fg,
                         font=("TkDefaultFont", 8, "bold"), anchor="center", padx=8, pady=5
                         ).grid(row=i, column=j, sticky="nsew", padx=1, pady=0)
            # Colonnes indices : Antilope / Panthère — cliquable → cumuls spatiaux
            ep_ref = self._visu_episodes[i]
            for col_j, fn_s, key_n in [
                (6, App._seuil_cv,     "cv"),
                (7, App._seuil_gini,   "gini"),
                (8, App._seuil_maxmoy, "max_moy"),
            ]:
                ant_v = idx_ant.get(key_n) if idx_ant else None
                pan_v = idx_pan.get(key_n) if idx_pan else None
                if ant_v is None and pan_v is None:
                    lbl = tk.Label(frame, text="—", bg=row_bg, fg=C_NEU,
                                   font=("TkDefaultFont", 8, "underline"), anchor="center",
                                   padx=4, pady=5, cursor="hand2")
                    lbl.grid(row=i, column=col_j, sticky="nsew", padx=1, pady=0)
                else:
                    worst = max(v for v in (ant_v, pan_v) if v is not None)
                    _libelle, fg, bg = fn_s(worst)
                    txt_a = f"{ant_v:.2f}" if ant_v is not None else "—"
                    txt_p = f"{pan_v:.2f}" if pan_v is not None else "—"
                    lbl = tk.Label(frame, text=f"{txt_a} / {txt_p}",
                                   bg=bg, fg=fg,
                                   font=("TkDefaultFont", 8, "bold underline"), anchor="center",
                                   padx=4, pady=5, cursor="hand2")
                    lbl.grid(row=i, column=col_j, sticky="nsew", padx=1, pady=0)
                lbl.bind("<Button-1>",
                         lambda _e, _ep=ep_ref: self._visu_ouvrir_cumuls_spatiaux(_ep))

        # ── Frise chronologique ──────────────────────────────────────────────
        if not HAS_MPL:
            return
        chart_frame = tk.Frame(frm, bg="white", height=220)
        chart_frame.pack(fill=tk.X, side=tk.BOTTOM, padx=4, pady=(2, 4))
        chart_frame.pack_propagate(False)

        if self._pluies_fig is not None:
            self._pluies_fig.clear()
            self._pluies_fig = None
        fig = Figure(figsize=(10, 2.4), dpi=96, facecolor="white")
        self._pluies_fig = fig
        ax  = fig.add_subplot(111)
        # Marge gauche plus large pour loger les labels Antilope/Panthère
        fig.subplots_adjust(left=0.10, right=0.98, top=0.82, bottom=0.28)

        # Filtre épisodes avec date valide, ordre chronologique (ancien→récent)
        valid = [(dt, pct) for dt, pct in chart_data if dt is not None]
        if valid:
            # Trier du plus ancien au plus récent pour l'axe X gauche→droite
            valid_sorted = sorted(valid, key=lambda t: t[0])
            dts  = [d for d, _ in valid_sorted]
            pcts = [p for _, p in valid_sorted]
            n    = len(dts)

            # Positions entières séquentielles → barres identiques quelle que
            # soit la densité temporelle réelle
            xs   = list(range(n))
            BW   = 0.6   # largeur fixe en unités "indice"

            for xi, pct in zip(xs, pcts):
                if pct is None:
                    # Épisode sans données : marque grise sur l'axe
                    ax.vlines(xi, -3, 3, colors=C_NEU, linewidth=3, zorder=3)
                elif pct >= 0:
                    # Panthère > Antilope → barre orange vers le bas
                    ax.bar(xi, -abs(pct), width=BW, color=C_PAN,
                           alpha=0.88, align="center", zorder=2,
                           edgecolor=C_PAN, linewidth=0.5)
                else:
                    # Antilope > Panthère → barre bleue vers le haut
                    ax.bar(xi, abs(pct), width=BW, color=C_ANT,
                           alpha=0.88, align="center", zorder=2,
                           edgecolor=C_ANT, linewidth=0.5)

            # Axe horizontal (ligne 0)
            ax.axhline(0, color="#444444", linewidth=0.8, zorder=4)

            # ── Labels Antilope / Panthère à gauche (coordonnées axes)
            y_max = max((abs(p) for p in pcts if p is not None), default=10) or 10
            ax.text(-0.01, 0.75, "Antilope",
                    transform=ax.transAxes, fontsize=7.5, color=C_ANT,
                    va="center", ha="right", fontweight="bold")
            ax.text(-0.01, 0.25, "Panthère",
                    transform=ax.transAxes, fontsize=7.5, color=C_PAN,
                    va="center", ha="right", fontweight="bold")

            # ── Axe X : étiquettes de dates espacées lisiblement
            # On n'affiche pas toutes les dates si trop nombreuses
            max_labels = 20
            step = max(1, n // max_labels)
            tick_pos   = xs[::step]
            tick_lbls  = [dts[i].strftime("%m/%Y") for i in range(0, n, step)]
            ax.set_xticks(tick_pos)
            ax.set_xticklabels(tick_lbls, rotation=35, ha="right", fontsize=7)
            ax.set_xlim(-0.8, n - 0.2)

            # ── Axe Y : symétrique, label "Écart (%)"
            lim = y_max * 1.15
            ax.set_ylim(-lim, lim)
            ax.set_ylabel("Écart (%)", fontsize=7, color="#555555")
            ax.tick_params(axis="y", labelsize=7)
            ax.set_facecolor("#FAFAFA")
            ax.spines["top"].set_visible(False)
            ax.spines["right"].set_visible(False)

        frise_canv = FigureCanvasTkAgg(fig, master=chart_frame)
        frise_canv.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        frise_canv.draw()

    # ── Onglet Import Plathynes ──────────────────────────────────────────────

    def _build_tab_plathynes(self):
        frm = self._make_scrollable_tab(self.tab_plathynes)

        # ── Section projet Plathynes ─────────────────────────────────────────
        inn, bg = self._make_section(frm, "Projet Plathynes cible (.prj)", "bleu")

        # Ligne unique : Entry + boutons + résumé projet sur la même ligne
        r = self._row(inn, bg)
        self.var_prj_path = tk.StringVar()
        ttk.Entry(r, textvariable=self.var_prj_path, width=44).pack(
            side=tk.LEFT, fill=tk.X, expand=True)
        tk.Button(r, text="Parcourir…",
                  bg="#1A5276", fg="white", activebackground="#154360", activeforeground="white",
                  relief="flat", bd=0, padx=6, pady=2, cursor="hand2",
                  command=self._plath_browse_prj).pack(side=tk.LEFT, padx=(6, 0))
        tk.Button(r, text="↺",
                  bg="#D6EAF8", fg="#1A5276", relief="groove", bd=1, padx=6, pady=2,
                  cursor="hand2",
                  command=self._plath_refresh).pack(side=tk.LEFT, padx=(4, 0))
        self._var_prj_info = tk.StringVar(value="")
        tk.Label(r, textvariable=self._var_prj_info, bg=bg, anchor="w",
                 font=("TkDefaultFont", 8, "italic"), fg="#555555").pack(
                     side=tk.LEFT, padx=(10, 2))

        # 2e ligne : liste des évènements existants (peut être longue)
        r2 = self._row(inn, bg)
        self._var_prj_evts = tk.StringVar(value="")
        tk.Label(r2, textvariable=self._var_prj_evts, bg=bg, anchor="w",
                 wraplength=900, justify=tk.LEFT,
                 font=("TkDefaultFont", 8), fg="#1A5276").pack(
                     anchor=tk.W, padx=2, pady=(0, 1))

        # ── Section dossiers (sources extraites + installation Plathynes) ────
        inn_d, bg_d = self._make_section(frm, "Dossiers", "teal")

        # Ligne 1 : sources extraites par l'outil
        r = self._row(inn_d, bg_d)
        tk.Label(r, text="Sources :", bg=bg_d, font=("TkDefaultFont", 8, "bold"),
                 width=9, anchor="w").pack(side=tk.LEFT)
        self._lbl(r, "Pluies (GRD) :", bg_d, w=13)
        self.var_plath_pluies_dir = tk.StringVar()
        ttk.Entry(r, textvariable=self.var_plath_pluies_dir, width=26).pack(
            side=tk.LEFT, fill=tk.X, expand=True)
        tk.Button(r, text="Parcourir…",
                  bg="#0E6655", fg="white", activebackground="#0A5244", activeforeground="white",
                  relief="flat", bd=0, padx=5, pady=2, cursor="hand2",
                  command=lambda: self._plath_browse_dir(self.var_plath_pluies_dir)
                  ).pack(side=tk.LEFT, padx=(4, 12))
        self._lbl(r, "Débits :", bg_d, w=8)
        self.var_plath_debits_dir = tk.StringVar()
        ttk.Entry(r, textvariable=self.var_plath_debits_dir, width=26).pack(
            side=tk.LEFT, fill=tk.X, expand=True)
        tk.Button(r, text="Parcourir…",
                  bg="#0E6655", fg="white", activebackground="#0A5244", activeforeground="white",
                  relief="flat", bd=0, padx=5, pady=2, cursor="hand2",
                  command=lambda: self._plath_browse_dir(self.var_plath_debits_dir)
                  ).pack(side=tk.LEFT, padx=(4, 4))
        tk.Button(r, text="↺",
                  bg="#D6EAF8", fg="#1A5276", relief="groove", bd=1, padx=6, pady=2,
                  cursor="hand2",
                  command=lambda: (self._refresh_visu_list(), self._plath_refresh())
                  ).pack(side=tk.LEFT)

        # Ligne 1b : bande Antilope pour export Plathynes
        r_ab = self._row(inn_d, bg_d)
        tk.Label(r_ab, text="", bg=bg_d, width=9, anchor="w").pack(side=tk.LEFT)
        self._lbl(r_ab, "Antilope :", bg_d, w=13)
        self.var_plath_ant_bande = tk.IntVar(value=0)
        tk.Radiobutton(r_ab, text="Pluie totale", variable=self.var_plath_ant_bande, value=0,
                       bg=bg_d, activebackground=bg_d,
                       font=("TkDefaultFont", 9)).pack(side=tk.LEFT, padx=(4, 0))
        tk.Radiobutton(r_ab, text="Pluie liquide", variable=self.var_plath_ant_bande, value=1,
                       bg=bg_d, activebackground=bg_d,
                       font=("TkDefaultFont", 9)).pack(side=tk.LEFT, padx=(12, 0))
        tk.Label(r_ab, text="(pluie liquide disponible si extraction avec bande liquide)",
                 bg=bg_d, fg="#777777", font=("TkDefaultFont", 8, "italic")).pack(side=tk.LEFT, padx=(8, 0))
        # Ligne 2 : installation Plathynes
        r2 = self._row(inn_d, bg_d)
        tk.Label(r2, text="Plathynes :", bg=bg_d, font=("TkDefaultFont", 8, "bold"),
                 width=9, anchor="w").pack(side=tk.LEFT)
        self._lbl(r2, "Installation (plathynes.bat) :", bg_d, w=28)
        self.var_plath_install_dir = tk.StringVar(value=r"C:\plathynes_v1.10.2")
        ttk.Entry(r2, textvariable=self.var_plath_install_dir, width=40).pack(
            side=tk.LEFT, fill=tk.X, expand=True)
        tk.Button(r2, text="Parcourir…",
                  bg="#0E6655", fg="white", activebackground="#0A5244", activeforeground="white",
                  relief="flat", bd=0, padx=5, pady=2, cursor="hand2",
                  command=lambda: self._plath_browse_dir(self.var_plath_install_dir)
                  ).pack(side=tk.LEFT, padx=(4, 0))

        # ── Section sélection des crues ──────────────────────────────────────
        inn2, bg2 = self._make_section(frm, "Crues extraites disponibles", "vert",
                                       fill=tk.BOTH, expand=True)

        # ── Bande de filtres Vig. max. ───────────────────────────────────────
        _VIG_LABELS = ["Vert", "ZT Jaune", "Jaune", "ZT Orange", "Orange", "ZT Rouge", "Rouge"]
        self._plath_vig_chk = {v: tk.BooleanVar(value=True) for v in _VIG_LABELS}
        fb = tk.Frame(inn2, bg="#C8E6C9", pady=1,
                      highlightbackground="#81C784", highlightthickness=1)
        fb.pack(fill=tk.X, pady=(0, 2))
        tk.Label(fb, text="Vig. max. :", bg="#C8E6C9",
                 font=("TkDefaultFont", 7, "bold")).pack(side=tk.LEFT, padx=(6, 2))
        for v in _VIG_LABELS:
            tk.Checkbutton(fb, text=v, variable=self._plath_vig_chk[v],
                           bg="#C8E6C9", activebackground="#C8E6C9",
                           font=("TkDefaultFont", 7),
                           command=self._plath_apply_filter).pack(side=tk.LEFT, padx=1)
        tk.Button(fb, text="✕ Reset", bg="#C8E6C9", relief="groove",
                  cursor="hand2", font=("TkDefaultFont", 7),
                  command=lambda: [v.set(True) for v in self._plath_vig_chk.values()]
                  or self._plath_apply_filter()).pack(side=tk.RIGHT, padx=6)

        # En-tête colonnes
        hdr = tk.Frame(inn2, bg=bg2)
        hdr.pack(fill=tk.X, pady=(0, 1))
        tk.Label(hdr, text="✔", bg=bg2, width=3, font=("TkDefaultFont", 8, "bold")).pack(side=tk.LEFT)
        tk.Label(hdr, text="Date début épisode", bg=bg2, width=20,
                 font=("TkDefaultFont", 8, "bold"), anchor="w").pack(side=tk.LEFT)
        tk.Label(hdr, text="Vig. max.", bg=bg2, width=11,
                 font=("TkDefaultFont", 8, "bold"), anchor="w").pack(side=tk.LEFT)
        tk.Label(hdr, text="NOM_EVT proposé", bg=bg2, width=22,
                 font=("TkDefaultFont", 8, "bold"), anchor="w").pack(side=tk.LEFT)
        tk.Label(hdr, text="Données", bg=bg2, width=10,
                 font=("TkDefaultFont", 8, "bold"), anchor="w").pack(side=tk.LEFT)
        tk.Label(hdr, text="Statut", bg=bg2,
                 font=("TkDefaultFont", 8, "bold"), anchor="w").pack(side=tk.LEFT, fill=tk.X, expand=True)

        # Scrollable frame pour la liste des crues
        list_outer = tk.Frame(inn2, bg=bg2, highlightbackground="#A9DFBF",
                              highlightthickness=1)
        list_outer.pack(fill=tk.BOTH, expand=True)
        canvas_list = tk.Canvas(list_outer, bg=bg2, highlightthickness=0)
        vsb_list = ttk.Scrollbar(list_outer, orient=tk.VERTICAL,
                                  command=canvas_list.yview)
        canvas_list.configure(yscrollcommand=vsb_list.set)
        vsb_list.pack(side=tk.RIGHT, fill=tk.Y)
        canvas_list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self._plath_list_inner = tk.Frame(canvas_list, bg=bg2)
        self._plath_list_win = canvas_list.create_window(
            (0, 0), window=self._plath_list_inner, anchor="nw")
        self._plath_list_inner.bind("<Configure>", lambda e: (
            canvas_list.configure(scrollregion=canvas_list.bbox("all")),
            canvas_list.itemconfig(self._plath_list_win, width=canvas_list.winfo_width()),
        ))
        canvas_list.bind("<Configure>", lambda e: canvas_list.itemconfig(
            self._plath_list_win, width=e.width))
        self._plath_canvas = canvas_list

        def _plath_scroll(e):
            canvas_list.yview_scroll(int(-1 * (e.delta / 120)), "units")

        canvas_list.bind("<Enter>", lambda e: canvas_list.bind_all(
            "<MouseWheel>", _plath_scroll))
        canvas_list.bind("<Leave>", lambda e: canvas_list.unbind_all(
            "<MouseWheel>"))
        self._plath_bg2 = bg2

        # Boutons tout sélectionner
        btn_sel_frm = tk.Frame(inn2, bg=bg2)
        btn_sel_frm.pack(fill=tk.X, pady=(4, 0))
        tk.Button(btn_sel_frm, text="Tout sélectionner", bg=bg2, relief="groove",
                  cursor="hand2",
                  command=lambda: [v.set(True) for _, v, _ in self._plath_ep_rows
                                   if self._plath_vig_chk.get(_.get("vig_lbl"), tk.BooleanVar(value=True)).get()]
                  ).pack(side=tk.LEFT)
        tk.Button(btn_sel_frm, text="Tout désélectionner", bg=bg2, relief="groove",
                  cursor="hand2",
                  command=lambda: [v.set(False) for _, v, _ in self._plath_ep_rows]
                  ).pack(side=tk.LEFT, padx=6)

        # ── Section pas de temps événement ──────────────────────────────────
        inn_pdt, bg_pdt = self._make_section(frm, "Pas de temps de l'évènement (.evt)", "ocre")

        _PDT_VALS = ["00:01", "00:05", "00:10", "00:15", "00:30", "01:00"]
        _PDT_LABELS = [
            ("Forçage :",  "var_plath_pdt_forcage"),
            ("Calcul :",   "var_plath_pdt_calcul"),
            ("Sorties :",  "var_plath_pdt_sorties"),
            ("Bilans :",   "var_plath_pdt_bilans"),
        ]
        r_pdt = self._row(inn_pdt, bg_pdt)
        # ℹ à droite en premier (pack RIGHT avant LEFT pour rester visible)
        tk.Button(r_pdt, text="ℹ  Aide Plathynes",
                  bg="#E8D5A3", fg="#7D6608", relief="groove", bd=1,
                  font=("TkDefaultFont", 8), cursor="hand2",
                  command=self._plath_aide_pdt).pack(side=tk.RIGHT, padx=(0, 6))
        for lbl_txt, attr in _PDT_LABELS:
            var = tk.StringVar(value="00:15")
            setattr(self, attr, var)
            tk.Label(r_pdt, text=lbl_txt, bg=bg_pdt,
                     font=("TkDefaultFont", 9)).pack(side=tk.LEFT, padx=(10, 2))
            ttk.Combobox(r_pdt, textvariable=var, values=_PDT_VALS,
                         state="readonly", width=7).pack(side=tk.LEFT)

        # ── Section options et lancement (une seule ligne compacte) ─────────
        inn3, bg3 = self._make_section(frm, "Lancer l'import", "violet")

        r = self._row(inn3, bg3)
        self._btn_plath_import = tk.Button(r, text="▶  Importer dans Plathynes",
                  bg="#4A235A", fg="white", activebackground="#3B1A47", activeforeground="white",
                  relief="flat", bd=0, padx=10, pady=4,
                  font=("TkDefaultFont", 9, "bold"), cursor="hand2",
                  command=self._plath_run_import)
        self._btn_plath_import.pack(side=tk.LEFT, padx=(0, 12))
        self._var_plath_seuils = tk.BooleanVar(value=True)
        tk.Checkbutton(r, text="Importer les seuils de vigilance dans Plathynes",
                       variable=self._var_plath_seuils, bg=bg3,
                       activebackground=bg3,
                       font=("TkDefaultFont", 9)).pack(side=tk.LEFT, padx=(0, 12))
        self._var_plath_ouvrir = tk.BooleanVar(value=True)
        tk.Checkbutton(r, text="Ouvrir Plathynes avec le projet après l'import",
                       variable=self._var_plath_ouvrir, bg=bg3,
                       activebackground=bg3,
                       font=("TkDefaultFont", 9)).pack(side=tk.LEFT)
        self._var_plath_seuils.trace_add("write", self._on_plath_pref_change)
        self._var_plath_ouvrir.trace_add("write", self._on_plath_pref_change)

        # Journal
        inn4, bg4 = self._make_section(frm, "Journal d'import", "gris")
        self._plath_log = scrolledtext.ScrolledText(
            inn4, height=6, state=tk.DISABLED,
            wrap=tk.WORD, font=("Consolas", 9), bg="#FDFEFE")
        self._plath_log.pack(fill=tk.BOTH, expand=True)
        self._plath_log.tag_config("erreur", foreground="#C0392B",
                                    font=("Consolas", 9, "bold"))
        self._plath_log.tag_config("ok", foreground="#1D6A39",
                                   font=("Consolas", 9, "bold"))
        self._plath_log.tag_config("avert", foreground="#B7770D",
                                   font=("Consolas", 9, "bold"))
        tk.Button(inn4, text="Effacer le journal", bg=bg4, relief="groove",
                  cursor="hand2",
                  command=lambda: (self._plath_log.config(state=tk.NORMAL),
                                   self._plath_log.delete("1.0", tk.END),
                                   self._plath_log.config(state=tk.DISABLED))
                  ).pack(anchor=tk.E, pady=(4, 0))

        # Stockage interne
        self._plath_ep_vars   = {}   # ep_key → BooleanVar  (pour _plath_run_import)
        self._plath_ep_data   = {}   # ep_key → dict infos
        self._plath_ep_rows   = []   # [(ep_key, BoolVar, data_dict), ...] complet (avant filtre)

        # ── Bandeau bas ──────────────────────────────────────────────────────
        bottom_row = tk.Frame(frm)
        bottom_row.pack(fill=tk.X, pady=(6, 8), padx=4)

        btn_row = tk.Frame(bottom_row)
        btn_row.pack(side=tk.LEFT)
        tk.Button(btn_row, text="  ✓   Enregistrer la configuration  ",
                  bg="#2E86C1", fg="white", activebackground="#1A5276", activeforeground="white",
                  relief="flat", bd=0, padx=16, pady=8,
                  font=("TkDefaultFont", 9, "bold"), cursor="hand2",
                  command=self._save_config).pack(side=tk.LEFT, padx=(0, 12))
        tk.Button(btn_row, text="  ℹ  Aide",
                  bg="#F0F3F4", fg="#1A5276", activebackground="#D6EAF8",
                  relief="groove", bd=1, padx=12, pady=7,
                  font=("TkDefaultFont", 9), cursor="hand2",
                  command=self._ouvrir_aide).pack(side=tk.LEFT)

        lbl_contact_plath = tk.Label(
            bottom_row,
            text="PIOT Charles-Eddy — SPCMO",
            fg="#1A5276", bg=bottom_row.cget("bg"),
            font=("TkDefaultFont", 8, "underline"),
            cursor="hand2",
        )
        lbl_contact_plath.pack(side=tk.RIGHT, padx=(0, 4))
        lbl_contact_plath.bind("<Button-1>", lambda e: webbrowser.open(
            "mailto:charles-eddy.piot@developpement-durable.gouv.fr"
            "?subject=Info%20%2F%20bugg%20outil%20pr%C3%A9pa%20crues%20Plathynes"
        ))

    # ── Plathynes — logique ──────────────────────────────────────────────────

    def _plath_log_msg(self, msg, tag=None):
        self._plath_log.config(state=tk.NORMAL)
        self._plath_log.insert(tk.END, msg + "\n", tag or "")
        self._plath_log.see(tk.END)
        self._plath_log.config(state=tk.DISABLED)

    def _plath_browse_prj(self):
        path = filedialog.askopenfilename(
            title="Sélectionner le fichier projet Plathynes (.prj)",
            filetypes=[("Fichier projet Plathynes", "*.prj"), ("Tous les fichiers", "*.*")],
        )
        if path:
            self.var_prj_path.set(path)
            self._plath_refresh()

    def _plath_browse_dir(self, var):
        d = filedialog.askdirectory(title="Sélectionner un dossier")
        if d:
            var.set(d)
            self._plath_refresh()

    def _plath_refresh(self):
        """Actualise les infos projet et scanne les dossiers pour lister les crues."""
        prj_path = self.var_prj_path.get().strip()
        prj_info = {}
        if prj_path and os.path.isfile(prj_path):
            prj_info = lire_info_projet(prj_path)
            nb_evts = len(prj_info["evenements"])
            self._var_prj_info.set(
                f"Projet : {prj_info['nom']}  |  Bassin : {prj_info['bassin']}"
                f"  |  Station : {prj_info['station']}"
                f"  ({prj_info['station_x']:.0f} / {prj_info['station_y']:.0f})"
                f"  |  {nb_evts} évènement(s) existant(s)"
            )
            if prj_info["evenements"]:
                self._var_prj_evts.set(
                    "Existants : " + ",   ".join(prj_info["evenements"]))
            else:
                self._var_prj_evts.set("")
        else:
            self._var_prj_info.set("")
            self._var_prj_evts.set("")

        evts_existants = set(prj_info.get("evenements", []))
        # Plages de dates des évènements déjà dans le .prj (pour détection chevauchement)
        plages_existantes = lire_plages_evenements(prj_path, prj_info) if prj_info else []

        # ── Dossiers sources : champs UI > auto (_get_out_dirs) ─────────────
        # Les champs var_plath_pluies_dir / var_plath_debits_dir sont pré-remplis
        # avec les chemins auto si l'utilisateur ne les a pas modifiés.  Quand ils
        # diffèrent (ex. stand-alone avec données sur C:\ et .prj sur D:\), on
        # scanne directement ces dossiers au lieu de réutiliser _visu_episodes.
        debits_dir_auto, hu_dir_auto, pluies_dir_auto, bv_dir_auto = self._get_out_dirs()
        pluies_dir = self.var_plath_pluies_dir.get().strip() or pluies_dir_auto
        debits_dir = self.var_plath_debits_dir.get().strip() or debits_dir_auto
        # HU et BV se dérivent du parent si les dossiers manuels ont été renseignés
        if debits_dir != debits_dir_auto:
            hu_dir = os.path.join(os.path.dirname(debits_dir), "HU")
        else:
            hu_dir = hu_dir_auto
        if pluies_dir != pluies_dir_auto:
            bv_dir = os.path.join(os.path.dirname(pluies_dir),
                                  "Pluies temps moy BV pour graph")
        else:
            bv_dir = bv_dir_auto

        _dirs_auto = (pluies_dir == pluies_dir_auto and debits_dir == debits_dir_auto)
        if _dirs_auto:
            episodes_source = self._visu_episodes
        else:
            episodes_source = visu_logic.build_episode_list(
                debits_dir, hu_dir, pluies_dir, bv_dir)

        _use_liq = getattr(self, "var_plath_ant_bande", None)
        _use_liq = _use_liq is not None and _use_liq.get() == 1
        _GRD_PREFIXES = ("Pluie-Ep_", "AntJ1-Liq-Ep_", "Pant-Ep_") if _use_liq \
                   else ("Pluie-Ep_", "AntJ1-Ep_", "Pant-Ep_")

        # ── Construire la liste complète (_plath_ep_rows) ────────────────────
        self._plath_ep_vars.clear()
        self._plath_ep_data.clear()
        self._plath_ep_rows = []

        for vep in sorted(episodes_source, key=lambda e: e.get("_dt", datetime.min)):
            ep_key = vep.get("_key", "")
            # Chercher le dossier GRD correspondant
            grd_dir = None
            for pfx in _GRD_PREFIXES:
                candidate = os.path.join(pluies_dir, f"{pfx}{ep_key}")
                if os.path.isdir(candidate):
                    grd_dir = candidate
                    break
            d = {
                "q_path":  vep.get("q_path"),
                "grd_dir": grd_dir,
                "hu_path": vep.get("hu_path"),
                "dt":      vep["_dt"],
            }
            dt = d["dt"]

            # Vig. max. depuis le fichier Q (si dispo)
            if d["q_path"] and os.path.isfile(d["q_path"]):
                vig_lbl, _ = self._vig_max_episode({
                    "date_debut": dt, "date_fin": dt, "index": 0,
                })
            else:
                vig_lbl = "—"

            nom_evt = nom_evt_from_date_vig(dt, vig_lbl) if dt != datetime.min else ep_key

            dispo = []
            if d["grd_dir"] and os.path.isdir(d["grd_dir"]):  dispo.append("P")
            if d["q_path"]  and os.path.isfile(d["q_path"]):  dispo.append("Q")
            if d["hu_path"] and os.path.isfile(d["hu_path"]): dispo.append("HU")

            deja_importe = nom_evt in evts_existants

            # Date de fin réelle depuis le Q (pour chevauchement)
            dt_fin = None
            if d["q_path"] and os.path.isfile(d["q_path"]):
                from modules.plathynes_importer import _lire_dates_q
                _, dt_fin = _lire_dates_q(d["q_path"])
            dt_deb_q = dt if dt != datetime.min else None
            chevauche = (
                not deja_importe
                and _dates_se_chevauchent(dt_deb_q, dt_fin, plages_existantes)
            )

            if deja_importe:
                statut, statut_col = "✓ déjà importé", "#1D6A39"
            elif chevauche:
                statut, statut_col = "⚠ chevauchement", "#B7770D"
            else:
                statut, statut_col = "", ""

            var = tk.BooleanVar(value=False)
            self._plath_ep_vars[ep_key] = var
            data = {
                "q_path":      d["q_path"],
                "grd_dir":     d["grd_dir"],
                "hu_path":     d["hu_path"],
                "nom_evt":     nom_evt,
                "ep_key":      ep_key,
                "vig_lbl":     vig_lbl,
                "dispo":       dispo,
                "statut":      statut,
                "statut_col":  statut_col,
                "dt":          dt,
                "deja_importe": deja_importe,
                "chevauche":   chevauche,
            }
            self._plath_ep_data[ep_key] = data
            self._plath_ep_rows.append((ep_key, var, data))

        self._plath_apply_filter()

    def _plath_apply_filter(self):
        """Redessine la liste des crues selon le filtre Vig. max. actif.

        Les épisodes filtrés (masqués) sont automatiquement décochés.
        """
        for w in self._plath_list_inner.winfo_children():
            w.destroy()

        bg2 = self._plath_bg2
        _VC = {"Rouge": "#FAC8C3", "ZT Rouge": "#FDE3DF",
               "Orange": "#FCE0B5", "ZT Orange": "#FEF0D9",
               "Jaune": "#FEFBC8", "ZT Jaune": "#FFFDE7",
               "Vert": "#D5F5E3"}
        vig_on = {v for v, var in self._plath_vig_chk.items() if var.get()}

        rows_shown = 0
        for ep_key, var, data in self._plath_ep_rows:
            vig_lbl = data["vig_lbl"]
            visible = (vig_lbl == "—" or vig_lbl in vig_on)
            if not visible:
                var.set(False)
                continue

            dt = data["dt"]
            date_str = dt.strftime("%d/%m/%Y") if dt != datetime.min else ep_key[:10]

            deja = data.get("deja_importe", False)
            chev = data.get("chevauche", False)
            estompe = deja or chev

            if estompe:
                row_bg = "#EBEBEB"
                _font_std  = ("TkDefaultFont", 9, "overstrike")
                _fg_std    = "#AAAAAA" if deja else "#B7770D"
            else:
                row_bg = bg2
                _font_std  = ("TkDefaultFont", 9)
                _fg_std    = None

            row_frm = tk.Frame(self._plath_list_inner, bg=row_bg)
            row_frm.pack(fill=tk.X, pady=1, padx=2)

            tk.Checkbutton(row_frm, variable=var, bg=row_bg,
                           activebackground=row_bg,
                           state="disabled" if deja else "normal").pack(side=tk.LEFT)
            _lkw = {"fg": _fg_std} if _fg_std else {}
            tk.Label(row_frm, text=date_str, bg=row_bg, width=20, anchor="w",
                     font=_font_std, **_lkw).pack(side=tk.LEFT)
            _vc = "#DDDDDD" if estompe else _VC.get(vig_lbl, bg2)
            tk.Label(row_frm, text=vig_lbl, bg=_vc, width=11, anchor="w",
                     font=_font_std, relief="flat",
                     **_lkw).pack(side=tk.LEFT)
            tk.Label(row_frm, text=data["nom_evt"], bg=row_bg, width=22, anchor="w",
                     font=_font_std, **_lkw).pack(side=tk.LEFT)
            tk.Label(row_frm, text="+".join(data["dispo"]), bg=row_bg, width=10, anchor="w",
                     font=_font_std, **_lkw).pack(side=tk.LEFT)
            _lbl_kw = {"fg": data["statut_col"]} if data["statut_col"] else {}
            tk.Label(row_frm, text=data["statut"], bg=row_bg, anchor="w",
                     font=("TkDefaultFont", 9), **_lbl_kw).pack(side=tk.LEFT, fill=tk.X, expand=True)
            rows_shown += 1

        if rows_shown == 0:
            msg = ("Aucun épisode trouvé — vérifiez les dossiers Pluies et Débits."
                   if not self._plath_ep_rows
                   else "Aucune crue ne correspond au filtre Vig. max. actif.")
            tk.Label(self._plath_list_inner, text=msg,
                     bg=bg2, fg="#888888",
                     font=("TkDefaultFont", 9, "italic")).pack(padx=8, pady=8)

    def _parse_ep_key_date(self, ep_key):
        """Extrait la date début depuis une clé 'DD_MM_YYYY_...'."""
        parts = ep_key.split("_")
        try:
            return datetime(int(parts[2]), int(parts[1]), int(parts[0]))
        except (ValueError, IndexError):
            return None

    def _plath_run_import(self):
        """Importe les crues sélectionnées dans le projet Plathynes."""
        prj_path = self.var_prj_path.get().strip()
        if not prj_path or not os.path.isfile(prj_path):
            messagebox.showerror("Projet manquant",
                                 "Sélectionnez d'abord un fichier projet Plathynes (.prj).")
            return

        selectionnees = [ep_key for ep_key, var in self._plath_ep_vars.items()
                         if var.get()]
        if not selectionnees:
            messagebox.showwarning("Aucune sélection",
                                   "Cochez au moins une crue à importer.")
            return

        projet_root = os.path.dirname(prj_path)
        info = lire_info_projet(prj_path)
        nom_station = info.get("station", "") or \
                      self.config_data.get("station", {}).get("nom_station", "station")
        bassin = info.get("bassin", "") or ""
        x = info.get("station_x", 0.0)
        y = info.get("station_y", 0.0)

        # Confirmation
        msg = (f"{len(selectionnees)} crue(s) à importer dans :\n"
               f"{os.path.basename(prj_path)}\n\n"
               "Cette opération va créer des dossiers et modifier le fichier .prj.\n"
               "Confirmez-vous ?")
        if not messagebox.askyesno("Confirmer l'import", msg):
            return

        self._plath_log_msg("=" * 60)
        self._plath_log_msg(f"Import Plathynes — {len(selectionnees)} crue(s)")
        self._plath_log_msg(f"Projet : {prj_path}")
        self._plath_log_msg("=" * 60)

        self._btn_plath_import.config(state=tk.DISABLED)

        pdt_forcage = self.var_plath_pdt_forcage.get()
        pdt_calcul  = self.var_plath_pdt_calcul.get()
        pdt_sorties = self.var_plath_pdt_sorties.get()
        pdt_bilans  = self.var_plath_pdt_bilans.get()

        def _log_safe(msg, tag=None):
            self.after(0, lambda m=msg, t=tag: self._plath_log_msg(m, t))

        def _worker():
            nb_ok = 0
            nb_err = 0
            for ep_key in selectionnees:
                data = self._plath_ep_data[ep_key]
                nom_evt = data["nom_evt"]
                _log_safe(f"\n→ {nom_evt}")
                try:
                    importer_evenement(
                        nom_evt=nom_evt,
                        ep_key=data["ep_key"],
                        grd_src_dir=data["grd_dir"],
                        q_src=data["q_path"],
                        hu_src=data["hu_path"],
                        projet_root=projet_root,
                        prj_path=prj_path,
                        nom_station=nom_station,
                        x=x, y=y,
                        log_fn=_log_safe,
                        pdt_forcage=pdt_forcage,
                        pdt_calcul=pdt_calcul,
                        pdt_sorties=pdt_sorties,
                        pdt_bilans=pdt_bilans,
                        bassin=bassin,
                    )
                    _log_safe(f"  [OK] {nom_evt} importé avec succès.", "ok")
                    nb_ok += 1
                except Exception as e:
                    _log_safe(f"  [ERREUR] {nom_evt} : {e}", "erreur")
                    nb_err += 1

            def _done():
                self._plath_log_msg(
                    f"\nTerminé : {nb_ok} importé(s), {nb_err} erreur(s).",
                    "ok" if nb_err == 0 else None)
                self._btn_plath_import.config(state=tk.NORMAL)
                self._plath_refresh()
                # Seuils et ouverture APRÈS la fin du worker pour éviter la
                # race condition sur l'écriture du .prj
                if _do_seuils:
                    self._plath_importer_seuils(prj_path)
                if _do_ouvrir:
                    self._plath_ouvrir_avec_projet(prj_path)
            self.after(0, _done)

        # Capturer les cases à cocher AVANT de démarrer le thread
        _do_seuils = self._var_plath_seuils.get()
        _do_ouvrir = self._var_plath_ouvrir.get()
        threading.Thread(target=_worker, daemon=True).start()

    def _on_plath_pref_change(self, *_):
        """Auto-sauvegarde des préférences cases à cocher Import Plathynes."""
        self.config_data.setdefault("plathynes", {}).update({
            "importer_seuils":     self._var_plath_seuils.get(),
            "ouvrir_apres_import": self._var_plath_ouvrir.get(),
        })
        try:
            save_config(self.config_data)
        except Exception:
            pass

    def _plath_importer_seuils(self, prj_path):
        """Écrit les seuils de vigilance dans la ligne 'Station hydro:' du .prj."""
        grandeur = self.config_data.get("extraction", {}).get("grandeur", "Q")
        if grandeur == "H":
            seuils = self.config_data.get("seuils_h", {})
        else:
            seuils = self.config_data.get("seuils_q",
                     self.config_data.get("seuils", {}))

        ordre = ("zt_jaune", "jaune", "zt_orange", "orange", "zt_rouge", "rouge")
        labels = ("ZT Jaune", "Jaune", "ZT Orange", "Orange", "ZT Rouge", "Rouge")
        valeurs = [seuils.get(k, "") for k in ordre]

        manquants = [labels[i] for i, v in enumerate(valeurs) if v == "" or v is None]
        if manquants:
            self._plath_log_msg(
                f"  [AVERT] Seuils non importés : valeurs manquantes dans la configuration "
                f"({', '.join(manquants)}). Renseignez-les dans l'onglet Configuration.", "avert")
            return

        try:
            vals_str = " ".join(str(float(v)) for v in valeurs)
        except (ValueError, TypeError) as e:
            self._plath_log_msg(
                f"  [AVERT] Seuils non importés : valeur non numérique ({e}).", "avert")
            return

        try:
            with open(prj_path, "r", encoding="utf-8") as f:
                lignes = f.readlines()
        except Exception as e:
            self._plath_log_msg(
                f"  [AVERT] Seuils non importés : impossible de lire le .prj ({e}).", "avert")
            return

        modifie = False
        for i, ligne in enumerate(lignes):
            if ligne.startswith("Station hydro:"):
                parties = ligne.rstrip().split()
                # Format : Station hydro: <nom> <code> <x> <y> <alt> [seuils…]
                # → 7 tokens de base ; si >= 13, seuils déjà présents
                if len(parties) < 7:
                    self._plath_log_msg(
                        f"  [AVERT] Seuils non importés : ligne 'Station hydro:' "
                        f"mal formée ({len(parties)} token(s) au lieu de 7 attendus).",
                        "avert")
                    return
                base = parties[:7]
                lignes[i] = " ".join(base) + " " + vals_str + "\n"
                modifie = True
                break

        if not modifie:
            self._plath_log_msg(
                "  [AVERT] Seuils non importés : ligne 'Station hydro:' introuvable dans le .prj.",
                "avert")
            return

        try:
            with open(prj_path, "w", encoding="utf-8") as f:
                f.writelines(lignes)
        except Exception as e:
            self._plath_log_msg(
                f"  [AVERT] Seuils non importés : impossible d'écrire le .prj ({e}).", "avert")
            return

        self._plath_log_msg(
            f"  [OK] Seuils importés — "
            + " | ".join(f"{labels[i]}={valeurs[i]}" for i in range(6)), "ok")

    def _plath_aide_pdt(self):
        """Ouvre l'aide Plathynes sur les formats de fichier .evt."""
        install_dir = self.var_plath_install_dir.get().strip()
        if not install_dir:
            messagebox.showinfo(
                "Dossier Plathynes non renseigné",
                "Pour accéder à l'aide Plathynes, renseignez d'abord le champ\n"
                "« Dossier d'installation de Plathynes » dans la section Dossiers\n"
                "de cet onglet (ex. : C:\\plathynes_v1.10.2).",
            )
            return
        toc = os.path.join(install_dir, "bin", "doc", "help", "TOC_PLATHYNES_new.html")
        if not os.path.isfile(toc):
            messagebox.showwarning(
                "Aide introuvable",
                f"Le fichier d'aide n'a pas été trouvé :\n{toc}\n\n"
                "Vérifiez que le dossier d'installation de Plathynes est correct.",
            )
            return
        webbrowser.open(toc)

    def _aide_dossier_sortie_local(self):
        messagebox.showinfo(
            "Dossier de sortie local — rôle",
            "Ce dossier est le répertoire local où l'outil stocke les données extraites "
            "depuis BDImage (pluies spatialisées, débits, humidité des sols) pour chaque "
            "épisode de crue.\n\n"
            "Il sert de zone de travail locale pour :\n"
            "  • parcourir et visualiser rapidement l'ensemble des épisodes disponibles,\n"
            "  • comparer les chroniques et identifier les crues les plus représentatives,\n"
            "  • sélectionner les évènements pertinents pour le calage hydraulique.\n\n"
            "Une fois les crues sélectionnées, elles sont importées dans le projet "
            "Plathynes via l'onglet « Import Plathynes », qui copie les données dans "
            "l'arborescence attendue par Plathynes (DATA/P, DATA/Q, DATA/HU) et met à "
            "jour le fichier projet (.prj) en conséquence.",
        )

    def _plath_ouvrir_avec_projet(self, prj_path):
        """Lance plathynes.bat depuis le dossier d'installation configuré."""
        import subprocess
        install_dir = self.var_plath_install_dir.get().strip()
        bat_found = os.path.join(install_dir, "plathynes.bat") if install_dir else None
        if not bat_found or not os.path.isfile(bat_found):
            # Fallback : chercher dans les dossiers parents du .prj
            projet_root = os.path.dirname(prj_path)
            plath_root = os.path.dirname(projet_root)
            candidates = [
                os.path.join(plath_root, "plathynes.bat"),
                os.path.join(os.path.dirname(plath_root), "plathynes.bat"),
            ]
            bat_found = next((p for p in candidates if os.path.isfile(p)), None)
        if not bat_found:
            messagebox.showinfo(
                "Plathynes introuvable",
                "plathynes.bat introuvable.\n\n"
                f"Dossier configuré : {install_dir or '(non renseigné)'}\n\n"
                "Vérifiez le champ « Dossier d'installation de Plathynes » dans l'onglet "
                "Import Plathynes.",
            )
            return
        bat_dir = os.path.dirname(bat_found)
        prj_abs = os.path.abspath(prj_path)
        try:
            subprocess.Popen([bat_found, prj_abs], cwd=bat_dir,
                             stderr=subprocess.DEVNULL)
            self._plath_log_msg(f"  → Plathynes lancé avec : {prj_abs}", "ok")
        except Exception as e:
            self._plath_log_msg(f"  [AVERT] Impossible de lancer Plathynes : {e}", "erreur")

    # ── Onglet Analyse ───────────────────────────────────────────────────────

    def _build_tab_analyse(self):
        frm = self._make_scrollable_tab(self.tab_analyse)

        _VIG_LABELS_A         = ["Vert", "ZT Jaune", "Jaune", "ZT Orange", "Orange", "ZT Rouge", "Rouge"]
        self._analyse_vig_chk = {v: tk.BooleanVar(value=True) for v in _VIG_LABELS_A}

        ctrl = tk.Frame(frm, bg="#EEF2F7", pady=6)
        ctrl.pack(fill=tk.X, padx=6, pady=(4, 0))
        ctrl.columnconfigure(1, weight=1)   # colonne centrale extensible

        tk.Label(ctrl, text="Analyse comparative des épisodes",
                 bg="#EEF2F7", font=("TkDefaultFont", 10, "bold")).grid(
                 row=0, column=0, padx=(8, 0), sticky=tk.W)

        # Cases à cocher Vig. max. — centrées dans la colonne du milieu
        vig_frame = tk.Frame(ctrl, bg="#EEF2F7")
        vig_frame.grid(row=0, column=1)
        tk.Label(vig_frame, text="Vig. max. :", bg="#EEF2F7",
                 font=("TkDefaultFont", 8, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        for v in _VIG_LABELS_A:
            tk.Checkbutton(vig_frame, text=v, variable=self._analyse_vig_chk[v],
                           bg="#EEF2F7", activebackground="#EEF2F7",
                           font=("TkDefaultFont", 8),
                           command=self._refresh_analyse).pack(side=tk.LEFT, padx=3)

        tk.Button(ctrl, text="↻  Calculer / Rafraîchir",
                  bg="#1A5276", fg="white",
                  activebackground="#154360", relief="flat", bd=0,
                  padx=10, pady=5, cursor="hand2",
                  command=self._refresh_analyse).grid(row=0, column=2, padx=8)

        if HAS_MPL:
            self._analyse_fig = Figure(figsize=(9, 6), dpi=96)
            self._analyse_fig.patch.set_facecolor("#F8F9FA")
            self._analyse_ax = self._analyse_fig.add_subplot(111)
            self._analyse_ax.set_facecolor("#F8F9FA")
            self._analyse_ax.text(0.5, 0.5,
                "Cliquez sur « Calculer / Rafraîchir » pour analyser les épisodes",
                ha="center", va="center",
                transform=self._analyse_ax.transAxes,
                fontsize=11, color="#888888")
            self._analyse_canvas = FigureCanvasTkAgg(self._analyse_fig, master=frm)
            self._analyse_canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True,
                                                       padx=6, pady=6)
            self._analyse_canvas.draw()

            # Note de lecture
            note = ("Axe X : HU de début (%)   |   Axe Y : Q max (m³/s)   |   "
                    "Taille bulle : cumul pluie (mm)   |   Couleur : intensité max pluie (mm/h)")
            tk.Label(frm, text=note, bg="#EEF2F7", fg="#555555",
                     font=("TkDefaultFont", 8, "italic"),
                     anchor="w").pack(fill=tk.X, padx=10, pady=(0, 4))
        else:
            tk.Label(frm, text="matplotlib requis",
                     bg="white", font=("TkDefaultFont", 12), fg="#888888").pack(expand=True)

    def _refresh_analyse(self):
        if not HAS_MPL:
            return
        grandeur = self.config_data.get("extraction", {}).get("grandeur", "Q")
        debits_dir, hu_dir, pluies_dir, bv_dir = self._get_out_dirs(grandeur)
        sous_dossier = "Hauteurs" if grandeur == "H" else "Debits"

        # Diagnostic précoce pour message d'erreur explicite
        raison_vide = None
        _sibling = os.path.join(os.path.dirname(debits_dir),
                                "Debits" if grandeur == "H" else "Hauteurs")
        if not os.path.isdir(debits_dir) and not os.path.isdir(_sibling):
            raison_vide = (
                f"Aucun dossier « {sous_dossier} » trouvé.\n\n"
                "Cochez « Débits / Hauteurs » lors de l'extraction\n"
                "pour alimenter cet onglet."
            )
        elif os.path.isdir(debits_dir):
            prefix = f"{grandeur}-Ep_"
            q_files = [f for f in os.listdir(debits_dir)
                       if f.startswith(prefix) and f.endswith(".txt")]
            if not q_files:
                raison_vide = (
                    f"Aucun fichier {grandeur}-Ep_*.txt dans le dossier de sortie.\n\n"
                    "Cochez « Débits / Hauteurs » lors de l'extraction\n"
                    "pour alimenter cet onglet."
                )

        episodes = self._collect_analyse_data(debits_dir, hu_dir, bv_dir)
        vig_on = {v for v, bv in self._analyse_vig_chk.items() if bv.get()}
        if len(vig_on) < len(self._analyse_vig_chk):
            episodes = [ep for ep in episodes
                        if ep.get("vig") in vig_on]
        self._plot_analyse(episodes, raison_vide=raison_vide)

    def _collect_analyse_data(self, debits_dir, hu_dir, bv_dir):
        """Lit les CSV de chaque épisode et retourne la liste des métriques."""
        episodes = []
        # Scanner debits_dir ET le dossier frère (Debits↔Hauteurs) pour rétro-compat
        dirs_to_scan = [debits_dir]
        _sibling = os.path.join(os.path.dirname(debits_dir),
                                "Debits" if os.path.basename(debits_dir) == "Hauteurs" else "Hauteurs")
        if _sibling != debits_dir and os.path.isdir(_sibling):
            dirs_to_scan.append(_sibling)

        seen = set()
        for scan_dir in dirs_to_scan:
            if not os.path.isdir(scan_dir):
                continue
            for fname in sorted(os.listdir(scan_dir)):
                # Accepte Q-Ep_*.txt et H-Ep_*.txt
                if not (fname.endswith(".txt") and
                        (fname.startswith("Q-Ep_") or fname.startswith("H-Ep_"))):
                    continue
                if fname in seen:
                    continue
                seen.add(fname)
                prefix  = "Q-Ep_" if fname.startswith("Q-Ep_") else "H-Ep_"
                base    = fname[len(prefix):-4]
                parts   = base.split("_")
                label   = base
                if len(parts) >= 3:
                    try:
                        if len(parts[0]) == 4:  # format AAAA_MM_JJ
                            dt = datetime.strptime(f"{parts[0]}/{parts[1]}/{parts[2]}", "%Y/%m/%d")
                        else:                    # format DD_MM_AAAA (ancien)
                            dt = datetime.strptime(f"{parts[0]}/{parts[1]}/{parts[2]}", "%d/%m/%Y")
                        label = dt.strftime("%d/%m/%Y")
                    except ValueError:
                        pass

                q_path  = os.path.join(scan_dir, fname)
                hu_path = os.path.join(hu_dir, fname.replace(prefix, "HU-Ep_").replace(".txt", ".csv"))
                p_path  = os.path.join(bv_dir, fname.replace(prefix, "AntJ1_BV-Ep_").replace(".txt", ".csv"))

                def read_col(path, col=1, has_header=True):
                    vals = []
                    try:
                        with open(path, encoding="utf-8") as f:
                            r = csv.reader(f, delimiter=";")
                            if has_header:
                                next(r, None)
                            for row in r:
                                if len(row) > col:
                                    try:
                                        vals.append(float(row[col].strip()))
                                    except ValueError:
                                        pass
                    except Exception:
                        pass
                    return vals

                q_vals  = read_col(q_path,  col=1, has_header=False)
                hu_vals = read_col(hu_path, col=1, has_header=True)
                p_vals  = read_col(p_path,  col=1, has_header=True)

                if not q_vals:
                    continue

                q_max     = max(q_vals)
                hu_debut  = hu_vals[0]  if hu_vals  else None
                p_cumul   = sum(p_vals) if p_vals   else None
                p_max_int = max(p_vals) if p_vals   else None

                episodes.append({
                    "label":    label,
                    "q_max":    q_max,
                    "hu_debut": hu_debut,
                    "p_cumul":  p_cumul,
                    "p_int":    p_max_int,
                    "vig":      self._vig_label_from_val(q_max),
                })
        return episodes

    def _plot_analyse(self, episodes, raison_vide=None):
        # Effacer toute la figure (colorbars comprises) et recréer le subplot
        self._analyse_fig.clear()
        ax = self._analyse_fig.add_subplot(111)
        self._analyse_ax = ax
        ax.set_facecolor("#F8F9FA")

        if not episodes:
            msg = raison_vide or "Aucun épisode trouvé dans le dossier de sortie."
            ax.text(0.5, 0.5, msg,
                    ha="center", va="center", transform=ax.transAxes,
                    fontsize=11, color="#888888", multialignment="center")
            self._analyse_fig.tight_layout()
            self._analyse_canvas.draw()
            return

        # Séparer les épisodes complets (4 métriques) des partiels
        complets = [e for e in episodes
                    if e["hu_debut"] is not None and e["p_cumul"] is not None]
        partiels = [e for e in episodes if e not in complets]

        # Valeurs pour couleur et taille
        p_int_vals  = [e["p_int"]  or 0   for e in complets]
        p_cum_vals  = [e["p_cumul"] or 0  for e in complets]
        q_max_vals  = [e["q_max"]         for e in complets]
        hu_vals     = [e["hu_debut"]      for e in complets]

        # Taille de bulle : 100–1200 en surface (sqrt échelle)
        if p_cum_vals and max(p_cum_vals) > 0:
            max_cum = max(p_cum_vals)
            sizes = [100 + 1100 * (v / max_cum) for v in p_cum_vals]
        else:
            sizes = [300] * len(complets)

        # Couleur : intensité max pluie
        try:
            import matplotlib as mpl
            cmap  = mpl.colormaps["YlOrRd"]
            vmax  = max(p_int_vals) if p_int_vals and max(p_int_vals) > 0 else 1
            norm  = mcolors.Normalize(vmin=0, vmax=vmax)
            colors = [cmap(norm(v)) for v in p_int_vals]
        except Exception:
            colors = ["#1F618D"] * len(complets)
            norm = None

        sc = ax.scatter(hu_vals, q_max_vals, s=sizes, c=colors,
                        alpha=0.75, edgecolors="#333333", linewidths=0.6, zorder=3)

        # Étiquettes : date + Vig. max. — placement greedy anti-superposition

        # 8 directions candidates (offset en points matplotlib)
        # Ordre de préférence : NE, NO, SE, SO, E, O, N, S
        _DIRS = [(6, 6), (-50, 6), (6, -24), (-50, -24),
                 (10, -8), (-54, -8), (-18, 10), (-18, -26)]
        FONT_SZ = 6.5
        # Taille estimée d'une boîte d'étiquette (pts display) : 2 lignes ~10 car
        _BW, _BH = 52, 22

        placed_boxes = []  # (x0, y0, x1, y1) en coords display

        # S'assurer que les limites de l'axe sont posées avant les transforms
        if hu_vals and q_max_vals:
            x_pad = (max(hu_vals) - min(hu_vals)) * 0.05 or 1
            y_pad = (max(q_max_vals) - min(q_max_vals)) * 0.05 or 1
            ax.set_xlim(min(hu_vals) - x_pad, max(hu_vals) + x_pad)
            ax.set_ylim(min(q_max_vals) - y_pad, max(q_max_vals) + y_pad)

        def _overlap(b1, b2):
            ix = max(0, min(b1[2], b2[2]) - max(b1[0], b2[0]))
            iy = max(0, min(b1[3], b2[3]) - max(b1[1], b2[1]))
            return ix * iy

        for e, x, y in zip(complets, hu_vals, q_max_vals):
            lbl_txt = f"{e['label']}\n{e.get('vig', '< Jaune')}"
            try:
                dp = ax.transData.transform((x, y))
            except Exception:
                dp = (0, 0)
            best_dir, best_score = _DIRS[0], float("inf")
            for dx, dy in _DIRS:
                bx0, by0 = dp[0] + dx, dp[1] + dy
                cand = (bx0, by0, bx0 + _BW, by0 + _BH)
                score = sum(_overlap(cand, pb) for pb in placed_boxes)
                if score < best_score:
                    best_score, best_dir = score, (dx, dy)
            ox, oy = best_dir
            dp2 = (dp[0] + ox, dp[1] + oy)
            placed_boxes.append((dp2[0], dp2[1], dp2[0] + _BW, dp2[1] + _BH))
            ax.annotate(lbl_txt, (x, y),
                        textcoords="offset points", xytext=(ox, oy),
                        fontsize=FONT_SZ, color="#222222", linespacing=1.35,
                        bbox=dict(boxstyle="round,pad=0.18", fc="white",
                                  ec="#CCCCCC", alpha=0.80, lw=0.5))

        # Lignes de médiane (quadrants)
        if len(complets) >= 2:
            med_hu = sorted(hu_vals)[len(hu_vals) // 2]
            med_q  = sorted(q_max_vals)[len(q_max_vals) // 2]
            ax.axvline(med_hu, color="#AAAAAA", linewidth=0.8, linestyle="--", zorder=1)
            ax.axhline(med_q,  color="#AAAAAA", linewidth=0.8, linestyle="--", zorder=1)
            # Labels quadrants
            xlim = ax.get_xlim(); ylim = ax.get_ylim()
            kw = dict(fontsize=7.5, color="#999999", style="italic", zorder=2)
            ax.text(xlim[0] + 1, ylim[1] * 0.97, "Sol sec / Q fort",  va="top", **kw)
            ax.text(med_hu  + 1, ylim[1] * 0.97, "Sol humide / Q fort", va="top", **kw)
            ax.text(xlim[0] + 1, ylim[0] + (ylim[1]-ylim[0])*0.03, "Sol sec / Q faible",  **kw)
            ax.text(med_hu  + 1, ylim[0] + (ylim[1]-ylim[0])*0.03, "Sol humide / Q faible", **kw)

        # Épisodes partiels (sans pluie ou sans HU)
        for e in partiels:
            ax.scatter([], [], s=100, c="#CCCCCC", label=f"{e['label']} (données partielles)")

        # Colorbar intensité (réduite, ancrée en haut pour laisser place à la légende taille)
        cb = None
        if norm is not None and p_int_vals and max(p_int_vals) > 0:
            try:
                import matplotlib as mpl
                sm = mpl.cm.ScalarMappable(cmap=mpl.colormaps["YlOrRd"], norm=norm)
                sm.set_array([])
                cb = self._analyse_fig.colorbar(sm, ax=ax, shrink=0.42, pad=0.02,
                                                anchor=(0.5, 1.0))
                cb.set_label("Intensité max pluie (mm/h)", fontsize=8)
            except Exception:
                pass

        # Préparer les handles de taille avant tight_layout
        _bubble_legend_args = None
        if p_cum_vals and max(p_cum_vals) > 0:
            max_cum = max(p_cum_vals)
            ref_vals = [max_cum * f for f in (0.25, 0.50, 1.0)]
            _bh = [
                ax.scatter([], [], s=100 + 1100 * (v / max_cum),
                           c="#AAAAAA", alpha=0.75,
                           edgecolors="#333333", linewidths=0.6)
                for v in ref_vals
            ]
            _bl = [f"{v:.0f} mm" for v in ref_vals]
            _bubble_legend_args = (_bh, _bl)

        ax.set_xlabel("HU de début (%)", fontsize=9)
        ax.set_ylabel("Q max (m³/s)",    fontsize=9)
        ax.set_title(f"Caractérisation des épisodes ({len(episodes)} épisodes)",
                     fontsize=10, pad=8)
        ax.grid(True, alpha=0.2, linestyle="--")

        self._analyse_fig.tight_layout()

        # 1er draw — stabilise toutes les positions (colorbar comprise)
        self._analyse_canvas.draw()

        # Légende taille des bulles — positionnée en pixels réels après 1er draw
        if _bubble_legend_args is not None:
            _bh, _bl = _bubble_legend_args
            try:
                fig_w_px = self._analyse_fig.get_figwidth()  * self._analyse_fig.dpi
                fig_h_px = self._analyse_fig.get_figheight() * self._analyse_fig.dpi
                cb_bb = cb.ax.get_window_extent()            # bbox colorbar en px
                lx = cb_bb.x0 / fig_w_px - 0.01             # légèrement décalé pour que la note tienne
                cy = cb_bb.y0 / fig_h_px - 0.06             # sous le bas de la colorbar
            except Exception:
                lx, cy = 0.88, 0.38

            self._analyse_fig.legend(
                _bh, _bl, title="Cumul pluie *",
                bbox_to_anchor=(lx, cy), loc="upper left",
                fontsize=7, title_fontsize=7.5,
                framealpha=0.90, edgecolor="#CCCCCC",
                borderaxespad=0)

            # 2e draw — stabilise la légende pour lire son bas réel
            self._analyse_canvas.draw()

            # Note sous la légende, calée sur son bas réel
            try:
                leg = self._analyse_fig.legends[-1]
                leg_bottom_fig = leg.get_window_extent().y0 / fig_h_px
                self._analyse_fig.text(
                    lx - 0.06, leg_bottom_fig - 0.025,
                    "* 25 %, 50 % et 100 % du cumul max des épisodes\n"
                    "  (Antilope — cumul total sur l'ensemble de la BBox)",
                    ha="left", va="top", fontsize=6, color="#777777",
                    linespacing=1.4)
            except Exception:
                pass

        self._analyse_canvas.draw()

    # -----------------------------------------------------------------------
    # Actions — Episodes
    # -----------------------------------------------------------------------

    def _calc_duree_manuelle(self, *_):
        try:
            deb = datetime.strptime(self.var_ep_debut.get().strip(), "%d/%m/%Y %H:%M")
            fin = datetime.strptime(self.var_ep_fin.get().strip(), "%d/%m/%Y %H:%M")
            delta = fin - deb
            if delta.total_seconds() <= 0:
                self.var_ep_duree.set("! fin < début")
                return
            h = int(delta.total_seconds()) // 3600
            m = (int(delta.total_seconds()) % 3600) // 60
            self.var_ep_duree.set(f"{h}h{m:02d}")
        except ValueError:
            self.var_ep_duree.set("—")

    def _ajouter_episode_manuel(self):
        fmt = "%d/%m/%Y %H:%M"
        try:
            deb = datetime.strptime(self.var_ep_debut.get().strip(), fmt)
            fin = datetime.strptime(self.var_ep_fin.get().strip(), fmt)
        except ValueError:
            messagebox.showwarning("Format invalide",
                                   "Utilisez le format JJ/MM/AAAA HH:MM\nExemple : 15/04/2007 19:29")
            return
        if fin <= deb:
            messagebox.showwarning("Dates invalides",
                                   "La date de fin doit être postérieure à la date de début.")
            return
        next_idx = max((ep["index"] for ep in self.episodes), default=0) + 1
        label = f"{deb.strftime('%d/%m/%Y %H:%M')} - {fin.strftime('%d/%m/%Y %H:%M')}"
        self.episodes.append({"index": next_idx, "date_debut": deb, "date_fin": fin, "label": label})
        self._refresh_episodes_table()
        self.var_ep_debut.set("")
        self.var_ep_fin.set("")
        self.var_ep_duree.set("—")

    def _supprimer_episodes_sel(self):
        iids = self.tree.selection()
        if not iids:
            return
        idx_sel = {int(i) for i in iids}
        self.episodes = [ep for ep in self.episodes if ep["index"] not in idx_sel]
        self._refresh_episodes_table()

    def _load_csv(self):
        path = filedialog.askopenfilename(
            title="Charger le fichier CSV épisodes",
            filetypes=[("Fichiers CSV", "*.csv"), ("Tous les fichiers", "*.*")])
        if not path:
            return
        try:
            self.episodes = load_episodes(path)
        except Exception as e:
            messagebox.showerror("Erreur CSV", str(e))
            return
        self.lbl_csv.config(text=os.path.basename(path), fg="black", font=("TkDefaultFont", 9))
        self._refresh_episodes_table()

    # ── Ordre de vigilance pour le tri (du plus faible au plus élevé) ───────
    _VIG_ORDER = {
        "—":         -1,
        "Vert":       0,
        "ZT Jaune":   1,
        "Jaune":       2,
        "ZT Orange":   3,
        "Orange":      4,
        "ZT Rouge":    5,
        "Rouge":       6,
    }

    def _episodes_view(self):
        """Retourne (ep, vig_lbl, vig_tag) après filtres et tri."""
        s_deb   = self._filter_debut.get().strip().lower()
        s_fin   = self._filter_fin.get().strip().lower()
        vig_on  = {v for v, bv in self._vig_chk.items() if bv.get()}
        all_on  = len(vig_on) == len(self._vig_chk)

        rows = [(ep, *self._vig_max_episode(ep)) for ep in self.episodes]

        if s_deb:
            rows = [r for r in rows
                    if s_deb in r[0]["date_debut"].strftime("%d/%m/%Y %H:%M")]
        if s_fin:
            rows = [r for r in rows
                    if s_fin in r[0]["date_fin"].strftime("%d/%m/%Y %H:%M")]
        if not all_on:
            rows = [r for r in rows if r[1] in vig_on]

        col, rev = self._sort_col, self._sort_rev
        if col == "Date début":
            rows.sort(key=lambda r: r[0]["date_debut"], reverse=rev)
        elif col == "Date fin":
            rows.sort(key=lambda r: r[0]["date_fin"], reverse=rev)
        elif col == "Durée":
            rows.sort(key=lambda r: r[0]["date_fin"] - r[0]["date_debut"], reverse=rev)
        elif col == "Vig. max.":
            rows.sort(key=lambda r: self._VIG_ORDER.get(r[1], -1), reverse=rev)
        elif col == "#":
            rows.sort(key=lambda r: r[0]["index"], reverse=rev)
        return rows

    def _sort_by(self, col):
        if self._sort_col == col:
            self._sort_rev = not self._sort_rev
        else:
            self._sort_col = col
            self._sort_rev = False
        for c in ("#", "Date début", "Date fin", "Durée", "Vig. max."):
            arrow = (" ▼" if self._sort_rev else " ▲") if c == col else ""
            self.tree.heading(c, text=c + arrow, command=lambda col=c: self._sort_by(col))
        self._refresh_episodes_table()

    def _reset_filtres(self):
        self._filter_debut.set("")
        self._filter_fin.set("")
        for bv in self._vig_chk.values():
            bv.set(True)
        self._sort_col = None
        self._sort_rev = False
        for c in ("#", "Date début", "Date fin", "Durée", "Vig. max."):
            self.tree.heading(c, text=c, command=lambda col=c: self._sort_by(col))
        self._refresh_episodes_table()

    def _refresh_episodes_table(self):
        for row in self.tree.get_children():
            self.tree.delete(row)
        rows = self._episodes_view()
        for ep, vig_lbl, vig_tag in rows:
            deb, fin = ep["date_debut"], ep["date_fin"]
            d = fin - deb
            h = d.seconds // 3600 + d.days * 24
            m = (d.seconds % 3600) // 60
            item_kw = {"tags": (vig_tag,)} if vig_tag else {}
            self.tree.insert("", tk.END, iid=str(ep["index"]),
                             values=(ep["index"],
                                     deb.strftime("%d/%m/%Y %H:%M"),
                                     fin.strftime("%d/%m/%Y %H:%M"),
                                     f"{h}h{m:02d}",
                                     vig_lbl),
                             **item_kw)
        self.tree.selection_set(self.tree.get_children())
        total = len(self.episodes)
        shown = len(rows)
        if shown < total:
            self.lbl_count.config(
                text=f"{shown} épisode(s) affiché(s) sur {total} — filtre actif")
        else:
            self.lbl_count.config(text=f"{total} épisode(s) chargé(s)")

    def _vig_max_episode(self, ep):
        """Retourne (label, tag) de la vigilance max atteinte pour un épisode.

        Lit le fichier Q CSV de l'épisode, cherche le Q max, compare aux seuils.
        """
        grandeur = self.config_data.get("extraction", {}).get("grandeur", "Q")
        if grandeur == "H":
            seuils = self.config_data.get("seuils_h", {})
        else:
            seuils = self.config_data.get("seuils_q",
                     self.config_data.get("seuils", {}))
        nom_station = self.config_data.get("station", {}).get("nom_station", "") or \
                      self.config_data.get("station", {}).get("code_site", "")
        debits_dir, _, _, _ = self._get_out_dirs(grandeur)
        date_tag = ep["date_debut"].strftime("%Y_%m_%d")
        q_file = os.path.join(debits_dir, f"{grandeur}-Ep_{date_tag}_{nom_station}.txt")

        if not os.path.isfile(q_file):
            return "—", ""

        try:
            q_vals = []
            with open(q_file, encoding="utf-8") as fh:
                for row in csv.reader(fh, delimiter=";"):
                    if row and len(row) >= 2:
                        try:
                            q_vals.append(float(row[1]))
                        except ValueError:
                            pass
            if not q_vals:
                return "—", ""
            q_max = max(q_vals)
        except Exception:
            return "—", ""

        def _s(key):
            try:
                return float(seuils[key]) if key in seuils else None
            except (ValueError, TypeError):
                return None

        checks = [
            ("rouge",     "Rouge",     "vig_rouge"),
            ("zt_rouge",  "ZT Rouge",  "vig_zt_rouge"),
            ("orange",    "Orange",    "vig_orange"),
            ("zt_orange", "ZT Orange", "vig_zt_orange"),
            ("jaune",     "Jaune",     "vig_jaune"),
            ("zt_jaune",  "ZT Jaune",  "vig_zt_jaune"),
        ]
        for key, lbl, tag in checks:
            v = _s(key)
            if v is not None and q_max >= v:
                return lbl, tag
        return "Vert", "vig_vert"

    def _vig_label_from_val(self, val):
        """Retourne le label de vigilance à partir d'une valeur brute (Q ou H)."""
        grandeur = self.config_data.get("extraction", {}).get("grandeur", "Q")
        if grandeur == "H":
            seuils = self.config_data.get("seuils_h", {})
        else:
            seuils = self.config_data.get("seuils_q",
                     self.config_data.get("seuils", {}))

        def _s(key):
            try:
                return float(seuils[key]) if key in seuils else None
            except (ValueError, TypeError):
                return None

        for key, lbl in [("rouge",    "Rouge"),    ("zt_rouge",  "ZT Rouge"),
                         ("orange",   "Orange"),   ("zt_orange", "ZT Orange"),
                         ("jaune",    "Jaune"),    ("zt_jaune",  "ZT Jaune")]:
            v = _s(key)
            if v is not None and val >= v:
                return lbl
        return "Vert"

    def _select_all(self):
        self.tree.selection_set(self.tree.get_children())

    def _deselect_all(self):
        self.tree.selection_set([])

    # -----------------------------------------------------------------------
    # Bbox BNBV
    # -----------------------------------------------------------------------

    def _load_bbox_table(self):
        path = os.path.join(os.path.dirname(__file__), "config", "bbox_bnbv.json")
        try:
            import json
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _on_bnbv_change(self, *_):
        code  = self.var_code_bnbv.get().strip()
        table = self._load_bbox_table()
        if code in table:
            self.var_ul.set(table[code]["ul"])
            self.var_lr.set(table[code]["lr"])

    # -----------------------------------------------------------------------
    # Configuration
    # -----------------------------------------------------------------------

    _WSDL_V1  = "http://services.schapi.e2.rie.gouv.fr/phycop/bdtr.wsdl"
    _WSDL_V21 = "http://services.schapi.e2.rie.gouv.fr/phycop/bdtrv21.wsdl"

    def _load_config(self):
        try:
            self.config_data = load_config()
            # Migration automatique : bdtr.wsdl (v1.1 obsolète) → bdtrv21.wsdl
            phyc_url = self.config_data.get("phyc", {}).get("url", "")
            if phyc_url == self._WSDL_V1:
                self.config_data["phyc"]["url"] = self._WSDL_V21
                try:
                    from modules.config_manager import save_config
                    save_config(self.config_data)
                except Exception:
                    pass
        except Exception:
            self.config_data = {
                "phyc":    {"url": "http://services.schapi.e2.rie.gouv.fr/phycop/bdtrv21.wsdl",
                             "idcontact": "", "motdepasse": ""},
                "bdimage": {"url": "http://services.schapi.e2.rie.gouv.fr/bdimage/2016/wsbdi",
                             "timeout_async": 300, "epsg": 2154, "resol": 1000, "nodata": -1},
                "station": {"code_station": "", "code_site": "", "code_bnbv": "", "nom_station": "", "ul": "", "lr": ""},
                "output_dir": "./sorties",
            }
        self._refresh_config_ui()
        self._refresh_extraction_ui()
        self._refresh_plathynes_ui()
        if not hasattr(self, "_tab_suggestions"):
            self._creer_onglet_suggestions()
        merge_log = get_merge_log()
        if merge_log:
            import tkinter.messagebox as mb
            mb.showinfo(
                "Configuration mise à jour",
                "Des clés absentes ont été ajoutées à votre config.json"
                " depuis le modèle (config.exemple.json) :\n\n"
                + "\n".join(merge_log)
                + "\n\nLes valeurs par défaut ont été insérées."
                " Vérifiez et corrigez-les si nécessaire dans l'onglet Configuration.",
            )

    def _creer_onglet_suggestions(self):
        try:
            from suggestions_brique import OngletSuggestions, poste_administrateur
        except ImportError:
            return
        dossier = self.config_data.get("suggestions_dossier", "")
        admin_postes = self.config_data.get("suggestions_postes_admin", [])
        self._tab_suggestions = OngletSuggestions(
            self._notebook,
            dossier=dossier,
            fn_initiales=lambda: list(self.config_data.get("suggestions_initiales", [])),
            poste_admin=poste_administrateur(admin_postes),
        )
        self._notebook.add(self._tab_suggestions, text="  Suggestion d'amélioration  ")

    def _refresh_config_ui(self):
        phyc = self.config_data.get("phyc", {})
        self.var_phyc_url.set(phyc.get("url", ""))
        self.var_phyc_id.set(phyc.get("idcontact", ""))
        self.var_phyc_pwd.set(phyc.get("motdepasse", ""))

        bdi = self.config_data.get("bdimage", {})
        self.var_bdi_url.set(bdi.get("url", ""))
        self.var_outdir.set(self.config_data.get("output_dir", "./sorties"))

        st = self.config_data.get("station", {})
        code_st = st.get("code_station", "") or st.get("code_site", "")
        self.var_code_station.set(code_st)
        self.var_code_bnbv.set(st.get("code_bnbv", ""))
        self.var_nom_station.set(st.get("nom_station", ""))
        self.var_ul.set(st.get("ul", ""))
        self.var_lr.set(st.get("lr", ""))

        # Seuils de vigilance — repopuler les champs UI depuis le JSON
        # Compat anciens JSON qui utilisaient "seuils" → traité comme seuils_q
        seuils_grandeur = self.var_seuils_grandeur.get()
        if seuils_grandeur == "H (m)":
            seuils = self.config_data.get("seuils_h", {})
        else:
            seuils = self.config_data.get("seuils_q",
                     self.config_data.get("seuils", {}))
        for key in ("zt_jaune", "jaune", "zt_orange", "orange", "zt_rouge", "rouge"):
            val = seuils.get(key, "")
            self._var_seuils[key].set(str(val) if val != "" else "")

    def _refresh_plathynes_ui(self):
        """Restaure les paramètres Plathynes depuis config_data."""
        plath = self.config_data.get("plathynes", {})
        prj = plath.get("prj_path", "")
        if prj:
            self.var_prj_path.set(prj)
        # Dossier installation Plathynes
        install_dir = plath.get("install_dir", "")
        if install_dir:
            self.var_plath_install_dir.set(install_dir)
        # Dossiers pluies/débits — défaut = dossiers outil (_get_out_dirs) si non configurés
        pluies_dir = plath.get("pluies_dir", "")
        debits_dir = plath.get("debits_dir", "")
        if not pluies_dir or not debits_dir:
            _d, _, _p, _ = self._get_out_dirs()
            if not pluies_dir:
                pluies_dir = _p
            if not debits_dir:
                debits_dir = _d
        self.var_plath_pluies_dir.set(pluies_dir)
        self.var_plath_debits_dir.set(debits_dir)
        # Pas de temps (.evt) — restauration depuis config
        for attr, key in (
            ("var_plath_pdt_forcage", "pdt_forcage"),
            ("var_plath_pdt_calcul",  "pdt_calcul"),
            ("var_plath_pdt_sorties", "pdt_sorties"),
            ("var_plath_pdt_bilans",  "pdt_bilans"),
        ):
            val = plath.get(key, "")
            if val:
                getattr(self, attr).set(val)
        self._var_plath_seuils.set(plath.get("importer_seuils", True))
        self._var_plath_ouvrir.set(plath.get("ouvrir_apres_import", True))
        self._plath_refresh()

    def _browse_masque_asc(self):
        from tkinter import filedialog
        p = filedialog.askopenfilename(
            title="Sélectionner le fichier masque BV",
            filetypes=[("Fichiers ASC/GRD", "*.asc *.grd"), ("Tous", "*.*")])
        if p:
            self.var_masque_asc.set(p)

    def _refresh_extraction_ui(self):
        """Restaure les préférences d'extraction depuis config_data."""
        ext = self.config_data.get("extraction", {})
        if not ext:
            return
        self.var_pluies.set(ext.get("pluies", True))
        pdt_p = ext.get("pdt_pluies", 60)
        rev = {v: k for k, v in PDT_PLUIES_OPTIONS.items()}
        self.var_pdt_pluies.set(rev.get(pdt_p, "1 heure"))
        self.var_pluies_panthere.set(ext.get("pluies_panthere", False))
        self.var_hu.set(ext.get("hu", True))
        pdt_hu = ext.get("pdt_hu", 60)
        self.var_pdt_hu.set("1 jour à 6:00" if pdt_hu == "journalier_6h" else "1 heure")
        self.var_debits.set(ext.get("debits", True))
        pdt_q = ext.get("pdt_debits", 15)
        rev_q = {v: k for k, v in PDT_DEBITS_OPTIONS.items()}
        self.var_pdt_debits.set(rev_q.get(pdt_q, "15 minutes"))
        self.var_grandeur.set(ext.get("grandeur", "Q"))
        # Masque BV
        masque = self.config_data.get("station", {}).get("masque_asc", "")
        self.var_masque_asc.set(masque)

    def _save_config(self):
        import re
        if "phyc"    not in self.config_data: self.config_data["phyc"]    = {}
        if "bdimage" not in self.config_data: self.config_data["bdimage"] = {}

        self.config_data["phyc"]["url"]       = self.var_phyc_url.get().strip()
        self.config_data["phyc"]["idcontact"] = self.var_phyc_id.get().strip()
        self.config_data["phyc"]["motdepasse"]= self.var_phyc_pwd.get()
        self.config_data["bdimage"]["url"]    = self.var_bdi_url.get().strip()
        self.config_data["output_dir"]        = self.var_outdir.get().strip()
        code_station = self.var_code_station.get().strip()
        if code_station and not re.fullmatch(r'[A-Za-z]\d{9}', code_station):
            messagebox.showwarning(
                "Code station",
                f"Code station « {code_station} » suspect.\n"
                "Format attendu : 1 lettre + 9 chiffres (ex. : W123456789).\n"
                "La configuration sera quand même enregistrée."
            )
        code_site    = code_station[:8]  # 1 lettre + 7 chiffres
        self.config_data["station"] = {
            "code_station": code_station,
            "code_site":    code_site,
            "code_bnbv":   self.var_code_bnbv.get().strip(),
            "nom_station": self.var_nom_station.get().strip(),
            "ul": self.var_ul.get().strip(),
            "lr": self.var_lr.get().strip(),
            "masque_asc":  self.var_masque_asc.get().strip(),
        }
        # Seuils de vigilance — lire depuis les champs UI, clé dépend de la grandeur
        seuils = {}
        for key in ("zt_jaune", "jaune", "zt_orange", "orange", "zt_rouge", "rouge"):
            txt = self._var_seuils[key].get().strip()
            if txt:
                try:
                    seuils[key] = float(txt)
                except ValueError:
                    pass
        seuils_key = "seuils_h" if self.var_seuils_grandeur.get() == "H (m)" else "seuils_q"
        self.config_data[seuils_key] = seuils
        self.config_data["plathynes"] = {
            "prj_path":          self.var_prj_path.get().strip(),
            "install_dir":       self.var_plath_install_dir.get().strip(),
            "pluies_dir":        self.var_plath_pluies_dir.get().strip(),
            "debits_dir":        self.var_plath_debits_dir.get().strip(),
            "pdt_forcage":       self.var_plath_pdt_forcage.get(),
            "pdt_calcul":        self.var_plath_pdt_calcul.get(),
            "pdt_sorties":       self.var_plath_pdt_sorties.get(),
            "pdt_bilans":        self.var_plath_pdt_bilans.get(),
            "importer_seuils":   self._var_plath_seuils.get(),
            "ouvrir_apres_import": self._var_plath_ouvrir.get(),
        }
        try:
            save_config(self.config_data)
            messagebox.showinfo("Configuration", "Configuration enregistrée avec succès.")
        except Exception as e:
            messagebox.showerror("Erreur", f"Impossible d'enregistrer la configuration :\n{e}")

    def _ouvrir_aide(self):
        """Ouvre le fichier aide_v2.html dans le navigateur par défaut."""
        html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "aide_v2.html")
        webbrowser.open(f"file:///{html_path.replace(os.sep, '/')}")

    def _get_out_dirs(self, grandeur=None):
        """Retourne (debits_dir, hu_dir, pluies_dir, bv_dir) selon la config courante.

        Utilise la nouvelle structure {nom}/Debits|Hauteurs|HU|Pluies|…/ si elle existe,
        sinon replie sur l'ancienne structure plate (rétro-compatibilité).
        grandeur : "Q" → sous-dossier "Debits", "H" → "Hauteurs".
        Si None, lu depuis config extraction.grandeur (défaut "Q").
        """
        if grandeur is None:
            grandeur = self.config_data.get("extraction", {}).get("grandeur", "Q")
        base = self.config_data.get("output_dir", "./sorties")
        nom  = sanitize_nom(
            self.config_data.get("station", {}).get("nom_station", "")
            or self.config_data.get("station", {}).get("code_site", "")
            or "station"
        )
        sous_dossier = "Hauteurs" if grandeur == "H" else "Debits"
        new_debits   = os.path.join(base, nom, "Debits")
        new_hauteurs = os.path.join(base, nom, "Hauteurs")
        if os.path.isdir(new_debits) or os.path.isdir(new_hauteurs):
            root = os.path.join(base, nom)
            return (os.path.join(root, sous_dossier),
                    os.path.join(root, "HU"),
                    os.path.join(root, "Pluies"),
                    os.path.join(root, "Pluies temps moy BV pour graph"))
        # Ancienne structure plate (rétro-compatibilité)
        return (base, base, base, os.path.join(base, "Pluie temp pr graphique"))

    def _browse_outdir(self):
        d = filedialog.askdirectory(title="Dossier de sortie")
        if d:
            self.var_outdir.set(d)

    # -----------------------------------------------------------------------
    # Diagnostic PHyC
    # -----------------------------------------------------------------------

    def _ouvrir_diagnostic_phyc(self):
        url = self.var_phyc_url.get().strip()
        idcontact = self.var_phyc_id.get().strip()
        motdepasse = self.var_phyc_pwd.get()

        win = tk.Toplevel(self)
        win.title("Diagnostic connexion PHyC")
        win.geometry("780x520")

        ttk.Label(win, text="Résultats du diagnostic :").pack(anchor=tk.W, padx=10, pady=(8, 2))
        log_box = scrolledtext.ScrolledText(win, font=("Consolas", 9), state=tk.DISABLED, wrap=tk.WORD)
        log_box.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)

        btn_frame = ttk.Frame(win)
        btn_frame.pack(fill=tk.X, padx=10, pady=(0, 8))
        btn_rel = ttk.Button(btn_frame, text="Relancer",
                              command=lambda: self._lancer_diagnostic(url, idcontact, motdepasse, log_box, btn_rel))
        btn_rel.pack(side=tk.LEFT)
        ttk.Button(btn_frame, text="Copier",
                   command=lambda: self._copier_log(log_box)).pack(side=tk.LEFT, padx=6)
        ttk.Button(btn_frame, text="Fermer", command=win.destroy).pack(side=tk.RIGHT)
        self._lancer_diagnostic(url, idcontact, motdepasse, log_box, btn_rel)

    def _lancer_diagnostic(self, url, idcontact, motdepasse, log_box, btn):
        btn.config(state=tk.DISABLED)
        log_box.config(state=tk.NORMAL)
        log_box.delete("1.0", tk.END)
        log_box.config(state=tk.DISABLED)

        def log(msg):
            self.after(0, lambda m=msg: [
                log_box.config(state=tk.NORMAL),
                log_box.insert(tk.END, m + "\n"),
                log_box.see(tk.END),
                log_box.config(state=tk.DISABLED)])

        def worker():
            cs = self.config_data.get("station", {}).get("code_site", "")
            run_diagnostics(url, idcontact, motdepasse, log, code_site=cs)
            self.after(0, lambda: btn.config(state=tk.NORMAL))

        threading.Thread(target=worker, daemon=True).start()

    def _copier_log(self, log_box):
        self.clipboard_clear()
        self.clipboard_append(log_box.get("1.0", tk.END))

    # -----------------------------------------------------------------------
    # Récupération info station PHyC
    # -----------------------------------------------------------------------

    def _recup_info_phyc(self):
        import re
        code_station = self.var_code_station.get().strip()
        if not re.match(r'^[A-Za-z]\d{9}$', code_station):
            self._set_phyc_status(
                f"Code station invalide : saisissez 10 caractères (1 lettre + 9 chiffres). "
                f"Ex: Y027401001. Actuellement saisi : '{code_station}'", ok=False)
            return

        code_site  = code_station[:8]
        url        = self.var_phyc_url.get().strip()
        idcontact  = self.var_phyc_id.get().strip()
        motdepasse = self.var_phyc_pwd.get()

        manquants = [x for x, v in [("URL WSDL PHyC", url),
                                      ("Identifiant", idcontact),
                                      ("Mot de passe", motdepasse)] if not v]
        if manquants:
            self._set_phyc_status(
                f"Champs manquants : {', '.join(manquants)}.", ok=False)
            return

        self._set_phyc_status("Connexion à PHyC en cours...", ok=None)
        self.var_nom_station.set("")
        self.var_code_bnbv.set("")
        self.var_ul.set("")
        self.var_lr.set("")
        self.update_idletasks()

        def _worker():
            phyc = PhycClient(wsdl_url=url)
            try:
                phyc.login(idcontact, motdepasse)
            except PhycAuthError as e:
                self.after(0, lambda: self._set_phyc_status(f"Échec authentification : {e}", ok=False))
                return
            except Exception as e:
                self.after(0, lambda: self._set_phyc_status(
                    f"Connexion impossible : {e}\nVérifiez le RIE et l'URL.", ok=False))
                return

            libelle = code_bnbv_phyc = libelle_err = None
            try:
                libelle, code_bnbv_phyc = phyc.get_libelle_et_bnbv(code_site)
            except Exception as e:
                libelle_err = str(e)
            finally:
                phyc.logout()

            def _apply(libelle=libelle, code_bnbv_phyc=code_bnbv_phyc, libelle_err=libelle_err):
                msgs = []
                if libelle:
                    self.var_nom_station.set(libelle)
                    msgs.append(f"Libellé : {libelle}")
                if code_bnbv_phyc:
                    self.var_code_bnbv.set(code_bnbv_phyc)
                    msgs.append(f"BNBV : {code_bnbv_phyc}")
                if msgs:
                    self._set_phyc_status(
                        f"Connexion PHyC réussie. {' — '.join(msgs)}", ok=True)
                else:
                    detail = f" ({libelle_err})" if libelle_err else ""
                    self._set_phyc_status(
                        f"Connexion réussie mais infos non disponibles pour '{code_site}'{detail}.\n"
                        f"Saisissez le libellé et le code BNBV manuellement.", ok=True)

            self.after(0, _apply)

        threading.Thread(target=_worker, daemon=True).start()

    def _set_phyc_status(self, msg, ok):
        color = "#1D6A39" if ok is True else "#922B21" if ok is False else "#555555"
        self.var_phyc_status.set(msg)
        self.lbl_phyc_status.config(foreground=color)

    def _recup_seuils_phyc(self):
        """Récupère les seuils de vigilance depuis PHyC et pré-remplit les champs."""
        import re
        code_station = self.var_code_station.get().strip()
        if not re.match(r'^[A-Za-z]\d{9}$', code_station):
            self.var_seuil_status.set("Code station invalide (10 car. : 1 lettre + 9 chiffres).")
            return
        # Toujours passer le code SITE (8 car.) pour obtenir H et Q en un seul appel.
        code_site = code_station[:8]
        url        = self.var_phyc_url.get().strip()
        idcontact  = self.var_phyc_id.get().strip()
        motdepasse = self.var_phyc_pwd.get()
        self.var_seuil_status.set("Connexion PHyC en cours...")

        def _worker():
            try:
                phyc = PhycClient(wsdl_url=url)
                phyc.login(idcontact, motdepasse)
                seuils = phyc.get_seuils_vigilance(code_site)
                phyc.logout()
                self.after(0, lambda s=seuils: self._fill_seuils(s))
            except Exception as e:
                self.after(0, lambda e=e:
                    self.var_seuil_status.set(f"Erreur : {e}"))

        threading.Thread(target=_worker, daemon=True).start()

    def _fill_seuils(self, seuils):
        """Pré-remplit les champs seuils avec les valeurs PHyC.

        seuils : {"H": {clé: val_m}, "Q": {clé: val_m3s}}
        Sélectionne H ou Q selon la grandeur choisie dans l'UI.
        """
        use_h = self.var_seuils_grandeur.get() == "H (m)"
        sous = seuils.get("H" if use_h else "Q", {})
        n = 0
        for key in ("zt_jaune", "jaune", "zt_orange", "orange", "zt_rouge", "rouge"):
            if key in sous:
                self._var_seuils[key].set(f"{sous[key]:.3f}" if use_h else f"{sous[key]:.1f}")
                n += 1
            else:
                self._var_seuils[key].set("")
        grandeur_lbl = "H" if use_h else "Q"
        n_h = len(seuils.get("H", {}))
        n_q = len(seuils.get("Q", {}))
        if n:
            self.var_seuil_status.set(
                f"{n} seuil(s) {grandeur_lbl} récupéré(s) depuis PHyC "
                f"(disponibles : {n_h} H, {n_q} Q).")
        else:
            self.var_seuil_status.set(
                f"Aucun seuil {grandeur_lbl} disponible pour ce site "
                f"(disponibles : {n_h} H, {n_q} Q).")

    def _on_seuils_grandeur_change(self):
        """Bascule l'affichage entre seuils Q (m³/s) et H (m)."""
        use_h = self.var_seuils_grandeur.get() == "H (m)"
        unit = "m" if use_h else "m³/s"
        for lbl in self._seuil_unit_labels:
            lbl.config(text=unit)
        # Recharger les valeurs depuis le bon jeu JSON
        if use_h:
            seuils = self.config_data.get("seuils_h", {})
        else:
            seuils = self.config_data.get("seuils_q",
                     self.config_data.get("seuils", {}))
        for key in ("zt_jaune", "jaune", "zt_orange", "orange", "zt_rouge", "rouge"):
            val = seuils.get(key, "")
            self._var_seuils[key].set(str(val) if val != "" else "")
        self.var_seuil_status.set("")

    def _appliquer_seuils(self):
        """Sauvegarde les seuils et rafraîchit la visualisation et la table épisodes."""
        seuils = {}
        for key in ("zt_jaune", "jaune", "zt_orange", "orange", "zt_rouge", "rouge"):
            txt = self._var_seuils[key].get().strip()
            if txt:
                try:
                    seuils[key] = float(txt)
                except ValueError:
                    pass
        seuils_key = "seuils_h" if self.var_seuils_grandeur.get() == "H (m)" else "seuils_q"
        self.config_data[seuils_key] = seuils
        # Rafraîchir le graphique courant si disponible
        ep = getattr(self, "_visu_current_ep", None)
        if ep and HAS_MPL:
            self._plot_episode(ep)
        # Rafraîchir la colonne Vig. max. de la table épisodes
        if self.episodes:
            self._refresh_episodes_table()
        self.var_seuil_status.set("Seuils appliqués à la visualisation.")

    # -----------------------------------------------------------------------
    # Extraction
    # -----------------------------------------------------------------------

    def _get_selected_episodes(self):
        idx_sel = {int(i) for i in self.tree.selection()}
        return [ep for ep in self.episodes if ep["index"] in idx_sel]

    def _run_extraction(self):
        episodes_sel = self._get_selected_episodes()
        if not episodes_sel:
            messagebox.showwarning("Aucun épisode",
                                   "Sélectionnez au moins un épisode dans l'onglet Épisodes.")
            return

        import re
        code_station = self.var_code_station.get().strip()
        if not re.match(r'^[A-Za-z]\d{9}$', code_station):
            messagebox.showwarning("Code invalide",
                                   "Le code station doit comporter 10 caractères : "
                                   "1 lettre suivie de 9 chiffres (ex: Y027401001).")
            return

        code_bnbv = self.var_code_bnbv.get().strip()
        if not code_bnbv:
            messagebox.showwarning("Code BNBV manquant",
                                   "Saisissez le code BNBV dans l'onglet Configuration.")
            return

        ul = self.var_ul.get().strip()
        lr = self.var_lr.get().strip()
        _veut_pluies = self.var_pluies.get() or self.var_pluies_panthere.get()
        if _veut_pluies and (not ul or not lr):
            messagebox.showwarning(
                "Bounding box manquante",
                "Les champs UL et LR (bounding box) sont vides.\n\n"
                "L'extraction des pluies spatialisées (Antilope / Panthère) "
                "nécessite une bounding box pour délimiter la zone à extraire.\n\n"
                "Renseignez UL et LR dans l'onglet Configuration :\n"
                "• Si le code BNBV est reconnu, ils se remplissent automatiquement "
                "après « Récup info PHyC ».\n"
                "• Sinon, saisissez-les manuellement "
                "(format : longitude,latitude en Lambert-93, ex : 600000,1800000)."
            )
            return

        options = {
            "pluies":           self.var_pluies.get(),
            "ant_bande":        self.var_ant_bande.get(),
            "pdt_pluies":       PDT_PLUIES_OPTIONS.get(self.var_pdt_pluies.get(), 60),
            "pluies_panthere":  self.var_pluies_panthere.get(),
            "hu":               self.var_hu.get(),
            "pdt_hu":           "journalier_6h" if self.var_pdt_hu.get() == "1 jour à 6:00" else 60,
            "debits":           self.var_debits.get(),
            "pdt_debits":       PDT_DEBITS_OPTIONS.get(self.var_pdt_debits.get(), 15),
            "grandeur":         self.var_grandeur.get(),
        }
        # Sauvegarder les préférences d'extraction dans config
        self.config_data["extraction"] = {
            "pluies":          options["pluies"],
            "pdt_pluies":      options["pdt_pluies"],
            "pluies_panthere": options["pluies_panthere"],
            "hu":              options["hu"],
            "pdt_hu":          options["pdt_hu"],
            "debits":          options["debits"],
            "pdt_debits":      options["pdt_debits"],
            "grandeur":        options["grandeur"],
        }
        try:
            from modules.config_manager import save_config as _save_cfg
            _save_cfg(self.config_data)
        except Exception:
            pass
        if not any([options["pluies"], options["pluies_panthere"], options["hu"], options["debits"]]):
            messagebox.showwarning("Rien à extraire", "Cochez au moins une donnée à extraire.")
            return

        # Sync config from UI
        if "phyc"    not in self.config_data: self.config_data["phyc"]    = {}
        if "bdimage" not in self.config_data: self.config_data["bdimage"] = {}
        self.config_data["phyc"]["url"]        = self.var_phyc_url.get().strip()
        self.config_data["phyc"]["idcontact"]  = self.var_phyc_id.get().strip()
        self.config_data["phyc"]["motdepasse"] = self.var_phyc_pwd.get()
        self.config_data["bdimage"]["url"]     = self.var_bdi_url.get().strip()
        self.config_data["output_dir"]         = self.var_outdir.get().strip() or "./sorties"
        self.config_data["station"] = {
            "code_station": code_station,
            "code_site":    code_station[:8],
            "code_bnbv":    code_bnbv,
            "nom_station": self.var_nom_station.get().strip(),
            "ul": self.var_ul.get().strip(),
            "lr": self.var_lr.get().strip(),
        }

        self._stop_event.clear()
        self.btn_run.config(state=tk.DISABLED)
        self.btn_stop.config(state=tk.NORMAL)
        self.progress["value"] = 0
        self.progress["maximum"] = len(episodes_sel)
        self.lbl_status.config(text="Extraction en cours...", fg="#555555")
        self._log(f"Demarrage extraction - {len(episodes_sel)} episode(s)")

        def worker():
            errors = []
            synthese_text = ""
            try:
                errors, synthese_text = run_extraction(
                    config=self.config_data,
                    episodes=episodes_sel,
                    options=options,
                    log_fn=self._log,
                    progress_fn=self._update_progress,
                    stop_fn=self._stop_event.is_set,
                )
            except ExtractionError as e:
                self._log(f"\nErreur fatale : {e}")
                errors = [str(e)]
            except Exception as e:
                self._log(f"\nErreur inattendue : {e}")
                errors = [str(e)]
            finally:
                self.after(0, lambda e=errors, s=synthese_text:
                           self._extraction_done(e, s))

        self._extraction_thread = threading.Thread(target=worker, daemon=True)
        self._extraction_thread.start()

    def _stop_extraction(self):
        self._stop_event.set()
        self._log("\nArrêt demandé...")

    def _extraction_done(self, errors=None, synthese_text=""):
        errors = errors or []
        self.btn_run.config(state=tk.NORMAL)
        self.btn_stop.config(state=tk.DISABLED)
        self.progress["value"] = self.progress["maximum"]

        if errors:
            self.lbl_status.config(
                text=f"Terminé — {len(errors)} erreur(s).", fg="#922B21")
            self._highlight_errors_in_log()
        else:
            self.lbl_status.config(text="Extraction réussie ✓", fg="#1D6A39")
            self._refresh_visu_list()
            self._notebook.select(self.tab_visu)

        if synthese_text:
            self._show_synthese_popup(synthese_text)

    def _show_synthese_popup(self, texte):
        """Fenêtre modale affichant la synthèse post-extraction."""
        pop = tk.Toplevel(self)
        pop.title("Synthèse des téléchargements")
        pop.resizable(True, True)
        pop.grab_set()          # modale
        pop.focus_set()

        tk.Label(pop, text="Synthèse des téléchargements",
                 bg="#1A5276", fg="white",
                 font=("TkDefaultFont", 10, "bold"),
                 pady=8).pack(fill=tk.X)

        txt = scrolledtext.ScrolledText(
            pop, width=62, height=22,
            font=("Courier", 9), wrap=tk.NONE,
            bg="#F8F9FA", relief="flat")
        txt.pack(fill=tk.BOTH, expand=True, padx=10, pady=8)
        txt.insert(tk.END, texte)
        txt.config(state=tk.DISABLED)

        tk.Button(pop, text="   OK   ",
                  bg="#1A5276", fg="white",
                  activebackground="#154360",
                  relief="flat", bd=0, pady=6,
                  font=("TkDefaultFont", 10, "bold"),
                  command=pop.destroy).pack(pady=(0, 10))

        # Centrer sur la fenêtre principale
        self.update_idletasks()
        x = self.winfo_x() + (self.winfo_width()  - pop.winfo_reqwidth())  // 2
        y = self.winfo_y() + (self.winfo_height() - pop.winfo_reqheight()) // 2
        pop.geometry(f"+{x}+{y}")

    def _highlight_errors_in_log(self):
        """Surligne en rouge les lignes contenant une erreur dans le journal."""
        self.log_text.config(state=tk.NORMAL)
        content = self.log_text.get("1.0", tk.END)
        for i, line in enumerate(content.splitlines(), 1):
            low = line.lower()
            if "erreur" in low or "error" in low or "echec" in low:
                self.log_text.tag_add("erreur", f"{i}.0", f"{i}.end")
        self.log_text.config(state=tk.DISABLED)

    def _update_progress(self, done, total):
        self.after(0, lambda: self.progress.config(value=done))

    # -----------------------------------------------------------------------
    # Journal
    # -----------------------------------------------------------------------

    def _log(self, msg):
        def _do():
            self.log_text.config(state=tk.NORMAL)
            self.log_text.insert(tk.END, msg + "\n")
            self.log_text.see(tk.END)
            self.log_text.config(state=tk.DISABLED)
        self.after(0, _do)

    def _clear_log(self):
        self.log_text.config(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.config(state=tk.DISABLED)


# ---------------------------------------------------------------------------
# Point d'entrée
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # Garantit que les chemins relatifs (./sorties, config/) sont résolus
    # depuis le répertoire de main.py, quel que soit le CWD de lancement.
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    app = App()
    app.mainloop()
