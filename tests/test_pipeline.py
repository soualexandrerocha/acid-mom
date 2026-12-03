import json
from datetime import datetime, timezone
from types import SimpleNamespace

from acidmom import cli, db, extract, notify
from test_dedup import mention


class FakeClient:
    def __init__(self, answer):
        self.calls = 0
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))
        self.answer = answer

    def _create(self, **kwargs):
        self.calls += 1
        assert kwargs["output_config"]["format"]["schema"] is extract.SCHEMA
        return SimpleNamespace(stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=json.dumps(self.answer))])


def test_too_old_items():
    assert cli.is_too_old("2022-03-13T00:00:00+00:00")
    assert not cli.is_too_old(None)
    assert not cli.is_too_old(datetime.now(timezone.utc).isoformat())


def test_keyword_filter():
    assert extract.passes_keyword_filter("Bulk carrier runs aground", "")
    assert extract.passes_keyword_filter("Navio encalha no Rio Grande", "")
    assert not extract.passes_keyword_filter("Freight rates rise", "Market report")
    assert not extract.passes_keyword_filter("Live firing exercise", "")


def test_process_waits_for_api_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    conn = db.connect(":memory:")
    db.save_items(conn, [db.SourceItem("B", "https://b/1", "Bulk carrier aground")])
    cli.cmd_process(conn, limit=10)
    assert conn.execute("SELECT status FROM source_item").fetchone()[0] == "new"


def test_process_skips_filtered_items_and_builds_incidents(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "teste")
    conn = db.connect(":memory:")
    db.save_items(conn, [db.SourceItem("A", "https://a/1", "Freight rates rise"),
                         db.SourceItem("B", "https://b/1", "Bulk carrier Star Alpha aground", "near Santos")])
    today = datetime.now(timezone.utc).date().isoformat()
    fake = FakeClient(mention(severity="very_serious", dead=1, event_date=today))
    monkeypatch.setattr(cli.anthropic, "Anthropic", lambda: fake)
    cli.cmd_process(conn, limit=10)
    statuses = dict(conn.execute("SELECT url, status FROM source_item").fetchall())
    assert statuses == {"https://a/1": "filtered_out", "https://b/1": "extracted"}
    assert fake.calls == 1

    sent = []
    monkeypatch.setattr(notify, "send_email", lambda s, t, h: sent.append((s, t)) or True)
    assert notify.send_alerts(conn) == 1
    assert "muito grave" in sent[0][0] and "https://b/1" in sent[0][1]
    assert notify.send_alerts(conn) == 0  # não repete o aviso


def test_irrelevant_items_create_nothing(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "teste")
    conn = db.connect(":memory:")
    db.save_items(conn, [db.SourceItem("B", "https://b/2", "Fishing boat capsized")])
    monkeypatch.setattr(cli.anthropic, "Anthropic", lambda: FakeClient(mention(is_relevant=False)))
    cli.cmd_process(conn, limit=10)
    assert conn.execute("SELECT status FROM source_item").fetchone()[0] == "not_relevant"
    assert conn.execute("SELECT COUNT(*) FROM incident").fetchone()[0] == 0


def test_weekly_report_lists_incidents():
    conn = db.connect(":memory:")
    from test_dedup import add
    add(conn, mention(event_date=datetime.now(timezone.utc).date().isoformat()), 1)
    add(conn, mention(event_date="2022-03-13", vessels=[{"name": "Advantage Spring", "imo": "", "type": "", "flag": ""}]), 2)
    subject, text, html_body = notify.weekly_report(conn)
    assert "1 acidente(s)" in subject and "Star Alpha" in text and "encalhe" in html_body
    assert "Advantage Spring" not in text
    assert "Acidentes por região:" in text and "<h3>Acidentes por região</h3>" in html_body


