"""Prévision du prix spot day-ahead France (horaire, avec fourchette).

Modèle de gradient boosting par quantiles (10 %, 50 %, 90 %), un jeu de modèles par
horizon : J+1 pour le bulletin du matin (avant l'enchère de midi), J+2 pour l'édition
de 13h (une fois les prix J+1 connus).

Données ouvertes :
- prix spot France depuis 2023 (ENTSO-E) : niveau récent du marché, qui résume aussi
  le coût du gaz et du CO2 (non disponibles en open data) ;
- météo observée (réanalyse ERA5) puis prévue (Open-Meteo) : température France pondérée
  par la population, vent à 100 m sur les zones éoliennes françaises et allemandes,
  rayonnement solaire ;
- calendrier : heure, jour de la semaine, jours fériés, trêve de Noël.

L'historique (prix, météo) et le journal des prévisions sont gardés dans CACHE_DIR
entre deux runs (cache GitHub Actions) ; seuls les derniers jours sont retéléchargés.
"""

from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import pandas as pd
import requests

from . import TZ

CACHE_DIR = Path(os.environ.get("PREVISION_CACHE", ".cache/prevision"))
DEBUT_HISTORIQUE = pd.Timestamp("2023-01-01", tz=TZ)  # après la crise de 2022
QUANTILES = (0.1, 0.5, 0.9)
JOURS_TEST = 120  # période de test hors échantillon (précision affichée et calibrage de la fourchette)
TIMEOUT = 120

ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"  # réanalyse ERA5, ~5 jours de retard
FORECAST = "https://api.open-meteo.com/v1/forecast"

# Points météo : (latitude, longitude, poids).
POINTS = {
    "temp_fr": {  # grandes villes, poids ~ population
        "Paris": (48.86, 2.35, 13.0), "Lyon": (45.76, 4.84, 2.3), "Marseille": (43.30, 5.37, 1.9),
        "Lille": (50.63, 3.06, 1.5), "Toulouse": (43.60, 1.44, 1.5), "Bordeaux": (44.84, -0.58, 1.4),
        "Nantes": (47.22, -1.55, 1.0), "Strasbourg": (48.58, 7.75, 0.9),
    },
    "vent_fr": {  # régions les plus équipées en éolien
        "Hauts-de-France": (50.0, 2.8, 1.0), "Grand Est": (48.9, 4.4, 1.0), "Centre": (47.9, 1.5, 0.6),
        "Bretagne": (48.2, -2.9, 0.5), "Occitanie": (43.3, 2.9, 0.6),
    },
    "vent_de": {
        "Schleswig-Holstein": (54.3, 9.5, 1.0), "Basse-Saxe": (53.0, 8.0, 1.0), "Brandebourg": (52.5, 13.0, 0.8),
        "Mer du Nord": (54.6, 6.5, 0.8), "Saxe-Anhalt": (51.5, 11.5, 0.6),
    },
    "soleil_fr": {"Provence": (43.9, 5.0, 1.0), "Nouvelle-Aquitaine": (44.6, 0.0, 1.0), "Centre": (47.3, 1.5, 0.6)},
    "soleil_de": {"Bavière": (48.8, 11.5, 1.0), "Bade-Wurtemberg": (48.6, 9.0, 0.8), "Rhénanie": (51.2, 7.0, 0.6)},
}
VARIABLES = {"temp_fr": "temperature_2m", "vent_fr": "wind_speed_100m", "vent_de": "wind_speed_100m",
             "soleil_fr": "shortwave_radiation", "soleil_de": "shortwave_radiation"}


# --- Calendrier ------------------------------------------------------------------


def _paques(annee: int) -> pd.Timestamp:
    """Dimanche de Pâques (algorithme de Meeus/Jones/Butcher)."""
    a, b, c = annee % 19, annee // 100, annee % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    mois = (h + l - 7 * m + 114) // 31
    jour = ((h + l - 7 * m + 114) % 31) + 1
    return pd.Timestamp(year=annee, month=mois, day=jour)


