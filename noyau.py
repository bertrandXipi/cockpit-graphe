"""Noyau du cockpit-graphe : rapports validés, graphe de tâches, mémoire, scratchpad, contrôles DoD, alertes.

Tout vit dans data/graphe.db (SQLite). Aucune dépendance hors bibliothèque standard.
  - rapports      : chaque rapport de fin de session déposé (valide ou refusé, avec les erreurs)
  - noeuds        : le graphe (consigne, entrées = dépendances, sortie attendue, jalons, DoD) et sa machine à états
  - apprentissages: la mémoire durable par projet, extraite des rapports
  - scratch       : variables clés par portée (« global » ou nom de projet)
  - evenements    : journal des transitions et des contrôles
"""
import datetime, hashlib, json, os, re, sqlite3, subprocess, time, urllib.parse, urllib.request

ICI = os.path.dirname(os.path.abspath(__file__))
SITES = os.path.realpath(os.path.expanduser("~/Sites"))
BASE = os.environ.get("GRAPHE_DB") or os.path.join(ICI, "data", "graphe.db")
SCHEMA = os.path.join(ICI, "schema", "rapport.schema.json")
MODELE_BRIEF = os.path.join(ICI, "modele-brief.md")              # seul texte que la boucle AutoResearch peut réécrire
CANDIDAT_BRIEF = os.path.join(ICI, "modele-brief.candidat.md")   # variante à l'essai (une sur deux des briefs envoyés)
# appels à Claude (claude -p) : toujours sur le forfait Max, jamais sur une clé API qui traînerait dans l'environnement
ENV_MAX = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")}
MEMOIRE_BRIEF = 15                                                # leçons les plus lourdes montrées dans un brief
WIP_MAX = 3
BLOQUE_LONG_S = 2 * 3600       # rapport « bloqué » plus vieux que ça → alerte
ATTENTE_LONGUE_S = 30 * 60     # session qui attend Bertrand depuis plus de 30 min → alerte

ETATS = ("en_attente", "pret", "actif", "a_valider", "termine", "bloque")
# machine à états : d'où on peut aller où. « termine » ne s'atteint QUE par le moteur DoD (verifier_noeud).
TRANSITIONS = {
    "en_attente": {"pret", "bloque"},
    "pret": {"actif", "bloque", "en_attente"},
    "actif": {"a_valider", "bloque", "pret"},
    "a_valider": {"termine", "actif", "bloque"},
    "bloque": {"pret", "actif"},
    "termine": {"actif"},  # réouverture explicite
}


# ---------- base ----------
def db():
    os.makedirs(os.path.dirname(BASE), exist_ok=True)
    c = sqlite3.connect(BASE, timeout=10)
    c.row_factory = sqlite3.Row
    c.executescript("""
    CREATE TABLE IF NOT EXISTS rapports(id INTEGER PRIMARY KEY, t REAL, projet TEXT, noeud TEXT, session_id TEXT,
        valide INTEGER, etat TEXT, verifie INTEGER, corps TEXT, erreurs TEXT, source TEXT);
    CREATE TABLE IF NOT EXISTS noeuds(id TEXT PRIMARY KEY, titre TEXT, projet TEXT, consigne TEXT, entrees TEXT,
        sortie TEXT, jalons TEXT, dod TEXT, etat TEXT, depuis REAL, session_id TEXT, livrable TEXT, controle TEXT, cree REAL);
    CREATE TABLE IF NOT EXISTS apprentissages(id INTEGER PRIMARY KEY, projet TEXT, texte TEXT, type TEXT, t REAL,
        rapport INTEGER, cle TEXT, UNIQUE(projet, cle));
    CREATE TABLE IF NOT EXISTS scratch(portee TEXT, cle TEXT, valeur TEXT, t REAL, par TEXT, PRIMARY KEY(portee, cle));
    CREATE TABLE IF NOT EXISTS evenements(id INTEGER PRIMARY KEY, t REAL, quoi TEXT, objet TEXT, detail TEXT);
    CREATE TABLE IF NOT EXISTS regles(id INTEGER PRIMARY KEY, portee TEXT, texte TEXT, t REAL, source INTEGER, active INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS propositions(id INTEGER PRIMARY KEY, t REAL, type TEXT, cle TEXT UNIQUE, titre TEXT, texte TEXT,
        preuve TEXT, donnees TEXT, statut TEXT DEFAULT 'proposee', decide REAL);
    CREATE TABLE IF NOT EXISTS briefs(id INTEGER PRIMARY KEY, t REAL, session_id TEXT, noeud TEXT, projet TEXT, version TEXT);
    """)
    colonnes = {r[1] for r in c.execute("PRAGMA table_info(noeuds)")}
    for col, typ in (("x", "REAL"), ("y", "REAL"),  # position de la boîte sur la toile (vide = placement automatique)
                     ("enchainer", "TEXT"),          # « auto » : lancée seule quand ses entrées sont terminées ; sinon on demande
                     ("declenche", "REAL")):         # dernier lancement (brief envoyé ou session ouverte)
        if col not in colonnes:
            c.execute(f"ALTER TABLE noeuds ADD COLUMN {col} {typ}")
    if "poids" not in {r[1] for r in c.execute("PRAGMA table_info(apprentissages)")}:
        c.execute("ALTER TABLE apprentissages ADD COLUMN poids INTEGER DEFAULT 1")  # +1 chaque fois qu'une session la redit
        c.execute("ALTER TABLE apprentissages ADD COLUMN dernier REAL")
    return c


