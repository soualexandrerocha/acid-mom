"""Linha de comando.

    acidmom coletar     baixa itens novos de todas as fontes
    acidmom processar   filtra, extrai com o Claude e junta em acidentes
    acidmom avisar      envia e-mail para cada acidente muito grave ainda não avisado
    acidmom rodar       coletar + processar + avisar + mapa (o que o agendador chama);
                        às segundas, a partir das 11h UTC, também manda o relatório semanal
                        se ele ainda não saiu nesta semana
    acidmom semanal     envia o relatório dos últimos 7 dias agora (mesmo se já saiu)
    acidmom mapa        gera a página do mapa (site/index.html)
    acidmom reler       devolve para a fila os itens que deram erro desde --desde e faz uma rodada
    acidmom reagrupar-teste  mostra quais acidentes desde --desde são repetições, sem mudar nada
    acidmom reagrupar   junta essas repetições no banco e refaz o mapa
"""

import argparse
import logging
import os
import sys
import tomllib
from datetime import date, datetime, timedelta, timezone

import anthropic

from . import collectors, db, dedup, extract, notify, revisao, site

log = logging.getLogger("acidmom")

# Código de saída quando só o e-mail falhou: o banco e o mapa foram atualizados mesmo assim.
EXIT_EMAIL_FAILED = 3
# Código de saída quando a chave da Anthropic foi recusada: as notícias ficam na fila ("new")
# e são lidas quando a chave for trocada. O banco e o mapa foram atualizados mesmo assim.
EXIT_API_KEY_FAILED = 4

# Itens publicados há mais tempo que isso não são acidentes novos (ex.: avisos náuticos antigos ainda ativos).
MAX_AGE = timedelta(days=30)


def is_too_old(published_at: str | None) -> bool:
    if not published_at:
        return False
    return datetime.fromisoformat(published_at) < datetime.now(timezone.utc) - MAX_AGE


def cmd_collect(conn, config) -> None:
    items = collectors.collect_all(config)
    log.info("Coletados %d itens, %d novos", len(items), db.save_items(conn, items))


def _judge(client, mention: dict, candidates: list) -> int | None:
    try:
        return extract.same_event(client, mention, candidates)
    except anthropic.APIError as exc:
        log.warning("Erro na segunda opinião da deduplicação: %s", exc)
        return None


class ApiKeyRejected(Exception):
    """A Anthropic recusou a chave (401/403). Nada mais é lido nesta rodada."""


def cmd_requeue(conn, since: str) -> int:
    """Devolve para a fila os itens que deram erro de leitura desde a data dada (AAAA-MM-DD)."""
    n = conn.execute(
        "UPDATE source_item SET status = 'new' WHERE status = 'error' AND collected_at >= ?", (since,)
    ).rowcount
    conn.commit()
    log.info("Itens com erro desde %s devolvidos para a fila: %d", since, n)
    return n


def cmd_process(conn, limit: int) -> None:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        log.warning("ANTHROPIC_API_KEY não configurada; os itens coletados ficam para a próxima rodada.")
        return
    rows = conn.execute(
        "SELECT * FROM source_item WHERE status = 'new' ORDER BY id LIMIT ?", (limit,)
    ).fetchall()
    client = None
    counts = {"too_old": 0, "filtered_out": 0, "attack": 0, "not_relevant": 0, "extracted": 0, "error": 0, "new_incidents": 0}
    for row in rows:
        if is_too_old(row["published_at"]):
            status = "too_old"
        elif not extract.passes_keyword_filter(row["title"], row["body"]):
            status = "filtered_out"
        elif extract.is_attack(row["title"]):
            status = "attack"
        else:
            client = client or anthropic.Anthropic()
            try:
                data = extract.extract(client, row["title"], row["body"], row["source"], row["published_at"])
            except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
                # Chave inválida ou revogada: o item continua na fila, para não se perder.
                log.info("Processados %d itens antes da recusa da chave: %s", sum(counts.values()), counts)
                raise ApiKeyRejected(str(exc)) from exc
            except anthropic.APIError as exc:
                log.warning("Erro na API para o item %d: %s", row["id"], exc)
                data = None
            if data is None:
                status = "error"
            elif not data["is_relevant"]:
                status = "not_relevant"
            else:
                data["summary_pt"] = revisao.revisar(data["summary_pt"])
                # A data da notícia ajuda o juiz a ligar manchetes sem nome nem data do acidente.
                data["published_at"] = row["published_at"]
                mention_id = db.save_mention(conn, row["id"], data)
                _, is_new = dedup.attach(conn, mention_id, data, judge=lambda m, c: _judge(client, m, c))
                counts["new_incidents"] += is_new
                status = "extracted"
        counts[status] += 1
        conn.execute("UPDATE source_item SET status = ? WHERE id = ?", (status, row["id"]))
        conn.commit()
    log.info("Processados %d itens: %s", len(rows), counts)


