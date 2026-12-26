#!/usr/bin/env python3
"""
FileTrust Reporter

Runs continuously. Sleeps until each epoch's grace period ends, then wakes up,
finds lazy Guardians, and submits batch penalty transactions.
Zero blockchain calls during sleep — wakes up exactly once per proof period.

No registration required — any wallet can be a reporter. Of each slash (from
the lazy Guardian's own stake) 10% is sent directly to msg.sender and 90% to the
protocol treasury; a Guardian reporting its own miss gets none of it back.
No reporter stake is required; only enough native token to cover gas.

--- How to run ---

  1. Fill in config.json: rpc_url, addresses, reporter_private_key.
  2. Run:
       python reporter.py

  It will run forever. Stop with Ctrl+C.

  For dry-run (filter only, no transactions):
       REPORTER_DRY_RUN=1 python reporter.py

  To cover only a portion of the address space (multiple reporters):
       REPORTER_RANGE_START=0.0 REPORTER_RANGE_END=0.5 python reporter.py
       REPORTER_RANGE_START=0.5 REPORTER_RANGE_END=1.0 python reporter.py

--- Config file (config.json) ---
  rpc_url                       RPC endpoint
  reporter_address              reporter wallet address
  reporter_private_key          reporter wallet private key
  guardian_registry_address     on-chain address
  guardian_share_proof_address  on-chain address
  guardian_registry_json        path to ABI JSON (relative to this script)
  guardian_share_proof_json     path to ABI JSON (relative to this script)
  range_start / range_end       fraction of address space this reporter covers (0.0–1.0)
  batch_size                    max Guardians per transaction (must match contract setting)
  log_file                      path to log file (relative to this script)
  log_max_bytes                 max log file size before rotation (default 5 MB)
  log_backup_count              how many rotated log files to keep (default 5)
  dry_run                       true = filter only, no transactions

--- Environment overrides (take priority over config.json) ---
  REPORTER_PRIVATE_KEY    wallet private key
  REPORTER_RPC_URL
  REPORTER_BATCH_SIZE
  REPORTER_RANGE_START
  REPORTER_RANGE_END
  REPORTER_GAS_PRICE_WEI  override gas price in wei
  REPORTER_DRY_RUN        set to "1" for dry-run mode
"""

import json
import logging
import logging.handlers
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    from ft_update_bootstrap import enter
    enter(Path(__file__).resolve().parent)

from web3 import Web3
from web3.exceptions import ABIFunctionNotFound, BadFunctionCallOutput, ContractLogicError
from web3.middleware import ExtraDataToPOAMiddleware

import ft_netconfig

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
DEFAULT_TRANSACTION_LOG_PATH = ROOT / "logs" / "reporter_transactions.jsonl"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

log = logging.getLogger("reporter")
_stop_requested = threading.Event()
_restart_requested = threading.Event()


def _start_log_archiver(cfg: dict) -> None:
    """Gzip and age out the Reporter's own log folder, then daily.

    RotatingFileHandler already caps the live file, but it leaves the .1/.2
    backups uncompressed and never expires them. This adds both.
    """
    try:
        import log_archive

        log_path = Path(cfg.get("guardian_log_file", cfg["log_file"]))
        if not log_path.is_absolute():
            log_path = ROOT / log_path
        options = log_archive.options_from_config(cfg)
        log_archive.start_daily(
            log_path.parent,
            keep_days_by_name={"transactions": 90, "calls": 3},
            on_done=lambda s: s.get("rotated") and log.info(
                "[log-archive] zipped %s, removed %s old archive(s)",
                s["rotated"], s["deleted_old"] + s["deleted_for_size"],
            ),
            **options,
        )
    except Exception:
        pass  # tidying logs must never stop the reporter starting


