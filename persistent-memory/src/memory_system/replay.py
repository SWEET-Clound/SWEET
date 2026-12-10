import argparse
import asyncio
import json
import os
from asyncio import sleep, timeout
from pathlib import Path
from typing import Annotated
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, ValidationError

from memory_system.models import CommandReceipt, DeletionStatus, DoNotRememberRequest, ForgetRequest


class DeletionReplayRecord(BaseModel):
    idempotency_key: str = Field(
        min_length=1, max_length=200, pattern=r"^[\x21-\x7e](?:[\x20-\x7e]*[\x21-\x7e])?$"
    )
    command: Annotated[ForgetRequest | DoNotRememberRequest, Field(discriminator="action")]


class DeletionReplayError(Exception):
    def __init__(self, line: int, code: str) -> None:
        self.line = line
        self.code = code
        super().__init__(code)


def load_deletion_replay(path: Path) -> list[tuple[int, DeletionReplayRecord]]:
    records = []
    seen = {}
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            try:
                record = DeletionReplayRecord.model_validate_json(line, extra="forbid")
            except ValidationError:
                raise DeletionReplayError(line_number, "invalid_record") from None
            if seen.setdefault(record.idempotency_key, record.command) != record.command:
                raise DeletionReplayError(line_number, "conflicting_idempotency_key")
            records.append((line_number, record))
    if not records:
        raise DeletionReplayError(0, "empty_input")
    return records


async def replay_deletions(
    http: httpx.AsyncClient, records: list[tuple[int, DeletionReplayRecord]], *, wait_seconds: float,
) -> int:
    for line, record in records:
        try:
            async with timeout(wait_seconds):
                response = await http.post(
                    "/v1/memory/commands", json=record.command.model_dump(mode="json"),
                    headers={"Idempotency-Key": record.idempotency_key},
                )
                receipt = CommandReceipt.model_validate(response.raise_for_status().json())
                if receipt.status == "completed" and receipt.deletion_job_id is None:
                    continue
                if receipt.status != "deletion_pending" or receipt.deletion_job_id is None:
                    raise DeletionReplayError(line, "invalid_receipt")
                job = str(UUID(receipt.deletion_job_id))
                while True:
                    response = await http.get(f"/v1/memory/deletions/{job}")
                    status = DeletionStatus.model_validate(response.raise_for_status().json())
                    if status.job_id != job:
                        raise DeletionReplayError(line, "invalid_job")
                    if status.status == "completed":
                        break
                    if status.status not in {"pending", "processing", "retry"}:
                        raise DeletionReplayError(line, "deletion_not_completed")
                    await sleep(1)
        except TimeoutError:
            raise DeletionReplayError(line, "deletion_timeout") from None
        except httpx.HTTPStatusError as exc:
            raise DeletionReplayError(line, f"http_{exc.response.status_code}") from None
        except httpx.RequestError:
            raise DeletionReplayError(line, "transport_error") from None
        except ValueError:
            raise DeletionReplayError(line, "invalid_response") from None
    return len(records)


async def _replay_http(
    url: httpx.URL, token: str, records: list[tuple[int, DeletionReplayRecord]], wait_seconds: int,
) -> int:
    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=10,
        follow_redirects=False, trust_env=url.scheme == "https",
    ) as http:
        return await replay_deletions(http, records, wait_seconds=wait_seconds)


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay a scope's accepted deletions after recovery")
    parser.add_argument("path", type=Path)
    parser.add_argument("--api", required=True)
    parser.add_argument("--wait-seconds", type=int, default=120)
    args = parser.parse_args()
    if args.wait_seconds < 1:
        parser.error("--wait-seconds must be positive")
    token = os.environ.get("MEMORY_REPLAY_TOKEN")
    if not token or not token.isascii() or any(character.isspace() for character in token):
        parser.error("set MEMORY_REPLAY_TOKEN for the file's exact scope")
    try:
        url = httpx.URL(args.api)
    except httpx.InvalidURL:
        parser.error("invalid recovery API address")
    if (
        not url.host or url.userinfo or url.query or url.fragment
        or (url.scheme != "https" and not (
            url.scheme == "http" and url.host in {"127.0.0.1", "::1", "localhost"}
        ))
    ):
        parser.error("use an HTTPS recovery API or a loopback HTTP address")
    try:
        records = load_deletion_replay(args.path)
        total = asyncio.run(_replay_http(url, token, records, args.wait_seconds))
    except (OSError, UnicodeError):
        parser.error("unable to read deletion replay file")
    except DeletionReplayError as exc:
        print(json.dumps({"line": exc.line, "error": exc.code}))
        raise SystemExit(1) from None
    print(json.dumps({"completed": total}))