def jours_feries(annee: int) -> set:
    fixes = [(1, 1), (5, 1), (5, 8), (7, 14), (8, 15), (11, 1), (11, 11), (12, 25)]
    p = _paques(annee)
    mobiles = [p + pd.Timedelta(days=n) for n in (1, 39, 50)]  # lundi de Pâques, Ascension, Pentecôte
    return {pd.Timestamp(year=annee, month=m, day=j).date() for m, j in fixes} | {d.date() for d in mobiles}


def _treve(d) -> bool:
    """Trêve des confiseurs : du 24 décembre au 1er janvier."""
    return (d.month == 12 and d.day >= 24) or (d.month == 1 and d.day <= 1)


# --- Données -----------------------------------------------------------------------


def _hourly(series: pd.Series) -> pd.Series:
    s = series.dropna()
    s.index = s.index.tz_convert(TZ)
    return s.resample("h").mean().dropna()


def _get_retry(url: str, params: dict, essais: int = 4, timeout: int = 60):
    """GET JSON avec réessais : Open-Meteo répond parfois très lentement depuis GitHub."""
    for essai in range(essais):
        try:
            resp = requests.get(url, params=params, timeout=timeout)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            if essai == essais - 1:
                raise
            print(f"[prévision] {url.split('/')[2]} : {type(exc).__name__}, nouvel essai", file=sys.stderr)
            time.sleep(5 * (essai + 1))


def _weather_request(url: str, params: dict) -> pd.DataFrame:
    """Une colonne par groupe de points (moyenne pondérée), au pas horaire, heure de Paris."""
    cols = {}
    for groupe, points in POINTS.items():
        var = VARIABLES[groupe]
        payload = _get_retry(url, {
            **params, "hourly": var, "timezone": TZ,
            "latitude": ",".join(str(p[0]) for p in points.values()),
            "longitude": ",".join(str(p[1]) for p in points.values()),
        })
        payload = payload if isinstance(payload, list) else [payload]
        poids = [p[2] for p in points.values()]
        series = [pd.Series(loc["hourly"][var], index=pd.to_datetime(loc["hourly"]["time"]), dtype=float) * w
                  for loc, w in zip(payload, poids)]
        cols[groupe] = pd.concat(series, axis=1).sum(axis=1, min_count=len(series)) / sum(poids)
    df = pd.DataFrame(cols)
    df.index = df.index.tz_localize(TZ, ambiguous="NaT", nonexistent="NaT")
    return df[df.index.notna()].dropna(how="all")


def weather_history(start: pd.Timestamp, end: pd.Timestamp, jours: int = 366) -> pd.DataFrame:
    """Météo observée (réanalyse ERA5) par tranches de `jours`, puis les derniers jours
    (que la réanalyse ne couvre pas encore) d'après l'API de prévision."""
    parts = []
    t = start.normalize()
    while t <= end:
        t_end = min(t + pd.Timedelta(days=jours - 1), end)
        parts.append(_weather_request(ARCHIVE, {"start_date": f"{t:%Y-%m-%d}", "end_date": f"{t_end:%Y-%m-%d}"}))
        t = t_end + pd.Timedelta(days=1)
    recent = _weather_request(FORECAST, {"past_days": 14, "forecast_days": 1})
    archive = pd.concat(parts).dropna()  # les derniers jours de l'archive sont vides
    if archive.empty:
        out = recent[recent.index >= start]
    else:
        out = pd.concat([archive, recent[recent.index > archive.index.max()]])
    return out[out.index <= end + pd.Timedelta(days=1)]


def weather_forecast() -> pd.DataFrame:
    return _weather_request(FORECAST, {"past_days": 3, "forecast_days": 4})


def _load_cache(name: str):
    path = CACHE_DIR / f"{name}.pkl"
    return pd.read_pickle(path) if path.exists() else None