def _setup_logging(log_file: str, max_bytes: int, backup_count: int) -> None:
    log_path = Path(log_file)
    if not log_path.is_absolute():
        log_path = ROOT / log_path
    log_path.parent.mkdir(parents=True, exist_ok=True)

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    file_handler = logging.handlers.RotatingFileHandler(
        log_path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(fmt)

    log.setLevel(logging.INFO)
    log.addHandler(file_handler)
    log.addHandler(console_handler)
    from ft_diagnostics import DiagnosticHandler
    if not any(isinstance(handler, DiagnosticHandler) for handler in log.handlers):
        log.addHandler(DiagnosticHandler(level=logging.ERROR))


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

def _load_config() -> dict:
    defaults = {
        "rpc_url": "http://127.0.0.1:8545",
        "reporter_address": "",
        "reporter_private_key": "",
        "guardian_registry_address": "",
        "guardian_share_proof_address": "",
        "guardian_registry_json": "contracts/GuardianRegistry.json",
        "guardian_share_proof_json": "contracts/GuardianShareProof.json",
        "range_start": 0.0,
        "range_end": 1.0,
        "batch_size": 500,
        "log_file": "logs/reporter.log",
        "transaction_log_path": str(DEFAULT_TRANSACTION_LOG_PATH),
        "log_max_bytes": 5 * 1024 * 1024,
        "log_backup_count": 5,
        "dry_run": False,
    }
    if CONFIG_PATH.exists():
        with CONFIG_PATH.open("r", encoding="utf-8") as f:
            defaults.update(json.load(f))

    # Environment overrides
    if os.environ.get("REPORTER_RPC_URL"):
        defaults["rpc_url"] = os.environ["REPORTER_RPC_URL"]
    if os.environ.get("REPORTER_BATCH_SIZE"):
        defaults["batch_size"] = int(os.environ["REPORTER_BATCH_SIZE"])
    if os.environ.get("REPORTER_RANGE_START"):
        defaults["range_start"] = float(os.environ["REPORTER_RANGE_START"])
    if os.environ.get("REPORTER_RANGE_END"):
        defaults["range_end"] = float(os.environ["REPORTER_RANGE_END"])
    if os.environ.get("REPORTER_DRY_RUN") == "1":
        defaults["dry_run"] = True

    return defaults


def _load_abi(json_path: str) -> list:
    path = Path(json_path)
    if not path.is_absolute():
        path = ROOT / path
    if not path.exists():
        raise FileNotFoundError(f"ABI file not found: {path}")
    with path.open("r", encoding="utf-8") as f:
        artifact = json.load(f)
    return artifact["abi"]


# GuardianShareProof.getEpochOutcome(guardian, epoch) -> (validProof, reputationCharged,
# slashCharged), added with the once-only penalty fix. An ABI file synced before then
# lacks it, so it is added here; whether the deployed contract has it is found out by
# calling it (see _free_filter_lazy).
_EPOCH_OUTCOME_ABI = {
    "type": "function",
    "name": "getEpochOutcome",
    "stateMutability": "view",
    "inputs": [
        {"internalType": "address", "name": "guardian", "type": "address"},
        {"internalType": "uint256", "name": "proofEpoch", "type": "uint256"},
    ],
    "outputs": [
        {"internalType": "bool", "name": "validProof", "type": "bool"},
        {"internalType": "bool", "name": "reputationCharged", "type": "bool"},
        {"internalType": "bool", "name": "slashCharged", "type": "bool"},
    ],
}


def _with_epoch_outcome_view(abi: list) -> list:
    if any(item.get("type") == "function" and item.get("name") == "getEpochOutcome" for item in abi):
        return abi
    return [*abi, _EPOCH_OUTCOME_ABI]


def _resolve_config_path(value: str | Path | None) -> Path:
    raw = Path(str(value or "")).expanduser()
    if raw.is_absolute():
        return raw
    return (ROOT / raw).resolve()


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, bytes):
        return "0x" + value.hex()
    if hasattr(value, "hex"):
        return value.hex()
    return str(value)


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(payload, default=_json_default, separators=(",", ":")) + "\n")


def _iso_ts() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


def _base_transaction_log(
    *,
    tag: str,
    transaction_kind: str,
    rpc_url: str,
    chain_id: int | str,
    actor_address: str,
    contract_name: str,
    function_name: str,
    contract_address: str,
    status: str,
) -> dict[str, Any]:
    return {
        "tag": tag,
        "facility": "reporter",
        "source": "reporter.py",
        "transaction_kind": transaction_kind,
        "network": "",
        "chain_id": str(chain_id),
        "timestamp": _iso_ts(),
        "rpc_url": rpc_url,
        "actor_address": actor_address or "",
        "contract_name": contract_name,
        "function_name": function_name,
        "contract_address": contract_address or "",
        "to_address": contract_address or "",
        "value_wei": "0",
        "transaction_hash": "",
        "block_number": "",
        "status": status,
        "gas_used": "0",
        "gas_price_wei": "0",
        "effective_gas_price_wei": "0",
        "total_cost_wei": "0",
        "total_cost_eth": "0",
    }


