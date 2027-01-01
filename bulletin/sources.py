"""Récupération des données brutes : ENTSO-E en priorité, sources de secours sinon."""

import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Optional

import pandas as pd

from .fallback import fallback_for

ZONE = "FR"
ENTSOE = "ENTSO-E"


@dataclass
class MarketData:
    """Données brutes nécessaires au bulletin.

    Une donnée introuvable vaut None et son erreur est consignée dans `errors`,
    pour que le bulletin parte quand même avec les sections disponibles.
    `sources` indique d'où vient chaque donnée, `notes` les bascules en secours.
    """

    now: pd.Timestamp
    prices: Optional[pd.Series] = None  # €/MWh, J-1 à J+1
    generation: Optional[pd.DataFrame] = None  # MW par type de production, J-1
    installed: Optional[pd.Series] = None  # MW installés par type de production
    outages: Optional[pd.DataFrame] = None  # indisponibilités au format entsoe-py (doc A80)
    # Données complémentaires pour l'analyse des prix (facultatives, sans source de secours).
    load: Optional[pd.DataFrame] = None  # MW : colonnes « actual » (J-1) et « forecast » (J-1 à J+1)
    res_forecast: Optional[pd.DataFrame] = None  # MW prévus : Solar, Wind Onshore, Wind Offshore
    net_position: Optional[pd.Series] = None  # MW, position nette day-ahead (+ = export)
    flows: Optional[pd.DataFrame] = None  # MW, flux physiques nets par frontière J-1 (+ = export)
    neighbour_prices: Optional[dict] = None  # zone -> série de prix day-ahead (€/MWh)
    weather: Optional[pd.DataFrame] = None  # température France par jour (cf. weather.py)
    prevision: Optional[object] = None  # prevision.PriceForecast : prix prévus J+1 (matin) ou J+2 (midi)
    errors: dict[str, str] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def attempt(self, name: str, fetch: Callable):
        t0 = time.monotonic()
        try:
            value = fetch()
        except Exception as exc:  # une source en panne ne doit pas bloquer l'envoi
            self.errors[name] = f"{type(exc).__name__}: {exc}"
            return None
        finally:
            # Durée de chaque requête dans le journal du run, pour repérer une source lente.
            print(f"[durée] {name} : {time.monotonic() - t0:.1f} s", file=sys.stderr)
        if value is None or (hasattr(value, "empty") and value.empty and name != "Indisponibilités"):
            self.errors[name] = "réponse vide"
            return None
        return value


# Donnée -> (attribut de MarketData, requête ENTSO-E).
def _entsoe_queries(client, now: pd.Timestamp) -> dict:
    today = now.normalize()
    day = pd.Timedelta(days=1)
    year = pd.Timestamp(year=today.year, month=1, day=1, tz=today.tz)
    return {
        "Prix spot": ("prices", lambda: client.query_day_ahead_prices(ZONE, start=today - day, end=today + 2 * day)),
        "Production": ("generation", lambda: client.query_generation(ZONE, start=today - day, end=today, nett=True)),
        "Capacités installées": ("installed", lambda: client.query_installed_generation_capacity(
            ZONE, start=year, end=year + pd.DateOffset(years=1)).iloc[-1]),
        "Indisponibilités": ("outages", lambda: client.query_unavailability_of_generation_units(
            ZONE, start=now - day, end=now + 8 * day)),
    }


# Frontières de la France (zones ENTSO-E) et libellés affichés.
FRONTIERES = {"BE": "Belgique", "DE_LU": "Allemagne", "CH": "Suisse", "IT_NORD": "Italie",
              "ES": "Espagne", "GB": "Grande-Bretagne"}
# Zones voisines dont on affiche le prix day-ahead (la Grande-Bretagne n'est plus publiée par ENTSO-E).
VOISINS_PRIX = {"DE_LU": "Allemagne", "BE": "Belgique", "NL": "Pays-Bas", "CH": "Suisse",
                "IT_NORD": "Italie (Nord)", "ES": "Espagne"}


def _per_zone(zones, query) -> dict:
    """Interroge les zones en parallèle ; une zone en échec est ignorée, toutes en échec -> erreur."""
    out, errors = {}, []
    with ThreadPoolExecutor(max_workers=len(zones)) as pool:
        futures = {zone: pool.submit(query, zone) for zone in zones}
    for zone, fut in futures.items():
        try:
            out[zone] = fut.result()
        except Exception as exc:
            errors.append(f"{zone} ({type(exc).__name__})")
    if not out:
        raise RuntimeError("aucune zone n'a répondu : " + ", ".join(errors))
    return out


def _net_flows(client, start, end) -> pd.DataFrame:
    """Flux physiques nets France -> voisin (MW, + = export), au pas horaire."""
    def net(zone):
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_exp = pool.submit(client.query_crossborder_flows, ZONE, zone, start=start, end=end)
            f_imp = pool.submit(client.query_crossborder_flows, zone, ZONE, start=start, end=end)
        export, imp = f_exp.result(), f_imp.result()
        s = export.tz_convert(start.tz).resample("h").mean().sub(
            imp.tz_convert(start.tz).resample("h").mean(), fill_value=0)
        return s
    return pd.DataFrame(_per_zone(FRONTIERES, net))


