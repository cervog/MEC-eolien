import numpy as np
import pandas as pd

from bulletin import TZ, analysis as an, weather
from bulletin import indicators as ind
from bulletin.demo import demo_data
from bulletin.render import build_context, render_html
from bulletin.sources import FRONTIERES, VOISINS_PRIX

NOW = pd.Timestamp("2026-12-06 05:30", tz=TZ)
TODAY = NOW.normalize()
DAY = pd.Timedelta(days=1)


def _factors():
    data = demo_data(NOW)
    outages = ind.latest_outages(data.outages)
    return data, an.day_factors(data, TODAY - DAY, NOW - DAY, outages), an.day_factors(data, TODAY, NOW, outages)


def test_facteurs_du_jour():
    data, hier, auj = _factors()
    # Hier : réalisé ; aujourd'hui : prévision.
    assert hier.load_mean < auj.load_mean
    assert abs(auj.residual_mean - (auj.load_mean - auj.wind - auj.solar)) < 0.2
    assert hier.temp == 6.8 and auj.temp == 4.9
    assert auj.export == 9.8 and hier.export == 11.5
    assert 40 < auj.nuclear < 63


def test_analyse_haussiers_et_baissiers():
    data, hier, auj = _factors()
    voisins = an.neighbours_table(data.neighbour_prices, data.prices, VOISINS_PRIX, TODAY)
    res = an.analysis(hier, auj, voisins)
    hausse = " ".join(res["hausse"])
    assert "froid" in hausse and "consommation" in hausse and "éolien" in hausse
    assert any("exports" in b for b in res["baisse"])
    assert res["synthese"] and res["constats"]


def test_analyse_sans_donnees_complementaires():
    data = demo_data(NOW)
    data.load = data.res_forecast = data.net_position = data.flows = data.weather = None
    data.neighbour_prices = None
    ctx = build_context(data)
    assert ctx["voisins"] is None and ctx["echanges"] is None
    html = render_html(ctx)
    assert "Analyse des prix" in html


def test_tableaux_voisins_et_echanges():
    data = demo_data(NOW)
    voisins = an.neighbours_table(data.neighbour_prices, data.prices, VOISINS_PRIX, TODAY)
    assert "France" in set(voisins["zone"])
    assert list(voisins["base"]) == sorted(voisins["base"])
    ech = an.flows_table(data.flows, FRONTIERES)
    assert len(ech) == len(FRONTIERES)


def test_normale_meteo_autour_du_nouvel_an():
    idx = pd.date_range("2000-01-01", "2019-12-31", freq="D")
    hist = pd.Series(np.where(idx.month == 1, 4.0, np.where(idx.month == 12, 6.0, 20.0)), index=idx)
    # Le 2 janvier, la fenêtre ±7 jours couvre fin décembre et début janvier.
    n = weather.normal_for(hist, pd.Timestamp("2026-01-02"))
    assert 4.0 < n < 6.0


def test_ponderation_population():
    payload = [{"daily": {"time": ["2026-12-06"], "temperature_2m_mean": [10.0 if i == 0 else 0.0]}}
               for i in range(len(weather.VILLES))]
    t = weather.weighted_daily(payload, "temperature_2m_mean").iloc[0]
    poids = [v[2] for v in weather.VILLES.values()]
    assert abs(t - 10 * poids[0] / sum(poids)) < 1e-9


def test_frontiere_toujours_importatrice():
    idx = pd.date_range(TODAY - DAY, periods=24, freq="h", tz=TZ)
    t = an.flows_table(pd.DataFrame({"ES": [-1000.0] * 12 + [-2000.0] * 12}, index=idx), FRONTIERES)
    assert t.loc[0, "export_max_mw"] == 0 and t.loc[0, "import_max_mw"] == 2000


def _voisins(var):
    return pd.DataFrame([
        {"zone": "France", "base": 100.0, "peak": 110.0, "ecart": 0.0, "veille": 80.0},
        {"zone": "Allemagne", "base": 105.0, "peak": 115.0, "ecart": 5.0, "veille": 105.0 - var},
        {"zone": "Belgique", "base": 103.0, "peak": 112.0, "ecart": 3.0, "veille": 103.0 - var},
    ])


def test_synthese_majorite_et_voisins():
    s = an._synthese(20.0, ["a", "b"], ["c"], 1.0, _voisins(25.0))
    assert "plutôt orientés (2 facteur(s) contre 1) à la hausse, cohérents" in s
    assert "même sens (variation médiane +25,0 €)" in s


def test_synthese_contrastee_et_voisins_inverses():
    s = an._synthese(28.1, ["a", "b"], ["c", "d"], 0.3, _voisins(-10.0))
    assert s.startswith("Fondamentaux français contrastés") and "+0,3 GW" in s
    assert "sens inverse" in s


def test_synthese_sans_facteur_ni_voisins():
    assert an._synthese(3.0, [], [], None, None) is None
    assert "orientés à la baisse" in an._synthese(-30.0, [], ["x"], -5.0, None)


def test_edition_midi():
    data = demo_data(NOW)
    ctx = build_context(data, "midi")
    assert ctx["aujourdhui"].day == TODAY + DAY and ctx["hier"].day == TODAY
    assert ctx["mix"] is None and ctx["echanges"] is None
    assert all("vs aujourd'hui" in c for c in ctx["analyse"]["constats"] if " vs " in c)
    from bulletin.render import subject
    sujet = subject(ctx)
    assert sujet.startswith("Bulletin J+1 électricité FR – 07/12/2026 · Spot base")
    html = render_html(ctx)
    assert "Édition J+1" in html and "ce qui change demain" in html
    assert "Mix de production" not in html and "Échanges aux interconnexions" not in html
    assert "Base aujourd&#39;hui" in html or "Base aujourd'hui" in html


def test_edition_midi_refuse_sans_prix_j1(capsys):
    from bulletin.__main__ import main
    import bulletin.demo as demo
    orig = demo.demo_data
    def sans_j1(now):
        d = orig(now)
        d.prices = d.prices[d.prices.index < now.normalize() + DAY]
        return d
    demo.demo_data = sans_j1
    try:
        assert main(["--demo", "--edition", "midi"]) == 2
    finally:
        demo.demo_data = orig
    assert "Prix spot J+1 absents" in capsys.readouterr().err


def test_publication_j1(monkeypatch):
    from bulletin import fallback, sources
    idx = pd.date_range(TODAY - DAY, periods=3 * 96, freq="15min", tz=TZ)
    complet = pd.Series(50.0, index=idx)
    monkeypatch.setattr(fallback, "energy_charts_prices", lambda now, timeout=None: complet)
    assert sources.day_ahead_published(None, NOW)
    monkeypatch.setattr(fallback, "energy_charts_prices", lambda now, timeout=None: complet[complet.index < TODAY + DAY])
    assert not sources.day_ahead_published(None, NOW)