def _log_eth_call(
    transaction_log_path: Path,
    *,
    rpc_url: str,
    chain_id: int | str,
    contract_name: str,
    function_name: str,
    contract_address: str = "",
    actor_address: str = "",
    status: str,
    error: str = "",
    **details: Any,
) -> None:
    payload = _base_transaction_log(
        tag=f"reporter:{contract_name}.{function_name}",
        transaction_kind="eth_call",
        rpc_url=rpc_url,
        chain_id=chain_id,
        actor_address=actor_address,
        contract_name=contract_name,
        function_name=function_name,
        contract_address=contract_address,
        status=status,
    )
    payload.update({key: value for key, value in details.items() if value is not None})
    if error:
        payload["error"] = str(error)
    _append_jsonl(transaction_log_path, payload)


def _log_contract_transaction(
    transaction_log_path: Path,
    w3,
    *,
    rpc_url: str,
    chain_id: int | str,
    actor_address: str,
    contract_name: str,
    function_name: str,
    contract_address: str,
    tx: dict[str, Any],
    tx_hash: Any,
    receipt: Any,
    **details: Any,
) -> None:
    gas_used = int(receipt.get("gasUsed", 0) or 0)
    gas_price = int(tx.get("gasPrice", 0) or 0)
    effective_gas_price = int(receipt.get("effectiveGasPrice", gas_price) or gas_price)
    total_cost_wei = gas_used * effective_gas_price
    payload = _base_transaction_log(
        tag=f"reporter:{contract_name}.{function_name}",
        transaction_kind="contract_transaction",
        rpc_url=rpc_url,
        chain_id=chain_id,
        actor_address=actor_address,
        contract_name=contract_name,
        function_name=function_name,
        contract_address=contract_address,
        status=str(receipt.get("status", "")),
    )
    payload.update(
        {
            "value_wei": str(int(tx.get("value", 0) or 0)),
            "transaction_hash": tx_hash.hex() if hasattr(tx_hash, "hex") else str(tx_hash),
            "block_number": str(receipt.get("blockNumber", "")),
            "gas_used": str(gas_used),
            "gas_price_wei": str(gas_price),
            "effective_gas_price_wei": str(effective_gas_price),
            "total_cost_wei": str(total_cost_wei),
            "total_cost_eth": str(w3.from_wei(total_cost_wei, "ether")),
        }
    )
    payload.update({key: value for key, value in details.items() if value is not None})
    _append_jsonl(transaction_log_path, payload)


def _log_contract_transaction_attempt(
    transaction_log_path: Path,
    *,
    rpc_url: str,
    chain_id: int | str,
    actor_address: str,
    contract_name: str,
    function_name: str,
    contract_address: str,
    status: str,
    error: str = "",
    **details: Any,
) -> None:
    payload = _base_transaction_log(
        tag=f"reporter:{contract_name}.{function_name}",
        transaction_kind="contract_transaction_attempt",
        rpc_url=rpc_url,
        chain_id=chain_id,
        actor_address=actor_address,
        contract_name=contract_name,
        function_name=function_name,
        contract_address=contract_address,
        status=status,
    )
    payload.update({key: value for key, value in details.items() if value is not None})
    if error:
        payload["error"] = str(error)
    _append_jsonl(transaction_log_path, payload)


# ---------------------------------------------------------------------------
# Core logic
# ---------------------------------------------------------------------------

def _address_fraction(address: str) -> float:
    return int(address, 16) / (2 ** 160)


def _filter_by_range(guardians: list, start: float, end: float) -> list:
    return [g for g in guardians if start <= _address_fraction(g) < end]


def _had_active_obligation_in_epoch(
    share_proof,
    guardian: str,
    epoch: int,
    transaction_log_path: Path,
    rpc_url: str,
    chain_id: int | str,
) -> bool | None:
    """Return whether the Guardian had a real proof obligation in this epoch, or None on call failure."""
    try:
        obligated = bool(share_proof.functions.hadActiveObligationInEpoch(guardian, epoch).call())
        _log_eth_call(
            transaction_log_path,
            rpc_url=rpc_url,
            chain_id=chain_id,
            contract_name="GuardianShareProof",
            function_name="hadActiveObligationInEpoch",
            contract_address=share_proof.address,
            status="success",
            guardian_address=guardian,
            epoch=epoch,
            result=obligated,
        )
        return obligated
    except Exception as e:
        _log_eth_call(
            transaction_log_path,
            rpc_url=rpc_url,
            chain_id=chain_id,
            contract_name="GuardianShareProof",
            function_name="hadActiveObligationInEpoch",
            contract_address=share_proof.address,
            status="failed",
            error=str(e),
            guardian_address=guardian,
            epoch=epoch,
        )
        log.warning("hadActiveObligationInEpoch failed for %s epoch %d: %s", guardian, epoch, e)
        return None


