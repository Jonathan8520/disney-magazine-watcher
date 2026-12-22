import hashlib
import html
import json
import os
import re
import sys
import time
import requests
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

# ── Config ────────────────────────────────────────────────────────────────────
# Mots-clés utilisés pour découvrir automatiquement les magazines Disney.
# Chaque mot-clé renvoie un sous-ensemble (avec recouvrement) ; on dédoublonne
# ensuite par codif.
# MLP fait du match littéral : "super picsou geant" ne matche pas, mais "spg"
# (l'abbréviation utilisée dans les titres MLP) trouve les SPG HS. Pareil pour
# "jdm" qui ramène les HS Meilleur du JdM.
#
# ⚠️ MLP tronque ses libellés à 30 caractères, ce qui ampute la dernière lettre
# des titres longs : "LE MEILLEUR DES TRÉSORS DE PICSOU" y est stocké
# "MEILLEURS DES TRESORS DE PICSO" — donc "picsou" ne le trouve PAS. Comme DE et
# MLP font tous deux du match "contains", on ajoute les variantes amputées d'un
# caractère : "picso" ramène PICSOU *et* PICSO (vérifié : sur DE, "picso" renvoie
# exactement les mêmes titres que "picsou").
#
# Les variantes qui paraissent redondantes ("mickey hs" vs "mickey") ne le sont
# pas : chaque source ne renvoie qu'une fenêtre de résultats (8 chez MLP, 24 chez
# DE), donc un mot-clé plus précis fait remonter des titres qu'un mot-clé large
# pousse hors fenêtre.
#
# Les mots-clés génériques ("tresors", "meilleur") ramènent surtout du non-Disney
# (Trésors de J'aime Lire, Meilleur du Point de Croix…) : ce sont les garde-fous
# has_disney_marker() / is_disney_mlp() qui les écrèment, sur les deux flux.
#
# "castor" : certains titres Castors Juniors ne contiennent ni "picsou" ni
# "donald" (ex: POCHETTE CASTORS JUNIOR, codif 18433, dont les n°1H à 3H sont
# passés inaperçus). Forme sans "s" pour matcher singulier et pluriel.
KEYWORDS = ["picsou", "picso", "mickey", "micke", "mickey hs", "mickey parade",
            "fantomiald", "fantomial", "donald", "donal", "spg", "jdm",
            "tresors", "meilleur", "castor"]

# Marqueurs Disney recherchés dans le titre et dans la description (panelLog) MLP
# pour valider qu'un codif inconnu est bien Disney avant de le notifier. Permet
# d'élargir les KEYWORDS sans craindre de polluer le state avec du non-Disney.
# "castor junior" et "castors junior" sont tous deux nécessaires : la troncature
# d'une lettre faite par has_disney_marker() ("castor junio") ne matche pas
# "castors junior", le "s" se trouvant au milieu.
DISNEY_MARKERS = (
    "disney", "picsou", "donald", "mickey", "fantomiald",
    "castor junior", "castors junior",
    "trésors de picsou", "tresors de picsou",
)

# Codifs à exclure explicitement de la découverte, pour deux raisons distinctes :
#   • magazines mal catégorisés sur MLP qui matchent nos mots-clés sans être Disney ;
#   • titres Disney qu'on ne souhaite tout simplement pas suivre.
# Le skip est appliqué en amont de tout traitement, sur les deux flux (DE et MLP) :
# un codif listé ici n'est ni notifié, ni enrichi, ni mis à jour dans le state.
SKIP_CODIFS = {
    "11560",  # ANIME CULT (classé à tort en sous-famille Disney D23)
    # ── Ligne Mickey Junior : hors périmètre, désactivée volontairement. ──────
    # Les OVERRIDES correspondants sont conservés : retirer les trois lignes
    # ci-dessous suffit à tout réactiver, avec emoji et code Inducks intacts.
    "15528",  # Mickey Junior
    "14513",  # Mickey Junior HS Jeux
    "18875",  # Mickey Junior HS Baby
    # Pack promo HS Baby + HS Jeux, sous son propre codif : l'exclusion se fait
    # codif par codif (pas de filtre sur le nom « Mickey Junior », pour ne pas
    # risquer d'écarter en silence un futur titre de la ligne qui vaudrait le coup).
    "18822",  # Pochette Mickey Junior HS Baby Jeux (REV)
}

# Clé du cache négatif dans state.json : codifs écartés par le garde-fou Disney.
# Évite de refaire une requête MLP par codif non-Disney à chaque run (les
# mots-clés génériques en ramènent une vingtaine). Préfixée `_` pour ne pas
# entrer en collision avec les codifs (numériques) ni les clés `glenat:`.
NOT_DISNEY_KEY = "_not_disney"

# Surveillance des sources : un site qui change de mise en page répond toujours,
# mais on n'y reconnaît plus rien, et la run ressemble à une run sans nouveauté.
# Après ALERT_AFTER runs de suite sans aucun résultat, on prévient sur Discord,
# une seule fois par panne. Clé de state.json : {source: {since, runs, message_id}}.
HEALTH_KEY = "_health"
ALERT_AFTER = 3
# Sources surveillées : (ce qu'on n'y trouve plus, ce qui se passe en attendant).
SOURCES = {
    "Direct Éditeurs": ("aucun magazine", "Les sorties sont suivies avec MLP seulement."),
    "MLP": ("aucun magazine", "Seuls les titres présents chez Direct Éditeurs sont suivis."),
    "Glénat": ("aucun album", "Les annonces et les sorties de BD ne sont plus suivies."),
}
# Résultat de la run en cours : {source: True si elle a renvoyé quelque chose}.
_sources = {}

# Codifs qui paraissent systématiquement par lots de deux numéros (bi-issue).
# Quand DE/MLP ne publient que la forme simple N (oubli éditeur), on synthétise
# N-(N+1) pour rester sur la forme canonique et éviter de manquer la notif.
BI_ISSUE_CODIFS = {
    "14067",  # Journal de Mickey
}

# Override manuel pour les magazines principaux : emoji et couleur dédiés.
# Pour tous les autres, on utilise DEFAULT_EMOJI / DEFAULT_COLOR.
# `inducks` = code de la série dans la base Inducks (https://inducks.org).
# Quand renseigné, on ajoute un lien "Sommaire" pointant vers la page du numéro.
# Format URL : https://inducks.org/issue.php?c=fr/<CODE>  <NUM> (deux espaces).
OVERRIDES = {
    # ── Picsou Magazine et déclinaisons ──────────────────────────────────────
    "13159": {"name": "Picsou Magazine",                       "emoji": "💰", "color": 0xFFCC00, "inducks": "PM"},
    "15681": {"name": "Picsou Magazine HS Collection Deluxe",  "emoji": "📘", "inducks": ("CD", 5)},
    "15930": {"name": "Picsou Magazine HS Collection Deluxe (vol. 2)", "emoji": "📘", "inducks": ("CD", 5)},
    "18288": {"name": "Picsou HS Castors Juniors",             "emoji": "🦫", "inducks": ("PMHS", 3, "S")},
    "19603": {"name": "Picsou HS Souvenirs du Klondike",       "emoji": "⛏️", "inducks": {"1": "PMHSCDJ2"}},
    "17575": {"name": "Picsou Anniversaire en or",             "emoji": "🎂"},
    "18658": {"name": "Picsou Soir",                           "emoji": "🌆", "inducks": ("SPGHS", 3, "PS")},
    "18360": {"name": "Nouvelle Jeunesse de Picsou",           "emoji": "🌱", "inducks": {"1": "PMHSCDJ1"}},
    "15420": {"name": "Nouvelle Jeunesse de Picsou",           "emoji": "🌱", "inducks": {"1": "PMHSCDJ1"}},
    "19607": {"name": "Le Destin de Picsou",                   "emoji": "⏳", "inducks": {"1": "PMHSCDJ3"}},
    "19052": {"name": "Pochette Picsou Magazine",              "emoji": "📦"},
    # ── Super Picsou Géant et déclinaisons ───────────────────────────────────
    "14016": {"name": "Super Picsou Géant",                    "emoji": "🦆", "color": 0xFF8C00, "inducks": ("SPG", 4)},
    "12651": {"name": "SPG HS Dynastie de Picsou",             "emoji": "📜", "inducks": ("SPGHS", 3, "H")},
    # Pas de lien Inducks : ce codif « REV » est un pack promo de 2 magazines
    # sous blister (n°3H à 10,90 € avec le tome 5 en façade), numéroté avec son
    # propre compteur → le numéro ne correspond à aucun original.
    "15599": {"name": "SPG HS Dynastie de Picsou (REV)",       "emoji": "📜"},
    "12825": {"name": "SPG HS Super Donald Géant",             "emoji": "🦆", "inducks": ("SPGHS", 3, "D")},
    "18262": {"name": "SPG HS Super Donald Géant (REV)",       "emoji": "🦆", "inducks": ("SPGHS", 3, "D")},
    "18268": {"name": "SPG HS Donald Double Duck (REV)",       "emoji": "🦹", "inducks": ("DON", 4)},
    "13459": {"name": "SPG HS Jeux",                           "emoji": "🎲", "inducks": ("SPGHS", 3, "J")},
    "11065": {"name": "SPG HS Les Grands Méchants",            "emoji": "😈", "inducks": ("SPGHS", 3, "M")},
    "17867": {"name": "SPG HS Des souvenirs par millions (REV)", "emoji": "📸", "inducks": ("SPGHS", 3, "P")},
    # ── Trésors de Picsou ────────────────────────────────────────────────────
    "14068": {"name": "Les Trésors de Picsou",                 "emoji": "💎", "color": 0x1E90FF, "inducks": "TP"},
    "15350": {"name": "Le Meilleur des Trésors de Picsou",     "emoji": "🏆", "color": 0x1E90FF, "inducks": ("LMT", 4)},
    # ── Journal de Mickey et déclinaisons ────────────────────────────────────
    "14067": {"name": "Journal de Mickey",                     "emoji": "🐭", "color": 0xFF0000, "inducks": ("JM", 8)},
    "14108": {"name": "Journal de Mickey HS",                  "emoji": "⭐", "color": 0xCC0000, "inducks": ("JMHSN", 3)},
    "13588": {"name": "JdM HS Spécial Aventures (REV)",        "emoji": "🗺️"},
    "12010": {"name": "Journal de Mickey HS 100% BD",          "emoji": "📖", "inducks": ("JMHS100BD", 2)},
    "17563": {"name": "JdM HS Collection Mythologie",          "emoji": "🏛️", "inducks": ("JMHSCM", 2)},
    "11047": {"name": "JdM HS Collection Mythologie (REV)",    "emoji": "🏛️", "inducks": ("JMHSCM", 2)},
    "11071": {"name": "JdM HS Collector Fantasy (REV)",        "emoji": "🐉", "inducks": ("JMHSCF", 2)},
    # Pas de lien Inducks : MLP publie un numéro simple (3872H) alors qu'Inducks
    # range le JdM en bi-numéros (fr/JM 3872-73) → le lien serait faux.
    "16096": {"name": "Journal de Mickey + Produit",           "emoji": "🎁"},
    # « Le Meilleur du Journal de Mickey » = « La Compil » chez Inducks (fr/JMC).
    "15935": {"name": "Le Meilleur du Journal de Mickey",      "emoji": "🏆", "color": 0xDAA520, "inducks": ("JMC", 4)},
    "15970": {"name": "Le Meilleur du JdM HS",                 "emoji": "🏆"},
    "18914": {"name": "Le Meilleur du JdM HS Spécial Enquêtes","emoji": "🔍", "inducks": ("LMJ", 5, "E")},
    "11363": {"name": "Le Meilleur du JdM HS Noël",            "emoji": "🎄", "inducks": ("LMJ", 5, "N")},
    "17112": {"name": "Le Meilleur du JdM HS Noël (REV)",      "emoji": "🎄", "inducks": ("LMJ", 5, "N")},
    # ── Mickey Junior ────────────────────────────────────────────────────────
    # ⚠️ Les trois codifs ci-dessous sont désactivés via SKIP_CODIFS ; on garde
    # leurs métadonnées ici pour pouvoir les réactiver sans rien réécrire.
    "15528": {"name": "Mickey Junior",                         "emoji": "🧒", "color": 0xFFA500, "inducks": "MJ"},
    "14513": {"name": "Mickey Junior HS Jeux",                 "emoji": "🎲"},
    "18875": {"name": "Mickey Junior HS Baby",                 "emoji": "🍼"},
    # ── Mickey Parade ────────────────────────────────────────────────────────
    "11068": {"name": "Pochette Mickey Parade",                "emoji": "📦"},
    # ── Fantomiald ───────────────────────────────────────────────────────────
    "15190": {"name": "Les Chroniques de Fantomiald",          "emoji": "🦸", "color": 0x6A0DAD, "inducks": "CF"},
    # ── Disney divers ────────────────────────────────────────────────────────
    "14268": {"name": "Les Incontournables de Disney",         "emoji": "🏛️", "inducks": ("LI", 4)},
    "19064": {"name": "Les Incontournables (REV)",             "emoji": "🏛️", "inducks": ("LI", 4)},
}
DEFAULT_EMOJI = "🦆"
DEFAULT_COLOR = 0x808080

