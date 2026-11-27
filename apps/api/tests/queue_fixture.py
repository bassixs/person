"""Transport probe for 90A only. Integrated runs use the candidate Celery app."""

import os
import urllib.request

from celery import Celery

app = Celery("qa_probe", broker=os.environ["REDIS_URL"])
app.conf.beat_schedule = {
    "service-probe": {
        "task": "qa.tick",
        "schedule": 15.0,
        "options": {"queue": "qa-service"},
    }
}


@app.task(name="qa.tick")
def tick():
    import psycopg

    with psycopg.connect("postgresql://qa:synthetic@postgres/qa") as db:
        db.execute("insert into qa_probe_ticks values (clock_timestamp())")


@app.task(name="qa.call")
def call():
    request = urllib.request.Request(
        "https://provider:8080/v1/chat/completions",
        data=b'{"model":"qa-model"}',
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        response.read()
