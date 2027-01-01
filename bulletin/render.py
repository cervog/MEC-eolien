"""Mise en forme du bulletin (HTML pour le mail + objet)."""

import re
from html import escape, unescape
from pathlib import Path

import pandas as pd
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import analysis as an
from . import indicators as ind
from . import prevision as pv
from .sources import FRONTIERES, VOISINS_PRIX, MarketData

SEUIL_RETOURS_MW = 100  # en dessous, les retours sont seulement comptés dans le total

JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
        "septembre", "octobre", "novembre", "décembre"]


def nombre(x, decimales: int = 0) -> str:
    """Format français : espace fine insécable en séparateur de milliers, virgule décimale."""
    if x is None or pd.isna(x):
        return "–"
    s = f"{x:,.{decimales}f}"
    return s.replace(",", " ").replace(".", ",")


def pourcent(x, decimales: int = 0) -> str:
    return "–" if x is None or pd.isna(x) else f"{nombre(100 * x, decimales)} %"


def date_longue(ts: pd.Timestamp) -> str:
    return f"{JOURS[ts.weekday()]} {ts.day} {MOIS[ts.month - 1]} {ts.year}"


def date_courte(ts) -> str:
    """« 14/10 23h », avec l'année si ce n'est pas l'année en cours : « 11/09/27 00h »."""
    if ts is None or pd.isna(ts):
        return "–"
    ts = pd.Timestamp(ts)
    return ts.strftime("%d/%m %Hh" if ts.year == pd.Timestamp.now().year else "%d/%m/%y %Hh")


def heure(ts) -> str:
    return pd.Timestamp(ts).strftime("%Hh%M")


def duree(heures: float) -> str:
    """3.25 -> « 3h15 », 0 -> « 0 »."""
    if not heures:
        return "0"
    h, m = divmod(round(heures * 60), 60)
    return f"{h}h{m:02d}" if m else f"{h}h"


def couleur_prix(p: float, lo: float, hi: float) -> str:
    """Fond de cellule : bleu si négatif, puis dégradé vert → rouge."""
    if pd.isna(p):
        return "#eeeeee"
    if p < 0:
        return "#9ecae1"
    t = 0.0 if hi <= lo else (p - lo) / (hi - lo)
    r = int(120 + 135 * t)
    g = int(200 - 110 * t)
    return f"#{r:02x}{g:02x}78"


def fondamentaux(hier: an.DayFactors, auj: an.DayFactors) -> list[dict]:
    """Lignes du tableau « hier / aujourd'hui / écart » de l'analyse des prix."""
    def ligne(label, unite, a, b, d=1, sens=None):
        ecart = None if a is None or b is None or pd.isna(a) or pd.isna(b) else b - a
        couleur = "#374151"
        if ecart is not None and sens:  # sens : +1 si une hausse pousse les prix vers le haut
            couleur = "#b91c1c" if ecart * sens > 0 else "#15803d"
        return {"label": label, "unite": unite, "hier": nombre(a, d), "auj": nombre(b, d),
                "ecart": "–" if ecart is None else ("+" if ecart > 0 else "") + nombre(ecart, d),
                "couleur": couleur}

    spot = lambda f: f.spot.base if f.spot else None
    rows = [
        ligne("Spot base", "€/MWh", spot(hier), spot(auj)),
        ligne("Température moyenne France", "°C", hier.temp, auj.temp, sens=-1),
        ligne("Écart à la normale", "°C", hier.temp_ecart, auj.temp_ecart),
        ligne("Consommation moyenne", "GW", hier.load_mean, auj.load_mean, sens=1),
        ligne("Pic de consommation", "GW", hier.load_peak, auj.load_peak, sens=1),
        ligne("Éolien moyen", "GW", hier.wind, auj.wind, sens=-1),
        ligne("Solaire moyen", "GW", hier.solar, auj.solar, sens=-1),
        ligne("Demande résiduelle moyenne", "GW", hier.residual_mean, auj.residual_mean, sens=1),
        ligne("Nucléaire disponible", "GW", hier.nuclear, auj.nuclear, sens=-1),
        ligne("Solde exportateur (day-ahead)", "GW", hier.export, auj.export, sens=1),
    ]
    return [r for r in rows if r["hier"] != "–" or r["auj"] != "–"]


