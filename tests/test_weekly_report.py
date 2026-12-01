from datetime import date

import pytest

from acidmom import db, notify


def _insert(conn, name, vessel_type, event_date, created_at="2026-11-30 22:00:00"):
    conn.execute(
        "INSERT INTO incident (vessel_name, vessel_type, event_date, created_at, event_type, severity) "
        "VALUES (?, ?, ?, ?, 'fire_explosion', 'serious')",
        (name, vessel_type, event_date, created_at),
    )


def test_weekly_uses_occurrence_window_and_cargo_type():
    with db.connect(":memory:") as conn:
        _insert(conn, "Na borda", "GENERAL CARGO SHIP", "2026-11-25")
        _insert(conn, "No último dia", "Ro-Ro Cargo Ship", "2026-12-01")
        _insert(conn, "Dia 8", "tanker", "2026-11-24")
        _insert(conn, "Data futura", "tanker", "2026-12-02")
        _insert(conn, "MSC Lírica", "container ship", None)
        _insert(conn, "Lírica corrigido", "cruise ship", "2021-03-12")
        _insert(conn, "Outro cruzeiro", "cruise ship", "2026-11-30")
        _insert(conn, "Tipo ambíguo", "ro-ro ferry", "2026-11-30")
        _insert(conn, "Data impossível", "cargo ship", "2026-11-31")
        _insert(conn, "Sem data, cadastro antigo", "cargo ship", None, "2026-11-24 21:00:00")
        before = conn.total_changes
        subject, text, body = notify.weekly_report(conn, as_of=date(2026, 12, 1))
        assert "2 acidente(s)" in subject
        for output in (text, body):
            assert "25/11/2026 a 01/12/2026" in output
            assert "Na borda" in output and "No último dia" in output
            assert "2 registro(s)" in output and "1 ocorrência(s)" in output
            for excluded in ("Dia 8", "Data futura", "Lírica", "Outro cruzeiro", "Tipo ambíguo",
                             "Data impossível", "Sem data, cadastro antigo"):
                assert excluded not in output
        assert conn.total_changes == before


def test_weekly_empty_main_count_still_reports_pending():
    with db.connect(":memory:") as conn:
        _insert(conn, "Indeterminado", None, "2026-11-30")
        subject, text, body = notify.weekly_report(conn, as_of=date(2026, 12, 1))
        assert "0 acidente(s)" in subject
        assert "Nenhum acidente de carga" in text and "1 ocorrência(s)" in body
        with pytest.raises(ValueError):
            notify.weekly_report(conn, days=0)
