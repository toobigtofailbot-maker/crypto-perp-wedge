"""Single-use local fixture flow. Never pass custody or a DSN to Prefect."""
from prefect import flow, runtime

from tools.hermes.a1_shadow.contracts import require
from tools.research_advisory.edgepath_quantitative_native import consume
from .research_factory_consumer import _local_prefect


def run_fixture(*, human_invocation=False, **arguments):
    require(human_invocation is True, "DEFAULT_OFF")
    _local_prefect()
    result = []

    @flow(name="edgepath-u03-test-only", retries=0, persist_result=False, log_prints=False)
    def manual():
        _local_prefect()
        try:
            feedback, native = consume(human_invocation=True, **arguments)
            result.append((feedback, native, runtime.flow_run.id))
        except Exception:
            raise RuntimeError("U03 HOLD: reconcile before further action") from None

    manual()
    require(len(result) == 1, "HOLD")
    feedback, native, run_id = result[0]
    require(bool(run_id), "MISSING_FLOW_ID")
    return feedback, native, run_id
