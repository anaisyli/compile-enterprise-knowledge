#!/usr/bin/env python3
"""Progress cards (ADR-0004): one small JSON per project and computer in the group's _进度 folder.

The knowledge-base specialist's dashboard reads them to see projects that are still being built or
got stuck on someone's computer, which the share cannot see otherwise. Writing a card must never
stop a build: every failure is a warning only.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

CARD_SCHEMA = "progress-card.v1"
SHARED_PATH_FIELDS = ("raw_dir", "record", "vault", "vault_root", "package")  # written as UNC, never K:\\
_SAFE = re.compile(r"[^A-Za-z0-9_.\-\u4e00-\u9fff]+")
_warned: set[str] = set()


def card_path(progress_root: Path, project_id: str, host: str = "", source: str = "") -> Path:
    """<项目号>__<主机名>.json for batch-kb; single compile runs add __compile, so the two writers
    never overwrite each other's card even if the skip signal does not reach a child process."""
    host = _SAFE.sub("_", host or socket.gethostname()) or "host"
    tail = f"__{_SAFE.sub('_', source)}" if source else ""
    return progress_root / f"{_SAFE.sub('_', project_id)}__{host}{tail}.json"


def write_card(progress_root: str | Path, project_id: str, fields: dict[str, Any], source: str = "") -> Path | None:
    """Replace this computer's card for the project. Returns None (with one warning) on any failure."""
    if not progress_root or not project_id:
        return None
    root = Path(progress_root)
    host = socket.gethostname()
    payload = {"schema": CARD_SCHEMA, "project_id": project_id, "host": host,
               "updated_at": datetime.now().isoformat(timespec="seconds"), **fields}
    try:
        from kb_common import shared_unc
        for key in SHARED_PATH_FIELDS:
            if isinstance(payload.get(key), str):
                payload[key] = shared_unc(payload[key])
    except ImportError:
        pass
    path = card_path(root, project_id, host, source)
    try:
        root.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return path
    except OSError as exc:
        key = str(root)
        if key not in _warned:
            _warned.add(key)
            print(f"提示：进度卡写不进 {root}（{exc}）；不影响建库，只是治理看板暂时看不到进度。", file=sys.stderr, flush=True)
        return None


def single_build_card(project_card: dict[str, Any] | None, config: dict[str, Any], fields: dict[str, Any]) -> Path | None:
    """Progress card for a single-project compile run (kb_next status, publish).

    The target folder comes from kb-config.json governance.progress_root, else from the project card
    (项目卡.json, written when the number was claimed). batch-kb writes its own cards, so runs it
    started (KB_PROGRESS_BY=batch-kb) skip this."""
    if os.environ.get("KB_PROGRESS_BY") == "batch-kb" or os.environ.get("BATCH_KB_PROJECT_ID"):
        return None
    gov = config.get("governance") if isinstance(config.get("governance"), dict) else {}
    card = project_card or {}
    root = gov.get("progress_root") or card.get("progress_root") or ""
    pid = config.get("project_id") or card.get("project_id") or ""
    if not root or not pid:
        return None
    return write_card(root, pid, {
        "company": config.get("company") or card.get("company", ""), "owner": card.get("owner", ""),
        "group": gov.get("group") or card.get("group", ""), "raw_dir": "；".join(card.get("raw_dirs") or []),
        "mode": "极速版" if config.get("express_mode") else "完整版", "source": "compile", **fields,
    }, source="compile")


def load_cards(progress_root: str | Path, *, errors: list[str] | None = None) -> list[dict[str, Any]]:
    cards = []
    root = Path(progress_root)
    try:
        names = sorted(os.listdir(root))
    except OSError as exc:
        if errors is not None:
            errors.append(f"进度目录无法读取（{root}）：{exc}")
        return cards
    for name in names:
        if not name.endswith(".json") or name.startswith("."):
            continue
        try:
            card = json.loads((root / name).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            if errors is not None:
                errors.append(f"进度卡无法读取（{root / name}）：{exc}")
            continue
        if isinstance(card, dict) and card.get("schema") == CARD_SCHEMA and card.get("project_id"):
            cards.append(card)
    return cards