def cmd_regroup(conn, since: str, apply: bool) -> int:
    """Junta acidentes repetidos registrados desde a data dada (AAAA-MM-DD).

    Cada acidente, do mais antigo para o mais novo, é comparado só com os registrados antes dele,
    pelas mesmas regras e pelo mesmo juiz de uma rodada normal. Sem apply, tudo é desfeito no fim:
    serve para conferir a lista antes de mudar o banco.
    """
    client = anthropic.Anthropic() if os.environ.get("ANTHROPIC_API_KEY") else None
    if client is None:
        log.warning("ANTHROPIC_API_KEY não configurada: só as regras, sem a segunda opinião do Claude.")
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM incident WHERE created_at >= ? ORDER BY id", (since,))]
    merged = 0
    for incident_id in ids:
        first = conn.execute(
            "SELECT m.data, s.published_at FROM incident_mention im JOIN mention m ON m.id = im.mention_id "
            "LEFT JOIN source_item s ON s.id = m.source_item_id WHERE im.incident_id = ? ORDER BY m.id LIMIT 1",
            (incident_id,)).fetchone()
        if first is None:
            continue
        mention = dedup._report(first["data"], first["published_at"])
        match = dedup.find_match(conn, mention, before_id=incident_id)
        if not match and client:
            candidates = dedup.judge_candidates(conn, mention, before_id=incident_id)
            if candidates:
                chosen = _judge(client, mention, candidates)
                if chosen in {row["id"] for row in candidates}:
                    match = (chosen, dedup.JUDGE_SCORE)
        if match:
            row = conn.execute("SELECT vessel_name, location, summary FROM incident WHERE id = ?",
                               (incident_id,)).fetchone()
            log.info("%s #%d em #%d: %s | %s", "Juntado" if apply else "Juntaria", incident_id, match[0],
                     row["vessel_name"] or row["location"] or "-", (row["summary"] or "")[:100])
            dedup.merge_incidents(conn, incident_id, match[0])
            merged += 1
    log.info("Reagrupamento desde %s: %d de %d acidentes eram repetições%s", since, merged, len(ids),
             "" if apply else " (teste: nada foi gravado)")
    if apply:
        conn.commit()
    else:
        conn.rollback()
    return merged


def cmd_alert(conn) -> None:
    log.info("Avisos de acidente muito grave: %d", notify.send_alerts(conn))


# Segunda-feira, 11h UTC (8h de Brasília): a partir daí o relatório da semana está "na hora".
WEEKLY_WEEKDAY = 0
WEEKLY_HOUR_UTC = 11


def weekly_monday(now: datetime) -> date:
    """Segunda-feira da semana de `now` (UTC)."""
    today = now.astimezone(timezone.utc).date()
    return today - timedelta(days=today.weekday())


def weekly_due(conn, now: datetime) -> date | None:
    """Devolve a segunda-feira da semana se o relatório já está na hora e ainda não saiu; senão None.

    O relatório saía só pelo agendamento "17 11 * * 1", que o GitHub chegou a atrasar de 10 a 21 horas
    (em 2026 ele saiu, por exemplo, em 28/12 às 22:17 UTC e em 15/12, terça, às 08:45 UTC). Agora
    a rodada de hora em hora manda o relatório quando ele estiver na hora, e esta tabela impede repetir.
    """
    now = now.astimezone(timezone.utc)
    monday = weekly_monday(now)
    start = datetime(monday.year, monday.month, monday.day, WEEKLY_HOUR_UTC, tzinfo=timezone.utc)
    if now < start:
        return None
    sent = conn.execute("SELECT 1 FROM weekly_sent WHERE week = ?", (monday.isoformat(),)).fetchone()
    return None if sent else monday


