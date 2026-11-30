"""M 可审查的探针入口，默认且仅用虚构 Bundle + MockTransport。"""
import httpx

from brflow.publish.probe import run_probe
from tests.unit.delivery_samples import DEMO_TARGET, fictional_bundle
from tests.unit.fake_ragflow_c import FakeRagFlow
from tests.unit.test_delivery_c_service import _auth, _make, CREDS, GATE


def test_probe_complete_theme_and_text_container(tmp_path):
    fake = FakeRagFlow()
    service = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan = service.plan(bundle, DEMO_TARGET, "M")
    report = run_probe(service, plan, _auth(plan, bundle), bundle, CREDS, GATE,
                       transport=httpx.MockTransport(fake.handler))
    assert report["finished"] and report["repeat_finished"]
    assert len(report["checks"]) == 2
    assert report["checks"][0]["image_urls"]["image_01"]
    assert len(fake.retrievable_chunks(list(fake.documents))) == 2


def test_probe_parse_failure_remains_failure(tmp_path):
    fake = FakeRagFlow()
    fake.parse_mode = "no_image"
    service = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan = service.plan(bundle, DEMO_TARGET, "M")
    report = run_probe(service, plan, _auth(plan, bundle), bundle, CREDS, GATE,
                       transport=httpx.MockTransport(fake.handler))
    assert not report["finished"] and report["errors"]
    assert report["checks"] == []