def test_attack_titles_never_reach_claude(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "teste")
    conn = db.connect(":memory:")
    db.save_items(conn, [db.SourceItem("G", "https://g/1", "Iran says cargo ship sank after hitting a mine in Strait of Hormuz"),
                         db.SourceItem("G", "https://g/2", "Incêndio em petroleiro atingido por míssil")])
    fake = FakeClient(mention())
    monkeypatch.setattr(cli.anthropic, "Anthropic", lambda: fake)
    cli.cmd_process(conn, limit=10)
    assert {r[0] for r in conn.execute("SELECT status FROM source_item")} == {"attack"}
    assert fake.calls == 0
    assert not extract.is_attack("Bulk carrier runs aground off Santos")


def test_no_immediate_alert_for_old_accidents(monkeypatch):
    conn = db.connect(":memory:")
    from test_dedup import add
    add(conn, mention(severity="very_serious", event_date="2026-01-10"), 1)
    sent = []
    monkeypatch.setattr(notify, "send_email", lambda s, t, h: sent.append(s) or True)
    assert notify.send_alerts(conn) == 0 and not sent


def test_uncertain_cause_gets_no_alert_but_is_marked(monkeypatch):
    conn = db.connect(":memory:")
    from test_dedup import add
    today = datetime.now(timezone.utc).date().isoformat()
    add(conn, mention(severity="very_serious", event_date=today, cause_uncertain=True), 1)
    monkeypatch.setattr(notify, "send_email", lambda s, t, h: True)
    assert notify.send_alerts(conn) == 0
    row = conn.execute("SELECT * FROM incident").fetchone()
    assert "pode ter sido ataque" in notify.format_incident(conn, row)[0]
    # Outra fonte que não repete a dúvida não a tira, e o aviso continua bloqueado.
    add(conn, mention(severity="very_serious", event_date=today, cause_uncertain=False), 2)
    assert conn.execute("SELECT cause_uncertain FROM incident").fetchone()[0] == 1
    assert notify.send_alerts(conn) == 0


def test_no_immediate_alert_without_event_date(monkeypatch):
    conn = db.connect(":memory:")
    from test_dedup import add
    add(conn, mention(severity="very_serious", event_date=None), 1)
    monkeypatch.setattr(notify, "send_email", lambda s, t, h: True)
    assert notify.send_alerts(conn) == 0


def test_placeholder_vessel_names_are_dropped():
    data = extract.clean({"vessels": [{"name": "MSC container ship (name not given in text)"}, {"name": "Mein Schiff 3"}]})
    assert [v["name"] for v in data["vessels"]] == ["", "Mein Schiff 3"]


def test_other_languages_pass_filter_and_attacks_are_caught():
    accidents = [
        '"Mein Schiff 3" rammt Containerschiffe: Ermittlungen gegen Kapitän',
        "Un paquebot entre en collision avec un porte-conteneurs à Bremerhaven",
        "У сухогруза на мели в Янтарном Калининградской области",
        "Bremerhaven’de üç gemili kaza, yangın",
        "货轮在长江口搁浅",
    ]
    attacks = [
        "Un pétrolier en feu dans le détroit d'Ormuz après avoir percuté des mines",
        "Hürmüz Boğazı’nda tanker mayına çarptı, yangın çıktı",
        "КСИР сообщил о подрыве танкера на мине в Ормузском проливе",
        "伊朗：一油轮在霍尔木兹海峡东部触雷起火",
        "이란 \"호르무즈서 기뢰 부딪힌 유조선 화재\"",
        "Ιράν: Πετρελαιοφόρο πήρε φωτιά στο Ορμούζ μετά από πρόσκρουση σε νάρκες",
    ]
    assert all(extract.passes_keyword_filter(t, "") for t in accidents + attacks)
    assert not any(extract.is_attack(t) for t in accidents)
    assert all(extract.is_attack(t) for t in attacks)