# Fenêtre calme (heure Paris, DST-aware) : on saute toute la run.
# On ne notifie PAS et on ne met PAS à jour le state pour ne pas masquer un
# nouveau numéro qui paraîtrait pendant cette plage (sinon la run du matin ne
# verrait plus la diff). Bornes inclusives sur l'heure de début, exclusives sur
# l'heure de fin : [QUIET_START, QUIET_END[.
QUIET_TZ = ZoneInfo("Europe/Paris")
QUIET_START = 23  # 23h00
QUIET_END = 7     # 07h00

SEARCH_URL = "https://direct-editeurs.fr/nos-magazines"
SITE_BASE = "https://direct-editeurs.fr"
MLP_URL = "https://catalogueproduits.mlp.fr/Default.aspx"
MLP_FAMILY_URL = "https://catalogueproduits.mlp.fr/liste.aspx?ssFam={}"
# Sous-familles MLP qu'on agrège côté découverte. D23 = "Disney" (Incontournables,
# Destin de Picsou, Souvenirs du Klondike, etc. — magazines spéciaux Disney).
MLP_FAMILIES = ["D23"]

# Glénat — éditeur des albums BD Disney en France (Picsou, Mickey, Donald,
# Fantomiald, Romano Scarpa, Don Rosa…). On surveille la page collection Disney,
# triée du plus récent au plus ancien : nouveautés et « à paraître » sont toujours
# en page 1, donc un seul fetch suffit. Le slug éditeur /glenat-disney/ filtre le
# Disney sans ambiguïté. État stocké dans le même state.json sous clés préfixées
# `glenat:<EAN>` (13 chiffres → aucune collision avec les codifs 5 chiffres).
# NB : /livres-glenat-disney/ est l'URL canonique (l'alias /bd/collections/disney
# fait un 301 vers elle) — on tape la canonique pour éviter le hop de redirection.
GLENAT_COLLECTION_URL = "https://www.glenat.com/livres-glenat-disney/"
GLENAT_BASE = "https://www.glenat.com"
GLENAT_KEY_PREFIX = "glenat:"
# CDN Hachette qui héberge les couvertures Glénat. La fiche d'un album « à
# paraître » affiche souvent le placeholder « Couverture de produit indisponible »
# (cover.src = null dans __NEXT_DATA__) alors que l'image est DÉJÀ en ligne sur
# le CDN : on la sonde directement. Le dossier {year} est l'année de création de
# la fiche chez Hachette, pas forcément l'année de parution (ex : un album prévu
# en janvier 2027 est rangé dans /2026/). Un EAN absent renvoie 404 en JSON.
# Séries Glénat indexées sur Inducks : `serie_label` de la fiche Glénat →
# code Inducks (même format que OVERRIDES, voir build_inducks_url). Le numéro
# vient de `numero_de_tome`. Inducks indexe les albums quelques jours avant la
# sortie, pas à l'annonce : le lien n'est donc ajouté qu'à la notif de sortie.
# Vérifié : fr/AODM  1-3, fr/AODD  1-2, fr/AODP  1-2, fr/GHP   1-3.
GLENAT_INDUCKS = {
    "Les Âges d'or de Mickey": ("AODM", 3),
    "Les Âges d'or de Picsou": ("AODP", 3),
    "Les Âges d'or de Donald": ("AODD", 3),
    "La Grande Histoire de Picsou par Don Rosa": ("GHP", 4),
}
GLENAT_CDN_ORIGINAL = "https://media.hachette.fr/imgArticle/GLENAT/{year}/{ean}-001-X.jpeg?source=web"
GLENAT_CDN_COVER = "https://media.hachette.fr/fit-in/500x500/imgArticle/GLENAT/{year}/{ean}-001-X.jpeg?source=web"

# Visuel de remplacement MLP « Visuel en cours de publication » (Images/
# mag_standby.jpg). MLP le sert tant que l'éditeur n'a pas fourni la couverture :
# reconnu par son URL ou par son empreinte MD5 s'il arrive via display.aspx.
MLP_STANDBY_MD5 = "5e57069c8efc070b9d881a4d268b54ea"
# Idem chez journaux.fr (« Désolé, image introuvable »), servi en HTTP 200.
JOURNAUX_MISSING_MD5 = "6dbe6047fade4ac09ace10b9a6926c9b"
# journaux.fr : couvertures de secours quand ni DE ni MLP n'en ont (elles portent
# un filigrane, d'où le dernier recours). Le plan du site, régénéré chaque nuit,
# associe chaque fiche à son image, nommée d'après le codif : 19064 → L9064H.jpg.
JOURNAUX_SITEMAP_URL = "https://www.journaux.fr/sitemap-presse.xml"
_journaux_sitemap = None
# Discord affiche au plus 4 images en galerie dans un même encadré.
MAX_GALLERY = 4
# Poids total des images jointes à un message (Discord refuse au-delà de 10 Mo).
MAX_UPLOAD = 8 * 1024 * 1024
UPLOAD_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}
# Images validées pendant la run : {url: (contenu, type MIME)}, voir image_ok().
_images = {}

STATE_FILE = "state.json"
DISCORD_WEBHOOK = os.environ["DISCORD_WEBHOOK"]
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; MagazineWatcher/1.0)"}

_session = None

def get_session():
    global _session
    if _session is None:
        _session = requests.Session()
        _session.headers.update(HEADERS)
        _session.get(SEARCH_URL, timeout=15)
    return _session

# ── Numéros de parution ───────────────────────────────────────────────────────
def issue_range(numero):
    """Bornes numériques d'un numéro : "4H" → (4, 4), "3886-3887" → (3886, 3887),
    None si le numéro ne commence pas par un chiffre."""
    m = re.match(r"(\d+)(?:-(\d+))?", numero or "")
    return (int(m.group(1)), int(m.group(2) or m.group(1))) if m else None

def same_issue(a, b):
    """True si deux libellés désignent la même parution. DE et MLP ne mettent pas
    les mêmes suffixes ("598" / "598S", "77H" / "77", "3886-3887" / "3886H") : une
    comparaison de chaînes renotifierait un numéro dès que la source change."""
    ra, rb = issue_range(a), issue_range(b)
    if ra is None or rb is None:
        return a == b
    return ra[0] <= rb[1] and rb[0] <= ra[1]

def _parse_fr(d):
    """"JJ/MM/AAAA" → date, ou None si absente ou illisible."""
    try:
        dd, mm, yy = d.split("/")
        return datetime(int(yy), int(mm), int(dd)).date()
    except (AttributeError, ValueError):
        return None

def is_older_issue(info, known):
    """True si `info` est une parution antérieure à `known` (entrée du state) :
    numéro plus petit ET date plus ancienne. Les deux critères sont nécessaires,
    un numéro plus petit mais plus récent étant une numérotation repartie à 1."""
    ri, rk = issue_range(info.get("numero")), issue_range(known.get("numero"))
    di, dk = _parse_fr(info.get("date_mise_en_vente")), _parse_fr(known.get("date_mise_en_vente"))
    return bool(ri and rk and di and dk and ri[0] < rk[0] and di < dk)

