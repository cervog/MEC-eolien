"""Météo France : température moyenne pondérée de grandes villes et écart à la normale.

Source : Open-Meteo (sans clé). Prévisions pour J-1, J et J+1 ; la normale est la
moyenne des 20 dernières années sur une fenêtre de ±7 jours autour de la date
(réanalyse ERA5, API « archive »).
"""

import pandas as pd
import requests

from . import TZ

FORECAST = "https://api.open-meteo.com/v1/forecast"
ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
TIMEOUT = 60
ANNEES_NORMALE = 20
FENETRE_NORMALE = 7  # jours de part et d'autre de la date

# Grandes villes et poids (population approximative des aires urbaines) :
# une approximation de la température « France » qui pilote la consommation.
VILLES = {
    "Paris": (48.86, 2.35, 13.0),
    "Lyon": (45.76, 4.84, 2.3),
    "Marseille": (43.30, 5.37, 1.9),
    "Lille": (50.63, 3.06, 1.5),
    "Toulouse": (43.60, 1.44, 1.5),
    "Bordeaux": (44.84, -0.58, 1.4),
    "Nantes": (47.22, -1.55, 1.0),
    "Strasbourg": (48.58, 7.75, 0.9),
}


def _coords() -> dict:
    lat = ",".join(str(v[0]) for v in VILLES.values())
    lon = ",".join(str(v[1]) for v in VILLES.values())
    return {"latitude": lat, "longitude": lon, "timezone": TZ}


def _as_list(payload):
    return payload if isinstance(payload, list) else [payload]


def weighted_daily(payload, variable: str) -> pd.Series:
    """Réponse Open-Meteo multi-lieux -> série journalière pondérée par la population."""
    poids = [v[2] for v in VILLES.values()]
    frames = []
    for loc, w in zip(_as_list(payload), poids):
        d = loc["daily"]
        frames.append(pd.Series(d[variable], index=pd.to_datetime(d["time"]), dtype=float) * w)
    total = pd.concat(frames, axis=1)
    return total.sum(axis=1, min_count=len(frames)) / sum(poids)


def normal_for(history: pd.Series, day: pd.Timestamp) -> float:
    """Moyenne des températures historiques à ±FENETRE_NORMALE jours du même jour de l'année."""
    doy = history.index.dayofyear
    target = pd.Timestamp(day).dayofyear
    dist = abs(doy - target)
    dist = dist.where(dist <= 183, 366 - dist)
    return float(history[dist <= FENETRE_NORMALE].mean())


def fetch_weather(now: pd.Timestamp) -> pd.DataFrame:
    """Température France (°C) pour J-1, J, J+1 : moyenne, min, max, normale et écart."""
    today = now.normalize().tz_localize(None)
    resp = requests.get(FORECAST, params={
        **_coords(), "daily": "temperature_2m_mean,temperature_2m_min,temperature_2m_max",
        "past_days": 1, "forecast_days": 2,
    }, timeout=TIMEOUT)
    resp.raise_for_status()
    fc = resp.json()
    table = pd.DataFrame({
        "temp_moy": weighted_daily(fc, "temperature_2m_mean"),
        "temp_min": weighted_daily(fc, "temperature_2m_min"),
        "temp_max": weighted_daily(fc, "temperature_2m_max"),
    })

    resp = requests.get(ARCHIVE, params={
        **_coords(), "daily": "temperature_2m_mean",
        "start_date": f"{today.year - ANNEES_NORMALE}-01-01",
        "end_date": f"{today.year - 1}-12-31",
    }, timeout=TIMEOUT)
    resp.raise_for_status()
    history = weighted_daily(resp.json(), "temperature_2m_mean").dropna()
    table["normale"] = [normal_for(history, d) for d in table.index]
    table["ecart"] = table["temp_moy"] - table["normale"]
    table.index = table.index.tz_localize(TZ)
    return table[(table.index >= today.tz_localize(TZ) - pd.Timedelta(days=1))]
