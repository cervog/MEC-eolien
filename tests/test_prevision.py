import numpy as np
import pandas as pd
import pytest

import bulletin.prevision

from bulletin import TZ, prevision as pv
from bulletin.demo import demo_data
from bulletin.render import build_context, render_html, subject

NOW = pd.Timestamp("2026-12-06 05:30", tz=TZ)


def test_jours_feries():
    assert pv._paques(2026) == pd.Timestamp("2026-04-05")
    f = pv.jours_feries(2026)
    assert pd.Timestamp("2026-04-06").date() in f  # lundi de Pâques
    assert pd.Timestamp("2026-05-14").date() in f  # Ascension
    assert pd.Timestamp("2026-07-14").date() in f


def _synthetic(start, end):
    idx = pd.date_range(start, end, freq="h", tz=TZ, inclusive="left")
    rng = np.random.default_rng(0)
    n = len(idx)
    meteo = pd.DataFrame({
        "temp_fr": 10 + 8 * np.sin(2 * np.pi * idx.dayofyear / 365) + rng.normal(0, 2, n),
        "vent_fr": np.abs(rng.normal(7, 3, n)), "vent_de": np.abs(rng.normal(8, 3, n)),
        "soleil_fr": np.clip(600 * np.sin(np.pi * (idx.hour - 6) / 12), 0, None),
        "soleil_de": np.clip(500 * np.sin(np.pi * (idx.hour - 6) / 12), 0, None),
    }, index=idx)
    prices = (90 - 3 * meteo["temp_fr"] - 2.5 * meteo["vent_fr"] - 2 * meteo["vent_de"]
              + 20 * np.exp(-((idx.hour - 19) ** 2) / 4) + rng.normal(0, 5, n))
    return prices, meteo


@pytest.fixture
def synthetique(monkeypatch, tmp_path):
    start = NOW.normalize() - pd.Timedelta(days=150)
    prices, meteo = _synthetic(start, NOW.normalize() + pd.Timedelta(days=4))
    monkeypatch.setattr(pv, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(pv, "DEBUT_HISTORIQUE", start)
    monkeypatch.setattr(pv, "JOURS_TEST", 20)
    archive = lambda url, params: meteo[(meteo.index >= pd.Timestamp(params["start_date"], tz=TZ))
                                        & (meteo.index < pd.Timestamp(params["end_date"], tz=TZ) + pd.Timedelta(days=1))
                                        & (meteo.index < NOW.normalize() - pd.Timedelta(days=5))] if "start_date" in params \
        else meteo[(meteo.index >= NOW.normalize() - pd.Timedelta(days=14)) & (meteo.index < NOW.normalize() + pd.Timedelta(days=1))]
    monkeypatch.setattr(pv, "_weather_request", archive)
    monkeypatch.setattr(pv, "weather_forecast", lambda: meteo[meteo.index >= NOW.normalize() - pd.Timedelta(days=3)])
    known = lambda s, e, zone="FR": (prices + (5 if zone != "FR" else 0))[
        (prices.index >= s) & (prices.index < min(e, NOW.normalize() + pd.Timedelta(days=1)))]
    return prices, known


def test_prevision_bout_en_bout(synthetique):
    prices, known = synthetique
    fc = pv.forecast(known, NOW, horizon=1)
    assert fc.day == NOW.normalize() + pd.Timedelta(days=1)
    assert len(fc.hourly) == 24 and (fc.hourly["q10"] <= fc.hourly["q90"]).all()
    reel = prices[prices.index.normalize() == fc.day].mean()
    assert abs(fc.base() - reel) < 15
    assert fc.precision["mae_base"] < fc.precision["mae_base_naif"] + 5
    # Le journal est gardé dans le cache et relu au run suivant.
    assert (pv.CACHE_DIR / "journal.pkl").exists() and (pv.CACHE_DIR / "prix.pkl").exists()
    assert (pv.CACHE_DIR / "prix_de.pkl").exists()
    fc2 = pv.forecast(known, NOW, horizon=1)
    assert len(fc2.journal) == 1


def test_prevision_precedente_vs_reel():
    idx = pd.date_range(NOW.normalize(), periods=24, freq="h", tz=TZ)
    prices = pd.Series(60.0, index=idx)
    journal = pd.DataFrame([{"jour": NOW.normalize(), "horizon": 1, "emise": NOW, "base": 70.0, "pointe": 75.0, "horaire": {}}])
    bilan = pv.previous_vs_actual(journal, prices, NOW.normalize(), 1)
    assert bilan["prevu"] == 70.0 and bilan["reel"] == 60.0 and bilan["ecart_moyen_30j"] == 10.0


def test_rendu_prevision():
    data = demo_data(NOW)
    data.prices = data.prices[data.prices.index < NOW.normalize() + pd.Timedelta(days=1)]  # matin : J+1 pas publié
    ctx = build_context(data)
    html = render_html(ctx)
    assert "Prévision du prix spot (modèle)" in html and "Fourchette 80 %" in html
    assert "Prévision précédente pour le 06/12" in html
    assert "Prév. J+1" in subject(ctx)
    ctx = build_context(demo_data(NOW), "midi")
    assert "Prév. J+2" in subject(ctx)


def test_telechargement_par_tranches(monkeypatch):
    monkeypatch.setattr(pv.time, "sleep", lambda s: None)
    appels = []

    def fetch(s, e):
        appels.append((s, e))
        if len(appels) == 2:
            raise RuntimeError("599")
        return pd.Series(1.0, index=pd.date_range(s, e, freq="h", tz=TZ, inclusive="left"))

    start = pd.Timestamp("2026-01-01", tz=TZ)
    out = pv._fetch_chunked(fetch, start, start + pd.Timedelta(days=200))
    assert len(appels) == 4  # 3 tranches + 1 réessai
    assert out.index.min() == start


def test_j2_repart_des_prix_du_lendemain(synthetique):
    """À 13h, les prix de J+1 sont publiés : la prévision J+2 s'appuie sur eux (écart d'un jour)."""
    prices, _ = synthetique
    known = lambda s, e, zone="FR": prices[(prices.index >= s) & (prices.index < min(e, NOW.normalize() + pd.Timedelta(days=2)))]
    fc = pv.forecast(known, NOW, horizon=2)
    assert fc.day == NOW.normalize() + pd.Timedelta(days=2)
    assert len(fc.hourly) == 24
    assert fc.base("q10") <= fc.base() <= fc.base("q90")