def canonical_numero(codif, numero):
    """Bi-issue : réécrit la forme simple "N" (ou "NH" chez MLP) en "N-(N+1)"."""
    m = re.match(r"(\d+)[A-Z]*$", numero or "")
    if codif in BI_ISSUE_CODIFS and m:
        n = int(m.group(1))
        return f"{n}-{n + 1}"
    return numero

# ── Parsing ───────────────────────────────────────────────────────────────────
def parse_block(block):
    """Extrait codif/numéro/date/cover/url/slug d'un bloc <div class='info-mag'>."""
    codif_m = re.search(r"<span>Codif :</span>\s*(\d+)", block)
    if not codif_m:
        return None
    num_m = re.search(r"N° de parution\s*:</span>\s*([^<\s]+)", block)
    paru_m = re.search(r"Paru le\s*:</span>\s*([^<\s]+)", block)
    prix_m = re.search(r"Prix :</span>\s*([0-9.,]+\s*€)", block)
    expired_m = re.search(r"Trop vieux le\s*:</span>\s*(\d{2}/\d{2}/\d{4})", block)
    img_m = re.search(r'<img src="([^"]+/parutions/[^"]+)"', block)
    href_m = re.search(r'href="(/magazine/\d+_([a-z0-9-]+)[^"]*)"', block)
    alt_m = re.search(r'<img src="[^"]+/parutions/[^"]+"\s+alt="([^"]+)"', block)

    cover_url = None
    if img_m:
        # Direct Éditeurs sert les vignettes en 240x240 ; on prend la pleine taille.
        cover_url = re.sub(r"/\d+x\d+/parutions/", "/parutions/", img_m.group(1))

    return {
        "codif": codif_m.group(1),
        "numero": num_m.group(1) if num_m else None,
        "date_mise_en_vente": paru_m.group(1) if paru_m else None,
        # DE n'expose pas la date de retrait — on la laisse à None et l'enrichissement
        # MLP la complète si possible. Indispensable d'initialiser le champ ici :
        # quand l'enrichissement est skip (numero MLP ≠ DE), la suite du code lit
        # `info["date_retrait"]` direct et planterait avec un KeyError.
        "date_retrait": None,
        "prix": re.sub(r"\s+", " ", prix_m.group(1)).strip() if prix_m else None,
        "expired_on": expired_m.group(1) if expired_m else None,
        "cover_url": cover_url,
        "url": SITE_BASE + href_m.group(1) if href_m else SITE_BASE,
        "slug": href_m.group(2) if href_m else "",
        "site_name": html.unescape(alt_m.group(1)) if alt_m else "",
    }

def discover_de():
    """Recherche tous les magazines Disney sur Direct Éditeurs via les mots-clés.
    Les magazines marqués 'Trop vieux' (date passée) sont ignorés.

    DE indexe parfois plusieurs entrées par codif pour la même parution (ex: JdM
    apparaît à la fois en n°3854 et n°3854-3855). On garde l'entrée la plus
    récente par 'Paru le' ; à date égale, on préfère le format à tiret (forme
    canonique éditeur + Inducks). Ne PAS préférer le tiret sans regarder la
    date, sinon un dash plus vieux écrase un simple plus récent — typique quand
    l'éditeur publie le simple avant le tiret pour le numéro suivant."""
    s = get_session()
    today = datetime.now().date()
    candidates = {}  # codif → list of info dicts (dédupliqués par numero)
    for kw in KEYWORDS:
        r = s.post(SEARCH_URL, data={"searchParution.title": kw}, timeout=15)
        r.raise_for_status()
        text = r.text
        # Délimite chaque bloc info-mag par la position du suivant.
        starts = [m.start() for m in re.finditer(r'<div class="info-mag"', text)]
        starts.append(len(text))
        for i in range(len(starts) - 1):
            info = parse_block(text[starts[i]:starts[i + 1]])
            if not info:
                continue
            if info["expired_on"]:
                d, m, y = info["expired_on"].split("/")
                if datetime(int(y), int(m), int(d)).date() < today:
                    continue
            lst = candidates.setdefault(info["codif"], [])
            if not any(c["numero"] == info["numero"] for c in lst):
                lst.append(info)

    def freshness(info):
        d = info.get("date_mise_en_vente")
        try:
            dd, mm, yy = d.split("/")
            parsed = datetime(int(yy), int(mm), int(dd))
        except (AttributeError, ValueError):
            parsed = datetime.min
        has_dash = "-" in (info.get("numero") or "")
        return (parsed, has_dash)  # tri décroissant : (date, dash) — dash préféré à date égale

    picked = {codif: max(lst, key=freshness) for codif, lst in candidates.items()}

    # Bi-issue : si le plus récent est sous forme simple "N", on le réécrit en
    # "N-(N+1)" (l'URL reste sur la page simple, c'est la page réellement publiée).
    for codif, info in picked.items():
        info["numero"] = canonical_numero(codif, info.get("numero"))
    return picked

def prefer_newer_mlp(de_results, mlp_index):
    """DE peut avoir plusieurs jours de retard (JdM HS 100% BD n°4 en kiosque et
    chez MLP alors que DE en était encore au n°3) : quand la liste MLP annonce une
    parution différente, plus récente et déjà en vente, c'est elle qu'on retient.
    La liste étant déjà téléchargée par la découverte, on ne charge une fiche
    produit que pour les titres réellement en retard."""
    today = datetime.now(QUIET_TZ).date()
    for codif, info in de_results.items():
        numero, date = mlp_index.get(codif, (None, None))
        d_mlp, d_de = _parse_fr(date), _parse_fr(info.get("date_mise_en_vente"))
        if not numero or not d_mlp or d_mlp > today or (d_de and d_mlp <= d_de) \
                or same_issue(numero, info.get("numero")):
            continue
        mlp_info = fetch_mlp_product(codif)
        if not mlp_info or not same_issue(mlp_info.get("numero"), numero):
            continue
        print(f"  ⏩ {codif} ({info.get('site_name')}) — DE en retard "
              f"(n°{info.get('numero')}), MLP a le n°{mlp_info['numero']}")
        mlp_info["numero"] = canonical_numero(codif, mlp_info["numero"])
        # Le libellé DE est complet, celui de MLP abrégé et tronqué.
        mlp_info["site_name"] = info.get("site_name") or mlp_info["site_name"]
        # Le message sera complété quand DE publiera ce numéro (update_message).
        mlp_info["de_pending"] = True
        de_results[codif] = mlp_info

def known_de_titles(state):
    """Derniers numéros connus des titres suivis chez DE, au format de
    discover_de(). Remplace DE quand il ne répond plus : prefer_newer_mlp() y
    ajoute les parutions plus récentes, et le reste ressort « sans changement »."""
    return {
        codif: {
            "codif": codif,
            "site_name": st.get("name") or "",
            "numero": st["numero"],
            "date_mise_en_vente": st.get("date_mise_en_vente"),
            "date_retrait": st.get("date_retrait"),
            "prix": st.get("prix"),
            "expired_on": None,
            "cover_url": None,
            "url": st["url"],
            "slug": "",
        }
        for codif, st in state.items()
        if codif.isdigit() and st.get("numero") and st.get("url")
        # Les titres suivis chez MLP seulement passent par la découverte MLP.
        and ("mlp.fr" not in st["url"] or st.get("de_pending"))
    }

def discover(state=None):
    """Découverte hybride : Direct Éditeurs (riche, structuré) + MLP en complément
    pour les magazines que DE n'indexe pas (ex: Picsou Soir, Destin de Picsou).
    Les codifs uniquement présents sur MLP sont enrichis via fetch_mlp_product, et
    ceux dont DE n'a pas encore le dernier numéro sont repris de MLP. Si DE est en
    panne ou illisible, le state et MLP prennent le relais.

    `state` sert de mémoire : les codifs déjà connus (déjà notifiés) échappent au
    garde-fou Disney, et les codifs écartés y sont mémorisés (cache négatif)."""
    state = {} if state is None else state
    try:
        de_results = discover_de()
    except Exception as e:
        print(f"⚠️  discover_de échoué : {e}")
        de_results = {}
    _sources["Direct Éditeurs"] = any(i.get("numero") for i in de_results.values())
    if not _sources["Direct Éditeurs"]:
        print("⚠️  Rien d'exploitable chez Direct Éditeurs : relais par MLP")
        de_results = known_de_titles(state)
    mlp_index = discover_mlp()
    _sources["MLP"] = any(numero for numero, _ in mlp_index.values())
    for fam in MLP_FAMILIES:
        mlp_index.update(discover_mlp_family(fam))
    mlp_codifs = set(mlp_index)
    # Retire les codifs blacklistés (liste manuelle + cache négatif), DE comme MLP.
    skip = SKIP_CODIFS | set(state.get(NOT_DISNEY_KEY, {}))
    for codif in skip:
        de_results.pop(codif, None)
    mlp_codifs -= skip

    # Codifs de confiance : override manuel ou déjà présents dans le state (donc
    # déjà validés/notifiés par le passé). Jamais re-filtrés — indispensable pour
    # les titres Disney dont le libellé ne le dit pas ("LES INCONTOURNABLES REV").
    known = set(OVERRIDES) | {k for k in state if k.isdigit()}

    # Garde-fou Disney sur le flux DE. Les mots-clés génériques ("tresors",
    # "meilleur") y ramènent du non-Disney, et contrairement au flux MLP ce flux
    # n'était jusqu'ici filtré par rien. Titre d'abord (gratuit), description MLP
    # seulement en second recours (2 requêtes).
    for codif, info in list(de_results.items()):
        if codif in known or has_disney_marker(info.get("site_name")):
            continue
        mlp_info = fetch_mlp_product(codif)
        if mlp_info and is_disney_mlp(mlp_info):
            continue
        print(f"  🚫 {codif} ({info.get('site_name')}) — non-Disney, ignoré (DE)")
        forget_codif(state, codif, info.get("site_name"))
        de_results.pop(codif)

    prefer_newer_mlp(de_results, mlp_index)

    extras = mlp_codifs - de_results.keys()
    if extras:
        print(f"   ⤷ {len(extras)} magazines MLP-only à enrichir : {', '.join(sorted(extras))}")
    for codif in extras:
        info = fetch_mlp_product(codif)
        if not info:
            continue
        if codif not in known and not is_disney_mlp(info):
            print(f"  🚫 {codif} ({info['site_name']}) — description non-Disney, ignoré")
            forget_codif(state, codif, info.get("site_name"))
            continue
        de_results[codif] = info
    return list(de_results.values())

