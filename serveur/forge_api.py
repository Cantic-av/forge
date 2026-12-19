#!/usr/bin/env python3
"""FORGE : API privée de fitness.cantic.co (19/12/2026).

Deux services, derrière Caddy et cantic-connexion (Face ID) :
- /api/analyse : estimation nutritionnelle d'un repas décrit par texte ou photo, par Claude (SDK anthropic) ;
- /api/sauvegarde : copie serveur des données de l'app. Révisions numérotées, 409 si une autre version
  a été écrite entre-temps, toutes les révisions gardées en gzip : rien n'est jamais effacé.

Écoute sur 127.0.0.1 seulement. La clé API vient de l'environnement (EnvironmentFile systemd), jamais du dépôt.
Aucune photo n'est conservée, et le journal des analyses ne garde ni le texte ni l'image.
"""
import base64
import datetime as dt
import gzip
import hashlib
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ETAT = os.environ.get("FORGE_ETAT", "/var/lib/forge-api")
PORT = int(os.environ.get("FORGE_PORT", "3260"))
MODELE = os.environ.get("FORGE_MODELE", "claude-opus-5-5")
EFFORT = os.environ.get("FORGE_EFFORT", "high")
ORIGINES = set(filter(None, os.environ.get("FORGE_ORIGINES", "https://fitness.cantic.co").split(",")))
VERSION = "1.0"
MAX_CORPS = 8 * 1024 * 1024
MAX_DONNEES = 6 * 1024 * 1024
CLE_OK = re.compile(r"^forge_[a-z0-9_]{1,40}$")
APPAREIL_OK = re.compile(r"[^A-Za-z0-9 ._-]")
verrou = threading.Lock()
_client = None

SYSTEME = """Tu estimes la valeur nutritive d'un repas, décrit par un texte, une photo ou les deux, pour un homme adulte qui suit ses apports chaque jour. Réponds en français.

- Découpe le repas en aliments distincts. Pour chacun : un nom court, une quantité lisible (« 150 g », « 1 bol de 250 ml », « 2 tranches »), la masse estimée en grammes (ou en ml pour une boisson), puis les calories, protéines, glucides et lipides en grammes POUR CETTE QUANTITÉ, jamais pour 100 g.
- Si un aliment correspond à un produit de la bibliothèque fournie, reprends son nom exact dans « bibliotheque » et ses valeurs, proportionnées à la quantité. Sinon, « bibliotheque » est une chaîne vide.
- Les quantités données par l'utilisateur priment sur la photo. Sans quantité, estime une portion réaliste. Sur une photo, les portions moyennes et grandes sont souvent sous-estimées : ne les arrondis pas vers le bas.
- Compte les matières grasses de cuisson, les sauces, le pain et les boissons visibles ou mentionnés.
- certitude : « haute » si la quantité est donnée et l'aliment clair, « moyenne » si la portion est estimée sur un repère net, « faible » si tu devines la portion ou la recette.
- question : la seule question qui réduirait le plus l'erreur (par exemple « Combien d'huile pour la cuisson ? »), ou une chaîne vide si l'estimation est déjà solide.
- remarque : une phrase courte au plus, ou une chaîne vide. Aucun conseil médical.
- Si le texte ou la photo ne montre aucun aliment, renvoie une liste vide et explique-le dans « remarque »."""

SCHEMA = {
    "type": "object",
    "properties": {
        "aliments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "nom": {"type": "string"},
                    "quantite": {"type": "string"},
                    "grammes": {"type": "number"},
                    "kcal": {"type": "number"},
                    "p": {"type": "number"},
                    "c": {"type": "number"},
                    "f": {"type": "number"},
                    "certitude": {"type": "string", "enum": ["haute", "moyenne", "faible"]},
                    "bibliotheque": {"type": "string"},
                },
                "required": ["nom", "quantite", "grammes", "kcal", "p", "c", "f", "certitude", "bibliotheque"],
                "additionalProperties": False,
            },
        },
        "question": {"type": "string"},
        "remarque": {"type": "string"},
    },
    "required": ["aliments", "question", "remarque"],
    "additionalProperties": False,
}


def maintenant():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def journal(nom, ligne):
    try:
        with open(os.path.join(ETAT, nom), "a", encoding="utf-8") as f:
            f.write(maintenant() + " " + ligne + "\n")
    except OSError:
        pass


def ecrire_atomique(chemin, octets):
    tmp = chemin + ".tmp"
    with open(tmp, "wb") as f:
        f.write(octets)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, chemin)