def _is_missing_view(error: Exception) -> bool:
    """True when a getEpochOutcome call failed because the contract has no such function.

    A view that reads one mapping cannot revert on a contract that has it, so any revert,
    whatever the node calls it, means the deployment predates it. Connection errors and
    timeouts are not reverts.
    """
    if isinstance(error, (ContractLogicError, BadFunctionCallOutput, ABIFunctionNotFound)):
        return True
    return "revert" in str(error).lower()


def _epoch_outcome(
    share_proof,
    guardian: str,
    epoch: int,
    transaction_log_path: Path,
    rpc_url: str,
    chain_id: int | str,
) -> tuple[bool, tuple[bool, bool, bool] | None]:
    """Returns (view available, outcome). The outcome is (validProof, reputationCharged,
    slashCharged), or None when the call failed."""
    try:
        valid_proof, reputation_charged, slash_charged = (
            share_proof.functions.getEpochOutcome(guardian, epoch).call()
        )
    except Exception as e:
        missing = _is_missing_view(e)
        _log_eth_call(
            transaction_log_path,
            rpc_url=rpc_url,
            chain_id=chain_id,
            contract_name="GuardianShareProof",
            function_name="getEpochOutcome",
            contract_address=share_proof.address,
            status="failed",
            error=str(e),
            guardian_address=guardian,
            epoch=epoch,
            fallback="hasSubmittedProofForEpoch" if missing else None,
        )
        if missing:
            return False, None
        log.warning("getEpochOutcome failed for %s epoch %d: %s", guardian, epoch, e)
        return True, None
    outcome = (bool(valid_proof), bool(reputation_charged), bool(slash_charged))
    _log_eth_call(
        transaction_log_path,
        rpc_url=rpc_url,
        chain_id=chain_id,
        contract_name="GuardianShareProof",
        function_name="getEpochOutcome",
        contract_address=share_proof.address,
        status="success",
        guardian_address=guardian,
        epoch=epoch,
        result=list(outcome),
    )
    return True, outcome


def _free_filter_lazy(
    share_proof,
    guardians: list,
    epoch: int,
    transaction_log_path: Path,
    rpc_url: str,
    chain_id: int | str,
    pending_retries: set[str] | None = None,
) -> tuple[list, dict[str, int]]:
    """eth_call filter — zero gas. Returns lazy Guardians plus filter stats.

    A Guardian is lazy when it had an obligation, proved nothing valid, and still owes
    part of its penalty. getEpochOutcome answers all of that, so a Guardian that sent an
    invalid proof is reported, and one whose penalty is already charged is not. A
    GuardianShareProof deployed before that view existed is filtered with
    hasSubmittedProofForEpoch, as before: its batch call skips every Guardian that
    submitted anything, so reporting an invalid proof there would only cost gas.
    """
    lazy = []
    stats = {
        "checked": 0,
        "not_obligated": 0,
        "submitted": 0,
        "charged": 0,
        "lazy": 0,
        "errors": 0,
    }
    outcome_view = True  # until this deployment shows it has no getEpochOutcome
    for g in guardians:
        stats["checked"] += 1
        obligated = _had_active_obligation_in_epoch(
            share_proof,
            g,
            epoch,
            transaction_log_path,
            rpc_url,
            chain_id,
        )
        if obligated is None:
            stats["errors"] += 1
            continue
        if not obligated:
            stats["not_obligated"] += 1
            continue

        if outcome_view:
            outcome_view, outcome = _epoch_outcome(
                share_proof,
                g,
                epoch,
                transaction_log_path,
                rpc_url,
                chain_id,
            )
            if outcome_view:
                if outcome is None:
                    stats["errors"] += 1
                elif outcome[0]:
                    stats["submitted"] += 1
                elif outcome[1] and outcome[2]:
                    stats["charged"] += 1
                else:
                    lazy.append(g)
                    if pending_retries is not None and (outcome[1] or outcome[2]):
                        pending_retries.add(g)
                    stats["lazy"] += 1
                continue
            log.info(
                "GuardianShareProof %s has no getEpochOutcome (older deployment): filtering "
                "with hasSubmittedProofForEpoch, which also skips Guardians with an invalid proof",
                share_proof.address,
            )

        try:
            submitted = share_proof.functions.hasSubmittedProofForEpoch(g, epoch).call()
            _log_eth_call(
                transaction_log_path,
                rpc_url=rpc_url,
                chain_id=chain_id,
                contract_name="GuardianShareProof",
                function_name="hasSubmittedProofForEpoch",
                contract_address=share_proof.address,
                status="success",
                guardian_address=g,
                epoch=epoch,
                result=submitted,
            )
            if not submitted:
                lazy.append(g)
                stats["lazy"] += 1
            else:
                stats["submitted"] += 1
        except Exception as e:
            stats["errors"] += 1
            _log_eth_call(
                transaction_log_path,
                rpc_url=rpc_url,
                chain_id=chain_id,
                contract_name="GuardianShareProof",
                function_name="hasSubmittedProofForEpoch",
                contract_address=share_proof.address,
                status="failed",
                error=str(e),
                guardian_address=g,
                epoch=epoch,
            )
            log.warning("hasSubmittedProofForEpoch failed for %s: %s", g, e)
    return lazy, stats


