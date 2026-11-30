# -*- coding: utf-8 -*-
"""Tests de la brique Suggestions (sans réseau ; l'onglet Tkinter n'est testé que si un affichage est disponible)."""
import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import suggestions_brique as sb


class TestStockage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dossier = os.path.join(self.tmp.name, "suggestions")      # n'existe pas encore : créé au premier dépôt

    def tearDown(self):
        self.tmp.cleanup()

    def test_deposer_et_lister(self):
        s1 = sb.deposer(self.dossier, "ABC", "  Ajouter un export CSV  ", maintenant=1_800_000_000)
        s2 = sb.deposer(self.dossier, "DEF", "Mode sombre", maintenant=1_800_000_100)
        self.assertEqual(s1["commentaire"], "Ajouter un export CSV")
        self.assertEqual([s["id"] for s in sb.lister(self.dossier)], [s1["id"], s2["id"]])
        self.assertEqual(sb.lister(self.dossier)[0]["statut"], "")

    def test_validations(self):
        for initiales, texte in (("", "x"), ("ABC", ""), ("ABC", "x" * (sb.LONGUEUR_MAX + 1)), ("A" * 40, "x")):
            with self.assertRaises(sb.ErreurSuggestion):
                sb.deposer(self.dossier, initiales, texte)
        with self.assertRaises(sb.ErreurSuggestion):
            sb.deposer(self.dossier, "ZZZ", "x", initiales_valides=["ABC"])
        self.assertEqual(sb.lister(self.dossier), [])

    def test_modifier_supprimer_statut(self):
        s = sb.deposer(self.dossier, "ABC", "Idée")
        sb.modifier(self.dossier, s["id"], statut="etude", statuts_valides=["etude", "realisee"])
        sb.modifier(self.dossier, s["id"], commentaire="Idée précisée")
        r = sb.lister(self.dossier)[0]
        self.assertEqual((r["statut"], r["commentaire"]), ("etude", "Idée précisée"))
        with self.assertRaises(sb.ErreurSuggestion):
            sb.modifier(self.dossier, s["id"], statut="inconnu", statuts_valides=["etude"])
        self.assertEqual(sb.supprimer(self.dossier, s["id"]), 1)
        self.assertEqual(sb.supprimer(self.dossier, s["id"]), 0)

    def test_identifiant_piege_refuse(self):
        sb.deposer(self.dossier, "ABC", "x")
        for mauvais in ("../x", "..\\x", "20260101-000000-zzzz", "", None):
            with self.assertRaises(sb.ErreurSuggestion):
                sb.modifier(self.dossier, mauvais, statut="")
            with self.assertRaises(sb.ErreurSuggestion):
                sb.supprimer(self.dossier, mauvais)

    def test_fichier_illisible_ignore(self):
        s = sb.deposer(self.dossier, "ABC", "valide")
        with open(os.path.join(self.dossier, "20260101-000000-abcd.json"), "w", encoding="utf-8") as fh:
            fh.write("{pas du json")
        open(os.path.join(self.dossier, ".tmp-reste"), "w").close()
        self.assertEqual([x["id"] for x in sb.lister(self.dossier)], [s["id"]])
        self.assertEqual(sb.lister(os.path.join(self.tmp.name, "absent")), [])

    def test_depots_simultanes(self):
        def depot(i):
            sb.deposer(self.dossier, "ABC", f"idée {i}")
        fils = [threading.Thread(target=depot, args=(i,)) for i in range(25)]
        [f.start() for f in fils]
        [f.join() for f in fils]
        self.assertEqual(len(sb.lister(self.dossier)), 25)                  # un fichier par dépôt : rien n'est écrasé

    def test_agent_nouvelles_et_marquer(self):
        traitees = os.path.join(self.tmp.name, "traitees.json")
        a = sb.deposer(self.dossier, "ABC", "première")
        b = sb.deposer(self.dossier, "DEF", "seconde")
        self.assertEqual({s["id"] for s in sb.nouvelles(self.dossier, traitees)["nouvelles"]}, {a["id"], b["id"]})
        sb.marquer(traitees, a["id"], "plans/a.md", True)
        sb.marquer(traitees, b["id"], "plans/b.md", False)
        r = sb.nouvelles(self.dossier, traitees)
        self.assertEqual(r["nouvelles"], [])
        self.assertEqual([s["id"] for s in r["mail_en_attente"]], [b["id"]])    # plan écrit mais mail non parti : à renvoyer
        sb.marquer(traitees, b["id"], "plans/b.md", True)
        self.assertEqual(sb.nouvelles(self.dossier, traitees)["mail_en_attente"], [])
        with open(traitees, encoding="utf-8") as fh:
            self.assertEqual(set(json.load(fh)["traitees"]), {a["id"], b["id"]})

    def test_ligne_de_commande_agent(self):
        """La CLI de l'agent : `nouvelles <dossier> <traitees.json>` (3 arguments) et `marquer <traitees.json> <id> <plan> oui|non` (4 arguments)."""
        import contextlib
        import io
        traitees = os.path.join(self.tmp.name, "traitees.json")
        s = sb.deposer(self.dossier, "ABC", "via la CLI")
        sortie = io.StringIO()
        with contextlib.redirect_stdout(sortie):
            code = sb._main(["nouvelles", self.dossier, traitees])
        self.assertEqual(code, 0)
        self.assertEqual([x["id"] for x in json.loads(sortie.getvalue())["nouvelles"]], [s["id"]])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sb._main(["marquer", traitees, s["id"], "plans/p.md", "oui"]), 0)
            self.assertEqual(sb._main(["nouvelles", self.dossier]), 2)             # arguments manquants : usage, code 2
        self.assertEqual(sb.nouvelles(self.dossier, traitees), {"nouvelles": [], "mail_en_attente": []})

    def test_poste_administrateur(self):
        import socket
        self.assertTrue(sb.poste_administrateur([socket.gethostname().upper()]))
        self.assertFalse(sb.poste_administrateur(["UN-AUTRE-POSTE"]))
        self.assertFalse(sb.poste_administrateur([]))


@unittest.skipIf(sb.tk is None, "Tkinter indisponible")
class TestOnglet(unittest.TestCase):
    def test_onglet_se_construit_et_depose(self):
        import tkinter
        try:
            racine = tkinter.Tk()
        except tkinter.TclError:
            self.skipTest("pas d'affichage")
        racine.withdraw()
        try:
            with tempfile.TemporaryDirectory() as d:
                onglet = sb.OngletSuggestions(racine, d, lambda: ["ABC", "DEF"], poste_admin=True)
                onglet.var_initiales.set("ABC")
                onglet.saisie.insert(0, "Test de l'onglet")
                onglet.deposer()
                self.assertEqual(len(sb.lister(d)), 1)
                self.assertEqual(len(onglet.table.get_children()), 1)
                onglet.var_initiales.set("")                                       # initiales obligatoires
                onglet.saisie.insert(0, "sans initiales")
                onglet.deposer()
                self.assertEqual(len(sb.lister(d)), 1)
                onglet.destroy()
        finally:
            racine.destroy()


if __name__ == "__main__":
    unittest.main()
