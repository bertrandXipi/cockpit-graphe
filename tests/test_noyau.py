"""Tests du noyau sur une base jetable (aucun effet hors du dossier temporaire). python3 -m unittest -v tests/test_noyau.py"""
import json, os, sys, tempfile, unittest

TMP = tempfile.mkdtemp()
os.environ["GRAPHE_DB"] = os.path.join(TMP, "test.db")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import noyau

PROJET = "cockpit-graphe"
LIVRABLE = os.path.join(TMP, "livrable.txt")
with open(LIVRABLE, "w") as h:
    h.write("x" * 500)


def rapport(**k):
    r = {"version": 1, "projet": PROJET, "etat": "livré", "resume": "Livrable de test produit et contrôlé.",
         "livrable": {"description": "fichier de test", "chemin": LIVRABLE},
         "verifie": {"fait": True, "preuve": "wc -c livrable.txt → 500"}, "prochaine_etape": "rien"}
    r.update(k)
    return r


class T(unittest.TestCase):
    def test_1_invalide_refuse_avec_message(self):
        r = noyau.deposer(rapport(etat="fini", verifie={"fait": True, "preuve": ""}, intrus=1))
        self.assertFalse(r["valide"])
        txt = " ".join(r["erreurs"])
        self.assertIn("etat", txt)
        self.assertIn("intrus", txt)
        self.assertIn("REFUSÉ", r["message"])
        r = noyau.deposer(rapport(etat="bloqué"))
        self.assertIn("blocage : champ obligatoire manquant (exigé quand etat = « bloqué »)", r["erreurs"])
        r = noyau.deposer(rapport(livrable={"description": "x x x", "chemin": "/nexiste/pas.mp4"}))
        self.assertTrue(any("n'existe pas" in e for e in r["erreurs"]))
        self.assertFalse(noyau.deposer("{pas du json")["valide"])

    def test_2_memoire_retrouvee_et_dedoublonnee(self):
        a = [{"texte": "Le port 8790 est déjà pris sur le Mac : utiliser 8785.", "type": "piège"}]
        self.assertEqual(noyau.deposer(rapport(apprentissages=a, scratchpad={"port": 8785}))["apprentissages_nouveaux"], 1)
        self.assertEqual(noyau.deposer(rapport(apprentissages=a))["apprentissages_nouveaux"], 0)
        b = noyau.brief(projet=PROJET)
        self.assertIn("port 8790 est déjà pris", b)
        self.assertIn("port = 8785", b)

    def test_3_graphe_wip_dod(self):
        noyau.creer_noeud("Amont", PROJET, "faire A", dod=[{"type": "fichier", "chemin": "{livrable}", "taille_min": 100}], nid="amont")
        noyau.creer_noeud("Aval", PROJET, "faire B", entrees=["amont"], dod=[{"type": "contient", "chemin": "{livrable}", "texte": "zzz"}], nid="aval")
        self.assertEqual(noyau.noeud("amont")["etat"], "pret")
        self.assertEqual(noyau.noeud("aval")["etat"], "en_attente")
        with self.assertRaises(ValueError):
            noyau.changer_etat("aval", "actif")           # dépendance non terminée
        with self.assertRaises(ValueError):
            noyau.changer_etat("amont", "termine")        # terminé = DoD seulement
        noyau.changer_etat("amont", "actif")
        r = noyau.deposer(rapport(noeud="amont"))
        self.assertEqual(r["noeud"], "termine")              # livré → à valider → DoD verte → terminé
        self.assertEqual(noyau.noeud("aval")["etat"], "pret")  # propagation
        noyau.changer_etat("aval", "actif")
        self.assertEqual(noyau.deposer(rapport(noeud="aval"))["noeud"], "actif")  # DoD rouge → retour en actif
        for i in range(3):
            noyau.creer_noeud(f"W{i}", PROJET, "w", nid=f"w{i}")
        noyau.changer_etat("w0", "actif"); noyau.changer_etat("w1", "actif")
        with self.assertRaises(ValueError) as e:
            noyau.changer_etat("w2", "actif")              # aval + w0 + w1 = 3 = WIP plein
        self.assertIn("WIP plein", str(e.exception))

    def test_5_toile_liens(self):
        noyau.creer_noeud("L1", PROJET, "a", nid="l1"); noyau.creer_noeud("L2", PROJET, "b", nid="l2"); noyau.creer_noeud("L3", PROJET, "c", nid="l3")
        noyau.lier("l1", "l2"); noyau.lier("l2", "l3")
        self.assertEqual(noyau.noeud("l3")["etat"], "en_attente")
        with self.assertRaises(ValueError):
            noyau.lier("l3", "l1")                           # boucle refusée
        noyau.delier("l2", "l3")
        self.assertEqual(noyau.noeud("l3")["etat"], "pret")  # plus rien à attendre
        noyau.placer("l3", 120, 40)
        self.assertEqual((noyau.noeud("l3")["x"], noyau.noeud("l3")["y"]), (120, 40))
        noyau.supprimer_noeud("l1")                           # la flèche l1 → l2 disparaît avec lui
        self.assertEqual(noyau.noeud("l2")["entrees"], [])

    def test_6_enchainement_et_rattachement(self):
        sid = "11111111-2222-3333-4444-555555555555"
        noyau.creer_noeud("E1", PROJET, "a", nid="e1", dod=[{"type": "fichier", "chemin": "{livrable}"}])
        noyau.creer_noeud("E2", PROJET, "b", nid="e2", entrees=["e1"])
        noyau.regler_enchainement("e2", "auto")
        for w in ("w0", "w1", "aval"):                       # libère le WIP rempli par le test 3
            noyau.changer_etat(w, "bloque")
        noyau.changer_etat("e1", "actif"); noyau.attacher("e1", sid)
        al = noyau.alertes([{"projet": PROJET, "nom": "autre", "etat": "travaille", "session": "x"}])
        self.assertTrue(any(a["type"] == "orpheline" and "E1" in a["texte"] for a in al))   # session de E1 fermée
        noyau.deposer(rapport(session_id=sid))                 # rapport sans « noeud » : rattaché par la session
        self.assertEqual(noyau.noeud("e1")["etat"], "termine")
        self.assertIn("e2", [n["id"] for n in noyau.a_lancer()])  # débloquée, à lancer
        noyau.marquer_lance("e2", "test")
        self.assertNotIn("e2", [n["id"] for n in noyau.a_lancer()])
        self.assertIn('"noeud": "e2"', noyau.brief("e2"))
        self.assertIn(LIVRABLE, noyau.brief("e2"))           # le livrable de E1 est passé en entrée de E2

    def test_7_amelioration(self):
        import ameliorer, autoresearch, mesure, modeles
        # 1. échecs répétés → règle proposée, acceptée → présente dans les briefs
        for _ in range(2):
            noyau.deposer(rapport(verifie={"fait": True, "preuve": ""}))
        ameliorer.analyser(avec_ia=False)
        p = next(x for x in ameliorer.propositions() if x["cle"] == "regle:verifie.preuve")
        ameliorer.decider(p["id"], True)
        self.assertIn("cite la commande lancée", noyau.brief(projet=PROJET))
        # 2a. même leçon dans deux projets → règle générale proposée
        l = "Toujours vider le cache Varnish après une mise en ligne sinon la page reste ancienne"
        noyau.deposer(rapport(apprentissages=[{"texte": l, "type": "piège"}]))
        noyau.deposer(rapport(projet="cockpit", apprentissages=[{"texte": l + " chez le client", "type": "piège"}]))
        ameliorer.analyser(avec_ia=False)
        self.assertTrue(any(x["type"] == "generale" and "Varnish" in x["texte"] for x in ameliorer.propositions()))
        # poids : leçon redite → confirmée 2×
        noyau.deposer(rapport(apprentissages=[{"texte": l, "type": "piège"}], resume="Une autre session redit la leçon."))
        self.assertEqual(next(m for m in noyau.memoire(PROJET) if "Varnish" in m["texte"])["poids"], 2)
        # 4. chantier terminé → modèle proposé, accepté, recréé ailleurs avec ses flèches
        noyau.creer_noeud("M1", PROJET, "étape 1 de cockpit-graphe", nid="m1", x=0, y=0)
        noyau.creer_noeud("M2", PROJET, "étape 2", nid="m2", entrees=["m1"], x=300, y=0)
        for n in ("m1", "m2"):
            if noyau.noeud(n)["etat"] != "actif":
                noyau.changer_etat(n, "actif", forcer_wip=True)
            noyau.deposer(rapport(noeud=n, resume=f"Étape {n} livrée et vérifiée."))
        ameliorer.analyser(avec_ia=False)
        p = next(x for x in ameliorer.propositions() if x["type"] == "modele")
        modeles.DOSSIER = os.path.join(TMP, "modeles")
        ameliorer.decider(p["id"], True)
        ids = modeles.instancier(modeles.lister()[0]["id"], "cockpit")
        self.assertEqual(noyau.noeud(ids[1])["entrees"], [ids[0]])
        self.assertIn("étape 1 de cockpit", noyau.noeud(ids[0])["consigne"])  # {projet} remplacé
        # 3. AutoResearch : candidat meilleur de 5 points → gardé ; sinon jeté
        noyau.MODELE_BRIEF, noyau.CANDIDAT_BRIEF = os.path.join(TMP, "m.md"), os.path.join(TMP, "c.md")
        for f, t in ((noyau.MODELE_BRIEF, "champion {schema} {graphe}\n{ligne_noeud}\n"), (noyau.CANDIDAT_BRIEF, "candidat {schema} {graphe}\n{ligne_noeud}\n")):
            with open(f, "w") as h: h.write(t)
        notes = {noyau.version_brief(noyau.MODELE_BRIEF): 60.0, noyau.version_brief(noyau.CANDIDAT_BRIEF): 80.0}
        mesure.noter = lambda v: {"version": v, "n": 9, "note": notes[v], "suffisant": True}
        self.assertEqual(autoresearch.trancher(), "garde")
        self.assertIn("candidat", open(noyau.MODELE_BRIEF).read())
        open(noyau.CANDIDAT_BRIEF, "w").write("pire {schema} {graphe}\n{ligne_noeud}\n")
        notes[noyau.version_brief(noyau.CANDIDAT_BRIEF)] = 82.0  # +2 seulement : pas assez
        notes[noyau.version_brief(noyau.MODELE_BRIEF)] = 80.0
        self.assertEqual(autoresearch.trancher(), "annule")
        self.assertFalse(os.path.exists(noyau.CANDIDAT_BRIEF))

    def test_4_alertes(self):
        noyau.deposer(rapport(verifie={"fait": False, "preuve": ""}, projet="cockpit"))
        al = noyau.alertes([{"projet": "x", "nom": "x-1", "etat": "travaille"}, {"projet": "x", "nom": "x-2", "etat": "a_toi", "depuis": 0}])
        types = {a["type"] for a in al}
        self.assertTrue({"doublon", "attente", "non_verifie"} <= types, types)


if __name__ == "__main__":
    unittest.main(verbosity=2)
