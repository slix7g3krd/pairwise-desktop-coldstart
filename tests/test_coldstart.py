import pytest
import desktop.coldstart as mod

CASES = [
    ("cds_skeleton_first", (1,)),
    ("cds_plugin_ondemand", (1,)),
    ("cds_prefetch_parallel", (1,)),
    ("cds_resize_debounce", (1,)),
    ("cds_process_recycle", (1,)),
    ("cds_single_instance", (1,)),
    ("load_coldstart", (1,)),
    ("build_coldstart", (1,)),
    ("render_coldstart", (1,)),
    ("validate_coldstart", (1,)),
    ("metrics_coldstart", (1,)),
    ("audit_coldstart", (1,)),
    ("fallback_coldstart", (1,)),
    ("determinism_coldstart", (1,)),
    ("replay_coldstart", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