EDITIONS = ("matin", "midi")


def build_context(data: MarketData, edition: str = "matin") -> dict:
    """Contexte du gabarit. Édition « matin » : J comparé à J-1 ; « midi » : J+1 (prix publiés
    vers 13h) comparé à J."""
    if edition not in EDITIONS:
        raise ValueError(f"édition inconnue : {edition}")
    now = data.now
    today = now.normalize()
    day = pd.Timedelta(days=1)
    midi = edition == "midi"
    cible = today + day if midi else today  # jour analysé

    veille = ind.price_stats(data.prices, today - day)
    jour = ind.price_stats(data.prices, today)
    lendemain = ind.price_stats(data.prices, today + day)
    reference = jour or veille

    profil = lendemain or jour
    profil_cells = []
    if profil is not None:
        lo, hi = max(profil.hourly.min(), 0), profil.hourly.max()
        profil_cells = [
            {"h": h, "prix": nombre(p), "fond": couleur_prix(p, lo, hi)} for h, p in profil.hourly.items()
        ]

    prevision, prevision_cells, prevision_bilan = data.prevision, [], None
    if prevision is not None:
        h = prevision.hourly
        lo, hi = max(h["q50"].min(), 0), h["q50"].max()
        prevision_cells = [{"h": t.hour, "prix": nombre(p), "fond": couleur_prix(p, lo, hi),
                            "fourchette": f"{nombre(a)}–{nombre(b)}"}
                           for t, p, a, b in zip(h.index, h["q50"], h["q10"], h["q90"])]
        # Prévision émise pour le dernier jour publié (même horizon), comparée au réalisé.
        jour_bilan = today + day if midi else today
        prevision_bilan = pv.previous_vs_actual(prevision.journal, data.prices, jour_bilan, prevision.horizon)

    outages = ind.latest_outages(data.outages)
    current = ind.current_outages(outages, now)
    dispo = ind.availability_by_filiere(current, data.installed)
    retours = ind.upcoming_returns(current, now)
    nucleaire = None
    if dispo is not None and "Nucléaire" in dispo.index:
        nucleaire = dispo.loc["Nucléaire"]

    # « hier » / « aujourdhui » : jour de comparaison et jour analysé (J / J+1 pour l'édition de midi).
    hier = an.day_factors(data, cible - day, now - day + (day if midi else pd.Timedelta(0)), outages)
    aujourdhui = an.day_factors(data, cible, now + (day if midi else pd.Timedelta(0)), outages)
    voisins = an.neighbours_table(data.neighbour_prices, data.prices, VOISINS_PRIX, cible)
    ref = "aujourd'hui" if midi else "hier"
    meteo = None
    if data.weather is not None and not data.weather.empty:
        meteo = data.weather.copy()
        meteo["label"] = [("Hier" if d < today else "Aujourd'hui" if d == today else "Demain")
                          for d in meteo.index.normalize()]

    return {
        "now": now,
        "hier": hier,
        "aujourdhui": aujourdhui,
        "edition": edition,
        "lab_ref": "Aujourd'hui" if midi else "Hier",
        "lab_cible": "Demain" if midi else "Aujourd'hui",
        "ref_mot": ref,
        "analyse": an.analysis(hier, aujourdhui, voisins, ref=ref),
        "fondamentaux": fondamentaux(hier, aujourdhui),
        "meteo": meteo,
        "echanges": None if midi else an.flows_table(data.flows, FRONTIERES),
        "voisins": voisins,
        "titre_date": date_longue(cible),
        "veille": veille,
        "jour": jour,
        "lendemain": lendemain,
        "reference": reference,
        "profil": profil,
        "profil_cells": profil_cells,
        "prevision": prevision,
        "prevision_cells": prevision_cells,
        "prevision_bilan": prevision_bilan,
        "mix": None if midi else ind.generation_mix(data.generation),
        "dispo": dispo,
        "nucleaire": nucleaire,
        "current": current,
        "top_indispo": current.head(15) if current is not None else None,
        "retours": retours,
        "retours_affiches": None if retours is None else retours[retours["indispo_mw"] >= SEUIL_RETOURS_MW],
        "fortuites": ind.new_forced_outages(current, now),
        "errors": data.errors,
        "sources": data.sources,
        "notes": data.notes,
    }


