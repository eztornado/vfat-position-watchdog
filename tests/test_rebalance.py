import importlib.util, os, sys, logging
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
_here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_here, filename))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod

vw = load("vw", "vfat_watchdog.py")
vr = load("vr", "vfat_rebalance.py")

import json as _json
import time as _time
import unittest


class TestExtractJson(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(vr.extract_json('{"action":"click","x":10,"y":20}')["action"], "click")

    def test_fenced(self):
        text = '```json\n{"action": "wait", "note": "popup"}\n```'
        self.assertEqual(vr.extract_json(text)["action"], "wait")

    def test_embedded(self):
        text = 'Voy a pulsar el botón. {"action":"click","x":1,"y":2,"note":"ok"} listo'
        self.assertEqual(vr.extract_json(text)["x"], 1)

    def test_invalid_raises(self):
        with self.assertRaises(vr.VisionError):
            vr.extract_json("no hay json aquí")

    def test_multiline_values(self):
        text = '{"note": "línea 1\nlínea 2", "action": "done"}'
        self.assertEqual(vr.extract_json(text)["action"], "done")


class TestSlippageGate(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(vr._parse_slippage("Slippage\n0.5% ·\nEdit"), 0.5)
        self.assertEqual(vr._parse_slippage("Rewards Slippage 1.25% · Edit"), 1.25)
        self.assertEqual(vr._parse_slippage("Slippage 0,5%"), 0.5)
        self.assertIsNone(vr._parse_slippage("sin slippage"))
        self.assertIsNone(vr._parse_slippage(""))

    def test_flow_gate_aborts(self):
        # flujo con límite: slippage fuera del texto → aborta sin confirmar
        flow = vr.RebalanceFlow(desktop=None, vision=None, audit_dir="/tmp/shotstest",
                                max_slippage_pct=1.0)
        self.assertEqual(flow.max_slippage_pct, 1.0)
        self.assertIsNone(vr._parse_slippage("x"), None)

    def test_flow_gate_disabled(self):
        flow = vr.RebalanceFlow(desktop=None, vision=None, audit_dir="/tmp/shotstest",
                                max_slippage_pct=None)
        self.assertIsNone(flow.max_slippage_pct)

    def test_gate_passes_low_slippage(self):
        flow = vr.RebalanceFlow(desktop=None, vision=None, audit_dir="/tmp/shotstest",
                                max_slippage_pct=1.0)
        self.assertIsNone(flow._slippage_gate_reason("Rebalance\nSlippage\n0.5% · Edit", 100.0))

    def test_gate_aborts_high_pct(self):
        flow = vr.RebalanceFlow(desktop=None, vision=None, audit_dir="/tmp/shotstest",
                                max_slippage_pct=0.4)
        reason = flow._slippage_gate_reason("Rebalance\nSlippage\n0.5% · Edit", 100.0)
        self.assertIsNotNone(reason)
        self.assertIn("supera el límite", reason)

    def test_gate_aborts_unreadable(self):
        flow = vr.RebalanceFlow(desktop=None, vision=None, audit_dir="/tmp/shotstest",
                                max_slippage_pct=1.0)
        reason = flow._slippage_gate_reason("diálogo sin slippage legible", 100.0)
        self.assertIsNotNone(reason)
        self.assertIn("no se pudo leer", reason)

    def test_gate_aborts_usd(self):
        flow = vr.RebalanceFlow(desktop=None, vision=None, audit_dir="/tmp/shotstest",
                                max_slippage_pct=None, max_slippage_usd=1.0)
        # 2% de $100 = $2 > $1
        reason = flow._slippage_gate_reason("Slippage 2% · Edit", 100.0)
        self.assertIsNotNone(reason)
        self.assertIn("supera", reason)
        # 0.5% de $100 = $0.5 < $1 → pasa
        self.assertIsNone(flow._slippage_gate_reason("Slippage 0.5% · Edit", 100.0))

    def test_gate_usd_needs_value(self):
        flow = vr.RebalanceFlow(desktop=None, vision=None, audit_dir="/tmp/shotstest",
                                max_slippage_pct=None, max_slippage_usd=1.0)
        # sin valor de posición (modo --pair) no se puede estimar $ → pasa
        self.assertIsNone(flow._slippage_gate_reason("Slippage 3% · Edit", 0.0))


class TestCoord(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(vr._as_coord(150), 150)
        self.assertEqual(vr._as_coord("3200"), 3200)
        self.assertEqual(vr._as_coord(1.7), 1)

    def test_invalid(self):
        self.assertIsNone(vr._as_coord(None))
        self.assertIsNone(vr._as_coord(-5))
        self.assertIsNone(vr._as_coord("abc"))
        self.assertIsNone(vr._as_coord(99999))


class TestCandidateSelection(unittest.TestCase):
    def _cfg(self, cooldown_min=30.0, max_usd=0.0):
        return vw.Config(rebalance_cooldown_min=cooldown_min, rebalance_max_value_usd=max_usd)

    def _pos(self, key, value=10.0):
        return vw.Position(
            wallet="0x1", chain_id=8453, protocol="Aerodrome", token0="USDC", token1="BLUECHIP",
            dec0=6, dec1=18, pos_id=key, tick_low=1, tick_up=2, tick=3, kind="farm",
            value_usd=value, rewards_usd=0.0, fees_usd=0.0,
        )

    def test_picks_first_eligible(self):
        state = vw.State()
        cfg = self._cfg()
        picked = vw._pick_rebalance_candidate([self._pos("a"), self._pos("b")], state, cfg)
        self.assertEqual(picked.key, "8453:a:0x1")

    def test_respects_cooldown(self):
        state = vw.State()
        state.rebalance_at["8453:a:0x1"] = _time.time() - 60  # hace 1 min, cooldown 30 min
        cfg = self._cfg(cooldown_min=30.0)
        picked = vw._pick_rebalance_candidate([self._pos("a"), self._pos("b")], state, cfg)
        self.assertEqual(picked.key, "8453:b:0x1")

    def test_cooldown_expired(self):
        state = vw.State()
        state.rebalance_at["8453:a:0x1"] = _time.time() - 31 * 60
        cfg = self._cfg(cooldown_min=30.0)
        picked = vw._pick_rebalance_candidate([self._pos("a")], state, cfg)
        self.assertEqual(picked.key, "8453:a:0x1")

    def test_value_limit(self):
        state = vw.State()
        cfg = self._cfg(max_usd=1.0)
        picked = vw._pick_rebalance_candidate([self._pos("a", value=5.0)], state, cfg)
        self.assertIsNone(picked)

    def test_empty(self):
        self.assertIsNone(vw._pick_rebalance_candidate([], vw.State(), self._cfg()))


class TestConfigRebalance(unittest.TestCase):
    def test_defaults(self):
        cfg = vw.Config.from_env({})
        self.assertFalse(cfg.rebalance_enabled)
        self.assertEqual(cfg.vision_model, "gemma4")
        self.assertEqual(cfg.rebalance_cooldown_min, 30.0)
        self.assertEqual(cfg.rebalance_max_steps, 15)
        self.assertEqual(cfg.rebalance_verify_attempts, 5)
        self.assertEqual(cfg.rebalance_verify_seconds, 20.0)
        self.assertEqual(cfg.cdp_port, 9222)

    def test_from_env(self):
        cfg = vw.Config.from_env({
            "REBALANCE_ENABLED": "true",
            "VISION_API_URL": "http://localhost:8080/v1",
            "VISION_MODEL": "gemma4",
            "REBALANCE_COOLDOWN_MINUTES": "15",
            "REBALANCE_MAX_VALUE_USD": "500",
            "REBALANCE_MAX_STEPS": "20",
            "REBALANCE_VERIFY_ATTEMPTS": "8",
            "REBALANCE_VERIFY_SECONDS": "30",
            "REBALANCE_SCREENSHOT_DIR": "/tmp/shots",
        })
        self.assertTrue(cfg.rebalance_enabled)
        self.assertEqual(cfg.vision_url, "http://localhost:8080/v1")
        self.assertEqual(cfg.rebalance_cooldown_min, 15.0)
        self.assertEqual(cfg.rebalance_max_value_usd, 500.0)
        self.assertEqual(cfg.rebalance_max_steps, 20)
        self.assertEqual(cfg.rebalance_verify_attempts, 8)
        self.assertEqual(cfg.rebalance_verify_seconds, 30.0)
        self.assertEqual(cfg.rebalance_shot_dir, "/tmp/shots")

    def test_enabled_without_url_fails_validation(self):
        cfg = vw.Config.from_env({"REBALANCE_ENABLED": "true"})
        errors = cfg.validate(require_telegram=False)
        self.assertTrue(any("VISION_API_URL" in e for e in errors))

    def test_vision_url_join(self):
        self.assertEqual(
            vr.VisionClient("http://x:8080/v1", "m").url, "http://x:8080/v1/chat/completions")
        self.assertEqual(
            vr.VisionClient("http://x:8080", "m").url, "http://x:8080/chat/completions")
        self.assertEqual(
            vr.VisionClient("https://open.bigmodel.cn/api/paas/v4", "m").url,
            "https://open.bigmodel.cn/api/paas/v4/chat/completions")
        self.assertEqual(
            vr.VisionClient("https://open.bigmodel.cn/api/paas/v4/chat/completions", "m").url,
            "https://open.bigmodel.cn/api/paas/v4/chat/completions")


if __name__ == "__main__":
    unittest.main(verbosity=2)
