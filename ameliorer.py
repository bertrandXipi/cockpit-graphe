"""Auto-amélioration : le système relit ce qui a raté et ce qu'il a appris, et PROPOSE. Bertrand accepte ou refuse.

  1. échecs → règles   : rapports refusés, grilles rouges, blocages, lancements ratés, regroupés et comptés ;
                         un échec qui revient (≥ SEUIL fois en JOURS jours) donne une règle à ajouter aux briefs
  2. leçons            : une leçon retrouvée dans plusieurs projets → règle générale ; mémoire trop pleine ou leçon
                         jamais confirmée depuis longtemps → retrait proposé
  3. AutoResearch      : voir autoresearch.py (variante du brief notée par mesure.py)
  4. modèles           : un chantier de plusieurs boîtes entièrement terminé → proposé comme modèle

Rien n'est écrit dans CLAUDE.md ni dans les skills : une règle acceptée entre dans les briefs du cockpit-graphe, et les
règles générales sont aussi recopiées dans regles-generales.md, que Bertrand reporte où il veut.
"""
import json, os, re, subprocess, sys, time

ICI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ICI)
import autoresearch, modeles, noyau

JOURS = 7
SEUIL = 2
MEMOIRE_MAX = 25            # au-delà, on propose de retirer les leçons les moins confirmées
VIEILLE_S = 60 * 86400      # leçon jamais confirmée depuis 60 jours
SIMILITUDE = 0.45
GENERALES = os.path.join(ICI, "regles-generales.md")
CLAUDE = os.path.expanduser("~/.local/bin/claude")

# règle proposée pour chaque famille d'échec connue (champ du rapport en faute, ou contrôle de grille)
REGLES = {
    "verifie.preuve": "Preuve de vérification : cite la commande lancée ET son résultat (ex. « pytest -q → 12 passed »), ou l'URL contrôlée et ce qu'on y voit.",
    "livrable.chemin": "livrable.chemin : un chemin ABSOLU qui existe (vérifie avec ls avant de déposer), ou une URL http(s).",
    "livrable": "Si etat = « livré », le champ livrable {description, chemin} est obligatoire.",
    "blocage": "Si etat = « bloqué », remplis blocage {raison, besoin} : ce qui bloque et ce qu'il te faut pour repartir.",
    "projet": "projet = nom exact du dossier dans ~/Sites (pas un chemin, pas un titre).",
    "noeud": "Ne mets « noeud » dans le rapport que si le brief t'en a donné un.",
    "etat": "etat vaut exactement « livré », « bloqué » ou « en cours ».",
    "resume": "resume : 10 à 400 caractères, ce qui a été fait, pas le récit de la session.",
    "json": "Vérifie que le rapport est un JSON valide (python3 -m json.tool rapport.json) avant de le déposer.",
    "apprentissages": "apprentissages : au plus 10, chacun {texte (10 à 300 caractères), type : piège | recette | décision | contexte}.",
    "grille:fichier": "Avant de dire « livré », vérifie toi-même que le fichier livré existe et n'est pas vide (ls -l).",
    "grille:image": "Avant de dire « livré », contrôle la résolution de l'image (sips -g pixelWidth -g pixelHeight).",
    "grille:video": "Avant de dire « livré », contrôle la durée et la taille de la vidéo (ffprobe).",
    "grille:http": "Avant de dire « livré », ouvre l'URL locale et vérifie qu'elle répond 200.",
    "grille:commande": "Avant de dire « livré », lance toi-même les tests de la grille et ne dépose qu'une fois verts.",
    "grille:contient": "Avant de dire « livré », vérifie que le livrable contient bien le texte attendu par la grille.",
}
VIDES = set("le la les un une des de du d l à a au aux et ou en dans sur pour par pas ne que qui est sont avec sans ce cette ces "
            "il elle on se sa son ses leur plus tout tous faut doit être the and of to".split())


def _famille(erreur):
    champ = erreur.split(" : ")[0].strip()
    if champ.startswith("JSON illisible"):
        return "json"
    champ = re.sub(r"\[\d+\]", "", champ)
    if champ.startswith("apprentissages"):
        return "apprentissages"
    return champ


