#!/usr/bin/env python3
"""Ligne de commande du cockpit-graphe, pour les sessions Claude Code et pour Bertrand.

  graphe.py deposer FICHIER.json|-     valide et enregistre un rapport de fin de session (code 1 + erreurs si refusé)
  graphe.py memoire PROJET             apprentissages durables du projet (à lire en début de session)
  graphe.py brief NOEUD | --projet P   consigne complète à donner à une session (nœud, entrées, mémoire, scratchpad)
  graphe.py scratch PORTEE [CLE VALEUR] lire ou écrire le scratchpad (« global » ou nom de projet)
  graphe.py noeud ajouter --titre T --projet P --consigne C [--entrees a,b] [--sortie S] [--dod JSON]
  graphe.py noeud etat ID CIBLE        transition (en_attente, pret, actif, a_valider, bloque)
  graphe.py noeud verifier ID          lance la grille DoD (commandes comprises)
  graphe.py alertes                    doublons, blocages, non vérifiés, WIP
"""
import argparse, json, os, sys, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import noyau


def sessions_cockpit():
    try:
        with urllib.request.urlopen("http://127.0.0.1:8780/api/sessions", timeout=5) as r:
            return json.load(r).get("sessions", [])
    except (OSError, ValueError):
        return []


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("deposer"); p.add_argument("fichier")
    p = sp.add_parser("memoire"); p.add_argument("projet")
    p = sp.add_parser("brief"); p.add_argument("noeud", nargs="?"); p.add_argument("--projet")
    p = sp.add_parser("scratch"); p.add_argument("portee"); p.add_argument("cle", nargs="?"); p.add_argument("valeur", nargs="?")
    p = sp.add_parser("noeud"); p.add_argument("action", choices=["ajouter", "etat", "verifier", "liste"])
    p.add_argument("id", nargs="?"); p.add_argument("cible", nargs="?")
    for o in ("titre", "projet", "consigne", "entrees", "sortie", "jalons", "dod"):
        p.add_argument("--" + o, default="")
    sp.add_parser("alertes")
    a = ap.parse_args()

    if a.cmd == "deposer":
        texte = sys.stdin.read() if a.fichier == "-" else open(a.fichier, encoding="utf-8").read()
        r = noyau.deposer(texte, source="cli")
        print(r["message"])
        if r.get("noeud"):
            print(f"Nœud maintenant : {r['noeud']}")
        sys.exit(0 if r["valide"] else 1)
    if a.cmd == "memoire":
        mem = noyau.memoire(a.projet)
        print(f"Mémoire de {a.projet} : {len(mem)} apprentissage(s)")
        for m in mem:
            print(f"- [{m['type']}] {m['texte']}  ({noyau.iso(m['t'])})")
        return
    if a.cmd == "brief":
        print(noyau.brief(a.noeud, a.projet))
        return
    if a.cmd == "scratch":
        if a.cle and a.valeur is not None:
            try:
                v = json.loads(a.valeur)
            except ValueError:
                v = a.valeur
            noyau.ecrire_scratch(a.portee, a.cle, v)
        print(json.dumps(noyau.scratch(a.portee), ensure_ascii=False, indent=1))
        return
    if a.cmd == "noeud":
        try:
            if a.action == "ajouter":
                n = noyau.creer_noeud(a.titre, a.projet, a.consigne, [e for e in a.entrees.split(",") if e],
                                      a.sortie, [j for j in a.jalons.split("|") if j], json.loads(a.dod or "[]"), a.id)
                print(json.dumps(n, ensure_ascii=False, indent=1))
            elif a.action == "etat":
                print(noyau.changer_etat(a.id, a.cible)["etat"])
            elif a.action == "verifier":
                print(json.dumps(noyau.verifier_noeud(a.id), ensure_ascii=False, indent=1))
            else:
                for n in noyau.noeuds():
                    print(f"{n['id']:30} {n['etat']:11} {n['projet']:25} {n['titre']}")
        except ValueError as e:
            print("Refusé :", e)
            sys.exit(1)
        return
    if a.cmd == "alertes":
        for x in noyau.alertes(sessions_cockpit()):
            print(f"[{x['type']}] {x['projet']} : {x['texte']}")


if __name__ == "__main__":
    main()
