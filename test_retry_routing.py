"""Partial enforcement uses the existing progress-checked single-call path."""
from types import SimpleNamespace
import reporter


class Function:
    def __init__(self, value=None, method=None, subject=None):
        self.value, self.method, self.subject = value, method, subject
    def call(self):
        return self.value
    def build_transaction(self, kwargs):
        # The sender must not manufacture a larger gas limit to complete a retry.
        assert 'gas' not in kwargs
        return dict(kwargs, method=self.method, subject=self.subject)


class Functions:
    def __init__(self, outcome):
        self.outcome = outcome
    def markMissedEpoch(self, guardian, epoch):
        assert epoch == 41
        return Function(method='markMissedEpoch', subject=guardian)
    def markMissedEpochBatch(self, guardians, epoch):
        assert epoch == 41
        return Function(method='markMissedEpochBatch', subject=guardians)
    def getEpochOutcome(self, guardian, epoch):
        return Function(self.outcome)


def run_sender(monkeypatch, tmp_path, outcome, partial):
    guardian = '0x' + '11' * 20
    sent = []
    receipt = {'status': 1, 'gasUsed': 170000}
    eth = SimpleNamespace(get_transaction_count=lambda address: 0,
        send_raw_transaction=lambda tx: (sent.append(tx) or bytes.fromhex('01')),
        wait_for_transaction_receipt=lambda *args, **kwargs: receipt)
    account = SimpleNamespace(address='0x'+'22'*20,
        sign_transaction=lambda tx: SimpleNamespace(raw_transaction=tx))
    share = SimpleNamespace(address='0x'+'33'*20, functions=Functions(outcome))
    for name in ['_log_eth_call', '_log_contract_transaction', '_log_contract_transaction_attempt']:
        monkeypatch.setattr(reporter, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(reporter, '_share_proof_missed_event_count', lambda *args: 0 if partial else 1)
    reporter._stop_requested.clear()
    count = reporter._submit_batch(SimpleNamespace(eth=eth), share, account,
        [guardian], 41, 10, None, False, tmp_path/'log.jsonl', 'http://fixture', 31338,
        pending_retries={guardian} if partial else set())
    return count, sent


def test_completed_retry_counts_completion_without_a_second_missed_event(monkeypatch, tmp_path):
    count, sent = run_sender(monkeypatch, tmp_path, (False, True, True), True)
    assert count == 1
    assert sent[0]['method'] == 'markMissedEpoch'


def test_receipt_alone_does_not_claim_unconfirmed_enforcement_completed(monkeypatch, tmp_path):
    count, sent = run_sender(monkeypatch, tmp_path, (False, False, True), True)
    assert count == 0
    assert sent[0]['method'] == 'markMissedEpoch'


def test_fresh_judgments_keep_the_original_batch_path(monkeypatch, tmp_path):
    count, sent = run_sender(monkeypatch, tmp_path, (False, False, False), False)
    assert count == 1
    assert sent[0]['method'] == 'markMissedEpochBatch'
