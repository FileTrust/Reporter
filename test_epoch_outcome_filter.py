"""The free filter reports Guardians whose only proof was invalid.

GuardianShareProof's getEpochOutcome says whether a Guardian proved validly in an
epoch and which parts of its missed-epoch penalty are already charged. The
filter uses it, so a Guardian that sent an invalid proof is reported and one
that is fully charged is not. A contract deployed before that view existed is
filtered with hasSubmittedProofForEpoch, as before.
"""
import json
from pathlib import Path

import pytest
import requests
from web3 import Web3
from web3.exceptions import ABIFunctionNotFound, BadFunctionCallOutput, ContractLogicError

import reporter

ROOT = Path(__file__).resolve().parent
EPOCH = 41
COMPILED_SHARE_PROOF = (
    ROOT.parents[1] / "Blockchain 2" / "filetrust" / "evm" / "artifacts" / "contracts"
    / "GuardianShareProof.sol" / "GuardianShareProof.json"
)

G_VALID = "0x" + "11" * 20
G_INVALID = "0x" + "22" * 20
G_SILENT = "0x" + "33" * 20
G_CHARGED = "0x" + "44" * 20
G_SLASH_OWED = "0x" + "55" * 20
G_FREE = "0x" + "66" * 20


class _Call:
    def __init__(self, answer):
        self._answer = answer

    def call(self):
        if isinstance(self._answer, BaseException):
            raise self._answer
        return self._answer


class _Functions:
    def __init__(self, contract):
        self._contract = contract

    def _record(self, name, guardian, epoch):
        assert epoch == EPOCH
        self._contract.calls.append((name, guardian))

    def hadActiveObligationInEpoch(self, guardian, epoch):
        self._record("hadActiveObligationInEpoch", guardian, epoch)
        return _Call(guardian in self._contract.obligated)

    def hasSubmittedProofForEpoch(self, guardian, epoch):
        self._record("hasSubmittedProofForEpoch", guardian, epoch)
        return _Call(guardian in self._contract.submitted)

    def getEpochOutcome(self, guardian, epoch):
        self._record("getEpochOutcome", guardian, epoch)
        answers = self._contract.outcomes
        answer = answers.pop(0) if isinstance(answers, list) else answers.get(guardian)
        return _Call(answer)


class FakeShareProof:
    """The three GuardianShareProof views the filter reads, answered from tables."""

    address = "0x" + "ab" * 20

    def __init__(self, *, obligated, submitted=(), outcomes=None):
        self.obligated = set(obligated)
        self.submitted = set(submitted)
        self.outcomes = outcomes if outcomes is not None else {}
        self.calls = []
        self.functions = _Functions(self)

    def called(self, name):
        return [guardian for called, guardian in self.calls if called == name]


def run_filter(share_proof, guardians, tmp_path):
    log_path = tmp_path / "reporter_transactions.jsonl"
    lazy, stats = reporter._free_filter_lazy(share_proof, guardians, EPOCH, log_path, "http://rpc", 31338)
    rows = [json.loads(line) for line in log_path.read_text().splitlines()] if log_path.exists() else []
    return lazy, stats, rows


def test_new_deployment_reports_invalid_proofs_and_skips_charged_guardians(tmp_path):
    share_proof = FakeShareProof(
        obligated=[G_VALID, G_INVALID, G_SILENT, G_CHARGED, G_SLASH_OWED],
        # hasSubmittedProofForEpoch would say the invalid prover submitted; it must not be asked.
        submitted=[G_VALID, G_INVALID],
        outcomes={
            G_VALID: (True, False, False),
            G_INVALID: (False, False, False),
            G_SILENT: (False, False, False),
            G_CHARGED: (False, True, True),
            G_SLASH_OWED: (False, True, False),
        },
    )
    guardians = [G_VALID, G_INVALID, G_SILENT, G_CHARGED, G_SLASH_OWED, G_FREE]

    lazy, stats, rows = run_filter(share_proof, guardians, tmp_path)

    assert lazy == [G_INVALID, G_SILENT, G_SLASH_OWED]
    assert stats == {
        "checked": 6, "not_obligated": 1, "submitted": 1, "charged": 1, "lazy": 3, "errors": 0,
    }
    assert share_proof.called("hasSubmittedProofForEpoch") == []
    assert share_proof.called("getEpochOutcome") == guardians[:5], "only obligated Guardians are read"
    outcome_rows = [r for r in rows if r["function_name"] == "getEpochOutcome"]
    assert [r["status"] for r in outcome_rows] == ["success"] * 5
    assert outcome_rows[1]["result"] == [False, False, False]