def test_pilot_transfer_accidents_pass_filter():
    pilot = [
        "Pilot dies after falling from pilot ladder while boarding bulk carrier",
        "Marine pilot injured in fall at Port of Santos",
        "Prático morre ao cair da escada de prático de navio graneleiro",
        "Muere un práctico del puerto de Algeciras al caer al mar",
        "Lotse stürzt beim Übersteigen auf Containerschiff",
        "Un pilote du port du Havre chute de l'échelle de pilote",
        "Pilota del porto cade dalla biscaggina di una nave",
        "Loods gewond na val van loodsladder",
        "Νεκρός πλοηγός στο λιμάνι του Πειραιά",
        "Kılavuz kaptan gemiye çıkarken denize düştü",
        "Лоцман погиб при высадке с сухогруза",
        "引航员登轮时坠落受伤",
        "水先人が転落、死亡",
        "도선사 승선 중 추락 사망",
    ]
    assert all(extract.passes_keyword_filter(t, "") for t in pilot)
    assert not any(extract.is_attack(t) for t in pilot)
    assert not extract.passes_keyword_filter("Air traffic controller shortage", "Fluglotse")
    assert "pilot_transfer" in extract.EVENT_TYPES and "pilot_transfer" in notify.EVENT_PT


def _avisos_de_hoje(conn, n):
    from test_dedup import add
    today = datetime.now(timezone.utc).date().isoformat()
    for i in range(n):
        add(conn, mention(severity="very_serious", event_date=today,
                          vessels=[{"name": f"Navio {i}", "imo": "", "type": "", "flag": ""}],
                          location=f"Lugar {i}", lat=10.0 * i, lon=10.0 * i), i + 1)
    conn.commit()


def test_failed_email_is_retried_next_round_without_repeats(monkeypatch):
    conn = db.connect(":memory:")
    _avisos_de_hoje(conn, 3)
    assert conn.execute("SELECT COUNT(*) FROM incident").fetchone()[0] == 3
    sent = []

    def falha_no_segundo(s, t, h):
        if len(sent) == 1:
            raise OSError("login recusado")
        sent.append(s)
        return True

    monkeypatch.setattr(notify, "send_email", falha_no_segundo)
    try:
        notify.send_alerts(conn)
        assert False, "o erro deveria subir"
    except OSError:
        pass
    assert len(sent) == 1
    assert conn.execute("SELECT COUNT(*) FROM incident WHERE alert_sent_at IS NULL").fetchone()[0] == 2

    # Na rodada seguinte o e-mail volta: saem só os dois que faltavam, sem repetir o primeiro.
    monkeypatch.setattr(notify, "send_email", lambda s, t, h: sent.append(s) or True)
    assert notify.send_alerts(conn) == 2
    assert len(sent) == 3 and len(set(sent)) == 3
    assert notify.send_alerts(conn) == 0


def test_email_failure_still_builds_map_and_exits_with_code_3(monkeypatch, tmp_path):
    banco = tmp_path / "acidmom.sqlite"
    conn = db.connect(str(banco))
    _avisos_de_hoje(conn, 1)
    conn.close()

    def login_recusado(s, t, h):
        raise notify.smtplib.SMTPAuthenticationError(535, b"senha errada")

    monkeypatch.setattr(notify, "send_email", login_recusado)
    try:
        cli.main(["avisar", "--banco", str(banco)])
        assert False, "deveria sair com o código 3"
    except SystemExit as exc:
        assert exc.code == cli.EXIT_EMAIL_FAILED
    try:
        cli.main(["mapa", "--banco", str(banco), "--site", str(tmp_path / "site")])
    except SystemExit:
        assert False, "o mapa não envia e-mail"
    assert (tmp_path / "site" / "index.html").exists()


