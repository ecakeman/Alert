"""Seed the optional Knowledge Agent before the fault drill; print its document ID."""

import json
import os
import time
import uuid
from urllib.request import Request, urlopen

base = "http://127.0.0.1:8000"
auth = {"Authorization": "Bearer " + os.environ["KNOWLEDGE_A2A_TOKEN"]}
boundary = uuid.uuid4().hex
payload = (
    f"--{boundary}\r\n"
    'Content-Disposition: form-data; name="file"; filename="orders.txt"\r\n'
    "Content-Type: text/plain\r\n\r\n"
    "orders-api operations manual: if the orders database connection pool is exhausted, "
    "inspect checkout timeouts and pool waiters before changing pool size.\r\n"
    f"--{boundary}\r\n"
    'Content-Disposition: form-data; name="title"\r\n\r\n'
    f"orders-api pool {boundary[:8]}\r\n--{boundary}--\r\n"
).encode()
request = Request(base + "/spaces/operations-manual/documents", data=payload, headers={
    **auth, "Content-Type": f"multipart/form-data; boundary={boundary}",
})
with urlopen(request, timeout=15) as response:
    created = json.load(response)
for _ in range(60):
    with urlopen(Request(f"{base}/jobs/{created['job_id']}", headers=auth), timeout=5) as response:
        job = json.load(response)
    if job["status"] == "READY":
        print(created["document_id"])
        break
    if job["status"] == "FAILED":
        raise SystemExit("Knowledge document ingestion failed")
    time.sleep(1)
else:
    raise SystemExit("Knowledge document ingestion timed out")
