"""workflow 與 activity 之間傳遞的資料，以及 activity 名稱。

這個檔案會被 workflow sandbox 載入，所以只能放純資料（dataclass、常數），
不能 import ES、httpx、minio 這類會做 I/O 的套件。

⚠️ 這裡的內容都會寫進 Temporal 的 event history，在 Temporal UI 看得到。
   所以只傳 artifact_id，不傳 URL：presigned URL 裡的簽章不該出現在 UI 上。
   activity 需要 URL 時，自己從 artifact-registry 讀。
"""
from __future__ import annotations

from dataclasses import dataclass, field

DOWNLOAD_WORKFLOW = "ArtifactDownloadWorkflow"
DISPATCHER_WORKFLOW = "ArtifactDispatcherWorkflow"
DISPATCHER_WORKFLOW_ID = "artifact-dispatcher"

# activity 名稱（workflow 用字串呼叫，避免 workflow 檔案 import activity 的實作）
DISPATCH_PENDING = "dispatch_pending"
CLEANUP_REGISTRY = "cleanup_registry"
MARK_DOWNLOADING = "mark_downloading"
DOWNLOAD_AND_STORE = "download_and_store"
MARK_DONE = "mark_done"
MARK_DEAD = "mark_dead"

# download_and_store 丟出這個 type 的 ApplicationError 時不重試（4xx、超過大小、不在白名單）
PERMANENT_ERROR_TYPE = "PermanentError"
# workflow 最後失敗時的 error type，在 Temporal UI 裡可以用來辨識
ARTIFACT_DEAD_ERROR_TYPE = "ArtifactDead"


def download_workflow_id(agent: str, artifact_id: str) -> str:
    """同一個 artifact 永遠是同一個 workflow ID → Temporal 保證同時只會有一個在跑。

    以 agent 開頭，在 Temporal UI 可以用 `WorkflowId STARTS_WITH "artifact-agenta-"` 篩選。
    """
    return f"artifact-{agent}-{artifact_id}"


@dataclass
class RetryConfig:
    """下載的重試策略。由 dispatcher 從環境變數帶進來（workflow 本身不能讀環境變數）。"""

    max_attempts: int = 5
    initial_interval_seconds: int = 30
    max_interval_seconds: int = 1800
    download_timeout_seconds: int = 120


@dataclass
class ArtifactInput:
    artifact_id: str
    agent: str
    retry: RetryConfig = field(default_factory=RetryConfig)


@dataclass
class StoredArtifact:
    minio_bucket: str
    minio_key: str
    content_sha256: str
    content_type: str
    size_bytes: int
    attempts: int = 1  # 第幾次嘗試才成功


@dataclass
class MarkDoneInput:
    artifact_id: str
    stored: StoredArtifact


@dataclass
class MarkDeadInput:
    artifact_id: str
    error: str


@dataclass
class DispatcherConfig:
    task_queue: str
    batch_size: int = 100
    poll_interval_seconds: int = 10
    cleanup_interval_seconds: int = 3600
    retry: RetryConfig = field(default_factory=RetryConfig)
    # 跑幾輪就 continue-as-new，避免 event history 無限變長
    iterations_per_run: int = 200
    # 上一次清理的時間（epoch 秒），continue-as-new 時帶到下一個 run
    last_cleanup_epoch: float = 0.0
