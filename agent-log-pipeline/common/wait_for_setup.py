"""等 es-setup 完成才讓服務啟動（k8s initContainer 用）。

為什麼需要：如果 ingest-api 在 index template 建好之前就收到 log，
ES 會把 log-{agent} 建成「一般 index」而不是 data stream，之後只能刪掉重建。

用法：python -m common.wait_for_setup     （逾時：WAIT_FOR_SETUP_TIMEOUT 秒，預設 600）
"""
from __future__ import annotations

import logging
import os
import sys
import time

from common.es import REGISTRY_INDEX, make_sync_client


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    log = logging.getLogger("wait_for_setup")
    timeout = float(os.getenv("WAIT_FOR_SETUP_TIMEOUT", "600"))
    deadline = time.monotonic() + timeout
    es = make_sync_client()
    while True:
        try:
            # es-setup 最後一步才建 registry，所以 registry 存在 = template 也已經建好。
            # 只檢查 index（不查 template），服務的 API key 就不需要 manage_index_templates 權限。
            if es.indices.exists(index=REGISTRY_INDEX):
                log.info("es-setup done: index %s exists", REGISTRY_INDEX)
                return 0
            log.info("waiting for es-setup (index %s)", REGISTRY_INDEX)
        except Exception as exc:  # noqa: BLE001 - ES 還沒好、權限不足等，持續等
            log.info("waiting for elasticsearch: %s", exc)
        if time.monotonic() > deadline:
            log.error("gave up after %.0fs", timeout)
            return 1
        time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