def noter(c, quoi, objet, detail=""):
    c.execute("INSERT INTO evenements(t,quoi,objet,detail) VALUES(?,?,?,?)", (time.time(), quoi, objet, str(detail)[:1000]))


# ---------- validation par le schéma (sous-ensemble JSON Schema utilisé par schema/rapport.schema.json) ----------
TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "number": (int, float), "integer": int}


def _type_ok(v, t):
    if isinstance(t, list):
        return any(_type_ok(v, x) for x in t)
    if t in ("number", "integer") and isinstance(v, bool):
        return False
    return isinstance(v, TYPES[t])


def _valider(v, s, chemin, err):
    ou = chemin or "(racine)"
    if "const" in s and v != s["const"]:
        err.append(f"{ou} : doit valoir {json.dumps(s['const'], ensure_ascii=False)}")
        return
    if "enum" in s and v not in s["enum"]:
        err.append(f"{ou} : valeur {json.dumps(v, ensure_ascii=False)} refusée, choisir parmi {', '.join(map(str, s['enum']))}")
        return
    if "type" in s and not _type_ok(v, s["type"]):
        err.append(f"{ou} : type attendu {s['type']}, reçu {type(v).__name__}")
        return
    if isinstance(v, str):
        if len(v.strip()) < s.get("minLength", 0):
            err.append(f"{ou} : trop court (minimum {s['minLength']} caractères)")
        if len(v) > s.get("maxLength", 10 ** 9):
            err.append(f"{ou} : trop long (maximum {s['maxLength']} caractères)")
        if "pattern" in s and not re.search(s["pattern"], v):
            err.append(f"{ou} : format invalide (motif {s['pattern']})")
    if isinstance(v, list):
        if len(v) > s.get("maxItems", 10 ** 9):
            err.append(f"{ou} : {len(v)} éléments, maximum {s['maxItems']}")
        for i, x in enumerate(v):
            _valider(x, s.get("items", {}), f"{chemin}[{i}]", err)
    if isinstance(v, dict):
        for r in s.get("required", []):
            if r not in v:
                err.append(f"{chemin + '.' if chemin else ''}{r} : champ obligatoire manquant")
        if len(v) > s.get("maxProperties", 10 ** 9):
            err.append(f"{ou} : {len(v)} clés, maximum {s['maxProperties']}")
        props, extra = s.get("properties", {}), s.get("additionalProperties", True)
        for k, x in v.items():
            sous = f"{chemin}.{k}" if chemin else k
            if k in props:
                _valider(x, props[k], sous, err)
            elif extra is False:
                err.append(f"{sous} : champ inconnu (champs permis : {', '.join(props)})")
            elif isinstance(extra, dict):
                _valider(x, extra, sous, err)
    for sous_s in s.get("allOf", []):
        if "if" in sous_s:
            essai = []
            _valider(v, sous_s["if"], chemin, essai)
            if not essai and "then" in sous_s:
                n = len(err)
                _valider(v, sous_s["then"], chemin, err)
                if len(err) > n and isinstance(v, dict) and "etat" in v:
                    err[n:] = [e + f" (exigé quand etat = « {v['etat']} »)" for e in err[n:]]
        else:
            _valider(v, sous_s, chemin, err)


def valider_rapport(r):
    """Liste des erreurs en français (vide = valide). Schéma d'abord, puis contrôles qui touchent le disque."""
    with open(SCHEMA, encoding="utf-8") as h:
        schema = json.load(h)
    err = []
    _valider(r, schema, "", err)
    if err or not isinstance(r, dict):
        return err
    if not os.path.isdir(os.path.join(SITES, r["projet"])):
        err.append(f"projet : ~/Sites/{r['projet']} n'existe pas (mettre le nom exact du dossier)")
    v = r["verifie"]
    if v["fait"] and len(v["preuve"].strip()) < 10:
        err.append("verifie.preuve : obligatoire quand verifie.fait = true (commande lancée et résultat, capture, URL contrôlée)")
    liv = r.get("livrable")
    if liv and not liv["chemin"].startswith(("http://", "https://")):
        p = os.path.expanduser(liv["chemin"])
        if not os.path.isabs(p):
            err.append("livrable.chemin : chemin absolu attendu (ou URL http/https)")
        elif not os.path.exists(p):
            err.append(f"livrable.chemin : {liv['chemin']} n'existe pas sur le disque")
    if r.get("noeud"):
        with db() as c:
            if not c.execute("SELECT 1 FROM noeuds WHERE id=?", (r["noeud"],)).fetchone():
                err.append(f"noeud : « {r['noeud']} » n'existe pas dans le graphe (l'enlever ou corriger)")
    return err