def has_disney_marker(text):
    """Cherche un marqueur Disney dans un texte (titre ou description) en tolérant
    la troncature MLP à 30 caractères : on teste chaque marqueur amputé de sa
    dernière lettre ("picsou" → "picso"), forme qui matche aussi bien le libellé
    complet que le libellé coupé."""
    t = (text or "").lower()
    return any(m[:-1] in t for m in DISNEY_MARKERS)

def is_disney_mlp(info):
    """Filtre garde-fou : un codif inconnu n'est gardé que si son titre ou sa
    description MLP (panelLog : 'Le concept' + 'Le positionnement linéaire')
    mentionne un terme Disney. Évite d'avoir à maintenir SKIP_CODIFS au fil du
    temps et autorise des KEYWORDS plus larges sans risque."""
    return has_disney_marker(info.get("site_name")) or has_disney_marker(info.get("description"))

def forget_codif(state, codif, label):
    """Mémorise un codif écarté par le garde-fou Disney pour ne plus le
    re-vérifier aux runs suivants (une vingtaine de requêtes MLP économisées par
    run). OVERRIDES et les codifs déjà dans le state étant testés avant, ajouter
    un override suffit à réhabiliter un titre écarté à tort."""
    state.setdefault(NOT_DISNEY_KEY, {})[codif] = label or ""

# ── MLP : page produit (utilisée pour l'enrichissement et le fallback) ────────
# Sert pour deux cas :
#   - récupérer la date de relève prévisionnelle (DE ne l'a jamais pour la parution
#     courante)
#   - scraper toutes les infos d'un magazine MLP-only (que DE n'indexe pas, ex:
#     Picsou Soir codif 18658)
def _mlp_session():
    s = requests.Session()
    s.headers.update(HEADERS)
    r0 = s.get(MLP_URL, timeout=15)
    def vs(name):
        m = re.search(rf'name="{name}"[^>]*value="([^"]*)"', r0.text)
        return m.group(1) if m else ""
    return s, {
        "__VIEWSTATE": vs("__VIEWSTATE"),
        "__VIEWSTATEGENERATOR": vs("__VIEWSTATEGENERATOR"),
        "__EVENTVALIDATION": vs("__EVENTVALIDATION"),
    }

def fetch_mlp_product(codif):
    """POST recherche MLP par codif → page produit.
    Retourne un dict (codif, site_name, numero, date_mise_en_vente, date_retrait, prix,
    cover_url, url, slug, expired_on) ou None si introuvable."""
    try:
        s, viewstate = _mlp_session()
        data = {
            "__EVENTTARGET": "",
            "__EVENTARGUMENT": "",
            **viewstate,
            "ctl00$searchBar$txtSearchByTitre": "",
            "ctl00$searchBar$txtSearchByCode": codif,
            "ctl00$searchBar$imgSearchValide.x": "5",
            "ctl00$searchBar$imgSearchValide.y": "5",
            "ctl00$searchBar$txtMisEnVenteDu": "",
            "ctl00$searchBar$txtMisEnVenteAu": "",
        }
        r1 = s.post(MLP_URL, data=data, timeout=15, allow_redirects=True)
        if "tit_code" not in r1.url:
            return None
        text = r1.text
        def find(suffix):
            m = re.search(
                rf'id="ContentPlaceHolder1_[^"]*{suffix}"[^>]*>([^<]+)</span>',
                text, re.IGNORECASE,
            )
            return m.group(1).strip() if m else None
        def date(j, mo, y):
            jj, mm, yy = find(j), find(mo), find(y)
            return f"{jj}/{mm}/{yy}" if (jj and mm and yy) else None
        # Cover image — l'ordre des attributs varie (src avant ou après id),
        # donc on extrait le tag entier puis le src à l'intérieur.
        img_tag = re.search(r'<img[^>]*id="couverture_1"[^>]*>', text)
        cover = None
        if img_tag:
            src_m = re.search(r'src="([^"]+)"', img_tag.group(0))
            if src_m:
                src = src_m.group(1)
                cover = src if src.startswith("http") else "https://catalogueproduits.mlp.fr/" + src.lstrip("/")
        # Visuels supplémentaires (emplacements 2 et 3) : dos, contenu d'un pack,
        # produit offert… Une clé vide (Key=&Err) = emplacement non rempli.
        extra_images = []
        for i in (2, 3):
            tag = re.search(rf'<img[^>]*id="couverture_{i}"[^>]*>', text)
            src_m = re.search(r'src="([^"]+)"', tag.group(0)) if tag else None
            if not src_m or re.search(r"Key=(&|$)", src_m.group(1)):
                continue
            src = html.unescape(src_m.group(1))
            extra_images.append(src if src.startswith("http") else "https://catalogueproduits.mlp.fr/" + src.lstrip("/"))
        # Numéro : extrait juste les chiffres + suffixe alpha (ex N°593H → 593H)
        num_raw = find("_num") or ""
        num_match = re.search(r"(\d+[A-Z]*)", num_raw)
        # Description ("Le concept" + "Le positionnement linéaire") — utilisée
        # comme garde-fou Disney pour les codifs MLP-only via is_disney_mlp.
        desc_m = re.search(
            r'id="ContentPlaceHolder1_ctl01_panelLog"[^>]*>(.*?)</div>\s*</div>\s*</div>',
            text, re.DOTALL,
        )
        description = ""
        if desc_m:
            description = re.sub(r"<[^>]+>", " ", desc_m.group(1))
            description = re.sub(r"\s+", " ", description).strip()
        return {
            "codif": codif,
            "site_name": find("_tit1") or "",
            "numero": num_match.group(1) if num_match else None,
            "date_mise_en_vente": date("spanJe", "spanMe", "spanAe"),
            "date_retrait": date("spanJs", "spanMs", "spanAs"),
            "prix": find("_prix"),
            "cover_url": cover,
            "extra_images": extra_images,
            "url": r1.url,
            "slug": "",
            "expired_on": None,
            "description": description,
        }
    except Exception as e:
        print(f"  ⚠️  Lookup MLP échoué pour codif {codif} : {e}")
        return None

def parse_mlp_results(text):
    """Extrait {codif: (numéro, date JJ/MM/AAAA)} d'une réponse de recherche MLP.
    Quand un mot-clé n'a qu'UN résultat (ex: "fantomiald", "castor"), MLP redirige
    droit sur la fiche produit au lieu d'afficher une liste : on lit alors le
    titre de sa galerie ("L15190 - FANTOMIALD - n° 40 du 10/11/2026")."""
    found = {}
    # Un morceau par produit : un champ absent ne peut pas être pris au suivant.
    for chunk in re.split(r'<div class="catalogue">', text)[1:]:
        def field(suffix):
            m = re.search(rf'<span id="[^"]*_{suffix}">([^<]*)</span>', chunk)
            return m.group(1).strip() if m else None
        codif = field("titCode")
        if codif:
            found[codif] = (field("parNumero"), (field("dateParution") or "").replace("-", "/"))
    if not found:
        m = re.search(r'title="L(\d+) - [^"]* - n° ?(\w+) du (\d{2}/\d{2}/\d{4})"', text)
        if m:
            found[m.group(1)] = (m.group(2), m.group(3))
    return found

def discover_mlp_family(ss_fam):
    """Liste les magazines MLP d'une sous-famille (ex: D23 = Disney), au format de
    parse_mlp_results. GET simple, sans ASP.NET viewstate."""
    try:
        r = requests.get(MLP_FAMILY_URL.format(ss_fam), headers=HEADERS, timeout=15)
        r.raise_for_status()
        return parse_mlp_results(r.text)
    except Exception as e:
        print(f"⚠️  discover_mlp_family({ss_fam}) échoué : {e}")
        return {}

def discover_mlp():
    """Recherche MLP par chaque mot-clé, dédoublonne par codif, renvoie
    {codif: (numéro, date)}. Les infos détaillées seront ensuite chargées via
    fetch_mlp_product() pour les codifs MLP-only ou en retard chez DE."""
    try:
        s, viewstate = _mlp_session()
        codifs = {}
        for kw in KEYWORDS:
            data = {
                "__EVENTTARGET": "",
                "__EVENTARGUMENT": "",
                **viewstate,
                "ctl00$searchBar$txtSearchByTitre": kw,
                "ctl00$searchBar$txtSearchByCode": "",
                "ctl00$searchBar$imgSearchValide.x": "5",
                "ctl00$searchBar$imgSearchValide.y": "5",
                "ctl00$searchBar$txtMisEnVenteDu": "",
                "ctl00$searchBar$txtMisEnVenteAu": "",
            }
            r = s.post(MLP_URL, data=data, timeout=15, allow_redirects=True)
            codifs.update(parse_mlp_results(r.text))
        return codifs
    except Exception as e:
        print(f"⚠️  discover_mlp échoué : {e}")
        return {}

# ── State ─────────────────────────────────────────────────────────────────────
# encoding="utf-8" explicite : sans lui Python suit la locale de la plateforme
# (cp1252 sous Windows), ce qui écrit un state.json illisible dès qu'un titre
# contient un accent. Le CI tourne sous Linux (UTF-8 par défaut) mais un run
# local en produisait un fichier corrompu.
def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_state(state):
    # Écriture à côté puis remplacement : une run coupée net ne peut pas laisser
    # un fichier à moitié écrit.
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)

# ── Erreurs ───────────────────────────────────────────────────────────────────
# Une notif qui n'a pas pu partir ou un plantage n'interrompt pas la run, mais la
# fait finir en échec : c'est ce qui permet à GitHub de prévenir par e-mail.
_errors = []

def report_error(message):
    print(f"  ❌ {message}")
    _errors.append(message)

