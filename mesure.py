"""Note d'un modèle de brief — fichier INVIOLABLE : la boucle AutoResearch ne le modifie jamais (comme prepare.py chez
Karpathy). Seul Bertrand le change, à la main.

Pour chaque session qui a reçu un brief d'une version donnée, on regarde ce qu'elle a fait ENSUITE :
  premier_coup : son premier rapport après le brief est valide (pas de refus avant)            → 1, sinon 0
  sans_retour  : sa boîte, si elle en a une, a eu une grille verte du premier coup (pas de rouge) → 1, sinon 0
Note de la version = moyenne de tous ces 0/1 × 100. n = nombre de sessions qui ont rendu au moins un rapport.
"""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import noyau

N_MIN = 8  # en dessous, on ne compare pas deux versions


def noter(version):
    with noyau.db() as c:
        envois = c.execute("SELECT session_id, noeud, MIN(t) t FROM briefs WHERE version=? AND session_id IS NOT NULL "
                           "GROUP BY session_id", (version,)).fetchall()
        points, n = [], 0
        for e in envois:
            r = c.execute("SELECT valide FROM rapports WHERE session_id=? AND t>=? ORDER BY t LIMIT 1", (e["session_id"], e["t"])).fetchone()
            if not r:
                continue  # pas encore de rapport : la session ne compte pas
            n += 1
            points.append(r["valide"])
            if e["noeud"]:
                d = c.execute("SELECT detail FROM evenements WHERE quoi='dod' AND objet=? AND t>=? ORDER BY t LIMIT 1",
                              (e["noeud"], e["t"])).fetchone()
                if d:
                    points.append(1 if d["detail"].startswith("vert") else 0)
    return {"version": version, "n": n, "note": round(100 * sum(points) / len(points), 1) if points else None,
            "suffisant": n >= N_MIN}