def subject(ctx: dict) -> str:
    if ctx.get("edition") == "midi":
        parts = [f"Bulletin J+1 électricité FR – {ctx['now'] + pd.Timedelta(days=1):%d/%m/%Y}"]
        if ctx["lendemain"] is not None:
            parts.append(f"Spot base {nombre(ctx['lendemain'].base)} €/MWh")
        if ctx.get("prevision") is not None:
            parts.append(f"Prév. J+2 {nombre(ctx['prevision'].base())} €/MWh")
        if ctx["aujourdhui"].nuclear is not None:
            parts.append(f"Nucléaire dispo demain {nombre(ctx['aujourdhui'].nuclear, 1)} GW")
        return " · ".join(parts)
    parts = [f"Bulletin électricité FR – {ctx['now']:%d/%m/%Y}"]
    if ctx["lendemain"] is not None:
        parts.append(f"Spot J+1 base {nombre(ctx['lendemain'].base)} €/MWh")
    elif ctx["jour"] is not None:
        parts.append(f"Spot J base {nombre(ctx['jour'].base)} €/MWh")
    if ctx.get("prevision") is not None and ctx["lendemain"] is None:
        parts.append(f"Prév. J+1 {nombre(ctx['prevision'].base())} €/MWh")
    nuc = ctx["nucleaire"]
    if nuc is not None and "dispo_mw" in nuc:
        parts.append(f"Nucléaire dispo {nombre(nuc['dispo_mw'] / 1000, 1)} GW")
    return " · ".join(parts)


def render_html(ctx: dict) -> str:
    env = Environment(
        loader=FileSystemLoader(Path(__file__).parent / "templates"),
        autoescape=select_autoescape(["html", "j2"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters.update(nombre=nombre, pourcent=pourcent, date_courte=date_courte, heure=heure,
                       date_longue=date_longue, duree=duree)
    return env.get_template("bulletin.html.j2").render(sujet=subject(ctx), **ctx)


MARQUEUR_RESUME = "<!--RESUME-->"


def insert_summary(html: str, resume: str) -> str:
    """Place le résumé rédigé (texte brut, paragraphes séparés par des lignes vides) sous l'en-tête."""
    paragraphes = [p.strip() for p in resume.replace("\r", "").split("\n\n") if p.strip()]
    if not paragraphes:
        return html
    corps = "".join(
        f'<p style="margin:0 0 8px;font-size:14px;line-height:1.5;">{escape(p).replace(chr(10), "<br>")}</p>'
        for p in paragraphes
    )
    bloc = (
        '<tr><td style="padding:16px 20px 0;"><div style="background:#fff7ed;border-left:4px solid #e07b00;'
        'border-radius:4px;padding:12px 14px 4px;">'
        '<div style="font-size:11px;letter-spacing:1px;text-transform:uppercase;color:#9a3412;margin-bottom:6px;">'
        f"En bref</div>{corps}</div></td></tr>"
    )
    return html.replace(MARQUEUR_RESUME, bloc, 1)


def subject_from_html(html: str) -> str:
    m = re.search(r"<title>(.*?)</title>", html, flags=re.S)
    return unescape(m.group(1)).strip() if m else "Bulletin électricité FR"