# ── Discord ───────────────────────────────────────────────────────────────────
def attach_images(payload):
    """Remplace les liens des images déjà téléchargées par des pièces jointes.
    Avec un simple lien, c'est Discord qui va chercher l'image, et s'il échoue
    chez MLP le message reste sans couverture sans qu'on le sache (JdM HS 100% BD
    n°4). Retourne (payload, fichiers) sans modifier l'original, qui est parfois
    conservé dans le state. Une image non téléchargée ou trop lourde reste un lien."""
    payload = json.loads(json.dumps(payload))
    files, size = {}, 0
    # Liste complète des pièces jointes : à l'édition, Discord retire les autres.
    payload["attachments"] = []
    for embed in payload["embeds"]:
        content, mime = _images.get(embed.get("image", {}).get("url"), (None, None))
        if not content or mime not in UPLOAD_EXT or size + len(content) > MAX_UPLOAD:
            continue
        i, size = len(files), size + len(content)
        filename = f"couverture{i + 1}.{UPLOAD_EXT[mime]}"
        files[f"files[{i}]"] = (filename, content, mime)
        payload["attachments"].append({"id": i, "filename": filename})
        embed["image"]["url"] = f"attachment://{filename}"
    return payload, files

def hide_webhook(error):
    """Texte d'une erreur sans l'adresse du webhook. Les journaux du dépôt sont
    publics, et GitHub ne masque que l'adresse complète : une erreur réseau n'en
    cite que le chemin, qui suffit à poster dans le salon."""
    return re.sub(r"/webhooks/[^\s?'\")]+", "/webhooks/***", str(error))

def webhook_exists():
    """False seulement si Discord répond que le webhook n'existe plus (supprimé
    ou remplacé). Un simple raté réseau ne permet pas de conclure."""
    try:
        return requests.get(DISCORD_WEBHOOK, timeout=15).status_code not in (401, 404)
    except requests.RequestException:
        return True

def _discord_request(method, url, payload, params=None):
    """Envoie au webhook en gérant le rate limit Discord (~5 req/s) :
    retry jusqu'à 4 fois en respectant l'en-tête Retry-After."""
    payload, files = attach_images(payload)
    body = {"data": {"payload_json": json.dumps(payload)}, "files": files} if files else {"json": payload}
    for _ in range(4):
        try:
            r = requests.request(method, url, params=params, timeout=30, **body)
        except (requests.ConnectionError, requests.Timeout) as e:
            raise type(e)(hide_webhook(e)) from None
        if r.status_code == 429:
            retry_after = float(r.json().get("retry_after", 1))
            print(f"  ⏳ Rate limit Discord, attente {retry_after:.1f}s")
            time.sleep(retry_after + 0.3)
            continue
        try:
            r.raise_for_status()
        except requests.HTTPError as e:
            raise requests.HTTPError(hide_webhook(e), response=r) from None
        if files:
            hosted = len(re.findall(r'"image": ?\{"url": ?"https://[^"]*discord[^"]*/attachments/', r.text))
            print(f"  📎 {hosted}/{len(files)} image(s) hébergée(s) par Discord")
        return r
    raise RuntimeError("Discord rate limit non résolu après plusieurs tentatives")

def _post_discord(payload, wait=False):
    """POST le payload au webhook. Avec wait=True, Discord renvoie le message
    créé : on retourne son id (pour pouvoir l'éditer plus tard)."""
    r = _discord_request("POST", DISCORD_WEBHOOK, payload,
                         params={"wait": "true"} if wait else None)
    if wait:
        try:
            return r.json().get("id")
        except ValueError:
            return None
    return None

def _edit_discord(message_id, payload):
    """Remplace le contenu d'un message déjà posté par ce webhook (PATCH).
    La query éventuelle du webhook (ex: ?thread_id=) est conservée."""
    p = urlsplit(DISCORD_WEBHOOK)
    url = urlunsplit((p.scheme, p.netloc, f"{p.path.rstrip('/')}/messages/{message_id}", p.query, ""))
    _discord_request("PATCH", url, payload)

def build_inducks_url(inducks, numero):
    """Construit l'URL Inducks pour un numéro. Format: 'fr/<CODE><ISSUE>' où
    l'issue est cadré à droite sur N caractères, éventuellement avec un préfixe
    lettre pour les HS multi-sous-séries (ex: SPGHS D6 = SPG HS Donald Géant 6).

    `inducks` accepte :
      - str → (code, largeur 5, sans préfixe)        ex: 'PM'
      - (code, largeur)                              ex: ('JMHSN', 3)
      - (code, largeur, préfixe)                     ex: ('SPGHS', 3, 'D')
      - dict {numéro: code complet}                  ex: {'1': 'PMHSCDJ2'}
        pour les one-shots dont la numérotation MLP (toujours 1) ne suit pas
        celle d'Inducks : seul un numéro listé produit un lien."""
    if not inducks or not numero:
        return None
    from urllib.parse import quote_plus
    if isinstance(inducks, dict):
        n = re.match(r"\d+", numero)
        code = inducks.get(n.group(0)) if n else None
        return "https://inducks.org/issue.php?c=" + quote_plus(f"fr/{code}") if code else None
    if isinstance(inducks, tuple):
        if len(inducks) == 3:
            code, pad, prefix = inducks
        else:
            code, pad = inducks
            prefix = ""
    else:
        code, pad, prefix = inducks, 5, ""
    # Bi-issue (ex: 3854-3855) : Inducks utilise la forme courte 3854-55.
    bi = re.match(r"(\d+)-(\d+)", numero)
    if bi:
        nstr = f"{bi.group(1)}-{bi.group(2)[-2:]}"
    else:
        # Strippe le suffixe alpha éventuel (594H → 594) pour la lookup Inducks.
        n = re.match(r"\d+", numero)
        if not n:
            return None
        nstr = n.group(0)
    from urllib.parse import quote_plus
    issue_padded = (prefix + nstr).rjust(pad)
    return "https://inducks.org/issue.php?c=" + quote_plus(f"fr/{code}{issue_padded}")

def image_ok(url):
    """True si l'URL renvoie une vraie image : ni erreur, ni le visuel MLP
    « Visuel en cours de publication ». Le contenu est gardé pour être joint au
    message (voir attach_images)."""
    if not url or "mag_standby" in url:
        return False
    r = None
    for attempt in range(2):  # le serveur de couvertures MLP a des ratés passagers
        try:
            r = requests.get(url, headers=HEADERS, timeout=20)
            if r.status_code < 500:
                break
        except requests.RequestException:
            r = None
        time.sleep(1)
    if r is None or r.status_code != 200 or not r.headers.get("content-type", "").startswith("image/"):
        return False
    if hashlib.md5(r.content).hexdigest() in (MLP_STANDBY_MD5, JOURNAUX_MISSING_MD5):
        return False
    _images[url] = (r.content, r.headers["content-type"].split(";")[0].strip().lower())
    return True

def collect_images(primary, extras):
    """Image principale = première URL valide de `primary` (DE puis MLP) ;
    complétée par les visuels supplémentaires valides, sans doublon, jusqu'à
    MAX_GALLERY. Retourne [] si aucune image principale exploitable."""
    main = next((u for u in primary if image_ok(u)), None)
    if not main:
        return []
    out = [main]
    for u in extras:
        if len(out) >= MAX_GALLERY:
            break
        if u and u not in out and image_ok(u):
            out.append(u)
    return out

def journaux_cover(codif, numero):
    """URL de la couverture de ce numéro sur journaux.fr, ou None.

    ⚠️ Ne jamais déduire l'URL du seul codif : le même code sans suffixe peut être
    un tout autre magazine (L9064H = Les Incontournables, L9064 = presse adulte).
    On exige donc le rayon Enfant, un titre Disney et le bon numéro."""
    global _journaux_sitemap
    if not re.match(r"1\d{4}$", codif):  # « L » remplace le 1 initial du codif
        return None
    try:
        if _journaux_sitemap is None:
            r = requests.get(JOURNAUX_SITEMAP_URL, headers=HEADERS, timeout=30)
            r.raise_for_status()
            _journaux_sitemap = r.text
        for entry in _journaux_sitemap.split("<url>")[1:]:
            img = re.search(rf"https://images\.journaux\.fr/articles/1000x1000/(L{codif[1:]}[A-Z]*)\.jpg", entry)
            loc = re.search(r"<loc>([^<]+/Enfant-4/[^<]+)</loc>", entry)
            if not img or not loc:
                continue
            page = requests.get(html.unescape(loc.group(1)).rstrip("/"), headers=HEADERS, timeout=20)
            m = re.search(rf'"code":"{img.group(1)}","titre":"([^"]*)","numero":(\d+)', page.text)
            if m and has_disney_marker(m.group(1)) and same_issue(m.group(2), numero):
                return img.group(0)
    except requests.RequestException as e:
        print(f"  ⚠️  Couverture journaux.fr indisponible pour {codif} : {e}")
    return None

def find_images(codif, numero, primary, extras):
    """Images d'un numéro : DE et MLP d'abord, journaux.fr en dernier recours."""
    return collect_images(primary, extras) or collect_images([journaux_cover(codif, numero)], [])

def apply_images(payload, images, page_url):
    """Place les images dans le payload : la 1re dans l'encadré principal, les
    suivantes dans des embeds « image seule » qui partagent le même `url` →
    Discord les fusionne en galerie dans l'encadré."""
    main = payload["embeds"][0]
    payload["embeds"] = [main]
    main.pop("image", None)
    if images:
        main["image"] = {"url": images[0]}
        for u in images[1:]:
            payload["embeds"].append({"url": page_url, "image": {"url": u}})
    return payload