@pytest.mark.parametrize("missing", [
    ContractLogicError("execution reverted"),
    BadFunctionCallOutput("Could not decode contract function call to getEpochOutcome with return data: b''"),
    ABIFunctionNotFound("The function 'getEpochOutcome' was not found in this contract's abi."),
    ValueError({"code": -32603, "message": "Error: Transaction reverted: function selector was not recognized"}),
])
def test_older_deployment_falls_back_to_has_submitted_once(tmp_path, missing):
    share_proof = FakeShareProof(
        obligated=[G_VALID, G_INVALID, G_SILENT],
        submitted=[G_VALID, G_INVALID],
        outcomes=[missing],  # the first call fails; a second call would find the list empty
    )

    lazy, stats, rows = run_filter(share_proof, [G_VALID, G_INVALID, G_SILENT, G_FREE], tmp_path)

    # Its markMissedEpochBatch skips anyone who submitted, so the invalid prover is not sent.
    assert lazy == [G_SILENT]
    assert stats == {
        "checked": 4, "not_obligated": 1, "submitted": 2, "charged": 0, "lazy": 1, "errors": 0,
    }
    assert share_proof.called("getEpochOutcome") == [G_VALID], "the missing view is tried once per cycle"
    assert share_proof.called("hasSubmittedProofForEpoch") == [G_VALID, G_INVALID, G_SILENT]
    failed = [r for r in rows if r["function_name"] == "getEpochOutcome"]
    assert len(failed) == 1 and failed[0]["status"] == "failed"
    assert failed[0]["fallback"] == "hasSubmittedProofForEpoch"


def test_connection_failure_counts_as_an_error_and_keeps_the_view(tmp_path):
    share_proof = FakeShareProof(
        obligated=[G_SILENT, G_INVALID],
        submitted=[G_INVALID],
        outcomes=[requests.exceptions.ConnectionError("connection refused"), (False, False, False)],
    )

    lazy, stats, rows = run_filter(share_proof, [G_SILENT, G_INVALID], tmp_path)

    assert lazy == [G_INVALID], "the next Guardian is still read through getEpochOutcome"
    assert stats["errors"] == 1 and stats["lazy"] == 1
    assert share_proof.called("hasSubmittedProofForEpoch") == []
    failed = [r for r in rows if r["status"] == "failed"]
    assert len(failed) == 1 and "fallback" not in failed[0]


def test_missing_view_is_told_apart_from_a_broken_connection():
    assert reporter._is_missing_view(ContractLogicError("execution reverted"))
    assert reporter._is_missing_view(RuntimeError("VM Exception while processing transaction: revert"))
    assert not reporter._is_missing_view(requests.exceptions.ConnectionError("connection refused"))
    assert not reporter._is_missing_view(TimeoutError("timed out"))


def test_shipped_abi_gets_the_view_once():
    shipped = reporter._load_abi("contracts/GuardianShareProof.json")
    extended = reporter._with_epoch_outcome_view(shipped)
    assert [i["name"] for i in extended if i.get("name") == "getEpochOutcome"] == ["getEpochOutcome"]
    assert reporter._with_epoch_outcome_view(extended) is extended, "an ABI that has it is left alone"

    contract = Web3().eth.contract(address=Web3.to_checksum_address("0x" + "ab" * 20), abi=extended)
    function = contract.get_function_by_name("getEpochOutcome")
    assert function.signature == "getEpochOutcome(address,uint256)"
    assert Web3.keccak(text=function.signature)[:4].hex() == "915daeaf"


@pytest.mark.skipif(not COMPILED_SHARE_PROOF.exists(), reason="Blockchain 2 contracts are not compiled here")
def test_added_view_matches_the_compiled_contract():
    compiled = json.loads(COMPILED_SHARE_PROOF.read_text())["abi"]
    assert reporter._EPOCH_OUTCOME_ABI in compiled


def test_partial_retries_reuse_filter_reads_and_exclude_fresh_judgments(tmp_path):
    contract = FakeShareProof(obligated=[G_SILENT, G_SLASH_OWED], outcomes={
        G_SILENT: (False, False, False), G_SLASH_OWED: (False, True, False)})
    pending = set()
    lazy, stats = reporter._free_filter_lazy(contract, [G_SILENT, G_SLASH_OWED], EPOCH,
        tmp_path / 'retry.jsonl', 'http://rpc', 31338, pending_retries=pending)
    assert lazy == [G_SILENT, G_SLASH_OWED]
    assert pending == {G_SLASH_OWED}
    assert contract.called('getEpochOutcome') == [G_SILENT, G_SLASH_OWED]
    assert reporter._report_jobs(lazy, 10, pending) == [([G_SILENT], False), ([G_SLASH_OWED], True)]


def test_fresh_batching_and_partial_retry_transaction_counts():
    guardians = [G_VALID, G_INVALID, G_SILENT, G_CHARGED, G_SLASH_OWED]
    jobs = reporter._report_jobs(guardians, 2, {G_SLASH_OWED})
    assert jobs == [([G_VALID, G_INVALID], False), ([G_SILENT, G_CHARGED], False), ([G_SLASH_OWED], True)]
    assert [g for group, _ in jobs for g in group] == guardians
    assert reporter._report_jobs([], 2, set()) == []
