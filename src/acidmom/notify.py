"""E-mails: aviso imediato de acidente muito grave e relatório semanal."""

import html
import json
import logging
import os
import smtplib
import sqlite3
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage

log = logging.getLogger(__name__)

SEVERITY_PT = {
    "very_serious": "muito grave",
    "serious": "grave",
    "less_serious": "menos grave",
    "marine_incident": "incidente marítimo",
    "unknown": "gravidade desconhecida",
}
EVENT_PT = {
    "collision": "colisão",
    "contact": "abalroamento (contato)",
    "grounding": "encalhe",
    "fire_explosion": "incêndio/explosão",
    "flooding_foundering": "alagamento/naufrágio",
    "capsizing": "emborcamento",
    "loss_of_control": "perda de propulsão ou governo",
    "hull_failure": "falha estrutural",
    "cargo_loss": "perda de carga",
    "occupational_fatality": "acidente de trabalho fatal",
    "pilot_transfer": "acidente no embarque/desembarque do prático",
    "other": "outro",
}
ALERT_SEVERITIES = ("very_serious",)
# Aviso imediato só para acidentes recentes.
ALERT_MAX_AGE_DAYS = 3
SMTP_TIMEOUT = 60  # segundos


def _sources(conn: sqlite3.Connection, incident_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT s.source, s.url, s.title FROM incident_mention im
           JOIN mention m ON m.id = im.mention_id
           JOIN source_item s ON s.id = m.source_item_id
           WHERE im.incident_id = ? ORDER BY s.published_at""",
        (incident_id,),
    ).fetchall()


def _victims(row: sqlite3.Row) -> str:
    parts = [f"{row[k]} {label}" for k, label in
             (("dead", "morto(s)"), ("missing", "desaparecido(s)"), ("injured", "ferido(s)"), ("rescued", "resgatado(s)")) if row[k] is not None]
    return ", ".join(parts)


def historical_summary(conn, row):
    revision = conn.execute("SELECT evidence FROM casualty_revision WHERE incident_id=? ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
    summary = row["summary"] or ""
    if revision:
        return "Relato inicial (histórico): " + summary + " Atualização de vítimas: " + revision["evidence"]
    return summary


def format_incident(conn: sqlite3.Connection, row: sqlite3.Row) -> tuple[str, str]:
    """Texto puro e HTML de um acidente."""
    title = f"{row['vessel_name'] or 'Navio não identificado'}: {EVENT_PT.get(row['event_type'], row['event_type'])}"
    details = [
        ("Gravidade", SEVERITY_PT.get(row["severity"], row["severity"])),
        ("Data", row["event_date"] or "não informada"),
        ("Local", ", ".join(filter(None, [row["location"], row["country"]])) or "não informado"),
        ("Tipo de navio", row["vessel_type"] or "não informado"),
        ("IMO", row["imo"] or "não informado"),
        ("Vítimas", _victims(row) or "nenhuma informada"),
    ]
    if row["cause_uncertain"]:
        details.append(("Causa", "incerta: zona de conflito, pode ter sido ataque"))
    sources = _sources(conn, row["id"])
    revision = conn.execute("SELECT * FROM casualty_revision WHERE incident_id=? ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
    summary = row["summary"] or ""
    if revision:
        summary = "Relato inicial (histórico): " + summary
        details.append(("Atualização de vítimas", revision["evidence"]))
    text = "\n".join([title, summary, *(f"{k}: {v}" for k, v in details), "Fontes:",
                      *(f"- {s['source']}: {s['url']}" for s in sources)])
    html_body = (
        f"<h3>{html.escape(title)}</h3><p>{html.escape(summary)}</p><ul>"
        + "".join(f"<li><b>{k}:</b> {html.escape(str(v))}</li>" for k, v in details)
        + "</ul><p>Fontes:</p><ul>"
        + "".join(f"<li><a href=\"{html.escape(s['url'])}\">{html.escape(s['source'])}</a>: "
                  f"{html.escape(s['title'])}</li>" for s in sources)
        + "</ul>"
    )
    return text, html_body


def send_email(subject: str, text: str, html_body: str) -> bool:
    """Envia por SMTP. Sem configuração, só mostra o e-mail no log (modo de teste)."""
    host, to = os.environ.get("SMTP_HOST"), os.environ.get("EMAIL_TO")
    if not host or not to:
        log.info("SMTP não configurado; e-mail não enviado.\nAssunto: %s\n%s", subject, text)
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("EMAIL_FROM") or os.environ["SMTP_USER"]
    msg["To"] = to
    msg.set_content(text)
    msg.add_alternative(f"<html><body>{html_body}</body></html>", subtype="html")
    # Um erro aqui (login recusado, servidor fora do ar) sobe para quem chamou, que decide o que fazer.
    # O timeout evita que um servidor mudo prenda a rodada até o limite de 30 minutos do GitHub.
    smtp = smtplib.SMTP(host, int(os.environ.get("SMTP_PORT") or 587), timeout=SMTP_TIMEOUT)
    try:
        smtp.starttls()
        smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        smtp.send_message(msg)
    except BaseException:
        smtp.close()
        raise
    # O e-mail já foi aceito pelo servidor. Um erro ao desligar não pode fazê-lo parecer
    # não enviado, senão a próxima rodada mandaria o mesmo aviso de novo.
    try:
        smtp.quit()
    except (smtplib.SMTPException, OSError) as exc:
        log.warning("E-mail enviado, mas a conexão não fechou direito: %s", exc)
        smtp.close()
    return True


def send_alerts(conn: sqlite3.Connection) -> int:
    """Um e-mail por acidente muito grave ainda não avisado.

    Cada acidente só é marcado como avisado depois que o e-mail sai. Se um envio falhar, o erro
    sobe e os acidentes que faltavam continuam sem marca: a próxima rodada tenta de novo, e os que
    já saíram não se repetem.
    """
    rows = conn.execute(
        f"SELECT * FROM incident WHERE alert_sent_at IS NULL AND severity IN "
        f"({','.join('?' * len(ALERT_SEVERITIES))}) "
        f"AND NOT COALESCE(cause_uncertain, 0) "
        # Sem data do acidente, não há aviso imediato: costuma ser caso antigo contado de novo
        # (ex.: série "Real Life Incident" da Marine Insight). O registro fica no acervo.
        f"AND event_date IS NOT NULL AND event_date >= date('now', ?) ORDER BY created_at",
        (*ALERT_SEVERITIES, f"-{ALERT_MAX_AGE_DAYS} days"),
    ).fetchall()
    for row in rows:
        text, html_body = format_incident(conn, row)
        subject = f"[Acid Mom] Acidente {SEVERITY_PT[row['severity']]}: {row['vessel_name'] or 'navio de carga'}"
        if send_email(subject, text, html_body):
            conn.execute("UPDATE incident SET alert_sent_at = datetime('now') WHERE id = ?", (row["id"],))
            conn.commit()
    return len(rows) + send_casualty_corrections(conn)


# O tipo vindo da extração é texto livre. Só conte rótulos que identificam carga;
# "merchant ship", "ro-ro ferry" e valores vazios não distinguem carga de passageiros.
_CARGO_TYPES = frozenset({
    "bulk carrier", "bulk cargo ship", "cargo", "cargo ship", "cargo vessel",
    "container ship", "container vessel", "containership", "general cargo",
    "general cargo ship", "general cargo vessel", "dry cargo", "dry cargo ship",
    "dry bulk carrier", "freighter", "freighter frachter", "frachter cargo ship",
    "tanker", "oil tanker", "product tanker", "fuel tanker", "crude oil tanker",
    "asphalt tanker", "chemical tanker", "supertanker", "gas carrier", "lpg carrier",
    "lng carrier", "lpg tanker", "lng tanker", "tanker lpg", "tanker lng",
    "car carrier", "vehicle carrier", "ro ro cargo ship", "ro ro cargo vessel",
    "roro cargo ship", "roro cargo vessel", "pcc", "pctc",
})
_NON_CARGO_TYPES = frozenset({
    "cruise ship", "cruise vessel", "passenger ship", "passenger vessel",
    "passenger ferry", "fishing vessel", "fishing boat", "yacht",
})


def _weekly_type(value: str | None) -> str:
    key = " ".join("".join(c if c.isalnum() else " " for c in (value or "").casefold()).split())
    if key in _CARGO_TYPES:
        return "cargo"
    if key in _NON_CARGO_TYPES:
        return "non_cargo"
    return "unknown"


def weekly_report(
    conn: sqlite3.Connection, days: int = 7, *, as_of: date | None = None,
) -> tuple[str, str, str]:
    """Relata ocorrências pela data do fato; cadastro só delimita pendências sem data."""
    if days < 1:
        raise ValueError("days deve ser positivo")
    today = as_of if as_of is not None else datetime.now(timezone.utc).date()
    first = today - timedelta(days=days - 1)
    valid_date = "date(event_date, '+0 days') = event_date"
    candidates = conn.execute(
        f"SELECT *, COALESCE({valid_date}, 0) AS valid_date FROM incident "
        f"WHERE (({valid_date}) AND event_date BETWEEN ? AND ?) "
        f"OR ((NOT COALESCE({valid_date}, 0)) AND date(created_at) BETWEEN ? AND ?) "
        "ORDER BY CASE severity WHEN 'very_serious' THEN 0 WHEN 'serious' THEN 1 "
        "WHEN 'less_serious' THEN 2 WHEN 'marine_incident' THEN 3 ELSE 4 END, event_date DESC, id",
        (first.isoformat(), today.isoformat(), first.isoformat(), today.isoformat()),
    ).fetchall()
    rows = []
    undated = unclassified = 0
    for row in candidates:
        kind = _weekly_type(row["vessel_type"])
        if kind == "non_cargo":
            continue
        if not row["valid_date"]:
            undated += 1
        elif kind == "unknown":
            unclassified += 1
        else:
            rows.append(row)

    subject = f"[Acid Mom] Relatório semanal: {len(rows)} acidente(s) de carga nos últimos {days} dias"
    period = f"Datas de ocorrência: {first:%d/%m/%Y} a {today:%d/%m/%Y} (calendário UTC)."
    if rows:
        parts = [format_incident(conn, row) for row in rows]
        reg_text, reg_html = _regions_summary(rows)
        body_text = reg_text + "\n\n" + "\n\n".join(p[0] for p in parts)
        body_html = reg_html + "<hr>" + "<hr>".join(p[1] for p in parts)
    else:
        body_text = "Nenhum acidente de carga identificado no período."
        body_html = f"<p>{body_text}</p>"

    text = period + "\n\n" + body_text
    html_body = f"<p>{period}</p>" + body_html
    if undated or unclassified:
        pending = (
            f"Fora da contagem: {undated} registro(s) cadastrado(s) no período sem data válida de ocorrência; "
            f"{unclassified} ocorrência(s) no período sem tipo de carga identificado."
        )
        text += "\n\n" + pending
        html_body += f"<p>{pending}</p>"
    return subject, text, html_body


def _regions_summary(rows: list[sqlite3.Row]) -> tuple[str, str]:
    """Tabela curta com quantos acidentes houve em cada região na semana."""
    from .regioes import contar, regiao_da_linha
    linhas = contar([{"region": regiao_da_linha(r), "severity": r["severity"]} for r in rows])
    text = "Acidentes por região:\n" + "\n".join(
        f"- {l['region']}: {l['total']} ({l['very_serious']} muito grave(s))" for l in linhas)
    cells = "".join(
        f"<tr><td>{html.escape(l['region'])}</td><td align=\"right\">{l['total']}</td>"
        f"<td align=\"right\">{l['very_serious']}</td></tr>" for l in linhas)
    table = ("<h3>Acidentes por região</h3><table cellpadding=\"4\" style=\"border-collapse:collapse\">"
             "<tr><th align=\"left\">Região</th><th>Acidentes</th><th>Muito graves</th></tr>"
             f"{cells}</table>")
    return text, table


def send_casualty_corrections(conn: sqlite3.Connection) -> int:
    """Separate durable outbox, only for revisions of previously alerted incidents.

    SMTP cannot promise exactly-once across a process crash after acceptance. Successful
    sends are marked individually; ordinary failures leave the revision pending for retry.
    """
    rows = conn.execute("""SELECT r.*, i.vessel_name FROM casualty_revision r
        JOIN incident i ON i.id=r.incident_id
        WHERE r.pending_alert=1 AND r.sent_at IS NULL ORDER BY r.id""").fetchall()
    labels = {"dead": "mortos", "missing": "desaparecidos", "injured": "feridos", "rescued": "resgatados"}
    for row in rows:
        before, after = json.loads(row["previous_data"]), json.loads(row["current_data"])
        changes = [f"{labels[k]}: {before[k] if before[k] is not None else 'não informado'} → {after[k]}"
                   for k in labels if before[k] != after[k]]
        source = conn.execute("""SELECT s.url FROM source_item s JOIN mention m
            ON m.source_item_id=s.id WHERE m.id=?""", (row["mention_id"],)).fetchone()
        text = "\n".join([f"Atualização de vítimas: {row['vessel_name'] or 'navio de carga'}",
                          *changes, f"{'Publicação da confirmação' if row['time_basis'] == 'publication_assertion' else 'Situação em'}: {row['effective_at']}", row["evidence"], source["url"]])
        subject = f"[Acid Mom] Atualização de vítimas: {row['vessel_name'] or 'navio de carga'} (revisão {row['id']})"
        if send_email(subject, text, "<pre>" + html.escape(text) + "</pre>"):
            conn.execute("UPDATE casualty_revision SET sent_at=datetime('now') WHERE id=?", (row["id"],))
            conn.commit()
    return len(rows)