def build_magazine_payload(name, emoji, color, info, inducks_code=None, images=None, timestamp=None):
    """Construit le message Discord d'un numéro (envoi initial comme édition)."""
    # Les libellés MLP sont en majuscules et tronqués à 30 caractères
    # ("MEILLEURS DES TRESORS DE PICSO") : quand la source est MLP on préfère le
    # nom d'affichage (override si défini, sinon le libellé brut en repli).
    if "mlp.fr" in info["url"]:
        title_tail = name or info["site_name"]
    else:
        title_tail = info["site_name"] or name
    full_title = f"{title_tail} N°{info['numero']}" if info["numero"] else title_tail
    source = "catalogueproduits.mlp.fr" if "mlp.fr" in info["url"] else "direct-editeurs.fr"
    inducks_url = build_inducks_url(inducks_code, info["numero"])
    embed = {
        "title": f"{emoji} {full_title}",
        "url": info["url"],
        "color": color,
        "fields": [],
        "footer": {"text": f"Source : {source}"},
        "timestamp": timestamp or datetime.utcnow().isoformat(),
    }
    if inducks_url:
        embed["description"] = f"[📋 Sommaire sur Inducks]({inducks_url})"
    if info["date_mise_en_vente"]:
        embed["fields"].append({"name": "📅 En kiosque depuis", "value": info["date_mise_en_vente"], "inline": True})
    if info.get("date_retrait"):
        embed["fields"].append({"name": "🗓️ Jusqu'au", "value": info["date_retrait"], "inline": True})
    if info.get("prix"):
        embed["fields"].append({"name": "💶 Prix", "value": info["prix"], "inline": True})
    # REV (Remis En Vente) et pochettes = ré-éditions/lots, pas une vraie nouveauté.
    is_rev = bool(re.search(r"\b(REV|POCH(?:ETTE)?)\b", name, re.IGNORECASE))
    headline = "🔁 **Remis en vente !**" if is_rev else "🆕 **Nouveau numéro disponible !**"
    # L'en-tête dit déjà « Remis en vente » : on retire le « REV » / « (REV) »
    # du nom pour ne pas le répéter (\b évite de toucher « REVUE »).
    shown = name
    if is_rev:
        shown = re.sub(r"\s*\(\s*REV\s*\)|\s*\bREV\b", "", name, flags=re.IGNORECASE).strip(" -–—") or name
    payload = {
        "content": f"{headline} — {shown}",
        "embeds": [embed],
    }
    if images is None:  # appel sans sélection préalable : comportement historique
        images = [info["cover_url"]] if info.get("cover_url") else []
    return apply_images(payload, images, info["url"])

def send_discord(name, emoji, color, info, inducks_code=None, images=None):
    payload = build_magazine_payload(name, emoji, color, info, inducks_code, images)
    message_id = _post_discord(payload, wait=True)
    print(f"  ✅ Notification Discord envoyée pour {name} n°{info['numero']}"
          + (f" ({len(images)} images)" if images and len(images) > 1 else ""))
    return message_id, payload

def stop_cover_tracking(st):
    """Fin du suivi de couverture. L'id du message est conservé s'il sert encore
    à compléter la notif quand DE publiera le numéro."""
    st.pop("cover_pending", None)
    st.pop("pending_payload", None)
    if st.get("de_pending"):
        st["cover_done"] = True
    else:
        st.pop("message_id", None)
        st.pop("cover_done", None)

def update_message(st, name, emoji, color, info, inducks_code=None):
    """Notif partie de MLP parce que DE était en retard : on ÉDITE le message
    quand DE publie à son tour ce numéro (lien, date, couverture), ou avant cela
    si la couverture n'y a pas été jointe. Aucune nouvelle notif. Retourne True
    si le state a changé."""
    mlp = fetch_mlp_product(info["codif"])
    if not mlp or not same_issue(mlp.get("numero"), info["numero"]):
        mlp = {}
    # DE n'a pas la date de retrait et son prix est parfois faux : MLP prime.
    info["date_retrait"] = mlp.get("date_retrait") or st.get("date_retrait")
    info["prix"] = mlp.get("prix") or st.get("prix") or info.get("prix")
    images = find_images(info["codif"], info["numero"], [info.get("cover_url"), mlp.get("cover_url")],
                         mlp.get("extra_images") or [])
    if not images and not st.get("cover_pending"):
        return False  # raté passager : ne pas effacer l'image déjà affichée
    payload = build_magazine_payload(name, emoji, color, info, inducks_code, images,
                                     timestamp=st.get("detected_at"))
    try:
        _edit_discord(st["message_id"], payload)
    except requests.HTTPError as e:
        if e.response is None or e.response.status_code != 404:
            print(f"   ❌ Édition Discord échouée (on réessaiera) : {e}")
            return False
        print("   ⏹️  Message supprimé, rien à compléter")
        st.pop("de_pending")
        stop_cover_tracking(st)
        return True
    except (requests.RequestException, RuntimeError) as e:
        print(f"   ❌ Édition Discord échouée (on réessaiera) : {e}")
        return False
    print(f"  ✏️  Message mis à jour : {name} n°{info['numero']}")
    st.update({k: info[k] for k in ("numero", "date_mise_en_vente", "date_retrait", "prix", "url")})
    if "mlp.fr" not in info["url"]:
        st.pop("de_pending")
    if images:
        stop_cover_tracking(st)
    else:
        st["pending_payload"] = payload
    return True

def reveal_magazine_covers(state, magazines):
    """Notifs magazines parties sans couverture (MLP servait « Visuel en cours de
    publication ») : à chaque run, on recherche les images et, dès qu'il y en a
    une vraie, on ÉDITE le message (aucune nouvelle notif). Suivi abandonné à la
    relève, si un numéro plus récent est sorti, ou si le message a disparu."""
    current = {m["codif"]: m for m in magazines}
    today = datetime.now().date()
    updated = False
    for codif, st in state.items():
        if not codif.isdigit() or not isinstance(st, dict) or not st.get("cover_pending"):
            continue
        def _stop(reason):
            print(f"   ⏹️  {st.get('name')} n°{st.get('numero')} : suivi couverture arrêté ({reason})")
            stop_cover_tracking(st)
        retrait = st.get("date_retrait")
        try:
            d, m, y = retrait.split("/")
            expired = datetime(int(y), int(m), int(d)).date() < today
        except (AttributeError, ValueError):
            expired = False
        cur = current.get(codif)
        if cur and is_older_issue(cur, st):
            cur = None  # DE en retard : ni nouveau numéro, ni la bonne couverture
        if expired or (cur and cur.get("numero") and not same_issue(cur["numero"], st.get("numero"))):
            _stop("relevé" if expired else "nouveau numéro")
            updated = True
            continue
        mlp = fetch_mlp_product(codif)
        mlp_ok = mlp and same_issue(mlp.get("numero"), st.get("numero"))
        primary = ([cur.get("cover_url")] if cur else []) + ([mlp.get("cover_url")] if mlp_ok else [])
        extras = (list(cur.get("extra_images") or []) if cur else []) + (list(mlp.get("extra_images") or []) if mlp_ok else [])
        images = find_images(codif, st.get("numero"), primary, extras)
        if not images:
            continue
        payload = apply_images(st["pending_payload"], images, st["pending_payload"]["embeds"][0]["url"])
        try:
            _edit_discord(st["message_id"], payload)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                _stop("message supprimé")
                updated = True
            else:
                print(f"   ❌ Édition Discord échouée (on réessaiera) : {e}")
            continue
        print(f"   ✏️  Couverture ajoutée : {st.get('name')} n°{st.get('numero')} ({len(images)} images)")
        stop_cover_tracking(st)
        updated = True
    return updated

# ── Glénat (BD Disney) ────────────────────────────────────────────────────────
# Deux événements distincts peuvent notifier pour un même album, parfois à des
# mois d'intervalle :
#   1. ANNONCE — l'album apparaît « à paraître » (tag `soon`)            → 📢
#   2. SORTIE  — sa date de parution est atteinte (tag `new` / date)     → 📚
# Un album du fonds (aucun tag) qui apparaît est enregistré en silence pour ne
# pas notifier d'anciens albums (ex: bloc « à découvrir »). Au tout premier run
# (aucune clé `glenat:`), on seed tout en silence.
_GLENAT_CARD_RE = re.compile(
    r'<a[^>]*href="(/glenat-disney/[a-z0-9-]+-(\d{13})/)"(.*?)</a>',
    re.DOTALL | re.IGNORECASE,
)
_GLENAT_TITLE_RE = re.compile(r'class="[^"]*\bTitle\b[^"]*"[^>]*>([^<]+)<')
_GLENAT_ARIA_RE = re.compile(r'aria-label="([^"]+)"')
_GLENAT_DATE_RE = re.compile(r'class="[^"]*\bReleaseDate\b[^"]*"[^>]*>\s*(\d{2}/\d{2}/\d{4})')
_GLENAT_TAG_RE = re.compile(r'type="(soon|new)"')

def _parse_glenat_cards(text):
    """Extrait les cartes BD Disney : ean, titre, date (dd/mm/yyyy), tag, url.
    `tag` vaut 'soon' (à paraître), 'new' (sortie récente) ou None (fonds)."""
    out, seen = [], set()
    for href, ean, body in _GLENAT_CARD_RE.findall(text):
        if ean in seen:
            continue
        seen.add(ean)
        tm = _GLENAT_TITLE_RE.search(body) or _GLENAT_ARIA_RE.search(body)
        dm = _GLENAT_DATE_RE.search(body)
        tag = _GLENAT_TAG_RE.search(body)
        out.append({
            "ean": ean,
            "title": html.unescape(tm.group(1)).strip() if tm else None,
            "date": dm.group(1) if dm else None,
            "tag": tag.group(1) if tag else None,
            "url": GLENAT_BASE + href,
        })
    return out

def discover_glenat():
    """Liste les BD Disney de la page collection Glénat (page 1, récent→ancien)."""
    try:
        r = requests.get(GLENAT_COLLECTION_URL, headers=HEADERS, timeout=20)
        r.raise_for_status()
        r.encoding = "utf-8"  # le serveur annonce ISO-8859-1 à tort → forcer UTF-8
        return _parse_glenat_cards(r.text)
    except Exception as e:
        print(f"⚠️  discover_glenat échoué : {e}")
        return []

def probe_glenat_cover(ean, date_fr=None):
    """Cherche la couverture d'un album directement sur le CDN Hachette, même
    quand la fiche Glénat affiche encore le placeholder. Essaie l'année en cours
    d'abord (cas le plus fréquent pour une annonce), puis l'année de parution et
    les années voisines. Retourne l'URL 500x500 (format de la fiche) ou None."""
    this_year = datetime.now().year
    years = [this_year]
    try:
        parution_year = int((date_fr or "").split("/")[2])
    except (IndexError, ValueError):
        parution_year = None
    for y in (parution_year, this_year - 1, this_year + 1):
        if y and y not in years:
            years.append(y)
    for y in years:
        try:
            r = requests.head(GLENAT_CDN_ORIGINAL.format(year=y, ean=ean),
                              headers=HEADERS, timeout=10, allow_redirects=True)
        except requests.RequestException:
            continue
        if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
            return GLENAT_CDN_COVER.format(year=y, ean=ean)
    return None

