"""What the privacy policy promises to delete, and when. Runs daily in the season scheduler."""
import logging

from botocore.exceptions import BotoCoreError, ClientError

from shared import storage

log = logging.getLogger("retention")
KEEP_DAYS = 30  # stated on the privacy page

EXPIRED_PHOTOS = {
    "nominations": """SELECT n.id, n.photo_url FROM nominations n JOIN events e ON e.id = n.event_id
                      WHERE n.photo_url IS NOT NULL AND e.ends_on < current_date - %s""",
    # A claim belongs to a place, not a season, so its photo goes once the review is this old.
    "claims": """SELECT id, photo_url FROM claims
                 WHERE photo_url IS NOT NULL AND reviewed_at < now() - make_interval(days => %s)""",
}


def purge(conn) -> dict[str, int]:
    done = {"photos": 0}
    for table, sql in EXPIRED_PHOTOS.items():
        for row in conn.execute(sql, (KEEP_DAYS,)).fetchall():
            try:
                storage.delete(row["photo_url"])
            except (BotoCoreError, ClientError) as e:  # the key stays, so tomorrow's run tries again
                log.error("could not delete %s: %s", row["photo_url"], e)
                continue
            conn.execute(f"UPDATE {table} SET photo_url = NULL WHERE id = %s", (row["id"],))
            done["photos"] += 1
    done["reports"] = conn.execute("""DELETE FROM reports t USING listings l, events e WHERE l.id = t.listing_id
                                      AND e.id = l.event_id AND e.ends_on < current_date - %s""", (KEEP_DAYS,)).rowcount
    done["links"] = conn.execute("DELETE FROM opt_out_links WHERE expires_at < now() - make_interval(days => %s)",
                                 (KEEP_DAYS,)).rowcount
    return done