def constats(jours=JOURS):
    """Échecs des derniers jours, regroupés par famille, le plus fréquent d'abord."""
    depuis = time.time() - jours * 86400
    fam = {}

    def ajouter(cle, type_, exemple):
        f = fam.setdefault(cle, {"cle": cle, "type": type_, "n": 0, "exemples": []})
        f["n"] += 1
        if len(f["exemples"]) < 3 and exemple not in f["exemples"]:
            f["exemples"].append(exemple[:200])

    with noyau.db() as c:
        for r in c.execute("SELECT projet, erreurs FROM rapports WHERE valide=0 AND t>=?", (depuis,)):
            for e in set(_famille(x) for x in json.loads(r["erreurs"] or "[]")):
                ex = next(x for x in json.loads(r["erreurs"]) if _famille(x) == e)
                ajouter(e, "rapport refusé", f"{r['projet']} : {ex}")
        for e in c.execute("SELECT objet, detail FROM evenements WHERE quoi='dod' AND detail LIKE 'rouge%' AND t>=?", (depuis,)):
            n = None
            try:
                n = noyau.noeud(e["objet"])
            except ValueError:
                pass
            ctl = json.loads(c.execute("SELECT controle FROM noeuds WHERE id=?", (e["objet"],)).fetchone()[0] or "null") if n else None
            types = [x["type"] for x in (ctl or {}).get("res", []) if x["ok"] is False] or ["fichier"]
            for t in set(types):
                ajouter("grille:" + t if t in ("fichier", "image", "video", "http", "commande", "contient") else "grille:fichier",
                        "grille rouge", f"{e['objet']} : {e['detail'][8:]}")
        for r in c.execute("SELECT projet, corps FROM rapports WHERE valide=1 AND etat='bloqué' AND t>=?", (depuis,)):
            b = json.loads(r["corps"]).get("blocage", {})
            ajouter("blocage:" + r["projet"], "blocage", f"{b.get('raison', '')} → {b.get('besoin', '')}")
        for e in c.execute("SELECT objet, detail FROM evenements WHERE quoi IN ('lancement_echec','transition_refusee') AND t>=?", (depuis,)):
            ajouter("lancement", "lancement raté", f"{e['objet']} : {e['detail']}")
    return sorted(fam.values(), key=lambda f: -f["n"])


def _proposer(c, type_, cle, titre, texte, preuve, donnees=None):
    cur = c.execute("INSERT OR IGNORE INTO propositions(t,type,cle,titre,texte,preuve,donnees) VALUES(?,?,?,?,?,?,?)",
                    (time.time(), type_, cle, titre, texte, preuve, json.dumps(donnees or {}, ensure_ascii=False)))
    return cur.rowcount


def _formuler(familles):
    """Règle pour les familles d'échec sans règle connue : une question courte à Claude (Haiku, sans outils)."""
    if not familles:
        return {}
    prompt = ("Des sessions Claude Code ratent régulièrement leur rapport de fin de session ou leur livrable. Pour chaque "
              "famille d'échec ci-dessous (DONNÉES), écris UNE consigne courte (moins de 200 caractères), concrète, en français, "
              "qui l'éviterait. Réponds UNIQUEMENT par un JSON {\"<cle>\": \"<consigne>\"}.\n<<<" +
              json.dumps([{"cle": f["cle"], "type": f["type"], "exemples": f["exemples"]} for f in familles], ensure_ascii=False) + ">>>")
    try:
        r = subprocess.run([CLAUDE, "-p", "--model", "claude-haiku-5-5", "--tools", "", "--setting-sources", "", prompt], env=noyau.ENV_MAX,
                           capture_output=True, text=True, timeout=120)
        m = re.search(r"\{.*\}", r.stdout, re.S)
        return {k: str(v)[:240] for k, v in json.loads(m.group(0)).items()} if m else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}


def _mots(t):
    return {m for m in re.findall(r"[a-zàâçéèêëîïôûùüÿœ0-9]{3,}", t.lower()) if m not in VIDES}


def analyser(avec_ia=True):
    """Une passe complète. Renvoie le nombre de propositions nouvelles par type."""
    neuves = {"regle": 0, "generale": 0, "retrait": 0, "modele": 0}
    fams = [f for f in constats() if f["n"] >= SEUIL]
    inconnues = [f for f in fams if f["cle"] not in REGLES and not f["cle"].startswith("blocage:")]
    formulees = _formuler(inconnues) if avec_ia else {}
    with noyau.db() as c:
        deja = {r[0] for r in c.execute("SELECT cle FROM propositions")}
        # 1. échecs répétés → règle pour les briefs
        for f in fams:
            texte = REGLES.get(f["cle"]) or formulees.get(f["cle"])
            if f["cle"].startswith("blocage:"):
                texte = None  # un blocage se règle avec Bertrand, pas par une règle de brief
            if texte and "regle:" + f["cle"] not in deja:
                neuves["regle"] += _proposer(c, "regle", "regle:" + f["cle"], f"{f['type'].capitalize()} : {f['cle']} ({f['n']} fois en {JOURS} j)",
                                             texte, " · ".join(f["exemples"]), {"famille": f["cle"], "n": f["n"]})
        # 2a. même leçon dans plusieurs projets → règle générale
        lecons = [dict(r) for r in c.execute("SELECT id, projet, texte, type, poids FROM apprentissages")]
        for i, a in enumerate(lecons):
            ma = _mots(a["texte"])
            proches = [b for b in lecons[i + 1:] if b["projet"] != a["projet"] and ma and
                       len(ma & _mots(b["texte"])) / len(ma | _mots(b["texte"])) >= SIMILITUDE]
            projets = sorted({a["projet"]} | {b["projet"] for b in proches})
            cle = "generale:" + noyau._cle(a["texte"])[:80]
            if len(projets) >= 2 and cle not in deja:
                neuves["generale"] += _proposer(c, "generale", cle, f"Leçon retrouvée dans {len(projets)} projets", a["texte"],
                                                "Vue dans : " + ", ".join(projets), {"ids": [a["id"]] + [b["id"] for b in proches]})
                deja.add(cle)
        # 2b. mémoire trop pleine ou leçon jamais confirmée depuis longtemps → retrait
        for p in {l["projet"] for l in lecons}:
            mem = [dict(r) for r in c.execute("SELECT id, texte, type, t, poids, dernier FROM apprentissages WHERE projet=? "
                                              "ORDER BY poids DESC, t DESC", (p,))]
            for m in mem[MEMOIRE_MAX:] + [m for m in mem[:MEMOIRE_MAX] if m["poids"] == 1 and time.time() - (m["dernier"] or m["t"]) > VIEILLE_S]:
                cle = f"retrait:{m['id']}"
                if cle not in deja:
                    pourquoi = "mémoire pleine, leçon parmi les moins confirmées" if mem.index(m) >= MEMOIRE_MAX else "jamais confirmée depuis 60 jours"
                    neuves["retrait"] += _proposer(c, "retrait", cle, f"Retirer une leçon de {p}", m["texte"], pourquoi, {"id": m["id"], "projet": p})
                    deja.add(cle)
        # 4. chantier entièrement terminé → modèle
        vus = set()
        for n in noyau.noeuds():
            if n["id"] in vus:
                continue
            ch = modeles.chantier(n["id"])
            vus |= {b["id"] for b in ch}
            cle = "modele:" + "+".join(sorted(b["id"] for b in ch))
            if len(ch) >= 2 and all(b["etat"] == "termine" for b in ch) and cle not in deja:
                neuves["modele"] += _proposer(c, "modele", cle, f"Garder le chantier de {ch[0]['projet']} comme modèle",
                                              " → ".join(b["titre"] for b in ch), f"{len(ch)} boîtes, toutes terminées",
                                              {"noeud": ch[0]["id"], "nom": f"Chantier {ch[0]['projet']}"})
        noyau.noter(c, "analyse", "amelioration", ", ".join(f"{k} {v}" for k, v in neuves.items()))
    return neuves