def message_correction(erreurs, projet=""):
    return ("[cockpit-graphe] Ton rapport de fin de session" + (f" ({projet})" if projet else "") + " est REFUSÉ, "
            f"{len(erreurs)} erreur(s) :\n- " + "\n- ".join(erreurs) +
            f"\nCorrige-le puis redépose-le : python3 {ICI}/graphe.py deposer <fichier.json> "
            f"(schéma : {SCHEMA}).")


# ---------- dépôt d'un rapport ----------
def _cle(texte):
    return re.sub(r"[^a-z0-9àâçéèêëîïôûùüÿœ]+", " ", texte.lower()).strip()[:200]


def deposer(r, source="cli"):
    """Valide, enregistre, extrait la mémoire et fait avancer le nœud. → {valide, erreurs, id, message}."""
    if isinstance(r, str):
        try:
            r = json.loads(r)
        except ValueError as e:
            return {"valide": False, "erreurs": [f"JSON illisible : {e}"], "message": message_correction([f"JSON illisible : {e}"])}
    erreurs = valider_rapport(r)
    projet = r.get("projet", "") if isinstance(r, dict) else ""
    with db() as c:
        corps = json.dumps(r, ensure_ascii=False)[:20000]
        deja = c.execute("SELECT id FROM rapports WHERE projet=? AND valide=1 AND corps=? AND t>?", (projet, corps, time.time() - 86400)).fetchone()
        if deja and not erreurs:  # même rapport déposé deux fois (fichier relevé + commande) : on ne le compte qu'une fois
            return {"valide": True, "id": deja[0], "erreurs": [], "apprentissages_nouveaux": 0, "noeud": None,
                    "message": f"[cockpit-graphe] Rapport déjà enregistré (n° {deja[0]})."}
        cur = c.execute("INSERT INTO rapports(t,projet,noeud,session_id,valide,etat,verifie,corps,erreurs,source) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (time.time(), str(projet)[:80], (r.get("noeud") if isinstance(r, dict) else None),
                         (r.get("session_id") if isinstance(r, dict) else None), 0 if erreurs else 1,
                         (r.get("etat") if isinstance(r, dict) else None),
                         1 if isinstance(r, dict) and isinstance(r.get("verifie"), dict) and r["verifie"].get("fait") is True else 0,
                         json.dumps(r, ensure_ascii=False)[:20000], json.dumps(erreurs, ensure_ascii=False), source))
        rid = cur.lastrowid
        if erreurs:
            noter(c, "rapport_refuse", projet, "; ".join(erreurs))
            return {"valide": False, "id": rid, "erreurs": erreurs, "message": message_correction(erreurs, projet)}
        nouveaux = 0
        for a in r.get("apprentissages", []):
            k = _cle(a["texte"])
            cur = c.execute("INSERT OR IGNORE INTO apprentissages(projet,texte,type,t,rapport,cle,poids,dernier) VALUES(?,?,?,?,?,?,1,?)",
                            (projet, a["texte"].strip(), a["type"], time.time(), rid, k, time.time()))
            if not cur.rowcount:  # leçon redite par une autre session : elle pèse plus lourd
                c.execute("UPDATE apprentissages SET poids=poids+1, dernier=? WHERE projet=? AND cle=?", (time.time(), projet, k))
            nouveaux += cur.rowcount
        for k, v in (r.get("scratchpad") or {}).items():
            c.execute("INSERT OR REPLACE INTO scratch VALUES(?,?,?,?,?)", (projet, k[:80], json.dumps(v, ensure_ascii=False), time.time(), f"rapport {rid}"))
        noter(c, "rapport_valide", projet, f"{r['etat']} · vérifié={r['verifie']['fait']} · {nouveaux} apprentissage(s)")
    if not r.get("noeud") and r.get("session_id"):
        with db() as c:
            lie = c.execute("SELECT id FROM noeuds WHERE session_id=? AND etat NOT IN ('termine')", (r["session_id"],)).fetchone()
        if lie:
            r = {**r, "noeud": lie[0]}
    suite = avancer_noeud(r, rid) if r.get("noeud") else None
    return {"valide": True, "id": rid, "erreurs": [], "apprentissages_nouveaux": nouveaux, "noeud": suite,
            "message": f"[cockpit-graphe] Rapport accepté (n° {rid}). {nouveaux} apprentissage(s) ajouté(s) à la mémoire de {projet}."}


# ---------- graphe et machine à états ----------
def _slug(t):
    import unicodedata  # « Écrire » → « ecrire », pas « crire »
    s = re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", t.lower()).encode("ascii", "ignore").decode()).strip("-")
    return s[:60] or "noeud"


def _ligne(n):
    d = dict(n)
    for k in ("entrees", "jalons", "dod", "controle"):
        d[k] = json.loads(d[k]) if d.get(k) else ([] if k != "controle" else None)
    return d


def noeuds():
    with db() as c:
        return [_ligne(n) for n in c.execute("SELECT * FROM noeuds ORDER BY cree")]


