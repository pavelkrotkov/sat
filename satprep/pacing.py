"""Reading and Writing pacing, measured separately from the exam deadline."""

from datetime import timedelta

SIZE = 27
DURATION = timedelta(minutes=32)
MODULE_MS = DURATION // timedelta(milliseconds=1)


def target_ms(count):
    return round(MODULE_MS * count / SIZE)


def clock_text(ms):
    if ms is None:
        return "unavailable"
    minutes, seconds = divmod(ms // 1000, 60)
    return f"{minutes}:{seconds:02d}"


def pace_text(ms, count):
    if ms is None or not count:
        return "Pace unavailable"
    delta = target_ms(count) - ms
    if abs(delta) < 1000:
        return "On pace"
    return f"{clock_text(abs(delta))} {'ahead' if delta > 0 else 'behind'}"


def measured(ms):
    return isinstance(ms, int) and ms > 0


def answer_times(times, current=None):
    durations = [ms for ms in times if measured(ms)]
    total = sum(durations)
    count = len(durations)
    return {
        "module_ms": MODULE_MS,
        "size": SIZE,
        "current": current if measured(current) else None,
        "total": total,
        "count": count,
        "saved": len(times),
        "average": total // count if count else None,
        "target": target_ms(count + 1),
    }


def drill_times(conn, sid, state, qid=None):
    if state.mode in ("introduction", "foundation"):
        return None
    times = dict(
        conn.execute("SELECT question_id, time_ms FROM attempts WHERE session_id=?", (sid,))
    )
    return {**answer_times(list(times.values()), times.get(qid)), "answered": qid in times}