def _save_cache(name: str, obj) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    pd.to_pickle(obj, CACHE_DIR / f"{name}.pkl")


def _merge(old: Optional[pd.Series | pd.DataFrame], new):
    if old is None:
        return new.sort_index()
    out = pd.concat([old, new])
    return out[~out.index.duplicated(keep="last")].sort_index()


def _fetch_chunked(fetch_prices: Callable, start: pd.Timestamp, end: pd.Timestamp,
                   jours: int = 90, essais: int = 4) -> pd.Series:
    """Prix par tranches de `jours`, avec réessais : ENTSO-E refuse parfois les longues périodes (erreur 599)."""
    parts = []
    t = start
    while t < end:
        t_end = min(t + pd.Timedelta(days=jours), end)
        for essai in range(essais):
            try:
                parts.append(fetch_prices(t, t_end))
                break
            except Exception as exc:
                if essai == essais - 1:
                    raise
                print(f"[prévision] prix {t:%d/%m/%Y}-{t_end:%d/%m/%Y} : {type(exc).__name__}, nouvel essai",
                      file=sys.stderr)
                time.sleep(10 * (essai + 1))
        t = t_end
    return pd.concat(parts)


def update_history(fetch_prices: Callable, now: pd.Timestamp) -> tuple[pd.Series, pd.DataFrame, Optional[pd.Series]]:
    """Historique horaire des prix France et Allemagne et de la météo, complété depuis le cache.
    `fetch_prices(start, end, zone)` renvoie les prix day-ahead d'une zone."""
    end = now.normalize() + pd.Timedelta(days=2)
    prices, meteo, prices_de = _load_cache("prix"), _load_cache("meteo"), _load_cache("prix_de")

    start_p = DEBUT_HISTORIQUE if prices is None else prices.index.max().normalize() - pd.Timedelta(days=3)
    prices = _merge(prices, _hourly(_fetch_chunked(lambda a, b: fetch_prices(a, b, "FR"), start_p, end)))
    _save_cache("prix", prices)

    # Prix allemands (marchés couplés) : facultatifs, le modèle s'en passe s'ils manquent.
    try:
        start_d = DEBUT_HISTORIQUE if prices_de is None else prices_de.index.max().normalize() - pd.Timedelta(days=3)
        prices_de = _merge(prices_de, _hourly(_fetch_chunked(lambda a, b: fetch_prices(a, b, "DE_LU"), start_d, end)))
        _save_cache("prix_de", prices_de)
    except Exception as exc:
        print(f"[prévision] prix allemands indisponibles : {type(exc).__name__}", file=sys.stderr)

    start_m = DEBUT_HISTORIQUE if meteo is None else meteo.index.max().normalize() - pd.Timedelta(days=10)
    meteo = _merge(meteo, weather_history(start_m, now.normalize() - pd.Timedelta(days=1)))
    _save_cache("meteo", meteo)
    return prices, meteo, prices_de


# --- Variables explicatives ------------------------------------------------------


