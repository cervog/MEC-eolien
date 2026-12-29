"""Facteurs explicatifs du prix spot : météo, consommation, renouvelables, parc, échanges, voisins.

Fonctions pures, sans appel réseau. Elles comparent la veille (données réalisées
quand elles existent) au jour même (prévisions publiées la veille) et en tirent
des constats factuels pour la section « Analyse des prix ».
"""

from dataclasses import dataclass, field
from typing import Optional

import pandas as pd

from . import indicators as ind

GW = 1000.0
# En dessous de ces écarts, un facteur est considéré comme stable.
SEUILS = {"temp": 1.0, "load": 1.0, "res": 1.0, "residual": 1.5, "nuc": 0.5, "export": 1.0}


def _n(x, d: int = 1) -> str:
    """Nombre au format français (« 1 234,5 »)."""
    if x is None or pd.isna(x):
        return "–"
    return f"{x:,.{d}f}".replace(",", " ").replace(".", ",")


def _signe(x, d: int = 1, unite: str = "") -> str:
    if x is None or pd.isna(x):
        return "–"
    return ("+" if x > 0 else "") + _n(x, d) + (f" {unite}" if unite else "")


def _day_slice(obj, day: pd.Timestamp):
    day = day.normalize()
    return obj[(obj.index >= day) & (obj.index < day + pd.Timedelta(days=1))]


def _hourly(series: Optional[pd.Series], day: pd.Timestamp) -> Optional[pd.Series]:
    """Moyennes horaires d'une journée, None si la journée n'est pas couverte aux trois quarts."""
    if series is None:
        return None
    sl = _day_slice(series.dropna(), day)
    if sl.empty:
        return None
    h = sl.resample("h").mean().dropna()
    return h if len(h) >= 18 else None


@dataclass
class DayFactors:
    day: pd.Timestamp
    spot: Optional[ind.PriceStats] = None
    temp: Optional[float] = None
    temp_ecart: Optional[float] = None
    load_mean: Optional[float] = None  # GW
    load_peak: Optional[float] = None  # GW
    load_peak_at: Optional[pd.Timestamp] = None
    load_source: str = ""
    wind: Optional[float] = None  # GW moyen
    solar: Optional[float] = None
    res_source: str = ""
    residual_mean: Optional[float] = None  # GW
    residual_hourly: Optional[pd.Series] = field(default=None, repr=False)  # GW
    nuclear: Optional[float] = None  # GW disponibles
    export: Optional[float] = None  # GW, position nette day-ahead moyenne (+ = export)


def _load_day(load: Optional[pd.DataFrame], day):
    """(série horaire MW, « réalisé » ou « prévision »)."""
    if load is None:
        return None, ""
    if "actual" in load:
        h = _hourly(load["actual"], day)
        if h is not None:
            return h, "réalisé"
    if "forecast" in load:
        h = _hourly(load["forecast"], day)
        if h is not None:
            return h, "prévision"
    return None, ""


def _res_day(generation, res_forecast, day):
    """(éolien horaire MW, solaire horaire MW, source) : réalisé si disponible, sinon prévision."""
    if generation is not None:
        gen = ind._flatten_by_type(generation)
        wind_cols = [c for c in gen.columns if str(c).startswith("Wind")]
        if wind_cols and "Solar" in gen:
            wind = _hourly(gen[wind_cols].sum(axis=1), day)
            solar = _hourly(gen["Solar"], day)
            if wind is not None and solar is not None:
                return wind, solar, "réalisé"
    if res_forecast is not None:
        wind_cols = [c for c in res_forecast.columns if str(c).startswith("Wind")]
        wind = _hourly(res_forecast[wind_cols].sum(axis=1), day) if wind_cols else None
        solar = _hourly(res_forecast["Solar"], day) if "Solar" in res_forecast else None
        if wind is not None and solar is not None:
            return wind, solar, "prévision"
    return None, None, ""


def nuclear_available(outages, installed, at: pd.Timestamp) -> Optional[float]:
    """Nucléaire disponible (GW) à l'instant `at`, d'après les déclarations d'indisponibilité."""
    current = ind.current_outages(outages, at)
    dispo = ind.availability_by_filiere(current, installed)
    if dispo is None or "Nucléaire" not in dispo.index or "dispo_mw" not in dispo:
        return None
    v = dispo.loc["Nucléaire", "dispo_mw"]
    return None if pd.isna(v) else float(v) / GW


