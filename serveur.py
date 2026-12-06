#!/usr/bin/env python3
"""cockpit-graphe : serveur local http://127.0.0.1:8785 (à côté du cockpit, qui reste sur 8780).

Lit les sessions vivantes par l'API du cockpit (lecture seule) et, pour répondre à une session (correction d'un
rapport refusé, envoi d'un brief), passe par POST /api/session/ecrire du cockpit. Ne modifie aucun fichier du cockpit.

Relève automatique : toutes les 15 s, ~/Sites/*/.graphe/rapport.json modifié → validé et enregistré ; s'il est refusé,
le message de correction part dans la session (session_id du rapport, sinon la seule session vivante du projet).
"""
import glob, json, os, re, sys, threading, time, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ICI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ICI)
import ameliorer, autoresearch, modeles, noyau

PORT = int(os.environ.get("GRAPHE_PORT", 8785))
COCKPIT = "http://127.0.0.1:8780"
VUS = {}  # chemin du rapport.json → mtime déjà traité


def cockpit(methode, chemin, corps=None):
    req = urllib.request.Request(COCKPIT + chemin, method=methode, data=json.dumps(corps).encode() if corps is not None else None,
                                 headers={"Content-Type": "application/json", "X-Cockpit": "1"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return json.load(e)
        except ValueError:
            return {"erreur": f"HTTP {e.code}"}
    except (OSError, ValueError):
        return {"erreur": "cockpit injoignable (127.0.0.1:8780)"}


def sessions():
    d = cockpit("GET", "/api/sessions")
    return d.get("sessions", []) if isinstance(d, dict) else []


def session_cible(session_id=None, projet=None, pid=None):
    ss = sessions()
    for s in ss:
        if (pid and s["pid"] == pid) or (session_id and s["session"] == session_id):
            return s
    du_projet = [s for s in ss if projet and s.get("projet") == projet and s.get("etat") != "inactive"]
    return du_projet[0] if len(du_projet) == 1 else None


def envoyer(s, texte, quoi):
    r = cockpit("POST", "/api/session/ecrire", {"pid": s["pid"], "texte": texte})
    with noyau.db() as c:
        noyau.noter(c, quoi, s.get("projet", ""), f"→ {s.get('nom')} : " + ("envoyé" if r.get("ok") else r.get("erreur", "?")))
    return r


def relever():
    """Rapports déposés en fichier (~/Sites/<projet>/.graphe/rapport.json)."""
    for chemin in glob.glob(os.path.join(noyau.SITES, "*", ".graphe", "rapport.json")):
        try:
            mt = os.path.getmtime(chemin)
        except OSError:
            continue
        if VUS.get(chemin) == mt:
            continue
        premier = chemin not in VUS
        VUS[chemin] = mt
        if premier and time.time() - mt > 600:  # au démarrage, on ne retraite pas les vieux fichiers
            continue
        with open(chemin, encoding="utf-8") as h:
            texte = h.read()
        r = noyau.deposer(texte, source="fichier")
        if not r["valide"]:
            projet = os.path.basename(os.path.dirname(os.path.dirname(chemin)))
            try:
                sid = json.loads(texte).get("session_id")
            except (ValueError, AttributeError):
                sid = None
            s = session_cible(sid, projet)
            if s:
                envoyer(s, r["message"].replace("graphe.py deposer <fichier.json>", f"graphe.py deposer {chemin}"), "correction_envoyee")


VERROU_LANCER = threading.Lock()


def lancer_noeud(nid, par="clic"):
    """Lance une boîte : passe en actif (WIP respecté), puis envoie son brief à sa session si elle est ouverte,
    sinon ouvre une session neuve dans le projet (Garage Herdr du cockpit) et lui envoie le brief."""
    with VERROU_LANCER:
        n = noyau.noeud(nid)
        if n["etat"] not in ("pret", "bloque", "actif"):
            raise ValueError(f"boîte « {n['etat'].replace('_', ' ')} » : rien à lancer")
        if n.get("declenche") and time.time() - n["declenche"] < 600 and n["etat"] == "actif":
            raise ValueError(f"déjà lancée il y a {int(time.time() - n['declenche'])} s : regarde le journal ou attends la fiche de la session")
        if n["etat"] != "actif":
            noyau.changer_etat(nid, "actif", f"lancée ({par})")  # lève « WIP plein » si 3 boîtes tournent déjà
        s = session_cible(session_id=n["session_id"]) if n.get("session_id") else None
        texte, version = noyau.brief(nid, cle=(s or {}).get("session") or nid + str(time.time()), avec_version=True)
        if s:
            r = envoyer(s, texte, "brief_envoye")
            if not r.get("ok"):
                raise ValueError(r.get("erreur") or "envoi refusé par le cockpit")
            noyau.marquer_lance(nid, f"brief envoyé à {s['nom']} ({par})")
            noyau.noter_brief(s["session"], nid, n["projet"], version)
            return {"ok": True, "session": s["nom"]}
        nom = ("g-" + noyau._slug(n["id"]))[:34].strip("-") + "-" + format(int(time.time()) % 1296, "x")
        r = cockpit("POST", "/api/garage/nouvelle", {"nom": nom, "cwd": os.path.join(noyau.SITES, n["projet"]), "source": "claude"})
        if r.get("erreur"):
            noyau.changer_etat(nid, "pret", "session non ouverte")
            raise ValueError("session non ouverte : " + r["erreur"])
        noyau.marquer_lance(nid, f"session {nom} ouverte ({par})")
        debut = time.time()
        threading.Thread(target=_amorcer, args=(nid, nom, texte, debut, version), daemon=True).start()
        return {"ok": True, "session": nom, "nouvelle": True}


def ecran(nom):
    g = cockpit("GET", "/api/garage")
    return next((x.get("ecran") or "" for x in (g.get("sessions") or []) if x.get("nom") == nom), None)


def _amorcer(nid, nom, texte, debut, version):
    """Attend que la nouvelle session soit prête (Claude démarré, dossier approuvé), lui envoie le brief, puis rattache
    la boîte à elle. Si Claude Code demande « Do you trust this folder? », on n'y répond PAS à la place de Bertrand :
    on le lui signale et on attend jusqu'à 15 min qu'il réponde."""
    prevenu = False
    for _ in range(300):
        e = ecran(nom)
        if e is not None and re.search(r"trust\s+this\s+folder|Do\s+you\s+trust", e):  # l'écran coupe les lignes
            if not prevenu:
                with noyau.db() as c:
                    noyau.noter(c, "attente_confiance", nid, f"{nom} : Claude Code demande si tu fais confiance au dossier. "
                                "Dans Herdr, onglet de cette session : choisis « Yes, I trust this folder » (flèche bas, Entrée)")
                prevenu = True
            time.sleep(3)
            continue
        r = cockpit("POST", "/api/garage/envoyer", {"cible": nom, "texte": texte})
        if r.get("ok"):
            if prevenu:
                with noyau.db() as c:
                    noyau.noter(c, "confiance_ok", nid, f"{nom} : dossier approuvé, brief envoyé")
            break
        time.sleep(3)
    else:
        with noyau.db() as c:
            noyau.noter(c, "lancement_echec", nid, f"{nom} ne répond pas : brief non envoyé")
        return
    projet = noyau.noeud(nid)["projet"]
    for _ in range(40):
        neuves = [x for x in sessions() if x.get("projet") == projet and (x.get("debut") or 0) >= debut - 5]
        if neuves:
            noyau.attacher(nid, neuves[0]["session"])
            noyau.noter_brief(neuves[0]["session"], nid, projet, version)
            return
        time.sleep(3)


def rattacher():
    """Session d'une boîte fermée, et une seule autre session ouverte sur ce projet (reprise, relance) : la boîte la suit."""
    ss = [x for x in sessions() if x.get("etat") != "inactive"]
    if not ss:
        return  # cockpit injoignable : on ne conclut rien
    vivantes = {x["session"] for x in ss}
    ns = noyau.noeuds()
    prises = {n["session_id"] for n in ns if n.get("session_id") in vivantes}
    for n in ns:
        if n["etat"] == "termine" or not n.get("session_id") or n["session_id"] in vivantes:
            continue
        libres = [x for x in ss if x["projet"] == n["projet"] and x["session"] not in prises]
        if len(libres) == 1:
            noyau.attacher(n["id"], libres[0]["session"])
            prises.add(libres[0]["session"])


def enchainer():
    """Boîtes en mode « auto » débloquées : lancées sans attendre. Un WIP plein les laisse prêtes (on réessaie)."""
    for n in noyau.a_lancer():
        if n.get("enchainer") == "auto":
            try:
                lancer_noeud(n["id"], "enchaînement automatique")
            except ValueError as e:
                if "WIP plein" not in str(e):
                    noyau.marquer_lance(n["id"], f"enchaînement impossible : {e}")


def quotidien():
    """Une fois par jour : relire les échecs et les leçons, proposer, faire tourner la boucle AutoResearch."""
    if time.time() - (noyau.scratch("_systeme").get("derniere_analyse") or 0) > 86400:
        ameliorer.tour(avec_ia=True)


def boucle():
    while True:
        for f in (relever, rattacher, enchainer, quotidien):
            try:
                f()
            except Exception as e:  # la relève ne doit jamais tuer le serveur
                print(f.__name__, ":", e, file=sys.stderr)
        time.sleep(15)


def etat():
    ss = [s for s in sessions() if s.get("etat") != "inactive"]
    der = noyau.derniers_rapports()
    ns = noyau.noeuds()
    al = noyau.alertes(ss)
    with noyau.db() as c:
        evts = [dict(e) for e in c.execute("SELECT * FROM evenements ORDER BY t DESC LIMIT 40")]
        refus = [dict(r) for r in c.execute("SELECT id,t,projet,erreurs,source FROM rapports WHERE valide=0 ORDER BY t DESC LIMIT 10")]
    projets = sorted(set(der) | {s["projet"] for s in ss} | {n["projet"] for n in ns})
    lignes = []
    for p in projets:
        r = der.get(p)
        lignes.append({"projet": p, "sessions": [{k: s.get(k) for k in ("pid", "nom", "etat", "depuis", "session")} for s in ss if s["projet"] == p],
                       "rapport": {"id": r["id"], "t": r["t"], "etat": r["etat"], "verifie": bool(r["verifie"]),
                                   "resume": r["corps"]["resume"], "livrable": r["corps"].get("livrable"),
                                   "preuve": r["corps"]["verifie"]["preuve"], "prochaine": r["corps"]["prochaine_etape"],
                                   "blocage": r["corps"].get("blocage")} if r else None,
                       "memoire": len(noyau.memoire(p, 500)),
                       "alertes": [a for a in al if a["projet"] == p]})
    par_noeud = noyau.rapports_par_noeud()
    for n in ns:  # rapport du nœud, sinon le dernier du projet (la session ne cite pas toujours son nœud)
        r = der.get(n["projet"])
        n["rapport"] = par_noeud.get(n["id"]) or ({"t": r["t"], "etat": r["etat"], "verifie": bool(r["verifie"]),
                                                   "resume": r["corps"]["resume"]} if r else None)
    with noyau.db() as c:
        nb_prop = c.execute("SELECT COUNT(*) FROM propositions WHERE statut='proposee'").fetchone()[0]
    return {"t": time.time(), "wip_max": noyau.WIP_MAX, "noeuds": ns, "propositions": nb_prop,
            "sessions": [{k: s.get(k) for k in ("pid", "session", "nom", "projet", "etat", "depuis", "derniere_demande")} for s in ss], "projets": lignes, "alertes": al,
            "evenements": evts, "refus": [{**r, "erreurs": json.loads(r["erreurs"])} for r in refus],
            "cockpit": bool(ss) or "erreur" not in cockpit("GET", "/api/sessions")}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def envoyer(self, code, corps, type_="application/json; charset=utf-8"):
        b = corps.encode() if isinstance(corps, str) else corps
        self.send_response(code)
        self.send_header("Content-Type", type_)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def json(self, code, obj):
        return self.envoyer(code, json.dumps(obj, ensure_ascii=False, default=str))

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if u.path in ("/", "/index.html"):
            with open(os.path.join(ICI, "page.html"), encoding="utf-8") as f:
                return self.envoyer(200, f.read(), "text/html; charset=utf-8")
        if u.path == "/api/etat":
            return self.json(200, etat())
        if u.path == "/api/projet":
            p = q.get("nom", "")
            return self.json(200, {"projet": p, "historique": noyau.historique(p), "memoire": noyau.memoire(p),
                                   "scratch": noyau.scratch(p)})
        if u.path == "/api/brief":
            try:
                return self.json(200, {"texte": noyau.brief(q.get("noeud") or None, q.get("projet"))})
            except ValueError as e:
                return self.json(400, {"erreur": str(e)})
        if u.path == "/api/amelioration":
            return self.json(200, {"propositions": ameliorer.propositions(), "constats": ameliorer.constats(),
                                   "regles": noyau.regles_actives(), "autoresearch": autoresearch.etat(),
                                   "modeles": modeles.lister(), "derniere_analyse": noyau.scratch("_systeme").get("derniere_analyse"),
                                   "decidees": ameliorer.propositions("acceptee")[:10] + ameliorer.propositions("refusee")[:10]})
        if u.path == "/api/schema":
            with open(noyau.SCHEMA, encoding="utf-8") as f:
                return self.envoyer(200, f.read())
        return self.json(404, {"erreur": "inconnu"})

    def do_POST(self):
        if self.headers.get("X-Graphe") != "1" or (self.headers.get("Host") or "").split(":")[0] not in ("127.0.0.1", "localhost"):
            return self.json(403, {"erreur": "refusé"})
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            return self.json(400, {"erreur": "JSON illisible"})
        try:
            if self.path == "/api/rapport":  # dépôt par l'API ; refusé → correction envoyée à la session si on la trouve
                rapport = req.get("rapport")
                r = noyau.deposer(rapport, source="api")
                if not r["valide"]:
                    s = session_cible((rapport or {}).get("session_id") if isinstance(rapport, dict) else None,
                                      (rapport or {}).get("projet") if isinstance(rapport, dict) else None, req.get("pid"))
                    r["session_prevenue"] = bool(s and envoyer(s, r["message"], "correction_envoyee").get("ok"))
                return self.json(200, r)
            if self.path == "/api/noeud":
                return self.json(200, noyau.creer_noeud(req["titre"], req["projet"], req["consigne"], req.get("entrees") or [],
                                                        req.get("sortie", ""), req.get("jalons") or [], req.get("dod") or [],
                                                        x=req.get("x"), y=req.get("y")))
            if self.path == "/api/noeud/depuis-session":  # une session ouverte devient une boîte de la toile
                s = session_cible(session_id=req["session"])
                if not s:
                    return self.json(404, {"erreur": "session introuvable"})
                demande = (s.get("derniere_demande") or "").strip()
                if not os.path.isdir(os.path.join(noyau.SITES, s["projet"] or "")) or s["projet"] == "Sites":
                    return self.json(400, {"erreur": "session ouverte à la racine de ~/Sites : pas de projet à mettre sur la toile"})
                titre = (req.get("titre") or s["projet"]).strip()
                n = noyau.creer_noeud(titre, s["projet"], demande[:2000] or f"Suite du travail de la session {s['nom']}",
                                      nid=noyau._slug(s["projet"])[:60], session_id=s["session"],
                                      x=req.get("x"), y=req.get("y"))
                if s.get("etat") == "travaille" and n["etat"] == "pret":
                    try:
                        n = noyau.changer_etat(n["id"], "actif", "session déjà au travail")
                    except ValueError:
                        pass  # WIP plein : la boîte reste « prête », l'alerte le dira
                return self.json(200, n)
            if self.path == "/api/noeud/lier":
                return self.json(200, noyau.lier(req["source"], req["cible"]))
            if self.path == "/api/noeud/delier":
                return self.json(200, noyau.delier(req["source"], req["cible"]))
            if self.path == "/api/noeud/placer":
                noyau.placer(req["id"], req["x"], req["y"])
                return self.json(200, {"ok": True})
            if self.path == "/api/amelioration/analyser":
                return self.json(200, ameliorer.tour(avec_ia=True))
            if self.path == "/api/proposition":
                return self.json(200, ameliorer.decider(int(req["id"]), bool(req.get("accepter")), req.get("texte")))
            if self.path == "/api/regle/retirer":
                ameliorer.retirer_regle(int(req["id"]))
                return self.json(200, {"ok": True})
            if self.path == "/api/autoresearch/proposer":
                return self.json(200, autoresearch.proposer(ameliorer.texte_echecs(), forcer=bool(req.get("forcer"))))
            if self.path == "/api/autoresearch/abandonner":
                autoresearch.abandonner()
                return self.json(200, {"ok": True})
            if self.path == "/api/modele/enregistrer":
                return self.json(200, modeles.enregistrer(req["noeud"], req.get("nom") or "Chantier"))
            if self.path == "/api/modele/instancier":
                return self.json(200, {"ids": modeles.instancier(req["id"], req["projet"], req.get("x", 40), req.get("y", 40))})
            if self.path == "/api/noeud/lancer":
                return self.json(200, lancer_noeud(req["id"], "clic"))
            if self.path == "/api/noeud/enchainer":
                noyau.regler_enchainement(req["id"], req["mode"])
                return self.json(200, noyau.noeud(req["id"]))
            if self.path == "/api/noeud/attacher":
                noyau.attacher(req["id"], req.get("session") or None)
                return self.json(200, noyau.noeud(req["id"]))
            if self.path == "/api/noeud/etat":
                return self.json(200, noyau.changer_etat(req["id"], req["cible"], "clic Bertrand"))
            if self.path == "/api/noeud/verifier":
                return self.json(200, noyau.verifier_noeud(req["id"], commandes=True))
            if self.path == "/api/noeud/supprimer":
                noyau.supprimer_noeud(req["id"])
                return self.json(200, {"ok": True})
            if self.path == "/api/envoyer-brief":  # clic explicite : le brief part dans la session choisie
                s = session_cible(pid=int(req["pid"]))
                if not s:
                    return self.json(404, {"erreur": "session introuvable"})
                texte, version = noyau.brief(req.get("noeud") or None, req.get("projet") or s["projet"], cle=s["session"], avec_version=True)
                noyau.noter_brief(s["session"], req.get("noeud"), s["projet"], version)
                if req.get("noeud"):
                    n = noyau.noeud(req["noeud"])
                    if n["etat"] == "pret":
                        noyau.changer_etat(n["id"], "actif", f"brief envoyé à {s['nom']}")
                return self.json(200, envoyer(s, texte, "brief_envoye"))
        except (ValueError, KeyError) as e:
            return self.json(400, {"erreur": str(e)})
        return self.json(404, {"erreur": "inconnu"})


if __name__ == "__main__":
    noyau.db().close()
    threading.Thread(target=boucle, daemon=True).start()
    print(f"cockpit-graphe sur http://127.0.0.1:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
