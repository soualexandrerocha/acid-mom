"""Repetições do lote de 3/12/2026: nomes em outro alfabeto e manchetes sem nome nem data."""

from acidmom import cli, db, dedup


def mention(**over):
    base = {
        "is_relevant": True, "reason": "", "vessels": [], "event_date": "", "event_type": "flooding_foundering",
        "severity": "very_serious", "location": "off Iran", "country": "Iran", "lat": None, "lon": None,
        "coords_approximate": True, "cause_uncertain": False, "dead": None, "missing": 15, "injured": None,
        "pollution": None, "summary_pt": "Navio com milho russo afundou na costa do Irã.", "evidence": "",
    }
    return base | over


def add(conn, data, n, published="2026-12-02T10:00:00+00:00", judge=None):
    db.save_items(conn, [db.SourceItem("t", f"https://x/{n}", "t", published_at=published)])
    item_id = conn.execute("SELECT id FROM source_item WHERE url = ?", (f"https://x/{n}",)).fetchone()[0]
    return dedup.attach(conn, db.save_mention(conn, item_id, data), data, judge=judge)


def test_cyrillic_and_greek_names_are_transliterated():
    assert dedup.normalize_name("Кайрос") == "kairos"
    assert dedup.normalize_name("Τυφών") == "tyfon"
    assert dedup.normalize_name("力栄") == "力栄"
    assert dedup.normalize_name("M/V  Star-Alpha") == "star alpha"


def test_same_cyrillic_name_is_merged_with_latin_spelling():
    conn = db.connect(":memory:")
    ship = lambda name: [{"name": name, "imo": "", "type": "tanker", "flag": ""}]
    first, _ = add(conn, mention(vessels=ship("Kairos"), event_type="grounding", event_date="2026-11-28"), 1)
    second, is_new = add(conn, mention(vessels=ship("Кайрос"), event_type="grounding", event_date="2026-11-29"), 2)
    third, is_new2 = add(conn, mention(vessels=ship("Кайрос"), event_type="grounding", event_date="2026-12-03"), 3)
    assert first == second == third and not is_new and not is_new2


def test_unnamed_headline_reaches_judge_with_related_type_same_country_first():
    conn = db.connect(":memory:")
    spain, _ = add(conn, mention(country="Spain", location="off Ibiza", event_type="capsizing"), 1)
    for n in range(2, 20):  # muitos acidentes de outro país, registrados depois
        add(conn, mention(country="Cuba", location=f"Cuba {n}", missing=n, summary_pt=f"caso {n}"), n,
            judge=lambda m, c: None)
    candidates = dedup.judge_candidates(conn, mention(country="Spain", location="Spain", event_type="other")
                                        | {"published_at": "2026-12-02T12:00:00+00:00"})
    assert candidates[0]["id"] == spain
    assert candidates[0]["reports"][0]["published_at"].startswith("2026-12-02")


def test_reference_date_uses_publication_when_accident_date_is_missing():
    assert str(dedup.reference_date({"event_date": "", "published_at": "2026-11-27T08:00:00Z"})) == "2026-11-27"
    assert str(dedup.reference_date({"event_date": "2026-11-20", "published_at": "2026-11-27"})) == "2026-11-20"


def test_merge_incidents_moves_mentions_and_keeps_alert_mark():
    conn = db.connect(":memory:")
    first, _ = add(conn, mention(dead=1, missing=15), 1)
    second, _ = add(conn, mention(vessels=[{"name": "Tufan", "imo": "", "type": "", "flag": ""}], dead=2, missing=12),
                    2, judge=lambda m, c: None)
    assert first != second
    conn.execute("UPDATE incident SET alert_sent_at = '2026-12-03 01:00:00' WHERE id = ?", (second,))
    dedup.merge_incidents(conn, second, first)
    row = conn.execute("SELECT * FROM incident").fetchone()
    assert conn.execute("SELECT COUNT(*) FROM incident").fetchone()[0] == 1
    assert (row["id"], row["vessel_name"], row["dead"], row["missing"]) == (first, "Tufan", 2, 15)
    assert row["alert_sent_at"] == "2026-12-03 01:00:00"
    assert conn.execute("SELECT COUNT(*) FROM incident_mention WHERE incident_id = ?", (first,)).fetchone()[0] == 2


def test_regroup_test_mode_changes_nothing_and_apply_merges(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    conn = db.connect(":memory:")
    ship = lambda name: [{"name": name, "imo": "", "type": "tanker", "flag": ""}]
    add(conn, mention(vessels=ship("Kairos"), event_type="grounding", event_date="2026-11-28"), 1)
    # Gravados como acidentes separados, como aconteceu antes da correção.
    for n in (2, 3):
        data = mention(vessels=ship("Кайрос"), event_type="grounding", event_date="2026-11-29")
        db.save_items(conn, [db.SourceItem("t", f"https://x/{n}", "t")])
        item = conn.execute("SELECT id FROM source_item WHERE url = ?", (f"https://x/{n}",)).fetchone()[0]
        mention_id = db.save_mention(conn, item, data)
        incident_id = dedup.create_incident(conn, data)
        conn.execute("INSERT INTO incident_mention VALUES (?, ?, 1.0)", (incident_id, mention_id))
    conn.commit()
    assert cli.cmd_regroup(conn, "2000-01-01", apply=False) == 2
    assert conn.execute("SELECT COUNT(*) FROM incident").fetchone()[0] == 3
    assert cli.cmd_regroup(conn, "2000-01-01", apply=True) == 2
    assert conn.execute("SELECT COUNT(*) FROM incident").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM incident_mention").fetchone()[0] == 3
