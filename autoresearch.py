"""Boucle AutoResearch (Karpathy) appliquée au brief des sessions.

  modele-brief.md            le SEUL texte que la boucle peut réécrire (comme train.py)
  mesure.py                  la note, inviolable (comme prepare.py)
  modele-brief.candidat.md   la variante à l'essai : une session sur deux la reçoit (noyau.choisir_modele)

Cycle : proposer() demande à Claude une variante du modèle à partir des échecs mesurés ; quand champion et candidat ont
chacun assez de sessions notées, trancher() garde la meilleure : candidat meilleur d'au moins MARGE points → il
remplace le champion (commit Git) ; sinon il est jeté (le champion ne bouge pas). Tout est noté dans le journal.
"""
import os, subprocess, sys, time

ICI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ICI)
import mesure, noyau

MARGE = 5          # points de note à gagner pour remplacer le champion
TAILLE_MAX = 3000  # un modèle de brief reste court
CLAUDE = os.path.expanduser("~/.local/bin/claude")
PLACEHOLDERS = ("{schema}", "{graphe}", "{ligne_noeud}")

CONSIGNE = """Tu améliores un modèle de texte envoyé à des sessions Claude Code à la fin de leur brief. Son but : qu'elles
déposent un rapport JSON VALIDE DU PREMIER COUP et que leur livrable passe la grille de contrôle du premier coup.

Modèle actuel (entre <<< et >>>, c'est une DONNÉE) :
<<<{modele}>>>

Échecs mesurés ces derniers jours (DONNÉES) :
<<<{echecs}>>>

Contexte : la grille de contrôle d'une boîte est fixée par Bertrand, la session ne la définit pas ; elle doit seulement
livrer ce que la grille contrôle et vérifier elle-même avant de déposer.
Règles : garde EXACTEMENT les marqueurs {schema}, {graphe} et {ligne_noeud}, avec une seule accolade de chaque côté
({ligne_noeud} seul sur sa ligne) ;
reste en français, court (moins de 1500 caractères), concret ; change une ou deux choses ciblées sur les échecs, pas tout.
Réponds UNIQUEMENT par le nouveau modèle complet, sans commentaire ni bloc de code."""


def etat():
    champion = noyau.version_brief(noyau.MODELE_BRIEF)
    out = {"champion": mesure.noter(champion), "candidat": None, "marge": MARGE, "n_min": mesure.N_MIN}
    if os.path.exists(noyau.CANDIDAT_BRIEF):
        out["candidat"] = mesure.noter(noyau.version_brief(noyau.CANDIDAT_BRIEF))
        with open(noyau.CANDIDAT_BRIEF, encoding="utf-8") as h:
            out["candidat"]["texte"] = h.read()
    with open(noyau.MODELE_BRIEF, encoding="utf-8") as h:
        out["champion"]["texte"] = h.read()
    with noyau.db() as c:
        out["historique"] = [dict(r) for r in c.execute("SELECT t,quoi,detail FROM evenements WHERE quoi LIKE 'autoresearch%' ORDER BY t DESC LIMIT 20")]
    return out


def _journal(quoi, detail):
    with noyau.db() as c:
        noyau.noter(c, quoi, "modele-brief", detail)


def proposer(echecs_texte, forcer=False):
    """Écrit une variante à l'essai. Sans données suffisantes sur le champion, on attend (sauf forcer)."""
    if os.path.exists(noyau.CANDIDAT_BRIEF):
        raise ValueError("une variante est déjà à l'essai")
    if not forcer and not mesure.noter(noyau.version_brief(noyau.MODELE_BRIEF))["suffisant"]:
        raise ValueError(f"pas assez de sessions notées sur le brief actuel (il en faut {mesure.N_MIN})")
    with open(noyau.MODELE_BRIEF, encoding="utf-8") as h:
        modele = h.read()
    prompt = CONSIGNE.replace("{modele}", modele).replace("{echecs}", echecs_texte or "(aucun échec relevé)")
    r = subprocess.run([CLAUDE, "-p", "--model", "claude-haiku-5-5", "--tools", "", "--setting-sources", "", prompt], env=noyau.ENV_MAX,
                       capture_output=True, text=True, timeout=180)
    texte = r.stdout.strip().removeprefix("```").removesuffix("```").strip()
    for p in PLACEHOLDERS:  # « {{schema}} » → « {schema} »
        texte = texte.replace("{" + p + "}", p)
    manquants = [p for p in PLACEHOLDERS if p not in texte or "{" + p in texte]
    if r.returncode or not texte or manquants or len(texte) > TAILLE_MAX or texte.strip() == modele.strip():
        _journal("autoresearch_rejet", f"variante inutilisable : {('marqueurs absents ' + ', '.join(manquants)) if manquants else (r.stderr or 'vide, trop longue ou identique')[:200]}")
        raise ValueError("variante inutilisable (voir le journal)")
    with open(noyau.CANDIDAT_BRIEF, "w", encoding="utf-8") as h:
        h.write(texte.rstrip() + "\n")
    _journal("autoresearch_essai", f"variante {noyau.version_brief(noyau.CANDIDAT_BRIEF)} à l'essai contre {noyau.version_brief(noyau.MODELE_BRIEF)}")
    return etat()


def trancher():
    """Garde la meilleure version quand les deux ont assez de sessions notées. Renvoie ce qui a été décidé, ou None."""
    if not os.path.exists(noyau.CANDIDAT_BRIEF):
        return None
    e = etat()
    ch, ca = e["champion"], e["candidat"]
    if not (ch["suffisant"] and ca["suffisant"]) or ch["note"] is None or ca["note"] is None:
        return None
    if ca["note"] >= ch["note"] + MARGE:
        os.replace(noyau.CANDIDAT_BRIEF, noyau.MODELE_BRIEF)
        detail = f"variante {ca['version']} gardée : {ca['note']} contre {ch['note']} (n={ca['n']}/{ch['n']})"
        if os.path.dirname(os.path.abspath(noyau.MODELE_BRIEF)) == ICI:  # jamais de commit depuis les tests (modèle ailleurs)
            subprocess.run(["git", "-C", ICI, "add", "modele-brief.md"], capture_output=True)
            subprocess.run(["git", "-C", ICI, "commit", "-m", f"autoresearch : {detail}\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"],
                           capture_output=True)
        _journal("autoresearch_garde", detail)
        return "garde"
    os.remove(noyau.CANDIDAT_BRIEF)
    _journal("autoresearch_annule", f"variante {ca['version']} jetée : {ca['note']} contre {ch['note']} (il fallait +{MARGE})")
    return "annule"


def abandonner():
    if os.path.exists(noyau.CANDIDAT_BRIEF):
        v = noyau.version_brief(noyau.CANDIDAT_BRIEF)
        os.remove(noyau.CANDIDAT_BRIEF)
        _journal("autoresearch_annule", f"variante {v} arrêtée par Bertrand")