def fetch_glenat_product(url, date_fr=None):
    """Enrichit un album via sa fiche : cover HD, prix, série, collection, résumé.
    Tout est dans le blob __NEXT_DATA__ (props.pageProps.data). Si la fiche n'a
    pas encore de couverture, on la cherche directement sur le CDN Hachette."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        r.raise_for_status()
        r.encoding = "utf-8"
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.DOTALL)
        if not m:
            return {}
        d = json.loads(m.group(1))["props"]["pageProps"]["data"]
        ean = d.get("ean", "")
        cov = re.search(
            rf'https://media\.hachette\.fr/fit-in/\d+x\d+/imgArticle/GLENAT/\d+/{ean}-001-X\.jpe?g[^"\\]*',
            r.text,
        )
        resume = re.sub(r"<[^>]+>", "", html.unescape(d.get("resume") or "")).strip()
        if cov:
            # html.unescape : l'URL brute contient &amp; (encodé HTML) → &
            cover_url = html.unescape(cov.group(0))
        else:
            ean = ean or (re.search(r"(\d{13})/?$", url) or [None, None])[1]
            cover_url = probe_glenat_cover(ean, date_fr) if ean else None
            if cover_url:
                print(f"  🖼️  Couverture absente de la fiche, trouvée sur le CDN : {cover_url}")
        return {
            "title": d.get("titre_de_couverture"),
            "serie": d.get("serie_label"),
            "collection": d.get("collection_label"),
            "prix": d.get("prix_ttc"),
            "pages": d.get("page"),  # nombre de pages (provisoire avant parution)
            "tome": d.get("numero_de_tome"),
            "resume": resume,
            "cover_url": cover_url,
        }
    except Exception as e:
        print(f"  ⚠️  Fiche Glénat échouée ({url}) : {e}")
        return {}

def build_glenat_payload(item, enrich, kind):
    """Payload Discord d'un album BD Disney Glénat. kind = 'announced' | 'released'."""
    title = enrich.get("title") or item["title"] or "BD Disney"
    if kind == "released":
        emoji, color = "📚", 0x009688
        headline = "📚 **BD Disney en librairie !**"
        date_label = "📅 En librairie le"
    else:
        emoji, color = "📆", 0x3F51B5
        headline = "📢 **Nouvelle BD Disney annoncée !**"
        date_label = "🗓️ Parution prévue le"
    embed = {
        "title": f"{emoji} {title}",
        "url": item["url"],
        "color": color,
        "fields": [],
        "footer": {"text": "Source : glenat.com (Glénat Disney)"},
        "timestamp": datetime.utcnow().isoformat(),
    }
    desc = []
    if enrich.get("serie"):
        desc.append(f"*Série : {enrich['serie']}*")
    if enrich.get("resume"):
        txt = enrich["resume"]
        desc.append(txt[:300] + ("…" if len(txt) > 300 else ""))
    if kind == "released":
        try:
            tome = str(int(enrich.get("tome")))
        except (TypeError, ValueError):
            tome = None
        inducks_url = build_inducks_url(GLENAT_INDUCKS.get(enrich.get("serie")), tome)
        if inducks_url:
            desc.append(f"[📋 Sommaire sur Inducks]({inducks_url})")
    if desc:
        embed["description"] = "\n".join(desc)
    if item.get("date"):
        embed["fields"].append({"name": date_label, "value": item["date"], "inline": True})
    if enrich.get("prix"):
        embed["fields"].append({"name": "💶 Prix", "value": f"{enrich['prix']} €", "inline": True})
    try:
        pages = int(enrich.get("pages") or 0)
    except (TypeError, ValueError):
        pages = 0
    if pages > 0:
        embed["fields"].append({"name": "📖 Pages", "value": str(pages), "inline": True})
    if enrich.get("collection"):
        embed["fields"].append({"name": "📚 Collection", "value": enrich["collection"], "inline": True})
    if enrich.get("cover_url"):
        embed["image"] = {"url": enrich["cover_url"]}
    return {"content": f"{headline} — {title}", "embeds": [embed]}

def send_glenat_discord(item, enrich, kind):
    """Notifie un album BD Disney Glénat. Retourne l'id du message Discord."""
    message_id = _post_discord(build_glenat_payload(item, enrich, kind), wait=True)
    print(f"  ✅ Notif Glénat envoyée ({kind}) : {enrich.get('title') or item['title']}")
    return message_id

def reveal_glenat_covers(state):
    """Annonces parties sans couverture (image pas encore en ligne au moment de
    l'annonce) : on re-sonde le CDN à chaque run jusqu'à la sortie et, dès que
    l'image apparaît, on ÉDITE le message d'annonce pour l'ajouter. Aucune
    nouvelle notification : l'édition d'un message Discord est silencieuse.
    Sans message_id (annonces antérieures à ce mécanisme), rien à faire.
    Retourne True si le state a changé."""
    updated = False
    for key, st in state.items():
        if not key.startswith(GLENAT_KEY_PREFIX) or not isinstance(st, dict):
            continue
        if not st.get("message_id") or st.get("released_at") or st.get("cover_url"):
            continue
        ean = key[len(GLENAT_KEY_PREFIX):]
        if not probe_glenat_cover(ean, st.get("date_parution")):
            continue
        # La sonde a trouvé l'image : on recharge la fiche pour un embed complet.
        enrich = fetch_glenat_product(st["url"], st.get("date_parution"))
        if not enrich.get("cover_url"):
            continue
        item = {"url": st["url"], "title": st.get("title"), "date": st.get("date_parution")}
        try:
            _edit_discord(st["message_id"], build_glenat_payload(item, enrich, "announced"))
            print(f"   ✏️  Couverture ajoutée à l'annonce : {st.get('title')} ({ean})")
            st["cover_url"] = enrich["cover_url"]
            updated = True
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                # Message supprimé côté Discord : on arrête de le suivre.
                print(f"   ⚠️  Annonce introuvable sur Discord, suivi abandonné : {st.get('title')}")
                st["message_id"] = None
                updated = True
            else:
                print(f"   ❌ Édition Discord échouée (on réessaiera) : {e}")
        except Exception as e:
            print(f"   ❌ Édition Discord échouée (on réessaiera) : {e}")
    return updated

def check_glenat(state):
    """Surveille les BD Disney Glénat. Retourne True si le state a changé.
    Clés `glenat:<EAN>`. 1er run (aucune clé glenat:) = seed silencieux."""
    print("\n📚 Découverte des BD Disney (Glénat)…")
    items = discover_glenat()
    # Des cartes sans aucune date = page illisible : les traiter classerait en
    # silence les nouveaux albums dans le fonds de catalogue.
    _sources["Glénat"] = any(i.get("date") for i in items)
    if not _sources["Glénat"]:
        print("   (aucune carte récupérée — state Glénat inchangé)")
        return False
    print(f"   {len(items)} BD Disney en page 1")

    seeding = not any(k.startswith(GLENAT_KEY_PREFIX) for k in state)
    if seeding:
        print("   🌱 1er run Glénat : seed silencieux (aucune notif)")
    today = datetime.now().date()
    now = datetime.utcnow().isoformat()
    updated = False

    for item in items:
        key = GLENAT_KEY_PREFIX + item["ean"]
        live_date = _parse_fr(item.get("date"))
        is_out = (live_date is not None and live_date <= today) or item.get("tag") == "new"
        st = state.get(key)

        # ── Seed : on enregistre tout sans notifier ──────────────────────────
        if seeding:
            state[key] = {
                "title": item["title"], "date_parution": item.get("date"),
                "url": item["url"], "announced_at": now,
                "released_at": now if is_out else None, "seeded": True,
            }
            updated = True
            continue

        # ── Nouvel album jamais vu ───────────────────────────────────────────
        if st is None:
            tag = item.get("tag")
            if tag == "soon":
                kind = "announced"
            elif tag == "new":
                kind = "released"
            else:
                # Fonds de catalogue sans tag (souvent un bloc « à découvrir ») :
                # on l'enregistre en silence pour ne pas notifier d'anciens albums.
                # NB : on classe une *première apparition* au tag seul ; la date
                # (is_out) ne sert qu'à la transition d'un album déjà connu.
                state[key] = {
                    "title": item["title"], "date_parution": item.get("date"),
                    "url": item["url"], "announced_at": now,
                    "released_at": now if is_out else None, "backfilled": True,
                }
                updated = True
                continue
            enrich = fetch_glenat_product(item["url"], item.get("date"))
            print(f"   🆕 {item['title']} ({item['ean']}) → {kind}")
            try:
                message_id = send_glenat_discord(item, enrich, kind)
            except Exception as e:
                # Pas d'enregistrement dans le state : on réessaie à la prochaine run.
                report_error(f"Notif Glénat non envoyée, on réessaiera ({item['title']}) : {e}")
                continue
            state[key] = {
                "title": enrich.get("title") or item["title"],
                "serie": enrich.get("serie"),
                "date_parution": item.get("date"),
                "prix": enrich.get("prix"),
                "pages": enrich.get("pages"),
                "url": item["url"],
                "cover_url": enrich.get("cover_url"),
                "announced_at": now,
                "released_at": now if kind == "released" else None,
                "detected_at": now,
                # Id du message d'annonce : permet d'y ajouter la couverture
                # plus tard (édition) si elle n'était pas encore en ligne.
                "message_id": message_id,
            }
            updated = True
            save_state(state)
            time.sleep(1)
            continue

        # ── Album connu : notif « sortie » quand la date est atteinte ────────
        if st.get("released_at") is None and is_out:
            enrich = fetch_glenat_product(item["url"], item.get("date"))
            print(f"   📚 {item['title']} ({item['ean']}) → date atteinte (released)")
            try:
                send_glenat_discord(item, enrich, "released")
            except Exception as e:
                report_error(f"Notif Glénat non envoyée, on réessaiera ({item['title']}) : {e}")
                continue
            st["released_at"] = now
            st["date_parution"] = item.get("date")
            if enrich.get("prix"):
                st["prix"] = enrich["prix"]
            if enrich.get("cover_url"):
                st["cover_url"] = enrich["cover_url"]
            updated = True
            save_state(state)
            time.sleep(1)

    # Couvertures arrivées après l'annonce (indépendant de la page 1).
    if not seeding and reveal_glenat_covers(state):
        updated = True

    return updated