def day_factors(data, day: pd.Timestamp, at: pd.Timestamp, outages=None) -> DayFactors:
    """Facteurs d'une journée. `at` : instant de lecture de la disponibilité nucléaire."""
    f = DayFactors(day=day.normalize())
    f.spot = ind.price_stats(data.prices, day)

    if data.weather is not None:
        row = data.weather[data.weather.index.normalize() == f.day]
        if not row.empty:
            f.temp = float(row["temp_moy"].iloc[0])
            f.temp_ecart = float(row["ecart"].iloc[0])

    load, f.load_source = _load_day(data.load, day)
    if load is not None:
        f.load_mean = load.mean() / GW
        f.load_peak = load.max() / GW
        f.load_peak_at = load.idxmax()

    wind, solar, f.res_source = _res_day(data.generation if day < data.now.normalize() else None,
                                         data.res_forecast, day)
    if wind is not None:
        f.wind, f.solar = wind.mean() / GW, solar.mean() / GW
    if load is not None and wind is not None:
        residual = (load - wind - solar).dropna() / GW
        if not residual.empty:
            f.residual_hourly = residual
            f.residual_mean = float(residual.mean())

    f.nuclear = nuclear_available(outages, data.installed, at)

    if data.net_position is not None:
        np_day = _day_slice(data.net_position.dropna(), day)
        if not np_day.empty:
            f.export = float(np_day.mean()) / GW
    return f


# --- Échanges et voisins ----------------------------------------------------------


def flows_table(flows: Optional[pd.DataFrame], labels: dict) -> Optional[pd.DataFrame]:
    """Flux nets moyens par frontière (MW, + = export), triés par volume."""
    if flows is None or flows.empty:
        return None
    mean = flows.mean()
    table = pd.DataFrame({
        "frontiere": [labels.get(z, z) for z in mean.index],
        "net_mw": mean.values,
        "export_max_mw": flows.max().clip(lower=0).values,
        "import_max_mw": (-flows).max().clip(lower=0).values,
    })
    return table.sort_values("net_mw", key=abs, ascending=False).reset_index(drop=True)


def neighbours_table(neighbour_prices: Optional[dict], fr_prices, labels: dict, day: pd.Timestamp) -> Optional[pd.DataFrame]:
    """Prix base et pointe du jour par zone, et écart à la France."""
    if not neighbour_prices:
        return None
    fr = ind.price_stats(fr_prices, day)
    rows = []
    if fr is not None:
        rows.append({"zone": "France", "base": fr.base, "peak": fr.peak, "ecart": 0.0, "veille": None})
    for zone, prices in neighbour_prices.items():
        s = ind.price_stats(prices, day)
        if s is None:
            continue
        prev = ind.price_stats(prices, day - pd.Timedelta(days=1))
        rows.append({
            "zone": labels.get(zone, zone), "base": s.base, "peak": s.peak,
            "ecart": s.base - fr.base if fr is not None else None,
            "veille": prev.base if prev is not None else None,
        })
    if fr is not None:
        prev_fr = ind.price_stats(fr_prices, day - pd.Timedelta(days=1))
        rows[0]["veille"] = prev_fr.base if prev_fr is not None else None
    if len(rows) <= 1:
        return None
    return pd.DataFrame(rows).sort_values("base").reset_index(drop=True)


# --- Constats -------------------------------------------------------------------


def _delta(a, b):
    return None if a is None or b is None or pd.isna(a) or pd.isna(b) else a - b


def _variation_voisins(voisins: Optional[pd.DataFrame]) -> Optional[float]:
    """Variation médiane du prix base des voisins vs la veille (€/MWh)."""
    if voisins is None or "veille" not in voisins:
        return None
    autres = voisins[voisins["zone"] != "France"]
    var = (autres["base"] - pd.to_numeric(autres["veille"], errors="coerce")).dropna()
    return float(var.median()) if len(var) else None