def noeud(nid):
    with db() as c:
        n = c.execute("SELECT * FROM noeuds WHERE id=?", (nid,)).fetchone()
    if not n:
        raise ValueError(f"nœud inconnu : {nid}")
    return _ligne(n)


def creer_noeud(titre, projet, consigne, entrees=(), sortie="", jalons=(), dod=(), nid=None, session_id=None, x=None, y=None):
    if not os.path.isdir(os.path.join(SITES, projet)):
        raise ValueError(f"~/Sites/{projet} n'existe pas")
    nid = nid or _slug(titre)
    dod = list(dod) or [{"type": "fichier", "chemin": "{livrable}"}]  # sans grille, une boîte ne pourrait jamais être terminée
    with db() as c:
        connus = {r[0] for r in c.execute("SELECT id FROM noeuds")}
        base, i = nid, 2
        while nid in connus and session_id is not None:  # boîte créée depuis une session : on numérote plutôt que refuser
            nid, i = f"{base[:56]}-{i}", i + 1
        if nid in connus:
            raise ValueError(f"le nœud {nid} existe déjà")
        manquants = [e for e in entrees if e not in connus]
        if manquants:
            raise ValueError("entrées inconnues : " + ", ".join(manquants))
        for d in dod:
            if d.get("type") not in CONTROLES:
                raise ValueError(f"contrôle DoD inconnu : {d.get('type')} (permis : {', '.join(CONTROLES)})")
        c.execute("INSERT INTO noeuds(id,titre,projet,consigne,entrees,sortie,jalons,dod,etat,depuis,session_id,livrable,controle,cree,x,y) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (nid, titre, projet, consigne, json.dumps(list(entrees)), sortie, json.dumps(list(jalons), ensure_ascii=False),
                   json.dumps(list(dod), ensure_ascii=False), "en_attente", time.time(), session_id, None, None, time.time(), x, y))
        noter(c, "noeud_cree", nid, titre)
    propager()
    return noeud(nid)


def _amont(nid, tous):
    """Tous les nœuds dont nid dépend, directement ou non."""
    vus, pile = set(), list(tous[nid]["entrees"])
    while pile:
        e = pile.pop()
        if e not in vus and e in tous:
            vus.add(e)
            pile += tous[e]["entrees"]
    return vus


def lier(source, cible):
    """Flèche source → cible : la cible attend la fin de la source. Refuse les boucles."""
    tous = {n["id"]: n for n in noeuds()}
    if source not in tous or cible not in tous:
        raise ValueError("nœud inconnu")
    if source == cible or cible in _amont(source, tous) | {source}:
        raise ValueError("ce lien ferait une boucle : une tâche ne peut pas s'attendre elle-même")
    if source in tous[cible]["entrees"]:
        return tous[cible]
    if tous[cible]["etat"] in ("actif", "a_valider", "termine") and tous[source]["etat"] != "termine":
        raise ValueError(f"« {tous[cible]['titre']} » est déjà {tous[cible]['etat'].replace('_', ' ')} : on ne lui ajoute pas une tâche à attendre")
    with db() as c:
        c.execute("UPDATE noeuds SET entrees=? WHERE id=?", (json.dumps(tous[cible]["entrees"] + [source]), cible))
        noter(c, "lien", cible, f"{source} → {cible}")
    propager()
    return noeud(cible)


def delier(source, cible):
    n = noeud(cible)
    with db() as c:
        c.execute("UPDATE noeuds SET entrees=? WHERE id=?", (json.dumps([e for e in n["entrees"] if e != source]), cible))
        noter(c, "lien_retire", cible, f"{source} → {cible}")
    propager()
    return noeud(cible)


def placer(nid, x, y):
    with db() as c:
        c.execute("UPDATE noeuds SET x=?, y=? WHERE id=?", (None if x is None else float(x), None if y is None else float(y), nid))


def regler_enchainement(nid, mode):
    if mode not in ("auto", "demander"):
        raise ValueError("mode : auto ou demander")
    noeud(nid)
    with db() as c:
        c.execute("UPDATE noeuds SET enchainer=? WHERE id=?", (mode, nid))
        noter(c, "enchainement", nid, mode)


def marquer_lance(nid, detail):
    with db() as c:
        c.execute("UPDATE noeuds SET declenche=? WHERE id=?", (time.time(), nid))
        noter(c, "lancement", nid, detail)


def a_lancer():
    """Boîtes prêtes qui n'ont pas encore été lancées depuis qu'elles sont prêtes."""
    return [n for n in noeuds() if n["etat"] == "pret" and not (n.get("declenche") and n["declenche"] >= (n["depuis"] or 0))]


def attacher(nid, session_id):
    """Relie une boîte à une session Claude Code (ou la détache avec None)."""
    noeud(nid)
    with db() as c:
        c.execute("UPDATE noeuds SET session_id=? WHERE id=?", (session_id, nid))
        noter(c, "session_attachee" if session_id else "session_detachee", nid, session_id or "")