def test_rodar_builds_map_even_when_email_fails(monkeypatch, tmp_path):
    banco = tmp_path / "acidmom.sqlite"
    conn = db.connect(str(banco))
    _avisos_de_hoje(conn, 1)
    conn.close()
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(cli.collectors, "collect_all", lambda config: [])
    monkeypatch.setattr(notify, "send_email", lambda s, t, h: (_ for _ in ()).throw(OSError("fora do ar")))
    fontes = tmp_path / "fontes.toml"
    fontes.write_text("")
    try:
        cli.main(["rodar", "--banco", str(banco), "--fontes", str(fontes), "--site", str(tmp_path / "site")])
        assert False, "deveria sair com o código 3"
    except SystemExit as exc:
        assert exc.code == 3
    assert (tmp_path / "site" / "index.html").exists()
    conn = db.connect(str(banco))
    assert conn.execute("SELECT alert_sent_at FROM incident").fetchone()[0] is None  # fica para a próxima


def test_send_email_counts_as_sent_when_only_quit_fails(monkeypatch):
    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def starttls(self): pass
        def login(self, u, p): pass
        def send_message(self, msg): pass
        def quit(self): raise notify.smtplib.SMTPServerDisconnected("caiu")
        def close(self): pass

    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    for k, v in {"SMTP_HOST": "h", "EMAIL_TO": "a@b", "SMTP_USER": "u", "SMTP_PASSWORD": "p"}.items():
        monkeypatch.setenv(k, v)
    assert notify.send_email("assunto", "texto", "<p>html</p>") is True


class RejectingClient:
    """Cliente falso que responde como a Anthropic com chave inválida (401)."""

    def __init__(self):
        self.calls = 0
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        import anthropic
        import httpx
        self.calls += 1
        request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        response = httpx.Response(401, request=request)
        raise anthropic.AuthenticationError("invalid x-api-key", response=response, body=None)


def test_rejected_api_key_keeps_items_in_queue(monkeypatch):
    import pytest
    monkeypatch.setenv("ANTHROPIC_API_KEY", "chave-revogada")
    client = RejectingClient()
    monkeypatch.setattr(cli.anthropic, "Anthropic", lambda: client)
    conn = db.connect(":memory:")
    db.save_items(conn, [db.SourceItem("B", f"https://b/{i}", "Bulk carrier runs aground") for i in range(3)])
    with pytest.raises(cli.ApiKeyRejected):
        cli.cmd_process(conn, limit=10)
    assert client.calls == 1  # para na primeira recusa, sem gastar chamadas
    statuses = [r[0] for r in conn.execute("SELECT status FROM source_item")]
    assert statuses == ["new", "new", "new"]


def test_requeue_returns_errors_since_date():
    conn = db.connect(":memory:")
    db.save_items(conn, [db.SourceItem("B", f"https://b/{i}", "Bulk carrier aground") for i in range(3)])
    conn.execute("UPDATE source_item SET status = 'error'")
    conn.execute("UPDATE source_item SET collected_at = '2026-11-20 10:00:00' WHERE id = 1")
    conn.execute("UPDATE source_item SET collected_at = '2026-11-27 10:00:00' WHERE id IN (2, 3)")
    conn.execute("UPDATE source_item SET status = 'extracted' WHERE id = 3")
    assert cli.cmd_requeue(conn, "2026-11-26") == 1
    statuses = dict(conn.execute("SELECT id, status FROM source_item"))
    assert statuses == {1: "error", 2: "new", 3: "extracted"}


def test_main_exits_4_when_key_rejected(monkeypatch, tmp_path):
    import pytest
    monkeypatch.setenv("ANTHROPIC_API_KEY", "chave-revogada")
    monkeypatch.setattr(cli.anthropic, "Anthropic", RejectingClient)
    banco = tmp_path / "b.sqlite"
    conn = db.connect(str(banco))
    db.save_items(conn, [db.SourceItem("B", "https://b/1", "Bulk carrier runs aground")])
    conn.close()
    with pytest.raises(SystemExit) as exc:
        cli.main(["processar", "--banco", str(banco)])
    assert exc.value.code == cli.EXIT_API_KEY_FAILED
