"""Python Lite example for an asset API and CMDB test target."""

import requests


def handle(context, input_value):
    source = context.config["source_url"].rstrip("/")
    target = context.config["target_url"].rstrip("/")
    source_token = context.secrets.get("SOURCE_TOKEN")
    target_token = context.secrets.get("TARGET_TOKEN")
    if not source_token or not target_token:
        raise ValueError("Bind SOURCE_TOKEN and TARGET_TOKEN before running")

    cursor = 1
    total = 0
    for _ in range(20):
        response = requests.get(
            source + "/assets",
            params={"page": cursor},
            headers={"Authorization": f"Bearer {source_token}"},
            timeout=10,
        )
        response.raise_for_status()
        page = response.json()
        for record in page["items"]:
            response = requests.post(
                target + "/records",
                json={"external_id": record["id"], "cpu_count": record["cores"]},
                headers={"Authorization": f"Bearer {target_token}"},
                timeout=10,
            )
            response.raise_for_status()
            total += 1
        cursor = page.get("next")
        if cursor is None:
            context.logger.info("Collected %d records", total)
            return {"collected": total}
    raise RuntimeError("API pagination exceeded 20 pages")