def _synthese(d_spot: float, hausse: list, baisse: list, d_resid, voisins) -> Optional[str]:
    """Phrase de synthèse : sens des fondamentaux français, puis tendance des voisins."""
    sens_spot = "hausse" if d_spot > 0 else "baisse"
    var_v = _variation_voisins(voisins)
    phrases = []
    nh, nb = len(hausse), len(baisse)
    if nh or nb:
        if nh != nb:
            sens_f = "hausse" if nh > nb else "baisse"
            accord = "cohérents avec" if (sens_f == "hausse") == (d_spot > 0) else "en décalage avec"
            orient = "orientés" if not (nh and nb) else f"plutôt orientés ({max(nh, nb)} facteur(s) contre {min(nh, nb)})"
            phrases.append(f"Les fondamentaux français sont {orient} à la {sens_f}, {accord} la {sens_spot} du spot ({_signe(d_spot)} €).")
        else:
            txt = f"Fondamentaux français contrastés pour une {sens_spot} du spot de {_signe(d_spot)} €"
            if d_resid is not None:
                txt += f" : la demande résiduelle, qui les résume, varie de {_signe(d_resid)} GW"
            phrases.append(txt + ".")
    if var_v is not None and abs(var_v) >= 5 and abs(d_spot) >= 5:
        if (var_v > 0) == (d_spot > 0):
            phrases.append(f"Les voisins évoluent dans le même sens (variation médiane {_signe(var_v)} €) : "
                           f"le spot français suit en grande partie la tendance européenne.")
        else:
            phrases.append(f"Les voisins évoluent en sens inverse (variation médiane {_signe(var_v)} €) : "
                           f"le mouvement du spot français est propre à la France.")
    return " ".join(phrases) or None


