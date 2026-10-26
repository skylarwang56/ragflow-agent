import secrets


def _id(prefix: str, n: int = 8) -> str:
    return f"{prefix}_{secrets.token_hex(n // 2)}"


def new_object_id() -> str: return _id("obj")
def new_task_id() -> str: return _id("task")
def new_asset_id() -> str: return _id("ast")
def new_review_id() -> str: return _id("rev")
def new_finding_id() -> str: return _id("fnd")
def new_snapshot_id() -> str: return _id("snap")
def new_doc_id() -> str: return _id("doc")
def new_und_id() -> str: return _id("und")
def new_call_id() -> str: return _id("cal")
def new_event_id() -> str: return _id("evt", 12)
def new_run_id() -> str: return _id("run", 12)  # sdk_http 契约：run_<12hex>，每次调用新生成


def new_token() -> str:
    return secrets.token_hex(16)