def supprimer_noeud(nid):
    with db() as c:
        for n in map(_ligne, c.execute("SELECT * FROM noeuds").fetchall()):  # les flèches qui partaient de lui disparaissent
            if nid in n["entrees"]:
                c.execute("UPDATE noeuds SET entrees=? WHERE id=?", (json.dumps([e for e in n["entrees"] if e != nid]), n["id"]))
        c.execute("DELETE FROM noeuds WHERE id=?", (nid,))
        noter(c, "noeud_supprime", nid)
    propager()


def changer_etat(nid, cible, raison="", forcer_wip=False):
    n = noeud(nid)
    if cible == n["etat"]:
        return n
    if cible == "termine":
        raise ValueError("« terminé » ne s'obtient que par le moteur DoD (bouton Vérifier)")
    if cible not in TRANSITIONS.get(n["etat"], ()):
        raise ValueError(f"transition interdite : {n['etat']} → {cible}")
    if cible in ("pret", "actif"):
        attente = [e for e in n["entrees"] if noeud(e)["etat"] != "termine"]
        if attente:
            raise ValueError("dépendances non terminées : " + ", ".join(attente))
    if cible == "actif" and not forcer_wip:
        actifs = sum(x["etat"] == "actif" for x in noeuds())
        if actifs >= WIP_MAX:
            raise ValueError(f"WIP plein : {actifs}/{WIP_MAX} nœuds actifs. Termine ou bloque un nœud d'abord.")
    with db() as c:
        c.execute("UPDATE noeuds SET etat=?, depuis=? WHERE id=?", (cible, time.time(), nid))
        noter(c, "transition", nid, f"{n['etat']} → {cible}" + (f" · {raison}" if raison else ""))
    propager()
    return noeud(nid)


def propager():
    """en_attente → pret quand toutes les entrées sont terminées ; pret → en_attente si une entrée est rouverte."""
    with db() as c:
        tous = {n["id"]: _ligne(n) for n in c.execute("SELECT * FROM noeuds")}
        for n in tous.values():
            ok = all(tous.get(e, {}).get("etat") == "termine" for e in n["entrees"])
            if n["etat"] == "en_attente" and ok:
                c.execute("UPDATE noeuds SET etat='pret', depuis=? WHERE id=?", (time.time(), n["id"]))
                noter(c, "transition", n["id"], "en_attente → pret (entrées terminées)")
            elif n["etat"] == "pret" and not ok:
                c.execute("UPDATE noeuds SET etat='en_attente', depuis=? WHERE id=?", (time.time(), n["id"]))
                noter(c, "transition", n["id"], "pret → en_attente (une entrée n'est plus terminée)")


def avancer_noeud(r, rid):
    """Un rapport valide fait bouger son nœud : livré → à valider (+ DoD auto), bloqué → bloqué."""
    n = noeud(r["noeud"])
    with db() as c:
        if r.get("session_id"):
            c.execute("UPDATE noeuds SET session_id=? WHERE id=?", (r["session_id"], n["id"]))
        if r.get("livrable"):
            c.execute("UPDATE noeuds SET livrable=? WHERE id=?", (r["livrable"]["chemin"], n["id"]))
    try:
        if r["etat"] == "livré":
            if n["etat"] in ("pret", "bloque"):
                changer_etat(n["id"], "actif", "rapport livré", forcer_wip=True)
            if noeud(n["id"])["etat"] in ("actif",):
                changer_etat(n["id"], "a_valider", f"rapport {rid}")
            if noeud(n["id"])["etat"] == "a_valider":
                verifier_noeud(n["id"], commandes=False)
        elif r["etat"] == "bloqué" and n["etat"] in TRANSITIONS and "bloque" in TRANSITIONS[n["etat"]]:
            changer_etat(n["id"], "bloque", r["blocage"]["raison"])
    except ValueError as e:
        with db() as c:
            noter(c, "transition_refusee", n["id"], str(e))
    return noeud(n["id"])["etat"]


# ---------- moteur DoD ----------
def _chemin(p, n):
    p = (p or "{livrable}").replace("{livrable}", n.get("livrable") or "").replace("{projet}", os.path.join(SITES, n["projet"]))
    return os.path.expanduser(p)


def c_fichier(d, n):
    p = _chemin(d.get("chemin"), n)
    if not os.path.exists(p):
        return False, f"{p} absent"
    taille = os.path.getsize(p) if os.path.isfile(p) else sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(p) for f in fs)
    if taille < int(d.get("taille_min", 1)):
        return False, f"{p} : {taille} octets < {d.get('taille_min', 1)}"
    return True, f"{p} : {taille} octets"


def c_contient(d, n):
    p = _chemin(d.get("chemin"), n)
    try:
        with open(p, encoding="utf-8", errors="replace") as h:
            texte = h.read()
    except OSError:
        return False, f"{p} illisible"
    return (d["texte"] in texte), f"« {d['texte'][:40]} » {'trouvé' if d['texte'] in texte else 'absent'} dans {os.path.basename(p)}"