def features(index: pd.DatetimeIndex, horizon: int, prices: pd.Series, meteo: pd.DataFrame,
             prices_de: Optional[pd.Series] = None) -> pd.DataFrame:
    """Variables pour chaque heure de `index`, avec les prix connus jusqu'au jour T - horizon."""
    idx = pd.DatetimeIndex(index)
    day = idx.normalize()
    d0 = day - pd.Timedelta(days=horizon)  # dernier jour dont les prix sont connus
    daily = prices.groupby(prices.index.normalize()).mean()
    daily_peak = prices[prices.index.hour.isin(range(8, 20))]
    daily_peak = daily_peak.groupby(daily_peak.index.normalize()).mean()
    roll7 = daily.rolling(7, min_periods=5).mean()
    fer = set()
    for an in set(idx.year) | set(prices.index.year):
        fer |= jours_feries(an)

    def same_hour(offset_days):
        keys = idx - pd.Timedelta(days=offset_days)
        return prices.reindex(keys).to_numpy()

    X = pd.DataFrame(index=idx)
    X["heure"] = idx.hour
    X["jour_semaine"] = idx.dayofweek
    X["ferie"] = [d.date() in fer for d in day]
    X["treve_noel"] = [_treve(d) for d in day]
    # Dernier jour ouvré connu : la référence de niveau la plus fiable après un week-end ou un férié.
    ouvre = daily[[(d.dayofweek < 5) and (d.date() not in fer) and not _treve(d) for d in daily.index]]
    all_days = pd.date_range(daily.index.min(), max(daily.index.max(), d0.max()), freq="D", tz=TZ)
    ouvre_ffill = ouvre.reindex(all_days).ffill()
    X["prix_dernier_ouvre"] = ouvre_ffill.reindex(d0).to_numpy()
    X["ferie_j0"] = [d.date() in fer for d in d0]
    X["treve_noel_j0"] = [_treve(d) for d in d0]
    X["prix_j0_base"] = daily.reindex(d0).to_numpy()
    X["prix_j0_pointe"] = daily_peak.reindex(d0).to_numpy()
    X["prix_j0_meme_heure"] = same_hour(horizon)
    X["prix_7j_base"] = roll7.reindex(d0).to_numpy()
    X["prix_j7_meme_heure"] = same_hour(7)
    X["jour_semaine_j0"] = d0.dayofweek
    m = meteo.reindex(idx)
    for col in POINTS:
        X[col] = m[col].to_numpy()
    # Météo journalière du jour prévu et du dernier jour dont le prix est connu, et leur écart :
    # c'est le changement de vent ou de température qui explique l'écart au dernier prix connu.
    meteo_jour = meteo.groupby(meteo.index.normalize()).mean()
    for col in POINTS:
        X[f"{col}_jour"] = meteo_jour[col].reindex(day).to_numpy()
        X[f"{col}_j0"] = meteo_jour[col].reindex(d0).to_numpy()
        X[f"delta_{col}"] = X[f"{col}_jour"] - X[f"{col}_j0"]
    de = prices_de if prices_de is not None else pd.Series(dtype=float, index=pd.DatetimeIndex([], tz=TZ))
    de_daily = de.groupby(de.index.normalize()).mean()
    X["prix_de_j0_base"] = de_daily.reindex(d0).to_numpy()
    X["prix_de_j0_meme_heure"] = de.reindex(idx - pd.Timedelta(days=horizon)).to_numpy()
    X["ecart_fr_de_j0"] = X["prix_j0_base"] - X["prix_de_j0_base"]
    return X.astype(float)


# --- Modèle ----------------------------------------------------------------------


# Le modèle apprend l'écart au prix moyen du dernier jour connu : c'est la variante la plus précise
# sur 180 jours de test (cf. _comparer), car elle suit le niveau du marché (gaz, CO2).
REFERENCE = "prix_j0_base"


def _fit(X: pd.DataFrame, y: pd.Series) -> dict:
    """Modèles quantiles sur l'écart au prix de référence : suit les changements de niveau
    (gaz, CO2) qu'un modèle sur le prix absolu ne sait pas extrapoler."""
    from sklearn.ensemble import HistGradientBoostingRegressor

    if REFERENCE:
        y = y - X[REFERENCE]
    models = {}
    for q in QUANTILES:
        m = HistGradientBoostingRegressor(loss="quantile", quantile=q, max_iter=300, learning_rate=0.05,
                                          max_leaf_nodes=15, min_samples_leaf=200, l2_regularization=1.0,
                                          random_state=0)
        models[q] = m.fit(X, y)
    return models


def _predict(models: dict, X: pd.DataFrame) -> pd.DataFrame:
    ref = X[REFERENCE].to_numpy() if REFERENCE else 0.0
    out = pd.DataFrame({f"q{int(q * 100)}": models[q].predict(X) + ref for q in QUANTILES}, index=X.index)
    # Quantiles croissants même si les modèles se croisent localement.
    vals = np.sort(out.to_numpy(), axis=1)
    return pd.DataFrame(vals, index=out.index, columns=out.columns)