def _share_proof_missed_event_count(share_proof, receipt) -> int:
    """Decode actual ShareProofMissed events emitted by a reporter batch tx."""
    event = share_proof.events.ShareProofMissed()
    processor = getattr(event, "process_receipt", None)
    if processor is None:
        processor = getattr(event, "processReceipt")
    return len(processor(receipt))


def _report_jobs(guardians, batch_size, pending_retries):
    """Fresh judgments stay batched; partial retries use the progress-checked API."""
    fresh = [g for g in guardians if g not in pending_retries]
    return ([(fresh[i:i + batch_size], False) for i in range(0, len(fresh), batch_size)]
            + [([g], True) for g in guardians if g in pending_retries])


def _submit_batch(
    w3,
    share_proof,
    account,
    lazy,
    epoch,
    batch_size,
    gas_price_wei,
    dry_run,
    transaction_log_path: Path,
    rpc_url: str,
    chain_id: int | str,
    pending_retries: set[str] | None = None,
) -> int:
    total = 0
    chunks = _report_jobs(lazy, batch_size, pending_retries or set())

    for idx, (chunk, retry) in enumerate(chunks):
        function_name = "markMissedEpoch" if retry else "markMissedEpochBatch"
        if _stop_requested.is_set():
            break
        log.info("Batch %d/%d — %d Guardian(s)", idx + 1, len(chunks), len(chunk))

        if dry_run:
            for g in chunk:
                log.info("  [dry-run] would report: %s", g)
            continue

        try:
            try:
                nonce = w3.eth.get_transaction_count(account.address)
            except Exception as e:
                _log_eth_call(
                    transaction_log_path,
                    rpc_url=rpc_url,
                    chain_id=chain_id,
                    contract_name="eth",
                    function_name="getTransactionCount",
                    actor_address=account.address,
                    status="failed",
                    error=str(e),
                )
                raise
            _log_eth_call(
                transaction_log_path,
                rpc_url=rpc_url,
                chain_id=chain_id,
                contract_name="eth",
                function_name="getTransactionCount",
                actor_address=account.address,
                status="success",
                nonce=nonce,
            )
            tx_kwargs = {
                "from": account.address,
                "nonce": nonce,
            }
            if gas_price_wei is not None:
                tx_kwargs["gasPrice"] = gas_price_wei

            call = (share_proof.functions.markMissedEpoch(chunk[0], epoch) if retry
                    else share_proof.functions.markMissedEpochBatch(chunk, epoch))
            tx = call.build_transaction(tx_kwargs)
            signed = account.sign_transaction(tx)
            tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
            receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
            missed_event_count = None
            try:
                missed_event_count = _share_proof_missed_event_count(share_proof, receipt)
            except Exception as e:
                log.warning("Could not decode ShareProofMissed events for tx %s: %s", tx_hash.hex(), e)

            _log_contract_transaction(
                transaction_log_path,
                w3,
                rpc_url=rpc_url,
                chain_id=chain_id,
                actor_address=account.address,
                contract_name="GuardianShareProof",
                function_name=function_name,
                contract_address=share_proof.address,
                tx=tx,
                tx_hash=tx_hash,
                receipt=receipt,
                epoch=epoch,
                batch_index=idx + 1,
                batch_count=len(chunks),
                batch_size=len(chunk),
                candidate_count=len(chunk),
                missed_event_count=missed_event_count,
            )

            if receipt["status"] == 1:
                if retry:
                    _, outcome = _epoch_outcome(share_proof, chunk[0], epoch,
                                               transaction_log_path, rpc_url, chain_id)
                    if outcome is not None and not outcome[0] and outcome[1] and outcome[2]:
                        total += 1
                        log.info("  Pending enforcement completed — tx: %s gas used: %d",
                                 tx_hash.hex(), receipt["gasUsed"])
                    else:
                        log.warning("  Retry receipt confirmed; enforcement completion unverified")
                elif missed_event_count is None:
                    log.info(
                        "  Confirmed — tx: %s  gas used: %d  candidates: %d  missed events: unknown",
                        tx_hash.hex(), receipt["gasUsed"], len(chunk),
                    )
                    total += len(chunk)
                else:
                    log.info(
                        "  Confirmed — tx: %s  gas used: %d  missed events: %d/%d",
                        tx_hash.hex(), receipt["gasUsed"], missed_event_count, len(chunk),
                    )
                    total += missed_event_count
            else:
                log.error("  REVERTED — tx: %s", tx_hash.hex())

        except Exception as e:
            _log_contract_transaction_attempt(
                transaction_log_path,
                rpc_url=rpc_url,
                chain_id=chain_id,
                contract_name="GuardianShareProof",
                function_name=function_name,
                contract_address=share_proof.address,
                actor_address=getattr(account, "address", ""),
                status="failed",
                error=str(e),
                epoch=epoch,
                batch_index=idx + 1,
                batch_count=len(chunks),
                batch_size=len(chunk),
            )
            log.error("  Batch %d failed: %s", idx + 1, e)

        if idx < len(chunks) - 1:
            time.sleep(1)

    return total


