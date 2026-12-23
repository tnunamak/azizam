"""How often each model behind a list of backup models answered, counted from the receipts of the last days.

Every step a request tried has its own receipt, so a failed first model followed by a backup is one answer: the
backup's. The result holds names and counts only."""
from __future__ import annotations

import sqlite3

WINDOW_SECONDS = 7 * 24 * 60 * 60


def backup_model_use(
    conn: sqlite3.Connection, *, since: int, until: int
) -> dict:
    """Answers per asked name and model from ``since`` up to ``until``, at most seven days; the busiest model first."""
    if type(since) is not int or type(until) is not int:
        raise ValueError("receipt bounds must be integer seconds")
    if since >= until or until - since > WINDOW_SECONDS:
        raise ValueError("receipt window must be positive and at most seven days")

    rows = conn.execute(
        """
        WITH steps AS (
            SELECT
                CASE WHEN json_valid(receipt_json) THEN
                    CASE WHEN json_type(receipt_json, '$.requested_model') = 'text'
                    THEN json_extract(receipt_json, '$.requested_model') END
                END AS name,
                CASE WHEN json_valid(receipt_json) THEN
                    CASE WHEN json_type(receipt_json, '$.metadata.model_step') = 'object'
                        AND json_type(receipt_json, '$.metadata.model_step.model') = 'text'
                    THEN json_extract(receipt_json, '$.metadata.model_step.model') END
                END AS model
            FROM receipts
            WHERE created_at >= ? AND created_at < ? AND status = 'succeeded'
        )
        SELECT name, model, COUNT(*) AS answers
        FROM steps
        WHERE name IS NOT NULL AND name != ''
          AND model IS NOT NULL AND model != ''
        GROUP BY name, model
        ORDER BY name, answers DESC, model
        """,
        (since, until),
    )
    names: dict[str, dict] = {}
    for name, model, answers in rows:
        entry = names.setdefault(name, {"name": name, "answers": 0, "steps": []})
        entry["answers"] += answers
        entry["steps"].append({"model": model, "answers": answers})
    return {"since": since, "until": until, "names": list(names.values())}