def cmd_weekly(conn, *, only_if_due: bool = False, now: datetime | None = None) -> bool:
    """Envia o relatório semanal. Com only_if_due, só envia se estiver na hora e ainda não saiu.

    O período termina na segunda-feira da semana, mesmo que o envio atrase para terça.
    Devolve True quando o e-mail foi aceito pelo servidor.
    """
    now = now or datetime.now(timezone.utc)
    if only_if_due:
        monday = weekly_due(conn, now)
        if monday is None:
            return False
        as_of = monday
    else:
        monday = weekly_monday(now)
        as_of = now.astimezone(timezone.utc).date()
    if not notify.send_email(*notify.weekly_report(conn, as_of=as_of)):
        return False
    conn.execute("INSERT OR REPLACE INTO weekly_sent (week, sent_at) VALUES (?, datetime('now'))",
                 (monday.isoformat(),))
    conn.commit()
    log.info("Relatório semanal enviado (semana de %s, período até %s)", monday, as_of)
    return True


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="acidmom", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("comando", choices=["coletar", "processar", "avisar", "rodar", "semanal", "mapa", "reler",
                                             "reagrupar-teste", "reagrupar"])
    parser.add_argument("--banco", default="data/acidmom.sqlite", help="arquivo do banco SQLite")
    parser.add_argument("--fontes", default="fontes.toml", help="arquivo de configuração das fontes")
    parser.add_argument("--site", default="site", help="pasta onde a página do mapa é gerada")
    parser.add_argument("--limite", type=int, default=300, help="máximo de itens processados por vez")
    parser.add_argument("--desde", default=None,
                        help="para 'reler': data (AAAA-MM-DD) a partir da qual os itens com erro voltam à fila (padrão 2026-11-26); "
                             "para 'reagrupar': data a partir da qual os acidentes são revistos (padrão 2026-11-17)")
    args = parser.parse_args(argv)
    if args.comando == "reler":
        # "reler" é uma rodada normal que antes devolve para a fila os itens com erro.
        args.comando = "rodar"
        requeue_since = args.desde or "2026-11-26"
    else:
        requeue_since = None

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    conn = db.connect(args.banco)
    if requeue_since:
        cmd_requeue(conn, requeue_since)
    if args.comando in ("reagrupar-teste", "reagrupar"):
        # Desde 17/11/2026 (PR #15) as manchetes sem nome nem data deixaram de ser juntadas.
        since = args.desde or "2026-11-17"
        cmd_regroup(conn, since, apply=args.comando == "reagrupar")
        if args.comando == "reagrupar":
            log.info("Mapa gerado em %s", site.build_page(conn, args.site))
        return
    if args.comando in ("coletar", "rodar"):
        with open(args.fontes, "rb") as f:
            cmd_collect(conn, tomllib.load(f))
    api_key_failed = False
    if args.comando in ("processar", "rodar"):
        try:
            cmd_process(conn, args.limite)
        except ApiKeyRejected as exc:
            log.error("CHAVE DA ANTHROPIC RECUSADA (%s). As notícias ficam na fila e serão lidas "
                      "quando o segredo ANTHROPIC_API_KEY for trocado.", exc)
            api_key_failed = True
    email_failed = False
    if args.comando in ("avisar", "rodar", "semanal"):
        # Uma falha no e-mail (ex.: senha do Gmail trocada) não pode impedir de gerar o mapa nem de
        # guardar o banco. O erro fica no log e no código de saída, para aparecer no GitHub.
        try:
            if args.comando == "semanal":
                cmd_weekly(conn)
            else:
                cmd_alert(conn)
        except Exception:
            log.exception("FALHA NO E-MAIL: o envio não funcionou. Os avisos que não saíram "
                          "serão tentados de novo na próxima rodada.")
            email_failed = True
    if args.comando == "rodar":
        # O relatório semanal sai na primeira rodada a partir de segunda 11h UTC. Se o e-mail
        # falhar, ele não é marcado como enviado e a rodada seguinte tenta de novo.
        try:
            cmd_weekly(conn, only_if_due=True)
        except Exception:
            log.exception("FALHA NO E-MAIL: o relatório semanal não saiu; a próxima rodada tenta de novo.")
            email_failed = True
    if args.comando in ("mapa", "rodar"):
        log.info("Mapa gerado em %s", site.build_page(conn, args.site))
    if api_key_failed:
        sys.exit(EXIT_API_KEY_FAILED)
    if email_failed:
        sys.exit(EXIT_EMAIL_FAILED)


if __name__ == "__main__":
    main()