# ---------------------------------------------------------------------------
# One reporting cycle — called each time an epoch closes
# ---------------------------------------------------------------------------

def _run_cycle(w3, registry, share_proof, account, target_epoch,
               range_start, range_end, batch_size, gas_price_wei, dry_run,
               transaction_log_path: Path, rpc_url: str, chain_id: int | str):
    """Run one full report cycle for target_epoch. Returns number of Gs reported."""

    # Step 1 — get all guardians
    try:
        all_guardians = registry.functions.getAllGuardians().call()
        _log_eth_call(
            transaction_log_path,
            rpc_url=rpc_url,
            chain_id=chain_id,
            contract_name="GuardianRegistry",
            function_name="getAllGuardians",
            contract_address=registry.address,
            status="success",
            result_count=len(all_guardians),
        )
    except Exception as e:
        _log_eth_call(
            transaction_log_path,
            rpc_url=rpc_url,
            chain_id=chain_id,
            contract_name="GuardianRegistry",
            function_name="getAllGuardians",
            contract_address=registry.address,
            status="failed",
            error=str(e),
        )
        log.error("Failed to fetch guardians: %s", e)
        return 0

    log.info("Total registered Guardians: %d", len(all_guardians))
    if not all_guardians:
        log.info("No Guardians registered. Nothing to report.")
        return 0

    # Step 2 — address-range filter
    if range_start != 0.0 or range_end != 1.0:
        in_range = _filter_by_range(all_guardians, range_start, range_end)
        log.info("Guardians in range [%.3f, %.3f): %d", range_start, range_end, len(in_range))
    else:
        in_range = all_guardians

    # Step 3 — free filter (eth_call, zero gas)
    log.info("Filtering proof-obligated lazy Guardians for epoch %d (eth_call, no gas)...", target_epoch)
    pending_retries = set()
    lazy, filter_stats = _free_filter_lazy(
        share_proof,
        in_range,
        target_epoch,
        transaction_log_path,
        rpc_url,
        chain_id,
        pending_retries=pending_retries,
    )
    log.info(
        "Filter summary: checked=%d obligated=%d submitted=%d charged=%d lazy=%d not_obligated=%d errors=%d",
        filter_stats["checked"],
        filter_stats["checked"] - filter_stats["not_obligated"] - filter_stats["errors"],
        filter_stats["submitted"],
        filter_stats["charged"],
        filter_stats["lazy"],
        filter_stats["not_obligated"],
        filter_stats["errors"],
    )
    log.info("Lazy proof-obligated Guardians found: %d", len(lazy))

    if not lazy:
        log.info("No lazy Guardians in range. Nothing to report.")
        return 0

    for g in lazy:
        log.info("  lazy: %s", g)

    if dry_run:
        log.info("[DRY RUN] No transactions submitted.")
        return 0

    # Step 4 — batch submit
    return _submit_batch(w3, share_proof, account, lazy, target_epoch,
                         batch_size, gas_price_wei, dry_run,
                         transaction_log_path, rpc_url, chain_id,
                         pending_retries=pending_retries)