def analysis(prev: DayFactors, cur: DayFactors, voisins: Optional[pd.DataFrame], ref: str = "hier") -> dict:
    """Constats factuels et liste des facteurs haussiers / baissiers du jour vs la veille.

    `ref` : libellé du jour de comparaison (« hier » le matin, « aujourd'hui » pour l'édition J+1).
    """
    constats, hausse, baisse = [], [], []

    if cur.spot is not None:
        txt = f"Spot base {_n(cur.spot.base)} €/MWh"
        if prev.spot is not None:
            txt += f" ({_signe(cur.spot.base - prev.spot.base)} € vs {ref})"
        txt += f", maximum {_n(cur.spot.max)} € à {cur.spot.max_at:%Hh%M}, minimum {_n(cur.spot.min)} € à {cur.spot.min_at:%Hh%M}."
        if cur.residual_hourly is not None:
            h = cur.spot.max_at.floor("h")
            if h in cur.residual_hourly.index:
                txt += (f" À l'heure du maximum, la demande résiduelle prévue atteint "
                        f"{_n(cur.residual_hourly[h])} GW (maximum de la journée : {_n(cur.residual_hourly.max())} GW).")
        constats.append(txt)

    d_temp = _delta(cur.temp, prev.temp)
    if cur.temp is not None:
        txt = f"Météo : {_n(cur.temp)} °C en moyenne sur la France"
        if cur.temp_ecart is not None:
            txt += f", soit {_signe(cur.temp_ecart)} °C par rapport à la normale"
        if d_temp is not None:
            txt += f" ({_signe(d_temp)} °C vs {ref})"
        constats.append(txt + ".")
        if d_temp is not None and d_temp <= -SEUILS["temp"]:
            hausse.append(f"temps plus froid ({_signe(d_temp)} °C)")
        elif d_temp is not None and d_temp >= SEUILS["temp"]:
            baisse.append(f"temps plus doux ({_signe(d_temp)} °C)")

    d_load = _delta(cur.load_mean, prev.load_mean)
    if cur.load_mean is not None:
        txt = (f"Consommation ({cur.load_source}) : {_n(cur.load_mean)} GW en moyenne, pic de "
               f"{_n(cur.load_peak)} GW à {cur.load_peak_at:%Hh}")
        if d_load is not None:
            txt += f" ({_signe(d_load)} GW vs {ref}, {prev.load_source})"
        constats.append(txt + ".")
        if d_load is not None and d_load >= SEUILS["load"]:
            hausse.append(f"consommation en hausse ({_signe(d_load)} GW)")
        elif d_load is not None and d_load <= -SEUILS["load"]:
            baisse.append(f"consommation en baisse ({_signe(d_load)} GW)")

    if cur.wind is not None:
        d_w, d_s = _delta(cur.wind, prev.wind), _delta(cur.solar, prev.solar)
        txt = f"Renouvelables ({cur.res_source}) : éolien {_n(cur.wind)} GW, solaire {_n(cur.solar)} GW en moyenne"
        if d_w is not None:
            txt += f" ({_signe(d_w)} et {_signe(d_s)} GW vs {ref})"
        constats.append(txt + ".")
        d_res = _delta(cur.wind + cur.solar, (prev.wind or 0) + (prev.solar or 0)) if prev.wind is not None else None
        if d_res is not None and d_res <= -SEUILS["res"]:
            hausse.append(f"moins d'éolien et de solaire ({_signe(d_res)} GW)")
        elif d_res is not None and d_res >= SEUILS["res"]:
            baisse.append(f"plus d'éolien et de solaire ({_signe(d_res)} GW)")

    d_resid = _delta(cur.residual_mean, prev.residual_mean)
    if cur.residual_mean is not None:
        txt = f"Demande résiduelle (consommation − éolien − solaire) : {_n(cur.residual_mean)} GW en moyenne"
        if d_resid is not None:
            txt += f" ({_signe(d_resid)} GW vs {ref})"
        constats.append(txt + ".")

    d_nuc = _delta(cur.nuclear, prev.nuclear)
    if cur.nuclear is not None:
        txt = f"Nucléaire disponible : {_n(cur.nuclear)} GW"
        if d_nuc is not None:
            txt += f" ({_signe(d_nuc)} GW vs {ref} à la même heure)"
        constats.append(txt + ".")
        if d_nuc is not None and d_nuc <= -SEUILS["nuc"]:
            hausse.append(f"moins de nucléaire disponible ({_signe(d_nuc)} GW)")
        elif d_nuc is not None and d_nuc >= SEUILS["nuc"]:
            baisse.append(f"plus de nucléaire disponible ({_signe(d_nuc)} GW)")

    d_exp = _delta(cur.export, prev.export)
    if cur.export is not None:
        sens = "exportatrice" if cur.export >= 0 else "importatrice"
        txt = f"Échanges (programme day-ahead) : France {sens} nette de {_n(abs(cur.export))} GW en moyenne"
        if d_exp is not None:
            txt += f" ({_signe(d_exp)} GW vs {ref})"
        constats.append(txt + ".")
        if d_exp is not None and d_exp >= SEUILS["export"]:
            hausse.append(f"exports en hausse ({_signe(d_exp)} GW)")
        elif d_exp is not None and d_exp <= -SEUILS["export"]:
            baisse.append(f"exports en baisse ({_signe(d_exp)} GW)")

    if voisins is not None and "France" in set(voisins["zone"]):
        autres = voisins[voisins["zone"] != "France"]
        couples = list(autres.loc[autres["ecart"].abs() < 1, "zone"])
        moins_chers = list(autres.loc[autres["ecart"] <= -1, "zone"])
        plus_chers = list(autres.loc[autres["ecart"] >= 1, "zone"])
        txt = "Voisins (prix base) : "
        parts = []
        if couples:
            parts.append(f"prix quasi identique à la France pour {', '.join(couples)} (pas de congestion)")
        if plus_chers:
            parts.append("plus cher en " + ", ".join(
                f"{z} ({_signe(e)} €)" for z, e in zip(autres.loc[autres['ecart'] >= 1, 'zone'], autres.loc[autres['ecart'] >= 1, 'ecart'])))
        if moins_chers:
            parts.append("moins cher en " + ", ".join(
                f"{z} ({_signe(e)} €)" for z, e in zip(autres.loc[autres['ecart'] <= -1, 'zone'], autres.loc[autres['ecart'] <= -1, 'ecart'])))
        if parts:
            constats.append(txt + " ; ".join(parts) + ".")

    synthese = None
    if cur.spot is not None and prev.spot is not None:
        synthese = _synthese(cur.spot.base - prev.spot.base, hausse, baisse, d_resid, voisins)

    return {"constats": constats, "hausse": hausse, "baisse": baisse, "synthese": synthese}
