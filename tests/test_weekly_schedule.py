"""O relatório semanal sai na primeira rodada a partir de segunda 11h UTC, uma vez por semana."""

from datetime import date, datetime, timezone

from acidmom import cli, db, notify


def _utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def _fake_send(monkeypatch, result=True):
    sent = []

    def fake(subject, text, html_body):
        sent.append(subject)
        return result

    monkeypatch.setattr(notify, "send_email", fake)
    return sent


def test_not_due_before_monday_11_utc(monkeypatch):
    sent = _fake_send(monkeypatch)
    with db.connect(":memory:") as conn:
        assert cli.cmd_weekly(conn, only_if_due=True, now=_utc(2027, 1, 4, 10, 59)) is False
    assert sent == []


def test_sends_once_per_week_even_if_late(monkeypatch):
    sent = _fake_send(monkeypatch)
    periods = []
    real = notify.weekly_report
    monkeypatch.setattr(notify, "weekly_report",
                        lambda conn, **kw: (periods.append(kw["as_of"]), real(conn, **kw))[1])
    with db.connect(":memory:") as conn:
        assert cli.cmd_weekly(conn, only_if_due=True, now=_utc(2027, 1, 4, 11, 17)) is True
        assert cli.cmd_weekly(conn, only_if_due=True, now=_utc(2027, 1, 4, 12, 17)) is False
        assert cli.cmd_weekly(conn, only_if_due=True, now=_utc(2027, 1, 5, 8, 45)) is False
        # Semana seguinte: atrasou para terça, mas o período ainda termina na segunda.
        assert cli.cmd_weekly(conn, only_if_due=True, now=_utc(2027, 1, 12, 3, 17)) is True
    assert len(sent) == 2
    assert periods == [date(2027, 1, 4), date(2027, 1, 11)]


def test_failed_or_unconfigured_email_is_retried(monkeypatch):
    sent = _fake_send(monkeypatch, result=False)
    with db.connect(":memory:") as conn:
        assert cli.cmd_weekly(conn, only_if_due=True, now=_utc(2027, 1, 4, 11, 17)) is False
        monkeypatch.setattr(notify, "send_email", lambda *a: True)
        assert cli.cmd_weekly(conn, only_if_due=True, now=_utc(2027, 1, 4, 12, 17)) is True
    assert len(sent) == 1


def test_manual_semanal_marks_week(monkeypatch):
    sent = _fake_send(monkeypatch)
    with db.connect(":memory:") as conn:
        assert cli.cmd_weekly(conn, now=_utc(2027, 1, 4, 9, 0)) is True
        assert cli.cmd_weekly(conn, only_if_due=True, now=_utc(2027, 1, 4, 11, 17)) is False
    assert len(sent) == 1


def test_existing_database_does_not_resend_current_week(tmp_path):
    path = tmp_path / "antigo.sqlite"
    with db.connect(path) as conn:
        conn.execute("DROP TABLE weekly_sent")
        conn.execute("INSERT INTO source_item (source, url, title, content_hash) VALUES ('x', 'u', 't', 'h')")
        conn.commit()
    conn = db.connect(path)
    weeks = [r["week"] for r in conn.execute("SELECT week FROM weekly_sent")]
    today = datetime.now(timezone.utc).date()
    if today.weekday() == 0:
        assert weeks == []
    else:
        assert weeks == [cli.weekly_monday(datetime.now(timezone.utc)).isoformat()]
    conn.close()


def test_rodar_sends_weekly_when_due(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(cli, "cmd_collect", lambda conn, cfg: None)
    monkeypatch.setattr(cli, "cmd_process", lambda conn, limit: None)
    monkeypatch.setattr(cli, "cmd_alert", lambda conn: None)
    monkeypatch.setattr(cli, "cmd_weekly", lambda conn, **kw: calls.append(kw))
    monkeypatch.setattr(cli.site, "build_page", lambda conn, out: out)
    fontes = tmp_path / "fontes.toml"
    fontes.write_text("")
    cli.main(["rodar", "--banco", str(tmp_path / "b.sqlite"), "--fontes", str(fontes),
              "--site", str(tmp_path / "site")])
    assert calls == [{"only_if_due": True}]
