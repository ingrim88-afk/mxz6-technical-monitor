"""Regression tests: rollover and transport safety, no live trades."""
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from moex_transport import MoexSession, select_mix_contract, verified_root
from stage_a import initial_state, load_state, run_engine, persist
from mxz6_monitor import MSK
from watchdog import decision
from test_stage_a import StageATests


def sec(ticker, name, expiry, oi, step=25):
    return {"SECID": ticker, "SHORTNAME": name, "LASTTRADEDATE": expiry,
            "PREVOPENPOSITION": oi, "MINSTEP": step, "STEPPRICE": step}


class ContractTests(unittest.TestCase):
    def test_expired_contract_and_minis_ignored(self):
        rows = [sec("MXZ6", "MIX-12.26", "2026-12-17", 900000),
                sec("MXH7", "MIX-3.27", "2027-03-18", 250000),
                sec("MXM7", "MIX-6.27", "2027-06-17", 500),
                sec("MMH7", "MXI-3.27", "2027-03-18", 900000)]
        self.assertEqual(select_mix_contract(rows, [], date(2026, 12, 22), "MXZ6"), "MXH7")

    def test_roll_forward_and_no_reversal(self):
        rows = [sec("MXH7", "MIX-3.27", "2027-03-18", 250000),
                sec("MXM7", "MIX-6.27", "2027-06-17", 500)]
        self.assertEqual(select_mix_contract(rows, [{"SECID":"MXM7","OPENPOSITION":300000}],
                                            date(2027,3,10), "MXH7"), "MXM7")
        self.assertEqual(select_mix_contract(rows, [], date(2027,3,11), "MXM7"), "MXM7")

    def test_unknown_tick_and_no_liquidity_fail_closed(self):
        for rows in ([sec("MXH7","MIX-3.27","2027-03-18",100,5)], []):
            with self.assertRaises(ValueError):
                select_mix_contract(rows, [], date(2026,12,22))

    def test_fresh_checkpoint_on_roll_preserves_old_journal(self):
        fixture=StageATests();fixture.setUp();fixture.confirm()
        old_events=list(fixture.events)
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);persist(root,fixture.state,fixture.events)
            new=load_state(root/"stage_a_state.json",fixture.events,instrument="MXH7")
            self.assertEqual(new,initial_state("MXH7"))
            data=fixture.dataset()
            now=data["5m"].index[-1]+timedelta(minutes=21)
            stage=run_engine(data,now,new,fixture.events)
            self.assertEqual(fixture.events[:-1],old_events)
            self.assertEqual(fixture.events[-1]["instrument"],"MXH7")
            self.assertEqual(fixture.events[-1]["reason"],"BOOTSTRAP_NO_REPLAY")
            self.assertEqual(stage["state"],"WATCH")
            self.assertIsNone(stage["virtual_position"])
            self.assertEqual(len(stage["recent_transitions"]),1)
            persist(root,new,fixture.events)
            self.assertEqual(load_state(root/"stage_a_state.json",fixture.events,instrument="MXH7"),new)


class TransportTests(unittest.TestCase):
    def test_certificate_must_be_single_and_pinned(self):
        for raw in (b"not a certificate", b"-----BEGIN CERTIFICATE-----\nYQ==\n-----END CERTIFICATE-----"):
            with self.assertRaises(ValueError):
                verified_root(raw)

    def test_transport_refuses_other_hosts(self):
        with MoexSession() as session:
            with self.assertRaises(ValueError):
                session.get("https://example.com/")

    def test_backoff_after_failed_calc(self):
        now=datetime(2026,12,22,12,0,tzinfo=MSK)
        signals={"generated_msk":(now-timedelta(days=29)).isoformat(),
                 "runtime":{"status":"STALE","failure":{"phase":"fetch"},
                            "attempted_msk":(now-timedelta(minutes=2)).isoformat()}}
        self.assertEqual(decision(now,signals,[]),"BACKOFF")
        self.assertEqual(decision(now+timedelta(minutes=16),signals,[]),"DISPATCH")


if __name__ == "__main__":
    unittest.main()
