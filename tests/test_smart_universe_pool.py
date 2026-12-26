from app import smart_universe as universe


def test_rotation_reuses_same_scores_and_display_without_expanding_provider_calls(monkeypatch):
    from types import SimpleNamespace

    calls = []
    source = {f"T{i}": "Technology" for i in range(510)}
    monkeypatch.setattr(universe, "_SMART_CACHE", {})
    monkeypatch.setattr(universe, "base_universe", lambda: source)
    monkeypatch.setattr(universe, "build_sector_health", lambda _: {})
    monkeypatch.setattr(universe, "fetch_benchmark_frames", lambda _: {})
    monkeypatch.setattr(universe, "candidate_pool",
                        lambda items, _, requested: calls.append(requested) or items)
    monkeypatch.setattr(universe, "score_ticker",
                        lambda ticker, *_: SimpleNamespace(ticker=ticker, score=int(ticker[1:]), sector="Technology"))
    monkeypatch.setattr(universe, "diversify", lambda ranked, limit, max_per_sector: ranked[:max_per_sector])
    monkeypatch.setattr(universe, "candidate_to_company", lambda x: {"ticker": x.ticker})
    first = universe.build_smart_universe(limit=300)
    expanded = universe.build_smart_universe(limit=500)
    medium = universe.build_smart_universe(limit=350)
    assert calls == [300]
    assert len(expanded["ranked"]) == 500
    assert first["ranked"] == expanded["ranked"][:300]
    assert medium["ranked"] == expanded["ranked"][:350]
    assert first["tickers"] == expanded["tickers"]
    assert first["sector_counts"] == expanded["sector_counts"]


def test_larger_request_widens_source_pool_without_admitting_weak_sector(monkeypatch):
    monkeypatch.setattr(universe, "curated_universe", lambda: {})
    source = {
        **{f"TECH{i:03d}": "Technology" for i in range(100)},
        **{f"FIN{i:03d}": "Financials" for i in range(100)},
        **{f"WEAK{i:03d}": "Energy" for i in range(100)},
    }
    health = {
        "Technology": {"label": "Strong"},
        "Financials": {"label": "Strong"},
        "Energy": {"label": "Weak"},
    }
    small = universe.candidate_pool(source, health, requested=35)
    large = universe.candidate_pool(source, health, requested=175)
    assert len(large) > len(small)
    assert all(sector != "Energy" for sector in large.values())
    assert len(large) <= 240


def test_stale_marsh_symbol_is_normalized_at_source_boundary():
    merged = {}
    universe.merge_universe_source(
        merged,
        {"MMC": {"name": "Marsh & McLennan", "sector": "Financials"}},
        "upstream", "", [], [],
    )
    assert "MMC" not in merged
    assert merged["MRSH"]["sector"] == "Financials"