def training_set(horizon: int, prices: pd.Series, meteo: pd.DataFrame, until: pd.Timestamp, prices_de=None):
    idx = prices.index[(prices.index >= DEBUT_HISTORIQUE + pd.Timedelta(days=10)) & (prices.index < until)]
    X = features(idx, horizon, prices, meteo, prices_de)
    y = prices.reindex(idx)
    ok = X[["prix_dernier_ouvre", "prix_7j_base", "prix_j0_base", "prix_j0_meme_heure", "temp_fr", "vent_fr", "vent_de"]].notna().all(axis=1) & y.notna()
    return X[ok], y[ok]


def backtest(horizon: int, prices: pd.Series, meteo: pd.DataFrame, last_day: pd.Timestamp, prices_de=None) -> dict:
    """Précision hors échantillon sur les JOURS_TEST derniers jours connus."""
    start_test = last_day - pd.Timedelta(days=JOURS_TEST - 1)
    X, y = training_set(horizon, prices, meteo, last_day + pd.Timedelta(days=1), prices_de)
    train = X.index < start_test
    models = _fit(X[train], y[train])
    pred = _predict(models, X[~train])
    yt = y[~train]
    # Calibrage des fourchettes : facteur d'élargissement pour que 80 % des prix du test y tombent,
    # heure par heure d'une part, en moyenne journalière (base, pointe) d'autre part.
    bas, haut = pred["q50"] - pred["q10"], pred["q90"] - pred["q50"]
    facteur = _facteur(yt, pred)
    day = yt.index.normalize()
    pointe = yt.index.hour.isin(range(8, 20))
    facteur_base = _facteur(yt.groupby(day).mean(), pred.groupby(day).mean())
    facteur_pointe = _facteur(yt[pointe].groupby(day[pointe]).mean(), pred[pointe].groupby(day[pointe]).mean())
    base_err = (pred["q50"].groupby(day).mean() - yt.groupby(day).mean()).abs()
    naive = (X.loc[~train, "prix_j0_base"].groupby(day).mean() - yt.groupby(day).mean()).abs()
    couverture = ((yt >= pred["q10"]) & (yt <= pred["q90"])).mean()
    return {"mae_horaire": float((pred["q50"] - yt).abs().mean()), "mae_base": float(base_err.mean()),
            "mae_base_naif": float(naive.mean()), "couverture_brute": float(couverture), "facteur_fourchette": facteur,
            "facteur_base": facteur_base, "facteur_pointe": facteur_pointe,
            "couverture": float(((yt >= pred["q50"] - facteur * bas) & (yt <= pred["q50"] + facteur * haut)).mean()),
            "jours": int(day.nunique())}


def _facteur(y: pd.Series, pred: pd.DataFrame, cible: float = 0.8) -> float:
    """Plus petit facteur d'élargissement de [q10, q90] autour de q50 couvrant `cible` des valeurs."""
    bas, haut = pred["q50"] - pred["q10"], pred["q90"] - pred["q50"]
    for k in np.arange(0.5, 6.01, 0.05):
        if ((y >= pred["q50"] - k * bas) & (y <= pred["q50"] + k * haut)).mean() >= cible:
            return float(k)
    return 6.0


def _elargir(pred: pd.DataFrame, k: float) -> pd.DataFrame:
    out = pred.copy()
    out["q10"] = pred["q50"] - k * (pred["q50"] - pred["q10"])
    out["q90"] = pred["q50"] + k * (pred["q90"] - pred["q50"])
    return out