def c_json(d, n):
    p = _chemin(d.get("chemin"), n)
    try:
        with open(p, encoding="utf-8") as h:
            obj = json.load(h)
    except (OSError, ValueError) as e:
        return False, f"{p} : JSON invalide ({e})"
    manquent = [k for k in d.get("cles", []) if not (isinstance(obj, dict) and k in obj)]
    return (not manquent), ("clés manquantes : " + ", ".join(manquent)) if manquent else f"{os.path.basename(p)} : JSON valide"


def c_image(d, n):
    p = _chemin(d.get("chemin"), n)
    r = subprocess.run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", p], capture_output=True, text=True, timeout=20)
    w = re.search(r"pixelWidth: (\d+)", r.stdout)
    h = re.search(r"pixelHeight: (\d+)", r.stdout)
    if not (w and h):
        return False, f"{p} : pas une image lisible"
    w, h = int(w.group(1)), int(h.group(1))
    ok = w >= int(d.get("largeur_min", 0)) and h >= int(d.get("hauteur_min", 0))
    return ok, f"{w}×{h} px (minimum {d.get('largeur_min', 0)}×{d.get('hauteur_min', 0)})"


def c_video(d, n):
    p = _chemin(d.get("chemin"), n)
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height:format=duration",
                        "-of", "json", p], capture_output=True, text=True, timeout=30)
    try:
        info = json.loads(r.stdout)
        duree = float(info["format"]["duration"])
        w, h = info["streams"][0]["width"], info["streams"][0]["height"]
    except (ValueError, KeyError, IndexError):
        return False, f"{p} : vidéo illisible"
    ok = float(d.get("duree_min", 0)) <= duree <= float(d.get("duree_max", 1e9)) and h >= int(d.get("hauteur_min", 0))
    return ok, f"{duree:.1f} s, {w}×{h} (attendu {d.get('duree_min', 0)}–{d.get('duree_max', '∞')} s, hauteur ≥ {d.get('hauteur_min', 0)})"


def c_http(d, n):
    url = d["url"].replace("{livrable}", n.get("livrable") or "")
    if urllib.parse.urlsplit(url).hostname not in ("127.0.0.1", "localhost"):
        return False, "contrôle http limité à 127.0.0.1 / localhost"
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    except OSError as e:
        return False, f"{url} injoignable ({e})"
    return code == int(d.get("code", 200)), f"{url} → HTTP {code}"


def c_commande(d, n, commandes=True):
    if not commandes:
        return None, "commande : lancée seulement au clic sur « Vérifier »"
    cwd = _chemin(d.get("cwd") or "{projet}", n)
    try:
        r = subprocess.run(d["cmd"], shell=True, cwd=cwd, capture_output=True, text=True, timeout=int(d.get("timeout", 300)))
    except subprocess.TimeoutExpired:
        return False, f"« {d['cmd']} » : délai dépassé"
    fin = (r.stdout + r.stderr).strip().splitlines()[-3:]
    return r.returncode == 0, f"« {d['cmd']} » → code {r.returncode} · " + " / ".join(fin)[:300]


CONTROLES = {"fichier": c_fichier, "contient": c_contient, "json": c_json, "image": c_image, "video": c_video,
             "http": c_http, "commande": c_commande}


def controler(dod, n, commandes=True):
    res = []
    for d in dod:
        f = CONTROLES[d["type"]]
        try:
            ok, detail = f(d, n, commandes) if d["type"] == "commande" else f(d, n)
        except Exception as e:  # un contrôle cassé ne doit pas valider : il échoue
            ok, detail = False, f"erreur du contrôle : {e}"
        res.append({"type": d["type"], "ok": ok, "detail": detail})
    return res


def verifier_noeud(nid, commandes=True):
    """Lance la grille DoD. Tout vert (et au moins un contrôle) → terminé ; un rouge → retour en actif.
    Contrôle en attente (commande non lancée) → reste à valider."""
    n = noeud(nid)
    if n["etat"] != "a_valider":
        raise ValueError(f"le nœud est « {n['etat']} » : seul un nœud « à valider » passe la DoD")
    res = controler(n["dod"], n, commandes)
    if not n.get("livrable"):
        res.insert(0, {"type": "livrable", "ok": False, "detail": "aucun livrable déclaré par un rapport"})
    if not res:
        res = [{"type": "dod", "ok": False, "detail": "aucun contrôle défini : impossible de valider"}]
    bilan = "vert" if all(x["ok"] is True for x in res) else ("rouge" if any(x["ok"] is False for x in res) else "attente")
    with db() as c:
        c.execute("UPDATE noeuds SET controle=? WHERE id=?", (json.dumps({"t": time.time(), "bilan": bilan, "res": res}, ensure_ascii=False), nid))
        noter(c, "dod", nid, f"{bilan} · " + " | ".join(x["detail"] for x in res)[:800])
        if bilan == "vert":
            c.execute("UPDATE noeuds SET etat='termine', depuis=? WHERE id=?", (time.time(), nid))
            noter(c, "transition", nid, "a_valider → termine (DoD verte)")
        elif bilan == "rouge":
            c.execute("UPDATE noeuds SET etat='actif', depuis=? WHERE id=?", (time.time(), nid))
            noter(c, "transition", nid, "a_valider → actif (DoD rouge)")
    propager()
    return {"bilan": bilan, "res": res, "etat": noeud(nid)["etat"]}