def etat_courant():
    try:
        with open(os.path.join(ETAT, "courant.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"rev": 0}


def chemin_rev(rev):
    return os.path.join(ETAT, "revs", "%06d.json.gz" % rev)


def nettoyer_appareil(v):
    return APPAREIL_OK.sub("", str(v or ""))[:40] or "appareil"


def valider_donnees(data):
    if not isinstance(data, dict) or not data:
        return "données absentes"
    for k, v in data.items():
        if not CLE_OK.match(k) or not isinstance(v, str):
            return "clé ou valeur refusée : " + str(k)[:40]
    return None


class Refus(Exception):
    def __init__(self, code, message, extra=None):
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra or {}


# ---------- sauvegarde ----------

def sauvegarde_ecrire(corps):
    data = corps.get("data")
    err = valider_donnees(data)
    if err:
        raise Refus(400, err)
    brut = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(brut) > MAX_DONNEES:
        raise Refus(413, "sauvegarde trop lourde")
    empreinte = hashlib.sha256(brut).hexdigest()
    appareil = nettoyer_appareil(corps.get("appareil"))
    base = corps.get("base")
    with verrou:
        cur = etat_courant()
        if not isinstance(base, int) or base != cur.get("rev", 0):
            raise Refus(409, "une autre version a été enregistrée", {k: cur.get(k) for k in ("rev", "date", "appareil")})
        if cur.get("sha256") == empreinte:
            return {"rev": cur["rev"], "date": cur.get("date"), "inchange": True}
        rev = cur.get("rev", 0) + 1
        date = maintenant()
        os.makedirs(os.path.join(ETAT, "revs"), exist_ok=True)
        paquet = json.dumps({"rev": rev, "date": date, "appareil": appareil, "data": data}, ensure_ascii=False).encode("utf-8")
        ecrire_atomique(chemin_rev(rev), gzip.compress(paquet, 6))
        nouveau = {"rev": rev, "date": date, "appareil": appareil, "taille": len(brut), "sha256": empreinte}
        ecrire_atomique(os.path.join(ETAT, "courant.json"), json.dumps(nouveau).encode("utf-8"))
    journal("sauvegardes.log", "rev %d %s %d octets" % (rev, appareil, len(brut)))
    return {"rev": rev, "date": date}


def sauvegarde_lire():
    cur = etat_courant()
    if not cur.get("rev"):
        return {"rev": 0}
    with gzip.open(chemin_rev(cur["rev"]), "rb") as f:
        return json.loads(f.read().decode("utf-8"))


def sauvegarde_copie(corps):
    data = corps.get("data")
    err = valider_donnees(data)
    if err:
        raise Refus(400, err)
    appareil = nettoyer_appareil(corps.get("appareil"))
    os.makedirs(os.path.join(ETAT, "copies"), exist_ok=True)
    nom = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + appareil.replace(" ", "_") + ".json.gz"
    paquet = json.dumps({"date": maintenant(), "appareil": appareil, "raison": str(corps.get("raison", ""))[:80], "data": data}, ensure_ascii=False).encode("utf-8")
    if len(paquet) > MAX_DONNEES:
        raise Refus(413, "copie trop lourde")
    ecrire_atomique(os.path.join(ETAT, "copies", nom), gzip.compress(paquet, 6))
    journal("sauvegardes.log", "copie %s" % nom)
    return {"ok": True, "fichier": nom}


# ---------- analyse ----------

def client_claude():
    global _client
    if _client is None:
        import anthropic  # chargé à la première analyse : la sauvegarde ne dépend pas du SDK
        _client = anthropic.Anthropic(timeout=110.0, max_retries=2)
    return _client


def nombre(v):
    try:
        n = float(v)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, round(n, 1)) if n == n else 0.0


def analyser(corps):
    texte = str(corps.get("texte") or "").strip()[:2000]
    image = corps.get("image")
    if not texte and not image:
        raise Refus(400, "ni texte ni photo")
    contenu = []
    if image:
        if not isinstance(image, str) or len(image) > 5_500_000:
            raise Refus(413, "photo trop lourde")
        try:
            base64.b64decode(image[:4000], validate=True)
        except Exception:
            raise Refus(400, "photo illisible")
        type_img = corps.get("type") if corps.get("type") in ("image/jpeg", "image/png", "image/webp") else "image/jpeg"
        contenu.append({"type": "image", "source": {"type": "base64", "media_type": type_img, "data": image}})
    biblio = corps.get("bibliotheque") or []
    if not isinstance(biblio, list):
        biblio = []
    lignes = []
    for b in biblio[:400]:
        if isinstance(b, dict) and b.get("n"):
            lignes.append("%s | %s | %s kcal | P %s | G %s | L %s" % (
                str(b.get("n"))[:60], str(b.get("u") or "unité")[:24], nombre(b.get("kcal")), nombre(b.get("p")), nombre(b.get("c")), nombre(b.get("f"))))
    morceaux = ["Repas : " + (texte or "(voir la photo)")]
    precedent = corps.get("precedent")
    precisions = corps.get("precisions") or []
    if precedent and isinstance(precedent, dict):
        morceaux.append("Ton estimation précédente : " + json.dumps(precedent, ensure_ascii=False)[:6000])
    if isinstance(precisions, list):
        for p in precisions[:5]:
            if isinstance(p, dict) and p.get("reponse"):
                morceaux.append("Précision de l'utilisateur, à la question « %s » : %s" % (str(p.get("question", ""))[:200], str(p.get("reponse"))[:400]))
    if lignes:
        morceaux.append("Bibliothèque de l'utilisateur (nom | portion de référence | valeurs pour cette portion) :\n" + "\n".join(lignes))
    contenu.append({"type": "text", "text": "\n\n".join(morceaux)})

    import anthropic  # après la validation : une requête invalide reste un 400, même sans SDK
    t0 = time.monotonic()
    try:
        rep = client_claude().beta.messages.create(
            model=MODELE,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": SCHEMA}},
            system=SYSTEME,
            messages=[{"role": "user", "content": contenu}],
        )
    except anthropic.APIConnectionError:
        raise Refus(503, "service d'analyse injoignable")
    except anthropic.RateLimitError:
        raise Refus(429, "trop de demandes, réessaie dans une minute")
    except anthropic.APIStatusError as e:
        journal("analyses.log", "erreur %s %s" % (e.status_code, getattr(e, "request_id", "")))
        raise Refus(502, "erreur du service d'analyse (%s)" % e.status_code)
    duree = int((time.monotonic() - t0) * 1000)
    u = rep.usage
    journal("analyses.log", "%s %s ms=%d in=%s out=%s photo=%s stop=%s" % (
        rep.model, getattr(rep, "_request_id", ""), duree, u.input_tokens, u.output_tokens, "oui" if image else "non", rep.stop_reason))
    if rep.stop_reason == "refusal":
        raise Refus(422, "analyse refusée par le modèle, saisis le repas à la main")
    if rep.stop_reason == "max_tokens":
        raise Refus(502, "réponse incomplète, réessaie")
    texte_rep = next((b.text for b in rep.content if getattr(b, "type", "") == "text"), "")
    try:
        brut = json.loads(texte_rep)
    except ValueError:
        raise Refus(502, "réponse illisible, réessaie")
    aliments = []
    for a in brut.get("aliments") or []:
        aliments.append({
            "nom": str(a.get("nom") or "Aliment")[:80],
            "quantite": str(a.get("quantite") or "")[:40],
            "grammes": nombre(a.get("grammes")),
            "kcal": round(nombre(a.get("kcal"))),
            "p": nombre(a.get("p")), "c": nombre(a.get("c")), "f": nombre(a.get("f")),
            "certitude": a.get("certitude") if a.get("certitude") in ("haute", "moyenne", "faible") else "moyenne",
            "bibliotheque": str(a.get("bibliotheque") or "")[:80],
        })
    return {"aliments": aliments, "question": str(brut.get("question") or "")[:240],
            "remarque": str(brut.get("remarque") or "")[:240], "modele": rep.model, "duree_ms": duree}


# ---------- HTTP ----------

class Gestion(BaseHTTPRequestHandler):
    server_version = "forge-api/" + VERSION
    sys_version = ""

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.command, self.path.split("?")[0]))

    def repondre(self, code, obj):
        corps = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(corps)))
        self.end_headers()
        self.wfile.write(corps)

    def controle(self):
        # Seule l'app elle-même passe : en-tête maison (un formulaire d'un autre site ne peut pas l'envoyer)
        # et, s'il est présent, Origin égal au site.
        if self.headers.get("X-Forge") != "1":
            raise Refus(403, "requête refusée")
        o = self.headers.get("Origin")
        if o and o not in ORIGINES:
            raise Refus(403, "origine refusée")

    def lire_corps(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            raise Refus(400, "corps vide")
        if n > MAX_CORPS:
            raise Refus(413, "requête trop lourde")
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            raise Refus(400, "JSON invalide")

    def traiter(self, fn):
        try:
            self.controle()
            self.repondre(200, fn())
        except Refus as r:
            self.repondre(r.code, dict(erreur=r.message, **r.extra))
        except Exception as e:  # jamais de trace dans la réponse
            journal("erreurs.log", "%s %s %r" % (self.command, self.path, e))
            self.repondre(500, {"erreur": "erreur interne"})

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/api/sante":
            return self.traiter(lambda: {"ok": True, "version": VERSION, "modele": MODELE})
        if p == "/api/sauvegarde/etat":
            return self.traiter(lambda: {k: v for k, v in etat_courant().items() if k != "sha256"})
        if p == "/api/sauvegarde":
            return self.traiter(sauvegarde_lire)
        self.repondre(404, {"erreur": "introuvable"})

    def do_PUT(self):
        if self.path.split("?")[0] == "/api/sauvegarde":
            return self.traiter(lambda: sauvegarde_ecrire(self.lire_corps()))
        self.repondre(404, {"erreur": "introuvable"})

    def do_POST(self):
        p = self.path.split("?")[0]
        if p == "/api/sauvegarde/copie":
            return self.traiter(lambda: sauvegarde_copie(self.lire_corps()))
        if p == "/api/analyse":
            return self.traiter(lambda: analyser(self.lire_corps()))
        self.repondre(404, {"erreur": "introuvable"})


def main():
    os.makedirs(ETAT, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Gestion)
    srv.daemon_threads = True
    print("forge-api %s sur 127.0.0.1:%d, état %s, modèle %s (%s)" % (VERSION, PORT, ETAT, MODELE, EFFORT), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