def _comparer(horizon, prices, meteo, last_day, prices_de=None) -> None:
    """Diagnostic : précision de variantes du modèle sur plusieurs périodes de test (journal du run)."""
    global REFERENCE, JOURS_TEST
    sauve = REFERENCE, JOURS_TEST
    X, y = training_set(horizon, prices, meteo, last_day + pd.Timedelta(days=1), prices_de)
    d = X.index.normalize()
    jour = pd.DataFrame({"prix": y.groupby(d).mean(), **{c: X[c].groupby(d).mean() for c in POINTS}})
    print(f"[diagnostic] {len(X)} lignes, {X.index.min():%d/%m/%Y} -> {X.index.max():%d/%m/%Y} ; "
          f"prix {len(prices)} h ({prices.index.min():%d/%m/%Y} -> {prices.index.max():%d/%m/%Y}), "
          f"météo {len(meteo)} h ({meteo.index.min():%d/%m/%Y} -> {meteo.index.max():%d/%m/%Y})", file=sys.stderr)
    for periode, sub in (("tout", jour), ("180 derniers jours", jour.iloc[-180:])):
        corr = sub.corr()["prix"].drop("prix").round(2).to_dict()
        print(f"[diagnostic] corrélation prix journalier / météo ({periode}) : {corr}", file=sys.stderr)
    print(f"[diagnostic] moyennes météo par année : "
          f"{jour[list(POINTS)].groupby(jour.index.year).mean().round(1).to_dict('index')}", file=sys.stderr)
    print(f"[diagnostic] 10 derniers jours : {jour.tail(10).round(1).to_dict('index')}", file=sys.stderr)
    try:
        for jours in (60, 180):
            for ref, de in ((None, prices_de), ("prix_j0_base", None), ("prix_j0_base", prices_de)):
                REFERENCE, JOURS_TEST = ref, jours
                p = backtest(horizon, prices, meteo, last_day, de)
                ref = f"{ref}{' + prix DE' if de is not None else ''}"
                print(f"[comparaison] J+{horizon} test {jours} j, référence {ref} : base {p['mae_base']:.1f} €, "
                      f"horaire {p['mae_horaire']:.1f} €, naïf {p['mae_base_naif']:.1f} €, "
                      f"couverture brute {p['couverture_brute']:.0%}, facteur {p['facteur_fourchette']:.2f}",
                      file=sys.stderr)
    finally:
        REFERENCE, JOURS_TEST = sauve


@dataclass
class PriceForecast:
    day: pd.Timestamp  # jour prévu
    horizon: int
    hourly: pd.DataFrame  # colonnes q10, q50, q90, index horaire
    precision: dict = field(default_factory=dict)
    journal: Optional[pd.DataFrame] = None  # prévisions passées (cf. log_forecast)
    # Fourchettes des moyennes journalières, calibrées à part : les écarts horaires se compensent
    # en partie sur la journée, la fourchette de la base est donc plus étroite que la moyenne des
    # fourchettes horaires.
    fourchettes: dict = field(default_factory=dict)  # {"base": (q10, q90), "pointe": (q10, q90)}

    def _moyenne(self, nom: str, heures, col: str) -> float:
        if col != "q50" and nom in self.fourchettes:
            return float(self.fourchettes[nom][0 if col == "q10" else 1])
        h = self.hourly[self.hourly.index.hour.isin(heures)]
        return float(h[col].mean())

    def base(self, col: str = "q50") -> float:
        return self._moyenne("base", range(24), col)

    def peak(self, col: str = "q50") -> float:
        return self._moyenne("pointe", range(8, 20), col)


def log_forecast(fc: PriceForecast, now: pd.Timestamp) -> pd.DataFrame:
    """Ajoute la prévision au journal (une ligne par jour prévu et horizon)."""
    journal = _load_cache("journal")
    row = pd.DataFrame([{"jour": fc.day, "horizon": fc.horizon, "emise": now, "base": fc.base(),
                         "pointe": fc.peak(), "horaire": fc.hourly["q50"].to_dict()}])
    journal = row if journal is None else pd.concat(
        [journal[~((journal["jour"] == fc.day) & (journal["horizon"] == fc.horizon))], row], ignore_index=True)
    journal = journal[journal["jour"] >= now.normalize() - pd.Timedelta(days=120)]
    _save_cache("journal", journal)
    return journal


