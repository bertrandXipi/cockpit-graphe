"""Modèles de chantier : « delete everything, keep the graph ». Un chantier qui s'est bien enchaîné (boîtes reliées,
toutes terminées) est gardé comme modèle dans modeles/<nom>.json, puis recréé en un clic sur un autre projet."""
import json, os, re, sys, time

ICI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ICI)
import noyau

DOSSIER = os.path.join(ICI, "modeles")


def chantier(nid):
    """Les boîtes reliées à nid (dans un sens ou dans l'autre), dans l'ordre où elles s'enchaînent."""
    tous = {n["id"]: n for n in noyau.noeuds()}
    voisins = {i: set(n["entrees"]) for i, n in tous.items()}
    for i, n in tous.items():
        for e in n["entrees"]:
            voisins.setdefault(e, set()).add(i)
    vus, pile = set(), [nid]
    while pile:
        x = pile.pop()
        if x not in vus and x in tous:
            vus.add(x)
            pile += voisins.get(x, ())
    ordre, poses = [], set()
    while len(ordre) < len(vus):  # tri topologique : une boîte après ses entrées
        for i in sorted(vus - poses):
            if all(e in poses or e not in vus for e in tous[i]["entrees"]):
                ordre.append(tous[i]); poses.add(i)
                break
        else:
            break
    return ordre


def enregistrer(nid, nom):
    boites = chantier(nid)
    if len(boites) < 2:
        raise ValueError("un modèle, c'est au moins deux boîtes reliées")
    projet = boites[0]["projet"]
    x0 = min((b["x"] or 0) for b in boites); y0 = min((b["y"] or 0) for b in boites)
    cle = {b["id"]: re.sub(r"^" + re.escape(noyau._slug(b["projet"])) + "-", "", b["id"]) or b["id"] for b in boites}
    m = {"nom": nom.strip()[:60], "cree": time.time(), "origine": projet,
         "boites": [{"cle": cle[b["id"]], "titre": b["titre"], "consigne": b["consigne"].replace(projet, "{projet}"),
                     "sortie": b["sortie"], "jalons": b["jalons"], "dod": b["dod"], "enchainer": b.get("enchainer") or "demander",
                     "entrees": [cle[e] for e in b["entrees"] if e in cle],
                     "dx": (b["x"] or 0) - x0, "dy": (b["y"] or 0) - y0} for b in boites]}
    os.makedirs(DOSSIER, exist_ok=True)
    chemin = os.path.join(DOSSIER, noyau._slug(nom) + ".json")
    with open(chemin, "w", encoding="utf-8") as h:
        json.dump(m, h, ensure_ascii=False, indent=1)
    with noyau.db() as c:
        noyau.noter(c, "modele_enregistre", noyau._slug(nom), f"{len(boites)} boîtes, depuis {projet}")
    return m


def lister():
    out = []
    for f in sorted(os.listdir(DOSSIER)) if os.path.isdir(DOSSIER) else []:
        if f.endswith(".json"):
            with open(os.path.join(DOSSIER, f), encoding="utf-8") as h:
                m = json.load(h)
            out.append({"id": f[:-5], "nom": m["nom"], "origine": m["origine"], "boites": [b["titre"] for b in m["boites"]]})
    return out


def instancier(mid, projet, x=40, y=40):
    """Recrée les boîtes du modèle sur un projet (identifiants préfixés par le projet), flèches comprises."""
    chemin = os.path.join(DOSSIER, noyau._slug(mid) + ".json")
    if not os.path.isfile(chemin):
        raise ValueError("modèle inconnu")
    with open(chemin, encoding="utf-8") as h:
        m = json.load(h)
    connus = {n["id"] for n in noyau.noeuds()}
    ids = {}
    for b in m["boites"]:
        nid, i = noyau._slug(projet + "-" + b["cle"])[:56], 2
        while nid in connus or nid in ids.values():
            nid, i = f"{noyau._slug(projet + '-' + b['cle'])[:52]}-{i}", i + 1
        ids[b["cle"]] = nid
    for b in m["boites"]:  # déjà dans l'ordre d'enchaînement
        noyau.creer_noeud(b["titre"], projet, b["consigne"].replace("{projet}", projet), [ids[e] for e in b["entrees"]],
                          b["sortie"], b["jalons"], b["dod"], nid=ids[b["cle"]], x=x + b["dx"], y=y + b["dy"])
        if b["enchainer"] == "auto":
            noyau.regler_enchainement(ids[b["cle"]], "auto")
    with noyau.db() as c:
        noyau.noter(c, "modele_utilise", mid, f"{len(ids)} boîtes créées sur {projet}")
    return list(ids.values())