# ── Surveillance des sources ──────────────────────────────────────────────────
def build_health_payload(source, since, recovered=False):
    """Alerte « source muette », ou sa version éditée une fois la source revenue."""
    missing, meanwhile = SOURCES[source]
    since_fr = datetime.fromisoformat(since).astimezone(QUIET_TZ).strftime("%d/%m/%Y à %Hh%M")
    if recovered:
        back = datetime.now(QUIET_TZ).strftime("%d/%m/%Y à %Hh%M")
        content = f"✅ **{source} fonctionne de nouveau**"
        text, color = f"En panne du {since_fr} au {back}.", 0x2ECC71
    else:
        content = f"⚠️ **{source} ne donne plus rien**"
        text = (f"Le bot n'y trouve {missing} depuis le {since_fr}. Le site est en panne, "
                f"ou il a changé et le script est à adapter.\n{meanwhile}")
        color = 0xE67E22
    return {"content": content, "embeds": [{"description": text, "color": color}]}

def check_health(state):
    """Prévient quand une source ne renvoie plus rien ALERT_AFTER runs de suite.
    Une seule alerte par panne ; au retour de la source, le message est ÉDITÉ
    (aucune nouvelle notif). Retourne True si le state a changé."""
    health = state.setdefault(HEALTH_KEY, {})
    updated = False
    for source, ok in _sources.items():
        h = health.get(source)
        if ok:
            if not h:
                continue
            if h.get("message_id"):
                try:
                    _edit_discord(h["message_id"], build_health_payload(source, h["since"], recovered=True))
                except Exception as e:
                    # Sans importance : l'alerte reste affichée telle quelle.
                    print(f"⚠️  Alerte {source} non mise à jour : {e}")
            print(f"✅ {source} fonctionne de nouveau")
            del health[source]
            updated = True
            continue
        if h and h.get("alerted"):
            print(f"⚠️  {source} toujours muet (alerte déjà envoyée)")
            continue
        if not h:
            h = health[source] = {"since": datetime.now(QUIET_TZ).isoformat(timespec="seconds"), "runs": 0}
        h["runs"] += 1
        updated = True
        print(f"⚠️  {source} ne renvoie rien ({h['runs']} run(s) de suite)")
        if h["runs"] >= ALERT_AFTER:
            try:
                h["message_id"] = _post_discord(build_health_payload(source, h["since"]), wait=True)
                h["alerted"] = True
            except Exception as e:
                report_error(f"Alerte {source} non envoyée, on réessaiera : {e}")
    if not health:
        del state[HEALTH_KEY]
    return updated

# ── Main ──────────────────────────────────────────────────────────────────────
def check_magazine(state, info):
    """Compare un magazine au state et notifie s'il y a un nouveau numéro.
    Retourne True si le state a changé."""
    codif = info["codif"]
    ov = OVERRIDES.get(codif, {})
    name = ov.get("name") or info["site_name"] or f"Magazine {codif}"
    emoji = ov.get("emoji", DEFAULT_EMOJI)
    color = ov.get("color", DEFAULT_COLOR)

    print(f"{emoji} {name} (codif {codif})")
    numero = info["numero"]
    if not numero:
        print("  ⚠️  Pas de numéro détecté, skip")
        return False

    last_known = state.get(codif, {}).get("numero")
    if last_known and same_issue(last_known, numero):
        print(f"  ✔️  Pas de changement (n°{numero})")
        st = state[codif]
        from_de = "mlp.fr" not in info["url"]
        cover_missing = not st.get("cover_done") and not st.get("cover_pending")
        if st.get("de_pending") and st.get("message_id") and (from_de or cover_missing):
            return update_message(st, name, emoji, color, info, ov.get("inducks"))
        return False
    # Un numéro repris de MLP peut disparaître le temps d'une panne MLP : DE,
    # en retard, ressort alors l'ancien, qu'il ne faut pas renotifier.
    if last_known and is_older_issue(info, state[codif]):
        print(f"  ⏪ n°{numero} antérieur au n°{last_known} déjà connu, ignoré")
        return False

    print(f"  🆕 Nouveau numéro : n°{numero} (précédent : {last_known})")
    # Enrichissement MLP : on l'interroge systématiquement à la notif pour
    # avoir date_retrait (DE ne l'a pas) ET corriger le prix (DE est parfois
    # désynchro — ex: JdM affiché 4,9€ alors que le vrai prix MLP est 5,9€).
    # Garde-fou : on ne copie depuis MLP que si la base numérique correspond
    # (DE="3858" ou "3858-3859" ↔ MLP="3858H" : même magazine, prix valide ;
    # mais si MLP est en retard et renvoie 3856, on ne mélange pas).
    mlp_info = fetch_mlp_product(codif) if "mlp.fr" not in info["url"] else None
    mlp_match = mlp_info if (mlp_info and same_issue(mlp_info.get("numero"), numero)) else None
    if mlp_match:
        if not info.get("date_retrait"):
            info["date_retrait"] = mlp_info.get("date_retrait")
        if mlp_info.get("prix"):
            info["prix"] = mlp_info["prix"]
    elif mlp_info:
        print(f"  ⚠️  MLP renvoie n°{mlp_info.get('numero')} ≠ DE n°{numero} — pas d'enrichissement")
    # Numéro déjà retiré de la vente : on enregistre dans le state pour garder
    # la trace, mais on ne notifie pas (analogue au filtre 'Trop vieux' DE,
    # appliqué au flux MLP qui ne pré-filtre pas).
    notify = True
    retrait = _parse_fr(info.get("date_retrait"))
    if retrait and retrait < datetime.now().date():
        notify = False
        print(f"  🔇 Périmé ({info['date_retrait']}) — ajouté au state sans notif")
    message_id = payload = None
    images = []
    if notify:
        # Couverture DE (ou MLP pour les titres MLP-only), MLP en secours,
        # puis les visuels supplémentaires MLP (dos, contenu des packs…).
        primary = [info.get("cover_url")] + ([mlp_match.get("cover_url")] if mlp_match else [])
        extras = list(info.get("extra_images") or []) + (list(mlp_match.get("extra_images") or []) if mlp_match else [])
        images = find_images(codif, numero, primary, extras)
        if not images:
            print("  ⏳ Couverture pas encore publiée — notif sans image, ajout dès qu'elle arrive")
        try:
            message_id, payload = send_discord(name, emoji, color, info,
                                               inducks_code=ov.get("inducks"), images=images)
        except Exception as e:
            report_error(f"Notif non envoyée, on réessaiera ({name} n°{numero}) : {e}")
            return False
    state[codif] = {
        "name": name,
        "numero": numero,
        "date_mise_en_vente": info["date_mise_en_vente"],
        "date_retrait": info["date_retrait"],
        "prix": info.get("prix"),
        "url": info["url"],
        "inducks_url": build_inducks_url(ov.get("inducks"), numero),
        "detected_at": datetime.utcnow().isoformat(),
    }
    if notify and not images and message_id:
        # Couverture en attente : on garde de quoi éditer le message plus tard.
        state[codif].update({"message_id": message_id, "cover_pending": True,
                             "pending_payload": payload})
    if notify and info.get("de_pending") and message_id:
        state[codif].update({"message_id": message_id, "de_pending": True, "cover_done": bool(images)})
    if notify:
        # Enregistré tout de suite : si la run plante plus loin, la suivante ne
        # renverra pas cette notif.
        save_state(state)
        # Throttle pour rester sous la limite Discord (~5 webhooks/s).
        time.sleep(1)
    return True

def main():
    # Heures calmes : on quitte avant tout, sans même charger l'état (la
    # première run en sortie de plage repèrera les nouveautés de la nuit).
    hour = datetime.now(QUIET_TZ).hour
    in_quiet = (QUIET_START <= hour) or (hour < QUIET_END) if QUIET_START > QUIET_END \
               else (QUIET_START <= hour < QUIET_END)
    if in_quiet:
        print(f"😴 Heures calmes ({QUIET_START}h-{QUIET_END}h Paris, il est {hour}h) — run sautée.")
        return

    if not webhook_exists():
        sys.exit("❌ Le webhook Discord n'existe plus : mettre à jour le secret DISCORD_WEBHOOK. "
                 "Rien n'est perdu, les nouveautés partiront ensuite.")

    state = load_state()
    updated = False

    print("🔎 Découverte des magazines Disney (Direct Éditeurs + MLP)…")
    skipped_before = len(state.get(NOT_DISNEY_KEY, {}))
    magazines = discover(state)
    # discover() peut avoir enrichi le cache négatif : il faut le persister.
    if len(state.get(NOT_DISNEY_KEY, {})) != skipped_before:
        updated = True
    print(f"   {len(magazines)} magazines trouvés\n")

    # Chaque magazine est isolé : des données illisibles sur l'un ne doivent pas
    # empêcher de notifier les autres.
    for info in magazines:
        try:
            if check_magazine(state, info):
                updated = True
        except Exception as e:
            report_error(f"Erreur inattendue sur le codif {info.get('codif')} : {e!r}")

    # Couvertures arrivées après coup : édition silencieuse des notifs envoyées
    # sans image. Isolé : une erreur ici ne doit pas interrompre la run.
    try:
        if reveal_magazine_covers(state, magazines):
            updated = True
    except Exception as e:
        report_error(f"Suivi des couvertures ignoré (erreur inattendue) : {e!r}")

    # BD Disney chez Glénat (même webhook, même state.json). Isolé du flux
    # magazines : une erreur ici ne doit pas interrompre la run.
    try:
        if check_glenat(state):
            updated = True
    except Exception as e:
        report_error(f"Bloc Glénat ignoré (erreur inattendue) : {e!r}")
        _sources["Glénat"] = False

    if check_health(state):
        updated = True

    if updated:
        save_state(state)
        print("\n💾 State mis à jour.")
    else:
        print("\n✅ Aucun nouveau numéro détecté.")

    if _errors:
        sys.exit(f"\n❌ {len(_errors)} erreur(s) pendant la run :\n- " + "\n- ".join(_errors))

if __name__ == "__main__":
    main()