def forecast(fetch_prices: Callable, now: pd.Timestamp, horizon: int) -> PriceForecast:
    """Prévision horaire du jour now + horizon, entraînée sur tout l'historique disponible."""
    prices, meteo_hist, prices_de = update_history(fetch_prices, now)
    meteo = _merge(meteo_hist, weather_forecast())
    target = now.normalize() + pd.Timedelta(days=horizon)
    # Écart entre le jour prévu et le dernier jour complet connu : 1 jour le matin, et 1 jour aussi
    # à 13h une fois les prix du lendemain publiés (le modèle repart alors de ces prix-là).
    heures = prices.groupby(prices.index.normalize()).count()
    complets = heures[(heures >= 23) & (heures.index < target)].index
    if complets.empty or complets.max() < target - pd.Timedelta(days=horizon):
        raise RuntimeError(f"prix du {target - pd.Timedelta(days=horizon):%d/%m} indisponibles")
    ecart = (target - complets.max()).days
    prices = prices[prices.index < complets.max() + pd.Timedelta(days=1)]

    X, y = training_set(ecart, prices, meteo, target, prices_de)
    models = _fit(X, y)
    idx = pd.date_range(target, target + pd.Timedelta(days=1), freq="h", tz=TZ, inclusive="left")
    Xt = features(idx, ecart, prices, meteo, prices_de)
    if Xt[["temp_fr", "vent_fr", "vent_de"]].isna().any().any():
        raise RuntimeError("prévisions météo incomplètes pour le jour prévu")
    brut = _predict(models, Xt)
    precision = backtest(ecart, prices, meteo, target - pd.Timedelta(days=ecart), prices_de)
    k = precision["facteur_fourchette"]
    fourchettes = {}
    for nom, heures in (("base", range(24)), ("pointe", range(8, 20))):
        m = _elargir(brut[brut.index.hour.isin(heures)].mean().to_frame().T, precision[f"facteur_{nom}"])
        fourchettes[nom] = (float(m["q10"].iloc[0]), float(m["q90"].iloc[0]))
    fc = PriceForecast(day=target, horizon=horizon, hourly=_elargir(brut, k), precision=precision,
                       fourchettes=fourchettes)
    if os.environ.get("PREVISION_COMPARER"):
        _comparer(ecart, prices, meteo, target - pd.Timedelta(days=ecart), prices_de)
    fc.journal = log_forecast(fc, now)
    print(f"[prévision] J+{horizon} {target:%d/%m} (dernier prix connu : {complets.max():%d/%m}) : base {fc.base():.1f} €/MWh "
          f"[{fc.base('q10'):.0f}-{fc.base('q90'):.0f}] (test {precision['jours']} j : écart base "
          f"{precision['mae_base']:.1f} €, naïf {precision['mae_base_naif']:.1f} €, facteur fourchette {k:.2f})",
          file=sys.stderr)
    return fc


def previous_vs_actual(journal: Optional[pd.DataFrame], prices: Optional[pd.Series], day: pd.Timestamp,
                       horizon: int) -> Optional[dict]:
    """Prévision émise pour `day` (même horizon) comparée aux prix publiés ; écart moyen sur 30 jours."""
    if journal is None or prices is None or prices.empty:
        return None
    hp = _hourly(prices)
    daily = hp.groupby(hp.index.normalize()).mean()
    j = journal[journal["horizon"] == horizon].copy()
    j["reel"] = j["jour"].map(daily)
    j = j.dropna(subset=["reel"])
    row = j[j["jour"] == day]
    if row.empty:
        return None
    recent = j[j["jour"] > day - pd.Timedelta(days=30)]
    return {"jour": day, "prevu": float(row["base"].iloc[0]), "reel": float(row["reel"].iloc[0]),
            "ecart_moyen_30j": float((recent["base"] - recent["reel"]).abs().mean()), "n_30j": int(len(recent))}