# ---------- mémoire et scratchpad ----------
def memoire(projet, n=40):
    """Leçons du projet, les plus lourdes (redites par plusieurs sessions) puis les plus récentes d'abord."""
    with db() as c:
        return [dict(r) for r in c.execute("SELECT id,texte,type,t,rapport,poids FROM apprentissages WHERE projet=? "
                                           "ORDER BY poids DESC, t DESC LIMIT ?", (projet, n))]


def regles_actives():
    with db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM regles WHERE active=1 ORDER BY portee, t")]


def version_brief(chemin):
    with open(chemin, encoding="utf-8") as h:
        return hashlib.sha1(h.read().encode()).hexdigest()[:8]


def choisir_modele(cle):
    """Champion, ou candidat une fois sur deux (tirage stable par session/nœud) quand une variante est à l'essai."""
    if os.path.exists(CANDIDAT_BRIEF) and int(hashlib.sha1(cle.encode()).hexdigest(), 16) % 2:
        return CANDIDAT_BRIEF
    return MODELE_BRIEF


def noter_brief(session_id, nid, projet, version):
    with db() as c:
        c.execute("INSERT INTO briefs(t,session_id,noeud,projet,version) VALUES(?,?,?,?,?)", (time.time(), session_id, nid, projet, version))


def scratch(portee):
    with db() as c:
        return {r["cle"]: json.loads(r["valeur"]) for r in c.execute("SELECT * FROM scratch WHERE portee=? ORDER BY cle", (portee,))}


def ecrire_scratch(portee, cle, valeur, par="cli"):
    with db() as c:
        c.execute("INSERT OR REPLACE INTO scratch VALUES(?,?,?,?,?)", (portee, cle[:80], json.dumps(valeur, ensure_ascii=False), time.time(), par))


def historique(projet, n=30):
    with db() as c:
        rows = c.execute("SELECT * FROM rapports WHERE projet=? ORDER BY t DESC LIMIT ?", (projet, n)).fetchall()
    return [{**dict(r), "corps": json.loads(r["corps"]) if r["corps"] else None, "erreurs": json.loads(r["erreurs"] or "[]")} for r in rows]


def rapports_par_noeud():
    """Dernier rapport valide de chaque nœud (rapports qui portent un champ « noeud »)."""
    with db() as c:
        rows = c.execute("SELECT r.* FROM rapports r JOIN (SELECT noeud, MAX(t) mt FROM rapports WHERE valide=1 AND noeud IS NOT NULL "
                         "GROUP BY noeud) d ON r.noeud=d.noeud AND r.t=d.mt WHERE r.valide=1").fetchall()
    return {r["noeud"]: {"t": r["t"], "etat": r["etat"], "verifie": bool(r["verifie"]), "resume": json.loads(r["corps"])["resume"]} for r in rows}


def derniers_rapports():
    """Dernier rapport VALIDE de chaque projet."""
    with db() as c:
        rows = c.execute("SELECT r.* FROM rapports r JOIN (SELECT projet, MAX(t) mt FROM rapports WHERE valide=1 GROUP BY projet) d "
                         "ON r.projet=d.projet AND r.t=d.mt WHERE r.valide=1").fetchall()
    return {r["projet"]: {**dict(r), "corps": json.loads(r["corps"])} for r in rows}


def brief(nid=None, projet=None, cle=None, avec_version=False):
    """Le texte qu'on donne à une session : consigne du nœud, entrées, mémoire du projet, règles apprises, scratchpad,
    puis la consigne de fin tirée du modèle de brief (champion ou candidat à l'essai). cle = tirage du modèle."""
    n = noeud(nid) if nid else None
    projet = n["projet"] if n else projet
    lignes = []
    if n:
        lignes += [f"# Nœud « {n['titre']} » ({n['id']}) — projet {projet}", "", n["consigne"], ""]
        for e in n["entrees"]:
            x = noeud(e)
            lignes.append(f"- Entrée {x['id']} : {x['titre']} → livrable {x.get('livrable') or '(aucun)'}")
        if n["sortie"]:
            lignes.append(f"- Sortie attendue : {n['sortie']}")
        for j in n["jalons"]:
            lignes.append(f"- Jalon : {j}")
        if n["dod"]:
            lignes.append("- Definition of Done (contrôlée automatiquement) : " + "; ".join(json.dumps(d, ensure_ascii=False) for d in n["dod"]))
    mem = memoire(projet, 500)
    lignes += ["", f"## Mémoire du projet {projet} ({len(mem)} apprentissage(s), les plus confirmés d'abord)"]
    lignes += [f"- [{m['type']}] {m['texte']}" + (f" (confirmé {m['poids']}×)" if m["poids"] > 1 else "") for m in mem[:MEMOIRE_BRIEF]] or ["- (vide)"]
    if len(mem) > MEMOIRE_BRIEF:
        lignes.append(f"- … {len(mem) - MEMOIRE_BRIEF} autres : python3 {ICI}/graphe.py memoire {projet}")
    regles = regles_actives()
    if regles:
        lignes += ["", "## Règles apprises (tirées des échecs passés, validées par Bertrand)"] + [f"- {r['texte']}" for r in regles]
    sp = {**scratch("global"), **scratch(projet)}
    if sp:
        lignes += ["", "## Scratchpad (variables clés)"] + [f"- {k} = {json.dumps(v, ensure_ascii=False)}" for k, v in sp.items()]
    modele = choisir_modele(cle or nid or projet or "")
    with open(modele, encoding="utf-8") as h:
        fin = h.read()
    ligne_noeud = f"(mets \"noeud\": \"{n['id']}\" dans le rapport : c'est lui qui fait avancer la boîte et débloque la suite)" if n else ""
    fin = fin.replace("{ligne_noeud}\n", ligne_noeud + "\n" if ligne_noeud else "").replace("{ligne_noeud}", ligne_noeud)
    fin = fin.replace("{schema}", SCHEMA).replace("{graphe}", os.path.join(ICI, "graphe.py"))
    texte = "\n".join(lignes) + "\n\n" + fin.strip()
    return (texte, version_brief(modele)) if avec_version else texte