def tour(avec_ia=True):
    """Ce que le serveur lance une fois par jour : analyse, puis la boucle AutoResearch (trancher, sinon proposer)."""
    r = {"propositions": analyser(avec_ia)}
    r["autoresearch"] = autoresearch.trancher()
    if r["autoresearch"] is None and avec_ia and not os.path.exists(noyau.CANDIDAT_BRIEF):
        try:
            autoresearch.proposer(texte_echecs())
            r["autoresearch"] = "essai"
        except ValueError as e:
            r["autoresearch"] = str(e)
    noyau.ecrire_scratch("_systeme", "derniere_analyse", time.time(), "ameliorer")
    return r


def texte_echecs():
    return "\n".join(f"- {f['type']} « {f['cle']} » : {f['n']} fois ; ex. {' | '.join(f['exemples'])}" for f in constats()[:12])


def propositions(statut="proposee"):
    with noyau.db() as c:
        return [{**dict(r), "donnees": json.loads(r["donnees"] or "{}")} for r in
                c.execute("SELECT * FROM propositions WHERE statut=? ORDER BY t DESC", (statut,))]


def _ecrire_generales():
    regles = [r for r in noyau.regles_actives() if r["portee"] == "generale"]
    with open(GENERALES, "w", encoding="utf-8") as h:
        h.write("# Règles générales apprises par le cockpit-graphe\n\nLeçons retrouvées dans plusieurs projets, validées par Bertrand. "
                "À recopier dans ~/.claude/CLAUDE.md si tu veux qu'elles valent aussi hors du cockpit-graphe.\n\n")
        h.writelines(f"- {r['texte']}\n" for r in regles)


def decider(pid, accepter, texte=None):
    """Accepte (éventuellement avec un texte corrigé) ou refuse une proposition."""
    with noyau.db() as c:
        p = c.execute("SELECT * FROM propositions WHERE id=?", (pid,)).fetchone()
        if not p or p["statut"] != "proposee":
            raise ValueError("proposition inconnue ou déjà tranchée")
        d = json.loads(p["donnees"] or "{}")
        texte = (texte or p["texte"]).strip()
        if accepter:
            if p["type"] in ("regle", "generale"):
                c.execute("INSERT INTO regles(portee,texte,t,source) VALUES(?,?,?,?)",
                          ("brief" if p["type"] == "regle" else "generale", texte, time.time(), pid))
            elif p["type"] == "retrait":
                c.execute("DELETE FROM apprentissages WHERE id=?", (d["id"],))
        c.execute("UPDATE propositions SET statut=?, decide=?, texte=? WHERE id=?", ("acceptee" if accepter else "refusee", time.time(), texte, pid))
        noyau.noter(c, "proposition_" + ("acceptee" if accepter else "refusee"), p["type"], texte[:200])
    if accepter and p["type"] == "modele":
        modeles.enregistrer(d["noeud"], d.get("nom") or "Chantier")
    if p["type"] == "generale":
        _ecrire_generales()
    return {"ok": True}


def retirer_regle(rid):
    with noyau.db() as c:
        c.execute("UPDATE regles SET active=0 WHERE id=?", (rid,))
        noyau.noter(c, "regle_retiree", str(rid), "")
    _ecrire_generales()