def _load(client, today, day) -> pd.DataFrame:
    forecast = client.query_load_forecast(ZONE, start=today - day, end=today + 2 * day)
    frame = {"forecast": forecast.iloc[:, 0]}
    try:
        frame["actual"] = client.query_load(ZONE, start=today - day, end=today).iloc[:, 0]
    except Exception:
        pass
    return pd.DataFrame(frame)


def _complement_queries(client, now: pd.Timestamp, edition: str = "matin") -> dict:
    """Données complémentaires : nom -> (attribut, requête). Échecs tolérés, pas de secours."""
    from .weather import fetch_weather
    from . import prevision

    today = now.normalize()
    day = pd.Timedelta(days=1)
    queries = {"Météo": ("weather", lambda: fetch_weather(now))}
    if client is not None:
        queries.update({
            "Consommation": ("load", lambda: _load(client, today, day)),
            "Prévision éolien/solaire": ("res_forecast", lambda: client.query_wind_and_solar_forecast(
                ZONE, start=today - day, end=today + 2 * day)),
            "Position nette": ("net_position", lambda: client.query_net_position(
                ZONE, start=today - day, end=today + 2 * day, dayahead=True)),
            "Échanges aux frontières": ("flows", lambda: _net_flows(client, today - day, today)),
            "Prix des voisins": ("neighbour_prices", lambda: _per_zone(VOISINS_PRIX, lambda z: client.query_day_ahead_prices(
                z, start=today - day, end=today + 2 * day))),
            "Prévision des prix": ("prevision", lambda: prevision.forecast(
                lambda start, end, zone: client.query_day_ahead_prices(zone, start=start, end=end),
                now, horizon=2 if edition == "midi" else 1)),
        })
    return queries


def fetch(token: Optional[str], now: pd.Timestamp, edition: str = "matin") -> MarketData:
    data = MarketData(now=now)
    client = None
    if token:
        from entsoe import EntsoePandasClient

        client = EntsoePandasClient(api_key=token)
    else:
        data.notes.append("Pas de clé ENTSO-E : sources de secours utilisées.")

    # Toutes les requêtes principales et complémentaires partent en parallèle (ENTSO-E
    # peut mettre plusieurs dizaines de secondes par requête) ; les secours restent séquentiels.
    main = _entsoe_queries(client, now)
    extra = _complement_queries(client, now, edition)
    with ThreadPoolExecutor(max_workers=len(main) + len(extra)) as pool:
        primary = {name: pool.submit(data.attempt, name, query)
                   for name, (attr, query) in main.items()} if client is not None else {}
        complements = {name: pool.submit(data.attempt, name, query) for name, (attr, query) in extra.items()}

    for name, (attr, query) in main.items():
        value = primary[name].result() if client is not None else None
        if value is not None:
            data.sources[name] = ENTSOE
        else:
            fb_name, fb_fetch = fallback_for(name)
            primary_error = data.errors.pop(name, None)
            value = data.attempt(name, lambda: fb_fetch(now))
            if value is not None:
                data.sources[name] = fb_name
                if primary_error:
                    data.notes.append(f"{name} : ENTSO-E en échec ({primary_error}), repli sur {fb_name}.")
            elif primary_error:
                data.errors[name] = f"ENTSO-E : {primary_error} · {fb_name} : {data.errors[name]}"
        setattr(data, attr, value)

    for name, (attr, query) in extra.items():
        value = complements[name].result()
        if value is not None:
            data.sources[name] = {"Météo": "Open-Meteo",
                                  "Prévision des prix": "modèle (ENTSO-E, Open-Meteo)"}.get(name, ENTSOE)
        setattr(data, attr, value)
    return data


def _day_complete(prices: Optional[pd.Series], day: pd.Timestamp) -> bool:
    """Vrai si la journée a au moins 20 heures de prix publiés."""
    if prices is None or prices.empty:
        return False
    sl = prices[(prices.index >= day) & (prices.index < day + pd.Timedelta(days=1))].dropna()
    return sl.index.floor("h").nunique() >= 20


def day_ahead_published(token: Optional[str], now: pd.Timestamp) -> bool:
    """Les prix spot France du lendemain sont-ils publiés ? ENTSO-E, puis Energy-Charts."""
    from .fallback import energy_charts_prices

    tomorrow = now.normalize() + pd.Timedelta(days=1)
    if token:
        from entsoe import EntsoePandasClient

        try:
            client = EntsoePandasClient(api_key=token)
            prices = client.query_day_ahead_prices(ZONE, start=tomorrow, end=tomorrow + pd.Timedelta(days=1))
            if _day_complete(prices, tomorrow):
                return True
        except Exception as exc:
            print(f"[attente] ENTSO-E : {type(exc).__name__}", file=sys.stderr)
    try:
        # Délai court : la vérification est répétée toutes les 5 minutes.
        return _day_complete(energy_charts_prices(now, timeout=20), tomorrow)
    except Exception as exc:
        print(f"[attente] Energy-Charts : {type(exc).__name__}", file=sys.stderr)
        return False