# ---------- détection d'états ----------
def alertes(sessions=None, maintenant=None):
    maintenant = maintenant or time.time()
    out = []
    vivantes = [s for s in (sessions or []) if s.get("etat") not in ("inactive",)]
    par_projet = {}
    for s in vivantes:
        par_projet.setdefault(s.get("projet"), []).append(s)
    for p, ss in par_projet.items():
        if len(ss) > 1 and p not in ("Sites",):
            out.append({"type": "doublon", "projet": p, "texte": f"{len(ss)} sessions sur le même projet : " + ", ".join(s.get("nom", "?") for s in ss)})
    for s in vivantes:
        if s.get("etat") == "a_toi" and s.get("depuis") is not None and maintenant - s["depuis"] > ATTENTE_LONGUE_S:
            out.append({"type": "attente", "projet": s.get("projet"), "texte": f"{s.get('nom')} attend ta réponse depuis {int((maintenant - s['depuis']) // 60)} min"})
    for p, r in derniers_rapports().items():
        age = maintenant - r["t"]
        if r["etat"] == "bloqué" and age > BLOQUE_LONG_S:
            out.append({"type": "bloque", "projet": p, "texte": f"bloqué depuis {int(age // 3600)} h : {r['corps'].get('blocage', {}).get('raison', '')}"})
        if r["etat"] == "livré" and not r["verifie"]:
            out.append({"type": "non_verifie", "projet": p, "texte": f"livré sans vérification : {r['corps'].get('livrable', {}).get('chemin', '')}"})
    tous = {n["id"]: n for n in noeuds()}
    actifs = [n for n in tous.values() if n["etat"] == "actif"]
    if len(actifs) > WIP_MAX:
        out.append({"type": "wip", "projet": "", "texte": f"WIP dépassé : {len(actifs)} nœuds actifs pour {WIP_MAX} permis"})
    with db() as c:  # session ouverte par une boîte qui attend que Bertrand approuve le dossier
        for e in c.execute("SELECT e.objet, e.detail FROM evenements e WHERE e.quoi='attente_confiance' AND e.t > ? AND NOT EXISTS "
                           "(SELECT 1 FROM evenements f WHERE f.quoi='confiance_ok' AND f.objet=e.objet AND f.t > e.t)", (maintenant - 1200,)):
            out.append({"type": "confiance", "projet": e["objet"], "texte": e["detail"]})
    vivants = {s.get("session") for s in vivantes}
    prets = {n["id"] for n in a_lancer()}
    for n in tous.values():
        if n["etat"] == "actif" and n.get("session_id") and sessions is not None and n["session_id"] not in vivants:
            out.append({"type": "orpheline", "projet": n["projet"], "texte": f"boîte {n['titre']} active, mais sa session est fermée : relance-la ou bloque-la"})
        if n["id"] in prets and n["entrees"]:
            out.append({"type": "a_lancer", "projet": n["projet"], "texte": f"{n['titre']} est débloquée : prête à lancer"})
        if n["etat"] == "bloque" and maintenant - (n["depuis"] or maintenant) > BLOQUE_LONG_S:
            out.append({"type": "bloque", "projet": n["projet"], "texte": f"nœud {n['id']} bloqué depuis {int((maintenant - n['depuis']) // 3600)} h"})
        if n["etat"] == "a_valider":
            out.append({"type": "non_verifie", "projet": n["projet"], "texte": f"nœud {n['id']} livré, DoD pas encore verte"})
        if n["etat"] == "en_attente":
            bloquants = [e for e in n["entrees"] if tous.get(e, {}).get("etat") == "bloque"]
            if bloquants:
                out.append({"type": "dependance", "projet": n["projet"], "texte": f"nœud {n['id']} attend {', '.join(bloquants)}, bloqué"})
    return out


def iso(t):
    return datetime.datetime.fromtimestamp(t).strftime("%d/%m %H:%M")
