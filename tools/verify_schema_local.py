"""Verify db/schema.sql against a throwaway local PostgreSQL (15+), using real engine output.

Checks: idempotent DDL, Python<->Postgres SHA-256 agreement, FINAL immutability, one FINAL
per ipo/mode, 15:15 rule, veto=>AVOID rule, Mainboard-only enum, RLS for testers/non-testers/
anon, 15-tester cap, heartbeat pruning, generated outcome columns and the precision view.

    pip install "psycopg[binary]"
    python tools/verify_schema_local.py --dsn "host=/tmp/pg port=55432 user=postgres"
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ipo_engine.cases import CASES  # noqa: E402
from ipo_engine.db_rows import ipo_row, verdict_row  # noqa: E402
from ipo_engine.models import Mode  # noqa: E402
from ipo_engine.scoring_engine import score_ipo  # noqa: E402

PASSED: list[str] = []


def check(name: str, ok: bool) -> None:
    if not ok:
        raise SystemExit(f"FAIL: {name}")
    PASSED.append(name)
    print(f"ok  {name}")


def expect_error(conn: psycopg.Connection, sql: str, params: tuple | dict | None, needle: str, name: str) -> None:
    try:
        with conn.transaction():
            conn.execute(sql, params)
    except psycopg.Error as exc:
        check(name, needle.lower() in str(exc).lower())
        return
    check(name + " (expected an error)", False)


def insert(conn: psycopg.Connection, table: str, row: dict) -> None:
    cols = list(row)
    vals = [Jsonb(v) if isinstance(v, (dict, list)) else v for v in row.values()]
    conn.execute(f"insert into public.{table} ({', '.join(cols)}) values ({', '.join(['%s'] * len(cols))})", vals)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default="host=/tmp/pg port=55432 user=postgres")
    ap.add_argument("--db", default="ipo_schema_test")
    args = ap.parse_args()
    with psycopg.connect(args.dsn + " dbname=postgres", autocommit=True) as admin:
        admin.execute(f"drop database if exists {args.db}")
        admin.execute(f"create database {args.db}")
    conn = psycopg.connect(f"{args.dsn} dbname={args.db}", autocommit=True)
    conn.execute((ROOT / "db" / "local_test_stub.sql").read_text())
    schema = (ROOT / "db" / "schema.sql").read_text()
    conn.execute(schema)
    conn.execute(schema)  # idempotency
    check("schema applies twice (idempotent)", True)

    # --- real engine output -> rows; DB recomputes sha256(hashed_payload)
    for case in CASES:
        insert(conn, "ipos", ipo_row(case.engine_input))
        for mode in Mode:
            insert(conn, "score_verdicts", verdict_row(case.engine_input, score_ipo(case.engine_input, mode)))
    n = conn.execute("select count(*) from score_verdicts where snapshot_type = 'FINAL_D3_1515'").fetchone()[0]
    check("16 FINAL verdicts accepted: Python and Postgres SHA-256 agree", n == 16)

    sky = next(c for c in CASES if c.name.startswith("Skyways"))
    r = score_ipo(sky.engine_input)
    row = verdict_row(sky.engine_input, r)
    tampered = {**row, "mode": "SNIPER", "hashed_payload": row["hashed_payload"].replace('"AVOID"', '"HIGH_CONFIDENCE_APPLY"')}
    conn.execute("delete from score_verdicts where false")
    expect_error(conn, "insert into score_verdicts (ipo_id, model_version, mode, snapshot_type, decision_at, p_subscription, p_valuation, "
                 "p_anchor, p_fundamentals, p_macro, total_score, regime, verdict, input_json, result_json, hashed_payload, input_hash, "
                 "config_hash, sha256_hash) values (%(ipo_id)s, 'tamper_test', %(mode)s, 'PRELIM', %(decision_at)s, 1,1,1,1,1, 50, 'AMBER', "
                 "'NEUTRAL_SKIP', '{}', '{}', %(hashed_payload)s, %(input_hash)s, %(config_hash)s, %(sha256_hash)s)",
                 tampered, "hash_matches_payload", "tampered payload rejected by CHECK")

    vid = conn.execute("select id from score_verdicts where snapshot_type='FINAL_D3_1515' limit 1").fetchone()[0]
    expect_error(conn, "update score_verdicts set total_score = 99 where id = %s", (vid,), "immutable", "FINAL row UPDATE blocked")
    expect_error(conn, "delete from score_verdicts where id = %s", (vid,), "immutable", "FINAL row DELETE blocked")
    expect_error(conn, "truncate score_verdicts cascade", None, "cannot be truncated", "TRUNCATE blocked")
    sub2 = sky.engine_input.subscription.model_copy(update={"captured_at": sky.engine_input.subscription.captured_at.replace(minute=6)})
    second = sky.engine_input.model_copy(update={"subscription": sub2})
    row2 = verdict_row(second, score_ipo(second))
    cols = list(row2)
    vals = [Jsonb(v) if isinstance(v, (dict, list)) else v for v in row2.values()]
    expect_error(conn, f"insert into score_verdicts ({', '.join(cols)}) values ({', '.join(['%s'] * len(cols))})", tuple(vals),
                 "score_verdicts_one_final", "second FINAL for same IPO/mode/version rejected")

    early = {**row, "decision_at": "2026-09-10T15:00:00+05:30"}
    expect_error(conn, "insert into score_verdicts (ipo_id, model_version, mode, snapshot_type, decision_at, p_subscription, p_valuation, "
                 "p_anchor, p_fundamentals, p_macro, total_score, regime, verdict, input_json, result_json, hashed_payload, input_hash, "
                 "config_hash, sha256_hash) values (%(ipo_id)s, 'early', 'DEFAULT', 'FINAL_D3_1515', %(decision_at)s, 1,1,1,1,1, 50, 'AMBER', "
                 "'AVOID', '{}', '{}', %(hashed_payload)s, %(input_hash)s, %(config_hash)s, %(sha256_hash)s)",
                 early, "final_not_before_1515", "FINAL before 15:15 IST rejected")
    expect_error(conn, "insert into score_verdicts (ipo_id, model_version, mode, snapshot_type, decision_at, p_subscription, p_valuation, "
                 "p_anchor, p_fundamentals, p_macro, total_score, regime, vetoes, verdict, input_json, result_json, hashed_payload, "
                 "input_hash, config_hash, sha256_hash) values (%(ipo_id)s, 'veto', 'DEFAULT', 'PRELIM', %(decision_at)s, 1,1,1,1,1, 80, "
                 "'AMBER', '[{\"code\":\"V06\"}]', 'HIGH_CONFIDENCE_APPLY', '{}', '{}', %(hashed_payload)s, %(input_hash)s, "
                 "%(config_hash)s, %(sha256_hash)s)", row, "vetoed_means_avoid", "vetoed APPLY rejected")
    expect_error(conn, "insert into ipos (id, company, board, price_high) values ('X', 'X SME', 'SME', 10)", None,
                 "invalid input value for enum", "SME board rejected by enum")

    # --- outcomes + view
    for case in CASES:
        if case.actual_open_pct is None:
            continue
        price = case.engine_input.issue.cap_price
        conn.execute("insert into listing_outcomes (ipo_id, listing_date, issue_price, listing_open, source) values (%s, %s, %s, %s, 'NSE_BHAVCOPY')",
                     (case.engine_input.issue.ipo_id, case.engine_input.issue.close_date, price, round(price * (1 + case.actual_open_pct / 100), 2)))
    prec = conn.execute("select n_apply, tp, precision from v_live_precision where mode='DEFAULT'").fetchone()
    check(f"precision view computes (n_apply={prec[0]}, tp={prec[1]}, precision={prec[2]})", prec[0] == 2 and prec[1] == 2)
    sky_hit = conn.execute("select hit_open, open_gain_pct from listing_outcomes where ipo_id = 'SKYWAYS-2026'").fetchone()
    check("generated outcome columns (Skyways open < issue)", sky_hit[0] is False and float(sky_hit[1]) < 0)

    # --- RLS
    conn.execute("insert into allowed_testers (email) values ('tester@example.com')")
    tester_claims = json.dumps({"email": "tester@example.com", "sub": str(uuid.uuid4())})
    with conn.transaction():
        conn.execute("set local role authenticated")
        conn.execute("select set_config('request.jwt.claims', %s, true)", (tester_claims,))
        seen = conn.execute("select count(*) from score_verdicts").fetchone()[0]
        check("RLS: tester reads verdicts", seen == 16)
    with conn.transaction():
        conn.execute("set local role authenticated")
        conn.execute("select set_config('request.jwt.claims', %s, true)", (json.dumps({"email": "stranger@example.com"}),))
        seen = conn.execute("select count(*) from score_verdicts").fetchone()[0]
        check("RLS: non-tester sees nothing", seen == 0)
    expect_error(conn, "set local role anon; select count(*) from score_verdicts", None, "permission denied", "anon has no access")
    with conn.transaction():
        conn.execute("set local role authenticated")
        conn.execute("select set_config('request.jwt.claims', %s, true)", (tester_claims,))
        try:
            with conn.transaction():
                conn.execute("update ipos set company = 'x'")
            check("tester cannot write (expected an error)", False)
        except psycopg.Error as exc:
            check("RLS: tester cannot write", "permission denied" in str(exc).lower())
    expect_error(conn, "set local role authenticated; select count(*) from allowed_testers", None, "permission denied", "testers list hidden from clients")

    # --- cap of 15 testers
    for k in range(14):
        conn.execute("insert into allowed_testers (email) values (%s)", (f"t{k}@example.com",))
    expect_error(conn, "insert into allowed_testers (email) values ('sixteen@example.com')", None, "at most 15", "16th active tester rejected")

    # --- heartbeat
    conn.execute("insert into heartbeat_log (ping_at, source) values (now() - interval '120 days', 'old'), (now(), 'github-actions')")
    pruned = conn.execute("select public.prune_heartbeats(90)").fetchone()[0]
    check("heartbeat insert + prune", pruned == 1)
    conn.close()
    print(f"\nALL {len(PASSED)} SCHEMA CHECKS PASSED")


if __name__ == "__main__":
    main()