# ---------------------------------------------------------------------------
# Entry point — continuous loop
# ---------------------------------------------------------------------------

# Small buffer added to sleep time so we wake slightly after grace ends,
# avoiding a race where the chain timestamp hasn't quite caught up.
_SLEEP_BUFFER_SECONDS = 60


def _refresh_network_settings(quiet: bool = False) -> list[str]:
    """Daily notification only; active settings and node work are unchanged."""
    from ft_network_config import notify
    result = notify(ROOT, ROOT, log.info if not quiet else lambda _: None)
    return result.get("changes", [])


def main() -> int:
    _stop_requested.clear()
    _restart_requested.clear()
    signal.signal(signal.SIGTERM, lambda *_: _stop_requested.set())
    # A restart uses saved settings; the daily watcher only provides notices.
    cfg = _load_config()

    _setup_logging(
        cfg.get("guardian_log_file", cfg["log_file"]),
        cfg["log_max_bytes"],
        cfg["log_backup_count"],
    )
    log.info("=== FileTrust Reporter starting (continuous mode) ===")
    from ft_updates import start_watcher
    start_watcher(ROOT, log=log.info)
    _start_log_archiver(cfg)
    transaction_log_path = _resolve_config_path(cfg.get("transaction_log_path") or DEFAULT_TRANSACTION_LOG_PATH)

    dry_run = cfg["dry_run"]
    private_key = os.environ.get("REPORTER_PRIVATE_KEY") or cfg.get("reporter_private_key", "")
    if not private_key and not dry_run:
        log.error("reporter_private_key not set in config.json and REPORTER_PRIVATE_KEY env var not set.")
        return 1

    registry_address = cfg.get("guardian_registry_address", "")
    share_proof_address = cfg.get("guardian_share_proof_address", "")
    if not registry_address or not share_proof_address:
        log.error("guardian_registry_address and guardian_share_proof_address must be set in config.json")
        return 1

    try:
        registry_abi = _load_abi(cfg["guardian_registry_json"])
        share_proof_abi = _with_epoch_outcome_view(_load_abi(cfg["guardian_share_proof_json"]))
    except FileNotFoundError as e:
        log.error("ABI file missing: %s", e)
        return 1

    batch_size = int(cfg["batch_size"])
    range_start = float(cfg["range_start"])
    range_end = float(cfg["range_end"])
    gas_price_wei = int(os.environ["REPORTER_GAS_PRICE_WEI"]) if os.environ.get("REPORTER_GAS_PRICE_WEI") else None

    # Connect once — reuse connection across all cycles
    w3 = Web3(Web3.HTTPProvider(cfg["rpc_url"]))
    w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
    if not w3.is_connected():
        log.error("Cannot connect to RPC at %s", cfg["rpc_url"])
        return 1
    chain_id = w3.eth.chain_id
    log.info("Connected to chain %d", chain_id)

    registry = w3.eth.contract(
        address=Web3.to_checksum_address(registry_address),
        abi=registry_abi,
    )
    share_proof = w3.eth.contract(
        address=Web3.to_checksum_address(share_proof_address),
        abi=share_proof_abi,
    )

    account = None if dry_run else w3.eth.account.from_key(private_key)
    if account:
        log.info("Reporter address: %s", account.address)
    log.info("Range: [%.3f, %.3f) | Batch: %d | Dry-run: %s",
             range_start, range_end, batch_size, dry_run)

    # ── Continuous loop ───────────────────────────────────────────────────────
    from ft_update_bootstrap import ready
    ready(ROOT)
    while not _stop_requested.is_set():
        try:
            # Re-read timing each cycle in case owner updated it on-chain
            try:
                proof_period = share_proof.functions.proofPeriodSeconds().call()
                _log_eth_call(
                    transaction_log_path,
                    rpc_url=cfg["rpc_url"],
                    chain_id=chain_id,
                    contract_name="GuardianShareProof",
                    function_name="proofPeriodSeconds",
                    contract_address=share_proof.address,
                    status="success",
                    result=proof_period,
                )
            except Exception as e:
                _log_eth_call(
                    transaction_log_path,
                    rpc_url=cfg["rpc_url"],
                    chain_id=chain_id,
                    contract_name="GuardianShareProof",
                    function_name="proofPeriodSeconds",
                    contract_address=share_proof.address,
                    status="failed",
                    error=str(e),
                )
                raise

            try:
                proof_grace = share_proof.functions.proofGraceSeconds().call()
                _log_eth_call(
                    transaction_log_path,
                    rpc_url=cfg["rpc_url"],
                    chain_id=chain_id,
                    contract_name="GuardianShareProof",
                    function_name="proofGraceSeconds",
                    contract_address=share_proof.address,
                    status="success",
                    result=proof_grace,
                )
            except Exception as e:
                _log_eth_call(
                    transaction_log_path,
                    rpc_url=cfg["rpc_url"],
                    chain_id=chain_id,
                    contract_name="GuardianShareProof",
                    function_name="proofGraceSeconds",
                    contract_address=share_proof.address,
                    status="failed",
                    error=str(e),
                )
                raise

            try:
                latest_block = w3.eth.get_block("latest")
                current_ts = latest_block["timestamp"]
                _log_eth_call(
                    transaction_log_path,
                    rpc_url=cfg["rpc_url"],
                    chain_id=chain_id,
                    contract_name="eth",
                    function_name="getBlock",
                    status="success",
                    block_number=latest_block.get("number", ""),
                    block_timestamp=current_ts,
                )
            except Exception as e:
                _log_eth_call(
                    transaction_log_path,
                    rpc_url=cfg["rpc_url"],
                    chain_id=chain_id,
                    contract_name="eth",
                    function_name="getBlock",
                    status="failed",
                    error=str(e),
                    block_identifier="latest",
                )
                raise
            current_epoch = current_ts // proof_period
            target_epoch = current_epoch - 1          # the just-finished epoch
            reportable_at = current_epoch * proof_period + proof_grace  # when target_epoch closes

            if current_ts < reportable_at:
                # Grace period still running — sleep until it ends
                sleep_sec = reportable_at - current_ts + _SLEEP_BUFFER_SECONDS
                log.info(
                    "Epoch %d grace not finished. Sleeping %ds (until ~%s).",
                    target_epoch, sleep_sec,
                    _fmt_ts(reportable_at + _SLEEP_BUFFER_SECONDS),
                )
                _stop_requested.wait(sleep_sec)
                continue

            # Grace period over — run the reporting cycle
            log.info("--- Epoch %d reporting cycle start ---", target_epoch)
            reported = _run_cycle(
                w3, registry, share_proof, account,
                target_epoch, range_start, range_end,
                batch_size, gas_price_wei, dry_run,
                transaction_log_path, cfg["rpc_url"], chain_id,
            )
            log.info("--- Epoch %d done. Reported: %d ---", target_epoch, reported)

            # Sleep until the NEXT epoch's grace period ends
            next_reportable_at = (current_epoch + 1) * proof_period + proof_grace
            sleep_sec = max(int(next_reportable_at - time.time()) + _SLEEP_BUFFER_SECONDS, 60)
            log.info(
                "Next cycle: epoch %d. Sleeping %ds (until ~%s).",
                current_epoch, sleep_sec,
                _fmt_ts(next_reportable_at + _SLEEP_BUFFER_SECONDS),
            )
            _stop_requested.wait(sleep_sec)

        except KeyboardInterrupt:
            log.info("Reporter stopped by user (Ctrl+C).")
            return 0

        except Exception as e:
            # Unexpected error — log and retry after 60s rather than crashing
            log.error("Unexpected error: %s — retrying in 60s", e)
            _stop_requested.wait(60)
    return 3 if _restart_requested.is_set() else 0


def _fmt_ts(ts: float) -> str:
    import datetime
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


if __name__ == "__main__":
    from ft_diagnostics import start
    start(home=ROOT)
    sys.exit(main())
